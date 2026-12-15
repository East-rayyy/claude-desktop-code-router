"""The router's settings: the ranked account list, each account's caps, and where to listen.

~/.config/claude-code-router/config.json
{
  "listen_port": 38767,
  "accounts": [
    {"email": "first@example.com",
     "token_file": "~/.config/claude-code-account-a/token",
     "account_uuid": "…", "organization_uuid": "…",
     "caps": {"5h": 100, "7d": 90, "7d_oi": 100}},
    {"email": "second@example.com", "token_file": "…", "account_uuid": "…", "organization_uuid": "…",
     "caps": {"5h": 100, "7d": 100, "7d_oi": 100}}
  ]
}

Order in the list is the ranking. Caps are percentages: once a window is at or over its cap the account is
skipped for every request that needs that window. A missing cap means 100. The usual way to change it is
`code-router set EMAIL weekly 50`; the running router picks the change up at its next request.
Tokens are never in this file, only paths to private token files.
"""

import contextlib
import json
import os
import secrets
import time
from pathlib import Path

DEFAULTS = {'listen_host': '127.0.0.1', 'listen_port': 38767, 'proxy_port': 38768, 'upstream': 'https://api.anthropic.com', 'desktop_account': '', 'accounts': []}


def path():
    return Path(os.environ.get('CCD_ROUTER_CONFIG', '~/.config/claude-code-router/config.json')).expanduser()


def state_path():
    return path().with_name('state.json')


def log_path():
    return path().with_name('requests.jsonl')


def access_key_path():
    return path().with_name('access-key')


def load(file=None):
    p = Path(file).expanduser() if file else path()
    cfg = dict(DEFAULTS)
    if p.is_file():
        loaded = json.loads(p.read_bytes())
        if not isinstance(loaded, dict):
            raise ValueError('%s: the settings must be a JSON object' % p)
        cfg.update(loaded)
    accounts = []
    seen = set()
    if not isinstance(cfg.get('accounts'), list):
        raise ValueError('%s: "accounts" must be a list' % p)
    for entry in cfg['accounts']:
        if not isinstance(entry, dict) or not isinstance(entry.get('email'), str) or '@' not in entry['email']:
            raise ValueError('%s: every account needs an email address' % p)
        email = entry['email'].strip().lower()
        if email in seen:
            continue
        seen.add(email)
        entry = dict(entry)
        entry['email'] = email
        entry['token_file'] = os.path.expanduser(str(entry.get('token_file', '')))
        caps = entry.get('caps') or {}
        if not isinstance(caps, dict):
            raise ValueError('%s: the caps of %s must be an object like {"7d": 90}' % (p, email))
        try:
            entry['caps'] = {str(k): float(v) for k, v in caps.items()}
        except (TypeError, ValueError):
            raise ValueError('%s: the caps of %s must be numbers' % (p, email))
        accounts.append(entry)
    cfg['accounts'] = accounts
    return cfg


@contextlib.contextmanager
def guard(name, wait=45.0):
    """One process at a time for a named task (several workers start together and each asks for the router).
    A lock left behind by a process that died is removed after `wait` seconds."""
    target = path().with_name(name + '.lock')
    os.umask(0o077)
    deadline = time.time() + wait
    while True:
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            try:
                if time.time() - os.stat(target).st_mtime > wait:
                    os.remove(target)
                    continue
            except OSError:
                continue
            if time.time() > deadline:
                raise OSError('another command is still holding %s' % target)
            time.sleep(0.15)
    try:
        yield
    finally:
        try:
            os.close(fd)
            os.remove(target)
        except OSError:
            pass


def save(cfg, file=None):
    p = Path(file).expanduser() if file else path()
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.umask(0o077)
    tmp = p.with_name(p.name + '.tmp')
    tmp.write_text(json.dumps(cfg, indent=1) + '\n')
    os.replace(tmp, p)


def token(account):
    """The account's Code token, read from its private file. Never log or print the result."""
    return Path(account['token_file']).read_text().strip()


def cap(account, window):
    return float(account.get('caps', {}).get(window, 100))


def desktop_account(cfg):
    for account in cfg['accounts']:
        if account['email'] == (cfg.get('desktop_account') or '').strip().lower():
            return account
    return None


def read_access_key(previous=False):
    """The shared key that lets the launcher's workers use the router. Empty means: accept any local caller.
    The previous key is the one before a rotation; workers started with it keep working until Desktop restarts."""
    target = access_key_path().with_name('access-key.previous') if previous else access_key_path()
    try:
        return target.read_text().strip()
    except OSError:
        return ''


def ensure_access_key():
    """Create the access key on first use and return it. Never print it."""
    key = read_access_key()
    if key:
        return key
    os.umask(0o077)
    access_key_path().parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        fd = os.open(access_key_path(), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return read_access_key()
    key = secrets.token_hex(24)
    with os.fdopen(fd, 'w') as handle:
        handle.write(key + '\n')
    return key
