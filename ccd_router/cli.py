"""code-router: the command behind the Code account router.

  code-router status [--json] [--quick] every account's quotas: used, cap, left before the router moves on, reset time
                                       (used comes from the service's usage report; --quick: only what the router saw)
  code-router set EMAIL QUOTA PERCENT   cap for one quota of one account (5h | weekly | fable)
  code-router list                      the ranked accounts and their caps
  code-router add EMAIL --token-file F --account-uuid U --organization-uuid O [--caps weekly=50,fable=50] [--before EMAIL]
  code-router remove EMAIL
  code-router ensure                    start the router if it is not running; prints its address
  code-router proxy-env                 what a worker needs to send its requests through the router's local proxy
                                        (nothing when that proxy is not running)
  code-router stop | restart
  code-router install                   put the launcher in place for every Desktop profile on this machine
  code-router doctor [--check]          router up, workers using it, credentials readable (--check: try each without spending)
  code-router seed EMAIL QUOTA PERCENT [WHEN]   note a quota reading the router has not seen itself; no request goes out.
                                        WHEN: reset time as epoch seconds, "in 2h", or never (the default)
  code-router log [N]                   the last N routed requests (model, account, status; no content)
  code-router pill [start|stop]         the quota pill inside Claude Desktop's window (foreground without a word)
  code-router rotate-key                a new access key (after one showed up somewhere it should not have)
  code-router drop-old-key              stop accepting the key from before the last rotation (restarts the router)
  code-router update [status|check|retry|target|off]
                                        check a stable Desktop candidate; installation is currently held

EMAIL may be the whole address or a unique start of it (first, second).
"""

import glob
import hashlib
import json
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request

from . import __version__, config, launcher, quota, status
from .router import make
from .store import Store

PACKAGE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PYTHON = sys.executable or '/usr/bin/python3'
DRAIN_SECONDS = 120
QUOTAS = {'5h': '5h', '5-hour': '5h', '5hour': '5h', 'five_hour': '5h', 'weekly': '7d', 'week': '7d', '7d': '7d', 'seven_day': '7d', 'fable': '7d_oi', '7d_oi': '7d_oi'}


def out(text=''):
    sys.stdout.write(text + '\n')


def err(text):
    sys.stderr.write(text + '\n')


def address(cfg=None):
    cfg = cfg or config.load()
    host = cfg['listen_host'] if cfg['listen_host'] not in ('', '0.0.0.0', '::') else '127.0.0.1'
    return 'http://%s:%d' % (host, int(cfg['listen_port']))


def health(timeout=1.0):
    try:
        with urllib.request.urlopen(address() + '/health', timeout=timeout) as reply:
            return json.loads(reply.read().decode())
    except (OSError, ValueError):
        return None


def find(cfg, email):
    email = (email or '').strip().lower()
    for account in cfg['accounts']:
        if account['email'] == email:
            return account
    matches = [a for a in cfg['accounts'] if a['email'].split('@')[0] == email] or [a for a in cfg['accounts'] if a['email'].startswith(email)]
    if len(matches) == 1:
        return matches[0]
    raise SystemExit('code-router: no account "%s" in the list (code-router list shows them)' % email)


# ---- running the router ---------------------------------------------------------------------------------

def serve(args):
    config.ensure_access_key()   # never without a key: any local program could otherwise send requests through the router
    router = make(access_key=config.read_access_key(), config_file=config.path(), previous_key=config.read_access_key(previous=True))

    def bye(*_):
        router.stop()

    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)
    try:
        router.serve_forever(with_proxy=True)
    finally:
        router.httpd.server_close()   # stop accepting; let requests already streaming finish
    deadline = time.time() + DRAIN_SECONDS
    while router.active > 0 and time.time() < deadline:
        time.sleep(0.2)
    return 0


def spawn():
    """Start the router as its own detached process."""
    log_file = config.path().with_name('router.log')
    log_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {'HOME': os.path.expanduser('~'), 'PATH': '/usr/bin:/bin'}
    if os.environ.get('CCD_ROUTER_CONFIG'):
        env['CCD_ROUTER_CONFIG'] = os.environ['CCD_ROUTER_CONFIG']
    os.umask(0o077)
    with open(log_file, 'a') as handle:
        subprocess.Popen([PYTHON, '-I', os.path.join(PACKAGE, 'run.py'), 'serve'], stdin=subprocess.DEVNULL, stdout=handle, stderr=handle,
                         start_new_session=True, cwd=PACKAGE, env=env)


