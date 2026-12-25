import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

import board


def snapshot():
    return dict(schema="fm-bearings.v1", generated="2026-11-30T10:00:00Z",
                decisions_open=[], in_flight=[], landed=[], gates=[])


class FleetOverview(unittest.TestCase):
    def test_order_evidence_and_untrusted_text(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            task = data / "tools-fix"
            task.mkdir()
            (task / "report.md").write_text("Tests passed. Commit aabbcc. http://localhost:8080/demo\n<script>bad</script>")
            view = dict(snapshot(), decisions_open=[dict(id="a", question="Which platform?")],
                        in_flight=[dict(id="b", state="working", name="Check macOS"),
                                   dict(id="tools-fix", state="done", name="Tools fix")])
            page = board.render(view, data, "Watching First Mate")
            self.assertLess(page.index("Which platform?"), page.index("Tools fix"))
            self.assertLess(page.index("Tools fix"), page.index("Check macOS"))
            self.assertIn("Commit aabbcc", page)
            self.assertIn('href="http://localhost:8080/demo"', page)
            self.assertIn("&lt;script&gt;bad", page)
            self.assertNotIn("<script>bad", page)
            (task / "report.md").unlink()
            (task / "report.md").symlink_to(Path(__file__))
            self.assertEqual(board.read_report(data, "tools-fix"), "")
            self.assertEqual(board.read_report(data, "../other"), "")

    def test_session_tail_is_literal_and_refreshes_in_explore_mode(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            data = home / "data"
            log = data / "demo" / "session.log"
            log.parent.mkdir(parents=True)
            view = dict(snapshot(), landed=[dict(id="demo", what="Ready")])
            before = board.change_token(home)
            log.write_text("old session" + " " * 16384 + "<script>closed & done</script>")
            self.assertNotEqual(before, board.change_token(home))
            page = board.render(view, data, "Snapshot")
            self.assertIn('<html lang="en" data-lavish-annotate="off">', page)
            self.assertIn("<details><summary>Session log</summary><pre>", page)
            self.assertIn("&lt;script&gt;closed &amp; done&lt;/script&gt;", page)
            self.assertNotIn("old session", page)
            log.unlink()
            log.symlink_to(Path(__file__))
            self.assertNotIn("Session log", board.render(view, data, "Snapshot"))

    def test_worker_signoff_overrides_unverified_tui_until_new_activity(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / "state").mkdir()
            report = home / "data" / "smoke" / "report.md"
            report.parent.mkdir(parents=True)
            report.write_text("Confirmed inside the worker shell.")
            status = home / "state" / "smoke.status"
            status.write_text("done [at=123]: Completed the task.\n")
            view = dict(snapshot(), in_flight=[dict(id="smoke", state="unknown", doing="codex-unverified")])
            page = board.render(view, home / "data", "Snapshot")
            self.assertLess(page.index("Completed the task."), page.index("In progress"))
            with status.open("a") as f:
                f.write("working [at=124]: Checking a correction.\n")
            page = board.render(view, home / "data", "Snapshot")
            self.assertLess(page.index("In progress"), page.index("codex-unverified"))

    def test_watch_refresh_and_transfer(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / "bin").mkdir()
            (home / "data").mkdir()
            query = home / "bin/fm-bearings-snapshot.sh"
            query.write_text('#!/bin/sh\ncat "$FM_HOME/data/backlog.md"\n')
            query.chmod(0o755)
            lavish = home / "bin/lavish-axi"
            lavish.write_text('#!/bin/sh\n[ "$LAVISH_AXI_HOST" = 127.0.0.1 ] || exit 1\n'
                              'echo "  url: http://127.0.0.1:4388/session/fixture"\n')
            lavish.chmod(0o755)
            env = dict(os.environ, FM_HOME=str(home), FM_ROOT_OVERRIDE=str(home),
                       PATH=str(home / "bin") + os.pathsep + os.environ["PATH"])
            backlog = home / "data/backlog.md"
            data = snapshot()
            backlog.write_text(json.dumps(data))
            page = home / ".lavish/ai-kit-overview/index.html"
            command = [sys.executable, board.__file__, "watch"]
            workers = []

            def await_text(needle):
                deadline = time.monotonic() + 9
                while time.monotonic() < deadline:
                    if page.exists() and needle in page.read_text():
                        return
                    time.sleep(.1)
                self.fail("missing board text: " + needle)

            try:
                for _ in range(2):
                    workers.append(subprocess.Popen(command, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
                    await_text("Watching First Mate")
                data["decisions_open"] = [dict(id="l", question="Which release?")]
                backlog.write_text(json.dumps(data))
                await_text("Which release?")
                # Whichever companion owns the lock, its replacement must see the update.
                workers[0].terminate()
                workers[0].wait(6)
                data["decisions_open"] = []
                data["landed"] = [dict(id="l", what="Release completed")]
                backlog.write_text(json.dumps(data))
                await_text("Release completed")
                backlog.write_text("invalid")
                await_text("Refresh failed")
                self.assertIn("Release completed", page.read_text())
            finally:
                for worker in workers:
                    if worker.poll() is None:
                        worker.terminate()
                    worker.wait(6)
            self.assertIn("Automatic refresh is paused", page.read_text())


if __name__ == "__main__":
    unittest.main()
