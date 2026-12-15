"""The offline gate: everything that can be checked about a Desktop candidate before anything is installed.

Nothing here installs, restarts Desktop, or touches the live profile, the login keyring or the session bus. Each
check must pass; any failure holds the update and is reported with the reason.

  install plan   A simulated install changes claude-desktop and nothing else.
  app contract   The strings in the Desktop app that this installation's tooling relies on are still there.
  launch         The candidate opens a window with a blank home, offline, in a filesystem sandbox.
  worker         The Code worker version the candidate starts with is fetched and verified against its release
                 manifest (the worker is a separate program with its own version; Desktop chooses it).
  worker rules   That worker still decides the same way as the worker in use: when a session counts as
                 first-party (Remote Control requires it), which address counts as Anthropic's own, which
                 conditions mark a session as not first-party, and that no proxy setting is consulted there.
  worker probe   Started with the launcher's settings in a sealed network namespace, the worker sends its model
                 calls through the local proxy and trusts the proxy's certificate, and cannot without it. The
                 worker in use goes through the same probe as the control.
  launcher       The router's launcher installs beside the worker laid out as Desktop lays it out, and its dry
                 run says a worker would keep Anthropic's address and go through the proxy.
  workspace      On a small made-up workspace, the candidate leaves the same files changed on exit as the
                 installed version does.

What no offline check can establish: that the signed-in profile reopens, that Remote Control links, that a real
turn is served. Those are checked with the real profile by the updater after installation, which undoes the
update when any of them fails.
"""

import json
import mmap
import os
import re
import select
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    from . import feed, launcher as launcher_module
except ImportError:                                   # run as a script
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from ccd_router import feed, launcher as launcher_module

PACKAGE = feed.PACKAGE
ENV = feed.ENV
# Strings inside the Desktop app that this installation's tooling reads or relies on.
CONTRACT = ('Using Claude Code binary at', 'claude-code-sessions', 'desktop-frame.paneStore.v1', 'epitaxyPrefs',
            'CLAUDE_CODE_HOST_SESSION_ID', 'CLAUDE_CODE_OAUTH_TOKEN', 'CLAUDE_CONFIG_DIR', 'bridge_state',
            'rcAutoEnable', 'stream-json', '--await-initialize', '--thinking-display', '--replay-user-messages',
            'reset_rate_limits', 'cedar_ember', 'pinnedCliMissing', 'versionIdentity', 'claudeCodeVersion',
            'thinking display')
INSTALLED_APP = Path('/usr/lib/claude-desktop')
LIVE = Path('~/.config/Claude').expanduser()
# Where the worker keeps the rule that Remote Control needs a first-party session.
RULE_TEXT = b'when using Claude via api.anthropic.com."'
PROXY_VARIABLES = ('HTTPS_PROXY', 'https_proxy', 'HTTP_PROXY', 'http_proxy', 'ALL_PROXY', 'all_proxy', 'NODE_EXTRA_CA_CERTS',
                   'NO_PROXY', 'no_proxy')
REPLACED = '\u00a7'                                    # stands for an internal name the minifier may change
KEYWORDS = set('var let const function return if else for while in of new typeof case switch break continue try catch '
               'finally throw true false null undefined void delete instanceof do yield async await static'.split())
HOSTNAMES = re.compile(r'"((?:https://)?[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?:com|ai|net|org|dev|io))"')


class CheckFailed(Exception):
    pass


def step(results, name, function):
    """Run one check on its own: whatever happens is reported as that check's outcome."""
    try:
        ok, detail = function()
    except Exception as error:                       # a check that cannot run has not passed
        ok, detail = False, 'could not run: %s %s' % (type(error).__name__, str(error)[:200])
    results.append({'name': name, 'ok': bool(ok), 'detail': detail})
    print('%-14s %s  %s' % (name, 'pass' if ok else 'HOLD', str(detail)[:160] if not ok or detail else ''), flush=True)
    return ok


# ---- install plan ----------------------------------------------------------------------------------------

def parse_install_plan(simulation):
    """{install: [packages], remove: [packages]} from `apt-get -s install` output."""
    return {'install': re.findall(r'^Inst (\S+)', simulation, re.M), 'remove': re.findall(r'^Remv (\S+)', simulation, re.M)}


