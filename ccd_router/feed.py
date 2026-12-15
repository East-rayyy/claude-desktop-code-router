"""Anthropic's signed stable feed for Claude Desktop, and the Code worker releases.

Everything here only reads from the network and writes inside the download cache. Nothing is installed.

Desktop packages come from the stable suite of the apt feed this machine already trusts
(/usr/share/keyrings/claude-desktop-archive-keyring.asc): the Release file's signature is verified, the package
index must hash to what the signed Release lists, and a package must hash to what that index lists. A package
that fails any of these is refused before anything looks inside it.

The Code worker (the program Desktop starts for each Code session) comes from the same host, verified against the
release manifest Desktop itself verifies it against. That manifest is served over HTTPS and is not separately
signed, which is the same trust Desktop applies when it downloads a worker.
"""

import functools
import gzip
import hashlib
import json
import os
import re
import subprocess
import urllib.request
from pathlib import Path

BASE = 'https://downloads.claude.ai/'
FEED = BASE + 'claude-desktop/apt/stable/'
WORKERS = BASE + 'claude-code-releases/'
KEYRING = Path('/usr/share/keyrings/claude-desktop-archive-keyring.asc')
PACKAGE = 'claude-desktop'
PLATFORM = 'linux-x64'                    # verified for amd64 only; package_entry refuses other machines
VERSION = re.compile(r'[0-9]+(?:\.[0-9]+){2}')
SHA256 = re.compile(r'[0-9a-f]{64}')
LIMITS = {'release': 256 * 1024, 'signature': 64 * 1024, 'index': 8 * 1024 * 1024, 'manifest': 256 * 1024,
          'package': 512 * 1024 * 1024}
ENV = {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}
CACHE = Path('~/.cache/claude-desktop-updater').expanduser()


class FeedError(Exception):
    """The feed could not be read or something in it did not verify. The message never contains a secret."""


class Unreachable(FeedError):
    """Nothing could be fetched just now (no network, the host did not answer). Not a finding about a candidate."""


def cache_dir():
    """Where downloads are kept between runs."""
    return Path(os.environ.get('CCD_UPDATER_CACHE') or CACHE).expanduser()


def run(*args, timeout=60):
    try:
        return subprocess.run(args, env=ENV, capture_output=True, check=True, timeout=timeout).stdout
    except subprocess.CalledProcessError as error:
        raise FeedError('%s did not answer as expected (exit %s)' % (Path(args[0]).name, error.returncode)) from None
    except (OSError, subprocess.SubprocessError) as error:
        raise FeedError('%s could not be run (%s)' % (Path(args[0]).name, type(error).__name__)) from None


