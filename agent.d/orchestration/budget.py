#!/usr/bin/env python3
"""Account for one logical task across its First Mate lanes and correction passes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import fcntl
import json
import math
import os
from pathlib import Path
import re
import signal
import sqlite3
import subprocess
import sys
import time


DEFAULT_SECONDS = 30 * 60
MAX_PASSES = 3
POLL_SECONDS = 2


def identifier(value):
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}", value):
        raise argparse.ArgumentTypeError("expected a First Mate task ID (1–64 characters)")
    return value


def minutes(value):
    n = int(value)
    if not 1 <= n <= 2**31 // 60:
        raise argparse.ArgumentTypeError("minutes must be a positive integer")
    return n


class Budget:
    def __init__(self, home):
        self.home = Path(home).resolve(strict=True)
        self.state = self.home / "state"
        self.state.mkdir(mode=0o700, exist_ok=True)
        self.db = sqlite3.connect(str(self.state / "ai-kit-budgets.sqlite3"), timeout=30,
                                  isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS tasks(
                task TEXT PRIMARY KEY, allowance INTEGER, remaining REAL, updated REAL);
            CREATE TABLE IF NOT EXISTS lanes(
                id TEXT PRIMARY KEY, task TEXT NOT NULL, state TEXT NOT NULL,
                seen INTEGER DEFAULT 0, launcher INTEGER, check_name TEXT, check_until REAL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS checks(
                task TEXT, label TEXT, allowance INTEGER, available REAL, lane TEXT,
                deadline REAL DEFAULT 0, reserved REAL DEFAULT 0, PRIMARY KEY(task,label));
            CREATE TABLE IF NOT EXISTS passes(
                task TEXT, pass_id TEXT, PRIMARY KEY(task, pass_id));
        """)

        with self.transaction():
            columns = {r["name"] for r in self.db.execute("PRAGMA table_info(lanes)")}
            if "status_offset" not in columns:
                self.db.execute("ALTER TABLE lanes ADD COLUMN status_offset INTEGER DEFAULT 0")
            if "close_reason" not in columns:
                self.db.execute("ALTER TABLE lanes ADD COLUMN close_reason TEXT")

    @contextmanager
    def transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.rollback()
            raise
        else:
            self.db.commit()

    def account(self, task, now, *, save=True):
        row = self.db.execute("SELECT * FROM tasks WHERE task=?", (task,)).fetchone()
        if row is None:
            raise ValueError(f"unknown task {task}")
        # All working lanes must be inside a timed check before the common clock pauses.
        waiting = self.db.execute(
            "SELECT MIN(check_until) FROM lanes WHERE task=? AND state='active'", (task,)
        ).fetchone()[0]
        elapsed = 0 if waiting is None else max(0, now - max(row["updated"], waiting))
        left = max(0, row["remaining"] - elapsed)
        if save:
            self.db.execute("UPDATE tasks SET remaining=?, updated=? WHERE task=?",
                            (left, max(now, row["updated"]), task))
        return left

    def create(self, task, now):
        self.db.execute("INSERT OR IGNORE INTO tasks VALUES(?,?,?,?)",
                        (task, DEFAULT_SECONDS, DEFAULT_SECONDS, now))

    def admit(self, task, lane, pass_id, now, *, assignment=False):
        with self.transaction():
            self.create(task, now)
            left = self.account(task, now)
            old = self.db.execute("SELECT * FROM lanes WHERE id=?", (lane,)).fetchone()
            if old and old["task"] != task:
                raise ValueError(f"lane {lane} belongs to {old['task']}")
            if old and old["state"] == "stopping":
                raise ValueError(f"{lane}: waiting for First Mate to confirm worker exit")
            if left <= 0:
                if (old and old["state"] == "active" and old["check_until"] <= now
                        and (self.state / (lane + ".meta")).is_file()):
                    self.db.execute("UPDATE lanes SET state='stopping' WHERE id=?", (lane,))
                else:
                    raise ValueError(f"{task}: time budget exhausted; a longer goal is required")
            elif pass_id:
                self.db.execute("INSERT OR IGNORE INTO passes VALUES(?,?)", (task, pass_id))
                count = self.db.execute("SELECT COUNT(*) FROM passes WHERE task=?", (task,)).fetchone()[0]
                if count > MAX_PASSES:
                    raise ValueError(f"{task}: three correction passes already used")
            if not old:
                self.db.execute("INSERT INTO lanes(id,task,state,launcher) VALUES(?,?,'active',?)",
                                (lane, task, os.getppid()))
            elif old["state"] != "active" and left > 0 and (assignment or old["state"] != "idle"):
                self.db.execute("UPDATE lanes SET state='active', seen=0, launcher=?,close_reason=NULL WHERE id=?",
                                (os.getppid(), lane))
            if assignment and left > 0:
                if old and old["check_name"] and old["check_until"] > now:
                    raise ValueError(f"{lane}: its current verification is still running")
                path = self.state / (lane + ".status")
                size = path.stat().st_size if path.is_file() else 0
                self.db.execute("UPDATE lanes SET status_offset=? WHERE id=?", (size, lane))
        if left <= 0:
            raise ValueError(f"{task}: time budget exhausted; a longer goal is required")

    def goal(self, task, total, now):
        with self.transaction():
            self.create(task, now)
            left = self.account(task, now)
            old = self.db.execute("SELECT allowance FROM tasks WHERE task=?", (task,)).fetchone()[0]
            spent = old - left
            if total < spent:
                raise ValueError(f"{task}: already used {math.ceil(spent)} seconds")
            self.db.execute("UPDATE tasks SET remaining=?, allowance=? WHERE task=?",
                            (total - spent, total, task))

    def cancel(self, task, lane, now):
        with self.transaction():
            self.account(task, now)
            if not (self.state / (lane + ".meta")).exists():
                self.db.execute("""UPDATE lanes SET state='inactive', check_name=NULL, check_until=0
                                   WHERE id=? AND task=?""", (lane, task))

    def allow_check(self, task, label, seconds, now):
        with self.transaction():
            self.create(task, now)
            row = self.db.execute("SELECT allowance,available FROM checks WHERE task=? AND label=?",
                                  (task, label)).fetchone()
            if row is None:
                self.db.execute("INSERT INTO checks(task,label,allowance,available) VALUES(?,?,?,?)",
                                (task, label, seconds, seconds))
                return
            available = seconds - (row["allowance"] - row["available"])
            if available < 0:
                raise ValueError("this check has already spent or reserved more than the requested allowance")
            self.db.execute("UPDATE checks SET allowance=?, available=? WHERE task=? AND label=?",
                            (seconds, available, task, label))

    def open_check(self, task, lane, label, seconds, now):
        with self.transaction():
            if self.account(task, now) <= 0:
                raise ValueError(f"{task}: time budget exhausted")
            active = self.db.execute("SELECT id,check_name,check_until FROM lanes WHERE task=? AND state='active'",
                                     (task,)).fetchall()
            if not lane and len(active) != 1:
                raise ValueError("specify --lane when the original task has several or zero active lanes")
            choice = next((r for r in active if lane is None or r["id"] == lane), None)
            if not choice or (choice["check_name"] and choice["check_until"] + 5 > now):
                raise ValueError("lane is inactive or already running a bounded check")
            lane = choice["id"]
            quota = self.db.execute("SELECT * FROM checks WHERE task=? AND label=?", (task, label)).fetchone()
            if quota is None:
                raise ValueError(f"{task}: the lead must authorize '{label}' with allow-check")
            if quota["lane"] and quota["deadline"] + 5 > now:
                raise ValueError(f"{task}: '{label}' already runs in lane {quota['lane']}")
            grant = min(seconds, int(quota["available"]))
            if grant < 1:
                raise ValueError(f"{task}: '{label}' has exhausted its allowance")
            until = now + grant
            # Reserve before spawning. A crashed runner forfeits its reservation; other
            # lanes cannot reuse those seconds, even after the lease itself expires.
            self.db.execute("""UPDATE checks SET available=available-?,reserved=?,deadline=?,lane=?
                               WHERE task=? AND label=?""", (grant, grant, until, lane, task, label))
            self.db.execute("UPDATE lanes SET check_name=?,check_until=? WHERE id=?", (label, until, lane))
            return lane, grant, until

    def close_check(self, task, lane, label, until, elapsed, now):
        with self.transaction():
            self.account(task, now)
            self.db.execute("""UPDATE checks SET available=available+max(0,reserved-?),reserved=0,deadline=0,lane=NULL
                               WHERE task=? AND label=? AND deadline=? AND lane=?""", (elapsed, task, label, until, lane))
            self.db.execute("UPDATE lanes SET check_name=NULL, check_until=0 WHERE id=? AND check_until=?",
                            (lane, until))

    def status(self, task=None):
        result = []
        with self.transaction():
            names = [task] if task else [r[0] for r in self.db.execute("SELECT task FROM tasks ORDER BY task")]
            for name in names:
                left = self.account(name, time.time(), save=False)
                allowance = self.db.execute("SELECT allowance FROM tasks WHERE task=?", (name,)).fetchone()[0]
                passes = self.db.execute("SELECT COUNT(*) FROM passes WHERE task=?", (name,)).fetchone()[0]
                lanes = self.db.execute("SELECT id,state,check_name,check_until FROM lanes WHERE task=? ORDER BY id",
                                        (name,))
                checks = self.db.execute("""SELECT label, allowance AS total_seconds,
                                         cast(available AS INTEGER) AS unreserved_seconds, lane, deadline
                                         FROM checks WHERE task=? ORDER BY label""", (name,))
                result.append(dict(task=name, minutes=allowance // 60, remaining_seconds=math.ceil(left),
                                   correction_passes=passes, lanes=[dict(r) for r in lanes],
                                   checks=[dict(r) for r in checks]))
        return result

    def handoff_time(self, lane):
        # First Mate keeps the append-only status file across role changes. A previous
        # role's completion must never stop the next assignment's clock.
        name = lane["id"]
        path = self.state / (name + ".status")
        try:
            with path.open("rb") as stream:
                stat = os.fstat(stream.fileno())
                offset = lane["status_offset"]
                stream.seek(offset if offset <= stat.st_size else 0)
                records = stream.read().decode("utf-8", "replace")
        except FileNotFoundError:
            return None
        verbs = re.findall(r"^(done|failed|blocked|needs-decision|working|paused|resolved)(?= \[|:)",
                           records, re.MULTILINE)
        if not verbs or verbs[-1] not in ("done", "failed", "blocked", "needs-decision"):
            return None
        # The current assignment's completion receipt AND a later native end-of-turn
        # notification identify a parked turn, including Codex with hooks disabled.
        ended = self.state / (name + ".turn-ended")
        try:
            stamp = ended.stat()
            if stamp.st_mtime_ns >= stat.st_mtime_ns:
                return stamp.st_mtime, verbs[-1]
        except FileNotFoundError:
            pass
        # Cursor uses its bound conversation transcript. First Mate owns the reader
        # and the generation checks for other providers. Unknown still consumes time.
        cmd = '. "$1/bin/fm-backend.sh" && . "$1/bin/fm-busy-lib.sh" && fm_busy_classify_meta "$2/$3.meta" "$3" "$2"'
        try:
            verdict = subprocess.run(["bash", "-c", cmd, "ai-kit", str(self.home), str(self.state), name],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if verdict.returncode == 0 and verdict.stdout.startswith(b"idle "):
            return stat.st_mtime, verbs[-1]
        return None

    def settle(self, task=None):
        query = "SELECT * FROM lanes WHERE state='active'"
        lanes = self.db.execute(query + (" AND task=?" if task else ""), (task,) if task else ()).fetchall()
        events = []
        for lane in lanes:
            handoff = self.handoff_time(lane)
            if handoff is not None:
                events.append((*handoff, lane["task"], lane["id"], lane["status_offset"]))
        # Do native probes outside the write transaction; honor only the same assignment.
        with self.transaction():
            for stamp, verb, root, name, offset in sorted(events):
                row = self.db.execute("SELECT state,status_offset FROM lanes WHERE id=?", (name,)).fetchone()
                if row and row["state"] == "active" and row["status_offset"] == offset:
                    self.account(root, stamp)
                    reason = verb if verb in ("done", "failed") else None
                    self.db.execute("""UPDATE lanes SET state='idle',check_name=NULL,check_until=0,
                                       close_reason=? WHERE id=?""", (reason, name))

    def tick(self, now):
        self.settle()
        stops = []
        with self.transaction():
            tasks = self.db.execute("SELECT DISTINCT task FROM lanes WHERE state IN ('active','stopping')").fetchall()
            for (task,) in tasks:
                left = self.account(task, now)
                lanes = self.db.execute(
                    "SELECT * FROM lanes WHERE task=? AND state IN ('active','stopping')", (task,)
                ).fetchall()
                for lane in lanes:
                    name = lane["id"]
                    present = (self.state / (name + ".meta")).is_file()
                    if present and not lane["seen"]:
                        self.db.execute("UPDATE lanes SET seen=1 WHERE id=?", (name,))
                    abandoned = False
                    if not present and not lane["seen"] and lane["launcher"]:
                        try:
                            os.kill(lane["launcher"], 0)
                        except ProcessLookupError:
                            abandoned = True
                    if not present and (lane["seen"] or abandoned):
                        self.db.execute("UPDATE lanes SET state='inactive',check_name=NULL,check_until=0 WHERE id=?",
                                        (name,))
                    elif present and (lane["state"] == "stopping" or
                                      (left <= 0 and not (lane["check_name"] and lane["check_until"] > now))):
                        self.db.execute("UPDATE lanes SET state='stopping',check_name=NULL,check_until=0 WHERE id=?",
                                        (name,))
                        stops.append((task, name))
                    elif lane["check_name"] and lane["check_until"] + 5 < now:
                        self.db.execute("UPDATE lanes SET check_name=NULL,check_until=0 WHERE id=?", (name,))
        return stops

    def stop(self, lane):
        # First Mate validates the endpoint and confirms the agent has gone.
        try:
            result = subprocess.run([str(self.home / "bin/fm-control.sh"), lane, "exit"], cwd=self.home,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, timeout=90)
            return result.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def confirm_stop(self, task, lane, confirmed):
        path = self.state / (lane + ".status")
        with self.transaction():
            row = self.db.execute("SELECT state FROM lanes WHERE id=?", (lane,)).fetchone()
            if row is None or row["state"] != "stopping":
                return
            if not confirmed:
                self.note(path, task, "time expired; First Mate could not yet confirm worker exit")
                return
            # Preserve the completion receipt of a finished worker parked in its pane.
            last = path.read_text(errors="replace").splitlines() if path.is_file() else []
            if not last or not re.match(r"^(done|failed)(?: \[|:)", last[-1]):
                self.note(path, task, "time budget exhausted; worker stopped, worktree preserved")
            self.db.execute("UPDATE lanes SET state='stopped',close_reason='timeout' WHERE id=?", (lane,))

    def close_worker(self, lane, reason, offset):
        env = dict(os.environ, FM_HOME=str(self.home), AI_KIT_CLOSE_OFFSET=str(offset))
        env.pop("FM_TASK_ID", None)
        try:
            subprocess.run([sys.executable, str(Path(__file__).with_name("worker.py")),
                            "close", lane, "--reason", reason], cwd=self.home, env=env,
                           stdin=subprocess.DEVNULL, check=True, timeout=130)
        except (OSError, subprocess.SubprocessError) as error:
            print(f"AI Kit: could not close {lane}: {error}", file=sys.stderr, flush=True)

    def close_pending(self, lane, reason, offset):
        return self.db.execute("SELECT 1 FROM lanes WHERE id=? AND close_reason=? AND status_offset=?",
                               (lane, reason, offset)).fetchone() is not None

    def manual_close(self, lane):
        with self.transaction():
            row = self.db.execute("SELECT task FROM lanes WHERE id=? AND state='active'", (lane,)).fetchone()
            if row:
                self.account(row["task"], time.time())
                self.db.execute("UPDATE lanes SET state='idle',check_name=NULL,check_until=0 WHERE id=?", (lane,))

    @staticmethod
    def note(path, task, message):
        detail = f"AI Kit task {task}: {message}"
        prior = path.read_text(errors="replace").splitlines() if path.is_file() else []
        if prior and prior[-1].endswith(detail):
            return
        with path.open("a") as f:
            print(f"blocked [at={int(time.time())}]: {detail}", file=f)

    def active(self):
        return self.db.execute("""SELECT 1 FROM lanes WHERE state IN ('active','stopping')
                                  OR close_reason IS NOT NULL LIMIT 1""").fetchone()

    def ensure(self):
        with self.transaction():
            if not self.active():
                return
            with (self.state / ".ai-kit-watch.lock").open("a") as guard:
                try:
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return
                with (self.state / "ai-kit-watch.log").open("a") as log:
                    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "watch", str(guard.fileno())],
                                     cwd=self.home, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                     start_new_session=True, pass_fds=(guard.fileno(),))

    def watch(self, fd):
        pending = {}
        closing = {}
        # A slow CLI exit must never hold up another worker's deadline.
        with ThreadPoolExecutor() as pool:
            while True:
                for key, future in list(pending.items()):
                    if future.done():
                        self.confirm_stop(*key, future.result())
                        del pending[key]
                for key in self.tick(time.time()):
                    if key not in pending:
                        pending[key] = pool.submit(self.stop, key[1])
                for key, future in list(closing.items()):
                    if future.done():
                        future.result()
                        self.db.execute("""UPDATE lanes SET close_reason=NULL
                                           WHERE id=? AND close_reason=? AND status_offset=?""", key)
                        del closing[key]
                for key in self.db.execute("SELECT id,close_reason,status_offset FROM lanes WHERE close_reason IS NOT NULL"):
                    if key not in closing:
                        closing[key] = pool.submit(self.close_worker, *key)
                with self.transaction():
                    if not self.active() and not pending and not closing:
                        # Release before the next admission commits, closing the idle-exit race.
                        os.close(fd)
                        return
                time.sleep(POLL_SECONDS)


