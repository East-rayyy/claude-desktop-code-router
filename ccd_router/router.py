"""The proxy. Code workers send their requests here; each request goes out under the first account in the
ranked list that can take it.

Rules:
  - A request needs the 5-hour and weekly windows; a Fable request also needs the Fable window.
  - An account is skipped when a needed window is at or over that account's cap, is rejected, the account is
    visibly on usage credit, or its credential was refused.
  - Usage credit is never used: nothing is sent to an account once it is at its cap.
  - When no account can take the request, the worker gets the ordinary "usage limit reached" answer.
  - Usage is read from the headers of every reply, so no extra requests are made.
  - A token count costs nothing and is never held back.
Every outgoing request carries the chosen account's token and its account and organisation ids. Nothing about
the request content is logged. Only callers that present the access key (the workers the launcher starts)
may use it.
"""

import errno
import hashlib
import hmac
import http.client
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, config, proxy, quota
from .store import Store

HOP = frozenset(('transfer-encoding', 'content-length', 'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization', 'te', 'trailer', 'upgrade'))
NOT_FORWARDED = HOP | frozenset(('host', 'accept-encoding', 'authorization', 'x-api-key', 'x-code-router-key', 'cookie'))
# Model names and Desktop's short aliases for them (ANTHROPIC_DEFAULT_FABLE_MODEL is "chief[1m]" there).
FABLE = re.compile(r'fable|mythos|chief', re.I)
FREE_PATHS = ('/v1/messages/count_tokens',)
RETRY_STATUSES = (429, 401, 403)
AUTH_RETRY_SECONDS = 600
CONNECT_TIMEOUT = 20
PROXY_BIND_WAIT = 8   # seconds the proxy keeps trying for its port while the previous router lets its requests finish
READ_TIMEOUT = 900
ID_KEYS = ('account_uuid', 'organization_uuid')


def required_windows(model):
    return ('5h', '7d', '7d_oi') if model and FABLE.search(str(model)) else ('5h', '7d')


def blocked(account, state, windows, now):
    """Why an account cannot take a request that needs these windows. An empty list means it can."""
    info = (state.get('accounts') or {}).get(account['email']) or {}
    refused = info.get('last_auth_error')
    if refused and now - float(refused.get('at') or 0) < AUTH_RETRY_SECONDS:
        return ['credential refused (HTTP %s)' % refused.get('status')]
    reasons = []
    if quota.in_overage(info.get('level')):
        reasons.append('on usage credit')
    known = info.get('windows') or {}
    for window in windows:
        known_window = known.get(window)
        if not known_window:
            continue
        used = quota.used_fraction(known_window, now)
        if isinstance(used, (int, float)) and used >= config.cap(account, window) / 100.0 - 1e-9:
            reasons.append('%s at cap' % quota.label(window))
            continue
        resets_at = known_window.get('resets_at')
        if known_window.get('status') == 'rejected' and (not isinstance(resets_at, (int, float)) or now < resets_at):
            reasons.append('%s rejected' % quota.label(window))
    return reasons


def choose(accounts, state, windows, now, skip=(), free=False):
    """First account in ranking order that can take a request needing these windows.

    Returns (account or None, why each earlier account was passed over). For a free request the first account
    whose credential was not refused is used even when it is at its cap.
    """
    passed = {}
    fallback = None
    for account in accounts:
        email = account['email']
        if email in skip:
            continue
        reasons = blocked(account, state, windows, now)
        if not reasons:
            return account, passed
        passed[email] = reasons
        if fallback is None and free and not reasons[0].startswith('credential refused'):
            fallback = account
    return fallback, passed