def stop():
    seen = health()
    if not seen:
        return
    try:
        os.kill(int(seen.get('pid') or 0), signal.SIGTERM)
    except (ProcessLookupError, ValueError):
        return
    for _ in range(100):
        if not health(0.3):
            return
        time.sleep(0.1)


def key_id(key):
    return hashlib.sha256(key.encode()).hexdigest()[:16] if key else ''


def ensure(quiet=False):
    """The router answers on its address, starting it if needed, and the pill is running. Returns True when the
    router does. Workers start several at a time, so only one of them does the starting."""
    key = config.ensure_access_key()
    seen = health()
    if seen and seen.get('key_id', 'none') == key_id(key) and pill_pid():
        if not quiet:
            out(address())
        return True
    with config.guard('ensure', wait=20):
        seen = health()
        if not (seen and seen.get('key_id', 'none') == key_id(key)):
            if seen:
                stop()   # running with another access key (or none): restart so the current one applies
            spawn()
            for _ in range(60):
                seen = health(0.5)
                if seen:
                    break
                time.sleep(0.1)
            else:
                return False
        try:
            ensure_pill()
        except OSError:
            pass   # the pill is a convenience; routing works without it
    if not quiet:
        out(address())
    return True


# ---- commands ------------------------------------------------------------------------------------------

def show_status(args):
    cfg = config.load()
    state, sources = status.with_reports(cfg, Store(config.state_path()).snapshot(), fetch='--quick' not in args)
    view = status.overview(cfg, state)
    if '--json' in args:
        out(json.dumps(view, indent=1))
        return 0
    seen = health()
    out('Code router %s: %s' % (__version__, ('running at %s' % seen['base_url']) if seen else 'NOT running (workers go direct to the model service)'))
    out('Desktop account: %s' % (cfg.get('desktop_account') or 'not set'))
    if '--quick' not in args:
        out('Numbers from: ' + ', '.join('%s %s' % (email.split('@')[0], 'usage report' if source == 'report' else 'last seen by the router') for email, source in sources.items()) + '   (code-router status --quick skips the reports)')
    out()
    out(' #  %-30s %-8s %6s %6s %6s  %s' % ('account', 'quota', 'used', 'cap', 'left', 'resets'))
    for number, account in enumerate(view['accounts'], 1):
        notes = []
        for row in account['rows']:
            extra = []
            if row['left'] == 0 and row['used'] is not None:
                extra.append('at cap')
            if row['stale']:
                extra.append('fresh since the reset')
            line = '%2s  %-30s %-8s %6s %6s %6s  %s' % (number if row is account['rows'][0] else '', account['email'] if row is account['rows'][0] else '', row['label'],
                                                        'n/a' if row['used'] is None else status.percent(row['used']),
                                                        status.percent(row['cap']), 'n/a' if row['left'] is None else status.percent(row['left']),
                                                        status.stamp(row['resets_at']) if row['resets_at'] is not None else ('not in use' if row['used'] is not None else 'not seen yet'))
            if row['resets_at'] is not None:
                line += ' (%s)' % status.until(row['resets_at'])
            if extra:
                line += '  ' + ', '.join(extra)
            out(line)
        if account['refused']:
            notes.append('credential refused (HTTP %s) at %s; tried again after %d minutes' % (account['refused'].get('status'), time.strftime('%H:%M', time.localtime(account['refused']['at'])), 10))
        if account['overage']:
            notes.append('was answered on usage credit; skipped until its next reply shows otherwise')
        if account['requests']:
            notes.append('%d requests routed' % account['requests'])
        for note in notes:
            out('    ' + ' ' * 30 + ' ' + note)
    out()
    if not view['accounts']:
        out('No accounts yet: code-router add EMAIL --token-file F --account-uuid U --organization-uuid O')
    for key, route in view['routes'].items():
        target = route['account'] or 'nobody: every account is passed over'
        line = '%-18s -> %s' % (route['covers'], target)
        passed = '; '.join('%s (%s)' % (email, ', '.join(reasons)) for email, reasons in route['passed'].items())
        out(line + ('' if not passed else '   passed over: ' + passed))
    return 0


def show_list(args):
    cfg = config.load()
    if not cfg['accounts']:
        out('No accounts yet: code-router add EMAIL --token-file F --account-uuid U --organization-uuid O')
    for number, account in enumerate(cfg['accounts'], 1):
        caps = '  '.join('%s %d%%' % (quota.label(window), config.cap(account, window)) for window in quota.ORDER)
        mark = '   Desktop account' if account['email'] == (cfg.get('desktop_account') or '').strip().lower() else ''
        out('%d. %-32s %s%s' % (number, account['email'], caps, mark))
    return 0


