"""Publish the private fleet overview on one authenticated HTTPS endpoint."""
import argparse
import contextlib
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import subprocess
import sys
import time

import board
import board_server


HERE = Path(__file__).resolve().parent
CONFIG = "config/ai-kit-board-share.json"
PIN = "config/ai-kit-board-access/pin.json"
LOCK = "state/ai-kit-board-service.lock"
READY = "state/ai-kit-board-service.ready"
LOG = "state/ai-kit-board-service.log"


def ip(value, *, wildcard=False):
    address = ipaddress.ip_address(value)
    if (address.is_unspecified and not wildcard) or address.is_multicast or "%" in str(address) or address.is_link_local:
        raise ValueError("Choose a unicast IP reachable from your browser.")
    return str(address)


def outward_address():
    # An SSH session identifies the server interface this client already reached.
    fields = os.environ.get("SSH_CONNECTION", "").split()
    if len(fields) == 4:
        try:
            address = ip(fields[2])
            if not ipaddress.ip_address(address).is_loopback:
                return address
        except ValueError:
            pass
    # UDP connect selects a kernel route without sending any traffic.
    for family, reference in ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as route:
                route.connect((reference, 9))
                address = ip(route.getsockname()[0])
                if not ipaddress.ip_address(address).is_loopback:
                    return address
        except (ValueError, OSError):
            continue
    raise ValueError("Could not determine the server IP. Use 'ai orchestrate board share --address IP'.")


def url(settings):
    address = settings["address"]
    host = "[" + address + "]" if ":" in address else address
    return f'https://{host}:{settings["port"]}/ai-kit/board/'


def read_settings(home):
    try:
        return json.loads((home / CONFIG).read_text())
    except FileNotFoundError:
        return None


def settings_for(args, previous):
    old = previous or {}
    address = ip(args.address or old.get("address") or outward_address())
    bind = ip(args.bind or (old.get("bind") if not args.address else None) or address, wildcard=True)
    if ipaddress.ip_address(address).version != ipaddress.ip_address(bind).version:
        raise ValueError("Bind and advertised IPs must use the same address family.")
    port = args.port if args.port is not None else old.get("port", 4389)
    if not 1 <= port <= 65535:
        raise ValueError("Choose a port from 1 through 65535.")
    if bool(args.cert) != bool(args.key):
        raise ValueError("Supply both --cert and --key for a custom TLS certificate.")
    cert, key = old.get("cert"), old.get("key")
    if args.cert:
        cert, key = (str(p.expanduser().resolve(strict=True)) for p in (args.cert, args.key))
    return dict(address=address, bind=bind, port=port, cert=cert, key=key)


def active(home):
    with (home / LOCK).open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def fingerprint(home, generation):
    try:
        fields = (home / READY).read_text().split()
    except FileNotFoundError:
        return None
    if len(fields) == 2 and fields[0] == generation and active(home):
        return fields[1]
    return None


def wait_stopped(home, generation=None):
    limit = time.monotonic() + 20
    while active(home):
        if generation:
            digest = fingerprint(home, generation)
            if digest:
                return digest
        if time.monotonic() >= limit:
            raise RuntimeError("Previous board service is still shutting down. Retry shortly.")
        time.sleep(.1)


