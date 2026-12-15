"""The router against a stand-in model service. Run: python3 tests/test_router.py"""

import http.client
import io
import json
import os
import shutil
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ccd_router import cli, config, launcher, pill, proxy, status, web_session  # noqa: E402
from ccd_router.pill import when  # noqa: E402
from ccd_router.router import Router, required_windows, rewrite_ids  # noqa: E402
from ccd_router.store import Store  # noqa: E402

FIRST = 'first@example.com'
SECOND = 'second@example.com'
IDS = {FIRST: ('aaaaaaaa-0000-0000-0000-000000000001', '0a0a0a0a-0000-0000-0000-000000000001'),
       SECOND: ('bbbbbbbb-0000-0000-0000-000000000002', '0b0b0b0b-0000-0000-0000-000000000002')}
TOKENS = {FIRST: 'tok-first', SECOND: 'tok-second'}
OPUS, FABLE = 'claude-opus-5-5', 'claude-fable-5-2'
KEY = 'test-key'


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def request_body(model=OPUS, stream=False, escaped=True):
    ids = {'device_id': 'dddddddd', 'account_uuid': 'cccccccc-0000-0000-0000-000000000009', 'organization_uuid': '0c0c0c0c-0000-0000-0000-000000000009'}
    metadata = {'user_id': json.dumps(ids, separators=(',', ':'))} if escaped else {'user_id': ids}
    return json.dumps({'model': model, 'stream': stream, 'max_tokens': 16, 'messages': [{'role': 'user', 'content': 'hi'}], 'metadata': metadata},
                      separators=(',', ':')).encode()


def usage(**windows):
    """Reply headers in the shape the real service sends: utilization, seconds until reset, status."""
    now = int(time.time())
    headers = [('anthropic-ratelimit-unified-status', 'allowed'), ('anthropic-ratelimit-unified-representative-claim', 'five_hour'),
               ('anthropic-ratelimit-unified-overage-status', 'rejected'), ('anthropic-ratelimit-unified-overage-disabled-reason', 'org_level_disabled'),
               ('anthropic-organization-id', 'org')]
    for name, spec in windows.items():
        used, in_seconds, state = spec if len(spec) == 3 else (spec[0], spec[1], 'allowed')
        headers += [('anthropic-ratelimit-unified-%s-status' % name, state), ('anthropic-ratelimit-unified-%s-utilization' % name, str(used)),
                    ('anthropic-ratelimit-unified-%s-reset' % name, str(now + in_seconds))]
    return headers


class Upstream:
    """Stands in for the model service. Replies are chosen by bearer token."""

    def __init__(self):
        self.seen = []
        self.replies = {}
        self.lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get('content-length') or 0))
                token = (self.headers.get('authorization') or '').replace('Bearer ', '')
                try:
                    asked = json.loads(body).get('model')
                except (ValueError, AttributeError):
                    asked = None
                with owner.lock:
                    owner.seen.append({'token': token, 'path': self.path, 'body': body, 'method': self.command, 'headers': dict(self.headers.items())})
                    # A reply marked for one model stays; the others are used once, the last of them repeating.
                    queue = owner.replies.get(token) or []
                    spec = next((item for item in queue if item.get('model') and item['model'] == asked), None)
                    plain = [item for item in queue if not item.get('model')]
                    if spec is None:
                        spec = plain.pop(0) if len(plain) > 1 else (plain[0] if plain else {'status': 200})
                self.send_response(spec.get('status', 200))
                for name, value in spec.get('headers', usage(**{'5h': (0.01, 1000), '7d': (0.0, 5000)})):
                    self.send_header(name, value)
                self.send_header('content-type', 'application/json')
                self.send_header('connection', 'close')
                self.end_headers()
                chunks = spec.get('chunks', [b'{"ok":true}'])
                for index, chunk in enumerate(chunks):
                    if index == len(chunks) - 1 and spec.get('hold'):
                        spec['hold'].wait(10)
                    self.wfile.write(chunk)
                    self.wfile.flush()
                self.close_connection = True

            do_GET = do_PUT = do_DELETE = do_PATCH = do_POST

        self.httpd = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def url(self):
        return 'http://127.0.0.1:%d' % self.port

    def tokens(self):
        with self.lock:
            return [seen['token'] for seen in self.seen]

    def method_for(self, token):
        with self.lock:
            return [seen['method'] for seen in self.seen if seen['token'] == token]

    def bodies_for(self, token):
        with self.lock:
            return [seen['body'] for seen in self.seen if seen['token'] == token]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='ccd-router-test-')
        self.up = Upstream()
        accounts = []
        for email, caps in ((FIRST, {'5h': 100, '7d': 90, '7d_oi': 100}), (SECOND, {})):
            token_file = os.path.join(self.tmp, email.split('@')[0] + '.token')
            with open(token_file, 'w') as handle:
                handle.write(TOKENS[email] + '\n')
            accounts.append({'email': email, 'token_file': token_file, 'account_uuid': IDS[email][0], 'organization_uuid': IDS[email][1], 'caps': caps})
        self.cfg_path = os.path.join(self.tmp, 'config.json')
        self.cfg = {'listen_host': '127.0.0.1', 'listen_port': free_port(), 'upstream': self.up.url(), 'desktop_account': SECOND, 'accounts': accounts}
        self.store = Store(os.path.join(self.tmp, 'state.json'))
        self.router = Router(self.cfg, self.store, os.path.join(self.tmp, 'requests.jsonl'), access_key=KEY, config_file=self.cfg_path)
        self.thread = threading.Thread(target=self.router.serve_forever, daemon=True)
        self.thread.start()
        for _ in range(200):
            try:
                if self.get('/health')[0] == 200:
                    break
            except OSError:
                pass
            time.sleep(0.02)

    def tearDown(self):
        self.router.stop()
        self.thread.join(5)
        self.up.httpd.shutdown()
        self.up.httpd.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def send(self, method, path, body, key=KEY):
        conn = http.client.HTTPConnection('127.0.0.1', self.cfg['listen_port'], timeout=15)
        headers = {'content-type': 'application/json'}
        if body:
            headers['authorization'] = 'Bearer desktop-token'
        if key:
            headers['x-code-router-key'] = key
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data

    def get(self, path):
        return self.send('GET', path, None, key=None)

    def post(self, model=OPUS, stream=False, escaped=True, path='/v1/messages?beta=true', body=None, key=KEY):
        return self.send('POST', path, request_body(model, stream, escaped) if body is None else body, key)

    def observe(self, email, **windows):
        """What the router would have learned from a reply: utilization, seconds until reset[, status]."""
        now = int(time.time())
        fields = {}
        for name, spec in windows.items():
            used, in_seconds = spec[0], spec[1]
            fields[name] = {'utilization': used, 'resets_at': now + in_seconds, 'status': spec[2] if len(spec) > 2 else 'allowed'}
        self.store.note(email, fields, {'status': 'allowed', 'overage_status': 'rejected'}, now)

    def log(self):
        with open(os.path.join(self.tmp, 'requests.jsonl')) as handle:
            return [json.loads(line) for line in handle if line.startswith('{')]

    def wait_log(self, count=1):
        # The router writes its note for a request after the worker has the whole reply.
        for _ in range(100):
            entries = self.log()
            if len(entries) >= count:
                return entries
            time.sleep(0.02)
        return entries