def set_cap(args):
    if len(args) != 3 or args[1].lower() not in QUOTAS:
        err('usage: code-router set EMAIL 5h|weekly|fable PERCENT')
        return 2
    cfg = config.load()
    account = find(cfg, args[0])
    window = QUOTAS[args[1].lower()]
    try:
        value = float(args[2].rstrip('%'))
    except ValueError:
        err('code-router: the cap is a percentage, got "%s"' % args[2])
        return 2
    if not 0 <= value <= 100:
        err('code-router: the cap is a percentage between 0 and 100')
        return 2
    account.setdefault('caps', {})[window] = value
    config.save(cfg)
    out('%s: %s cap %d%%. Applies from the next request; the router stays running.' % (account['email'], quota.label(window), value))
    return 0


def _flags(args):
    flags = {'caps': {}, 'before': None}
    names = {'--token-file': 'token_file', '--account-uuid': 'account_uuid', '--organization-uuid': 'organization_uuid', '--before': 'before'}
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in names:
            if index + 1 >= len(args):
                raise SystemExit('code-router: %s needs a value' % arg)
            flags[names[arg]] = args[index + 1]
            index += 2
        elif arg == '--caps':
            for item in args[index + 1].split(','):
                name, _, value = item.partition('=')
                if name.strip().lower() not in QUOTAS:
                    raise SystemExit('code-router: unknown quota "%s" (5h | weekly | fable)' % name)
                flags['caps'][QUOTAS[name.strip().lower()]] = float(value)
            index += 2
        else:
            raise SystemExit('code-router: unknown option "%s"' % arg)
    return flags


def add(args):
    if not args or '@' not in args[0]:
        err('usage: code-router add EMAIL --token-file F --account-uuid U --organization-uuid O [--caps weekly=50,fable=50] [--before EMAIL]')
        return 2
    flags = _flags(args[1:])
    for name in ('token_file', 'account_uuid', 'organization_uuid'):
        if not flags.get(name):
            raise SystemExit('code-router: --%s is needed' % name.replace('_', '-'))
    cfg = config.load()
    email = args[0].strip().lower()
    folder = os.path.join(str(config.path().parent), 'accounts', email.split('@')[0])
    os.umask(0o077)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    target = os.path.join(folder, 'token')
    with open(os.path.expanduser(flags['token_file']), 'rb') as source, open(target, 'wb') as dest:
        dest.write(source.read().strip() + b'\n')
    os.chmod(target, 0o600)
    entry = next((a for a in cfg['accounts'] if a['email'] == email), None)
    if entry is None:
        entry = {'email': email}
        position = len(cfg['accounts'])
        if flags['before']:
            position = cfg['accounts'].index(find(cfg, flags['before']))
        cfg['accounts'].insert(position, entry)
    entry.update({'token_file': target, 'account_uuid': flags['account_uuid'], 'organization_uuid': flags['organization_uuid']})
    entry.setdefault('caps', {}).update(flags['caps'])
    config.save(cfg)
    out('%s is #%d of %d. Token copied to %s' % (email, cfg['accounts'].index(entry) + 1, len(cfg['accounts']), target))
    return 0


def remove(args):
    if len(args) != 1:
        err('usage: code-router remove EMAIL')
        return 2
    cfg = config.load()
    account = find(cfg, args[0])
    cfg['accounts'].remove(account)
    config.save(cfg)
    out('%s removed from the list. Its token file was kept.' % account['email'])
    return 0


