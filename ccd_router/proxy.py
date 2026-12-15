"""The local proxy that puts Remote Control and the account router in one session.

The session program refuses Remote Control unless its model-request address is Anthropic's own. So, with routing
on, the launcher leaves that address alone and tells the session to use this proxy (HTTPS_PROXY) and to trust the
proxy's own certificate authority (NODE_EXTRA_CA_CERTS). For api.anthropic.com the proxy answers TLS itself, and
inside that connection:
  - a model request (a path under /v1/messages) is handed to the local router with the router key, so the router
    picks the account exactly as it does when the address is overridden;
  - every other request is passed on to Anthropic as sent, so the session's own sign-in keeps working: Remote
    Control, the session service, artifacts and the rest.
Any other host is tunnelled untouched.

Response bodies are relayed as they arrive, chunk by chunk, so streamed replies are not delayed. Request heads
and headers are examined; bodies are moved as they arrived. Nothing is logged but method, path, where a request
went, the status and the time it took.
"""

import ipaddress, os, re, select, socket, socketserver, ssl, subprocess, time
from pathlib import Path
from urllib.parse import urlsplit, urlparse

HOST = 'api.anthropic.com'
MODEL_PATHS = ('/v1/messages',)
STRIP = (b'connection', b'keep-alive', b'proxy-connection', b'te', b'trailer')    # hop-by-hop headers set anew here
WAIT = 900            # seconds a connection may stay silent; a streamed reply or an open web socket lives longer than one request
LONG = re.compile(r'[A-Za-z0-9_\-]{32,}')


def is_model_request(path):
    return path.split('?', 1)[0].startswith(MODEL_PATHS)


def ensure_certs(folder, host=HOST, renew_within=30):
    """The proxy's certificate authority and a certificate for `host`, made with openssl when missing or soon to
    expire. Returns (authority file, certificate file, key file). Keys are readable by this user only.

    Sessions load the authority once, when they start, and stop trusting the proxy if it is ever replaced. So an
    authority that is still valid is never made anew: only the certificate is renewed, and only near its expiry.
    """
    folder = Path(folder)
    ca, cert, key = folder / 'ca.pem', folder / 'server.pem', folder / 'server.key'

    def openssl(*args):
        result = subprocess.run(['openssl'] + [str(a) for a in args], capture_output=True)
        if result.returncode != 0:
            raise OSError('openssl failed: %s' % result.stderr.decode('utf-8', 'replace')[:200])

    def valid(file):
        """True when the file is a certificate that does not expire within `renew_within` days."""
        return file.is_file() and subprocess.run(['openssl', 'x509', '-checkend', str(renew_within * 86400), '-noout', '-in', str(file)], capture_output=True).returncode == 0

    if valid(ca) and valid(cert) and key.is_file():
        return ca, cert, key
    os.umask(0o077)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not valid(ca):
        openssl('req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', folder / 'ca.key', '-out', ca, '-days', '3650', '-subj', '/CN=Code Router on this computer')
    try:
        kind = 'IP' if ipaddress.ip_address(host) else 'DNS'
    except ValueError:
        kind = 'DNS'
    (folder / 'ext').write_text('subjectAltName=%s:%s\nbasicConstraints=CA:FALSE\n' % (kind, host))
    openssl('req', '-newkey', 'rsa:2048', '-nodes', '-keyout', key, '-out', folder / 'server.csr', '-subj', '/CN=' + host)
    openssl('x509', '-req', '-in', folder / 'server.csr', '-CA', ca, '-CAkey', folder / 'ca.key', '-CAcreateserial', '-out', cert, '-days', '825', '-extfile', folder / 'ext')
    for name in ('ca.key', 'server.key'):
        os.chmod(folder / name, 0o600)
    return ca, cert, key


def fill(sock, buf, done, limit=1 << 22):
    """Read into `buf` until `done(buf)` holds. Returns the buffer (short if the other end closed or the limit was hit)."""
    while not done(buf):
        if len(buf) > limit:
            break
        try:
            data = sock.recv(1 << 16)
        except (OSError, ssl.SSLError):
            break
        if not data:
            break
        buf += data
    return buf


