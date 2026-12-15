"""Does a Code worker send its model calls through the local proxy and trust the proxy's certificate?

Must run only inside a sealed network namespace with a private filesystem sandbox (updater.worker_probe puts it
there): the worker is started with the settings the router's launcher gives it, our real proxy sits in front of a
local stand-in that refuses everything, and nothing can reach the internet or an account. The credential handed to
the worker is a made-up placeholder.

Recorded: method, path and status of what reached the proxy and the stand-in. Never a header, a body or a token.

usage: worker_probe.py WORKER_BINARY ca|noca OUTDIR
"""
import json
import ssl
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, '/ccd')
from ccd_router import proxy  # noqa: E402

worker, mode, out = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
home, cfg, tmp = out / 'home', out / 'cfg', out / 'tmp'
for folder in (home, cfg, tmp):
    folder.mkdir(parents=True, exist_ok=True)
seen = []


class StandIn(BaseHTTPRequestHandler):
    """The model service, the session service and the router in one: answers 401 to everything."""
    protocol_version = 'HTTP/1.1'

    def log_message(self, *args):
        pass

    def answer(self):
        length = int(self.headers.get('Content-Length') or 0)
        if length:
            self.rfile.read(length)
        seen.append((self.command, self.path.split('?')[0]))
        body = b'{"type":"error","error":{"type":"authentication_error","message":"stand-in"}}'
        self.send_response(401)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = answer


def serve(handler, tls_for=None):
    server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
    if tls_for:
        certs = proxy.ensure_certs(str(out / 'back'), host=tls_for)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(certs[1]), str(certs[2]))
        server.socket = context.wrap_socket(server.socket, server_side=True)
        server.ca = certs[0]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


service = serve(StandIn, tls_for='127.0.0.1')        # stands in for the model and session services (HTTPS)
router = serve(StandIn)                              # the router leg is plain HTTP, as the real one is

notes = []
front = proxy.ensure_certs(str(out / 'front'))       # a certificate for api.anthropic.com, as the launcher hands out
local = proxy.Proxy(('127.0.0.1', 0), front, 'http://127.0.0.1:%d' % router.server_address[1], 'probe-key',
                    upstream=('127.0.0.1', service.server_address[1]), note=notes.append,
                    upstream_context=ssl.create_default_context(cafile=str(service.ca)))
threading.Thread(target=local.serve_forever, daemon=True).start()
proxy_url = 'http://127.0.0.1:%d' % local.server_address[1]

env = {'PATH': '/usr/bin:/bin', 'HOME': str(home), 'CLAUDE_CONFIG_DIR': str(cfg), 'TMPDIR': str(tmp),
       'LANG': 'C.UTF-8', 'TERM': 'dumb', 'IS_SANDBOX': '1',
       'ANTHROPIC_BASE_URL': 'https://api.anthropic.com',
       'HTTPS_PROXY': proxy_url, 'HTTP_PROXY': proxy_url, 'https_proxy': proxy_url, 'http_proxy': proxy_url,
       'NO_PROXY': 'localhost,127.0.0.1', 'no_proxy': 'localhost,127.0.0.1',
       'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1', 'DISABLE_AUTOUPDATER': '1', 'DISABLE_ERROR_REPORTING': '1',
       'DISABLE_TELEMETRY': '1', 'CLAUDE_CODE_DISABLE_TERMINAL_TITLE': '1',
       # A made-up value, so the worker tries a real model call. It can only reach the local stand-in.
       'ANTHROPIC_AUTH_TOKEN': 'probe-placeholder-not-a-real-credential'}
if mode == 'ca':
    env['NODE_EXTRA_CA_CERTS'] = str(front[0])       # exactly what the launcher exports in router mode

with (out / 'stdout').open('wb') as stdout, (out / 'stderr').open('wb') as stderr:
    proc = subprocess.Popen([str(worker), '--output-format', 'stream-json', '--input-format', 'stream-json',
                             '--verbose', '--await-initialize'], stdin=subprocess.PIPE, stdout=stdout, stderr=stderr,
                            env=env, cwd=str(tmp))
    try:
        time.sleep(2)
        try:
            proc.stdin.write(b'{"type":"control_request","request_id":"probe-init","request":{"subtype":"initialize"}}\n')
            proc.stdin.flush()
            time.sleep(4)     # the worker answers the handshake before it will take a turn
            message = {'type': 'user', 'message': {'role': 'user', 'content': 'Reply with the single word OK.'}}
            proc.stdin.write(json.dumps(message).encode() + b'\n')
            proc.stdin.flush()
        except OSError:
            pass
        deadline = time.time() + 30
        while time.time() < deadline and proc.poll() is None and sum(1 for n in notes if n[0] == 'request') < 4:
            time.sleep(0.5)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)

text = ((out / 'stdout').read_bytes() + (out / 'stderr').read_bytes()).decode('utf-8', 'replace').lower()
model_calls = [n for n in notes if n[0] == 'request' and str(n[2]).split('?')[0] == '/v1/messages']
report = {
    'mode': mode,
    'worker_exit': proc.returncode,
    'model_calls_through_proxy': len(model_calls),
    'statuses': sorted({str(n[4]) for n in model_calls}),
    'refusals_reached_the_worker': text.count('authentication'),
    'other_paths': sorted({'%s %s' % (n[1], '/' + '/'.join(str(n[2]).split('?')[0].split('/')[1:3]))
                           for n in notes if n[0] == 'request' and str(n[2]).split('?')[0] != '/v1/messages'}),
    'other_hosts_tunnelled': sorted({str(n[2]) for n in notes if n[0] == 'tunnel'}),
    'certificate_errors': text.count('unable_to_verify') + text.count('self signed'),
}
(out / 'report.json').write_text(json.dumps(report, indent=1) + '\n')
print(json.dumps(report))
