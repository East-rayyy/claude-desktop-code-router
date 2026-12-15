"""What the Desktop profile holds that an update must not lose, a snapshot of it, and putting it back.

The profile (~/.config/Claude) is where Desktop keeps the sign-in, the list of Code conversations, the pins, the
pane layout and the settings. A new Desktop version may change any of it the first time it starts. So before that
first start the updater copies the profile's state aside, and a rollback puts it back.

Left out of a snapshot: caches, logs, scratch workspaces and the Code worker program (all rebuilt), and the
single-instance socket. Also outside: the Code sessions' transcripts and settings (~/.claude-desktop), which a
Desktop update does not rewrite.

A snapshot holds the sign-in, so it is as private as the profile: its folder is readable by its owner only, it
never leaves the machine, and nothing here ever prints or returns what is inside a file. Files are copied as
they are.

One rule protects the sign-in on a rollback: if the app refreshed a sign-in file while the new version was being
verified, the refreshed file is kept unless the new version changed the file's shape. Credential files carry
rotating tokens; putting an old copy back after a rotation is how a session gets signed out.
"""

import json
import re
import shutil
import sqlite3
from pathlib import Path

PROFILE = Path('~/.config/Claude').expanduser()
SESSION_ID = re.compile(r'^local_[0-9a-f-]{36}$')
# Rebuilt or too large to matter: not part of a snapshot.
SKIP = {'Cache', 'Code Cache', 'GPUCache', 'GPUPersistentCache', 'DawnGraphiteCache', 'DawnWebGPUCache', 'Dictionaries',
        'Shared Dictionary', 'VideoDecodeStats', 'blob_storage', 'Crashpad', 'sentry', 'logs', 'claude-code',
        'claude-code-spare', 'scratch-workspaces', 'SingletonLock', 'SingletonSocket', 'SingletonCookie'}
# Files that hold the sign-in and change on their own (a token refreshed).
CREDENTIAL_FILES = ('config.json', 'Cookies')
MAX_SNAPSHOT = 512 * 1024 * 1024


class ProfileError(Exception):
    """The profile could not be read, copied or put back. The message never contains anything from a file."""


# ---- what must not be lost --------------------------------------------------------------------------------

def facts(profile=PROFILE):
    """Identifiers only: which conversations exist, which are pinned, which are open in panes and which is the
    primary one. {sessions: [...], pinned: [...], panes: [...], primary: id or None}."""
    profile = Path(profile)
    sessions, pinned = set(), set()
    for path in profile.glob('claude-code-sessions/*/*/*.json'):
        try:
            record = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        name = str(record.get('sessionId') or '')
        if SESSION_ID.match(name):
            sessions.add(name)
            if record.get('isStarred'):
                pinned.add(name)
    try:
        config = json.loads((profile / 'claude_desktop_config.json').read_bytes())
    except (OSError, ValueError):
        config = {}
    prefs = (config.get('preferences') or {}).get('epitaxyPrefs') or {}
    starred = prefs.get('starred-local-code-sessions')
    pinned.update(name for name in (starred if isinstance(starred, list) else (starred or {}).keys()) if SESSION_ID.match(str(name)))
    store = prefs.get('desktop-frame.paneStore.v1') or {}
    primary = str(((store.get('state') or {}).get('lastPrimaryCodeSession') or {}).get('id') or '')
    return {'sessions': sorted(sessions), 'pinned': sorted(pinned), 'panes': sorted(_ids(store)),
            'primary': primary if SESSION_ID.match(primary) else None}


def _ids(node):
    found = set()
    if isinstance(node, dict):
        for value in node.values():
            found |= _ids(value)
    elif isinstance(node, list):
        for value in node:
            found |= _ids(value)
    elif isinstance(node, str) and SESSION_ID.match(node):
        found.add(node)
    return found


def lost(before, after):
    """What `after` no longer has that `before` had: {sessions, pinned, panes, primary}, identifiers only."""
    gone = {name: sorted(set(before.get(name) or []) - set(after.get(name) or [])) for name in ('sessions', 'pinned', 'panes')}
    gone['primary'] = before.get('primary') if before.get('primary') and before.get('primary') != after.get('primary') else None
    return gone


def summary(view):
    return '%d conversations, %d pinned, %d in panes' % (len(view['sessions']), len(view['pinned']), len(view['panes']))


