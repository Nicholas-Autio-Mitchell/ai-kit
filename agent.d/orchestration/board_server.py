"""Serve the fleet overview on a PIN-protected HTTP or HTTPS endpoint."""
import argparse
import base64
from collections import deque
import fcntl
import getpass
import hashlib
import hmac
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
from socketserver import TCPServer
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import parse_qs

from board import write_atomic


ROUTE = "/ai-kit/board/"
SESSION_SECONDS = 3600
GUESS_WINDOW = 900
MAX_FAILURES = 5
PIN_FORMAT = re.compile(r"[0-9]{4,32}")
LOGIN = b"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>AI Kit board sign-in</title>
<style>body{font:1.1rem system-ui;color:#192e34;background:#f8f6f0;max-width:28rem;margin:12vh auto;padding:1rem}
label,input,button{display:block}input,button{font:inherit;padding:.45rem;margin:.5rem 0 1rem}</style>
<main><h1>Fleet overview</h1><form method="post" action="/ai-kit/board/">
<label for="pin">Board PIN</label><input id="pin" name="pin" type="password" inputmode="numeric"
autocomplete="current-password" minlength="4" maxlength="32" required><button>Sign in</button>
</form></main></html>"""
# Only the bundled stale-snapshot indicator needs script execution.
BOARD_SCRIPT = re.search(rb"<script>(.*?)</script>", Path(__file__).with_name("board.html").read_bytes(), re.S)[1]
SCRIPT_HASH = base64.b64encode(hashlib.sha256(BOARD_SCRIPT).digest()).decode()


def access_dir(home):
    directory = home / "config/ai-kit-board-access"
    directory.mkdir(mode=0o700, exist_ok=True)
    return directory


def set_pin(home):
    if sys.stdin.isatty():
        pin = getpass.getpass("Board PIN: ")
        if pin != getpass.getpass("Confirm board PIN: "):
            raise ValueError("The PINs differ.")
    else:
        pin = sys.stdin.readline(64).rstrip("\r\n")
    if not PIN_FORMAT.fullmatch(pin):
        raise ValueError("Use a PIN of 4 to 32 digits.")
    directory = access_dir(home)
    salt = secrets.token_bytes(16)
    verifier = hashlib.pbkdf2_hmac("sha256", pin.encode(), salt, 600000)
    write_atomic(directory / "pin", pin)
    write_atomic(directory / "pin.json", json.dumps({"salt": salt.hex(), "verifier": verifier.hex()}))


def read_pin(home):
    try:
        path = home / "config/ai-kit-board-access/pin"
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            pin = stream.read(33).decode("ascii")
        return pin if PIN_FORMAT.fullmatch(pin) and Access(home).matches_pin(pin) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


class Access:
    def __init__(self, home):
        self.path = access_dir(home) / "pin.json"
        self.lock = threading.Lock()
        self.sessions = {}
        self.failures = deque()
        self.revision = None
        self.refresh()

    def refresh(self):
        # Check the small atomic record on every request so rotating a PIN also revokes sessions.
        record = self.path.read_bytes()
        if record != self.revision:
            data = json.loads(record)
            self.salt = bytes.fromhex(data["salt"])
            self.verifier = bytes.fromhex(data["verifier"])
            if len(self.salt) != 16 or len(self.verifier) != 32:
                raise ValueError("Invalid board PIN record.")
            self.sessions.clear()
            self.failures.clear()
            self.revision = record

    def verify_session(self, token):
        with self.lock:
            self.refresh()
            return self.sessions.get(token, 0) > time.monotonic()

    def matches_pin(self, pin):
        return PIN_FORMAT.fullmatch(pin) is not None and hmac.compare_digest(
            self.verifier, hashlib.pbkdf2_hmac("sha256", pin.encode(), self.salt, 600000)
        )

    def login(self, pin):
        with self.lock:
            self.refresh()
            now = time.monotonic()
            while self.failures and self.failures[0] <= now - GUESS_WINDOW:
                self.failures.popleft()
            if len(self.failures) >= MAX_FAILURES:
                return 429, None
            if not self.matches_pin(pin):
                self.failures.append(now)
                return 403, None
            self.sessions = {t: expiry for t, expiry in self.sessions.items() if expiry > now}
            token = secrets.token_urlsafe(32)
            self.sessions[token] = now + SESSION_SECONDS
            return 303, token


def automatic_certificate(directory, address):
    cert = directory / ("tls-" + str(address).replace(":", "_") + ".crt")
    key = directory / "tls.key"
    with (directory / ".tls.lock").open("a") as lock, tempfile.TemporaryDirectory(dir=directory) as tmp:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tmp = Path(tmp)
        if not key.exists():
            subprocess.run(["openssl", "genrsa", "-out", str(tmp / "key"), "2048"],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            (tmp / "key").chmod(0o600)
            os.replace(tmp / "key", key)
        elif cert.is_file() and subprocess.run(
            ["openssl", "x509", "-in", str(cert), "-noout", "-checkend", "86400"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        ).returncode == 0:
            return cert, key
        config = tmp / "request.cnf"
        config.write_text("[req]\nprompt=no\ndistinguished_name=dn\nx509_extensions=server\n"
                          "[dn]\nCN=AI Kit fleet board\n[server]\nbasicConstraints=critical,CA:FALSE\n"
                          "extendedKeyUsage=serverAuth\nkeyUsage=digitalSignature,keyEncipherment\n"
                          "subjectAltName=IP:" + str(address) + "\n")
        subprocess.run(["openssl", "req", "-new", "-x509", "-sha256", "-key", str(key),
                        "-days", "365", "-config", str(config), "-out", str(tmp / "cert")],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        os.replace(tmp / "cert", cert)
    return cert, key


def read_board(home):
    # Reject symlinks at every level of the served subtree. Workers may write reports in this fleet.
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for component in (".lavish", "ai-kit-overview", "index.html"):
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if component != "index.html":
                flags |= os.O_DIRECTORY
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("The fleet overview is unavailable.")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            return stream.read()
    finally:
        os.close(fd)


class Handler(BaseHTTPRequestHandler):
    server_version = "AIKit"
    sys_version = ""

    def log_message(self, *_):
        pass  # Keep URLs, queries and attempts out of operator logs.

    def send_body(self, status, body=b"", **headers):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # Browsers need the board's origin when they POST the PIN form.
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                         f"script-src 'sha256-{SCRIPT_HASH}'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        if self.path == ROUTE.rstrip("/"):
            self.send_body(308, Location=ROUTE)
            return
        if self.path != ROUTE:
            self.send_body(404)
            return
        jar = cookies.SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except cookies.CookieError:
            jar.clear()
        try:
            name = self.server.cookie_name
            authorized = self.server.access.verify_session(jar[name].value if name in jar else "")
            if not authorized:
                self.send_body(401, LOGIN)
                return
            body = read_board(self.server.home)
        except (OSError, KeyError, ValueError):
            self.send_body(503, b"Board unavailable.", **{"Retry-After": "10"})
            return
        self.send_body(200, body.replace(b"</head>", b'<meta http-equiv="refresh" content="15"></head>', 1))

    do_HEAD = do_GET

    def do_POST(self):
        if self.path != ROUTE:
            self.send_body(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 128 or self.headers.get_content_type() != "application/x-www-form-urlencoded":
                raise ValueError
            form = parse_qs(self.rfile.read(size).decode("ascii"), strict_parsing=True, max_num_fields=1)
            pin, = form["pin"]
        except (KeyError, ValueError):
            self.send_body(400)
            return
        if self.headers.get("Origin", self.server.origin) != self.server.origin:
            self.send_body(403, b'<p>Reopen the <a href="/ai-kit/board/">board sign-in page</a> and try again.</p>')
            return
        try:
            code, token = self.server.access.login(pin)
        except (OSError, KeyError, ValueError):
            self.send_body(503)
            return
        if token:
            value = f"{self.server.cookie_name}={token}; Max-Age={SESSION_SECONDS}; Path={ROUTE}; HttpOnly; SameSite=Strict"
            if self.server.tls is not None:
                value += "; Secure"
            self.send_body(303, Location=ROUTE, **{"Set-Cookie": value})
        elif code == 429:
            self.send_body(429, b"Too many attempts. Please try again later.", **{"Retry-After": str(GUESS_WINDOW)})
        else:
            self.send_body(403, LOGIN.replace(b"<form ", b"<p>Incorrect PIN.</p><form ", 1))


class BoardServer(ThreadingHTTPServer):
    def server_bind(self):
        # This direct-IP service has no DNS dependency. HTTPServer would reverse-resolve the bound address.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def finish_request(self, request, client_address):
        # Negotiate TLS in the connection's thread so a stalled handshake cannot block the listener.
        request.settimeout(8)
        try:
            if self.tls is None:
                return super().finish_request(request, client_address)
            with self.tls.wrap_socket(request, server_side=True) as stream:
                super().finish_request(stream, client_address)
        except (OSError, ssl.SSLError):
            pass


def public_origin(scheme, address, port):
    host = f"[{address}]" if ":" in str(address) else str(address)
    if (scheme, port) not in (("http", 80), ("https", 443)):
        host += f":{port}"
    return f"{scheme}://{host}"


def create_server(home, bind, port, address, cert=None, key=None, *, scheme="https"):
    bind, address = ipaddress.ip_address(bind), ipaddress.ip_address(address)
    if (bind.version != address.version or address.is_unspecified or
            any(ip.is_multicast or "%" in str(ip) for ip in (bind, address))):
        raise ValueError("Use a concrete server IP address.")
    if bool(cert) != bool(key):
        raise ValueError("Supply both the TLS certificate and its key.")
    if scheme not in ("http", "https") or (scheme == "http" and cert):
        raise ValueError("TLS certificates require HTTPS.")
    access = Access(home)
    tls = None
    fingerprint = None
    if scheme == "https":
        if not cert:
            cert, key = automatic_certificate(access.path.parent, address)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(cert, key)
        # A supplied PEM may include an intermediate chain. The browser displays the leaf's fingerprint.
        pem = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", Path(cert).read_text(), re.S)[0]
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest().upper()
    class Server(BoardServer):
        address_family = socket.AF_INET6 if bind.version == 6 else socket.AF_INET
    server = Server((str(bind), port), Handler)
    server.home, server.access, server.tls = home, access, tls
    server.fingerprint = fingerprint
    server.cookie_name = "__Secure-ai_kit_board" if tls else "ai_kit_board_http"
    server.origin = public_origin(scheme, address, server.server_port)
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("set-pin")
    serve = actions.add_parser("serve")
    serve.add_argument("--address", required=True)
    serve.add_argument("--port", type=int, default=4389)
    serve.add_argument("--cert")
    serve.add_argument("--key")
    args = parser.parse_args()
    try:
        fleet = Path(os.environ["FM_HOME"]).resolve()
        if args.action == "set-pin":
            set_pin(fleet)
        else:
            with create_server(fleet, args.address, args.port, args.address, args.cert, args.key) as web:
                print(web.origin + ROUTE, flush=True)
                web.serve_forever()
    except (OSError, KeyError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