def chunked_end(buf):
    """Where in `buf` a chunked body ends (after its last line), None while it is still incomplete, -1 if unreadable.
    Walks chunk by chunk, so the end marker inside a chunk's data is not mistaken for the end."""
    pos = 0
    while True:
        eol = buf.find(b'\r\n', pos)
        if eol < 0:
            return None
        try:
            size = int(buf[pos:eol].split(b';')[0].strip(), 16)
        except ValueError:
            return -1
        pos = eol + 2
        if size == 0:
            while True:                                  # trailer lines, then an empty line
                eol = buf.find(b'\r\n', pos)
                if eol < 0:
                    return None
                if eol == pos:
                    return pos + 2
                pos = eol + 2
        if len(buf) < pos + size + 2:
            return None
        pos += size + 2


def read_request(tls, buf):
    """One request starting at `buf`: (request line, header fields, headers, body), or None when the other end
    closed first. The body is moved as it arrived, its framing kept."""
    buf = fill(tls, buf, lambda b: b'\r\n\r\n' in b)
    if b'\r\n\r\n' not in buf:
        return None
    head, buf = buf.split(b'\r\n\r\n', 1)
    lines = head.split(b'\r\n')
    fields = [line.partition(b':') for line in lines[1:]]
    headers = {name.strip().lower(): value.strip() for name, _, value in fields}
    if b'chunked' in headers.get(b'transfer-encoding', b'').lower():
        buf = fill(tls, buf, lambda b: chunked_end(b) is not None)
        end = chunked_end(buf)
        if end is None:
            return None
        body, buf = buf[:end], buf[end:]
    elif headers.get(b'content-length'):
        need = int(headers[b'content-length'])
        buf = fill(tls, buf, lambda b: len(b) >= need, limit=max(need, 1 << 22))
        if len(buf) < need:
            return None
        body, buf = buf[:need], buf[need:]
    else:
        body = b''
    return lines[0], fields, headers, body


def read_head(sock):
    """(head bytes without the final blank line, bytes after them) of one message, or None when nothing came."""
    buf = fill(sock, b'', lambda b: b'\r\n\r\n' in b)
    if b'\r\n\r\n' not in buf:
        return None
    return tuple(buf.split(b'\r\n\r\n', 1))


def split_head(head):
    lines = head.split(b'\r\n')
    fields = [(line.partition(b':')) for line in lines[1:]]
    return lines[0], fields, {name.strip().lower(): value.strip() for name, _, value in fields}


def relay_body(source, target, headers, rest):
    """Move one response body from `source` to `target` as it arrives, by its own framing."""
    if b'chunked' in headers.get(b'transfer-encoding', b'').lower():
        buf = rest
        while True:
            end = chunked_end(buf)
            if end is not None:
                target.sendall(buf[:end])
                return True
            eol = buf.find(b'\r\n')
            try:
                size = 0 if eol < 0 else int(buf[:eol].split(b';')[0].strip(), 16)
            except ValueError:
                target.sendall(buf)
                return False
            whole = eol + 2 + size + 2                    # one chunk at a time, so a stream is not held back
            if eol >= 0 and len(buf) >= whole:
                target.sendall(buf[:whole])
                buf = buf[whole:]
                continue
            try:
                data = source.recv(1 << 16)
            except (OSError, ssl.SSLError):
                return False
            if not data:
                if buf:
                    target.sendall(buf)
                return False
            buf += data
    if headers.get(b'content-length'):
        remaining = int(headers[b'content-length'])
        while remaining > 0:
            if not rest:
                try:
                    rest = source.recv(min(1 << 16, remaining))
                except (OSError, ssl.SSLError):
                    return False
                if not rest:
                    return False
            piece, rest = rest[:remaining], rest[remaining:]
            target.sendall(piece)
            remaining -= len(piece)
        return True
    while True:                                          # until the other end closes
        if rest:
            target.sendall(rest)
            rest = b''
        try:
            data = source.recv(1 << 16)
        except (OSError, ssl.SSLError):
            return False
        if not data:
            return True
        target.sendall(data)