def seed(args):
    """Record a quota reading the router could not have seen itself. No request goes out."""
    if len(args) < 3 or args[1].lower() not in QUOTAS:
        err('usage: code-router seed EMAIL 5h|weekly|fable PERCENT [EPOCH_SECONDS | in 2h | never]')
        return 2
    cfg = config.load()
    account = find(cfg, args[0])
    window = QUOTAS[args[1].lower()]
    now = int(time.time())
    when = args[3] if len(args) > 3 else 'never'
    span = re.match(r'^in (\d+)([smhd])$', when)
    if when.isdigit():
        resets_at = int(when)
    elif span:
        resets_at = now + int(span.group(1)) * {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[span.group(2)]
    elif when == 'never':
        resets_at = now + 10 * 365 * 86400
    else:
        err('code-router: the reset time is epoch seconds, "in 2h" or "never"')
        return 2
    Store(config.state_path()).seed(account['email'], window, float(args[2].rstrip('%')) / 100.0, resets_at, now)
    out('%s: %s noted as %s%% used, resets %s. The next real reply from that account replaces this note.' % (
        account['email'], quota.label(window), float(args[2].rstrip('%')), 'never' if when == 'never' else time.strftime('%a %d %b %H:%M', time.localtime(resets_at))))
    return 0


def install(args):
    changed = launcher.install()
    for path in changed:
        out('launcher written: %s' % path)
    plain = [str(p) for p in launcher.program_paths() if launcher.state(p) == 'plain']
    for path in plain:
        out('left alone (not a finished install): %s' % path)
    if not changed and not plain:
        out('launcher already in place everywhere')
    return 0


def launcher_check():
    """What the installed launcher would do for a worker Desktop starts now, without starting one."""
    for path in sorted(launcher.program_paths()):
        if not str(path).startswith(os.path.expanduser('~/.config/Claude/')):
            continue
        if launcher.state(path) != 'launcher':
            return False, 'launcher not in place (%s)' % path
        env = {'HOME': os.path.expanduser('~'), 'PATH': '/usr/bin:/bin', 'ANTHROPIC_BASE_URL': 'https://api.anthropic.com', 'CCD_LAUNCHER_DRY_RUN': '1'}
        if os.environ.get('CCD_ROUTER_CONFIG'):
            env['CCD_ROUTER_CONFIG'] = os.environ['CCD_ROUTER_CONFIG']
        run = subprocess.run([str(path), '--version'], env=env, capture_output=True, text=True, timeout=60)
        line = run.stdout.strip().splitlines()[-1] if run.stdout.strip() else ''
        seen = health()
        proxied = bool(seen) and 'via_proxy=yes ' in line and bool((seen.get('proxy') or {}).get('url'))
        good = bool(seen) and (proxied or ('request_address=%s ' % seen['base_url']) in line and line.endswith('router_key_header=set'))
        return good, line or ('launcher printed nothing (exit %s)' % run.returncode)
    return False, 'no Desktop worker program found'


def workers():
    """Desktop Code workers: (pid, request address, account email, started through the launcher). A worker that
    sends its requests through the local proxy has the proxy's address here: that is its way to the router."""
    found = []
    live = os.path.expanduser('~/.config/Claude/claude-code/')
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        try:
            exe = os.readlink('/proc/%s/exe' % entry)
            via_launcher = os.path.basename(exe) == 'claude.real'
            if not via_launcher and not (exe.startswith(live) and os.path.basename(exe) == 'claude'):
                continue
            with open('/proc/%s/environ' % entry, 'rb') as handle:
                items = handle.read().split(b'\0')
        except OSError:
            continue
        base = via = email = None
        for item in items:
            if item.startswith(b'ANTHROPIC_BASE_URL='):
                base = item.split(b'=', 1)[1].decode('utf-8', 'replace')
            elif item.startswith(b'HTTPS_PROXY='):
                via = item.split(b'=', 1)[1].decode('utf-8', 'replace')
            elif item.startswith(b'CLAUDE_CODE_USER_EMAIL='):
                email = item.split(b'=', 1)[1].decode('utf-8', 'replace')
        found.append((int(entry), via or base, email, via_launcher))
    return found


def proxy_answers(url):
    try:
        parts = urllib.parse.urlsplit(url)
        with socket.create_connection((parts.hostname, parts.port or 80), timeout=1.5):
            return True
    except (OSError, ValueError):
        return False


def proxy_env(args):
    """The environment a worker needs to send its requests through the router's local proxy; nothing when the proxy
    is not answering. The launcher reads this: with it a session keeps Anthropic's own address, which is what lets
    Remote Control link while routing is on."""
    info = ((health(2.0) or {}).get('proxy') or {})
    url, ca = info.get('url'), info.get('ca')
    if not url or not ca or not os.path.isfile(ca) or not proxy_answers(url):
        return 1
    skip = '127.0.0.1,localhost'
    for line in ('HTTPS_PROXY=%s' % url, 'HTTP_PROXY=%s' % url, 'https_proxy=%s' % url, 'http_proxy=%s' % url, 'NO_PROXY=%s' % skip, 'no_proxy=%s' % skip, 'NODE_EXTRA_CA_CERTS=%s' % ca):
        out(line)
    return 0


def doctor(args):
    cfg = config.load()
    seen = health()
    ok = True
    out('router:      %s' % (('running, version %s' % seen['version']) if seen else 'NOT running; workers go direct to the model service'))
    ok = ok and bool(seen)
    info = (seen or {}).get('proxy') or {}
    out('proxy:       %s' % (('listening at %s for api.anthropic.com (Remote Control stays available while routing is on)' % info['url']) if info.get('url') else
                             'NOT running (a worker then gets the router as its request address, and the session program refuses Remote Control)'))
    key = config.read_access_key()
    out('access key:  %s' % ('present' if key else 'MISSING (any local program could send requests through the router)'))
    ok = ok and bool(key)
    for number, account in enumerate(cfg['accounts'], 1):
        try:
            length = len(config.token(account))
            line = 'credential %d: %s, token file readable (%d characters)' % (number, account['email'], length)
            good = length > 20
        except OSError as e:
            line = 'credential %d: %s, token file unreadable (%s)' % (number, account['email'], e.strerror)
            good = False
        if good and '--check' in args:
            line += '  ' + check(account)
        out(line)
        ok = ok and good
    paths = list(launcher.program_paths())
    if not paths:
        out('launcher:    no Desktop Code worker program found under ~/.config/Claude')
    for path in paths:
        kind = launcher.state(path)
        out('launcher:    %s  %s' % ('in place' if kind == 'launcher' else 'NOT in place (that profile runs the plain program)', path))
        if str(path).startswith(os.path.expanduser('~/.config/Claude/')):
            ok = ok and kind == 'launcher'
    good_hook, line = launcher_check()
    out('launcher run: %s%s' % (line, '' if good_hook else '   A WORKER STARTED NOW WOULD NOT USE THE ROUTER'))
    ok = ok and good_hook
    running = workers()
    if not running:
        out('workers:     none running')
    for pid, base, email, via_launcher in running:
        good = bool(seen) and base in (seen['base_url'].rstrip('/'), (seen.get('proxy') or {}).get('url'))
        base = base + ' (the local proxy, on to the router)' if good and base != seen['base_url'].rstrip('/') else base
        out('workers:     pid %d sends model requests to %s%s%s' % (pid, base, '' if via_launcher else ' (started before the launcher was installed)',
                                                                   '' if good else '   NOT through the router'))
        ok = ok and good
    out('quota pill:  %s' % ('running (pid %d)' % pill_pid() if pill_pid() else 'NOT running (code-router pill start)'))
    out('result:      %s' % ('all good' if ok else 'see the lines above'))
    return 0 if ok else 1


def check(account):
    """One token-count request per credential: free, and it says whether the credential still works."""
    import http.client
    import urllib.parse
    parts = urllib.parse.urlsplit(cfg_upstream())
    conn = http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=20)
    body = json.dumps({'model': 'claude-haiku-5-5', 'messages': [{'role': 'user', 'content': 'hi'}]}).encode()
    headers = {'Authorization': 'Bearer ' + config.token(account), 'anthropic-version': '2023-06-01', 'content-type': 'application/json', 'content-length': str(len(body))}
    try:
        conn.request('POST', '/v1/messages/count_tokens?beta=true', body=body, headers=headers)
        resp = conn.getresponse()
        resp.read()
        org = resp.getheader('anthropic-organization-id')
        conn.close()
    except OSError as e:
        return 'check failed (%s)' % type(e).__name__
    if resp.status == 200:
        return 'credential works (HTTP 200%s)' % (', organisation matches' if org == account.get('organization_uuid') else '')
    return 'credential REFUSED (HTTP %d)' % resp.status