def rewrite_ids(body, account):
    """Point the account and organisation ids in the request body at the chosen account. Ids keep their
    length, so nothing else in the body moves. Returns (body, number of ids replaced)."""
    out = body
    count = 0
    for key in ID_KEYS:
        value = account.get(key)
        if not value:
            continue
        # "account_uuid":"…" in plain JSON, or account_uuid\":\"…\" when the ids sit inside an escaped string.
        pattern = re.compile(rb'(' + key.encode() + rb'(?:\\)?"(?:\\)?:(?:\\)?")[0-9a-fA-F-]{36}')
        out, replaced = pattern.subn(lambda match, value=value.encode(): match.group(1) + value, out)
        count += replaced
    return out, count


def request_facts(body):
    """(model, stream) read from the request body. The content itself is not kept."""
    try:
        parsed = json.loads(body)
    except ValueError:
        return None, False
    if not isinstance(parsed, dict):
        return None, False
    model = parsed.get('model')
    return (model if isinstance(model, str) else None), bool(parsed.get('stream'))


def local_time(when):
    return time.strftime('%a %d %b %H:%M', time.localtime(when))


class Router:
    def __init__(self, cfg, store, log_file=None, access_key='', config_file=None, previous_key=''):
        self.cfg = cfg
        self.store = store
        self.log_file = str(log_file) if log_file else None
        self.log_lock = threading.Lock()
        self.access_key = access_key
        self.keys = [k for k in (access_key, previous_key) if k]
        self.key_id = hashlib.sha256(access_key.encode()).hexdigest()[:16] if access_key else ''
        self.config_file = str(config_file) if config_file else None
        self.cfg_mtime = os.stat(self.config_file).st_mtime if self.config_file and os.path.isfile(self.config_file) else 0
        self.active = 0
        self.proxy = None
        self.proxy_log_file = os.path.join(os.path.dirname(self.log_file), 'proxy.jsonl') if self.log_file else None
        parts = urllib.parse.urlsplit(cfg['upstream'])
        self.up_host = parts.hostname
        self.up_port = parts.port or (443 if parts.scheme == 'https' else 80)
        self.up_https = parts.scheme == 'https'

    @property
    def base_url(self):
        return 'http://%s:%d' % (self.cfg['listen_host'], self.cfg['listen_port'])

    def reload(self):
        """Pick up a changed settings file (caps, accounts) at the next request."""
        if not self.config_file or not os.path.isfile(self.config_file):
            return
        mtime = os.stat(self.config_file).st_mtime
        if mtime != self.cfg_mtime:
            self.cfg_mtime = mtime
            try:
                fresh = config.load(self.config_file)
                if not isinstance(fresh.get('accounts'), list):
                    raise TypeError('accounts must be a list')
            except Exception:   # a half-written or broken file of any kind: keep the last good settings
                return
            fresh['listen_host'] = self.cfg['listen_host']
            fresh['listen_port'] = self.cfg['listen_port']
            self.cfg = fresh

    def pick(self, model, skip=(), now=None, free=False):
        now = time.time() if now is None else now
        windows = required_windows(model)
        account, passed = choose(self.cfg['accounts'], self.store.snapshot(), windows, now, skip, free)
        return account, windows, passed

    def connect(self):
        if self.up_https:
            conn = http.client.HTTPSConnection(self.up_host, self.up_port, timeout=CONNECT_TIMEOUT)
        else:
            conn = http.client.HTTPConnection(self.up_host, self.up_port, timeout=CONNECT_TIMEOUT)
        conn.connect()
        conn.sock.settimeout(READ_TIMEOUT)
        return conn

    def log(self, entry):
        if not self.log_file:
            return
        line = json.dumps(entry, separators=(',', ':')) + '\n'
        with self.log_lock:
            os.umask(0o077)
            with open(self.log_file, 'a') as handle:
                handle.write(line)

    def start_proxy(self):
        """The proxy that lets a session keep Anthropic's own address (so Remote Control links) while its model
        requests reach this router. It listens beside the router, on the router's host and the "proxy_port" setting.

        The router this one replaces holds that port until it has let its last requests finish, so the bind is
        retried for a few seconds rather than leaving the new router without the proxy (and without Remote Control)."""
        address = (self.cfg['listen_host'], int(self.cfg.get('proxy_port') or 38768))
        deadline = time.time() + PROXY_BIND_WAIT
        while True:
            try:
                self.proxy = proxy.Proxy(address, proxy.ensure_certs(config.path().with_name('proxy')),
                                         self.base_url, self.access_key, note=self.note_proxy)
                break
            except OSError as error:
                if error.errno != errno.EADDRINUSE or time.time() >= deadline:
                    raise
                time.sleep(0.25)
        threading.Thread(target=self.proxy.serve_forever, kwargs={'poll_interval': 0.5}, daemon=True).start()

    def proxy_summary(self):
        """What the health check and the launcher need to know about the proxy; None when it is not running."""
        return {'url': self.proxy.url, 'ca': self.proxy.ca, 'router': self.base_url} if self.proxy else None

    def note_proxy(self, entry):
        """One line per request through the proxy: method, path, where it went, status, time. Never a body or a header."""
        if not self.proxy_log_file:
            return
        kind, method, path, route, status, ms = entry
        line = json.dumps({'t': time.time(), 'kind': kind, 'method': method, 'path': path, 'route': route, 'status': status, 'ms': ms}, separators=(',', ':')) + '\n'
        with self.log_lock:
            os.umask(0o077)
            try:
                if os.path.isfile(self.proxy_log_file) and os.path.getsize(self.proxy_log_file) > 5000000:
                    os.replace(self.proxy_log_file, self.proxy_log_file + '.1')
                with open(self.proxy_log_file, 'a') as handle:
                    handle.write(line)
            except OSError:
                pass

    def serve_forever(self, with_proxy=False):
        """Serve until stopped. `with_proxy` is for the running router process only: it also brings up the local
        proxy beside it (tests start routers in-process and do not need it)."""
        router = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'
            server_version = 'ccd-router'
            sys_version = ''
            timeout = 60
            disable_nagle_algorithm = True

            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path.split('?')[0] == '/health':
                    self.health()
                else:
                    self.forward()

            def do_POST(self):
                self.forward()

            do_PUT = do_DELETE = do_PATCH = do_POST

            def send_json(self, status, headers, payload):
                body = json.dumps(payload).encode()
                try:
                    self.send_response(status)
                    for name, value in headers.items():
                        self.send_header(name, value)
                    self.send_header('content-type', 'application/json')
                    self.send_header('content-length', str(len(body)))
                    self.send_header('connection', 'close')
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass
                self.close_connection = True

            def known_caller(self):
                supplied = self.headers.get('x-code-router-key') or ''
                return any(hmac.compare_digest(supplied, key) for key in router.keys)

            def health(self):
                known = self.known_caller()
                payload = {'ok': True, 'version': __version__, 'pid': os.getpid(), 'base_url': router.base_url, 'access_key': bool(router.keys), 'key_id': router.key_id, 'active': router.active, 'proxy': router.proxy_summary()}
                if known or not router.keys:
                    payload['desktop_account'] = router.cfg.get('desktop_account') or None
                    payload['accounts'] = [a['email'] for a in router.cfg['accounts']]
                self.send_json(200, {}, payload)

            def read_body(self):
                if 'chunked' in (self.headers.get('transfer-encoding') or '').lower():
                    parts = []
                    while True:
                        size = int(self.rfile.readline(64).split(b';')[0].strip() or b'0', 16)
                        if size == 0:
                            while self.rfile.readline(1024) not in (b'\r\n', b'\n', b''):
                                pass
                            return b''.join(parts)
                        parts.append(self.rfile.read(size))
                        self.rfile.read(2)
                length = int(self.headers.get('content-length') or 0)
                return self.rfile.read(length) if length else b''

            def authorised(self):
                # Checked before the body is read, so an unknown caller cannot hold a worker thread with a slow request.
                if not router.access_key or self.known_caller():
                    return True
                self.send_json(401, {'www-authenticate': 'Bearer'}, {'type': 'error', 'error': {'type': 'authentication_error', 'message': 'Code router: this caller is not known to it.'}})
                return False

            def forward(self):
                router.active += 1
                try:
                    self.route()
                finally:
                    router.active -= 1

            def route(self):
                started = time.time()
                path = self.path.split('?')[0]
                if not self.authorised():
                    router.log({'t': started, 'path': path, 'result': 'unknown caller'})
                    return
                try:
                    body = self.read_body()
                except (OSError, ValueError) as e:
                    self.send_json(400, {}, {'type': 'error', 'error': {'type': 'invalid_request_error', 'message': 'Code router could not read the request (%s).' % type(e).__name__}})
                    return
                model, stream = request_facts(body)
                router.reload()
                free = path in FREE_PATHS
                skip = set()
                attempt = 0
                while True:
                    account, windows, passed = router.pick(model, skip, free=free)
                    if account is None:
                        if free and skip:
                            self.send_json(401, {'www-authenticate': 'Bearer'}, {'type': 'error', 'error': {'type': 'authentication_error', 'message': 'Code router: no account credential was accepted.'}})
                        else:
                            self.all_out(windows, passed)
                        router.log({'t': started, 'path': path, 'model': model, 'stream': stream, 'result': 'no account', 'passed': passed, 'ms': int((time.time() - started) * 1000)})
                        return
                    attempt += 1
                    email = account['email']
                    out, rewritten = rewrite_ids(body, account)
                    headers = {k: v for k, v in self.headers.items() if k.lower() not in NOT_FORWARDED}
                    headers['Host'] = router.up_host
                    headers['Accept-Encoding'] = 'identity'
                    headers['Connection'] = 'close'
                    try:
                        token = config.token(account)
                    except OSError as e:
                        router.store.auth_error(email, int(time.time()), 'token file unreadable')
                        router.log({'t': started, 'path': path, 'model': model, 'stream': stream, 'account': email, 'attempt': attempt, 'result': 'token file unreadable', 'error': type(e).__name__})
                        skip.add(email)
                        continue
                    headers['Authorization'] = 'Bearer ' + token
                    headers['Content-Length'] = str(len(out))
                    conn = None
                    try:
                        conn = router.connect()
                        conn.request(self.command, self.path, body=out, headers=headers)
                        resp = conn.getresponse()
                    except (OSError, http.client.HTTPException) as e:
                        if conn is not None:
                            conn.close()
                        router.log({'t': started, 'path': path, 'model': model, 'stream': stream, 'account': email, 'attempt': attempt, 'result': 'upstream unreachable',
                                    'error': type(e).__name__, 'ms': int((time.time() - started) * 1000)})
                        self.send_json(502, {'request-id': 'ccd-router-unreachable'}, {'type': 'error', 'error': {'type': 'api_error', 'message': 'The Code router could not reach the model service (%s).' % type(e).__name__}})
                        return
                    up_headers = resp.getheaders()
                    windows_seen, level = quota.from_headers(up_headers)
                    if windows_seen or level:
                        router.store.note(email, windows_seen, level, int(time.time()))
                    next_account = router.pick(model, skip | {email}, free=free)[0]
                    if resp.status in RETRY_STATUSES and next_account is not None:
                        # Nothing has reached the worker yet, so the same request can go to the next account.
                        if resp.status != 429:
                            router.store.auth_error(email, int(time.time()), resp.status)
                        try:
                            resp.read()
                        except Exception:
                            pass
                        conn.close()
                        skip.add(email)
                        router.log({'t': started, 'path': path, 'model': model, 'stream': stream, 'account': email, 'attempt': attempt, 'result': 'retry elsewhere', 'upstream_status': resp.status})
                        continue
                    router.store.counted(email)
                    sent = 0
                    try:
                        self.send_response(resp.status, resp.reason)
                        for name, value in up_headers:
                            if name.lower() not in HOP:
                                self.send_header(name, value)
                        self.send_header('connection', 'close')
                        self.end_headers()
                        while True:
                            chunk = resp.read1(65536)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            sent += len(chunk)
                    except OSError:
                        pass  # the worker went away or the line dropped; closing the upstream ends its work
                    finally:
                        conn.close()
                        self.close_connection = True
                    router.log({'t': started, 'path': path, 'model': model, 'stream': stream, 'account': email, 'attempt': attempt, 'passed': passed, 'ids_rewritten': rewritten,
                                'upstream_status': resp.status, 'bytes_out': sent, 'ms': int((time.time() - started) * 1000),
                                'windows': {w: {k: v for k, v in f.items() if k in ('utilization', 'status', 'resets_at')} for w, f in windows_seen.items()}})

                    return  # End this request after its one completed response.

            def all_out(self, windows, passed):
                now = int(time.time())
                state = router.store.snapshot()
                candidates = []
                for account in router.cfg['accounts']:
                    known = ((state.get('accounts') or {}).get(account['email']) or {}).get('windows') or {}
                    for window in windows:
                        resets_at = (known.get(window) or {}).get('resets_at')
                        if isinstance(resets_at, (int, float)) and resets_at > now:
                            candidates.append((resets_at, window))
                earliest, name = min(candidates) if candidates else (now + 900, windows[0])
                primary = ((state.get('accounts') or {}).get(router.cfg['accounts'][0]['email']) if router.cfg['accounts'] else None) or {}
                headers = {
                    'request-id': 'ccd-router-all-accounts-limited',
                    'anthropic-ratelimit-unified-status': 'rejected', 'anthropic-ratelimit-unified-representative-claim': name,
                    'anthropic-ratelimit-unified-reset': str(earliest), 'anthropic-ratelimit-unified-overage-status': 'rejected',
                    'anthropic-ratelimit-unified-overage-disabled-reason': 'org_level_disabled', 'retry-after': str(max(1, earliest - now)),
                }
                for window in windows:
                    known = (primary.get('windows') or {}).get(window) or {}
                    headers['anthropic-ratelimit-unified-%s-status' % window] = 'rejected'
                    headers['anthropic-ratelimit-unified-%s-utilization' % window] = str(known.get('utilization', 1.0))
                    headers['anthropic-ratelimit-unified-%s-reset' % window] = str(known.get('resets_at', earliest))
                reasons = '; '.join('%s: %s' % (email, ', '.join(items)) for email, items in passed.items())
                message = 'No account in the Code router list can take this request (%s). The earliest limit resets at %s.' % (reasons, local_time(earliest))
                self.send_json(429, headers, {'type': 'error', 'error': {'type': 'rate_limit_error', 'message': message}})

        try:
            if with_proxy:
                self.start_proxy()
        except (OSError, ValueError) as error:   # without the proxy a worker gets the router as its request address, and Remote Control cannot link
            sys.stderr.write('%s the local proxy could not start: %s %s\n' % (time.strftime('%H:%M:%S'), type(error).__name__, error))
            sys.stderr.flush()

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        httpd = Server((self.cfg['listen_host'], int(self.cfg['listen_port'])), Handler)
        self.httpd = httpd
        httpd.serve_forever(poll_interval=0.2)

    def stop(self):
        httpd = getattr(self, 'httpd', None)
        if httpd:
            threading.Thread(target=httpd.shutdown, daemon=True).start()
        if self.proxy:
            def free_the_proxy_port():
                self.proxy.shutdown()
                self.proxy.server_close()   # the router that replaces this one needs the port at once
            threading.Thread(target=free_the_proxy_port, daemon=True).start()


def make(cfg=None, store=None, access_key='', config_file=None, previous_key=''):
    cfg = cfg or config.load()
    store = store or Store(config.state_path())
    return Router(cfg, store, config.log_path(), access_key, config_file, previous_key)