def tunnel(left, right):
    """Move bytes both ways until one side closes."""
    left.settimeout(None)
    right.settimeout(None)
    try:
        while True:
            ready, _, _ = select.select([left, right], [], [], WAIT)
            if not ready:
                return
            for source in ready:
                data = source.recv(1 << 16)
                if not data:
                    return
                (right if source is left else left).sendall(data)
    except OSError:
        pass


def open_upstream(host, port, context=None):
    context = context or ssl.create_default_context()
    context.set_alpn_protocols(['http/1.1'])
    sock = socket.create_connection((host, port), timeout=60)
    sock.settimeout(WAIT)
    return context.wrap_socket(sock, server_hostname=host)


def request_bytes(request_line, fields, extra, connection):
    """A request head as received, without hop-by-hop headers, with `connection` and the `extra` headers added."""
    lines = [request_line + b'\r\n']
    lines += [name + sep + value + b'\r\n' for name, sep, value in fields if name.strip().lower() not in STRIP]
    lines.append(b'Connection: ' + connection + b'\r\n')
    lines.extend(b'%s: %s\r\n' % pair for pair in extra)
    return b''.join(lines) + b'\r\n'


class Proxy(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address, certs, router_url, router_key, upstream=(HOST, 443), note=None, upstream_context=None, peek=None):
        """`certs` is what ensure_certs returns; `upstream` is where pass-on requests go (the real api.anthropic.com);
        `upstream_context` is the trust store for that connection (tests stand in for Anthropic with their own)."""
        super().__init__(address, Connection)
        self.upstream, self.router_url, self.router_key, self.note = upstream, router_url, router_key, note
        self.upstream_context, self.ca = upstream_context, str(certs[0])
        self.peek = peek                 # diagnostics only: called with each request head and body before it goes on
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(str(certs[1]), str(certs[2]))
        self.context.set_alpn_protocols(['http/1.1'])

    @property
    def url(self):
        return 'http://%s:%d' % self.server_address[:2]


