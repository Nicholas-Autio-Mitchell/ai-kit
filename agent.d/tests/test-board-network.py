"""Lifecycle coverage with a disposable fleet, loopback socket and local fixture data."""
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parents[1] / "orchestration"
sys.path.insert(0, str(HERE))
import board_network as network


class NetworkBoard(unittest.TestCase):
    def test_ssh_route_and_ipv6_url(self):
        with patch.dict(os.environ, {"SSH_CONNECTION": "192.0.2.7 4321 2001:db8::8 22"}):
            self.assertEqual(network.outward_address(), "2001:db8::8")
        self.assertEqual(network.url(dict(address="2001:db8::8", port=4389)),
                         "https://[2001:db8::8]:4389/ai-kit/board/")

    def test_persistent_refresh_concurrent_ensure_and_collision_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            for d in ("state", "config", "data", "bin"):
                (home / d).mkdir()
            observer = home / "bin/fm-bearings-snapshot.sh"
            observer.write_text('#!/bin/sh\ncat "$FM_HOME/data/backlog.md"\n')
            observer.chmod(0o755)
            lavish = home / "bin/lavish-axi"
            lavish.write_text('#!/bin/sh\n[ "$LAVISH_AXI_HOST" = 127.0.0.1 ] || exit 1\n'
                              'echo "  url: http://127.0.0.1:4388/session/fixture"\n')
            lavish.chmod(0o755)
            env = dict(os.environ, FM_HOME=tmp, FM_ROOT_OVERRIDE=tmp, PYTHONDONTWRITEBYTECODE="1",
                       PATH=str(home / "bin") + os.pathsep + os.environ["PATH"])
            cmd = [sys.executable, str(HERE / "board_network.py")]

            def call(*args, data=None, success=True):
                proc = subprocess.run([*cmd, *args], input=data or "", capture_output=True, text=True,
                                      env=env, timeout=40)
                if (proc.returncode == 0) != success:
                    log = home / network.LOG
                    self.fail(proc.stderr + (log.read_text(errors="replace")[-4096:] if log.exists() else ""))
                return proc.stdout.strip()

            def observe(text):
                page = home / ".lavish/ai-kit-overview/index.html"
                limit = time.monotonic() + 12
                while time.monotonic() < limit:
                    if page.exists() and text in page.read_text():
                        return
                    time.sleep(.1)
                self.fail("Missing snapshot content: " + text)

            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            snapshot = dict(schema="fm-bearings.v1", generated="2026-11-30T11:00:00Z",
                            decisions_open=[], in_flight=[], landed=[], gates=[])
            backlog = home / "data/backlog.md"
            backlog.write_text(json.dumps(snapshot))
            expected = f"https://127.0.0.1:{port}/ai-kit/board/"
            try:
                self.assertEqual(call("ensure"), "")
                self.assertEqual(call("share", "--address", "127.0.0.1", "--port", str(port), "--pin-stdin",
                                      data=str(100000 + secrets.randbelow(900000)) + "\n"), expected)
                observe("Watching First Mate")
                generation = (home / network.READY).read_text()
                peers = [subprocess.Popen([*cmd, "ensure"], env=env, stdout=subprocess.PIPE, text=True)
                         for _ in range(3)]
                for peer in peers:
                    out, _ = peer.communicate(timeout=10)
                    self.assertEqual((peer.returncode, out.strip()), (0, expected))
                self.assertEqual((home / network.READY).read_text(), generation)
                snapshot["decisions_open"].append(dict(id="decision-1", question="Choose release date"))
                backlog.write_text(json.dumps(snapshot))
                observe("Choose release date")
                with socket.socket() as other:
                    other.bind(("127.0.0.1", 0))
                    other.listen()
                    call("share", "--port", str(other.getsockname()[1]), success=False)
                    self.assertEqual(call("ensure"), expected)
                    self.assertEqual((home / network.READY).read_text(), generation)
            finally:
                call("unshare")
            self.assertEqual(call("ensure"), "")
            self.assertFalse(network.active(home))
            self.assertFalse((home / network.READY).exists())
            self.assertNotIn("Traceback", (home / network.LOG).read_text())


if __name__ == "__main__":
    unittest.main()
