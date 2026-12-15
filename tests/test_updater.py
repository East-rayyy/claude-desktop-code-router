"""The updater's logic against made-up feeds, profiles, logs and workers. Nothing here touches the machine: no
network, no real profile, no notification, no sudo. Run: python3 tests/test_updater.py"""

import importlib.util
import json
import os
import shutil
import sqlite3
import io
import stat
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ccd_router import canary, desktop, feed, launcher, preflight, profile, updater  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC = importlib.util.spec_from_loader('helper', importlib.machinery.SourceFileLoader('helper', os.path.join(ROOT, 'helpers/claude-desktop-update-install')))
helper = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(helper)


def deb(version):
    return ('pool/main/c/claude-desktop/claude-desktop_%s_amd64.deb' % version, 'a' * 64, 1000 + len(version))


class Feed(unittest.TestCase):
    def test_release_must_be_the_stable_suite_with_a_bounded_index(self):
        good = 'Origin: Anthropic\nSuite: stable\nSHA256:\n %s 2048 main/binary-amd64/Packages.gz\n' % ('b' * 64)
        self.assertEqual(feed.parse_release(good), ('b' * 64, 2048))
        with self.assertRaises(feed.FeedError):
            feed.parse_release(good.replace('Suite: stable', 'Suite: latest'))
        with self.assertRaises(feed.FeedError):
            feed.parse_release(good.replace(' 2048 ', ' %d ' % (feed.LIMITS['index'] + 1)))
        with self.assertRaises(feed.FeedError):
            feed.parse_release('Suite: stable\n')                                   # no index listed at all

    def test_only_well_formed_entries_of_the_expected_package_are_offered(self):
        def entry(version, package='claude-desktop', arch='amd64', filename=None, sha='c' * 64, size='5000'):
            return 'Package: %s\nVersion: %s\nArchitecture: %s\nFilename: %s\nSHA256: %s\nSize: %s\n' % (
                package, version, arch, filename or 'pool/main/c/claude-desktop/claude-desktop_%s_amd64.deb' % version, sha, size)
        text = '\n'.join([entry('1.2.3'), entry('4.5.6'), entry('1:2.3', package='claude-desktop'),           # an epoch is not a plain version
                          entry('7.8.9', arch='arm64'), entry('7.8.10', package='other-package'),
                          entry('7.8.11', filename='pool/main/c/other/other_7.8.11_amd64.deb'), entry('7.8.12', sha='short'),
                          entry('7.8.13', size='0')])
        self.assertEqual(sorted(feed.parse_packages(text)), ['1.2.3', '4.5.6'])
        twice = entry('1.2.3') + '\n' + entry('1.2.3', sha='d' * 64)
        with self.assertRaises(feed.FeedError):
            feed.parse_packages(twice)                                              # two different packages for one version

    def test_stable_is_the_newest_offered_and_nothing_moves_backwards(self):
        entries = {'1.1.1': deb('1.1.1'), '1.1.10': deb('1.1.10'), '1.1.9': deb('1.1.9')}
        self.assertEqual(feed.choose(entries, 'stable', '1.1.9'), '1.1.10')
        self.assertEqual(feed.choose(entries, 'stable', '1.1.10'), None)             # already there
        self.assertIsNone(feed.choose(entries, '1.1.1', '1.1.9'))                    # an older version is never a target
        self.assertEqual(feed.choose({'6.0.0': deb('6.0.0'), '18.0.0': deb('18.0.0')}, '6.0.0', '18.0.0'), None)
        with self.assertRaises(feed.FeedError):
            feed.choose(entries, '2.0.0', '1.1.1')                                   # not in the signed feed

    def test_versions_are_compared_the_way_dpkg_does(self):
        self.assertEqual(feed.compare_versions('18.19841.1', '6.28899.6'), 1)
        self.assertEqual(feed.compare_versions('1.1.9', '1.1.10'), -1)
        self.assertEqual(feed.compare_versions('2.0.0', '2.0.0'), 0)


class Rules(unittest.TestCase):
    OLD = ('function Nfs({prefix:e,feature:n}){let o=Ee();if(o==="firstParty")return null;if(o==="gateway")'
           'return`${e} This session uses a ${JR.gateway}, which does not support ${n}.`;return`${e} ${vOe[o]} is set`}')
    RENAMED = ('function z9s({prefix:a,feature:i}){let s=Ee();if(s==="firstParty")return null;if(s==="gateway")'
               'return`${a} Cette session utilise ${GI.gateway}, qui ne prend pas en charge ${i}.`;return`${a} ${pre[s]} is set`}')
    CHANGED = ('function z9s({prefix:a,feature:i}){let s=Ee();if(s==="firstParty")return null;if(s==="gateway"||process.env.HTTPS_PROXY)'
               'return`${a} no`;return`${a} ${pre[s]} is set`}')

    def test_shape_ignores_names_and_messages_but_not_logic(self):
        self.assertEqual(preflight.shape(self.OLD), preflight.shape(self.RENAMED))
        self.assertNotEqual(preflight.shape(self.OLD), preflight.shape(self.CHANGED))
        cut = preflight.shape(self.OLD + 'function other(){return "firstParty"}')
        self.assertNotIn('other', cut)
        self.assertNotIn('Cette', cut)

    def facts(self, **changes):
        facts = {'found': True, 'eligibility': 'a', 'remote_check': 'b', 'address_check': 'c', 'first_party_hosts': ['api.anthropic.com'],
                 'address_logic': True, 'kinds': ['firstParty', 'gateway'], 'switch_to_kind': [['CLAUDE_CODE_USE_BEDROCK', 'bedrock']],
                 'host_conditions': ['gatewayAuth', 'gatewayServerProcess', 'gatewayRequiredByHostPolicy'], 'proxy_settings_consulted': []}
        facts.update(changes)
        return facts

    def test_the_same_rules_pass_and_a_dropped_host_condition_is_only_a_note(self):
        self.assertEqual(preflight.rule_differences(self.facts(), self.facts()), [])
        fewer = self.facts(host_conditions=['gatewayAuth', 'gatewayServerProcess'])
        self.assertEqual(preflight.rule_differences(self.facts(), fewer), [])
        self.assertEqual(preflight.rule_notes(self.facts(), fewer), ['no longer consults gatewayRequiredByHostPolicy'])

    def test_anything_that_could_make_a_first_party_session_count_as_other_is_held(self):
        baseline = self.facts()
        held = {'an added host condition': self.facts(host_conditions=['gatewayAuth', 'gatewayProxy']),
                'a consulted proxy setting': self.facts(proxy_settings_consulted=['HTTPS_PROXY']),
                'another accepted address': self.facts(first_party_hosts=['api.anthropic.com', 'proxy.example.com']),
                'anthropic address no longer accepted': self.facts(first_party_hosts=[]),
                'changed eligibility logic': self.facts(eligibility='changed'),
                'changed remote control check': self.facts(remote_check='changed'),
                'changed address check': self.facts(address_check='changed'),
                'changed provider switches': self.facts(switch_to_kind=[]),
                'address matched another way': self.facts(address_logic=False),
                'host conditions unreadable': self.facts(host_conditions=[]),
                'part of the rule unrecognised': self.facts(incomplete='the address check was not recognised'),
                'rule missing': {'found': False}}
        for label, candidate in held.items():
            with self.subTest(label):
                self.assertTrue(preflight.rule_differences(baseline, candidate))
        self.assertTrue(preflight.rule_differences({'found': False}, baseline))     # the worker in use must be readable too

    def test_a_package_that_would_do_more_than_replace_desktop_is_not_installed(self):
        self.assertEqual(preflight.parse_install_plan('Inst claude-desktop (2.0.0)\nConf claude-desktop\n'), {'install': ['claude-desktop'], 'remove': []})
        self.assertEqual(preflight.parse_install_plan('Inst claude-desktop (2.0.0) [amd64]\nInst new-dependency (1) [amd64]\nRemv old (1)\n'),
                         {'install': ['claude-desktop', 'new-dependency'], 'remove': ['old']})
        self.assertFalse(preflight.parse_install_plan('E: Unable to locate package') == {'install': ['claude-desktop'], 'remove': []})