class Connection(socketserver.BaseRequestHandler):
    def handle(self):
        conn = self.request
        conn.settimeout(WAIT)
        head = read_head(conn)
        if not head:
            return
        parts = head[0].split(b'\r\n', 1)[0].split(b' ')
        if len(parts) < 2 or parts[0] != b'CONNECT':
            self.plain_http(conn, head)
            return
        host, _, port = parts[1].decode('latin-1').rpartition(':')
        if host == HOST:                                   # Anthropic's name is what the session must keep using
            conn.sendall(b'HTTP/1.1 200 Connection established\r\n\r\n')
            self.intercept(conn)
            return
        try:
            remote = socket.create_connection((host, int(port or 443)), timeout=30)
        except OSError:
            conn.sendall(b'HTTP/1.1 502 Could not reach that host\r\nContent-Length: 0\r\n\r\n')
            return
        conn.sendall(b'HTTP/1.1 200 Connection established\r\n\r\n')
        self.server.note and self.server.note(('tunnel', 'CONNECT', host, 'tunnel', 'open', 0))
        tunnel(conn, remote)
        remote.close()

    def plain_http(self, conn, head):
        """An unencrypted request for some other host, sent with its full address: passed on the same way."""
        request = read_request(conn, head[0] + b'\r\n\r\n' + head[1])
        if not request:
            return
        request_line, fields, headers, body = request
        method, _, rest = request_line.partition(b' ')
        target = urlsplit(rest.partition(b' ')[0].decode('latin-1'))
        if target.scheme != 'http' or not target.hostname:
            conn.sendall(b'HTTP/1.1 400 Only unencrypted requests with a full address, or CONNECT\r\nContent-Length: 0\r\n\r\n')
            return
        path = (target.path or '/') + (('?' + target.query) if target.query else '')
        remote = None
        try:
            remote = socket.create_connection((target.hostname, target.port or 80), timeout=30)
            remote.settimeout(WAIT)
            line = method + b' ' + path.encode('latin-1') + b' HTTP/1.1'
            kept = [field for field in fields if field[0].strip().lower() != b'host']
            remote.sendall(request_bytes(line, kept, ((b'Host', target.netloc.encode('latin-1')),), b'close') + body)
            self.answer(conn, remote)
        except (OSError, ValueError):
            pass
        finally:
            if remote is not None:
                remote.close()

    def intercept(self, conn):
        """The session's own TLS connection to api.anthropic.com, answered here: one request, then the connection ends."""
        try:
            tls = self.server.context.wrap_socket(conn, server_side=True)
        except (OSError, ssl.SSLError):
            return
        tls.settimeout(WAIT)
        request = read_request(tls, b'')
        if not request:
            return
        request_line, fields, headers, body = request
        if self.server.peek:
            self.server.peek(request_line, fields, body)
        method, _, rest = request_line.partition(b' ')
        path = rest.partition(b' ')[0]
        route = 'router' if is_model_request(path.decode('latin-1')) else 'anthropic'
        started = time.time()
        try:
            status = self.to_router(tls, request_line, fields, body) if route == 'router' else self.pass_on(tls, request_line, fields, headers, body)
        except (OSError, ssl.SSLError, ValueError) as error:
            status = error.__class__.__name__
        if self.server.note:
            self.server.note(('request', method.decode('latin-1'), LONG.sub('<id>', path.decode('latin-1').split('?', 1)[0]), route, str(status), int((time.time() - started) * 1000)))
        try:
            tls.shutdown(socket.SHUT_RDWR)
        except (OSError, ssl.SSLError):
            pass

    def answer(self, tls, source, head=None):
        """Relay one response: its head as `Connection: close`, then its body as it arrives. Returns the status.
        `head` is the response head when it was read already."""
        if head is None:
            head = read_head(source)
        if not head:
            tls.sendall(b'HTTP/1.1 502 No answer\r\nContent-Length: 0\r\n\r\n')
            return 'no-answer'
        status, fields, headers = split_head(head[0])
        tls.sendall(status + b'\r\n' + b''.join(name + sep + value + b'\r\n' for name, sep, value in fields if name.strip().lower() not in STRIP)
                    + b'Connection: close\r\n\r\n')
        relay_body(source, tls, headers, head[1])
        return status.split(b' ')[1].decode('latin-1') if b' ' in status else status.decode('latin-1')

    def pass_on(self, tls, request_line, fields, headers, body):
        upgrade = b'upgrade' in headers.get(b'connection', b'').lower() or bool(headers.get(b'upgrade'))
        for attempt in (1, 2):
            upstream = None
            try:
                upstream = open_upstream(self.server.upstream[0], self.server.upstream[1], self.server.upstream_context)
                upstream.sendall(request_bytes(request_line, fields, (), b'Upgrade' if upgrade else b'close') + body)
                head = read_head(upstream)
            except (OSError, ssl.SSLError) as error:
                if upstream is not None:
                    upstream.close()
                if attempt == 1 and isinstance(error, ssl.SSLEOFError):
                    time.sleep(0.25)      # the service now and then closes a fresh connection; nothing has reached the session yet
                    continue
                raise
            break
        try:
            if not upgrade:
                return self.answer(tls, upstream, head)
            if not head:
                tls.sendall(b'HTTP/1.1 502 No answer\r\nContent-Length: 0\r\n\r\n')
                return 'no-answer'
            tls.sendall(head[0] + b'\r\n\r\n' + head[1])
            status = head[0].split(b' ')[1:2]
            tunnel(tls, upstream)
            return ('upgrade ' if status == [b'101'] else '') + 'closed'
        finally:
            upstream.close()

    def to_router(self, tls, request_line, fields, body):
        """To the router on its own credential (the router key); the session's own sign-in stays with the session."""
        target = urlparse(self.server.router_url)
        fields = [field for field in fields if field[0].strip().lower() not in (b'authorization', b'x-api-key', b'cookie')]
        sock = socket.create_connection((target.hostname, target.port or 80), timeout=WAIT)
        try:
            sock.sendall(request_bytes(request_line, fields, ((b'X-Code-Router-Key', self.server.router_key.encode('latin-1')),), b'close') + body)
            return self.answer(tls, sock)
        finally:
            sock.close()
