"""The quota pill: a small white capsule that sits inside Claude Desktop's window.

What it does:
  - Shows only while Claude Desktop is running AND is the front window. Hidden on Alt+Tab, minimise, close.
  - Lives inside Desktop's window area, can be dragged within it (never past its edges), follows the window on
    move, resize, screen and workspace change, is in no taskbar or Alt+Tab list, and remembers its position.
  - Collapsed: the account the router is using now and how much it has left before the router moves on.
  - Clicked, for the selected account (switch with the buttons at the top): "Plan usage", one block per limit
    drawn the way Desktop's usage card draws it (name and percent used, the bar, when it resets), then
    "Free resets", one line per limit with its "Reset for free" button while the service offers one and
    the count and eligibility otherwise. Quotas and caps are not editable here.
  - The one action: "Reset for free", per account and limit, only while that reset is offered, with a
    confirmation step; the same call Desktop makes.
Numbers come from the usage report Desktop itself reads (through each account's stored Desktop sign-in); when
that is not available for an account, from what the router last saw in that account's replies.

  code-router pill            run it in the foreground
  code-router pill start      start it detached unless it is already running
  code-router pill stop
  code-router pill --demo     show it with made-up numbers, wherever Desktop is (for looking at it)

Its size is the "pill_scale" setting in the router's settings file (1.0 is the original size, 1.5 half again as large).
"""

import json
import math
import os
import signal
import subprocess
import sys
import threading
import time

import gi
gi.require_version('Gdk', '3.0')
gi.require_version('Gtk', '3.0')
from gi.repository import GLib, Gdk, Gtk
import cairo

from . import cli, config, launcher, web_session
from .store import Store
from .router import choose, required_windows

TICK_MS = 200
USAGE_EVERY = 240
STATE = 'pill.json'
INK = (0.12, 0.12, 0.11)
SOFT = (0.36, 0.35, 0.32)
FAINT = (0.55, 0.54, 0.50)
TRACK = (0.90, 0.89, 0.87)
CORAL = (0.85, 0.47, 0.34)
AMBER = (0.80, 0.58, 0.20)
LIMIT_NAMES = {'5h': '5-hour limit', '7d': 'Weekly · all models', '7d_oi': 'Weekly · Fable'}   # the names Desktop's usage card uses
def scale_of(cfg):
    """The pill's size: the "pill_scale" setting (1.0 is the size it was drawn at, 1.5 half again as large)."""
    try:
        return min(4.0, max(0.5, float((cfg or {}).get('pill_scale') or 1.0)))
    except (TypeError, ValueError):
        return 1.0


def css(scale):
    """The pill's styling at a given size."""
    px = lambda value: '%dpx' % int(round(value * scale))
    button = ('font-family: Inter; font-size: %s; font-weight: 600; background-image: none; border-radius: %s; border: none; min-height: 0; outline-width: 0;'
              % (px(11), px(12)))
    return ('''
window { background: transparent; }
separator { background-color: #e9e7e1; min-height: %(line)s; }
.name { font-family: Inter; font-size: %(name)s; font-weight: 700; color: #1f1e1d; }
.left { font-family: Inter; font-size: %(name)s; font-weight: 500; color: #3f3d38; }
.chev { font-family: Inter; font-size: %(small)s; color: #8a877e; }
.heading { font-family: Inter; font-size: %(small)s; font-weight: 700; color: #8a877e; letter-spacing: 0.04em; }
.rowlabel { font-family: Inter; font-size: %(name)s; color: #3f3d38; min-width: %(label_width)s; }
.num { font-family: Inter; font-size: %(name)s; font-weight: 600; color: #1f1e1d; min-width: %(num_width)s; }
.when { font-family: Inter; font-size: %(mid)s; color: #8a877e; }
.note { font-family: Inter; font-size: %(mid)s; color: #8a877e; }
.alert { font-family: Inter; font-size: %(mid)s; color: #d97757; }
.ask { font-family: Inter; font-size: %(mid)s; color: #1f1e1d; }
button.reset { %(button)s color: #ffffff; background-color: #d97757; padding: %(pad_y)s %(pad_x)s; min-width: %(button_width)s; }
button.reset:hover { background-color: #c96442; }
button.quiet { %(button)s color: #3f3d38; background-color: #f0eee8; padding: %(pad_y)s %(pad_x)s; min-width: %(button_width)s; }
button.quiet:hover { background-color: #e5e3dd; }
button.seg { %(button)s color: #5c5a55; background-color: #f0eee8; padding: %(pad_y)s %(pad_seg)s; }
button.seg:checked { background-color: #1f1e1d; color: #ffffff; }
''' % {'name': px(12), 'mid': px(11), 'small': px(10), 'label_width': px(52), 'num_width': px(78), 'button': button,
      'pad_y': px(3), 'pad_x': px(10), 'pad_seg': px(11), 'line': px(1), 'button_width': px(104)}).encode()