class AppAndWorkerLayout(unittest.TestCase):
    def test_a_string_the_tooling_relies_on_must_still_be_in_the_app(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = Path(tmp) / 'usr/lib/claude-desktop/resources'
            app.mkdir(parents=True)
            (app / 'app.asar').write_bytes(b' '.join(name.encode() for name in preflight.CONTRACT if name != 'rcAutoEnable'))
            missing = preflight.app_contract(app.parent)
            self.assertEqual(missing, (False, ['rcAutoEnable']))
            with open(app / 'app.asar', 'ab') as handle:
                handle.write(b' rcAutoEnable')
            self.assertEqual(preflight.app_contract(app.parent), (True, '%d strings present' % len(preflight.CONTRACT)))

    def test_the_worker_is_laid_out_as_desktop_lays_it_out(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = Path(tmp) / 'program'
            worker.write_bytes(b'\x7fELF made-up worker program 2.1.334')
            program = preflight.stage_worker(Path(tmp) / 'stage', worker, '2.1.334')
            sha = feed.digest(worker)
            self.assertEqual(program.parent.name, sha[:12])
            self.assertEqual(program.parent.parent.name, '2.1.334')
            self.assertEqual(json.loads(program.with_name('.payload').read_text()), {'sha256': sha, 'size': worker.stat().st_size})
            self.assertEqual(program.with_name('.verified').read_text(), sha)
            self.assertEqual(launcher.state(program), 'plain')                      # the original program, verified: not ours yet
            self.assertEqual(launcher.install(roots=[program.parents[3]]), [program])
            self.assertEqual(launcher.state(program), 'launcher')
            self.assertEqual(program.with_name('claude.real').read_bytes(), worker.read_bytes())

    def test_the_made_up_workspace_reports_exactly_what_changed(self):
        fixture = preflight.workspace_fixture()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            preflight.seed_workspace(home, fixture)
            self.assertEqual(preflight.changed_files(home, fixture), [])
            (home / 'work/scratch.txt').write_text('made by the app')                # a new file is not a change to the fixture
            self.assertEqual(preflight.changed_files(home, fixture), [])
            path = home / '.config/Claude/claude_desktop_config.json'
            path.write_text(path.read_text() + ' ')
            (home / '.config/Claude/claude-code-sessions/x/y').mkdir(parents=True)
            (home / '.config/Claude/claude-code-sessions/x/y/z.json').write_text('{}')
            self.assertEqual(preflight.changed_files(home, fixture), ['.config/Claude/claude_desktop_config.json'])
            path.unlink()
            self.assertEqual(preflight.changed_files(home, fixture), ['.config/Claude/claude_desktop_config.json'])


class Profile(unittest.TestCase):
    def make(self, root, sessions=3, pinned=1, panes=2, token='old-token', extra_keys=()):
        profile_dir = Path(root) / 'Claude'
        records = profile_dir / 'claude-code-sessions/account/org'
        records.mkdir(parents=True)
        ids = ['local_00000000-0000-4000-8000-%012d' % number for number in range(1, sessions + 1)]
        for number, name in enumerate(ids, 1):
            (records / ('%s.json' % name)).write_text(json.dumps({'sessionId': name, 'title': 'Made up %d' % number, 'isStarred': number <= pinned}))
        (records / 'stray.json').write_text(json.dumps({'title': 'a file without a session id'}))
        layout = {'preferences': {'epitaxyPrefs': {'desktop-frame.paneStore.v1': {'version': 4, 'state': {
            'lastPrimaryCodeSession': {'id': ids[0], 'type': 'local'},
            'extraPanesByMode': {'code': [{'ref': {'kind': 'code', 'id': name}} for name in ids[1:panes]]}}}}}}
        (profile_dir / 'claude_desktop_config.json').write_text(json.dumps(layout))
        sign_in = {'oauth:tokenCache': {'token': token, 'expires': 1}, 'lastKnownAccountUuid': 'acct'}
        for key in extra_keys:
            sign_in[key] = 1
        (profile_dir / 'config.json').write_text(json.dumps(sign_in))
        connection = sqlite3.connect(profile_dir / 'Cookies')
        connection.execute('create table cookies (host_key text, value text)')
        connection.execute('insert into cookies values (?, ?)', ('.claude.ai', 'encrypted-' + token))
        connection.commit()
        connection.close()
        (profile_dir / 'Cache').mkdir()
        (profile_dir / 'Cache' / 'blob').write_text('cache')
        (profile_dir / 'claude-code').mkdir()
        (profile_dir / 'claude-code' / 'worker').write_text('program')
        (profile_dir / 'logs').mkdir()
        (profile_dir / 'logs' / 'main.log').write_text('log')
        (profile_dir / 'SingletonLock').symlink_to('/run/user/1000/nowhere')
        (profile_dir / 'notes.json').write_text('{"a": 1}')
        (profile_dir / 'state').mkdir()
        (profile_dir / 'state' / 'inner.json').write_text('{"b": 2}')
        return profile_dir, ids

    def test_facts_are_identifiers_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            made, ids = self.make(tmp)
            view = profile.facts(made)
            self.assertEqual(view, {'sessions': sorted(ids), 'pinned': [ids[0]], 'panes': [ids[0], ids[1]], 'primary': ids[0]})
            self.assertNotIn('Made up', json.dumps(view))
            gone = profile.lost(view, {'sessions': ids[1:], 'pinned': [], 'panes': [ids[0]], 'primary': ids[1]})
            self.assertEqual(gone, {'sessions': [ids[0]], 'pinned': [ids[0]], 'panes': [ids[1]], 'primary': ids[0]})
            self.assertEqual(profile.lost(view, view), {'sessions': [], 'pinned': [], 'panes': [], 'primary': None})

    def test_a_snapshot_holds_the_state_and_none_of_the_caches_and_is_private(self):
        with tempfile.TemporaryDirectory() as tmp:
            made, _ = self.make(tmp)
            target = Path(tmp) / 'snap'
            files, size = profile.snapshot(target, made)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o700)
            self.assertEqual(files, 9)
            for name in ('Cache', 'claude-code', 'logs', 'SingletonLock'):
                self.assertFalse((target / name).exists(), name)
            for name in ('config.json', 'Cookies', 'notes.json', 'state/inner.json', 'claude-code-sessions/account/org'):
                self.assertTrue((target / name).exists(), name)
            self.assertLess(size, profile.MAX_SNAPSHOT)

    def test_restore_puts_the_state_back_and_leaves_the_rest_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            made, _ = self.make(tmp)
            target = Path(tmp) / 'snap'
            profile.snapshot(target, made)
            (made / 'notes.json').write_text('{"a": 2}')
            (made / 'state' / 'inner.json').write_text('{"b": 3}')
            (made / 'state' / 'added-by-the-new-version.json').write_text('{}')
            shutil.rmtree(made / 'claude-code-sessions')
            (made / 'Cache' / 'blob').write_text('changed cache')
            (made / 'made-by-the-new-version.json').write_text('{}')
            result = profile.restore(target, made)
            self.assertEqual(json.loads((made / 'notes.json').read_text()), {'a': 1})
            self.assertEqual(json.loads((made / 'state' / 'inner.json').read_text()), {'b': 2})
            self.assertFalse((made / 'state' / 'added-by-the-new-version.json').exists())    # a folder the snapshot holds is replaced whole
            self.assertTrue((made / 'claude-code-sessions/account/org').is_dir())
            self.assertEqual((made / 'Cache' / 'blob').read_text(), 'changed cache')          # outside the snapshot: not touched
            self.assertTrue((made / 'made-by-the-new-version.json').exists())
            self.assertIn('notes.json', result['put_back'])
            self.assertFalse(list(made.glob('*.before-restore')))
            with self.assertRaises(profile.ProfileError):
                profile.restore(Path(tmp) / 'nothing-here', made)

    def test_a_sign_in_file_refreshed_in_the_meantime_is_kept_unless_its_shape_changed(self):
        with tempfile.TemporaryDirectory() as tmp:
            saved, _ = self.make(Path(tmp) / 'before', token='old-token')
            current, _ = self.make(Path(tmp) / 'now', token='new-token')
            self.assertTrue(profile.same_shape(current / 'config.json', saved / 'config.json'))       # another token, same keys
            self.assertTrue(profile.same_shape(current / 'Cookies', saved / 'Cookies'))               # another cookie value, same table
            self.assertTrue(profile.same_shape(saved / 'config.json', saved / 'config.json'))       # the very same file
            reshaped, _ = self.make(Path(tmp) / 'reshaped', token='new-token', extra_keys=('added-by-the-new-version',))
            self.assertFalse(profile.same_shape(reshaped / 'config.json', saved / 'config.json'))
            (Path(tmp) / 'other.json').write_text('[1, 2]')
            self.assertFalse(profile.same_shape(Path(tmp) / 'other.json', saved / 'config.json'))
            (Path(tmp) / 'broken.db').write_text('not a database')
            self.assertFalse(profile.same_shape(Path(tmp) / 'broken.db', saved / 'Cookies'))
            (Path(tmp) / 'same.db').write_bytes((saved / 'Cookies').read_bytes())
            self.assertTrue(profile.same_shape(Path(tmp) / 'same.db', saved / 'Cookies'))
            target = Path(tmp) / 'snap'
            profile.snapshot(target, saved)
            (target / 'config.json').unlink()
            shutil.copyfile(current / 'config.json', target / 'config.json')                        # only the token differs: a rollback keeps it
            result = profile.restore(target, current)
            self.assertIn('config.json', result['kept'])
            self.assertNotIn('config.json', result['put_back'])


class DesktopLog(unittest.TestCase):
    def test_what_a_start_shows(self):
        quiet = desktop.observe('2026-12-13 07:11:30 [info] starting\n')
        self.assertEqual(quiet, {'token_cache_loaded': False, 'worker_programs': [], 'remote_enabled': 0, 'remote_connected': 0,
                                 'remote_refused': [], 'closed_cleanly': False})
        signed_out = desktop.observe('[oauth] loaded token cache from disk with 0 entries: [\n')
        self.assertFalse(signed_out['token_cache_loaded'])
        text = ('[oauth] loaded token cache from disk with 1 entries: [\n'
                'Using Claude Code binary at: /home/x/.config/Claude/claude-code/2.1.334/abcdef123456/claude\n'
                'Using Claude Code binary at: /home/x/.config/Claude/claude-code/2.1.334/abcdef123456/claude\n'
                'Enabling remote control for session local_11111111-1111-4111-8111-111111111111\n'
                'Failed to toggle remote control for local_11111111-1111-4111-8111-111111111111: "Query closed before response received"\n'
                'Enabling remote control for session local_11111111-1111-4111-8111-111111111111\n'
                'Remote control enabled: "https://claude.ai/code/session_abcdefghijklmnopqrstuv"\n'
                '[remote-control] bridge_state: "connected"\n'
                'Successfully run onQuitCleanup: remote-control-serve (40ms)\n')
        view = desktop.observe(text)
        self.assertEqual(view['token_cache_loaded'], True)
        self.assertEqual(view['worker_programs'], ['/home/x/.config/Claude/claude-code/2.1.334/abcdef123456/claude'])
        self.assertEqual((view['remote_enabled'], view['remote_connected']), (1, 1))
        self.assertEqual(view['remote_refused'], [])                    # an interrupted first try is not a refusal
        self.assertTrue(view['closed_cleanly'])
        refused = desktop.observe('[remote-control] bridge_state: "failed" ("terminal") — "Remote Control is only available when using Claude via '
                                  'api.anthropic.com. ANTHROPIC_BASE_URL is set and does not point at api.anthropic.com, so this is refused."\n')
        self.assertEqual(len(refused['remote_refused']), 1)
        self.assertIn('only available', refused['remote_refused'][0])
        self.assertLessEqual(len(refused['remote_refused'][0]), 200)

    def test_desktop_is_started_the_way_its_launcher_entry_starts_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            entry = Path(tmp) / 'claude.desktop'
            entry.write_text('[Desktop Entry]\nName=Claude\nExec=/usr/bin/env CLAUDE_CONFIG_DIR=/home/x/.claude-desktop /usr/bin/claude-desktop %U\n')
            with mock.patch.object(desktop, 'ENTRY', entry):
                self.assertEqual(desktop.launch_arguments(), ['/usr/bin/env', 'CLAUDE_CONFIG_DIR=/home/x/.claude-desktop', '/usr/bin/claude-desktop'])
            entry.write_text('[Desktop Entry]\nName=Claude\n')
            with mock.patch.object(desktop, 'ENTRY', entry):
                self.assertEqual(desktop.launch_arguments(), ['/usr/bin/claude-desktop'])


class Canary(unittest.TestCase):
    def test_a_turn_counts_only_when_the_worker_answered(self):
        good = {'handshake': True, 'finished': True, 'is_error': False, 'answer_characters': 2}
        self.assertEqual(canary.problems_of(good), [])
        self.assertEqual(canary.problems_of(dict(good, finished=False)), ['the worker did not finish the turn'])
        self.assertEqual(canary.problems_of(dict(good, is_error=True)), ['the turn ended with an error'])
        self.assertEqual(canary.problems_of(dict(good, answer_characters=0)), ['the turn ended with an error'])
        self.assertEqual(canary.problems_of(dict(good, handshake=False)), ['the worker did not answer the start handshake'])

    def test_without_the_router_proxy_there_is_no_turn(self):
        with mock.patch.object(canary.cli, 'health', return_value=None):
            self.assertEqual(canary.run('/bin/true'), (False, {'problem': 'the router or its local proxy is not running'}))

    def test_the_worker_environment_holds_a_placeholder_and_nothing_of_the_caller(self):
        os.environ['ANTHROPIC_MODEL'] = 'a-setting-of-the-caller'                 # removed again below
        try:
            with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                    canary.cli, 'health', return_value={'proxy': {'url': 'http://127.0.0.1:38768', 'ca': __file__}}):
                env = canary.environment(Path(tmp) / 'work')
            self.assertEqual(env['ANTHROPIC_AUTH_TOKEN'], canary.PLACEHOLDER)
            self.assertEqual(env['ANTHROPIC_BASE_URL'], 'https://api.anthropic.com')
            self.assertEqual((env['HTTPS_PROXY'], env['NODE_EXTRA_CA_CERTS']), ('http://127.0.0.1:38768', __file__))
            self.assertNotIn('ANTHROPIC_MODEL', env)
            self.assertTrue(env['HOME'].startswith(tmp) and env['CLAUDE_CONFIG_DIR'].startswith(tmp))
        finally:
            os.environ.pop('ANTHROPIC_MODEL', None)


