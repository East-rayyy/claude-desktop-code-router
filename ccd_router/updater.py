"""Check stable Claude Desktop candidates without changing the installed package.

Use `code-router update` for a check with desktop notifications, or `code-router update check`
for the individual preflight results. `status` shows the saved result and `target VERSION|stable`
sets the candidate. A passing preflight does not certify a signed-in Desktop upgrade.
The installer and timer activation are held until that compatibility and the safe update window
are verified. No Desktop process is stopped or restarted by these checks.
"""

import contextlib
import fcntl
import getpass
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import __version__, canary, cli, config, desktop, feed, launcher, preflight, profile

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TARGET = '18.19841.1'                 # the first candidate is tested on purpose; then "stable"
STATE = config.path().with_name('updater.json')
LOG = config.path().with_name('updater.log')
SNAPSHOTS = config.path().with_name('updater-snapshots')
KEEP_SNAPSHOTS = 3
HELPER = '/usr/local/sbin/claude-desktop-update-install'
HELPER_SOURCE = ROOT / 'helpers/claude-desktop-update-install'
RULE = '/etc/sudoers.d/claude-desktop-update'
UNIT = 'claude-desktop-update'
# A post-install smoke test cannot authorize an install under the current requirements.
INSTALL_BLOCK = ('Signed-in compatibility has not been verified before installation, and Desktop launch '
                 'is not locked out during the package transaction.')
MARKERS = ('NOT ', 'A WORKER STARTED NOW WOULD NOT', 'REFUSED', 'check failed', 'MISSING', 'unreadable', 'NOT through')
NEEDED = ('bwrap', 'unshare', 'Xvfb', 'xdotool', 'gdbus', 'visudo')     # what the updater runs besides apt and dpkg


def out(text=''):
    sys.stdout.write(text + '\n')


# ---- bookkeeping -----------------------------------------------------------------------------------------

def load():
    try:
        state = json.loads(STATE.read_text())
    except (OSError, ValueError):
        state = {}
    return state if isinstance(state, dict) else {}


def save(state):
    os.umask(0o077)
    STATE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = STATE.with_name(STATE.name + '.tmp')
    temporary.write_text(json.dumps(state, indent=1) + '\n')
    os.replace(temporary, STATE)


def log(text):
    """One line in the updater's own log, and on the screen when it runs by hand."""
    line = '%s %s' % (time.strftime('%Y-%m-%d %H:%M:%S'), text)
    print(line, flush=True)
    try:
        if LOG.is_file() and LOG.stat().st_size > 1024 * 1024:
            keep = LOG.read_text(errors='replace')[-200 * 1024:]
            LOG.write_text(keep[keep.find('\n') + 1:])
        with LOG.open('a') as handle:
            handle.write(line + '\n')
    except OSError:
        pass


def short(detail, limit=300):
    text = detail if isinstance(detail, str) else json.dumps(detail)
    return text if len(text) <= limit else text[:limit - 1] + '…'


def notify(state, topic, title, body, urgency='normal'):
    """A desktop notification in the user's session. One of the same topic replaces what an earlier run left,
    so an alert that stands comes back on every run without piling up. Returns whether it was shown."""
    env = desktop.session_environment()
    env['PATH'] = '/usr/bin:/bin'
    if not env.get('DBUS_SESSION_BUS_ADDRESS') or not (env.get('DISPLAY') or env.get('WAYLAND_DISPLAY')):
        return False
    identifiers = state.get('notifications', {})
    command = ['/usr/bin/gdbus', 'call', '--session', '--dest', 'org.freedesktop.Notifications',
               '--object-path', '/org/freedesktop/Notifications', '--method', 'org.freedesktop.Notifications.Notify',
               'Claude Desktop', str(identifiers.get(topic, 0)), 'claude-desktop', title, body, '[]',
               "{'urgency': <byte %d>}" % {'low': 0, 'normal': 1, 'critical': 2}[urgency],
               '0' if urgency == 'critical' else '3600000']
    try:
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return False
    found = re.search(r'(\d+),?\s*\)', result.stdout)
    if result.returncode == 0 and found:
        identifiers = state.setdefault('notifications', {})
        identifiers[topic] = int(found.group(1))
        return True
    try:                                               # no way to replace: show it on its own
        return subprocess.run(['/usr/bin/notify-send', '--app-name', 'Claude Desktop', '--urgency', urgency, title, body],
                              env=env, capture_output=True, timeout=15).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def report(state, outcome, code, title=None, body='', urgency='normal', topic=None):
    """Remember how a run ended, tell the user when there is something to tell, and give the exit code."""
    if state.get('status') != outcome:
        state['status_since'] = int(time.time())
    state['status'] = outcome
    alerted = bool(title) and notify(state, topic, title, body, urgency)
    state['last_run'] = {'at': int(time.time()), 'outcome': outcome, 'alerted': alerted, 'message': (title or '') + ('\n' + body if body and title else '')}
    save(state)
    log('run ended: %s%s' % (outcome, ' (alerted)' if alerted else ''))
    return outcome, code