def sh(*args):
    try:
        return subprocess.run(list(args), capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ''


def desktop_window():
    """X window id of Claude Desktop's main window, or 0 when Desktop is not running."""
    ids = sh('xdotool', 'search', '--classname', 'com.anthropic.claude').split()
    best = (0, 0)
    for item in ids:
        if not item.isdigit():
            continue
        width = sh('xdotool', 'getwindowgeometry', '--shell', item)
        if 'WIDTH=' not in width:
            continue
        size = int(width.split('WIDTH=')[1].split()[0])
        if size > best[1]:
            best = (int(item), size)
    return best[0]


def geometry(window):
    out = sh('xdotool', 'getwindowgeometry', '--shell', str(window))
    try:
        values = dict(line.split('=', 1) for line in out.splitlines() if '=' in line)
        return int(values['X']), int(values['Y']), int(values['WIDTH']), int(values['HEIGHT'])
    except (KeyError, ValueError):
        return None


def active_window():
    out = sh('xdotool', 'getactivewindow')
    return int(out) if out.isdigit() else 0


def when(resets_at, now):
    if not resets_at:
        return ''
    local = time.localtime(resets_at)
    if time.strftime('%Y %m %d', local) == time.strftime('%Y %m %d', time.localtime(now)):
        text = time.strftime('%H:%M', local)
    elif resets_at - now < 7 * 86400:
        text = time.strftime('%a %H:%M', local)
    else:
        text = time.strftime('%d %b %H:%M', local)
    minutes = int((resets_at - now) // 60)
    if minutes < 60:
        return '%s (in %dm)' % (text, minutes)
    if minutes < 24 * 60:
        return '%s (in %dh)' % (text, minutes // 60)
    return '%s (in %dd)' % (text, minutes // 1440)


def percent(fraction):
    return '%d%%' % int(round(fraction * 100))


class Ring(Gtk.DrawingArea):
    """Desktop's little usage ring: a light track with a coral arc for what is used."""

    def __init__(self, size=16):
        super().__init__()
        self.scale = size / 16.0
        self.set_size_request(size, size)
        self.set_valign(Gtk.Align.CENTER)
        self.used = None
        self.connect('draw', self.on_draw)

    def on_draw(self, area, cr):
        side = area.get_allocated_width()
        radius = side / 2.0 - 1.5 * self.scale
        cr.set_line_width(2.4 * self.scale)
        cr.set_source_rgb(*TRACK)
        cr.arc(side / 2.0, side / 2.0, radius, 0, 2 * math.pi)
        cr.stroke()
        if self.used is not None:
            cr.set_source_rgb(*CORAL)
            cr.arc(side / 2.0, side / 2.0, radius, -math.pi / 2, -math.pi / 2 + 2 * math.pi * min(1.0, max(0.0, self.used)))
            cr.stroke()
        return False


class Bar(Gtk.DrawingArea):
    """Desktop's usage bar: a light track filled from the left with what is used, coloured by how close the limit
    is (ink, amber from the warning threshold, coral from the critical one)."""

    def __init__(self, width=240, height=6):
        super().__init__()
        self.set_size_request(width, height)
        self.set_hexpand(True)
        self.set_valign(Gtk.Align.CENTER)
        self.used = None
        self.warning = 0.75
        self.critical = 0.90
        self.connect('draw', self.on_draw)

    def on_draw(self, area, cr):
        width, height = area.get_allocated_width(), area.get_allocated_height()
        r = height / 2.0
        cr.set_source_rgb(*TRACK)
        self._round(cr, width, height, r)
        cr.fill()
        if self.used is not None:
            used = min(1.0, max(0.0, self.used))
            cr.set_source_rgb(*(CORAL if used >= self.critical else AMBER if used >= self.warning else INK))
            self._round(cr, max(height, width * used), height, r)
            cr.fill()
        return False

    @staticmethod
    def _round(cr, width, height, r):
        cr.new_sub_path()
        cr.arc(width - r, r, r, -math.pi / 2, 0)
        cr.arc(width - r, height - r, r, 0, math.pi / 2)
        cr.arc(r, height - r, r, math.pi / 2, math.pi)
        cr.arc(r, r, r, math.pi, 1.5 * math.pi)
        cr.close_path()


def rounded(cr, x, y, width, height, top, bottom):
    cr.new_sub_path()
    cr.arc(x + width - top, y + top, top, -math.pi / 2, 0)
    cr.arc(x + width - bottom, y + height - bottom, bottom, 0, math.pi / 2)
    cr.arc(x + bottom, y + height - bottom, bottom, math.pi / 2, math.pi)
    cr.arc(x + top, y + top, top, math.pi, 1.5 * math.pi)
    cr.close_path()


class Pill(Gtk.Window):
    def __init__(self, demo=False):
        super().__init__(type=Gtk.WindowType.POPUP)
        self.demo = demo
        self.set_decorated(False)
        self.set_resizable(False)
        self.set_app_paintable(True)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_type_hint(Gdk.WindowTypeHint.DOCK)
        visual = self.get_screen().get_rgba_visual()
        if visual:
            self.set_visual(visual)
        self.cfg = config.load()
        self.scale = scale_of(self.cfg)
        self.px = lambda value: int(round(value * self.scale))
        style = Gtk.CssProvider()
        style.load_from_data(css(self.scale))
        Gtk.StyleContext.add_provider_for_screen(self.get_screen(), style, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK | Gdk.EventMask.POINTER_MOTION_MASK)
        self.connect('draw', self.on_draw)
        self.connect('button-press-event', self.on_press)
        self.connect('motion-notify-event', self.on_motion)
        self.connect('button-release-event', self.on_release)
        self.connect('destroy', Gtk.main_quit)

        self.accounts = self.cfg['accounts']
        self.store = Store(config.state_path())
        self.usage = {}
        self.failures = {}
        self.expanded = False
        self.selected = None
        self.pending = None          # (email, window, grant id) awaiting confirmation
        self.resetting = False
        self.reset_surface_denied = set()
        self.usage_lock = threading.Lock()
        self.notice = None           # (email, text) said after a reset attempt
        self.press = None
        self.moved = False
        self.last_width = 0
        self.off_x = self.off_y = None
        self.rect = None
        self.stop = threading.Event()
        self.load_state()

        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.add(self.box)
        self.rebuild()
        self.refresh_usage()
        threading.Thread(target=self.usage_loop, daemon=True).start()
        GLib.timeout_add(TICK_MS, self.tick)
        GLib.timeout_add_seconds(30, self.maintain)

    # ---- shape ------------------------------------------------------------------------------------------
    def on_draw(self, window, cr):
        width, height = window.get_allocated_width(), window.get_allocated_height()
        px = self.px
        cr.set_operator(cairo.OPERATOR_CLEAR)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        if self.expanded:
            cr.set_source_rgba(0, 0, 0, 0.10)
            rounded(cr, px(1), px(4), width - px(2), height - px(2), px(16), px(14))
            cr.fill()
            cr.set_source_rgba(1, 1, 1, 1)
            rounded(cr, 0, 0, width - px(1), height - px(6), px(16), px(14))
            cr.fill()
        else:
            cr.set_source_rgba(0, 0, 0, 0.12)
            rounded(cr, px(1), px(3), width - px(2), height - px(2), (height - px(4)) / 2.0, (height - px(4)) / 2.0)
            cr.fill()
            cr.set_source_rgba(1, 1, 1, 1)
            rounded(cr, 0, 0, width - px(1), height - px(4), (height - px(4)) / 2.0, (height - px(4)) / 2.0)
            cr.fill()
        return False

    def on_press(self, window, event):
        if event.button != 1:
            return False
        self.press = (event.x_root, event.y_root, self.off_x, self.off_y)
        self.moved = False
        return True

    def on_motion(self, window, event):
        if not self.press:
            return False
        dx, dy = event.x_root - self.press[0], event.y_root - self.press[1]
        if abs(dx) + abs(dy) > self.px(4):
            self.moved = True
        if self.moved:
            self.off_x, self.off_y = self.press[2] + dx, self.press[3] + dy
            self.place()
        return True

    def on_release(self, window, event):
        if not self.press:
            return False
        self.press = None
        if self.moved:
            self.save_state()
        else:
            self.expanded = not self.expanded
            self.pending = None
            self.rebuild()
            self.place()
            self.save_state()
        return True

    # ---- remembering -------------------------------------------------------------------------------------
    def load_state(self):
        try:
            saved = json.loads(config.path().with_name(STATE).read_bytes())
        except (OSError, ValueError):
            saved = {}
        self.off_x, self.off_y = saved.get('x'), saved.get('y')
        self.placed = False
        self.right = saved.get('right')       # distance from the pill's right edge to Desktop's, kept when its width changes
        self.expanded = bool(saved.get('expanded'))
        self.selected = saved.get('account')

    def save_state(self):
        os.umask(0o077)
        right = self.rect[2] - self.last_width - self.off_x if self.rect and self.last_width and self.off_x is not None else None
        config.path().with_name(STATE).write_text(json.dumps({'x': self.off_x, 'y': self.off_y, 'right': right, 'expanded': self.expanded, 'account': self.selected}) + '\n')

    # ---- content -----------------------------------------------------------------------------------------
    def quota(self, account, now):
        """Rows for one account: used, cap, left before the router moves on, reset time; plus offered resets."""
        email = account['email']
        state = ((self.store.snapshot().get('accounts') or {}).get(email) or {})
        report = self.usage.get(email)
        rows = []
        for window in ('5h', '7d', '7d_oi'):
            cap = config.cap(account, window) / 100.0
            known = report['rows'][window] if report else (((state.get('windows') or {}).get(window)) or None)
            used = resets_at = None
            if known:
                used = known.get('used') if 'used' in known else known.get('utilization')
                resets_at = known.get('resets_at')
                if isinstance(used, (int, float)) and isinstance(resets_at, (int, float)) and now >= resets_at and not report:
                    used = 0.0
            grants = web_session.offered((report or {}).get('resets'), window, now)
            rows.append({'window': window, 'used': used, 'cap': cap, 'left': None if used is None else max(0.0, cap - used), 'resets_at': resets_at, 'grants': grants,
                         'from_router': bool(known) and not report})
        return rows

    def route(self, now, model='claude-opus-5-5'):
        """(account serving Opus/Sonnet now, why earlier accounts were passed over) or (None, reasons)."""
        state = self.store.snapshot()
        # Freshen the streamed state with the reports: an account whose report shows a quota past its cap is out.
        for account in self.accounts:
            report = self.usage.get(account['email'])
            if report:
                known = dict((state.get('accounts') or {}).get(account['email']) or {})
                known['windows'] = dict(known.get('windows') or {})
                for window, row in report['rows'].items():
                    if row['used'] is not None:
                        known['windows'][window] = {'utilization': row['used'], 'resets_at': row['resets_at'] or 0, 'status': 'allowed'}
                state.setdefault('accounts', {})[account['email']] = known
        chosen, passed = choose(self.accounts, state, required_windows(model), now)
        return chosen, passed

    def rebuild(self):
        for child in self.box.get_children():
            self.box.remove(child)
        now = time.time()
        chosen, passed = self.route(now)
        account = chosen or (self.accounts[0] if self.accounts else None)
        rows = self.quota(account, now) if account else []
        # What the collapsed pill shows: the tightest of the quotas every request needs (5-hour and weekly).
        binding = min((r for r in rows if r['left'] is not None and r['window'] in ('5h', '7d')), key=lambda r: r['left'], default=None)

        head = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=self.px(7))
        head.set_margin_start(self.px(11))
        head.set_margin_end(self.px(12))
        head.set_margin_top(self.px(8 if not self.expanded else 9))
        head.set_margin_bottom(self.px(8 if not self.expanded else 7))
        self.ring = Ring(self.px(16))
        self.ring.used = binding['used'] if binding else None
        head.pack_start(self.ring, False, False, 0)
        short = account['email'].split('@')[0] if account else 'no accounts'
        title = Gtk.Label(label=short.capitalize() if short.islower() else short)
        title.get_style_context().add_class('name')
        head.pack_start(title, False, False, 0)
        text = 'left' if binding else ''
        if binding:
            text = 'all used' if chosen is None else '%s left' % percent(binding['left'])
        self.head_left = Gtk.Label(label=text)
        self.head_left.get_style_context().add_class('alert' if binding and (chosen is None or binding['left'] <= 0) else 'left')
        head.pack_start(self.head_left, False, False, 0)
        chevron = Gtk.Label(label='▴' if self.expanded else '▾')
        chevron.get_style_context().add_class('chev')
        head.pack_end(chevron, False, False, 0)
        self.box.pack_start(head, False, False, 0)

        if self.expanded and self.accounts:
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=self.px(8))
            card.set_margin_start(self.px(12))
            card.set_margin_end(self.px(12))
            card.set_margin_bottom(self.px(13))
            line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=self.px(6))
            heading = Gtk.Label(label='CODE ACCOUNTS')
            heading.get_style_context().add_class('heading')
            line.pack_start(heading, False, False, 0)
            line.pack_end(self.segmented(), False, False, 0)
            card.pack_start(line, False, False, 0)
            shown = next((a for a in self.accounts if a['email'] == self.selected), None) or account
            card.pack_start(self.account_card(shown, now), False, False, 0)
            self.box.pack_start(card, False, False, 0)
        self.show_all()
        GLib.idle_add(self.place)

    def segmented(self):
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=self.px(3))
        group = None
        for account in self.accounts:
            short = account['email'].split('@')[0]
            button = Gtk.RadioButton.new_with_label_from_widget(group, short.capitalize() if short.islower() else short)
            if group is None:
                group = button
            button.set_mode(False)
            button.get_style_context().add_class('seg')
            button.set_active(account['email'] == (self.selected or (self.accounts[0]['email'] if self.accounts else None)))
            button.connect('toggled', self.on_select, account['email'])
            box.pack_start(button, False, False, 0)
        return box

    def on_select(self, button, email):
        if button.get_active() and self.selected != email:
            self.selected = email
            self.pending = None
            self.save_state()
            self.rebuild()

    def heading(self, text):
        label = Gtk.Label(label=text)
        label.get_style_context().add_class('heading')
        label.set_halign(Gtk.Align.START)
        return label

    def separator(self):
        line = Gtk.Separator.new(Gtk.Orientation.HORIZONTAL)
        line.set_margin_top(self.px(3))
        line.set_margin_bottom(self.px(3))
        return line

    def thresholds(self, email):
        """(warning, critical) fractions of a limit at which the service colours it, from its own report."""
        meter = (self.usage.get(email) or {}).get('meter') or {}
        try:
            return float(meter['warning']) / 100.0, float(meter['critical']) / 100.0
        except (KeyError, TypeError, ValueError):
            return 0.75, 0.90

    def limit_block(self, row, account, now):
        """One limit the way Desktop's usage card draws it: name and percent used, the bar, then when it resets."""
        block = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=self.px(3))
        line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=self.px(8))
        label = Gtk.Label(label=LIMIT_NAMES[row['window']])
        label.get_style_context().add_class('rowlabel')
        label.set_xalign(0.0)
        line.pack_start(label, True, True, 0)
        number = Gtk.Label(label='not seen yet' if row['used'] is None else '%d%% used' % int(round(row['used'] * 100)))
        number.get_style_context().add_class('num')
        line.pack_end(number, False, False, 0)
        block.pack_start(line, False, False, 0)
        bar = Bar(self.px(240), self.px(6))
        bar.used = row['used']
        bar.warning, bar.critical = self.thresholds(account['email'])
        block.pack_start(bar, False, False, 0)
        text = ('Resets %s' % when(row['resets_at'], now)) if row['resets_at'] else ('Not running yet' if row['window'] == '5h' else 'No reset time yet')
        if row['cap'] < 1:
            text += '   ·   the router moves on at %s used' % percent(row['cap'])
        hint = Gtk.Label(label=text)
        hint.get_style_context().add_class('when')
        hint.set_halign(Gtk.Align.START)
        block.pack_start(hint, False, False, 0)
        return block

    def resets_rows(self, account, now):
        """One line per limit with its free reset while the service offers one; always present, per selected account."""
        rows = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=self.px(7))
        email = account['email']
        report = self.usage.get(email)
        if not report or report.get('resets') is None:
            text = 'Loading resets…' if email not in self.usage else 'Reset data unavailable · retrying on refresh'
            note = Gtk.Label(label=text)
            note.get_style_context().add_class('when')
            rows.pack_start(note, False, False, 0)
        else:
            for row in self.quota(account, now):
                window, grants = row['window'], row['grants']
                line = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=self.px(8))
                title = LIMIT_NAMES[window]
                count = sum(g['resets_left'] for g in grants)
                label = Gtk.Label(label=f'{title}  ·  {count} left')
                label.get_style_context().add_class('rowlabel' if count else 'when')
                label.set_xalign(0.0)
                line.pack_start(label, True, True, 0)
                rows.pack_start(line, False, False, 0)
                if not grants:
                    continue
                grant = grants[0]
                expiry = web_session._epoch(grant.get('ends_at'))
                if expiry:
                    hint = 'Expires ' + time.strftime('%d %b %Y, %H:%M', time.localtime(expiry))
                    if len({g.get('ends_at') for g in grants}) > 1:
                        hint = 'Selected reset: ' + hint.lower()
                    if window == '7d_oi' and 'five_hour' in grant['clears']:
                        hint += ' · also refills 5-hour limit'
                    detail = Gtk.Label(label=hint)
                    detail.get_style_context().add_class('when')
                    detail.set_xalign(0.0)
                    rows.pack_start(detail, False, False, 0)
                if email in self.reset_surface_denied:
                    status = Gtk.Label(label='Use Claude Usage settings')
                    status.get_style_context().add_class('when')
                    line.pack_end(status, False, False, 0)
                elif not grant.get('claimable'):
                    status = Gtk.Label(label='At limit only' if grant.get('requires_limit') else 'Not usable now')
                    status.get_style_context().add_class('when')
                    line.pack_end(status, False, False, 0)
                elif self.pending == (email, window, grant['id']):
                    rows.pack_start(self.confirm(row), False, False, 0)
                else:
                    button = Gtk.Button.new_with_label('Reset for free')
                    button.get_style_context().add_class('reset')
                    button.set_sensitive(not self.resetting)
                    button.connect('clicked', self.on_reset_ask, account, window, grant['id'])
                    line.pack_end(button, False, False, 0)
        if self.notice and self.notice[0] == account['email']:
            note = Gtk.Label(label=self.notice[1])
            note.get_style_context().add_class('alert' if self.notice[2] else 'note')
            note.set_halign(Gtk.Align.END)
            rows.pack_start(note, False, False, 0)
        return rows

    def account_card(self, account, now):
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=self.px(7))
        card.pack_start(self.heading('PLAN USAGE'), False, False, 0)
        for row in self.quota(account, now):
            card.pack_start(self.limit_block(row, account, now), False, False, 0)
        card.pack_start(self.separator(), False, False, 0)
        card.pack_start(self.heading('FREE RESETS'), False, False, 0)
        card.pack_start(self.resets_rows(account, now), False, False, 0)

        def name(item):
            return item['email'].split('@')[0].capitalize() if item else 'nobody'
        note_text = 'Opus, Sonnet → %s   ·   Fable → %s' % (name(self.route(now)[0]), name(self.route(now, 'claude-fable-5-2')[0]))
        note = Gtk.Label(label=note_text)
        note.get_style_context().add_class('note')
        note.set_halign(Gtk.Align.END)
        card.pack_start(note, False, False, 0)
        return card

    def confirm(self, row):
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=self.px(6))
        ask = Gtk.Label(label='Use 1 reset?')
        ask.get_style_context().add_class('ask')
        box.pack_start(ask, False, False, 0)
        yes = Gtk.Button.new_with_label('Reset for free')
        yes.get_style_context().add_class('reset')
        yes.connect('clicked', self.on_reset_go)
        box.pack_start(yes, False, False, 0)
        no = Gtk.Button.new_with_label('Cancel')
        no.get_style_context().add_class('quiet')
        no.connect('clicked', self.on_reset_cancel)
        box.pack_start(no, False, False, 0)
        return box

    def on_reset_ask(self, button, account, window, grant_id):
        if self.resetting or account['email'] in self.reset_surface_denied:
            return
        self.pending = (account['email'], window, grant_id)
        self.notice = None
        self.rebuild()

    def on_reset_cancel(self, button):
        self.pending = None
        self.rebuild()

    def on_reset_go(self, button):
        if not self.pending or self.resetting:
            return
        email, window, grant_id = self.pending
        self.pending = None
        if email in self.reset_surface_denied:
            self.rebuild()
            return
        account = next(a for a in self.accounts if a['email'] == email)
        self.resetting = True
        self.notice = (email, 'Checking reset eligibility…', False)
        self.rebuild()

        def complete(ok, text, denied):
            self.resetting = False
            if denied:
                self.reset_surface_denied.add(email)
            self.notice = (email, text, not ok)
            self.rebuild()

        def work():
            ok, denied = False, False
            text = 'Reset status unknown. Check usage before retrying.'
            with self.usage_lock:
                try:
                    fresh = web_session.usage(account)
                    choices = web_session.offered(fresh.get('resets'), window)
                    if not any(g['id'] == grant_id and g.get('claimable') for g in choices):
                        text = 'Reset availability changed. Nothing submitted.'
                    else:
                        result = web_session.reset(account, grant_id)
                        ok = result == 'ok'
                        denied = result == 'surface_denied'
                        if denied:
                            text = 'Claude declined this reset here. Use Claude Usage settings.'
                        else:
                            text = 'Limit reset.' if ok else 'Reset not confirmed. Check usage.'
                except Exception:
                    pass  # Never retry a redemption automatically after an ambiguous response.
                self._load_usage()
            GLib.idle_add(complete, ok, text, denied)
        threading.Thread(target=work, daemon=True).start()

    # ---- numbers from Desktop's own usage report ---------------------------------------------------------
    def load_usage(self):
        with self.usage_lock:
            self._load_usage()

    def _load_usage(self):
        for account in self.accounts:
            try:
                self.usage[account['email']] = web_session.usage(account)
                self.failures.pop(account['email'], None)
            except web_session.NoSession as e:
                self.usage[account['email']] = None
                self.failures[account['email']] = str(e)
            except Exception as error:   # anything else (a damaged cookie store, an unexpected report) must not stop the refreshes
                self.usage[account['email']] = None
                self.failures[account['email']] = type(error).__name__
            else:
                for window, row in self.usage[account['email']]['rows'].items():
                    if row['used'] is not None:
                        try:
                            self.store.report(account['email'], window, row['used'], row['resets_at'], int(time.time()))
                        except (OSError, ValueError):
                            pass
        GLib.idle_add(self.rebuild)

    def refresh_usage(self):
        threading.Thread(target=self.load_usage, daemon=True).start()

    def usage_loop(self):
        while not self.stop.wait(USAGE_EVERY):
            self.load_usage()

    # ---- keeping routing on ---------------------------------------------------------------------------------
    def maintain(self):
        """Housekeeping runs off the window's thread, so a router that is down cannot freeze the pill."""
        threading.Thread(target=self.housekeeping, daemon=True).start()
        return True

    def housekeeping(self):
        """Runs while Desktop runs: bring the router back if it died, and put the launcher back if a Desktop
        update replaced the worker program (which would silently turn routing off)."""
        try:
            if cli.health() is None:
                cli.ensure(True)
                print('%s router was not answering; started it again' % time.strftime('%H:%M:%S'), flush=True)
            setting = os.path.expanduser('~/.config/claude-code-account-router/setting')
            wanted = 'router'
            if os.path.isfile(setting):
                wanted = open(setting).read().strip() or 'router'
            if wanted == 'router':   # with routing switched off on purpose (code-account A or B) the launcher is left alone
                for path in launcher.install():
                    print('%s launcher written again after a Desktop update: %s' % (time.strftime('%H:%M:%S'), path), flush=True)
        except Exception as error:   # never let a housekeeping failure take the pill down
            print('%s housekeeping skipped: %s %s' % (time.strftime('%H:%M:%S'), type(error).__name__, error), flush=True)
        return True

    # ---- following Desktop's window -----------------------------------------------------------------------
    def place(self):
        if not self.get_realized():
            return
        rect = self.rect
        if not rect:
            return
        natural = self.get_preferred_size()[1]
        width, height = max(1, natural.width), max(1, natural.height)
        rx, ry, rw, rh = rect
        if self.last_width and width != self.last_width:
            self.off_x -= width - self.last_width       # keep the pill's right edge still when the card opens or closes
        self.last_width = width
        if self.right is not None and not self.placed:      # the first placement follows the remembered right edge, whatever the card's width
            self.off_x, self.off_y, self.placed = rw - width - self.right, self.off_y if self.off_y is not None else self.px(8), True
        if self.off_x is None or self.off_y is None:
            self.off_x, self.off_y = rw - width - self.px(66), self.px(8)
        self.off_x = min(max(0, self.off_x), max(0, rw - width))
        self.off_y = min(max(0, self.off_y), max(0, rh - height))
        self.move(rx + self.off_x, ry + self.off_y)
        try:
            self.get_window().raise_()
        except AttributeError:
            pass

    def tick(self):
        now = time.time()
        if self.demo:
            self.rect = geometry(desktop_window()) or (0, 30, 2560, 1515)
            if not self.get_visible():
                self.show_all()
            self.place()
            return True
        window = active_window()
        # Several Desktop windows can have the same size, including on other workspaces.
        # Follow the focused one, not whichever the width-based search happens to return.
        if not window or str(window) not in sh('xdotool', 'search', '--onlyvisible', '--classname', 'com.anthropic.claude').split():
            if self.get_visible():
                self.hide()
            self.rect = None
            return True
        rect = geometry(window)
        if not rect:
            return True
        moved = rect != self.rect
        self.rect = rect
        if not self.get_visible():
            self.show_all()
            self.place()
        elif moved:
            self.place()
        return True


