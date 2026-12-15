"""Claude Desktop's own claude.ai sign-in for an account, read the way Desktop reads it.

Desktop keeps the signed-in account's web session in the profile's cookie store, encrypted with a password from
the login keyring. For each account on the router's list this finds the Desktop profile that is signed in as that
account (the live one or a parked one), opens the cookie into memory and offers two plain calls to claude.ai's
web API as that account: the usage report and a limit reset. A cookie value is never printed, logged or written.

Used by the quota pill for the numbers Desktop itself shows and for "Reset for free".
"""

import hashlib
import http.client
import json
import os
import shutil
import sqlite3
import tempfile
import uuid
from pathlib import Path

UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Claude/1.0 Chrome/136.0.0.0 Electron/36.0.0 Safari/537.36'


class NoSession(Exception):
    """The account has no usable Desktop sign-in on this machine. The message never holds a secret."""


def profile_folders():
    live = Path('~/.config/Claude').expanduser()
    parked = Path('~/.config/Claude-profiles').expanduser()
    return [live] + sorted(p for p in parked.glob('*') if p.is_dir())


def account_profile(account_uuid):
    """The Desktop profile folder signed in as this account, or None."""
    for folder in profile_folders():
        try:
            signed = (json.loads((folder / 'config.json').read_bytes()).get('lastKnownAccountUuid') or '')
        except (OSError, ValueError):
            continue
        if signed == account_uuid:
            return folder
    return None


def _password():
    """Desktop's own cookie password from the login keyring ("Chromium Safe Storage", application Claude)."""
    import secretstorage
    conn = secretstorage.dbus_init()
    try:
        collection = secretstorage.get_default_collection(conn)
        if collection is None or collection.is_locked():
            return None
        for item in collection.get_all_items():
            attrs = item.get_attributes()
            if str(attrs.get('application') or '') == 'Claude' and 'libsecret_os_crypt_password' in str(attrs.get('xdg:schema') or ''):
                return item.get_secret()
        return None
    finally:
        conn.close()


def _decrypt(encrypted, host, password):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    key = hashlib.pbkdf2_hmac('sha1', password, b'saltysalt', 1, 16)
    decryptor = Cipher(algorithms.AES(key), modes.CBC(b' ' * 16)).decryptor()
    plain = decryptor.update(encrypted[3:]) + decryptor.finalize()
    if not plain:
        return None
    pad = plain[-1]
    if pad < 1 or pad > 16 or plain[-pad:] != bytes([pad]) * pad:
        return None
    plain = plain[:-pad]
    if len(plain) > 32 and plain[:32] == hashlib.sha256(host.encode()).digest():
        plain = plain[32:]
    try:
        return plain.decode('utf-8')
    except UnicodeDecodeError:
        return None


def cookie(profile):
    """The session cookie header value for a Desktop profile folder (in memory only)."""
    password = _password()
    if password is None:
        raise NoSession('the login keyring is locked or holds no Desktop entry')
    with tempfile.TemporaryDirectory(prefix='ccd-cookie-') as d:
        shutil.copyfile(Path(profile) / 'Cookies', os.path.join(d, 'Cookies'))
        con = sqlite3.connect(os.path.join(d, 'Cookies'))
        rows = con.execute("select host_key, name, encrypted_value, value from cookies where host_key like '%claude.ai'").fetchall()
        con.close()
    jar = {}
    for host, name, encrypted, value in rows:
        if name in ('sessionKey', 'sessionKeyLC') and not value and encrypted[:3] == b'v11':
            text = _decrypt(encrypted, host, password)
            if text:
                jar[name] = text
    if 'sessionKey' not in jar:
        raise NoSession('no stored sign-in for this account on this machine')
    return '; '.join('%s=%s' % (k, v) for k, v in sorted(jar.items()))


def call(account, method, path, body=None, timeout=30):
    """(status, parsed JSON or short text) as the account, through its stored Desktop sign-in."""
    profile = account_profile(account.get('account_uuid') or '')
    if profile is None:
        raise NoSession('no Desktop profile is signed in as this account')
    headers = {'Cookie': cookie(profile), 'Accept': 'application/json', 'User-Agent': UA, 'Connection': 'close'}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers['Content-Type'] = 'application/json'
    conn = http.client.HTTPSConnection('claude.ai', 443, timeout=timeout)
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
    finally:
        conn.close()
    try:
        return resp.status, json.loads(raw)
    except ValueError:
        return resp.status, raw[:200].decode('utf-8', 'replace')


def quota_of(clears):
    """Which quota a reset grant's "clears" entry refills: '5h', '7d' (all models), '7d_oi' (Fable) or None."""
    text = str(clears).lower()
    if 'scoped' in text or 'fable' in text or text == 'seven_day_overage_included':
        return '7d_oi'
    if 'five_hour' in text or '5h' in text or 'session' in text:
        return '5h'
    if 'seven_day' in text or 'weekly' in text:
        return '7d'
    return None