class Routing(Base):
    def test_first_account_gets_it_with_its_own_ids_and_token(self):
        for escaped in (True, False):
            code, headers, data = self.post(escaped=escaped)
            self.assertEqual((code, data), (200, b'{"ok":true}'))
        self.assertEqual(self.up.tokens(), [TOKENS[FIRST], TOKENS[FIRST]])
        for body in self.up.bodies_for(TOKENS[FIRST]):
            sent = json.loads(body)
            ids = json.loads(sent['metadata']['user_id']) if isinstance(sent['metadata']['user_id'], str) else sent['metadata']['user_id']
            self.assertEqual((ids['account_uuid'], ids['organization_uuid'], ids['device_id']), (IDS[FIRST][0], IDS[FIRST][1], 'dddddddd'))
            self.assertEqual(sent['messages'][0]['content'], 'hi')
        self.assertEqual(self.store.snapshot()['accounts'][FIRST]['windows']['7d']['utilization'], 0.0)
        self.assertEqual(self.wait_log()[0]['account'], FIRST)

    def test_weekly_cap_moves_every_model_to_the_next_account(self):
        self.observe(FIRST, **{'7d': (0.95, 5000)})
        self.assertEqual(self.post(OPUS)[0], 200)
        self.assertEqual(self.post(FABLE)[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[SECOND], TOKENS[SECOND]])

    def test_at_the_cap_counts_as_full_and_just_under_is_fine(self):
        self.observe(FIRST, **{'7d': (0.90, 5000)})
        self.assertEqual(self.post()[0], 200)
        self.observe(FIRST, **{'7d': (0.8999, 5000)})
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[SECOND], TOKENS[FIRST]])

    def test_fable_quota_finished_moves_only_fable(self):
        self.observe(FIRST, **{'7d_oi': (1.0, 5000)})
        self.assertEqual(self.post(OPUS)[0], 200)
        self.assertEqual(self.post(FABLE)[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[FIRST], TOKENS[SECOND]])
        view = status.overview(self.cfg, self.store.snapshot())
        self.assertEqual([view['routes'][k]['account'] for k in ('opus', 'fable')], [FIRST, SECOND])
        self.assertEqual(view['routes']['fable']['passed'][FIRST], ['Fable at cap'])

    def test_fable_needs_all_three_quotas(self):
        self.observe(FIRST, **{'5h': (1.0, 5000)})
        self.assertEqual([self.post(OPUS)[0], self.post(FABLE)[0]], [200, 200])
        self.assertEqual(self.up.tokens(), [TOKENS[SECOND], TOKENS[SECOND]])

    def test_an_unknown_quota_is_tried_and_its_refusal_teaches_the_router(self):
        # Nothing is known about the first account's Fable quota: it is tried, its refusal is noted, the request moves on.
        self.up.replies[TOKENS[FIRST]] = [{'status': 429, 'model': FABLE, 'headers': usage(**{'7d_oi': (1.0, 700, 'rejected')})}]
        self.assertEqual(self.post(FABLE)[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[FIRST], TOKENS[SECOND]])
        self.assertEqual(self.post(FABLE)[0], 200)
        self.assertEqual(self.up.tokens()[-1], TOKENS[SECOND])
        self.assertEqual(self.post(OPUS)[0], 200)
        self.assertEqual(self.up.tokens()[-1], TOKENS[FIRST])   # only the Fable quota was refused

    def test_a_noted_reading_blocks_like_a_seen_one(self):
        now = int(time.time())
        self.store.seed(FIRST, '7d', 1.0, now + 600, now)
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[SECOND]])
        view = status.overview(self.cfg, self.store.snapshot())
        self.assertEqual(view['routes']['opus']['passed'][FIRST], ['Weekly at cap'])
        self.assertEqual(view['accounts'][0]['rows'][1]['left'], 0.0)

    def test_returns_to_the_first_account_after_reset(self):
        self.observe(FIRST, **{'7d': (1.0, 60)})
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[SECOND]])
        self.observe(FIRST, **{'7d': (1.0, -1)})
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[SECOND], TOKENS[FIRST]])

    def test_rejected_window_blocks_until_its_reset(self):
        self.observe(FIRST, **{'7d': (0.40, 5000, 'rejected')})
        self.assertEqual(self.post()[0], 200)
        self.observe(FIRST, **{'7d': (0.40, -5, 'rejected')})
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[SECOND], TOKENS[FIRST]])

    def test_never_usage_credit(self):
        # the first account allows overage and is past its weekly cap: nothing may be sent as it.
        self.observe(FIRST, **{'7d': (0.95, 5000)})
        self.store.note(FIRST, {}, {'status': 'allowed', 'overage_status': 'allowed'}, int(time.time()))
        self.assertEqual(self.post(FABLE)[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[SECOND]])
        # An account visibly answering on credit is passed over even with room under its caps.
        self.observe(FIRST, **{'7d': (0.10, 5000)})
        self.store.note(FIRST, {'7d': {'utilization': 0.10, 'resets_at': int(time.time()) + 5000, 'status': 'allowed'}},
                        {'status': 'allowed', 'representative_claim': 'overage'}, int(time.time()))
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.up.tokens()[-1], TOKENS[SECOND])

    def test_learned_from_the_reply_itself(self):
        self.up.replies[TOKENS[FIRST]] = [{'headers': usage(**{'5h': (0.02, 1000), '7d': (0.93, 5000)})}]
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[FIRST], TOKENS[SECOND]])

    def test_cap_change_in_the_settings_file_applies_at_once(self):
        config.save(self.cfg, self.cfg_path)
        self.assertEqual(self.post()[0], 200)
        text = json.load(open(self.cfg_path))
        text['accounts'][0]['caps']['7d'] = 5
        config.save(text, self.cfg_path)
        time.sleep(0.01)
        os.utime(self.cfg_path, (time.time() + 5, time.time() + 5))
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[FIRST], TOKENS[FIRST]])   # nothing known yet about the first account: still first
        self.observe(FIRST, **{'7d': (0.06, 5000)})
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.up.tokens()[-1], TOKENS[SECOND])

    def test_no_account_left_gives_the_ordinary_limit_answer(self):
        self.observe(FIRST, **{'7d': (1.0, 600)})
        self.observe(SECOND, **{'5h': (1.0, 120), '7d': (0.5, 9000), '7d_oi': (1.0, 3000)})
        code, headers, data = self.post(FABLE)
        self.assertEqual(code, 429)
        self.assertEqual(json.loads(data)['error']['type'], 'rate_limit_error')
        self.assertIn('earliest limit resets', json.loads(data)['error']['message'])
        self.assertEqual(headers['anthropic-ratelimit-unified-status'], 'rejected')
        self.assertEqual(headers['anthropic-ratelimit-unified-7d_oi-status'], 'rejected')
        self.assertEqual(int(headers['anthropic-ratelimit-unified-reset']), self.store.snapshot()['accounts'][SECOND]['windows']['5h']['resets_at'])
        self.assertEqual(self.up.tokens(), [])
        self.assertEqual(self.wait_log()[-1]['result'], 'no account')

    def test_a_token_count_is_never_held_back(self):
        self.observe(FIRST, **{'7d': (1.0, 600)})
        self.observe(SECOND, **{'5h': (1.0, 120), '7d': (0.5, 9000)})
        code, _, data = self.post(path='/v1/messages/count_tokens?beta=true')
        self.assertEqual((code, data), (200, b'{"ok":true}'))
        self.assertEqual(self.up.tokens(), [TOKENS[FIRST]])

    def test_refused_answer_from_the_service_moves_the_request_on(self):
        self.up.replies[TOKENS[FIRST]] = [{'status': 429, 'headers': usage(**{'7d': (1.0, 700, 'rejected')})}]
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[FIRST], TOKENS[SECOND]])
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.up.tokens()[-1], TOKENS[SECOND])   # learned from the 429: the first account is not tried again

    def test_refused_on_the_last_account_is_shown_as_it_came(self):
        self.up.replies[TOKENS[FIRST]] = [{'status': 429, 'headers': usage(**{'5h': (1.0, 700, 'rejected')})}]
        self.up.replies[TOKENS[SECOND]] = [{'status': 429, 'headers': usage(**{'5h': (1.0, 300, 'rejected')}), 'chunks': [b'{"real":"limit"}']}]
        code, headers, data = self.post(stream=True)
        self.assertEqual((code, data), (429, b'{"real":"limit"}'))
        self.assertEqual(self.up.tokens(), [TOKENS[FIRST], TOKENS[SECOND]])

    def test_a_bad_credential_skips_that_account(self):
        self.up.replies[TOKENS[FIRST]] = [{'status': 401, 'headers': [], 'chunks': [b'{"bad":"token"}']}]
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[FIRST], TOKENS[SECOND], TOKENS[SECOND]])
        view = status.overview(self.cfg, self.store.snapshot())
        self.assertTrue(view['accounts'][0]['refused_now'])
        # Ten minutes later it is tried again (a refused credential costs nothing).
        later = time.time() + 601
        self.assertEqual(status.overview(self.cfg, self.store.snapshot(), later)['routes']['opus']['account'], FIRST)

    def test_bad_credentials_everywhere_holds_a_token_count(self):
        self.up.replies[TOKENS[FIRST]] = [{'status': 401, 'headers': []}]
        self.up.replies[TOKENS[SECOND]] = [{'status': 401, 'headers': []}]
        self.assertEqual(self.post(path='/v1/messages/count_tokens?beta=true')[0], 401)
        self.assertEqual(self.up.tokens(), [TOKENS[FIRST], TOKENS[SECOND]])

    def test_other_answers_pass_through_untouched(self):
        self.up.replies[TOKENS[FIRST]] = [{'status': 404, 'headers': [('request-id', 'req_1')], 'chunks': [b'{"not":"a model"}']}]
        code, headers, data = self.post(model='JuniorTaskDoer')
        self.assertEqual((code, data), (404, b'{"not":"a model"}'))
        self.assertEqual(headers['request-id'], 'req_1')
        self.assertEqual(self.up.tokens(), [TOKENS[FIRST]])

    def test_streamed_reply_arrives_while_it_is_made(self):
        hold = threading.Event()
        self.up.replies[TOKENS[FIRST]] = [{'chunks': [b'event: first', b'\nevent: last'], 'hold': hold}]
        conn = http.client.HTTPConnection('127.0.0.1', self.cfg['listen_port'], timeout=15)
        conn.request('POST', '/v1/messages?beta=true', body=request_body(stream=True), headers={'content-type': 'application/json', 'x-code-router-key': KEY})
        resp = conn.getresponse()
        self.assertEqual(resp.read1(13), b'event: first')
        hold.set()
        self.assertEqual(resp.read(), b'\nevent: last')
        conn.close()

    def test_caller_without_the_key_is_refused(self):
        self.assertEqual(self.post(key='wrong')[0], 401)
        self.assertEqual(self.post(key=None)[0], 401)
        code, _, data = self.get('/health')
        self.assertEqual((code, 'accounts' in json.loads(data)), (200, False))
        self.assertEqual(self.up.tokens(), [])

    def test_unreachable_service_is_a_clear_error_and_nothing_is_counted(self):
        self.router.up_port, self.router.up_https = 1, False
        code, _, data = self.post()
        self.assertEqual(code, 502)
        self.assertEqual(json.loads(data)['error']['type'], 'api_error')
        self.assertEqual(self.store.snapshot()['accounts'], {})