def cfg_upstream():
    return config.load()['upstream']


def show_log(args):
    count = int(args[0]) if args and args[0].isdigit() else 20
    path = config.log_path()
    if not os.path.isfile(path):
        out('no requests logged yet')
        return 0
    with open(path, 'rb') as handle:
        lines = handle.read().splitlines()[-count:]
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue   # a traceback line from the server log
        parts = [time.strftime('%H:%M:%S', time.localtime(entry['t'])), str(entry.get('model') or entry.get('path'))]
        if entry.get('account'):
            parts.append(entry['account'].split('@')[0])
        parts.append(str(entry.get('upstream_status') or entry.get('result')))
        if 'ms' in entry:
            parts.append('%d ms' % entry['ms'])
        if entry.get('passed'):
            parts.append('passed over ' + '; '.join('%s: %s' % (e.split('@')[0], ', '.join(r)) for e, r in entry['passed'].items()))
        out('  '.join(parts))
    return 0


def start(args):
    return 0 if ensure() else 1


def restart(args):
    stop()
    return 0 if ensure() else 1


def halted(args):
    stop()
    return 0


def ensured(args):
    # The launcher reads this command's one output line: the router's address. Never quiet unless asked.
    return 0 if ensure('--quiet' in args) else 1


def pill_pid():
    try:
        pid = int(config.path().with_name('pill.pid').read_text().strip())
    except (OSError, ValueError):
        return None
    try:
        with open('/proc/%d/cmdline' % pid, 'rb') as handle:
            args = handle.read().split(b'\0')
    except OSError:
        return None
    return pid if b'pill' in args else None