def digest(path):
    sha = hashlib.sha256()
    with open(path, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            sha.update(chunk)
    return sha.hexdigest()


def compare_versions(a, b):
    """-1, 0 or 1 the way dpkg orders version strings."""
    if a == b:
        return 0
    result = subprocess.run(('/usr/bin/dpkg', '--compare-versions', a, 'lt', b), env=ENV, capture_output=True)
    if result.returncode not in (0, 1):
        raise FeedError('cannot compare versions %s and %s' % (a, b))
    return -1 if result.returncode == 0 else 1


by_version = functools.cmp_to_key(compare_versions)


def installed_state():
    row = run('/usr/bin/dpkg-query', '-W', '-f=${Status}|${Version}', PACKAGE).decode().strip()
    status, _, version = row.partition('|')
    return version, status == 'install ok installed'


def installed_version():
    return installed_state()[0]


# ---- reading the feed ------------------------------------------------------------------------------------

def parse_release(text):
    """(sha256, size) of the amd64 package index, from a Release file that must be the stable suite."""
    if not re.search(r'^Suite: stable$', text, re.M):
        raise FeedError('the feed is not the stable suite')
    match = re.search(r'^\s+([0-9a-f]{64})[ \t]+(\d+)[ \t]+main/binary-amd64/Packages\.gz$', text, re.M)
    if not match or int(match[2]) > LIMITS['index']:
        raise FeedError('the signed release does not list a usable package index')
    return match[1], int(match[2])


def parse_packages(text):
    """{version: (path in the feed, sha256, size)} for well-formed claude-desktop amd64 entries."""
    entries = {}
    for paragraph in text.split('\n\n'):
        fields = dict(line.split(': ', 1) for line in paragraph.splitlines()
                      if ': ' in line and not line.startswith((' ', '\t')))
        if fields.get('Package') != PACKAGE or fields.get('Architecture') != 'amd64':
            continue
        version = fields.get('Version', '')
        expected = 'pool/main/c/%s/%s_%s_amd64.deb' % (PACKAGE, PACKAGE, version)
        if not VERSION.fullmatch(version) or fields.get('Filename') != expected or not SHA256.fullmatch(fields.get('SHA256', '')):
            continue                                   # anything but the expected shape is not offered
        try:
            row = (expected, fields['SHA256'], int(fields['Size']))
        except (KeyError, ValueError):
            continue
        if not 0 < row[2] <= LIMITS['package']:
            continue
        if version in entries and entries[version] != row:
            raise FeedError('conflicting entries for version %s' % version)
        entries[version] = row
    return entries


class _TooLarge(Exception):
    pass


def download(url, destination, maximum):
    """Fetch `url` into a new file `destination`, directly (no proxy setting is honoured) and refusing more than
    `maximum` bytes."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    part = destination.with_name(destination.name + '.part')
    part.unlink(missing_ok=True)
    try:
        with opener.open(url, timeout=60) as response, part.open('xb') as handle:
            total = 0
            for chunk in iter(lambda: response.read(1024 * 1024), b''):
                total += len(chunk)
                if total > maximum:
                    raise _TooLarge(destination.name)
                handle.write(chunk)
    except _TooLarge as error:
        part.unlink(missing_ok=True)
        raise FeedError('%s is larger than expected' % error.args[0]) from None
    except OSError as error:
        part.unlink(missing_ok=True)
        raise Unreachable('could not download %s (%s)' % (url, error)) from None
    os.replace(part, destination)


def download_text(url, maximum):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=60) as response:
            data = response.read(maximum + 1)
    except OSError as error:
        raise Unreachable('could not download %s (%s)' % (url, error)) from None
    if len(data) > maximum:
        raise FeedError('%s is larger than expected' % url)
    return data


def stable_packages(folder):
    """{version: (path in the feed, sha256, size)} exactly as Anthropic signed it."""
    if run('/usr/bin/dpkg', '--print-architecture').strip() != b'amd64':
        raise FeedError('the updater is verified for amd64 machines only')
    if not KEYRING.is_file():
        raise FeedError('%s is missing (is the claude-desktop apt source installed?)' % KEYRING)
    folder = Path(folder)
    release, signature, keyring = folder / 'Release', folder / 'Release.gpg', folder / 'keyring.gpg'
    download(FEED + 'dists/stable/Release', release, LIMITS['release'])
    download(FEED + 'dists/stable/Release.gpg', signature, LIMITS['signature'])
    try:
        run('/usr/bin/gpg', '--no-options', '--homedir', str(folder), '--batch', '--pinentry-mode', 'error',
            '--dearmor', '--output', str(keyring), str(KEYRING), timeout=30)
        run('/usr/bin/gpgv', '--homedir', str(folder), '--keyring', str(keyring), str(signature), str(release), timeout=30)
    except subprocess.CalledProcessError:
        raise FeedError('the feed index is not signed by the installed Claude Desktop key') from None
    sha, size = parse_release(release.read_text(encoding='ascii'))
    index = folder / 'Packages.gz'
    download(FEED + 'dists/stable/main/binary-amd64/Packages.gz', index, size)
    if index.stat().st_size != size or digest(index) != sha:
        raise FeedError('the package index does not match the signed release')
    with gzip.open(index, 'rb') as handle:
        contents = handle.read(LIMITS['index'] + 1)
    if len(contents) > LIMITS['index']:
        raise FeedError('the package index is larger than expected')
    entries = parse_packages(contents.decode('utf-8'))
    if not entries:
        raise FeedError('the signed stable feed offers no Claude Desktop package')
    return entries


def choose(entries, target, installed):
    """The version to move to, or None when there is nothing newer.

    target is one exact version, or "stable" for the newest one in the stable suite."""
    if target == 'stable':
        target = max(entries, key=by_version)
    if target not in entries:
        raise FeedError('Claude Desktop %s is not in the signed stable feed' % target)
    return target if compare_versions(target, installed) > 0 else None


# ---- the package -----------------------------------------------------------------------------------------

def package_path(version):
    return cache_dir() / 'packages' / ('%s_%s_amd64.deb' % (PACKAGE, version))


def obtain_package(version, row, reuse=None):
    """The candidate package on disk, verified against the signed index and cached between runs.
    `reuse` is an already downloaded copy; it is copied in and verified the same way as a download."""
    path, sha, size = row
    target = package_path(version)
    if target.is_file() and target.stat().st_size == size and digest(target) == sha:
        return target
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if reuse:
        copy_in(Path(reuse), target, size)
    else:
        download(FEED + path, target, size)
    if target.stat().st_size != size or digest(target) != sha:
        target.unlink(missing_ok=True)
        raise FeedError('the package for %s does not match the signed index' % version)
    return target


def copy_in(source, target, size):
    """An existing file becomes `target`, refusing anything but exactly `size` bytes."""
    part = target.with_name(target.name + '.part')
    part.unlink(missing_ok=True)
    try:
        with open(source, 'rb') as reader, part.open('xb') as writer:
            remaining = size
            while remaining:
                chunk = reader.read(min(remaining, 1024 * 1024))
                if not chunk:
                    break
                writer.write(chunk)
                remaining -= len(chunk)
    except OSError:
        part.unlink(missing_ok=True)
        raise FeedError('%s could not be read in full' % source) from None
    if remaining:
        part.unlink(missing_ok=True)
        raise FeedError('%s is shorter than the feed says' % source)
    os.replace(part, target)


def extract(package, folder):
    """The app tree of a package, unpacked into an empty folder (maintainer scripts are not run)."""
    run('/usr/bin/dpkg-deb', '-x', str(package), str(folder), timeout=600)
    app = Path(folder) / 'usr/lib/claude-desktop'
    if not (app / 'claude-desktop').is_file():
        raise FeedError('the package does not contain the Desktop program')
    return app


# ---- the Code worker -------------------------------------------------------------------------------------

def worker_manifest(version):
    if not VERSION.fullmatch(version):
        raise FeedError('not a worker version: %r' % version)
    try:
        manifest = json.loads(download_text('%s%s/manifest.json' % (WORKERS, version), LIMITS['manifest']))
        item = manifest['platforms'][PLATFORM]
    except (KeyError, TypeError, ValueError):
        raise FeedError('no release manifest for Code worker %s on %s' % (version, PLATFORM)) from None
    if item.get('binary') != 'claude' or not SHA256.fullmatch(str(item.get('checksum', ''))) or not 0 < int(item.get('size', 0)) <= 2 * 1024 ** 3:
        raise FeedError('unexpected release manifest for Code worker %s' % version)
    return item


def obtain_worker(version, reuse=None):
    """The Code worker `version` for this machine, verified against its release manifest and cached between runs."""
    item = worker_manifest(version)
    folder = cache_dir() / ('worker-' + version)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    binary = folder / 'claude'
    if binary.is_file() and binary.stat().st_size == item['size'] and digest(binary) == item['checksum']:
        return binary
    if reuse:
        copy_in(Path(reuse), binary, item['size'])
    else:
        download('%s%s/%s/claude' % (WORKERS, version, PLATFORM), binary, item['size'])
    if binary.stat().st_size != item['size'] or digest(binary) != item['checksum']:
        binary.unlink(missing_ok=True)
        raise FeedError('Code worker %s does not match its release manifest' % version)
    binary.chmod(0o755)
    return binary