class AfterReview(Base):
    def test_the_request_method_is_kept(self):
        code, _, data = self.send('DELETE', '/v1/messages/batches/id?beta=true', request_body(), KEY)
        self.assertEqual((code, data), (200, b'{"ok":true}'))
        self.assertEqual(self.up.method_for(TOKENS[FIRST]), ['DELETE'])

    def test_an_unreadable_token_skips_that_account_without_contact(self):
        os.remove(self.cfg['accounts'][0]['token_file'])
        self.assertEqual(self.post()[0], 200)
        self.assertEqual(self.up.tokens(), [TOKENS[SECOND]])
        view = status.overview(self.cfg, self.store.snapshot())
        self.assertTrue(view['accounts'][0]['refused_now'])
        self.assertEqual(view['routes']['opus']['account'], SECOND)

    def test_a_broken_settings_file_keeps_the_last_good_settings(self):
        config.save(self.cfg, self.cfg_path)
        self.router.reload()
        for broken in ('[]', '{"accounts": "x"}', '{"accounts": [{"email": "a@b.c", "caps": {"7d": [1]}}]}', '{"accounts": [{"email": 5}]}'):
            with open(self.cfg_path, 'w') as handle:
                handle.write(broken)
            os.utime(self.cfg_path, (time.time() + 5, time.time() + 5))
            self.assertEqual(self.post()[0], 200)   # still served, with the settings from before
        self.assertEqual([a['email'] for a in self.router.cfg['accounts']], [FIRST, SECOND])

    def test_the_key_is_checked_before_the_body_is_read(self):
        import socket
        sock = socket.create_connection(('127.0.0.1', self.cfg['listen_port']), timeout=5)
        sock.sendall(b'POST /v1/messages HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nContent-Length: 1000000\r\nx-code-router-key: wrong\r\n\r\n')
        started = time.time()
        reply = sock.recv(4096)
        sock.close()
        self.assertTrue(reply.startswith(b'HTTP/1.1 401'), reply[:60])
        self.assertLess(time.time() - started, 3)
        self.assertEqual(self.up.tokens(), [])

    def test_the_previous_key_stays_valid_after_a_rotation(self):
        other = Router(self.cfg, Store(self.store.path), os.path.join(self.tmp, 'r2.jsonl'), access_key='new-key', previous_key='old-key', config_file=self.cfg_path)
        self.cfg['listen_port'] = free_port()
        thread = threading.Thread(target=lambda: other.serve_forever(), daemon=True)
        self.cfg = dict(self.cfg, listen_port=self.cfg['listen_port'])
        import types
        other.cfg['listen_port'] = self.cfg['listen_port']
        thread.start()
        for _ in range(100):
            try:
                if self.send('GET', '/health', None, key=None)[0] == 200:
                    break
            except OSError:
                pass
            time.sleep(0.05)
        self.cfg['listen_port'] = other.cfg['listen_port']
        try:
            self.assertEqual(self.send('POST', '/v1/messages', request_body(), key='old-key')[0], 200)
            self.assertEqual(self.send('POST', '/v1/messages', request_body(), key='new-key')[0], 200)
            self.assertEqual(self.send('POST', '/v1/messages', request_body(), key='other')[0], 401)
            code, _, data = self.send('GET', '/health', None, key=None)
            self.assertNotIn('desktop_account', json.loads(data))
        finally:
            other.stop()

    def test_two_processes_agree_on_the_state_file(self):
        other = Store(self.store.path)
        self.store.note(FIRST, {'7d': {'utilization': 0.4, 'resets_at': 5000, 'status': 'allowed'}}, {}, 100)
        other.seed(SECOND, '7d', 1.0, 9999, 100)          # a command, run while the router holds its own copy
        self.assertEqual(other.snapshot()['accounts'][SECOND]['windows']['7d']['seeded'], True)
        self.store.counted(FIRST)                        # the router writes again: the command's note must survive
        state = self.store.snapshot()
        self.assertEqual(state['accounts'][SECOND]['windows']['7d']['utilization'], 1.0)
        self.assertEqual(state['accounts'][FIRST]['requests'], 1)
        self.store.report(FIRST, '7d_oi', 1.0, 7000, 110)   # the pill lays the usage report over what was seen
        state = other.snapshot()
        self.assertEqual(state['accounts'][FIRST]['windows']['7d_oi']['utilization'], 1.0)
        self.assertEqual(state['accounts'][FIRST]['windows']['7d']['utilization'], 0.4)
        with open(self.store.path, 'w') as handle:
            handle.write('{not json')
        self.assertEqual(other.snapshot(), {'accounts': {}})
        self.assertEqual(len([n for n in os.listdir(self.tmp) if n.startswith('state.json.damaged-')]), 1)