def offered(resets, window, now=None):
    """The reset grants Desktop would show as "Reset for free" for one quota of an account."""
    import time
    now = time.time() if now is None else now
    found = []
    for grant in resets or []:
        ends_at = _epoch(grant.get('ends_at')) if grant.get('ends_at') else None
        if grant.get('paused') or (grant.get('resets_left') or 0) <= 0 or (ends_at is not None and ends_at <= now):
            continue
        if grant.get('starts_at') and (_epoch(grant['starts_at']) or 0) > now:
            continue
        targets = {quota_of(entry) for entry in grant.get('clears') or []}
        if grant.get('gives_back_weekly') or '7d_oi' in targets:
            targets = {'7d_oi'}  # One Fable grant, even when it also refills the five-hour limit.
        if window in targets:
            found.append(grant)
    return sorted(found, key=lambda g: (not g.get('claimable'), not g.get('next'),
                                        _epoch(g.get('ends_at')) or float('inf')))


def reset_inventory(block):
    """Keep remaining inventory separate from permission to redeem a particular grant."""
    if not isinstance(block, dict) or not isinstance(block.get('eligible'), bool):
        return None
    if not block['eligible']:
        return []
    if not isinstance(block.get('grants'), list):
        return None
    exhausted = set(block.get('exhausted') or []) if block.get('at_limit') is True else set()
    seen, grants = set(), []
    for g in block['grants']:
        if not isinstance(g, dict) or not isinstance(g.get('id'), str) or not g['id']:
            return None
        if g['id'] in seen:
            continue
        seen.add(g['id'])
        end = _epoch(g.get('ends_at'))
        left = g.get('resets_left')
        if end is None or type(left) is not int or not isinstance(g.get('clears'), list):
            return None
        cleared = set(g['clears'])
        applicable = cleared | ({'seven_day'} if g.get('gives_back_weekly') else set())
        blocked = set(g.get('blocking') or []) - cleared
        needs_limit = g.get('use_requires_limit') is not False and not (applicable & exhausted)
        claimable = (g.get('usable_now') is True and not g.get('paused') and not blocked
                     and not needs_limit and not block.get('cooldown_until'))
        grants.append(dict(g, resets_left=min(left, g.get('resets_total', left)),
                           claimable=claimable, next=g['id'] == block.get('next_grant_id'),
                           requires_limit=bool(needs_limit)))
    return grants


def usage(account):
    """The account's usage report, reduced to what the pill shows."""
    status, data = call(account, 'GET', '/api/organizations/%s/usage?cedar_ember=1&skip_spend=1' % account['organization_uuid'])
    if status != 200 or not isinstance(data, dict):
        raise NoSession('the usage report was refused (HTTP %s)' % status)
    return parse_usage(data)


def parse_usage(data):
    """The service's usage report reduced to what the pill shows.

    rows: 5-hour, Weekly (all models), Fable (the model-scoped weekly allowance): used (0..1) or None, resets_at (epoch or None)
    resets: grants Desktop would offer under "Reset for free"
    """
    limits = {item.get('kind'): item for item in data.get('limits') or [] if isinstance(item, dict)}

    def row(item):
        if not isinstance(item, dict):
            return {'used': None, 'resets_at': None}
        value = item.get('utilization_precise', item.get('utilization'))
        if value is None:
            value = item.get('percent_precise', item.get('percent'))
        return {'used': round(value / 100.0, 6) if isinstance(value, (int, float)) else None, 'resets_at': _epoch(item.get('resets_at'))}

    weekly = row(limits.get('weekly_all') or data.get('seven_day'))
    fable = row(limits.get('weekly_scoped')) if limits.get('weekly_scoped') else {'used': None, 'resets_at': None}
    if fable['resets_at'] is None:
        fable['resets_at'] = weekly['resets_at']
    five = row(data.get('five_hour')) if isinstance(data.get('five_hour'), dict) else {'used': 0.0, 'resets_at': None}
    # The settings reset program is distinct from the separate at-limit offer.
    grants = reset_inventory(data.get('cedar_ember'))
    return {'rows': {'5h': five, '7d': weekly, '7d_oi': fable}, 'resets': grants, 'meter': data.get('meter') if isinstance(data.get('meter'), dict) else None, 'extra_usage': (data.get('extra_usage') or {}).get('utilization') if isinstance(data.get('extra_usage'), dict) else None}


def _epoch(text):
    if not isinstance(text, str):
        return None
    from datetime import datetime
    try:
        return int(datetime.fromisoformat(text.replace('Z', '+00:00')).timestamp())
    except ValueError:
        return None


def reset(account, grant_id):
    """Use one free reset. Return ok, surface_denied, rate_limited, or error."""
    status, data = call(account, 'POST', '/api/organizations/%s/reset_rate_limits' % account['organization_uuid'],
                        {'program': 'cedar_ember', 'grant_id': grant_id, 'request_id': str(uuid.uuid4())}, timeout=40)
    if status == 429:
        return 'rate_limited'
    if status == 200 and isinstance(data, dict):
        result = data.get('result')
        if result == 'ineligible' and data.get('reason') == 'surface':
            return 'surface_denied'
        if (result == 'reset' and ('reset' not in data or data['reset'] is True)
                or result == 'ok' and data.get('reset') is True):
            return 'ok'
    return 'error'