_real_start_update = updater.start_update


class Run(unittest.TestCase):
    """One updater run against a made-up machine."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        folder = Path(holder.name)
        self.mocks, self.patchers = {}, {}

        def patch(owner, name, value=None, **kwargs):
            if value is not None:
                kwargs['new'] = value
            patcher = mock.patch.object(owner, name, **kwargs)
            self.mocks[name] = patcher.start()
            self.patchers[name] = patcher
            self.addCleanup(patcher.stop)

        patch(updater, 'STATE', folder / 'updater.json')
        patch(updater, 'LOG', folder / 'updater.log')
        patch(updater, 'SNAPSHOTS', folder / 'snapshots')
        patch(updater, 'notify', return_value=True)
        patch(updater, 'health', return_value=[])
        patch(updater, 'candidate', return_value=('18.0.0', {'18.0.0': deb('18.0.0')}))
        patch(updater, 'gate_and_turn', return_value='')
        patch(updater, 'resume', return_value=None)
        patch(updater, 'start_update', return_value=('updated to 18.0.0 and verified', 0))
        patch(updater.feed, 'installed_version', return_value='6.0.0')
        patch(updater.desktop, 'running', return_value=False)
        patch(updater.desktop, 'wait_until', return_value=False)
        patch(updater.desktop, 'writing', return_value=False)
        patch(updater.desktop, 'graphical_session', return_value=True)
        self.state = updater.load()

    def code(self, retry=False):
        with redirect_stdout(io.StringIO()):
            return updater.one_run(self.state, retry=retry)

    def test_nothing_is_read_or_installed_while_something_is_not_working(self):
        self.mocks['health'].return_value = ['router:      NOT running']
        self.assertEqual(self.code(), ('something is not working', 2))
        self.mocks['candidate'].assert_not_called()
        self.mocks['start_update'].assert_not_called()
        self.assertEqual(self.notify_args(), ('unhealthy', 'Claude Desktop: something is not working',
                                              'Nothing is updated until this is fine:\nrouter:      NOT running', 'critical'))

    def notify_args(self):
        topic, title, body, urgency = (self.mocks['notify'].call_args.args[index] for index in (1, 2, 3, 4))
        return topic, title, body, urgency

    def test_up_to_date_is_quiet(self):
        self.mocks['candidate'].return_value = (None, {})
        self.assertEqual(self.code(), ('up to date (6.0.0)', 0))
        self.mocks['notify'].assert_not_called()
        self.mocks['gate_and_turn'].assert_not_called()

    def test_every_failed_feed_check_alerts(self):
        self.mocks['candidate'].side_effect = feed.Unreachable('could not download x')
        for count in (1, 2):
            self.assertEqual(self.code(), ('cannot check for updates', 2))
            self.assertEqual(self.mocks['notify'].call_count, count)
        self.assertEqual(self.notify_args(), ('feed', 'Claude Desktop: cannot check for updates', 'could not download x', 'normal'))

    def test_a_held_candidate_is_never_installed(self):
        self.mocks['gate_and_turn'].return_value = 'worker rules: the Remote Control check changed'
        self.assertEqual(self.code(), ('the update to 18.0.0 is held', 2))
        self.mocks['start_update'].assert_not_called()
        self.assertIn('the Remote Control check changed', self.notify_args()[2])

    def test_passing_preflight_holds_install_regardless_of_desktop_state(self):
        for running in (True, False):
            self.mocks['running'].return_value = running
            self.assertEqual(self.code(), ('preflight passed; installation held', 2))
        self.mocks['start_update'].assert_not_called()
        self.assertEqual(self.mocks['notify'].call_count, 2)
        self.assertIn('Signed-in compatibility', self.notify_args()[2])

    def test_install_commands_cannot_bypass_the_hold(self):
        with mock.patch.object(updater, 'privileged') as helper, \
                mock.patch.object(updater, 'setup') as setup, \
                mock.patch.object(updater, 'timer') as timer, \
                mock.patch.object(updater, 'rollback') as rollback, redirect_stdout(io.StringIO()) as shown:
            for command in ('setup', 'on', 'rollback'):
                self.assertEqual(updater.main([command]), 2)
        self.assertEqual(shown.getvalue().count('Installation held:'), 3)
        for action in (helper, setup, timer, rollback):
            action.assert_not_called()

    def test_a_held_off_install_waits_instead_of_failing_the_candidate(self):
        def snapshot(target, *unused):
            Path(target).mkdir(parents=True)
            return 1, 1
        with mock.patch.object(updater, 'start_update', _real_start_update), \
                mock.patch.object(updater, 'privileged', return_value={'result': 'refused', 'code': 5,
                                                                       'reason': 'Claude Desktop was opened while the package was being fetched',
                                                                       'installed': '6.0.0', 'installed_ok': True}), \
                mock.patch.object(updater.feed, 'installed_state', return_value=('6.0.0', True)), \
                mock.patch.object(updater.profile, 'facts', return_value={'sessions': [], 'pinned': [], 'panes': [], 'primary': None}), \
                mock.patch.object(updater.profile, 'snapshot', side_effect=snapshot):
            with redirect_stdout(io.StringIO()):
                outcome = updater.start_update(self.state, '6.0.0', '18.0.0')
        self.assertEqual(outcome, ('the update waits for Claude Desktop to be closed', 0))
        self.assertNotIn('rejected', self.state)
        self.assertNotIn('unfinished', self.state)

    def test_an_undone_candidate_is_not_tried_again_on_its_own(self):
        self.state['rejected'] = {'18.0.0': {'reason': 'remote control: refused'}}
        self.assertEqual(self.code(), ('the update to 18.0.0 was undone', 2))
        self.mocks['gate_and_turn'].assert_not_called()
        self.mocks['start_update'].assert_not_called()
        self.assertEqual(self.notify_args()[:2], ('rejected', 'Claude Desktop: the update to 18.0.0 was undone'))
        self.assertEqual(self.code(retry=True), ('preflight passed; installation held', 2))
        self.assertTrue(self.mocks['gate_and_turn'].call_args.kwargs.get('again'))

    def test_a_candidate_that_cannot_be_prepared_is_held(self):
        self.mocks['gate_and_turn'].side_effect = feed.FeedError('no release manifest for Code worker 9.9.9')
        self.assertEqual(self.code(), ('the update to 18.0.0 is held', 2))
        self.mocks['start_update'].assert_not_called()
        self.assertIn('9.9.9', self.notify_args()[2])

    def test_an_interrupted_update_preserves_its_recovery_record(self):
        job = {'from': '6.0.0', 'to': '18.0.0', 'stage': 'rollback'}
        self.state['unfinished'] = job.copy()
        self.assertEqual(self.code(), ('an unfinished update needs attention', 2))
        self.assertEqual(updater.load()['unfinished'], job)
        self.mocks['resume'].assert_not_called()
        self.mocks['health'].assert_not_called()
        self.mocks['candidate'].assert_not_called()

    def test_a_manual_command_cannot_write_state_while_a_run_holds_the_lock(self):
        updater.save({'target': '18.0.0', 'unfinished': {'stage': 'rollback'}})
        with updater.STATE.with_name('updater.lock').open('a') as lock, redirect_stdout(io.StringIO()):
            updater.fcntl.flock(lock, updater.fcntl.LOCK_EX | updater.fcntl.LOCK_NB)
            self.assertEqual(updater.main(['target', 'stable']), 1)
        self.assertEqual(updater.load(), {'target': '18.0.0', 'unfinished': {'stage': 'rollback'}})


_real_privileged, _real_prune = updater.privileged, updater.prune


class Window(unittest.TestCase):
    """The steps that change the machine, against made-up ones."""
    FACTS = {'sessions': ['local_00000000-0000-4000-8000-000000000001'], 'pinned': [], 'panes': ['local_00000000-0000-4000-8000-000000000001'],
             'primary': 'local_00000000-0000-4000-8000-000000000001'}
    PASSED = [{'name': 'starts', 'ok': True, 'detail': 'up after 12 s'}, {'name': 'routing', 'ok': True, 'detail': ''}]
    FAILED = [{'name': 'starts', 'ok': True, 'detail': 'up after 12 s'}, {'name': 'remote control', 'ok': False, 'detail': 'refused: not first-party'}]

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        folder = Path(holder.name)
        self.mocks, self.patchers = {}, {}

        def patch(owner, name, value=None, **kwargs):
            if value is not None:
                kwargs['new'] = value
            patcher = mock.patch.object(owner, name, **kwargs)
            self.mocks[name] = patcher.start()
            self.patchers[name] = patcher
            self.addCleanup(patcher.stop)

        patch(updater, 'STATE', folder / 'updater.json')
        patch(updater, 'LOG', folder / 'updater.log')
        patch(updater, 'SNAPSHOTS', folder / 'snapshots')
        patch(updater, 'log')
        patch(updater, 'prune')
        patch(updater, 'notify', return_value=True)
        patch(updater, 'privileged', return_value={'result': 'installed'})
        patch(updater.feed, 'installed_state', return_value=('6.0.0', True))
        patch(updater.desktop, 'running', return_value=False)
        patch(updater.desktop, 'wait_until', return_value=False)
        patch(updater.desktop, 'writing', return_value=False)
        patch(updater.desktop, 'graphical_session', return_value=True)
        patch(updater.desktop, 'verify', return_value=(True, self.PASSED, [self.PASSED]))
        patch(updater.profile, 'facts', return_value=self.FACTS)
        patch(updater.profile, 'restore', return_value={'put_back': ['notes.json'], 'kept': ['config.json']})

        def snapshot(target, *unused):
            Path(target).mkdir(parents=True)                                     # the folder the snapshot would have made
            return 5, 1000
        patch(updater.profile, 'snapshot', side_effect=snapshot)
        self.state = {}
        self.job = {'from': '6.0.0', 'to': '18.0.0', 'snapshot': str(folder / 'snapshots/1-6.0.0-to-18.0.0'), 'stage': 'installed'}

    def notified(self):
        topic, title, body, urgency = (self.mocks['notify'].call_args.args[index] for index in (1, 2, 3, 4))
        return topic, title, body, urgency

    def test_installed_then_verified_and_remembered(self):
        self.mocks['installed_state'].return_value = ('18.0.0', True)
        with redirect_stdout(io.StringIO()):
            outcome = updater.start_update(self.state, '6.0.0', '18.0.0')
        self.assertEqual(outcome, ('updated to 18.0.0 and verified', 0))
        self.mocks['privileged'].assert_called_once_with('install', '18.0.0')
        self.mocks['verify'].assert_called_once()
        self.assertEqual(self.state['last_update']['from'], '6.0.0')
        self.assertEqual(self.state['last_update']['checks'], self.PASSED)
        self.assertNotIn('unfinished', self.state)
        self.assertNotIn('rejected', self.state)
        self.assertEqual(self.notified()[0], 'updated')
        self.mocks['prune'].assert_called_once()

    def test_the_profile_state_is_copied_aside_before_the_install(self):
        self.mocks['installed_state'].return_value = ('18.0.0', True)
        order = []
        self.mocks['snapshot'].side_effect = lambda target, *unused: (order.append('snapshot'), Path(target).mkdir(parents=True), (5, 1000))[2]
        self.mocks['privileged'].side_effect = lambda *args, **unused: (order.append('install'), {'result': 'installed'})[1]
        with redirect_stdout(io.StringIO()):
            updater.start_update(self.state, '6.0.0', '18.0.0')
        self.assertEqual(order, ['snapshot', 'install'])
        self.assertTrue((Path(self.state['last_update']['snapshot']) / 'update.json').is_file())

    def test_timed_out_install_keeps_journal_even_if_package_later_appears_installed(self):
        with mock.patch.object(updater.os.path, 'exists', return_value=True), \
                mock.patch.object(updater.subprocess, 'run', side_effect=subprocess.TimeoutExpired('sudo', 1)):
            outcome = _real_privileged('install', '18.0.0', timeout=1)
        self.assertEqual(outcome['result'], 'indeterminate')
        self.mocks['privileged'].return_value = outcome
        self.mocks['installed_state'].return_value = ('18.0.0', True)
        with redirect_stdout(io.StringIO()):
            self.assertEqual(updater.start_update(self.state, '6.0.0', '18.0.0'), ('the install outcome is unknown', 2))
            persisted = updater.load()
            self.assertEqual(updater.resume(persisted), ('the install outcome is unknown', 2))
            self.assertEqual(updater.one_run(persisted), ('an unfinished update needs attention', 2))
        self.assertEqual(updater.load()['unfinished']['stage'], 'indeterminate')
        self.assertNotIn('rejected', persisted)
        self.assertNotIn('last_update', persisted)
        self.mocks['privileged'].assert_called_once_with('install', '18.0.0')
        self.mocks['verify'].assert_not_called()
        self.mocks['restore'].assert_not_called()

    def test_a_package_that_does_not_get_installed_is_not_checked_and_not_tried_again(self):
        self.mocks['privileged'].return_value = {'result': 'failed', 'reason': 'dpkg failed', 'installed': '6.0.0'}
        with redirect_stdout(io.StringIO()):
            outcome = updater.start_update(self.state, '6.0.0', '18.0.0')
        self.assertEqual(outcome, ('the update could not be installed', 2))
        self.mocks['verify'].assert_not_called()
        self.assertNotIn('unfinished', self.state)
        self.assertIn('dpkg failed', self.state['rejected']['18.0.0']['reason'])
        self.assertEqual(self.notified()[0], 'install')
        self.assertEqual(self.notified()[3], 'critical')

    def test_when_a_check_fails_the_previous_version_and_the_profile_state_come_back_and_are_checked(self):
        self.mocks['installed_state'].return_value = ('18.0.0', True)
        def install(*args):
            self.mocks['installed_state'].return_value = (args[-1], True)
            return {'result': 'installed', 'installed': args[-1], 'installed_ok': True}
        self.mocks['privileged'].side_effect = install
        self.mocks['verify'].side_effect = [(False, self.FAILED, [self.FAILED]), (True, self.PASSED, [self.PASSED])]
        with redirect_stdout(io.StringIO()):
            outcome = updater.start_update(self.state, '6.0.0', '18.0.0')
        self.assertEqual(outcome, ('rolled back from 18.0.0', 2))
        self.assertEqual([call.args for call in self.mocks['privileged'].call_args_list], [('install', '18.0.0'), ('install', '6.0.0')])
        self.mocks['restore'].assert_called_once()
        self.assertEqual(self.mocks['verify'].call_count, 2)
        self.assertNotIn('unfinished', self.state)
        self.assertEqual(self.state['rejected']['18.0.0']['reason'], 'remote control: refused: not first-party')
        self.assertEqual((self.state['last_rollback']['verified'], self.state['last_rollback']['to']), (True, '6.0.0'))
        topic, title, body, urgency = self.notified()
        self.assertEqual((topic, urgency), ('rejected', 'critical'))
        self.assertIn('refused: not first-party', body)
        self.assertIn('retry', body)

    def test_a_package_that_never_came_fully_installed_is_put_back(self):
        self.mocks['installed_state'].return_value = ('18.0.0', True)
        self.mocks['privileged'].side_effect = lambda *args: {'result': 'installed', 'installed': args[-1], 'installed_ok': args[-1] == '6.0.0'}
        self.mocks['verify'].side_effect = [(False, self.FAILED, [self.FAILED]), (True, self.PASSED, [self.PASSED])]
        with redirect_stdout(io.StringIO()):
            outcome = updater.start_update(self.state, '6.0.0', '18.0.0')
        self.assertEqual(outcome, ('rolled back from 18.0.0', 2))          # the helper's word alone was not enough

    def test_if_desktop_is_opened_meanwhile_the_put_back_waits_for_it_to_close(self):
        self.mocks['installed_state'].return_value = ('18.0.0', True)
        self.mocks['privileged'].return_value = {'result': 'installed', 'installed': '18.0.0'}
        self.mocks['verify'].return_value = (False, self.FAILED, [self.FAILED])
        self.mocks['running'].return_value = True                      # Desktop was opened while it was being checked
        with redirect_stdout(io.StringIO()):
            outcome = updater.start_update(self.state, '6.0.0', '18.0.0')
        self.assertTrue(outcome[0].startswith('an update is half done;'))
        self.assertEqual([call.args for call in self.mocks['privileged'].call_args_list], [('install', '18.0.0')])
        self.mocks['restore'].assert_not_called()
        self.mocks['verify'].assert_not_called()
        self.assertEqual((self.state['unfinished']['stage'], self.state['unfinished']['from']), ('installed', '6.0.0'))
        self.assertIn('next time', self.notified()[2])

    def test_if_the_previous_version_cannot_be_put_back_it_says_so_and_keeps_trying(self):
        self.mocks['installed_state'].return_value = ('18.0.0', True)
        self.mocks['verify'].return_value = (False, self.FAILED, [self.FAILED])
        self.mocks['privileged'].side_effect = [{'result': 'installed', 'installed': '18.0.0'}, {'result': 'failed', 'reason': 'apt is locked', 'installed': '18.0.0'}]
        with redirect_stdout(io.StringIO()):
            outcome = updater.start_update(self.state, '6.0.0', '18.0.0')
        self.assertEqual(outcome[0], 'the previous version could not be put back')
        self.assertEqual(self.state['unfinished']['stage'], 'rollback')
        self.mocks['restore'].assert_not_called()
        self.assertEqual(self.notified()[3], 'critical')
        self.assertIn('apt is locked', self.notified()[2])

    def test_an_interrupted_run_is_resumed_where_it_stopped(self):
        cases = {'nothing to finish': ({}, '9.9.9', None, [], False),
                 'nothing of the move stayed': (dict(self.job, stage='installing'), '6.0.0', None, [], False),
                 'something else changed the package': (dict(self.job, stage='rollback'), '9.9.9', None, [], False),
                 'installed but never checked': (self.job, '18.0.0', ('checked', 0), ['check_installed'], True),
                 'rollback still to do': (dict(self.job, stage='rollback'), '6.0.0', ('put back', 2), ['put_back'], True)}
        for label, (job, installed, expected, called, unfinished) in cases.items():
            with self.subTest(label):
                state = {'unfinished': dict(job)} if job else {}
                self.mocks['installed_state'].return_value = (installed, True)
                with mock.patch.object(updater, 'check_installed', return_value=('checked', 0)) as check, \
                        mock.patch.object(updater, 'put_back', return_value=('put back', 2)) as back, redirect_stdout(io.StringIO()):
                    result = updater.resume(state)
                    self.assertEqual(bool(check.called), 'check_installed' in called, label)
                    self.assertEqual(bool(back.called), 'put_back' in called, label)
                self.assertEqual(result, expected, label)
                self.assertEqual('unfinished' in state, unfinished, label)

    def test_resuming_waits_while_desktop_is_open(self):
        self.mocks['installed_state'].return_value = ('18.0.0', True)
        self.mocks['running'].return_value = True
        state = {'unfinished': dict(self.job)}
        with mock.patch.object(updater, 'check_installed') as check, redirect_stdout(io.StringIO()):
            result = updater.resume(state)
        self.assertEqual(result[1], 2)
        self.assertIn('half done', result[0])
        check.assert_not_called()
        self.assertIn('unfinished', state)

    def test_without_the_helper_and_its_rule_nothing_asks_for_a_password(self):
        with mock.patch.object(updater.os.path, 'exists', return_value=False), mock.patch.object(updater.subprocess, 'run') as run:
            self.assertEqual(_real_privileged('install', '18.0.0')['result'], 'unavailable')
        run.assert_not_called()

    def test_prune_keeps_what_is_installed_and_the_newest_snapshots(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('packages/claude-desktop_6.0.0_amd64.deb', 'packages/claude-desktop_18.0.0_amd64.deb', 'packages/claude-desktop_2.0.0_amd64.deb',
                         'worker-2.1.330/claude', 'worker-2.1.334/claude', 'other-file'):
                (root / 'cache' / name).parent.mkdir(parents=True, exist_ok=True)
                (root / 'cache' / name).write_text('x')
            for number in range(5):
                (root / 'snapshots' / ('%d-5.0.0-to-6.0.0' % (1700000000 + number * 100))).mkdir(parents=True)
            with mock.patch.object(updater.feed, 'cache_dir', return_value=root / 'cache'), mock.patch.object(updater, 'SNAPSHOTS', root / 'snapshots'), \
                    mock.patch.object(updater.feed, 'installed_version', return_value='18.0.0'), mock.patch.object(updater, 'worker_version', return_value='2.1.334'):
                _real_prune()
            self.assertEqual(sorted(path.name for path in (root / 'cache/packages').iterdir()), ['claude-desktop_18.0.0_amd64.deb'])
            self.assertEqual(sorted(path.name for path in (root / 'cache').iterdir()), ['other-file', 'packages', 'worker-2.1.334'])
            self.assertEqual(sorted(path.name[:10] for path in (root / 'snapshots').iterdir()), ['1700000200', '1700000300', '1700000400'])


class Helper(unittest.TestCase):
    def test_the_helper_takes_one_exact_version_and_nothing_else(self):
        script = os.path.join(ROOT, 'helpers/claude-desktop-update-install')
        for args, code in (([], 2), (['install', '1.2.3; rm -rf /'], 2), (['remove', '1.2.3'], 2), (['install', 'latest'], 2), (['install', '18.0.0'], 6)):
            done = subprocess.run([sys.executable, '-I', script, *args], capture_output=True, text=True)
            self.assertEqual(done.returncode, code, args)

    def test_check_says_what_would_happen_and_changes_nothing(self):
        with mock.patch.object(helper.os, 'geteuid', return_value=0), mock.patch.object(helper, 'installed_state', return_value=('6.0.0', True)), \
                mock.patch.object(helper, 'source_file', return_value='/etc/apt/sources.list.d/claude-desktop.list'), \
                mock.patch.object(helper, 'desktop_running', return_value=True), mock.patch.object(helper, 'rollback_package', return_value='feed'), \
                mock.patch.object(helper, 'run') as run, redirect_stdout(io.StringIO()) as shown:
            self.assertEqual(helper.main(['check', '18.0.0']), 0)
        run.assert_not_called()
        self.assertEqual(json.loads(shown.getvalue()), {'result': 'checked', 'installed': '6.0.0', 'installed_ok': True, 'source': '/etc/apt/sources.list.d/claude-desktop.list',
                                                        'desktop_running': True, 'rollback_package': 'feed'})

    def test_no_apt_step_ever_sees_another_source(self):
        every = []
        with mock.patch.object(helper, 'installed_state', side_effect=[('6.0.0', True), ('18.0.0', True), ('18.0.0', True)]), \
                mock.patch.object(helper, 'refresh', return_value=False), \
                mock.patch.object(helper, 'kept_package', return_value='/kept/x.deb'), \
                mock.patch.object(helper, 'run', side_effect=lambda *args, **unused: every.append(args) or 0):
            helper.make_installed('18.0.0', '/x/claude.list')            # the kept package, offline: no apt at all
        self.assertEqual(every, [('/usr/bin/dpkg', '-i', '/kept/x.deb')])
        options = helper.only_this_source('/x/claude.list')
        self.assertEqual(options, ['-o', 'Dir::Etc::sourcelist=/x/claude.list', '-o', 'Dir::Etc::sourceparts=-'])
        self.assertIn('APT::Get::List-Cleanup=0', helper.only_this_source('/x/claude.list', refresh=True))

    def test_an_install_that_would_touch_another_package_is_refused(self):
        calls = []

        def run(*args, check=True, cwd=None, timeout=None):
            calls.append(args)
            if args[:2] == ('/usr/bin/apt-get', '-s'):
                return 0
            return 0
        with mock.patch.object(helper.os, 'geteuid', return_value=0), \
                mock.patch.object(helper, 'installed_state', side_effect=[('6.0.0', True), ('6.0.0', True), ('6.0.0', True)]), \
                mock.patch.object(helper, 'source_file', return_value='/x/claude.list'), \
                mock.patch.object(helper, 'desktop_running', return_value=False), \
                mock.patch.object(helper, 'refresh', return_value=True), \
                mock.patch.object(helper, 'secure', return_value='/kept/old.deb'), \
                mock.patch.object(helper, 'run', side_effect=run), \
                mock.patch.object(helper.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout='Inst claude-desktop (18.0.0)\nInst extra-package (1)\n')) as apt:
            with self.assertRaises(SystemExit) as stopped:
                helper.make_installed('18.0.0', '/x/claude.list')
        self.assertIn('would change more than', str(stopped.exception))
        self.assertEqual(len(apt.call_args_list), 1)                     # only the simulation ran, no install
        self.assertEqual(apt.call_args_list[0].args[0][:4], ['/usr/bin/apt-get', '-s', 'install', '-o'])

    def test_without_a_network_it_installs_the_kept_package_and_nothing_from_apt(self):
        with mock.patch.object(helper, 'installed_state', side_effect=[('18.0.0', True), ('6.0.0', True), ('6.0.0', True), ('6.0.0', True)]), \
                mock.patch.object(helper, 'refresh', return_value=False), \
                mock.patch.object(helper, 'secure', return_value=None), \
                mock.patch.object(helper, 'kept_package', side_effect=lambda version: '/kept/%s.deb' % version), \
                mock.patch.object(helper, 'run') as run:
            self.assertEqual(helper.make_installed('6.0.0', '/x/claude.list'), ('6.0.0', True))
        self.assertEqual([args for args, _ in [(call.args, call) for call in run.call_args_list] if args[0] == '/usr/bin/dpkg'],
                         [('/usr/bin/dpkg', '-i', '/kept/6.0.0.deb')])
        self.assertNotIn('/usr/bin/apt-get', [call.args[0] for call in run.call_args_list])

    def test_if_desktop_opens_while_the_package_is_fetched_nothing_is_installed(self):
        with mock.patch.object(helper, 'installed_state', side_effect=[('6.0.0', True), ('6.0.0', True)]), \
                mock.patch.object(helper, 'refresh', return_value=True), \
                mock.patch.object(helper, 'secure', return_value='/kept/old.deb'), \
                mock.patch.object(helper, 'run', return_value=0), \
                mock.patch.object(helper.subprocess, 'run', return_value=mock.Mock(returncode=0, stdout='Inst claude-desktop (18.0.0)\n')), \
                mock.patch.object(helper, 'desktop_running', return_value=True), \
                mock.patch.object(helper, 'installed_state', side_effect=[('6.0.0', True), ('6.0.0', True)]):
            with self.assertRaises(helper.Refused) as stopped:
                helper.make_installed('18.0.0', '/x/claude.list')
        self.assertIn('was opened', str(stopped.exception))

    def test_it_refuses_to_install_while_desktop_is_running(self):
        with mock.patch.object(helper.os, 'geteuid', return_value=0), mock.patch.object(helper, 'installed_state', return_value=('6.0.0', True)), \
                mock.patch.object(helper, 'source_file', return_value='/etc/apt/sources.list.d/claude-desktop.list'), \
                mock.patch.object(helper, 'desktop_running', return_value=True), mock.patch.object(helper, 'run') as run, \
                redirect_stdout(io.StringIO()) as shown:
            self.assertEqual(helper.main(['install', '18.0.0']), 5)
        run.assert_not_called()
        self.assertEqual(json.loads(shown.getvalue())['result'], 'refused')


if __name__ == '__main__':
    unittest.main(verbosity=2)