def install_plan(package):
    output = subprocess.run(('/usr/bin/apt-get', '-s', 'install', str(package)), env=ENV, capture_output=True,
                            text=True, timeout=300)
    if output.returncode != 0:
        raise CheckFailed('apt could not simulate the install')
    plan = parse_install_plan(output.stdout)
    return plan == {'install': [PACKAGE], 'remove': []}, plan


# ---- app contract ----------------------------------------------------------------------------------------

def bundle_counts(app_dir, needles=CONTRACT):
    counts = dict.fromkeys(needles, 0)
    for name in ('app.asar', 'ion-dist.asar'):
        path = app_dir / 'resources' / name
        if not path.is_file():
            continue
        with path.open('rb') as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mapping:
            for needle in needles:
                counts[needle] += len(re.findall(re.escape(needle.encode()), mapping))
    return counts


def app_contract(app_dir):
    counts = bundle_counts(app_dir)
    missing = [name for name, count in counts.items() if not count]
    return not missing, missing or '%d strings present' % len(counts)


# ---- launch ---------------------------------------------------------------------------------------------

def launch(app_dir, stage, seed=None):
    """Start the app once on a private display with a blank home, no network, no session bus and no real file of
    anyone's. Returns (window width, window height) once a Desktop window is up. Everything is torn down after."""
    home = stage / 'home'
    home.mkdir(mode=0o700)
    if seed:
        seed(home)
    env = dict(ENV, HOME=str(home))
    child = display = None
    reader, writer = os.pipe()
    try:
        display = subprocess.Popen(['/usr/bin/Xvfb', '-displayfd', str(writer), '-screen', '0', '1280x800x24',
                                    '-nolisten', 'tcp', '-ac'], pass_fds=(writer,), env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        os.close(writer)
        writer = None
        if not select.select([reader], [], [], 8)[0]:
            raise CheckFailed('the private display did not start')
        number = os.read(reader, 32).strip().decode('ascii')
        if not number.isdecimal():
            raise CheckFailed('the private display gave no display number')
        env['DISPLAY'] = ':' + number
        socket = '/tmp/.X11-unix/X' + number
        args = ['/usr/bin/bwrap', '--unshare-all', '--die-with-parent', '--new-session', '--clearenv']
        for path in ('/usr', '/bin', '/lib', '/lib64', '/etc/ld.so.cache', '/etc/fonts'):
            if Path(path).exists():
                args += ['--ro-bind', path, path]
        args += ['--proc', '/proc', '--dev', '/dev', '--tmpfs', '/dev/shm', '--tmpfs', '/tmp', '--dir', '/tmp/.X11-unix',
                 '--ro-bind', socket, socket, '--bind', str(home), '/home/stage',
                 '--ro-bind', str(app_dir), '/usr/lib/claude-desktop', '--setenv', 'HOME', '/home/stage',
                 '--setenv', 'DISPLAY', env['DISPLAY'], '--setenv', 'PATH', ENV['PATH'], '--setenv', 'LANG', ENV['LANG'],
                 '--setenv', 'USER', 'stage', '--setenv', 'NO_AT_BRIDGE', '1', '--chdir', '/home/stage', '--',
                 '/usr/lib/claude-desktop/claude-desktop', '--no-sandbox', '--disable-gpu']
        child = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and child.poll() is None:
            windows = subprocess.run(['/usr/bin/xdotool', 'search', '--onlyvisible', '--name', 'Claude'],
                                     env=env, capture_output=True, timeout=3).stdout.split()
            for window in windows:
                if not window.isdigit():
                    continue
                geometry = subprocess.run(['/usr/bin/xdotool', 'getwindowgeometry', '--shell', window.decode()],
                                          env=env, capture_output=True, timeout=3).stdout
                size = dict(re.findall(rb'^(WIDTH|HEIGHT)=(\d+)$', geometry, re.M))
                if int(size.get(b'WIDTH', 0)) >= 400 and int(size.get(b'HEIGHT', 0)) >= 250 and child.poll() is None:
                    time.sleep(4)                       # let it write its startup log
                    return int(size[b'WIDTH']), int(size[b'HEIGHT'])
            time.sleep(0.5)
        raise CheckFailed('no Desktop window appeared in the offline sandbox (exit %s)' % child.poll())
    finally:
        os.close(reader)
        if writer is not None:
            os.close(writer)
        for process in (child, display):
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def staged_worker_version(stage):
    """The Code worker version the staged app initialised with, from its own log."""
    try:
        text = (stage / 'home/.config/Claude/logs/main.log').read_text(errors='replace')
    except OSError:
        return None
    found = re.search(r'\[CCD\] Initialized with version (\d+\.\d+\.\d+)', text)
    return found.group(1) if found else None


# ---- worker rules ----------------------------------------------------------------------------------------

class Program:
    """Read-only view of a worker program's embedded text."""

    def __init__(self, binary):
        self.handle = open(binary, 'rb')
        self.mapping = mmap.mmap(self.handle.fileno(), 0, access=mmap.ACCESS_READ)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        self.mapping.close()
        self.handle.close()

    def text(self, start, stop):
        return re.sub(rb'[^\x20-\x7e]+', b' ', self.mapping[start:stop]).decode()

    def definition(self, name, near, must=(), span=1600):
        """The function `name` defined closest to offset `near` whose code holds every string in `must`.
        Returns (offset, the function as written, the same reduced to its logic), or (None, None, None).
        Short names repeat across a large program's chunks, so distance and content decide which one this is."""
        pattern = rb'function ' + re.escape(name.encode()) + rb'\([^()]*\)\{'
        for hit in sorted(re.finditer(pattern, self.mapping), key=lambda found: abs(found.start() - near)):
            raw, blank = split_function(self.text(hit.start(), hit.start() + span))
            if all(token in raw for token in must):
                return hit.start(), raw, blank
        return None, None, None


def _string(code, index):
    """`code[index]` opens a string literal. Returns (index after the literal, the literal as written)."""
    quote, start = code[index], index
    index += 1
    while index < len(code):
        char = code[index]
        if char == '\\':
            index += 2
        elif char == quote:
            return index + 1, code[start:index + 1]
        elif quote == '`' and code.startswith('${', index):
            index = _expression(code, index + 2)
        else:
            index += 1
    return index, code[start:]


def _expression(code, index):
    """Skips a template-literal expression; returns the index after its closing brace."""
    depth = 1
    while index < len(code) and depth:
        char = code[index]
        if char in '"\'`':
            index, _ = _string(code, index)
            continue
        depth += (char == '{') - (char == '}')
        index += 1
    return index


def split_function(code):
    """`code` starts with a function. Returns (the function as written, the same with every string content and
    regular expression shown as "..."), both cut at the end of the function's body."""
    raw, blank, index, depth, opened, last = [], [], 0, 0, False, ''
    while index < len(code):
        char = code[index]
        if char in '"\'`':
            index, literal = _string(code, index)
            raw.append(literal)
            blank.append('"..."')
            last = '"'
            continue
        if char == '/' and index + 1 < len(code) and code[index + 1] not in ' /*' and last in '(,=:[!&|?{;+-*%<>~^':
            end = index + 1                                      # a regular-expression literal
            while end < len(code) and code[end] != '/':
                end += 2 if code[end] == '\\' else 1
            raw.append(code[index:end + 1])
            blank.append('"..."')
            index, last = end + 1, '"'
            continue
        if char == '{' and depth == 0:
            opened = True                                        # the body starts at the first top-level brace
        if char in '{[(':
            depth += 1
        elif char in '}])':
            depth -= 1
            if opened and depth == 0:
                raw.append(char)                                 # the body's closing brace
                blank.append(char)
                break
            if depth < 0:
                break
        raw.append(char)
        blank.append(char)
        if not char.isspace():
            last = char
        index += 1
    return ''.join(raw), ''.join(blank)


def shape(code):
    """Code reduced to its logic: string contents gone and every internal name replaced by a stand-in.
    Property names, setting names in capitals and keywords stay: those are what the minifier does not rename."""
    _, blank = split_function(code)
    out, end = [], 0
    for match in re.finditer(r'[$A-Za-z_][$\w]*', blank):
        out.append(blank[end:match.start()])
        name = match.group(0)
        kept = (name in KEYWORDS or blank[:match.start()].rstrip().endswith('.')
                or (name.isupper() and ('_' in name or len(name) >= 4)))
        out.append(name if kept else REPLACED)
        end = match.end()
    return ''.join(out) + blank[end:]


def rule_facts(binary):
    """How a worker decides whether a session is first-party (Remote Control requires it) and which address
    counts as Anthropic's own, read from its embedded program text."""
    facts = {'found': False}
    with Program(binary) as program:
        at = program.mapping.find(RULE_TEXT)
        if at < 0:
            return facts
        facts['found'] = True
        logic = []                                               # the functions examined, reduced to their logic

        def unfinished(what):
            return dict(facts, incomplete=what + ' was not recognised')

        tail = program.text(at, at + 6000)
        eligibility = re.search(r'function (\w+)\(\{prefix:\w+,feature:\w+\}\)\{let \w+=(\w+)\(\);', tail)
        if not eligibility:
            return unfinished('the rule that refuses Remote Control')
        raw, blank = split_function(tail[eligibility.start():eligibility.start() + 900])
        facts['eligibility'] = shape(raw)
        logic.append(blank)
        check = re.search(r'function (\w+)\(\)\{let \w+=' + re.escape(eligibility.group(1)) + r'\(\{prefix:', tail)
        if not check:
            return unfinished('the Remote Control check')
        raw, blank = split_function(tail[check.start():check.start() + 1200])
        facts['remote_check'] = shape(raw)
        logic.append(blank)
        called = re.search(r'if\(!(\w+)\(\)\)', blank)
        where, raw, blank = program.definition(called.group(1), at, must=('ANTHROPIC_BASE_URL', 'return!0')) if called else (None, None, None)
        if not raw:
            return unfinished('the address check')
        facts['address_check'] = shape(raw)
        logic.append(blank)
        listed = re.search(r'return (\w+)\(e\)', blank)
        where, raw, blank = program.definition(listed.group(1), where, must=('new URL(',)) if listed else (None, None, None)
        if not raw:
            return unfinished('the list of Anthropic addresses')
        logic.append(blank)
        facts['first_party_hosts'] = sorted({name.split('://')[-1] for name in HOSTNAMES.findall(raw)})
        facts['address_logic'] = all(token in blank for token in ('.includes(', 'return!1'))
        _, raw, blank = program.definition(eligibility.group(2), at, must=('firstParty', 'CLAUDE_CODE_USE_'), span=2400)
        if not raw:
            return unfinished('the provider classification')
        logic.append(blank)
        facts['switch_to_kind'] = sorted(set(re.findall(r'(CLAUDE_CODE_USE_[A-Z_]+)"?(?:\?|:return)"(\w+)"', raw)))
        facts['kinds'] = sorted(set(re.findall(r'(?:return|\?|:)\s*"(\w+)"', raw)))
        slots = set(re.findall(r'credentialSlots\.(\w+)', blank))
        for name in sorted(set(re.findall(r'\b(\w+)\(\)', blank[:220])) - {eligibility.group(2)}):
            _, _, helper = program.definition(name, at, must=('credentialSlots',), span=900)
            if helper:
                logic.append(helper)
                slots.update(re.findall(r'credentialSlots\.(\w+)', helper))
        facts['host_conditions'] = sorted(slots)
        facts['proxy_settings_consulted'] = sorted({name for name in PROXY_VARIABLES if name in ''.join(logic)})
    return facts


def rule_differences(baseline, candidate):
    """Why the candidate worker cannot be taken to decide as the worker in use does; empty when it can.

    Strict on anything that could turn a session that is first-party today into one that is not: the logic of the
    three checks, the addresses, the provider switches. A condition the candidate no longer consults cannot do
    that, so it is not a difference; a condition it adds is."""
    if not baseline.get('found'):
        return ['the rule that refuses Remote Control was not found in the worker in use']
    if not candidate.get('found'):
        return ['the rule that refuses Remote Control was not found in the candidate worker']
    differences = []
    for facts, owner in ((baseline, 'the worker in use'), (candidate, 'the candidate worker')):
        if facts.get('incomplete'):
            differences.append(facts['incomplete'] + ' in ' + owner)
    if differences:
        return differences
    for key, label in (('eligibility', 'the logic that refuses Remote Control for a session that is not first-party changed'),
                       ('remote_check', 'the Remote Control check changed'),
                       ('address_check', 'the check of the request address changed'),
                       ('first_party_hosts', 'the addresses counted as Anthropic own changed'),
                       ('kinds', 'the kinds of provider changed'),
                       ('switch_to_kind', 'the provider switches changed')):
        if candidate.get(key) != baseline.get(key):
            differences.append(label)
    if 'api.anthropic.com' not in candidate.get('first_party_hosts', []):
        differences.append('the candidate worker does not count api.anthropic.com as Anthropic own address')
    if not candidate.get('address_logic'):
        differences.append('the way the request address is matched changed')
    if not baseline.get('host_conditions') or not candidate.get('host_conditions'):
        differences.append('the host conditions that mark a session as a gateway could not be read')
    added = sorted(set(candidate.get('host_conditions') or []) - set(baseline.get('host_conditions') or []))
    if added:
        differences.append('the candidate worker adds conditions that mark a session as not first-party: %s' % ', '.join(added))
    if candidate.get('proxy_settings_consulted'):
        differences.append('the candidate worker consults %s when classifying a session' % ', '.join(candidate['proxy_settings_consulted']))
    return differences


def rule_notes(baseline, candidate):
    """What changed without being able to make a first-party session count as something else."""
    removed = sorted(set(baseline.get('host_conditions') or []) - set(candidate.get('host_conditions') or []))
    return ['no longer consults %s' % name for name in removed]


# ---- worker probe ----------------------------------------------------------------------------------------

def sealed_probe(binary, mode, work):
    """One run of worker_probe.py for `binary`: a network namespace with only loopback, then a filesystem sandbox."""
    script = Path(__file__).resolve().with_name('worker_probe.py')
    package_root = Path(__file__).resolve().parent.parent
    inner = ('ip link set lo up || exit 97; exec /usr/bin/bwrap --unshare-user --unshare-pid --unshare-ipc '
             '--die-with-parent --new-session --clearenv '
             + ' '.join('--ro-bind %s %s' % (p, p) for p in ('/usr', '/bin', '/lib', '/lib64', '/etc') if Path(p).exists())
             + ' --proc /proc --dev /dev --tmpfs /dev/shm'
             + ' --ro-bind %s /ccd --ro-bind %s /probe.py --ro-bind %s /worker/claude --bind %s /work --chdir /work'
               % (shlex.quote(str(package_root)), shlex.quote(str(script)), shlex.quote(str(binary)), shlex.quote(str(work)))
             + ' --setenv HOME /work/home --setenv PATH /usr/bin:/bin --setenv LANG C.UTF-8'
             + ' -- /usr/bin/python3 -I -B /probe.py /worker/claude %s /work' % mode)
    result = subprocess.run(['/usr/bin/unshare', '--user', '--map-root-user', '--net', '--fork', '/bin/sh', '-c', inner],
                            env=ENV, capture_output=True, text=True, timeout=300)
    line = next((row for row in result.stdout.splitlines() if row.startswith('{')), None)
    if result.returncode != 0 or not line:
        raise CheckFailed('the sealed probe could not run (exit %s)' % result.returncode)
    return json.loads(line)


def worker_probe(binary):
    """How the worker behaves with the launcher's settings: once given the proxy's certificate, once without it."""
    with tempfile.TemporaryDirectory(prefix='ccd-probe-') as name:
        trusted, withheld = Path(name) / 'trusted', Path(name) / 'withheld'
        for work in (trusted, withheld):
            work.mkdir()
        return {'with_certificate': sealed_probe(binary, 'ca', trusted),
                'without_certificate': sealed_probe(binary, 'noca', withheld)}


def probe_failures(report):
    trusted, withheld = report['with_certificate'], report['without_certificate']
    problems = []
    if trusted['model_calls_through_proxy'] < 1:
        problems.append('no model call reached the proxy')
    elif trusted['statuses'] != ['401'] or trusted['refusals_reached_the_worker'] < 1:
        problems.append('the stand-in refusal did not come back through the proxy')
    if withheld['model_calls_through_proxy'] != 0 or withheld['certificate_errors'] < 1:
        problems.append('the worker did not reject the proxy certificate when it was not trusted')
    return problems


def probe_summary(report):
    return '%d model call(s) through the proxy, answered %s; %d without the certificate' % (
        report['with_certificate']['model_calls_through_proxy'], '/'.join(report['with_certificate']['statuses']),
        report['without_certificate']['model_calls_through_proxy'])


# ---- launcher --------------------------------------------------------------------------------------------

def stage_worker(stage, worker_binary, version):
    """Lay a worker out exactly as Desktop does. Returns the program path."""
    sha = feed.digest(worker_binary)
    holder = stage / 'launcher-root/claude-code' / version / sha[:12]
    holder.mkdir(parents=True)
    shutil.copy2(worker_binary, holder / 'claude')
    (holder / '.payload').write_text(json.dumps({'sha256': sha, 'size': worker_binary.stat().st_size}))
    (holder / '.verified').write_text(sha)
    return holder / 'claude'


def launcher_check(program):
    """Install the router's launcher beside the staged worker and run its dry run."""
    if launcher_module.install(roots=[program.parents[3]]) != [program] or not program.with_name('claude.real').is_file():
        return False, 'the launcher was not installed beside the staged worker'
    if launcher_module.state(program) != 'launcher':
        return False, 'the staged worker did not end up behind the launcher'
    env = {'HOME': os.path.expanduser('~'), 'PATH': ENV['PATH'], 'LANG': ENV['LANG'], 'ANTHROPIC_BASE_URL': 'https://api.anthropic.com',
           'CCD_LAUNCHER_DRY_RUN': '1'}
    if os.environ.get('CCD_ROUTER_CONFIG'):
        env['CCD_ROUTER_CONFIG'] = os.environ['CCD_ROUTER_CONFIG']
    run = subprocess.run([str(program)], env=env, capture_output=True, text=True, timeout=60)
    line = run.stdout.strip().splitlines()[-1] if run.stdout.strip() else ''
    if 'mode=router via_proxy=yes request_address=https://api.anthropic.com' in line:
        return True, line
    return False, line or 'the launcher dry run printed nothing (exit %s)' % run.returncode


# ---- workspace -------------------------------------------------------------------------------------------

def workspace_fixture():
    """A small made-up workspace (nothing of anyone's): four conversations, two pinned, with transcripts and a
    pane layout. {relative path: content}."""
    fixture = {}
    for i in range(1, 5):
        sid, cli = 'local_00000000-0000-4000-8000-%012d' % i, '00000000-0000-4000-9000-%012d' % i
        fixture['.config/Claude/claude-code-sessions/10000000-0000-4000-8000-000000000001/'
                 '20000000-0000-4000-8000-000000000001/%s.json' % sid] = json.dumps({
            'sessionId': sid, 'cliSessionId': cli, 'title': 'Made-up conversation %d' % i, 'cwd': '/home/stage/work', 'isStarred': i <= 2})
        fixture['.claude-desktop/projects/-home-stage-work/%s.jsonl' % cli] = json.dumps(
            {'type': 'user', 'message': {'role': 'user', 'content': 'Made-up fixture line.'}})
    fixture['.config/Claude/claude_desktop_config.json'] = json.dumps({'preferences': {'epitaxyPrefs': {
        'desktop-frame.paneStore.v1': {'version': 4, 'state': {'lastPrimaryCodeSession': {
            'id': 'local_00000000-0000-4000-8000-000000000000001'}}}}}})
    return fixture


def seed_workspace(home, fixture):
    for relative, content in fixture.items():
        path = home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    (home / 'work').mkdir()


def changed_files(home, fixture):
    """The fixture files that are no longer exactly as they were written."""
    return sorted(name for name, content in fixture.items()
                  if not (home / name).is_file() or (home / name).read_text() != content)


def workspace_check(stage, baseline_app, candidate_app):
    """(ok, detail): the candidate leaves the same made-up files changed on exit as the installed version."""
    fixture = workspace_fixture()
    outcome = {}
    for label, app in (('baseline', baseline_app), ('candidate', candidate_app)):
        run = stage / ('workspace-' + label)
        run.mkdir()
        launch(app, run, seed=lambda home: seed_workspace(home, fixture))
        outcome[label] = changed_files(run / 'home', fixture)
    return outcome['baseline'] == outcome['candidate'], outcome


# ---- the whole gate --------------------------------------------------------------------------------------

def worker_in_use():
    """The Code worker the installed Desktop is using: the newest version directory in the live profile."""
    newest = None
    for path in (LIVE / 'claude-code').glob('*/*/claude.real'):
        if newest is None or feed.compare_versions(path.parent.parent.name, newest.parent.parent.name) > 0:
            newest = path
    return newest


def run(version, package, results, reuse_worker=None):
    """Run every offline check for `package` (version `version`), appending to `results`. Returns what was
    learned: {'worker': (version, path) or None, 'worker_changed': True | False | None}."""
    learned = {'worker': None, 'worker_changed': None}
    with tempfile.TemporaryDirectory(prefix='ccd-update-preflight-') as name:
        stage = Path(name)
        step(results, 'install plan', lambda: install_plan(package))
        tree = stage / 'extracted'
        feed.extract(package, tree)                  # cannot be skipped: every other check needs the app tree
        app = tree / 'usr/lib/claude-desktop'
        step(results, 'app contract', lambda: app_contract(app))

        def blank_launch():
            width, height = launch(app, stage)
            return True, 'window %dx%d opened offline with a blank home' % (width, height)

        if not step(results, 'launch', blank_launch):
            return learned
        worker_version = staged_worker_version(stage)
        if not step(results, 'worker', lambda: (worker_version is not None, 'the candidate starts with Code worker %s' % worker_version
                                                if worker_version else 'the candidate logged no worker version')):
            return learned
        binary = feed.obtain_worker(worker_version, reuse_worker)
        learned['worker'] = (worker_version, binary)
        current = worker_in_use()
        learned['worker_changed'] = current is None or feed.digest(current) != feed.digest(binary)
        if current is not None and not learned['worker_changed']:
            step(results, 'worker rules', lambda: (True, 'the candidate uses the worker already in use (%s)' % worker_version))
            step(results, 'worker probe', lambda: (True, 'the candidate uses the worker already in use'))
        elif current is None:
            step(results, 'worker rules', lambda: (False, 'no Desktop Code worker is installed to compare with'))
            step(results, 'worker probe', lambda: (False, 'no Desktop Code worker is installed as the control'))
        else:
            facts = {'in use': rule_facts(current), 'candidate': rule_facts(binary)}
            differences = rule_differences(facts['in use'], facts['candidate'])

            def rules():
                same = ['same rules as the worker in use (%s)' % current.parent.parent.name] + rule_notes(facts['in use'], facts['candidate'])
                return not differences, differences or '; '.join(same)
            step(results, 'worker rules', rules)
            def probed():
                probes, problems = {}, []
                for label, path in (('control', current), ('candidate', binary)):
                    try:
                        probes[label] = worker_probe(path)
                    except Exception as error:          # a worker that cannot be probed has not passed
                        problems.append('%s: could not be probed (%s)' % (label, error))
                for label, report in probes.items():
                    problems += ['%s: ' % label + problem for problem in probe_failures(report)]
                return not problems, problems or '%s; control %s' % (
                    probe_summary(probes['candidate']), probe_summary(probes['control']))
            step(results, 'worker probe', probed)
        program = stage_worker(stage, binary, worker_version)
        step(results, 'launcher', lambda: launcher_check(program))

        def workspace():
            same, outcome = workspace_check(stage, INSTALLED_APP, app)
            return same, 'same files changed as the installed version' if same else outcome
        step(results, 'workspace', workspace)
    return learned
