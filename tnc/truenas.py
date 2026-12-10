"""Minimal TrueNAS API client: JSON-RPC 2.0 over a websocket, standard library only.

TrueNAS (25.04 and later) serves its API at /api/current. We log in with an API key
and call one method. Used to restart a game server app after a new build appears.
"""
import base64
import json
import os
import socket
import ssl
import struct
import urllib.parse

TIMEOUT = 20


class TrueNASError(RuntimeError):
    pass


def settings(cfg):
    """URL, API key and TLS choice from the config, with environment variables taking priority."""
    t = (cfg or {}).get("truenas") or {}
    return {"url": (os.environ.get("TRUENAS_URL") or t.get("url") or "").strip(),
            "api_key": (os.environ.get("TRUENAS_API_KEY") or t.get("api_key") or "").strip(),
            "verify_tls": bool(t.get("verify_tls", False))}


def configured(cfg):
    s = settings(cfg)
    return bool(s["url"] and s["api_key"])


class WebSocket:
    def __init__(self, url, verify_tls=False, timeout=TIMEOUT):
        u = urllib.parse.urlsplit(url)
        if u.scheme in ("http", "ws"):
            secure, port = False, u.port or 80
        elif u.scheme in ("https", "wss"):
            secure, port = True, u.port or 443
        else:
            raise TrueNASError("TrueNAS address must start with http:// or https://")
        if not u.hostname:
            raise TrueNASError("TrueNAS address has no host name")
        path = u.path if u.path not in ("", "/") else "/api/current"
        try:
            sock = socket.create_connection((u.hostname, port), timeout=timeout)
            if secure:
                ctx = ssl.create_default_context()
                if not verify_tls:  # TrueNAS ships with a self-signed certificate
                    ctx.check_hostname = False
                    ctx.verify_mode = ssl.CERT_NONE
                sock = ctx.wrap_socket(sock, server_hostname=u.hostname)
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall(("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (path, u.netloc, key)).encode())
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = sock.recv(1024)
                if not chunk:
                    raise TrueNASError("connection closed during handshake")
                head += chunk
                if len(head) > 16384:
                    raise TrueNASError("unexpected handshake response")
        except (OSError, ssl.SSLError) as e:
            raise TrueNASError("cannot connect to TrueNAS: %s" % e)
        first = head.split(b"\r\n", 1)[0].decode("latin-1")
        if " 101 " not in first:
            raise TrueNASError("TrueNAS did not accept the websocket (%s). Check the address; if HTTP redirects to HTTPS use https://" % first)
        self.sock = sock
        self.buf = head.split(b"\r\n\r\n", 1)[1]

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise TrueNASError("connection closed by TrueNAS")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send_frame(self, opcode, payload):
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def send(self, text):
        self._send_frame(0x1, text.encode("utf-8"))

    def recv(self):
        """Next complete text message."""
        message = b""
        while True:
            b1, b2 = self._read(2)
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            if n > 8 * 1024 * 1024:
                raise TrueNASError("message from TrueNAS too large")
            payload = self._read(n)  # server frames are not masked
            op = b1 & 0x0F
            if op == 0x8:
                raise TrueNASError("TrueNAS closed the connection")
            if op == 0x9:
                self._send_frame(0xA, payload)
                continue
            if op == 0xA:
                continue
            message += payload
            if b1 & 0x80:
                return message.decode("utf-8")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class Client:
    def __init__(self, cfg):
        s = settings(cfg)
        if not (s["url"] and s["api_key"]):
            raise TrueNASError("TrueNAS address and API key are not set")
        self.api_key = s["api_key"]
        self.ws = WebSocket(s["url"], s["verify_tls"])
        self.next_id = 0
        try:
            if self.call("auth.login_with_api_key", [self.api_key]) is not True:
                raise TrueNASError("TrueNAS rejected the API key")
        except TrueNASError as e:
            self.close()
            raise TrueNASError(str(e).replace(self.api_key, "***"))

    def call(self, method, params=None):
        self.next_id += 1
        rid = self.next_id
        try:
            self.ws.send(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or []}))
            while True:
                msg = json.loads(self.ws.recv())
                if msg.get("id") != rid:
                    continue  # notifications and other replies
                if "error" in msg:
                    err = msg["error"] or {}
                    raise TrueNASError("%s failed: %s" % (method, (err.get("data") or {}).get("reason") or err.get("message") or err))
                return msg.get("result")
        except (OSError, ValueError) as e:
            raise TrueNASError("%s failed: %s" % (method, e))

    def close(self):
        self.ws.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def app_state(cfg, app):
    """State of a TrueNAS app ('RUNNING', 'STOPPED', ...). Raises TrueNASError if it cannot be read."""
    with Client(cfg) as c:
        found = c.call("app.query", [[["name", "=", app]]])
    if not found:
        raise TrueNASError("TrueNAS has no app named %r" % app)
    return str(found[0].get("state"))


def restart_app(cfg, app):
    """Redeploy the app, which recreates its container so it downloads the new game build on start."""
    with Client(cfg) as c:
        c.call("app.redeploy", [app])
