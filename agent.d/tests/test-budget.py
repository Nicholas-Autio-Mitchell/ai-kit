#!/usr/bin/env python3
"""Focused checks for AI Kit's persistent task deadline and correction accounting."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

helper = Path(__file__).resolve().parents[1] / "orchestration/budget.py"
spec = importlib.util.spec_from_file_location("budget", helper)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class Budgets(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        (self.home / ".git").mkdir()
        (self.home / ".git/ai-kit-fleet").touch()
        self.budget = module.Budget(self.home)
        self.addCleanup(self.budget.db.close)
        self.env = dict(os.environ, FM_HOME=str(self.home))

    def test_restarts_and_three_shared_correction_passes(self):
        b = self.budget
        b.admit("feature", "build", None, 100)
        for n in (1, 2, 3):
            b.admit("feature", "build", str(n), 100 + n)
            b.admit("feature", "review", str(n), 100 + n)
        reopened = module.Budget(self.home)
        self.addCleanup(reopened.db.close)
        with self.assertRaisesRegex(ValueError, "three correction passes"):
            reopened.admit("feature", "fourth", "extra", 105)
        with self.assertRaisesRegex(ValueError, "belongs to"):
            reopened.admit("different", "build", None, 110)
        with reopened.transaction():
            self.assertEqual(reopened.account("feature", 115), 1785)
        with self.assertRaisesRegex(ValueError, "time budget exhausted"):
            reopened.admit("feature", "new-lane", None, 2000)
        reopened.goal("feature", 3600, 2100)
        reopened.goal("feature", 3600, 2100)
        with reopened.transaction():
            self.assertEqual(reopened.account("feature", 2110), 1790)
        with self.assertRaisesRegex(ValueError, "already used"):
            reopened.goal("feature", 30, 2111)
        with self.assertRaisesRegex(ValueError, "three correction passes"):
            reopened.admit("feature", "new-lane", "fourth", 2112)

    def test_pauses_only_during_overlapping_named_checks(self):
        b = self.budget
        b.admit("feature", "worker1", None, 100)
        b.admit("feature", "worker2", None, 100)
        b.allow_check("feature", "build: first", 100, 100)
        b.allow_check("feature", "test: second", 100, 100)
        b.open_check("feature", "worker1", "build: first", 40, 110)
        b.open_check("feature", "worker2", "test: second", 60, 120)
        with b.transaction():
            self.assertEqual(b.account("feature", 170), 1760)  # free wait = 120..150
        b.close_check("feature", "worker1", "build: first", 150, 40, 175)
        b.close_check("feature", "worker2", "test: second", 180, 60, 180)
        with b.transaction():
            self.assertEqual(b.account("feature", 180), 1750)
        b.cancel("feature", "worker1", 180)
        b.cancel("feature", "worker2", 180)
        with b.transaction():
            self.assertEqual(b.account("feature", 1000), 1750)

    def test_check_exit_timeout_and_clock_resume(self):
        b = self.budget
        b.admit("feature", "worker", None, time.time())
        b.allow_check("feature", "test: smoke", 120, time.time())
        args = SimpleNamespace(task="feature", lane=None, kind="test", name="smoke", minutes=1)
        self.assertEqual(module.run_check(b, args, [sys.executable, "-c", "raise SystemExit(13)"]), 13)
        # Fractional allowance here lets the test exercise GNU timeout in one second.
        args.minutes = 1 / 60
        self.assertEqual(module.run_check(b, args, ["sleep", "8"]), 124)
        self.assertIsNone(b.status("feature")[0]["lanes"][0]["check_name"])
        marker = self.home / "unexpected-child"
        self.assertEqual(module.run_check(b, args, ["sh", "-c", '(sleep 0.4; touch "$1") &', "test", str(marker)]), 0)
        time.sleep(0.5)
        self.assertFalse(marker.exists())

    def test_parked_receipt_survives_restart_and_a_new_assignment_resumes(self):
        b = self.budget
        b.admit("feature", "worker", None, 100, assignment=True)
        (b.state / "worker.meta").write_text("harness=codex\n")
        path = b.state / "worker.status"
        end = b.state / "worker.turn-ended"
        path.write_text("blocked [at=109]: awaiting a decision\n")
        os.utime(path, (109, 109))
        end.touch()
        os.utime(end, (108, 108))  # notification predates the handoff
        self.assertEqual(b.tick(110), [])
        self.assertEqual(b.db.execute("SELECT state FROM lanes").fetchone()[0], "active")
        os.utime(end, (111, 111))
        self.assertEqual(b.tick(4000), [])  # watcher recovered after the deadline
        self.assertEqual(b.db.execute("SELECT state FROM lanes").fetchone()[0], "idle")
        b.admit("feature", "worker", None, 4500)  # a launch receipt does not restart a parked worker
        with b.transaction():
            self.assertEqual(b.account("feature", 4700), 1789)
        b.admit("feature", "worker", "fix", 5000, assignment=True)
        self.assertEqual(b.tick(5010), [])
        self.assertEqual(b.db.execute("SELECT state FROM lanes").fetchone()[0], "active")
        with b.transaction():
            self.assertEqual(b.account("feature", 5010), 1779)

    def test_worker_cannot_extend_budget_or_borrow_a_lane(self):
        env = dict(self.env, FM_TASK_ID="worker")
        b = self.budget
        b.admit("original", "worker", None, time.time())
        b.admit("unrelated", "other", None, time.time())
        def invoke(*args):
            return subprocess.run([sys.executable, str(helper), *args], env=env, capture_output=True)
        self.assertNotEqual(invoke("goal", "original", "--minutes", "90").returncode, 0)
        opts = ["--kind", "test", "--name", "smoke", "--minutes", "1"]
        self.assertNotEqual(invoke("check", "original", *opts, "--lane", "other", "--", "true").returncode, 0)
        self.assertNotEqual(invoke("check", "unrelated", *opts, "--", "true").returncode, 0)
        self.assertNotEqual(invoke("check", "original", *opts, "--", "true").returncode, 0)
        self.assertNotEqual(invoke("allow-check", "original", *opts).returncode, 0)
        b.allow_check("original", "test: smoke", 60, time.time())
        self.assertEqual(invoke("check", "original", *opts, "--", "true").returncode, 0)
        self.assertIn("test smoke: exit 0", (b.state / "worker.status").read_text())

    def test_named_allowance_concurrency_retries_crash_and_explicit_extension(self):
        b = self.budget
        for lane in ("writer", "reviewer"):
            b.admit("feature", lane, None, 100)
        label = "test: integration"
        b.allow_check("feature", label, 90, 100)
        self.assertEqual(b.open_check("feature", "writer", label, 60, 100), ("writer", 60, 160))
        other = module.Budget(self.home)
        self.addCleanup(other.db.close)
        with self.assertRaisesRegex(ValueError, "already runs"):
            other.open_check("feature", "reviewer", label, 90, 102)
        b.close_check("feature", "writer", label, 160, 22, 122)
        self.assertEqual(other.open_check("feature", "reviewer", label, 90, 123), ("reviewer", 68, 191))
        # A crashed verifier never refunded its reservation. Idempotent authorization
        # cannot reset the budget; raising the total adds only the new seconds.
        b.allow_check("feature", label, 90, 200)
        with self.assertRaisesRegex(ValueError, "exhausted"):
            b.open_check("feature", "writer", label, 60, 200)
        b.allow_check("feature", label, 120, 201)
        self.assertEqual(b.open_check("feature", "writer", label, 60, 201), ("writer", 30, 231))
        other.close_check("feature", "reviewer", label, 191, 0, 201)  # stale callback
        row = b.db.execute("SELECT lane,available FROM checks").fetchone()
        self.assertEqual((row["lane"], row["available"]), ("writer", 0))

    def test_approved_test_can_finish_when_a_parallel_lane_uses_the_agent_budget(self):
        b = self.budget
        for lane in ("builder", "coder"):
            b.admit("task", lane, None, 100)
            (b.state / (lane + ".meta")).write_text("kind=ship\n")
        b.goal("task", 10, 100)
        b.allow_check("task", "build: slow", 60, 100)
        b.open_check("task", "builder", "build: slow", 60, 100)
        self.assertEqual(b.tick(111), [("task", "coder")])
        b.confirm_stop("task", "coder", True)
        b.close_check("task", "builder", "build: slow", 160, 39, 139)
        self.assertEqual(b.tick(140), [("task", "builder")])

    def test_watch_closes_only_terminal_handoffs_and_waits_for_logs(self):
        b = self.budget
        tools = self.home / "bin"
        tools.mkdir()
        control = tools / "fm-control.sh"
        control.write_text('#!/bin/sh\n[ "$2" = exit ] && touch "$1.exited"\n')
        control.chmod(0o700)
        tmux = tools / "tmux"
        tmux.write_text('#!/bin/sh\ncase "$1" in\n'
                        'list-windows) printf "fm-done\\nfm-failed\\nfm-blocked\\nfm-needs-decision\\n" ;;\n'
                        'kill-window) test -f "${3#=test:=fm-}.exited" && echo "$3" >> killed ;;\n'
                        '*) exit 1 ;;\nesac\n')
        tmux.chmod(0o700)
        for verb in ("done", "failed", "blocked", "needs-decision"):
            b.admit("feature", verb, None, time.time(), assignment=True)
            (b.state / (verb + ".meta")).write_text(f"kind=ship\nwindow=test:fm-{verb}\n")
            (b.state / (verb + ".status")).write_text(verb + ": handoff\n")
            (b.state / (verb + ".turn-ended")).touch()
        with patch.object(module, "POLL_SECONDS", 0.02), patch.dict(os.environ, PATH=str(tools) + os.pathsep + os.environ["PATH"]):
            b.watch(os.open(os.devnull, os.O_RDONLY))
        self.assertCountEqual((self.home / "killed").read_text().splitlines(), ["=test:=fm-done", "=test:=fm-failed"])
        for lane in b.status("feature")[0]["lanes"]:
            self.assertEqual(lane["state"], "idle")
            log = self.home / "data" / lane["id"] / "session.log"
            if lane["id"] in ("done", "failed"):
                self.assertIn("reason=" + lane["id"], log.read_text())
            else:
                self.assertFalse(log.exists())

    def test_detached_watch_stops_worker_and_retries_unconfirmed_exit(self):
        b = self.budget
        (self.home / "bin").mkdir()
        control = self.home / "bin/fm-control.sh"
        control.write_text('#!/bin/sh\n[ "$1 $2" = "worker exit" ] || exit 1\n'
                           'if [ ! -f first-attempt ]; then touch first-attempt; exit 1; fi\n'
                           'touch confirmed\n')
        control.chmod(0o700)
        (b.state / "worker.meta").write_text("kind=ship\n")
        b.admit("feature", "worker", None, time.time() - 1900)
        for _ in range(2):
            subprocess.run([sys.executable, str(helper), "ensure-watch"], env=self.env, check=True)
        end = time.monotonic() + 20
        while time.monotonic() < end:
            if not b.active():
                break
            time.sleep(0.1)
        self.assertEqual(b.status("feature")[0]["lanes"][0]["state"], "stopped")
        self.assertTrue((self.home / "confirmed").is_file())
        self.assertIn("worker stopped", (b.state / "worker.status").read_text())
        self.assertTrue((b.state / "worker.meta").exists())
        self.assertIn("reason=timeout", (self.home / "data/worker/session.log").read_text())


if __name__ == "__main__":
    unittest.main()
