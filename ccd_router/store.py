"""What is known about each account's quotas, kept in one file so every process agrees: the router (what it sees
in replies), the pill (the service's usage report, refreshed every few minutes) and the commands.

State file (mode 600):
{
  "accounts": {
    "<email>": {
      "windows": {"5h": {"utilization": 0.01, "resets_at": 1797027000, "status": "allowed", "observed_at": ...}, ...},
      "level":   {"status": "allowed", "overage_status": "rejected", "representative_claim": "five_hour", ...},
      "observed_at": 1797000000,
      "requests": 12,
      "last_auth_error": {"at": ..., "status": 401}      only after a refused credential
    }
  }
}

The file is the source of truth. Every change takes an exclusive lock on <state file>.lock, re-reads the file,
applies the change and writes the whole file back through a private temporary file, so two processes never
interleave and neither overwrites what the other just wrote. A reader whose copy is older than the file
re-reads it first. A damaged file is kept beside the new one under a dated name, never silently dropped.
"""

import copy
import fcntl
import json
import os
import threading
import time


class Store:
    def __init__(self, path):
        self.path = str(path)
        self.lock = threading.Lock()
        self.data = {'accounts': {}}
        self.stamp = None
        self._read()
        self.stamp = self._stamp()

    # ---- reading -----------------------------------------------------------------------------------------
    def _stamp(self):
        """What identifies the file's current version. Every write swaps in a new file, so the inode number
        changes each time even when two writes share a timestamp."""
        try:
            info = os.stat(self.path)
            return (info.st_ino, info.st_mtime_ns, info.st_size)
        except OSError:
            return None

    def _read(self):
        if not os.path.isfile(self.path):
            self.data = {'accounts': {}}
            return self.data
        try:
            with open(self.path, 'rb') as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict) and isinstance(loaded.get('accounts', {}), dict):
                loaded.setdefault('accounts', {})
                self.data = loaded
                return self.data
        except ValueError:
            pass
        # Damaged: keep it for looking into, start a clean one.
        try:
            os.replace(self.path, '%s.damaged-%d' % (self.path, int(time.time())))
        except OSError:
            pass
        self.data = {'accounts': {}}
        return self.data

    def _current(self):
        """Our copy, re-read if the file changed since we last read or wrote it (another process)."""
        stamp = self._stamp()
        if stamp != self.stamp:
            self._read()
            self.stamp = self._stamp()
        return self.data

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self._current())

    # ---- writing -----------------------------------------------------------------------------------------
    def _write(self):
        os.umask(0o077)
        tmp = '%s.%d.tmp' % (self.path, os.getpid())
        with open(tmp, 'w') as handle:
            json.dump(self.data, handle, indent=1)
            handle.write('\n')
        os.replace(tmp, self.path)
        self.stamp = self._stamp()

    def _update(self, email, change):
        """Apply a change to one account on top of whatever is on disk right now."""
        with self.lock:
            os.umask(0o077)
            with open(self.path + '.lock', 'a') as guard:
                fcntl.flock(guard, fcntl.LOCK_EX)
                try:
                    data = self._current()
                    change(data['accounts'].setdefault(email, {}))
                    self._write()
                finally:
                    fcntl.flock(guard, fcntl.LOCK_UN)

    # ---- what the router learns from a reply ------------------------------------------------------------
    def note(self, email, windows, level, now):
        def change(account):
            for name, fields in windows.items():
                entry = dict(fields)
                entry['observed_at'] = now
                account.setdefault('windows', {})[name] = entry
            account['level'] = dict(level or {})
            account['observed_at'] = now
            account.pop('last_auth_error', None)
        self._update(email, change)

    def counted(self, email):
        def change(account):
            account['requests'] = int(account.get('requests') or 0) + 1
        self._update(email, change)

    def auth_error(self, email, now, status):
        def change(account):
            account['last_auth_error'] = {'at': now, 'status': status}
        self._update(email, change)

    # ---- what a command or the pill writes ----------------------------------------------------------------
    def seed(self, email, window, utilization, resets_at, now, status='allowed'):
        def change(account):
            account.setdefault('windows', {})[window] = {'utilization': utilization, 'resets_at': resets_at, 'status': status, 'observed_at': now, 'seeded': True}
        self._update(email, change)

    def report(self, email, window, utilization, resets_at, now):
        """One quota as the service's usage report has it (the numbers Desktop itself shows)."""
        def change(account):
            entry = {'utilization': utilization, 'status': 'allowed', 'observed_at': now, 'report': True}
            if resets_at:
                entry['resets_at'] = resets_at
            account.setdefault('windows', {})[window] = entry
        self._update(email, change)