class Pieces(unittest.TestCase):
    def test_pill_follows_the_focused_desktop_window_and_hides_for_other_apps(self):
        windows = {101: (0, 30, 1200, 800), 202: (1200, 30, 800, 600)}
        focus = 101
        surface = mock.Mock(demo=False, rect=None)
        visible = False

        def set_visible(value):
            nonlocal visible
            visible = value

        def x11(*args):
            if args[1] == 'search':
                return '101\n202'
            if args[1] == 'getactivewindow':
                return str(focus)
            if args[1] == 'getwindowgeometry':
                return '\n'.join(f'{key}={value}' for key, value in zip('X Y WIDTH HEIGHT'.split(), windows[int(args[-1])]))
            raise AssertionError(args)

        surface.get_visible.side_effect = lambda: visible
        surface.show_all.side_effect = lambda: set_visible(True)
        surface.hide.side_effect = lambda: set_visible(False)
        with mock.patch.object(pill, 'sh', side_effect=x11):
            for focus in (101, 202, 303, 202):
                with self.subTest(focus=focus):
                    pill.Pill.tick(surface)
                    self.assertEqual((visible, surface.rect), (focus in windows, windows.get(focus)))

    def test_windows_per_model(self):
        self.assertEqual(required_windows(OPUS), ('5h', '7d'))
        self.assertEqual(required_windows('claude-sonnet-5-5'), ('5h', '7d'))
        self.assertEqual(required_windows(FABLE), ('5h', '7d', '7d_oi'))
        self.assertEqual(required_windows(None), ('5h', '7d'))
        self.assertEqual(required_windows('chief[1m]'), ('5h', '7d', '7d_oi'))
        self.assertEqual(required_windows('Principal[1m]'), ('5h', '7d'))

    def test_ids_keep_their_length(self):
        body = request_body()
        out, count = rewrite_ids(body, {'account_uuid': 'a' * 36, 'organization_uuid': 'b' * 36})
        self.assertEqual((count, len(out)), (2, len(body)))

    def test_the_log_holds_no_request_content(self):
        base = Routing('test_first_account_gets_it_with_its_own_ids_and_token')
        try:
            base.setUp()
            base.post()
            base.wait_log()
            text = open(os.path.join(base.tmp, 'requests.jsonl')).read()
            self.assertNotIn('Bearer', text)
            self.assertNotIn('tok-first', text)
            self.assertEqual(json.loads(text)['model'], OPUS)
        finally:
            base.tearDown()

    def test_set_and_status_commands(self):
        tmp = tempfile.mkdtemp(prefix='ccd-router-cli-')
        old = os.environ.get('CCD_ROUTER_CONFIG')
        os.environ['CCD_ROUTER_CONFIG'] = os.path.join(tmp, 'config.json')
        try:
            token_file = os.path.join(tmp, 'token')
            open(token_file, 'w').write('x' * 40)
            cli.main(['add', 'first@example.com', '--token-file', token_file, '--account-uuid', IDS[FIRST][0], '--organization-uuid', IDS[FIRST][1], '--caps', 'weekly=90'])
            cli.main(['add', 'second@example.com', '--token-file', token_file, '--account-uuid', IDS[SECOND][0], '--organization-uuid', IDS[SECOND][1]])
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(cli.main(['set', 'second', 'weekly', '50']), 0)
                self.assertEqual(cli.main(['set', 'first', 'fable', '101']), 2)
                self.assertEqual(cli.main(['status']), 0)
                cli.main(['list'])
            accounts = config.load()['accounts']
            self.assertEqual([(a['email'], a['caps']) for a in accounts], [(FIRST, {'7d': 90.0}), (SECOND, {'7d': 50.0})])
            self.assertIn('Weekly cap 50%', out.getvalue())
            self.assertIn('second@example.com', out.getvalue())
        finally:
            if old is None:
                os.environ.pop('CCD_ROUTER_CONFIG', None)
            else:
                os.environ['CCD_ROUTER_CONFIG'] = old
            shutil.rmtree(tmp, ignore_errors=True)

    def test_usage_report_is_reduced_to_the_three_quotas(self):
        report = web_session.parse_usage({
            'five_hour': {'utilization': 12.3456, 'resets_at': '2026-12-12T07:09:59.675515+00:00'},
            'seven_day': {'utilization': 40.0, 'resets_at': '2026-12-18T01:59:59+00:00'},
            'limits': [{'kind': 'weekly_all', 'percent': 41, 'resets_at': '2026-12-18T01:59:59+00:00'},
                       {'kind': 'weekly_scoped', 'percent': 100, 'percent_precise': 99.4, 'resets_at': '2026-12-18T01:59:59+00:00'}],
            'cedar_ember': {'grants': [{'id': 'g1', 'clears': ['five_hour'], 'resets_left': 1, 'ends_at': '2099-01-01T00:00:00+00:00'}]},
            'juniper_tide': None})
        self.assertEqual(report['rows']['5h']['used'], 0.123456)
        self.assertEqual(report['rows']['7d']['used'], 0.41)
        self.assertEqual(report['rows']['7d_oi'], {'used': 0.994, 'resets_at': 1797559199})
        idle = web_session.parse_usage({'five_hour': None, 'seven_day': None, 'limits': []})
        self.assertEqual(idle['rows']['5h'], {'used': 0.0, 'resets_at': None})
        self.assertIsNone(idle['rows']['7d']['used'])

    def test_reset_offers_follow_what_a_grant_refills(self):
        now = 1_000_000
        grants = [{'id': 'a', 'clears': ['five_hour'], 'resets_left': 2},
                  {'id': 'b', 'clears': ['five_hour', 'seven_day'], 'resets_left': 1},
                  {'id': 'c', 'clears': ['seven_day'], 'resets_left': 1, 'paused': True},
                  {'id': 'd', 'clears': ['seven_day'], 'resets_left': 0},
                  {'id': 'e', 'clears': ['seven_day'], 'resets_left': 1, 'ends_at': '1970-01-01T00:00:00+00:00'},
                  {'id': 'f', 'clears': ['seven_day_scoped'], 'resets_left': 1}]
        self.assertEqual([g['id'] for g in web_session.offered(grants, '5h', now)], ['a', 'b'])
        self.assertEqual([g['id'] for g in web_session.offered(grants, '7d', now)], ['b'])
        self.assertEqual([g['id'] for g in web_session.offered(grants, '7d_oi', now)], ['f'])
        self.assertEqual(web_session.offered(None, '7d', now), [])

    def test_settings_reset_inventory(self):
        from unittest.mock import patch
        grant = {'id': 'first', 'clears': ['seven_day_overage_included'], 'gives_back_weekly': True,
                 'ends_at': '2099-01-01T00:00:00Z', 'resets_left': 1, 'usable_now': True}
        block = {'eligible': True, 'grants': [grant, dict(grant, id='second'), grant,
                 dict(grant, id='spent', resets_left=0)], 'next_grant_id': 'second'}
        with patch.object(web_session, 'call', return_value=(200, {'cedar_ember': block})) as get:
            account = {'organization_uuid': 'test'}
            report = web_session.usage(account)
            get.assert_called_once_with(account, 'GET', '/api/organizations/test/usage?cedar_ember=1&skip_spend=1')
        self.assertEqual(web_session.offered(report['resets'], '7d'), [])
        items = web_session.offered(report['resets'], '7d_oi')
        self.assertEqual(sum(g['resets_left'] for g in items), 2)
        self.assertFalse(any(g['claimable'] for g in items))
        block.update(at_limit=True, exhausted=['seven_day'])
        items = web_session.offered(web_session.parse_usage({'cedar_ember': block})['resets'], '7d_oi')
        self.assertTrue(items[0]['claimable'])
        self.assertEqual(items[0]['id'], 'second')
        block['cooldown_until'] = '2099-01-01T00:00:00Z'
        self.assertFalse(any(g['claimable'] for g in web_session.parse_usage({'cedar_ember': block})['resets']))
        self.assertIsNone(web_session.parse_usage({})['resets'])
        self.assertEqual(web_session.parse_usage({'cedar_ember': {'eligible': False}})['resets'], [])

    def test_reset_distinguishes_surface_rejection_from_ambiguous_failures(self):
        account = {'organization_uuid': 'fixture'}
        for status, body, expected in (
            (200, {'result': 'ineligible', 'reason': 'surface', 'reset': False}, 'surface_denied'),
            (200, {'result': 'ineligible', 'reason': 'other'}, 'error'),
            (200, {'result': 'reset'}, 'ok'),
            (200, {'result': 'reset', 'reset': False}, 'error'),
            (429, {}, 'rate_limited'),
        ):
            with self.subTest(status=status, body=body), mock.patch.object(web_session, 'call', return_value=(status, body)) as call:
                self.assertEqual(web_session.reset(account, 'fixture-grant'), expected)
                call.assert_called_once()

    def test_surface_rejection_prevents_another_submission_for_that_account(self):
        account = {'email': FIRST}
        surface = mock.Mock(pending=(FIRST, '7d_oi', 'fixture-grant'), resetting=False,
                            accounts=[account, {'email': SECOND}], reset_surface_denied=set(),
                            usage_lock=threading.Lock())
        grant = {'id': 'fixture-grant', 'claimable': True, 'clears': ['seven_day_overage_included'], 'resets_left': 2}
        with mock.patch.object(web_session, 'usage', return_value={'resets': [grant]}), \
             mock.patch.object(web_session, 'reset', return_value='surface_denied') as call, \
             mock.patch.object(pill.threading, 'Thread', side_effect=lambda target, daemon: mock.Mock(start=target)), \
             mock.patch.object(pill.GLib, 'idle_add', side_effect=lambda fn, *args: fn(*args)):
            pill.Pill.on_reset_go(surface, None)
            self.assertIn('Usage settings', surface.notice[1])
            self.assertEqual(surface.reset_surface_denied, {FIRST})
            pill.Pill.on_reset_ask(surface, None, account, '7d_oi', 'fixture-grant')
            self.assertIsNone(surface.pending)
            # Even a stale confirmation cannot bypass the account-level refusal.
            surface.pending = (FIRST, '7d_oi', 'fixture-grant')
            pill.Pill.on_reset_go(surface, None)
            call.assert_called_once()
            pill.Pill.on_reset_ask(surface, None, {'email': SECOND}, '7d_oi', 'other-grant')
            self.assertEqual(surface.pending, (SECOND, '7d_oi', 'other-grant'))

    def test_reset_time_wording(self):
        now = 1_797_058_000
        self.assertTrue(when(now + 25 * 60, now).endswith('(in 25m)'))
        self.assertTrue(when(now + 5 * 3600, now).endswith('(in 5h)'))
        self.assertTrue(when(now + 3 * 86400, now).endswith('(in 3d)'))
        self.assertTrue(when(now + 25 * 60, now).startswith(time.strftime('%H:%M', time.localtime(now + 25 * 60))))
        self.assertEqual(when(None, now), '')

    def test_status_lays_the_usage_report_over_what_the_router_saw(self):
        cfg = {'accounts': [{'email': FIRST, 'caps': {'7d': 90}}, {'email': SECOND}]}
        state = {'accounts': {FIRST: {'windows': {'7d': {'utilization': 1.0, 'resets_at': 1, 'status': 'rejected'}}}, SECOND: {'windows': {}}}}
        seen, sources = status.with_reports(cfg, state, fetch=False)
        self.assertEqual((sources, seen['accounts'][FIRST]['windows']['7d']['utilization']), ({FIRST: 'router', SECOND: 'router'}, 1.0))
        self.assertEqual(seen, state)   # without reports nothing changes
        real = web_session.usage
        web_session.usage = lambda account: {'rows': {'5h': {'used': 0.1, 'resets_at': 500}, '7d': {'used': 0.2, 'resets_at': 900}, '7d_oi': {'used': None, 'resets_at': None}}, 'resets': []} if account['email'] == FIRST else (_ for _ in ()).throw(web_session.NoSession('none'))
        try:
            merged, sources = status.with_reports(cfg, state)
        finally:
            web_session.usage = real
        self.assertEqual(sources, {FIRST: 'report', SECOND: 'router'})
        self.assertEqual(merged['accounts'][FIRST]['windows']['7d']['utilization'], 0.2)
        self.assertNotIn('7d_oi', merged['accounts'][FIRST]['windows'])
        self.assertEqual(status.overview(cfg, merged, now=10)['routes']['opus']['account'], FIRST)
        self.assertEqual(state['accounts'][FIRST]['windows']['7d']['utilization'], 1.0)   # the caller's copy is untouched

    def test_the_start_command_prints_the_address_the_launcher_reads(self):
        # The launcher takes this command's one output line as the router's address. When it once printed
        # nothing, every worker Desktop started afterwards ran without the router.
        tmp = tempfile.mkdtemp(prefix='ccd-router-ensure-')
        saved = {name: os.environ.get(name) for name in ('CCD_ROUTER_CONFIG', 'DISPLAY', 'WAYLAND_DISPLAY')}
        os.environ['CCD_ROUTER_CONFIG'] = os.path.join(tmp, 'config.json')
        for name in ('DISPLAY', 'WAYLAND_DISPLAY'):
            os.environ.pop(name, None)
        try:
            with open(os.path.join(tmp, 'token'), 'w') as handle:
                handle.write('x' * 40)
            cli.main(['add', FIRST, '--token-file', os.path.join(tmp, 'token'), '--account-uuid', IDS[FIRST][0], '--organization-uuid', IDS[FIRST][1]])
            with open(os.path.join(tmp, 'config.json')) as handle:
                cfg = json.load(handle)
            cfg['listen_port'] = free_port()
            cfg['proxy_port'] = free_port()
            with open(os.path.join(tmp, 'config.json'), 'w') as handle:
                json.dump(cfg, handle)
            expected = 'http://127.0.0.1:%d' % cfg['listen_port']
            for _ in range(2):          # first call starts the router, second finds it running
                printed = io.StringIO()
                with redirect_stdout(printed):
                    self.assertEqual(cli.main(['ensure']), 0)
                self.assertEqual(printed.getvalue().strip().splitlines()[-1], expected)
            self.assertTrue(os.path.isfile(os.path.join(tmp, 'access-key')))
            # The router brings up the local proxy beside it, and the launcher reads what a worker needs for it.
            printed = io.StringIO()
            with redirect_stdout(printed):
                self.assertEqual(cli.main(['proxy-env']), 0)
            lines = printed.getvalue().splitlines()
            self.assertEqual(lines[0], 'HTTPS_PROXY=http://127.0.0.1:%d' % cfg['proxy_port'])
            self.assertEqual(lines[-1], 'NODE_EXTRA_CA_CERTS=%s' % os.path.join(tmp, 'proxy', 'ca.pem'))
            self.assertTrue(os.path.isfile(os.path.join(tmp, 'proxy', 'ca.pem')))
            printed = io.StringIO()
            with redirect_stdout(printed):
                cli.main(['doctor'])
            self.assertIn('proxy:       listening at http://127.0.0.1:%d for api.anthropic.com' % cfg['proxy_port'], printed.getvalue())
            cli.main(['stop'])
            printed = io.StringIO()
            with redirect_stdout(printed):
                self.assertEqual(cli.main(['proxy-env']), 1)      # nothing once the router (and its proxy) is gone
            self.assertEqual(printed.getvalue(), '')
        finally:
            for name, value in saved.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            shutil.rmtree(tmp, ignore_errors=True)

    def test_launcher_install_is_repeatable(self):
        tmp = tempfile.mkdtemp(prefix='ccd-router-launcher-')
        try:
            program = os.path.join(tmp, 'claude-code', '2.1.330', 'abc', 'claude')
            os.makedirs(os.path.dirname(program))
            open(program, 'wb').write(b'\x7fELF program')
            open(os.path.join(os.path.dirname(program), '.verified'), 'wb').write(b'x' * 64)
            self.assertEqual(launcher.state(launcher.program_paths([tmp]).__next__()), 'plain')
            self.assertEqual(len(launcher.install([tmp])), 1)
            self.assertEqual(open(os.path.join(os.path.dirname(program), 'claude.real'), 'rb').read(), b'\x7fELF program')
            self.assertEqual(open(program).read(), launcher.LAUNCHER.read_text())
            self.assertEqual(os.stat(program).st_mode & 0o777, 0o755)
            self.assertEqual(launcher.install([tmp]), [])
            # A newer program downloaded over the launcher: wrapped again, the older program kept beside it.
            os.rename(program, os.path.join(os.path.dirname(program), 'gone'))
            open(program, 'wb').write(b'\x7fELF newer')
            self.assertEqual(len(launcher.install([tmp])), 1)
            self.assertEqual(len([n for n in os.listdir(os.path.dirname(program)) if n.startswith('claude.real.')]), 1)
            self.assertEqual(open(os.path.join(os.path.dirname(program), 'claude.real'), 'rb').read(), b'\x7fELF newer')
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ProxyTests(unittest.TestCase):
    """The local proxy: a session keeps Anthropic's own address (so Remote Control links) while its model requests
    reach the router."""

    class StandIn(BaseHTTPRequestHandler):
        """Stands in for the router (POST) and for Anthropic (GET) and records what reached it."""
        protocol_version = 'HTTP/1.1'
        seen = None

        def log_message(self, *args):
            pass

        def do_POST(self):
            self.seen['router'].append((self.path, self.headers.get('X-Code-Router-Key'), self.headers.get('Authorization'), self.rfile.read(int(self.headers.get('Content-Length') or 0))))
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', '2')
            self.end_headers()
            self.wfile.write(b'ok')

        def do_GET(self):
            self.seen['anthropic'].append((self.path, self.headers.get('Authorization')))
            self.send_response(200)
            self.send_header('Transfer-Encoding', 'chunked')
            self.end_headers()
            self.wfile.write(b'5\r\nanthr\r\n0\r\n\r\n')

    def test_model_requests_reach_the_router_and_the_rest_goes_on_as_sent(self):
        notes, seen = [], {'router': [], 'anthropic': []}
        type(self).StandIn.seen = seen
        tmp = tempfile.mkdtemp(prefix='ccd-proxy-')
        try:
            front = proxy.ensure_certs(os.path.join(tmp, 'front'))                    # what the session sees: a certificate for api.anthropic.com
            back = proxy.ensure_certs(os.path.join(tmp, 'back'), host='127.0.0.1')    # the stand-in for Anthropic
            router = ThreadingHTTPServer(('127.0.0.1', 0), self.StandIn)
            anthropic = ThreadingHTTPServer(('127.0.0.1', 0), self.StandIn)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(str(back[1]), str(back[2]))
            anthropic.socket = context.wrap_socket(anthropic.socket, server_side=True)
            for server in (router, anthropic):
                threading.Thread(target=server.serve_forever, daemon=True).start()
            trust = ssl.create_default_context(cafile=str(back[0]))
            local = proxy.Proxy(('127.0.0.1', 0), front, 'http://127.0.0.1:%d' % router.server_port, KEY,
                                upstream=('127.0.0.1', anthropic.server_address[1]), note=notes.append, upstream_context=trust)
            threading.Thread(target=local.serve_forever, daemon=True).start()

            def session_request(method, path, body=b''):
                """What a session does: CONNECT through the proxy, TLS as for api.anthropic.com, one request, read to the end."""
                raw = socket.create_connection(local.server_address, timeout=10)
                raw.sendall(b'CONNECT api.anthropic.com:443 HTTP/1.1\r\nHost: api.anthropic.com:443\r\n\r\n')
                head = b''
                while b'\r\n\r\n' not in head:
                    head += raw.recv(1024)
                self.assertTrue(head.startswith(b'HTTP/1.1 200'), head[:60])
                tls = ssl.create_default_context(cafile=str(front[0])).wrap_socket(raw, server_hostname='api.anthropic.com')
                head = '%s %s HTTP/1.1\r\nHost: api.anthropic.com\r\nAuthorization: Bearer the-session-sign-in\r\nContent-Length: %d\r\n\r\n' % (method, path, len(body))
                tls.sendall(head.encode() + body)
                answer = b''
                while True:
                    data = tls.recv(65536)
                    if not data:
                        return answer
                    answer += data

            answer = session_request('POST', '/v1/messages?beta=true', b'{"model":"m"}')
            self.assertTrue(answer.startswith(b'HTTP/1.1 200'), answer[:80])
            self.assertTrue(answer.endswith(b'ok'), answer[-40:])
            answer = session_request('GET', '/v1/code/sessions/cse_x/worker')
            self.assertTrue(answer.startswith(b'HTTP/1.1 200'), answer[:80])
            self.assertIn(b'5\r\nanthr\r\n0\r\n\r\n', answer)
            # The router got the model request with the router key and without the session's own sign-in;
            # Anthropic got the rest exactly as signed in by the session.
            self.assertEqual(seen['router'], [('/v1/messages?beta=true', KEY, None, b'{"model":"m"}')])
            self.assertEqual(seen['anthropic'], [('/v1/code/sessions/cse_x/worker', 'Bearer the-session-sign-in')])
            self.assertEqual([(n[2], n[3], n[4]) for n in notes if n[0] == 'request'], [('/v1/messages', 'router', '200'), ('/v1/code/sessions/cse_x/worker', 'anthropic', '200')])
            # An unencrypted request for some other host, sent with its full address, is passed on too.
            raw = socket.create_connection(local.server_address, timeout=10)
            raw.sendall(b'GET http://127.0.0.1:%d/over/plain HTTP/1.1\r\nHost: somewhere.invalid\r\n\r\n' % router.server_port)
            answer = b''
            while True:
                data = raw.recv(65536)
                if not data:
                    break
                answer += data
            self.assertTrue(answer.startswith(b'HTTP/1.1 200'), answer[:60])
            self.assertIn(b'anthr', answer)
            self.assertEqual(seen['router'][0][:2], ('/v1/messages?beta=true', KEY))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_certificates_survive_a_restart_of_the_router(self):
        # Sessions load the proxy's authority once, at start. If a router restart replaced it, every running
        # session would stop trusting the proxy ("certificate verification failed") until it was restarted itself.
        tmp = tempfile.mkdtemp(prefix='ccd-certs-')
        try:
            first = proxy.ensure_certs(os.path.join(tmp, 'p'))
            before = [open(str(f), 'rb').read() for f in first]
            time.sleep(1.1)
            second = proxy.ensure_certs(os.path.join(tmp, 'p'))
            self.assertEqual([str(f) for f in second], [str(f) for f in first])
            self.assertEqual([open(str(f), 'rb').read() for f in second], before)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_stop_frees_the_proxy_port_for_the_router_that_follows(self):
        # The replacement starts within a second of the old router being told to stop. While the old one kept
        # the port for its last requests, the new one could not bind and ran without the proxy: no Remote Control.
        tmp = tempfile.mkdtemp(prefix='ccd-proxy-stop-')
        saved = os.environ.get('CCD_ROUTER_CONFIG')
        os.environ['CCD_ROUTER_CONFIG'] = os.path.join(tmp, 'config.json')   # the proxy's certificates are made beside the settings file
        try:
            cfg = {'listen_host': '127.0.0.1', 'listen_port': free_port(), 'proxy_port': free_port(), 'upstream': 'https://127.0.0.1:1', 'accounts': []}
            router = Router(cfg, Store(os.path.join(tmp, 'state.json')), os.path.join(tmp, 'requests.jsonl'), access_key=KEY)
            router.start_proxy()
            port = router.proxy.server_address[1]
            router.stop()
            deadline = time.time() + 5
            while True:
                probe = socket.socket()
                try:
                    probe.bind(('127.0.0.1', port))
                    probe.close()
                    break
                except OSError:
                    probe.close()
                    self.assertLess(time.time(), deadline, 'the proxy port is still taken after stop')
                    time.sleep(0.05)
        finally:
            if saved is None:
                os.environ.pop('CCD_ROUTER_CONFIG', None)
            else:
                os.environ['CCD_ROUTER_CONFIG'] = saved
            shutil.rmtree(tmp, ignore_errors=True)

    def test_the_proxy_waits_for_a_port_the_previous_router_is_still_leaving(self):
        tmp = tempfile.mkdtemp(prefix='ccd-proxy-wait-')
        holder = socket.socket()
        saved = os.environ.get('CCD_ROUTER_CONFIG')
        os.environ['CCD_ROUTER_CONFIG'] = os.path.join(tmp, 'config.json')
        try:
            port = free_port()
            holder.bind(('127.0.0.1', port))
            holder.listen(1)
            cfg = {'listen_host': '127.0.0.1', 'listen_port': free_port(), 'proxy_port': port, 'upstream': 'https://127.0.0.1:1', 'accounts': []}
            router = Router(cfg, Store(os.path.join(tmp, 'state.json')), os.path.join(tmp, 'requests.jsonl'), access_key=KEY)
            starting = threading.Thread(target=router.start_proxy, daemon=True)
            starting.start()
            time.sleep(0.7)
            self.assertIsNone(router.proxy, 'the router gave up on the proxy while its port was still in use')
            holder.close()
            starting.join(12)
            self.assertFalse(starting.is_alive())
            self.assertTrue(router.proxy)
            self.assertEqual(router.proxy.server_address[1], port)
            router.stop()
        finally:
            holder.close()
            if saved is None:
                os.environ.pop('CCD_ROUTER_CONFIG', None)
            else:
                os.environ['CCD_ROUTER_CONFIG'] = saved
            shutil.rmtree(tmp, ignore_errors=True)

    def test_which_requests_are_model_requests(self):
        self.assertTrue(proxy.is_model_request('/v1/messages?beta=true'))
        self.assertTrue(proxy.is_model_request('/v1/messages/count_tokens'))
        for path in ('/v1/code/sessions', '/v1/models', '/api/oauth/profile'):
            self.assertFalse(proxy.is_model_request(path), path)

    def test_the_end_of_a_chunked_body_is_found_by_walking_the_chunks(self):
        body = b'4\r\nWiki\r\n5\r\npedia\r\n0\r\n\r\n'
        self.assertEqual(proxy.chunked_end(body), len(body))
        self.assertIsNone(proxy.chunked_end(b'4\r\nWiki\r\n5\r\nped'))
        data = b'he\r\n0\r\n\r\nllo'                                     # a chunk holding what looks like the end
        body = b'%x\r\n' % len(data) + data + b'\r\n0\r\n\r\n'
        self.assertEqual(proxy.chunked_end(body), len(body))
        self.assertEqual(proxy.chunked_end(b'2\r\nhi\r\n0\r\nX-Trailer: 1\r\n\r\n'), len(b'2\r\nhi\r\n0\r\nX-Trailer: 1\r\n\r\n'))

    def test_a_streamed_reply_moves_chunk_by_chunk_and_is_not_held_back(self):
        class Source:
            def __init__(self, parts):
                self.parts = list(parts)

            def recv(self, size):
                return self.parts.pop(0) if self.parts else b''

        class Target:
            def __init__(self):
                self.pieces = []

            def sendall(self, data):
                self.pieces.append(data)
        for headers, parts, expected in (({b'transfer-encoding': b'chunked'}, [b'5\r\nfirst\r\n', b'6\r\nsecond\r\n', b'0\r\n\r\n'], [b'5\r\nfirst\r\n', b'6\r\nsecond\r\n', b'0\r\n\r\n']),
                                         ({b'content-length': b'8'}, [b'abc', b'defgh'], [b'abc', b'defgh']),
                                         ({}, [b'x', b'yz', b''], [b'x', b'yz'])):
            target = Target()
            self.assertTrue(proxy.relay_body(Source(parts), target, headers, b''))
            self.assertEqual(target.pieces, expected)


if __name__ == '__main__':
    unittest.main(verbosity=2)
