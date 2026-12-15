"""Claude Desktop as the updater needs it: whether it is running, how this machine starts it, what it logs, and
one private instance that is started only to verify an update and closed again.

The private instance is the installed Desktop with the real profile, started by the updater on a display nobody
sees (Xvfb) while Desktop is closed. That is the only way to see what matters: whether the sign-in survived, the
conversations and panes reopen, the workers go through the launcher and the proxy, and Remote Control links.
Nothing of it appears on the user's screen. It is closed again before the verification ends, once no Code pane
is writing, so Desktop is left closed as it was found.

Remote Control is not enabled by a start alone: Desktop enables it when a conversation is reopened. So the
verification reopens the primary conversation the way Desktop's own launcher entry does (a claude:// link) and
requires the link to reach "connected".

What is read from Desktop here: process lists, which settings a worker was started with (never a credential),
and its main log. Counts, paths and masked reasons only are reported.
"""

import os
import re
import select
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

try:
    from . import canary, cli, launcher, profile
except ImportError:                                   # run as a script
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from ccd_router import canary, cli, launcher, profile

HOME = Path('~').expanduser()
PROGRAM = '/usr/lib/claude-desktop/claude-desktop'
ENTRY = HOME / '.local/share/applications/com.anthropic.Claude.desktop'
LOG = profile.PROFILE / 'logs/main.log'
WORKERS = str(profile.PROFILE / 'claude-code') + '/'
TRANSCRIPTS = HOME / '.claude-desktop/projects'
SESSION_KEYS = ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS', 'LANG')
LONG = re.compile(r'[A-Za-z0-9_\-]{32,}')


class DesktopError(Exception):
    """Desktop could not be started, watched or closed. The message never contains anything from the profile."""


# ---- the machine's session -------------------------------------------------------------------------------