# ---- 1. health -------------------------------------------------------------------------------------------

def routing_mode():
    """'router', or the name of the fixed account the launcher was switched to on purpose."""
    try:
        return (Path('~/.config/claude-code-account-router/setting').expanduser().read_text().strip() or 'router')
    except OSError:
        return 'router'


def health():
    """What is not working right now, one line each; empty when everything is."""
    if routing_mode() != 'router':
        return ['launcher not in place: %s' % path for path in launcher.program_paths() if launcher.state(path) != 'launcher']
    cli.ensure(True)                     # the router and the pill are meant to be running: start them if they are down
    shown = io.StringIO()
    with contextlib.redirect_stdout(shown):
        cli.doctor(['--check'])
    problems = [line.strip() for line in shown.getvalue().splitlines() if any(marker in line for marker in MARKERS)]
    if not desktop.graphical_session():
        problems = [line for line in problems if not line.startswith('quota pill')]     # nothing can show a pill without a screen
    return problems


# ---- 2 to 4 ----------------------------------------------------------------------------------------------

def candidate(state):
    """(the version to move to, or None when there is nothing newer; everything the signed stable feed offers)."""
    with tempfile.TemporaryDirectory(prefix='ccd-feed-') as folder:
        entries = feed.stable_packages(folder)
        return feed.choose(entries, str(state.get('target') or DEFAULT_TARGET).strip(), feed.installed_version()), entries


def unreachable(state, message):
    state['feed_failures'] = (state.get('feed_failures') or 0) + 1
    return report(state, 'cannot check for updates', 2, 'Claude Desktop: cannot check for updates', message, 'normal', 'feed')


def gate_and_turn(state, installed, version, entries, again=False):
    """'' when the candidate may be installed, otherwise why it is held. Runs what has not run yet for this
    candidate and remembers the outcome, so later runs do not repeat it."""
    key = '%s to %s, router %s, package %s' % (installed, version, __version__, entries[version][1])
    gate = None if again else state.get('gate')
    if not gate or gate.get('for') != key or not gate.get('passed'):
        package = feed.obtain_package(version, entries[version])
        log('offline gate for Claude Desktop %s' % version)
        results = []
        learned = preflight.run(version, package, results)
        failed = [row for row in results if not row['ok']]
        gate = {'for': key, 'passed': not failed, 'at': int(time.time()), 'worker': (learned['worker'] or (None,))[0],
                'worker_changed': bool(learned['worker_changed']), 'turn': None, 'turn_detail': None,
                'results': [{'name': row['name'], 'ok': row['ok'], 'detail': short(row['detail'])} for row in results]}
        state['gate'] = gate
        save(state)
        if failed:
            return '; '.join('%s: %s' % (row['name'], short(row['detail'], 160)) for row in failed)
    if gate.get('worker_changed') and gate.get('turn') != 'pass':
        log('one real turn with Code worker %s' % gate['worker'])
        ok, turn = canary.run(feed.obtain_worker(gate['worker']))
        gate.update(turn='pass' if ok else 'failed',
                    turn_detail=None if ok else '; '.join(turn.get('problems') or [str(turn.get('problem'))]))
        state['gate'] = gate
        if not ok:
            return 'real turn: %s' % gate['turn_detail']
    return ''


# ---- 5. the window ---------------------------------------------------------------------------------------