def ensure(home, settings):
    generation = settings["generation"]
    digest = wait_stopped(home, generation)
    if digest:
        return digest
    (home / READY).unlink(missing_ok=True)
    with (home / LOG).open("ab") as log:
        process = subprocess.Popen([sys.executable, str(HERE / "board_network.py"), "_serve", generation],
                                   cwd=home, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    limit = time.monotonic() + 30
    while time.monotonic() < limit:
        if process.poll() is not None:
            raise RuntimeError(f"Board service failed to start. See {home / LOG}.")
        digest = fingerprint(home, generation)
        if digest:
            return digest
        time.sleep(.05)
    process.terminate()
    try:
        process.wait(timeout=8)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    raise RuntimeError(f"Board service did not become ready. See {home / LOG}.")


def serve(home, generation):
    # The lifetime lock and generation establish ownership without signalling a stored PID.
    with (home / LOCK).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        settings = read_settings(home)
        if not settings or settings["generation"] != generation:
            return
        server = board_server.create_server(home, settings["bind"], settings["port"],
                                            settings["address"], cert=settings["cert"], key=settings["key"])
        stopping = False

        def stop(*_):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        watcher = None
        with contextlib.closing(server):
            try:
                server.timeout = .5
                next_check = next_watch = 0
                while not stopping:
                    now = time.monotonic()
                    if now >= next_check:
                        if read_settings(home) != settings:
                            break
                        next_check = now + .5
                    if now >= next_watch:
                        if watcher is None or watcher.poll() is not None:
                            watcher = subprocess.Popen([sys.executable, str(HERE / "board.py"), "watch"], cwd=home)
                        next_watch = now + 3
                    if not (home / READY).exists():
                        board.write_atomic(home / READY, generation + " " + server.fingerprint + "\n")
                    server.handle_request()
            finally:
                (home / READY).unlink(missing_ok=True)
                if watcher is not None and watcher.poll() is None:
                    watcher.terminate()
                    try:
                        watcher.wait(timeout=8)
                    except subprocess.TimeoutExpired:
                        watcher.kill()
                        watcher.wait()


def save(home, settings):
    if settings is None:
        (home / CONFIG).unlink(missing_ok=True)
    else:
        board.write_atomic(home / CONFIG, json.dumps(settings) + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    share = sub.add_parser("share")
    share.add_argument("--address")
    share.add_argument("--bind")
    share.add_argument("--port", type=int)
    share.add_argument("--cert", type=Path)
    share.add_argument("--key", type=Path)
    pin = sub.add_parser("pin")
    for cmd in (pin, share):
        cmd.add_argument("--pin-stdin", action="store_true", help="read one PIN from piped standard input")
    sub.add_parser("unshare")
    sub.add_parser("ensure")
    sub.add_parser("_serve").add_argument("generation")
    args = parser.parse_args()
    home = Path(os.environ["FM_HOME"]).resolve()
    if args.action == "_serve":
        serve(home, args.generation)
        return
    # Serialization covers reconfiguration, rollback and daemon readiness.
    with (home / "state/ai-kit-board-control.lock").open("a") as control:
        fcntl.flock(control, fcntl.LOCK_EX)
        old = read_settings(home)
        if args.action == "ensure":
            if old:
                ensure(home, old)
                print(url(old))
            return
        if args.action == "unshare":
            save(home, None)
            wait_stopped(home)
            print("Board sharing is off.")
            return
        if args.pin_stdin and sys.stdin.isatty():
            raise ValueError("Pipe one PIN on standard input, or omit --pin-stdin for a hidden prompt.")
        if args.action == "pin":
            board_server.set_pin(home)
            print("Board PIN updated.")
            return
        new = settings_for(args, old)
        if not (home / PIN).exists():
            board_server.set_pin(home)
        elif args.pin_stdin:
            raise ValueError("A PIN is already configured. Use 'board pin --pin-stdin' to rotate it.")
        if old and new == {k: v for k, v in old.items() if k != "generation"}:
            digest = ensure(home, old)
        else:
            new["generation"] = secrets.token_hex(16)
            save(home, new)
            try:
                digest = ensure(home, new)
            except (OSError, RuntimeError, KeyboardInterrupt):
                save(home, old)
                if old:
                    ensure(home, old)
                raise
        print("TLS certificate SHA-256: " + ":".join(digest[i:i + 2] for i in range(0, len(digest), 2)),
              file=sys.stderr)
        print(url(new))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, EOFError, subprocess.SubprocessError) as exc:
        sys.exit(f"ai orchestrate board: {exc}")
