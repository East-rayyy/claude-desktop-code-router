"""Reading an account's usage from the headers Anthropic sends back with every model reply.

The headers look like (prefix stripped):

    status: allowed | allowed_warning | rejected        overall
    reset, representative-claim, fallback-percentage   overall
    overage-status, overage-disabled-reason            account level
    5h-status, 5h-utilization, 5h-reset                the 5-hour window
    7d-status, 7d-utilization, 7d-reset                the weekly window (all models)
    7d_oi-status, 7d_oi-utilization, 7d_oi-reset,      the Fable weekly window; present on Fable
    7d_oi-usage-scope, 7d_oi-at-limit                  requests only

Utilization is a float from 0 to 1. Verified 2026-12-11 against real replies for Opus, Sonnet,
Haiku and Fable.
"""

PREFIX = 'anthropic-ratelimit-unified-'
TOP = {
    'status': 'status',
    'reset': 'reset',
    'representative-claim': 'representative_claim',
    'fallback-percentage': 'fallback_percentage',
    'overage-status': 'overage_status',
    'overage-disabled-reason': 'overage_disabled_reason',
}
# Canonical window name -> what a person calls it. Any other window name is kept and shown as is.
WINDOW_NAMES = {'5h': '5-hour', '7d': 'Weekly', '7d_oi': 'Fable'}
ORDER = ('5h', '7d', '7d_oi')


def _coerce(field, value):
    if field == 'utilization':
        try:
            return float(value)
        except (TypeError, ValueError):
            return value
    if field == 'reset':
        try:
            return int(value)
        except (TypeError, ValueError):
            return value
    if field == 'at-limit':
        return str(value).lower() == 'true'
    return value


def from_headers(headers):
    """headers: iterable of (name, value). Returns (windows, level).

    windows: {name: {status, utilization, resets_at, at_limit, usage_scope, ...}}
    level:   {status, reset, representative_claim, fallback_percentage, overage_status, overage_disabled_reason, organization_id}
    """
    windows, level = {}, {}
    for name, value in headers:
        name = name.lower()
        if name == 'anthropic-organization-id':
            level['organization_id'] = value
            continue
        if not name.startswith(PREFIX):
            continue
        key = name[len(PREFIX):]
        if key in TOP:
            key = TOP[key]
            level[key] = _coerce('reset' if key == 'reset' else '', value)
            continue
        window, sep, field = key.partition('-')
        if not sep:
            level[key] = value
            continue
        windows.setdefault(window, {})[field.replace('-', '_')] = _coerce(field, value)
    renamed = {}
    for window, fields in windows.items():
        entry = {}
        for field, value in fields.items():
            entry['resets_at' if field == 'reset' else field] = value
        renamed[window] = entry
    return renamed, level


def used_fraction(window, now):
    """How full a window is right now. After its reset time it counts as empty until seen again."""
    if not window:
        return None
    resets_at = window.get('resets_at')
    if isinstance(resets_at, (int, float)) and now >= resets_at:
        return 0.0
    value = window.get('utilization')
    return value if isinstance(value, (int, float)) else None


def in_overage(level):
    """True when the account is visibly being served on usage credit."""
    if not level:
        return False
    if str(level.get('representative_claim') or '').lower() == 'overage':
        return True
    return False


def sorted_windows(windows):
    names = [w for w in ORDER if w in windows] + sorted(w for w in windows if w not in ORDER)
    return names


def label(window):
    return WINDOW_NAMES.get(window, window)