def ensure_pill():
    """The pill is running, starting it detached if needed. Returns True when it is."""
    if pill_pid():
        return True
    env = {k: v for k, v in os.environ.items() if k in ('DISPLAY', 'WAYLAND_DISPLAY', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_RUNTIME_DIR', 'XAUTHORITY', 'HOME', 'LANG')}
    if 'HOME' not in env:
        env['HOME'] = os.path.expanduser('~')
    env['PATH'] = '/usr/bin:/bin'
    if 'DISPLAY' not in env and 'WAYLAND_DISPLAY' not in env:
        return False
    if os.environ.get('CCD_ROUTER_CONFIG'):
        env['CCD_ROUTER_CONFIG'] = os.environ['CCD_ROUTER_CONFIG']
    log_file = config.path().with_name('pill.log')
    os.umask(0o077)
    with open(log_file, 'a') as handle:
        subprocess.Popen([PYTHON, '-I', os.path.join(PACKAGE, 'run.py'), 'pill'], stdin=subprocess.DEVNULL, stdout=handle, stderr=handle,
                         start_new_session=True, cwd=PACKAGE, env=env)
    for _ in range(40):
        time.sleep(0.1)
        if pill_pid():
            return True
    return False


def stop_pill():
    pid = pill_pid()
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


def rotate_key(args):
    """A new access key. Workers already running keep the old one until Desktop restarts."""
    current = config.access_key_path()
    os.umask(0o077)
    if current.is_file():
        os.replace(current, current.with_name('access-key.previous'))
    else:
        config.ensure_access_key()
    ok = ensure(True)
    out('Access key replaced; the old one stays valid for workers already running. After Claude Desktop has been '
        'restarted once, run: code-router drop-old-key' if ok else 'code-router: the router did not come back with the new key; see router.log')
    return 0 if ok else 1


def drop_old_key(args):
    """Stop accepting the access key from before the last rotation (restarts the router)."""
    previous = config.access_key_path().with_name('access-key.previous')
    if previous.is_file():
        os.remove(previous)
    stop()
    ok = ensure(True)
    out('Only the current access key is accepted now.' if ok else 'code-router: the router did not come back; see router.log')
    return 0 if ok else 1


def pill(args):
    from . import pill as pill_module
    if args[:1] == ['stop']:
        stop_pill()
        return 0
    if args[:1] == ['start']:
        with config.guard('ensure'):
            started = ensure_pill()
        if started:
            out('quota pill running (pid %d)' % pill_pid())
            return 0
        err('code-router: the pill did not start; see %s' % config.path().with_name('pill.log'))
        return 1
    return pill_module.run(demo='--demo' in args)


def update(args):
    from . import updater                   # only when asked for: it pulls in the whole update machinery
    return updater.main(args)


COMMANDS = {'pill': pill, 'rotate-key': rotate_key, 'drop-old-key': drop_old_key, 'status': show_status, 'set': set_cap, 'list': show_list, 'add': add, 'remove': remove, 'ensure': ensured,
            'start': start, 'stop': halted, 'restart': restart, 'install': install, 'doctor': doctor, 'log': show_log, 'seed': seed, 'serve': serve,
            'proxy-env': proxy_env, 'update': update}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    command = argv[0] if argv else 'status'
    if command in ('help', '-h', '--help'):
        out(__doc__.strip())
        return 0
    if command not in COMMANDS:
        err('code-router: unknown command "%s"\n%s' % (command, __doc__.strip()))
        return 2
    try:
        return COMMANDS[command](argv[1:])
    except (ValueError, TypeError, KeyError, AttributeError, OSError) as e:
        err('code-router: %s' % e)
        return 1
    except KeyboardInterrupt:
        return 130