def check_label(args):
    if not args.name.strip() or len(args.name) > 160 or not args.name.isprintable():
        raise ValueError("use a nonempty single-line check name (up to 160 characters)")
    return args.kind + ": " + args.name


def run_check(budget, args, command):
    if not command:
        raise ValueError("supply the build or test command after --")
    label = check_label(args)
    caller = os.getenv("FM_TASK_ID")
    if caller and args.lane and args.lane != caller:
        raise ValueError("a worker can only run checks for its own lane")
    now = time.time()
    lane, grant, until = budget.open_check(args.task, caller or args.lane, label, args.minutes * 60, now)
    started = time.monotonic()
    try:
        # GNU timeout also enforces the limit if the invoking worker disconnects.
        remaining = until - time.time()
        if remaining <= 0:
            return 124
        proc = subprocess.Popen(["timeout", "--kill-after=5s", f"{max(0.001, remaining):.3f}s", *command],
                                start_new_session=True)
        try:
            code = proc.wait()
        finally:
            # A build script can exit after backgrounding a child. Its process
            # group belongs to this check and may not outlive the reservation.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        code = code if code >= 0 else 128 - code
        with (budget.state / (lane + ".status")).open("a") as f:
            print(f"note [at={int(time.time())}]: {args.kind} {args.name}: exit {code}; "
                  f"timeout {grant} s; elapsed {time.monotonic() - started:.1f} s", file=f)
        return code
    finally:
        budget.close_check(args.task, lane, label, until, time.monotonic() - started, time.time())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="verb", required=True)
    admit = sub.add_parser("admit", help="share the original task budget with this lane")
    admit.add_argument("task", type=identifier)
    admit.add_argument("lane", type=identifier)
    admit.add_argument("--pass-id", type=identifier)
    admit.add_argument("--assignment", action="store_true", help="begin a new role or steering assignment")
    cancel = sub.add_parser("cancel", help="release an unsuccessful launch with no native task record")
    cancel.add_argument("task", type=identifier)
    cancel.add_argument("lane", type=identifier)
    goal = sub.add_parser("goal", help="set the original task's total agent minutes, retaining time spent")
    goal.add_argument("task", type=identifier)
    goal.add_argument("--minutes", type=minutes, required=True)
    status = sub.add_parser("status", help="show remaining time, correction count and verification waits")
    status.add_argument("task", type=identifier, nargs="?")
    check = sub.add_parser("check", help="run a named build or test with its own timeout")
    allow = sub.add_parser("allow-check", help="set the total time shared by all runs of a named check")
    for action in (check, allow):
        action.add_argument("task", type=identifier)
        action.add_argument("--kind", choices=["build", "test"], required=True)
        action.add_argument("--name", required=True)
        action.add_argument("--minutes", required=True, type=minutes)
    check.add_argument("--lane", type=identifier)
    sub.add_parser("ensure-watch", help="recover deadline monitoring after a restart")
    watch = sub.add_parser("watch", help="internal watchdog process")
    watch.add_argument("fd", type=int)
    argv = sys.argv[1:]
    command = []
    if argv and argv[0] == "check" and "--" in argv:
        i = argv.index("--")
        command, argv = argv[i + 1:], argv[:i]
    args = parser.parse_args(argv)
    os.umask(0o077)
    if not os.getenv("FM_HOME"):
        parser.error("FM_HOME must name the active First Mate home")
    budget = Budget(os.environ["FM_HOME"])
    now = time.time()
    if args.verb == "admit":
        if args.assignment:
            budget.settle(args.task)
        try:
            budget.admit(args.task, args.lane, args.pass_id, now, assignment=args.assignment)
        finally:
            budget.ensure()
    elif args.verb == "cancel":
        budget.cancel(args.task, args.lane, now)
    elif args.verb in ("goal", "allow-check"):
        if os.getenv("FM_TASK_ID"):
            raise ValueError("only the user or lead can authorize time for a task or a named check")
        if args.verb == "allow-check":
            budget.allow_check(args.task, check_label(args), args.minutes * 60, now)
        else:
            budget.settle(args.task)
            budget.goal(args.task, args.minutes * 60, now)
            budget.ensure()
    elif args.verb == "status":
        print(json.dumps(budget.status(args.task), indent=2))
    elif args.verb == "ensure-watch":
        budget.ensure()
    elif args.verb == "check":
        return run_check(budget, args, command)
    elif args.verb == "watch":
        budget.watch(args.fd)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, sqlite3.Error) as error:
        sys.exit("AI Kit budget: " + str(error))