def session_environment():
    """What a program needs to run inside the user's graphical session (the display, the session bus that
    holds the login keyring). This process's own settings first, then the session manager's."""
    env = {key: os.environ[key] for key in SESSION_KEYS if os.environ.get(key)}
    if 'DBUS_SESSION_BUS_ADDRESS' not in env or not (env.get('DISPLAY') or env.get('WAYLAND_DISPLAY')):
        try:
            output = subprocess.run(['/usr/bin/systemctl', '--user', 'show-environment'], capture_output=True,
                                    text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            output = ''
        for line in output.splitlines():
            key, _, value = line.partition('=')
            if key in SESSION_KEYS and value and key not in env:
                env[key] = value
    return env


def graphical_session():
    """Whether Desktop can be started in the user's session now: a display and the session bus are both there."""
    env = session_environment()
    return bool(env.get('DBUS_SESSION_BUS_ADDRESS') and (env.get('DISPLAY') or env.get('WAYLAND_DISPLAY')))


# ---- processes -------------------------------------------------------------------------------------------

def processes():
    """[(pid, program, is the main process)] of every Desktop process: the app and the Code workers under the
    live profile."""
    found = []
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        try:
            exe = os.readlink('/proc/%s/exe' % entry).replace(' (deleted)', '')
            if exe != PROGRAM and not exe.startswith(WORKERS):
                continue
            with open('/proc/%s/cmdline' % entry, 'rb') as handle:
                args = handle.read().split(b'\0')
        except OSError:
            continue                                  # it just exited, or it is not ours to look at
        found.append((int(entry), exe, exe == PROGRAM and not any(arg.startswith(b'--type=') for arg in args)))
    return found


def running():
    return bool(processes())


def group_of(pid):
    """The process group `pid` belongs to, or None when there is no such process."""
    try:
        with open('/proc/%d/stat' % pid, 'rb') as handle:
            text = handle.read()
    except OSError:
        return None
    try:
        return int(text[text.rindex(b')') + 2:].split()[2])     # after the name: state, parent, group
    except (ValueError, IndexError):
        return None


def in_group(group):
    """Every process in process group `group`. One start of Desktop makes one group, so this is exactly what
    that start set running, whoever else on the machine may be running Desktop at the same time."""
    found = []
    for entry in os.listdir('/proc'):
        if entry.isdigit() and group_of(int(entry)) == group:
            found.append(int(entry))
    return found


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def launch_arguments():
    """How this machine starts Desktop: the Exec line of its launcher entry, with the field codes removed."""
    try:
        line = next(row[5:] for row in ENTRY.read_text().splitlines() if row.startswith('Exec='))
        args = [part for part in shlex.split(line) if not (len(part) == 2 and part.startswith('%'))]
    except (OSError, StopIteration, ValueError):
        args = ['/usr/bin/claude-desktop']
    return args or ['/usr/bin/claude-desktop']


# ---- a display nobody sees -------------------------------------------------------------------------------

class PrivateDisplay:
    """An X display of the standard size with no window manager, for starting Desktop without a window appearing."""

    def __init__(self):
        self.process = None
        self.number = None

    def __enter__(self):
        reader, writer = os.pipe()
        try:
            self.process = subprocess.Popen(['/usr/bin/Xvfb', '-displayfd', str(writer), '-screen', '0', '2560x1600x24',
                                             '-nolisten', 'tcp', '-ac'], pass_fds=(writer,), env={'PATH': '/usr/bin:/bin'},
                                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            os.close(writer)
            writer = None
            if not select.select([reader], [], [], 8)[0]:
                raise DesktopError('the private display did not start')
            number = os.read(reader, 32).strip().decode('ascii', 'replace')
            if not number.isdecimal():
                raise DesktopError('the private display gave no display number')
            self.number = ':' + number
            return self.number
        except Exception:
            self.__exit__(None, None, None)
            raise
        finally:
            os.close(reader)
            if writer is not None:
                os.close(writer)

    def __exit__(self, *_):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=5)
        self.process = None
        self.number = None


# ---- what Desktop logs -----------------------------------------------------------------------------------

def mask(text):
    """A log line with identifiers and anything long replaced, for showing a reason."""
    return LONG.sub('<id>', str(text)).strip()[:200]


def log_size():
    try:
        return LOG.stat().st_size
    except OSError:
        return 0


def log_since(offset, inode=None):
    """What Desktop wrote to its main log after byte `offset` (a new or truncated log file is read from its start)."""
    try:
        with LOG.open('rb') as handle:
            status = os.fstat(handle.fileno())
            if (inode is not None and status.st_ino != inode) or status.st_size < offset:
                offset = 0
            handle.seek(offset)
            return handle.read().decode('utf-8', 'replace')
    except OSError:
        return ''


def observe(text):
    """What a Desktop start logged that matters here: counts, program paths and masked reasons."""
    refused = re.findall(r'bridge_state: "failed" \("terminal"\).*? "(.*?)"\s*$', text, re.M)
    refused += re.findall(r'Failed to toggle remote control for \S+: "((?:Remote Control is only available|.*?api\.anthropic\.com).*?)"\s*$', text, re.M)
    return {
        'token_cache_loaded': bool(re.search(r'\[oauth\] loaded token cache from disk with [1-9]\d* entr', text)),
        'worker_programs': sorted(set(re.findall(r'Using Claude Code binary at: (\S+)', text))),
        'remote_enabled': len(re.findall(r'Remote control enabled: "https://', text)),
        'remote_connected': len(re.findall(r'\[remote-control\] bridge_state: "connected"', text)),
        'remote_refused': [mask(reason) for reason in refused],
        'closed_cleanly': 'onQuitCleanup' in text,
    }


def writing(quiet):
    """Whether a Code pane wrote to its transcript within the last `quiet` seconds (a turn in progress or just ended)."""
    now = time.time()
    try:
        return any(now - path.stat().st_mtime < quiet for path in TRANSCRIPTS.glob('*/*.jsonl'))
    except OSError:
        return False


# ---- one private instance --------------------------------------------------------------------------------

class Instance:
    """Desktop started once by the updater on a private display, with the real profile."""

    def __init__(self, session):
        self.session = session
        self.display = None
        self.process = None
        self.env = {}
        self.offset = 0
        self.inode = None
        self.group = None

    def start(self):
        if running():
            raise DesktopError('Claude Desktop is already running')
        self.display = PrivateDisplay()
        number = self.display.__enter__()
        env = {'HOME': str(HOME), 'PATH': '/usr/bin:/bin', 'LANG': self.session.get('LANG') or 'C.UTF-8',
               'DISPLAY': number, 'XDG_SESSION_TYPE': 'x11'}
        for key in ('XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS'):
            if self.session.get(key):
                env[key] = self.session[key]
        self.env = env
        try:
            status = LOG.stat()
            self.offset, self.inode = status.st_size, status.st_ino
        except OSError:
            self.offset, self.inode = 0, None
        try:
            self.process = subprocess.Popen(launch_arguments() + ['--disable-gpu'], env=env, cwd=str(HOME),
                                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                            start_new_session=True)
        except OSError as error:
            self.display.__exit__(None, None, None)
            raise DesktopError('Claude Desktop could not be started (%s)' % error.strerror) from None
        self.group = self.process.pid                   # a new session: its process group carries the main process's id

    def alive(self):
        return self.process is not None and self.process.poll() is None

    def members(self):
        """Every process that belongs to this instance: the main process and all it started. They are one process
        group, because the instance was started as a new session. Nothing outside it is ever signalled."""
        return in_group(self.group)

    def open_session(self, session_id):
        """Ask the running Desktop to reopen one conversation, the way its launcher entry's "Continue last
        session" action does. The new process hands the link to the running one and exits."""
        link = 'claude://code/continue?session=%s&source=claude_code_restore' % session_id
        try:
            other = subprocess.Popen(launch_arguments() + [link], env=self.env, cwd=str(HOME), stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError as error:
            raise DesktopError('the conversation could not be reopened (%s)' % error.strerror) from None
        try:
            other.wait(timeout=45)
        except subprocess.TimeoutExpired:
            other.terminate()                             # it is only a messenger for the running instance
            other.wait(timeout=10)

    def close(self, wait_seconds=4500, quiet=60):
        """Close Desktop the way quitting does, once no Code pane has written for `quiet` seconds. A pane that
        keeps working is waited for, for up to `wait_seconds`; only then would it be cut off, and that is reported."""
        started = time.monotonic()
        while time.monotonic() - started < wait_seconds and writing(quiet):
            time.sleep(3)
        result = {'waited_for_panes': round(time.monotonic() - started), 'a_pane_was_still_working': writing(quiet)}
        self.signal(signal.SIGTERM)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and self.members():
            time.sleep(1)
        self.signal(signal.SIGKILL)
        if self.display is not None:
            self.display.__exit__(None, None, None)
        return result

    def signal(self, number):
        """Send a signal to this instance's processes and to nobody else."""
        for pid in self.members():
            try:
                os.kill(pid, number)
            except ProcessLookupError:
                pass                                  # it left in between


def wait_until(condition, seconds, step=2.0):
    """Wait for `condition()` to hold; returns whether it did within `seconds`."""
    deadline = time.monotonic() + seconds
    while True:
        if condition():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(step)


# ---- the verification ------------------------------------------------------------------------------------

def examine(session, before):
    """One start of Desktop and what it showed. Returns (checks, whether a second start could change the outcome)."""
    checks, restart = [], False
    instance = Instance(session)
    try:
        started = time.time()
        instance.start()
        up = wait_until(lambda: bool(instance.text().strip()) or not instance.alive(), 150)
        alive = instance.alive()
        checks.append({'name': 'starts', 'ok': alive and up, 'detail': 'up after %d s' % (time.time() - started) if alive and up else (
            'Desktop exited (code %s)' % instance.process.returncode if not alive else 'nothing in its log within 150 s')})
        if alive and up:
            launcher.install()                    # a worker program that just arrived gets the launcher before its next start
            expected = max(1, len(before.get('panes') or []))
            wait_until(lambda: len(cli.workers()) >= expected, 90)
            if before.get('primary'):
                instance.open_session(before['primary'])
                wait_until(lambda: observe(instance.text())['remote_enabled'] or observe(instance.text())['remote_refused'], 150)
            time.sleep(5)
            view = observe(instance.text())
            seen = cli.health(2.0) or {}
            proxy = (seen.get('proxy') or {}).get('url')
            checks.append({'name': 'signed in', 'ok': view['token_cache_loaded'],
                           'detail': 'the saved sign-in was read' if view['token_cache_loaded'] else 'Desktop did not read a saved sign-in'})
            programs = view['worker_programs']
            wrong = [path for path in programs if not path.startswith(WORKERS) or launcher.state(Path(path)) != 'launcher']
            checks.append({'name': 'worker program', 'ok': bool(programs) and not wrong,
                           'detail': ('Desktop starts its workers behind the router launcher' if not wrong else 'these worker programs are not behind the launcher: %s'
                                      % ', '.join(mask(path) for path in wrong)) if programs else 'Desktop started no worker program'})
            running_now = cli.workers()
            plain = [pid for pid, _, _, via in running_now if not via]
            direct = [pid for pid, base, _, via in running_now if via and base not in (proxy, str(seen.get('base_url') or '').rstrip('/'))]
            checks.append({'name': 'sessions resume', 'ok': len(running_now) >= expected,
                           'detail': '%d Code worker(s) running' % len(running_now) if len(running_now) >= expected else 'only %d of %d expected Code worker(s) started' % (len(running_now), expected)})
            checks.append({'name': 'routing', 'ok': bool(running_now) and not plain and not direct and bool(proxy),
                           'detail': 'every worker sends its model requests through the local proxy' if running_now and not plain and not direct else (
                               '%d worker(s) started without the launcher' % len(plain) if plain else '%d worker(s) do not use the proxy' % len(direct) if direct else 'the router has no proxy running')})
            restart = bool(plain)
            if before.get('primary'):
                linked = view['remote_enabled'] >= 1 and view['remote_connected'] >= 1 and not view['remote_refused']
                checks.append({'name': 'remote control', 'ok': linked, 'detail': 'enabled and connected when the conversation was reopened' if linked else (
                    'refused: ' + '; '.join(view['remote_refused']) if view['remote_refused'] else 'it was not enabled when the conversation was reopened (%d enabled, %d connected)' % (view['remote_enabled'], view['remote_connected']))})
            checks.append({'name': 'router', 'ok': bool(seen) and bool(proxy), 'detail': 'answering, proxy listening' if seen and proxy else 'the router or its proxy is not answering'})
            checks.append({'name': 'pill', 'ok': bool(cli.pill_pid()), 'detail': 'running' if cli.pill_pid() else 'not running'})
    finally:
        closing = instance.close()
        if instance.process is not None and instance.process.poll() is None:
            instance.process.wait(timeout=30)
    view = observe(instance.text())
    checks.append({'name': 'conversations', 'ok': not any(profile.lost(before, profile.facts()).values()),
                   'detail': profile.summary(profile.facts())})
    if closing['a_pane_was_still_working']:
        checks.append({'name': 'note', 'ok': True, 'detail': 'a Code pane was still working when Desktop was closed again'})
    if view['worker_programs'] and all(launcher.state(Path(path)) == 'launcher' for path in view['worker_programs']):
        real = Path(view['worker_programs'][0]).with_name('claude.real')
        ok, report = canary.run(real)
        checks.append({'name': 'real turn', 'ok': ok, 'detail': ('one turn answered in %s s (%d characters)' % (report.get('seconds'), report.get('answer_characters')))
                       if ok else '; '.join(report.get('problems') or [str(report)])})
    return checks, restart


def verify(before, attempts=2):
    """Start Desktop privately with the real profile and check that everything this installation relies on works
    with the version that is installed now. Desktop is closed again before this returns.
    Returns (ok, checks of the last start, checks of every start)."""
    session = session_environment()
    if not graphical_session():
        raise DesktopError('there is no graphical session to start Claude Desktop in')
    history = []
    for _ in range(attempts):
        checks, restart = examine(session, before)
        history.append(checks)
        if all(check['ok'] for check in checks) or not restart:
            break
    return all(check['ok'] for check in checks), checks, history


if __name__ == '__main__':
    import json
    import sys
    print(json.dumps({'running': running(), 'launch arguments': launch_arguments(),
                      'graphical session': graphical_session()}, indent=1))
    sys.exit(0)
