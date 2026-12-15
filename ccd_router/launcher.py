"""Putting the launcher in place for every Desktop profile on this machine.

Desktop starts its Code workers from ~/.config/Claude/claude-code/<version>/<hash>/claude. With the launcher
in place that file is a small script (launcher.sh in the package folder) and the original program sits beside
it as claude.real. The same is done in the parked profiles under ~/.config/Claude-profiles so that a profile
swap keeps routing on.
"""

import os
from pathlib import Path

LAUNCHER = Path(__file__).resolve().parent.parent / 'launcher.sh'
MARKER = 'Claude Desktop Code worker launcher'


def profile_roots():
    home = Path('~/.config/Claude').expanduser()
    parked = Path('~/.config/Claude-profiles').expanduser()
    return [home] + sorted(p for p in parked.glob('*') if p.is_dir())


def program_paths(roots=None):
    for root in (roots if roots is not None else profile_roots()):
        for path in sorted(Path(root).glob('claude-code/*/*/claude')):
            if path.is_file():
                yield path


def state(path):
    """'launcher', 'plain' (the original program) or 'partial' (no .verified beside it yet)."""
    with open(path, 'rb') as handle:
        head = handle.read(2)
    if head == b'#!':
        return 'launcher'
    return 'plain' if path.with_name('.verified').is_file() else 'partial'


def install(roots=None):
    """Put the current launcher in place wherever needed. Returns the paths that were written.

    The original program is never missing under either name and never half-written: the new script is written
    aside and swapped in with one rename, and the program keeps its second name through a hard link.
    """
    text = LAUNCHER.read_text()
    if MARKER not in text:
        raise ValueError('%s does not look like the launcher' % LAUNCHER)
    changed = []
    for path in program_paths(roots):
        kind = state(path)
        if kind == 'partial':
            continue
        incoming = path.with_name('.claude.incoming')
        with open(incoming, 'w') as handle:
            handle.write(text)
        os.chmod(incoming, 0o755)
        if kind == 'plain':
            real = path.with_name('claude.real')
            if real.exists():
                # A newer worker program arrived over an installed launcher: keep the older program aside.
                os.rename(real, real.with_name('claude.real.%d' % int(real.stat().st_mtime)))
            try:
                os.link(path, real)
            except OSError:
                os.rename(path, real)
        elif kind == 'launcher' and path.read_text() == text:
            os.remove(incoming)
            continue
        os.replace(incoming, path)
        changed.append(path)
    return changed