# ---- snapshot and restore ---------------------------------------------------------------------------------

def entries(profile=PROFILE):
    """The profile's top-level entries a snapshot keeps, in a stable order."""
    profile = Path(profile)
    if not profile.is_dir():
        raise ProfileError('%s is not a Desktop profile' % profile)
    return [path for path in sorted(profile.iterdir()) if path.name not in SKIP and not path.is_symlink()]


def _bytes_of(paths):
    total = 0
    for path in paths:
        files = [path] if path.is_file() else (path.rglob('*') if path.is_dir() else [])
        for item in files:
            try:
                if item.is_file() and not item.is_symlink():
                    total += item.stat().st_size
            except OSError:
                continue          # a cache file the app is replacing right now
    return total


def snapshot(target, profile=PROFILE):
    """Copy the profile's state into the new folder `target` (created private). Returns (files, bytes)."""
    target = Path(target)
    kept = entries(profile)
    size = _bytes_of(kept)
    if size > MAX_SNAPSHOT:
        raise ProfileError('the profile state is %d MB, more than the %d MB a snapshot may hold' % (size >> 20, MAX_SNAPSHOT >> 20))
    target.mkdir(mode=0o700, parents=True)
    files = 0
    for path in kept:
        copy = target / path.name
        try:
            if path.is_dir():
                shutil.copytree(path, copy, symlinks=True)
                files += sum(1 for item in copy.rglob('*') if item.is_file())
            else:
                shutil.copy2(path, copy)
                files += 1
        except (OSError, shutil.Error) as error:
            shutil.rmtree(target, ignore_errors=True)
            raise ProfileError('the profile state could not be copied (%s)' % type(error).__name__) from None
    return files, size


def json_shape(value):
    """The keys and value types of parsed JSON; never the values."""
    if isinstance(value, dict):
        return {str(key): json_shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return ['list']
    return type(value).__name__


def same_shape(current, saved):
    """Whether two files are the same kind of thing, for the files that hold the sign-in: a JSON file with the
    same keys and value types, or an SQLite base with the same tables and columns. Contents are never compared
    beyond that and never returned."""
    try:
        if current.read_bytes() == saved.read_bytes():
            return True                                    # nothing changed in the meantime
    except OSError:
        return False
    if current.name.endswith('.json'):
        try:
            return json_shape(json.loads(current.read_bytes())) == json_shape(json.loads(saved.read_bytes()))
        except (OSError, ValueError):
            return False
    if current.name == 'Cookies':
        return _schema(current) is not None and _schema(current) == _schema(saved)
    return False


def _schema(path):
    try:
        connection = sqlite3.connect('file:%s?mode=ro&immutable=1' % path, uri=True)
        try:
            return connection.execute('select type, name, sql from sqlite_master order by type, name').fetchall()
        finally:
            connection.close()
    except sqlite3.Error:
        return None


def _remove(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.is_symlink() or path.exists():
        path.unlink()


def _put_back(saved, live):
    """Replace the live entry with the snapshot's, keeping the live one aside until the copy is complete."""
    aside = live.with_name(live.name + '.before-restore')
    _remove(aside)
    if live.is_symlink() or live.exists():
        live.rename(aside)
    try:
        if saved.is_dir():
            shutil.copytree(saved, live, symlinks=True)
        else:
            shutil.copy2(saved, live)
    except (OSError, shutil.Error):
        _remove(live)
        if aside.is_symlink() or aside.exists():
            aside.rename(live)
        raise
    _remove(aside)


def restore(source, profile=PROFILE):
    """Put the profile's state back as the snapshot in `source` has it, one top-level entry at a time. Must run
    while Desktop is closed. Returns the names of the entries put back and of the sign-in files that were kept."""
    source, profile = Path(source), Path(profile)
    if not source.is_dir() or not any(source.iterdir()):
        raise ProfileError('%s does not hold a profile snapshot' % source)
    replaced, kept = [], []
    for saved in sorted(source.iterdir()):
        live = profile / saved.name
        if saved.name in CREDENTIAL_FILES and live.is_file() and same_shape(live, saved):
            kept.append(saved.name)             # refreshed by the app in the meantime, and still the same kind of file
            continue
        _put_back(saved, live)
        replaced.append(saved.name)
    return {'put_back': replaced, 'kept': kept}