def privileged(*args, timeout=2400):
    """Run the root helper and return what it reported. Never asks for a password, never waits for one."""
    if not os.path.exists(HELPER) or not os.path.exists(RULE):
        return {'result': 'unavailable', 'reason': 'the install helper and its sudo rule are not installed (run: code-router update setup)'}
    try:
        run = subprocess.run(['/usr/bin/sudo', '-n', HELPER, *args], env={'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'},
                             capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        # A caller timeout does not establish that the privileged package transaction stopped.
        return {'result': 'indeterminate', 'reason': 'the install helper did not answer in time'}
    line = next((row for row in run.stdout.splitlines() if row.startswith('{')), None)
    if line:
        try:
            return json.loads(line)
        except ValueError:
            pass
    reason = (run.stderr.strip().splitlines() or ['exit %s' % run.returncode])[-1]
    return {'result': 'unavailable' if run.returncode == 1 else 'failed', 'reason': reason[:200]}


def closed_and_staying_closed(seconds=6):
    """Desktop is closed now, still is a few seconds later, and nothing of it has been working just now."""
    return (not desktop.running() and not desktop.writing(60)
            and not desktop.wait_until(desktop.running, seconds, 2.0))


def worker_version():
    """The Code worker version Desktop is using now."""
    newest = None
    for path in (profile.PROFILE / 'claude-code').glob('*/*/claude.real'):
        if newest is None or feed.compare_versions(path.parent.parent.name, newest) > 0:
            newest = path.parent.parent.name
    return newest


def snapshot_of(job):
    return Path(job['snapshot']) / 'profile'


def start_update(state, previous, version):
    """Desktop is closed: copy the profile's state aside, install `version`, then check it with the real profile."""
    log('moving Claude Desktop from %s to %s' % (previous, version))
    notify(state, 'progress', 'Claude Desktop: updating to %s' % version,
           'It stays closed for about three minutes while the new version is installed and checked. Please leave it closed.', 'normal')
    folder = SNAPSHOTS / ('%d-%s-to-%s' % (int(time.time()), previous, version))
    before = profile.facts()
    files, size = profile.snapshot(folder / 'profile')
    (folder / 'update.json').write_text(json.dumps({'from': previous, 'to': version, 'at': int(time.time()), 'files': files, 'bytes': size,
                                                    'conversations': len(before['sessions']), 'pinned': len(before['pinned']), 'panes': len(before['panes'])}, indent=1))
    job = {'from': previous, 'to': version, 'snapshot': str(folder), 'stage': 'installing', 'started': int(time.time())}
    state['unfinished'] = job
    save(state)
    outcome = privileged('install', version)
    if outcome.get('result') == 'indeterminate':
        job['stage'] = 'indeterminate'
        return report(state, 'the install outcome is unknown', 2, 'Claude Desktop: install outcome unknown',
                      'The helper timed out and may still be running. The recovery record was kept; '
                      'the candidate has not been verified.', 'critical', 'unfinished')
    job['stage'] = 'installed'
    if outcome.get('result') == 'refused' and outcome.get('code') == 5:
        # Claude Desktop was opened while the package was being fetched. Nothing of the update is in the
        # machine, so this is not a failed candidate: it is tried again the next time Desktop is closed.
        state.pop('unfinished', None)
        return report(state, 'the update waits for Claude Desktop to be closed', 0,
                      'Claude Desktop: the update to %s waits' % version,
                      'Claude Desktop was opened while the package was being fetched, so nothing was installed. '
                      'The update is tried again the next time Claude Desktop is closed.', 'normal', 'held-off')
    if outcome.get('result') == 'refused':
        state.pop('unfinished', None)
        return report(state, 'the install helper refused', 2, 'Claude Desktop: the update to %s was refused' % version,
                      '%s' % (outcome.get('reason') or 'the install helper refused'), 'critical', 'helper')
    if feed.installed_state() != (version, True):
        state.pop('unfinished', None)
        state.setdefault('rejected', {})[version] = {'reason': 'the package could not be installed: %s' % (outcome.get('reason') or outcome.get('result')),
                                                     'at': int(time.time())}
        return report(state, 'the update could not be installed', 2, 'Claude Desktop: the update to %s could not be installed' % version,
                      '%s Claude Desktop is on version %s.' % (outcome.get('reason') or outcome.get('result'), feed.installed_version()), 'critical', 'install')
    return check_installed(state, job)


def check_installed(state, job):
    """The version of `job` is installed and has not been checked with the real profile yet."""
    if not closed_and_staying_closed():
        # Claude Desktop was opened while the package was being installed. It is running the new version
        # already, and it stays that way: the check happens the next time Desktop is closed.
        state['unfinished'] = job
        return report(state, 'an update is half done; waiting for Claude Desktop to close', 2,
                      'Claude Desktop: %s is installed but not yet checked' % job['to'],
                      'Claude Desktop was opened while the update was being installed, so the check waits for the next time '
                      'it is closed. If anything behaves strangely, tell the updater: code-router update rollback', 'normal', 'unfinished')
    before = profile.facts(snapshot_of(job)) if snapshot_of(job).is_dir() else profile.facts()
    log('Claude Desktop %s is installed; checking it with the real profile' % job['to'])
    try:
        ok, checks, _ = desktop.verify(before)
    except desktop.DesktopError as error:
        ok, checks = False, [{'name': 'check', 'ok': False, 'detail': str(error)}]
    for row in checks:
        log('  %-16s %s  %s' % (row['name'], 'pass' if row['ok'] else 'FAIL', short(row['detail'], 200)))
    if ok and feed.installed_state() == (job['to'], True):
        state.pop('unfinished', None)
        state.pop('gate', None)
        state.get('rejected', {}).pop(job['to'], None)          # it worked this time
        state['last_update'] = {'from': job['from'], 'to': job['to'], 'at': int(time.time()), 'snapshot': job['snapshot'],
                                'checks': [{'name': row['name'], 'ok': row['ok'], 'detail': short(row['detail'], 200)} for row in checks]}
        report(state, 'updated to %s and verified' % job['to'], 0, 'Claude Desktop was updated to %s and checked' % job['to'],
               'Sign-in, conversations and panes, routing, Remote Control and one real turn all work. It is closed, as you left it. '
               'To go back: code-router update rollback', 'normal', 'updated')
        prune()
        return 'updated to %s and verified' % job['to'], 0
    return put_back(state, job, [row for row in checks if not row['ok']])


def put_back(state, job, failed):
    """A check failed on the new version: the previous version back, the profile state of before the update
    back, and that checked too."""
    why = '; '.join('%s: %s' % (row['name'], short(row.get('detail', ''), 160)) for row in failed)
    job.update(stage='rollback', reason=why)
    state['unfinished'] = job
    if desktop.running():
        return report(state, 'an update is half done; waiting for Claude Desktop to close', 2,
                      'Claude Desktop: the update to %s failed a check' % job['to'],
                      '%s\nClose Claude Desktop so the updater can put %s back.' % (why, job['from']), 'critical', 'unfinished')
    log('a check failed on %s; putting %s back' % (job['to'], job['from']))
    outcome = privileged('install', job['from'])
    if outcome.get('installed') != job['from'] or outcome.get('installed_ok') is False:
        return report(state, 'the previous version could not be put back', 2, 'Claude Desktop needs attention',
                      'The update to %s failed a check (%s), and %s could not be put back: %s'
                      % (job['to'], why, job['from'], outcome.get('reason') or outcome.get('result')), 'critical', 'unfinished')
    restored = profile.restore(snapshot_of(job)) if snapshot_of(job).is_dir() else None
    try:
        ok, checks, _ = desktop.verify(profile.facts())
    except desktop.DesktopError as error:
        ok, checks = False, [{'name': 'check', 'ok': False, 'detail': str(error)}]
    state.pop('unfinished', None)
    state.pop('gate', None)
    state.setdefault('rejected', {})[job['to']] = {'reason': why, 'at': int(time.time())}
    state['last_rollback'] = {'from': job['to'], 'to': job['from'], 'at': int(time.time()), 'reason': why, 'verified': ok,
                              'restored': restored, 'snapshot': job['snapshot']}
    if ok:
        report(state, 'rolled back from %s' % job['to'], 2, 'Claude Desktop: the update to %s was undone' % job['to'],
               'A check failed on the new version, so Claude Desktop is on %s again with everything of before the update:\n%s\n'
               'It will not be tried again on its own. To try it again: code-router update retry' % (job['from'], why), 'critical', 'rejected')
    else:
        report(state, 'rolled back from %s, and %s fails checks' % (job['to'], job['from']), 2, 'Claude Desktop needs attention',
               'The update to %s failed a check and was undone, but %s now fails too: %s\nThe profile as it was before the update is kept in %s'
               % (job['to'], job['from'], ', '.join(row['name'] for row in checks if not row['ok']) or 'it could not be started', job['snapshot']),
               'critical', 'rejected')
    prune()
    return 'rolled back from %s' % job['to'], 2


def resume(state):
    """Finish what an interrupted run left (the machine slept or restarted in the middle). Returns None when
    there was nothing, otherwise (outcome, exit code)."""
    job = state.get('unfinished')
    if not job:
        return None
    if job['stage'] == 'indeterminate':
        return report(state, 'the install outcome is unknown', 2, 'Claude Desktop: install outcome unknown',
                      'The recovery record is intact. Confirm the helper has stopped before attempting recovery.',
                      'critical', 'unfinished')
    now, now_ok = feed.installed_state()
    if now not in (job['from'], job['to']):
        state.pop('unfinished', None)                # something else changed the package; nothing of this move is left
        return None
    if not now_ok:
        return put_back(state, job, [{'name': 'package', 'ok': False, 'detail': 'dpkg does not report Claude Desktop as fully installed'}])
    if now == job['from'] and job['stage'] != 'rollback':
        state.pop('unfinished', None)                # nothing of the move stayed
        return None
    if not closed_and_staying_closed():
        return report(state, 'an update is half done; waiting for Claude Desktop to close', 2, 'Claude Desktop: an update to %s is half done' % job['to'],
                      'Close Claude Desktop so the updater can finish: it %s.' % ('puts %s back' % job['from'] if job['stage'] == 'rollback'
                                                                                    else 'checks the new version'), 'critical', 'unfinished')
    if not desktop.graphical_session():
        return report(state, 'an update is half done; waiting for a desktop session', 0)
    if job['stage'] == 'rollback':
        return put_back(state, job, [{'name': 'earlier check', 'ok': False, 'detail': job.get('reason', '')}])
    return check_installed(state, job)


def prune():
    """Old snapshots and downloads go. What is installed now and the newest snapshots stay."""
    try:
        versions, workers = {feed.installed_version()}, {worker_version()}
    except feed.FeedError:
        return                                          # dpkg did not answer; keeping everything is safe
    for path in feed.cache_dir().glob('packages/*.deb'):
        if path.name[len(feed.PACKAGE) + 1:-len('_amd64.deb')] not in versions:
            path.unlink(missing_ok=True)
    for path in feed.cache_dir().glob('worker-*'):
        if path.name[len('worker-'):] not in workers:
            shutil.rmtree(path, ignore_errors=True)
    try:
        folders = sorted((folder for folder in SNAPSHOTS.glob('*-to-*')), key=lambda folder: folder.name.split('-')[0])
    except OSError:
        return
    for folder in folders[:-KEEP_SNAPSHOTS]:
        shutil.rmtree(folder, ignore_errors=True)


# ---- one run ---------------------------------------------------------------------------------------------

def one_run(state, retry=False):
    started = time.time()
    for key, value in desktop.session_environment().items():
        os.environ.setdefault(key, value)
    try:
        if state.get('unfinished'):
            return report(state, 'an unfinished update needs attention', 2, 'Claude Desktop: unfinished update',
                          'The recovery record has been kept. ' + INSTALL_BLOCK, 'critical', 'unfinished')
        installed = feed.installed_version()
        state['installed'] = installed
        problems = health()
        if problems:
            log('not working now: ' + ' | '.join(problems))
            return report(state, 'something is not working', 2, 'Claude Desktop: something is not working',
                          'Nothing is updated until this is fine:\n' + '\n'.join(problems[:5]), 'critical', 'unhealthy')
        try:
            version, entries = candidate(state)
        except feed.FeedError as error:
            return unreachable(state, str(error))
        state['feed_failures'] = 0
        if version is None:
            return report(state, 'up to date (%s)' % installed, 0)
        rejected = (state.get('rejected') or {}).get(version)
        if rejected and not retry:
            return report(state, 'the update to %s was undone' % version, 2, 'Claude Desktop: the update to %s was undone' % version,
                          '%s\nIt will not be tried again on its own. To try it again: code-router update retry' % rejected.get('reason'), 'normal', 'rejected')
        try:
            held = gate_and_turn(state, installed, version, entries, again=retry)
        except feed.Unreachable as error:
            return unreachable(state, str(error))
        except feed.FeedError as error:
            held = 'the candidate could not be prepared: %s' % error
        if held:
            return report(state, 'the update to %s is held' % version, 2, 'Claude Desktop: the update to %s is on hold' % version,
                          'It is not installed, because a check did not pass:\n%s' % held, 'normal', 'held')
        return report(state, 'preflight passed; installation held', 2,
                      'Claude Desktop %s: installation held' % version, INSTALL_BLOCK, 'normal', 'held')
    finally:
        state['last_run_seconds'] = round(time.time() - started)


# ---- the commands ----------------------------------------------------------------------------------------

def status(args):
    state = load()
    installed = feed.installed_version()
    gate = state.get('gate') or {}
    out('Claude Desktop %s is installed. Check target: %s.' % (installed, state.get('target') or DEFAULT_TARGET))
    out('Installation held: ' + INSTALL_BLOCK)
    out('Last run: %s' % (time.strftime('%a %d %b %H:%M', time.localtime((state.get('last_run') or {}).get('at') or 0))
                          + ', ' + state['last_run']['outcome'] if state.get('last_run') and state['last_run'].get('outcome') else 'none yet'))
    if 'is ready;' in (state.get('last_run') or {}).get('outcome', ''):
        out('The earlier ready message is superseded by the installation hold above.')
    if gate:
        out('Candidate %s: offline gate %s' % (gate['for'].split(' to ')[1].split(',')[0], 'passed' if gate.get('passed') else 'held'))
        for row in gate.get('results') or []:
            out('   %-14s %s  %s' % (row['name'], 'pass' if row['ok'] else 'HOLD', row['detail']))
        if gate.get('worker_changed'):
            out('   %-14s %s  %s' % ('real turn', 'pass' if gate.get('turn') == 'pass' else 'HOLD', gate.get('turn_detail') or 'not run yet'))
    for version, note in sorted((state.get('rejected') or {}).items()):
        out('Not tried again on its own: %s (%s)' % (version, note.get('reason')))
    if state.get('unfinished'):
        out('Half done: moving from %s to %s (%s)' % (state['unfinished']['from'], state['unfinished']['to'], state['unfinished']['stage']))
    last = state.get('last_update')
    if last:
        out('Last update: %s to %s, %s' % (last['from'], last['to'], time.strftime('%a %d %b %H:%M', time.localtime(last['at']))))
    helper = privileged('check', installed, timeout=30)
    if helper.get('result') == 'checked':
        stale = HELPER_SOURCE.is_file() and Path(HELPER).is_file() and feed.digest(HELPER) != feed.digest(HELPER_SOURCE)
        out('Install helper: installed, and its sudo rule works%s' % (' (differs from this folder; run: code-router update setup)' if stale else ''))
    else:
        out('Install helper: %s %s' % (helper.get('result'), helper.get('reason') or ''))
    enabled = subprocess.run(['/usr/bin/systemctl', '--user', 'is-enabled', UNIT + '.timer'], capture_output=True, text=True).stdout.strip()
    active = subprocess.run(['/usr/bin/systemctl', '--user', 'is-active', UNIT + '.timer'], capture_output=True, text=True).stdout.strip()
    out('Timer: %s, %s' % (enabled or 'not installed', active or 'not running'))
    return 0


def check(args):
    """The offline gate and the real turn, now, check by check. Nothing is installed."""
    state = load()
    installed = feed.installed_version()
    try:
        version, entries = candidate(state)
    except feed.FeedError as error:
        out('The update feed could not be read: %s' % error)
        return 1
    if version is None:
        out('Claude Desktop %s is what the target names; there is nothing newer to check.' % installed)
        return 0
    out('Candidate: Claude Desktop %s (installed: %s)' % (version, installed))
    try:
        held = gate_and_turn(state, installed, version, entries, again=True)
    except feed.FeedError as error:
        out('The candidate could not be prepared: %s' % error)
        return 1
    for row in state['gate']['results']:
        out('  %-14s %s  %s' % (row['name'], 'pass' if row['ok'] else 'HOLD', row['detail']))
    if state['gate'].get('worker_changed'):
        out('  %-14s %s  %s' % ('real turn', 'pass' if state['gate'].get('turn') == 'pass' else 'HOLD', state['gate'].get('turn_detail') or 'passed'))
    out(held or 'Preflight passed. Installation remains held: ' + INSTALL_BLOCK)
    return 2


def retry(args):
    """Give a candidate that was undone another chance, now. With a version, only that one; without, the
    newest that was undone."""
    state = load()
    undone = state.get('rejected') or {}
    if len(args) > 1 or (args and args[0] not in undone):
        out('Undone and able to be tried again: %s' % (', '.join(sorted(undone)) or 'none'))
        return 2 if not undone else 0
    for version in [args[0]] if args else sorted(undone, key=feed.by_version)[-1:]:
        undone.pop(version, None)
    state.pop('gate', None)
    return one_run(state, retry=True)[1]


def target(args):
    if len(args) != 1 or not (args[0] == 'stable' or feed.VERSION.fullmatch(args[0])):
        out('usage: code-router update target VERSION      (or "stable": the newest in the stable feed)')
        return 2
    state = load()
    state.update(target=args[0])
    state.pop('gate', None)
    save(state)
    out('The updater now moves to %s.' % args[0])
    return 0


def rollback(args):
    """The version from before the last update, back now. Desktop must be closed."""
    state = load()
    last = state.get('last_update') or {}
    previous, snapshot = last.get('from'), last.get('snapshot')
    if not previous:
        out('Nothing to put back: the updater has not made an update yet.')
        return 1
    if desktop.running():
        out('Claude Desktop is running. Close it first; nothing was changed.')
        return 1
    restore = '--restore-profile' in args
    if restore and not (Path(snapshot) / 'profile').is_dir():
        out('The profile state of before the update is no longer kept (%s).' % snapshot)
        return 1
    outcome = privileged('install', previous)
    if outcome.get('installed') != previous or outcome.get('installed_ok') is False:
        out('Could not put %s back: %s' % (previous, outcome.get('reason') or outcome.get('result')))
        return 1
    kept = profile.restore(Path(snapshot) / 'profile') if restore else None
    try:
        ok, checks, _ = desktop.verify(profile.facts())
    except desktop.DesktopError as error:
        ok, checks = False, [{'name': 'check', 'ok': False, 'detail': str(error)}]
    for row in checks:
        out('  %-16s %s  %s' % (row['name'], 'pass' if row['ok'] else 'FAIL', row['detail']))
    state['last_rollback'] = {'from': last.get('to'), 'to': previous, 'at': int(time.time()), 'reason': 'asked for by hand', 'verified': ok, 'restored': kept}
    state.pop('gate', None)
    save(state)
    prune()
    out('Claude Desktop is on %s again%s. %s' % (previous, ' with the profile state of before the update' if restore else '',
                                                'Everything checks out; it is closed, as it was found.' if ok else 'Some checks did not pass (above).'))
    return 0 if ok else 1


def setup(args):
    """One time: the root helper, its passwordless sudo rule, the timer. Asks for the password once."""
    if not HELPER_SOURCE.is_file():
        out('%s is missing from the router folder' % HELPER_SOURCE)
        return 1
    missing = [tool for tool in NEEDED if not shutil.which(tool)]
    if missing:
        out('Not installed, and needed by the updater: %s   (sudo apt install bubblewrap xvfb xdotool libglib2.0-bin sudo)' % ', '.join(missing))
        return 1
    state = load()
    with tempfile.TemporaryDirectory(prefix='ccd-update-setup-') as name:
        staged = Path(name)
        shutil.copyfile(HELPER_SOURCE, staged / HELPER_SOURCE.name)
        (staged / HELPER_SOURCE.name).chmod(0o755)
        rule = staged / 'sudoers'
        rule.write_text('%s ALL=(root) NOPASSWD: %s *\n' % (getpass.getuser(), HELPER))
        looked = subprocess.run(['/usr/sbin/visudo', '-cf', str(rule)], capture_output=True, text=True)
        if looked.returncode != 0:
            out('The sudo rule did not validate, nothing installed: %s' % looked.stderr.strip())
            return 1
        script = ('set -e; install -d -o root -g root -m 0755 /usr/local/sbin /var/lib/claude-desktop-updater; '
                  'install -o root -g root -m 0755 %s %s; visudo -cf %s; install -o root -g root -m 0440 %s %s'
                  % (shlex.quote(str(staged / HELPER_SOURCE.name)), HELPER, shlex.quote(str(rule)), shlex.quote(str(rule)), RULE))
        environment = {key: os.environ[key] for key in ('SUDO_ASKPASS', 'DISPLAY', 'WAYLAND_DISPLAY', 'XDG_RUNTIME_DIR',
                                                        'DBUS_SESSION_BUS_ADDRESS', 'XAUTHORITY', 'HOME', 'PATH') if os.environ.get(key)}
        out('The password is asked for once, to install the helper and its sudo rule.')
        done = subprocess.run(['/usr/bin/sudo', '-A', '--', '/bin/sh', '-c', script], env=environment)
        if done.returncode != 0:
            out('Nothing installed: the password was not given, or the step failed.')
            return 1
    write_units()
    looked = privileged('check', feed.installed_version(), timeout=30)
    ok = looked.get('result') == 'checked'
    out('Install helper: %s' % ('installed, and its sudo rule works' if ok else '%s %s' % (looked.get('result'), looked.get('reason') or '')))
    out('The timer is written but left off. After the first update has been watched from start to end, switch it'
        ' on with: code-router update on')
    save(state)
    return 0 if ok else 1


def write_units():
    """Write the user units for the check (a run may have to wait out a Code pane that is working, so it gets
    more than the usual time)."""
    folder = Path('~/.config/systemd/user').expanduser()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / (UNIT + '.service')).write_text(
        '[Unit]\nDescription=Claude Desktop stable update check (code-router update)\n\n'
        '[Service]\nType=oneshot\nExecStart=/usr/bin/python3 -I %s update\nTimeoutStartSec=100min\nNice=10\nIOSchedulingClass=idle\n'
        % shlex.quote(str(ROOT / 'run.py')))
    (folder / (UNIT + '.timer')).write_text(
        '[Unit]\nDescription=Check for a Claude Desktop stable update every 30 minutes\n\n'
        '[Timer]\nOnCalendar=*-*-* *:00/30:00\nRandomizedDelaySec=120\nPersistent=true\n\n'
        '[Install]\nWantedBy=timers.target\n')
    subprocess.run(['/usr/bin/systemctl', '--user', 'daemon-reload'], capture_output=True)


