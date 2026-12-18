"""Tiny HTTP + WebSocket server for the NMOS APIs (stdlib only)."""
import base64
import hashlib
import json
import logging
import re
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

log = logging.getLogger("http")

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class HttpError(Exception):
    def __init__(self, code, message="", debug=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.debug = debug


class Response:
    def __init__(self, body=None, code=200, content_type="application/json", headers=None):
        self.body, self.code, self.content_type, self.headers = body, code, content_type, headers or {}


class WebSocket:
    """Server side of an RFC 6455 connection (text frames out, ping/close handling in)."""

    def __init__(self, sock):
        self.sock = sock
        self.lock = threading.Lock()
        self.closed = False

    def send_text(self, text):
        data = text.encode()
        n = len(data)
        if n < 126:
            hdr = struct.pack("!BB", 0x81, n)
        elif n < 65536:
            hdr = struct.pack("!BBH", 0x81, 126, n)
        else:
            hdr = struct.pack("!BBQ", 0x81, 127, n)
        self._send(hdr + data)

    def _send(self, raw):
        with self.lock:
            if self.closed:
                return
            try:
                self.sock.sendall(raw)
            except OSError:
                self.closed = True

    def _recv_exact(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError
            buf += chunk
        return buf

    def serve_forever(self):
        """Block reading client frames until close."""
        try:
            while not self.closed:
                b1, b2 = self._recv_exact(2)
                op = b1 & 0x0F
                n = b2 & 0x7F
                if n == 126:
                    n = struct.unpack("!H", self._recv_exact(2))[0]
                elif n == 127:
                    n = struct.unpack("!Q", self._recv_exact(8))[0]
                mask = self._recv_exact(4) if b2 & 0x80 else b"\0\0\0\0"
                payload = bytes(c ^ mask[i % 4] for i, c in enumerate(self._recv_exact(n)))
                if op == 0x8:
                    self._send(b"\x88\x00")
                    break
                if op == 0x9:
                    self._send(struct.pack("!BB", 0x8A, len(payload)) + payload)
        except (ConnectionError, OSError):
            pass
        self.closed = True


class Router:
    def __init__(self):
        self.routes = []   # (method, regex, handler)
        self.ws_routes = []

    def add(self, method, pattern, handler):
        rx = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern) + "/?$")
        self.routes.append((method, rx, handler))

    def ws(self, pattern, handler):
        self.ws_routes.append((re.compile("^" + pattern + "/?$"), handler))

    def dispatch(self, method, path):
        allowed = set()
        for m, rx, h in self.routes:
            mt = rx.match(path)
            if mt:
                if m == method or (method == "HEAD" and m == "GET"):
                    return h, mt.groupdict()
                allowed.add(m)
        if allowed:
            raise HttpError(405, "Method not allowed")
        raise HttpError(404, "Not found")


class Handler(BaseHTTPRequestHandler):
    server_version = "ST2110Studio/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    def _cors(self, preflight=False):
        """Reads are open to any origin (NMOS tools expect that). Writes only to this server's own
        pages and trusted origins: a preflight from anywhere else gets no CORS grant, so the
        browser refuses to send the request."""
        policy = getattr(self.server, "policy", None)
        origin = self.headers.get("Origin")
        want = (self.headers.get("Access-Control-Request-Method") or "").upper() if preflight else self.command
        if policy and want in ("POST", "PUT", "PATCH", "DELETE"):
            allow = policy.cors_origin_for_write(origin, self.headers.get("Host"))
            if not allow:
                return
            self.send_header("Access-Control-Allow-Origin", allow)
            self.send_header("Vary", "Origin")
        else:
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, PUT, POST, PATCH, HEAD, OPTIONS, DELETE")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept, Authorization")
        self.send_header("Access-Control-Max-Age", "3600")

    def _allowed(self, path):
        """Apply the access policy; sends the refusal and returns False when denied."""
        policy = getattr(self.server, "policy", None)
        if not policy:
            return True
        from .security import Denied
        try:
            policy.check_listen(self.connection.getsockname()[0])
            policy.check(self.command, path, self.client_address[0], self.headers.get("Host"),
                         self.headers.get("Origin"))
            return True
        except Denied as e:
            log.info("refused %s %s from %s: %s", self.command, path, self.client_address[0], e.message)
            if self.headers.get("Content-Length"):
                try:
                    self.rfile.read(int(self.headers["Content-Length"]))
                except (OSError, ValueError):
                    pass
            self._send(Response({"code": e.code, "error": e.message, "debug": None}, e.code))
            return False

    def _send(self, resp):
        body = resp.body
        if resp.content_type == "application/json" and body is not None and not isinstance(body, (bytes, str)):
            body = json.dumps(body)
        if isinstance(body, str):
            body = body.encode()
        body = body or b""
        self.send_response(resp.code)
        self._cors()
        if resp.code != 204:
            self.send_header("Content-Type", resp.content_type)
        for k, v in resp.headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD" and resp.code != 204:
            self.wfile.write(body)

    def do_OPTIONS(self):
        policy = getattr(self.server, "policy", None)
        if policy:
            from .security import Denied
            try:
                policy.check_listen(self.connection.getsockname()[0])
            except Denied:
                self.close_connection = True
                return
        self.send_response(200)
        self._cors(preflight=True)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _handle(self):
        url = urlparse(self.path)
        path = url.path.rstrip("/") or "/"
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        router = self.server.router
        if not self._allowed(path):
            return
        if self.command == "GET" and self.headers.get("Upgrade", "").lower() == "websocket":
            for rx, h in router.ws_routes:
                if rx.match(path):
                    return self._upgrade(h, query)
            return self._send(Response({"code": 404, "error": "Not found", "debug": None}, 404))
        body = None
        n = int(self.headers.get("Content-Length") or 0)
        if n:
            raw = self.rfile.read(n)
            ctype = self.headers.get("Content-Type", "")
            if "json" in ctype or raw[:1] in (b"{", b"["):
                try:
                    body = json.loads(raw)
                except ValueError:
                    return self._send(Response({"code": 400, "error": "Invalid JSON", "debug": None}, 400))
            else:
                body = raw.decode(errors="replace")
        try:
            h, params = router.dispatch(self.command, path)
            resp = h(body=body, query=query, **params)
            if not isinstance(resp, Response):
                resp = Response(resp)
        except HttpError as e:
            resp = Response({"code": e.code, "error": e.message, "debug": e.debug}, e.code)
        except Exception as e:  # noqa: BLE001
            log.exception("handler error for %s %s", self.command, self.path)
            resp = Response({"code": 500, "error": "Internal error", "debug": str(e)}, 500)
        self._send(resp)

    def _upgrade(self, handler, query):
        key = self.headers.get("Sec-WebSocket-Key", "")
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()
        ws = WebSocket(self.connection)
        try:
            handler(ws, query)
        finally:
            self.close_connection = True

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = _handle


class Server:
    def __init__(self, port, router, policy=None):
        self.router = router
        self.httpd = ThreadingHTTPServer(("0.0.0.0", port), Handler)
        self.httpd.daemon_threads = True
        self.httpd.router = router
        self.httpd.policy = policy       # security.AccessPolicy, or None for no checks
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, name="http", daemon=True)

    def start(self):
        self.thread.start()
        log.info("NMOS HTTP server on port %d", self.port)

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def list_children(items):
    return [i if i.endswith("/") else i + "/" for i in items]
