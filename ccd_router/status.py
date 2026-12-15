"""One view of every account's quotas, shared by the status command, the pill and the tests."""

import copy
import time

from . import config, quota, web_session
from .router import blocked, choose, required_windows

# What each route is called after, and the models it covers. A route is every model that needs the same windows.
ROUTES = (('opus', 'claude-opus-5-5', 'Opus, Sonnet, Haiku'), ('fable', 'claude-fable-5-2', 'Fable'))


def account_view(account, info, now):
    info = info or {}
    rows = []
    for name in quota.ORDER:
        cap = config.cap(account, name) / 100.0
        known = (info.get('windows') or {}).get(name) or {}
        used = quota.used_fraction(known, now) if known else None
        resets_at = known.get('resets_at')
        resets_at = resets_at if isinstance(resets_at, (int, float)) else None
        rows.append({
            'window': name, 'label': quota.label(name), 'used': used, 'cap': cap,
            'left': None if used is None else max(0.0, cap - used),
            'resets_at': resets_at, 'status': known.get('status'),
            # The reset time has passed, so the window reads as empty; the next request confirms it.
            'stale': bool(known) and resets_at is not None and now >= resets_at,
        })
    return {
        'email': account['email'], 'rows': rows, 'requests': int(info.get('requests') or 0), 'observed_at': info.get('observed_at'),
        'refused': info.get('last_auth_error') or None, 'overage': quota.in_overage(info.get('level')), 'level': info.get('level') or {},
    }


def overview(cfg, state, now=None):
    """Per account: every quota with used, cap, left before the router moves on and reset time. Plus which
    account each route would use right now and why the accounts before it were passed over."""
    now = time.time() if now is None else now
    accounts = state.get('accounts') or {}
    views = []
    for account in cfg['accounts']:
        view = account_view(account, accounts.get(account['email']), now)
        view['refused_now'] = any(str(reason).startswith('credential refused') for reason in blocked(account, state, ('5h',), now))
        views.append(view)
    routes = {}
    for key, model, covers in ROUTES:
        chosen, passed = choose(cfg['accounts'], state, required_windows(model), now)
        routes[key] = {'account': chosen['email'] if chosen else None, 'passed': passed, 'covers': covers}
    return {'accounts': views, 'routes': routes, 'desktop_account': cfg.get('desktop_account') or None}


def with_reports(cfg, state, fetch=True):
    """Lay each account's usage report (the numbers Desktop itself reads) over what the router last saw in that
    account's replies. Returns (state, source per account: 'report' or 'router')."""
    state = copy.deepcopy(state)
    sources = {}
    for account in cfg['accounts']:
        email = account['email']
        report = None
        if fetch:
            try:
                report = web_session.usage(account)
            except Exception:   # no stored sign-in, locked keyring, no connection: fall back to what was seen
                report = None
        if report:
            windows = dict((((state.get('accounts') or {}).get(email) or {}).get('windows')) or {})
            for window, row in report['rows'].items():
                if row['used'] is not None:
                    windows[window] = {'utilization': row['used'], 'status': 'allowed'}   # no reset time: no window is running
                    if row['resets_at']:
                        windows[window]['resets_at'] = row['resets_at']
            state.setdefault('accounts', {}).setdefault(email, {})['windows'] = windows
            sources[email] = 'report'
        else:
            sources[email] = 'router'
    return state, sources


def until(when, now=None):
    if not isinstance(when, (int, float)):
        return 'not seen yet'
    now = time.time() if now is None else now
    seconds = int(when - now)
    if seconds <= 0:
        return 'reset time passed'
    minutes = seconds // 60
    if minutes < 60:
        return 'in %dm' % minutes
    if minutes < 24 * 60:
        return 'in %dh %02dm' % (minutes // 60, minutes % 60)
    return 'in %dd %dh' % (minutes // 1440, minutes % 1440 // 60)


def stamp(when):
    return time.strftime('%a %d %b %H:%M', time.localtime(when)) if isinstance(when, (int, float)) else 'not seen yet'


def percent(fraction):
    return '%d%%' % int(round(fraction * 100))