def timer(args):
    """Write the user units and switch the timer on or off."""
    on = not (args and args[0] == 'off')
    write_units()
    switched = subprocess.run(['/usr/bin/systemctl', '--user', 'enable' if on else 'disable', '--now', UNIT + '.timer'],
                              capture_output=True, text=True)
    if switched.returncode != 0:
        out('The timer could not be switched %s: %s' % ('on' if on else 'off', switched.stderr.strip()))
        return 1
    out('The timer is %s: a check every 30 minutes%s.' % ('on' if on else 'off', '' if on else ' (code-router update on switches it back)'))
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    words = {'run': scheduled, 'status': status, 'check': check, 'retry': retry, 'rollback': rollback, 'target': target,
             'setup': setup, 'on': timer, 'off': timer}
    command = argv[0] if argv else 'run'
    if command not in words:
        out(__doc__.strip())
        return 0 if command in ('help', '-h', '--help') else 2
    if command in ('setup', 'on', 'rollback'):
        out('Installation held: ' + INSTALL_BLOCK)
        return 2
    if command == 'status':
        return status(argv[1:])
    # Hold the same lock from before loading state until after the last write.
    STATE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with STATE.with_name('updater.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            out('Another updater command is running; nothing changed.')
            return 1
        return words[command](argv[1:])


def scheduled(args):
    state = load()
    try:
        return one_run(state)[1]
    finally:
        save(state)


if __name__ == '__main__':
    sys.exit(main())