def demo_run():
    """The pill with made-up numbers, for looking at it without touching an account."""
    real = {name: getattr(web_session, name) for name in ('usage', 'reset')}

    ranked = [account['email'] for account in config.load()['accounts']]

    def fake_usage(account):
        first = ranked[:1] == [account['email']]
        return {'rows': {'5h': {'used': 0.42 if first else 0.0, 'resets_at': int(time.time()) + 3 * 3600},
                         '7d': {'used': 0.88 if first else 0.12, 'resets_at': int(time.time()) + 2 * 86400 + 7 * 3600},
                         '7d_oi': {'used': 1.0 if first else 0.30, 'resets_at': int(time.time()) + 2 * 86400 + 7 * 3600}},
                'resets': [{'id': 'demo', 'clears': ['five_hour'], 'resets_left': 1, 'claimable': True}] if first else [], 'extra_usage': None, 'meter': {'warning': 75, 'critical': 90}}

    def fake_reset(account, grant):
        return 'unavailable'
    web_session.usage, web_session.reset = fake_usage, fake_reset
    try:
        Pill(demo=True)
        Gtk.main()
    finally:
        web_session.usage, web_session.reset = real


def run(demo=False):
    if demo:
        demo_run()
        return 0
    os.umask(0o077)
    pid_file = config.path().with_name('pill.pid')
    if cli.pill_pid():
        print('a quota pill is already running (pid %d)' % cli.pill_pid())
        return 0
    pid_file.write_text('%d\n' % os.getpid())

    def bye(*_):
        Gtk.main_quit()
    signal.signal(signal.SIGTERM, bye)
    try:
        Pill()
        Gtk.main()
    finally:
        try:
            pid_file.unlink()
        except OSError:
            pass
    return 0
