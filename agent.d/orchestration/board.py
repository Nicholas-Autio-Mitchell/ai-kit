#!/usr/bin/env python3
"""Maintain the local fleet overview from First Mate's machine-readable bearings."""
import argparse
import fcntl
import html
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit


TEMPLATE = Path(__file__).with_name("board.html")
REFRESH_SECONDS = 45


def write_atomic(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as f:
        try:
            f.write(value)
            f.close()
            os.replace(f.name, path)
        finally:
            if os.path.exists(f.name):
                os.unlink(f.name)


def read_lane_file(path, task, tail=False):
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]*", task) or path.parent.is_symlink():
        return ""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as f:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return ""
            if tail:
                f.seek(max(0, os.fstat(fd).st_size - 16384))
            raw = f.read(16385)
    except OSError:
        return ""
    return raw[:16384].decode("utf-8", "replace") + ("\n[Excerpt ends here.]" if len(raw) > 16384 else "")


def read_report(data, task):
    return read_lane_file(data / task / "report.md", task)


def render(snapshot, data, status):
    def esc(value):
        return html.escape(str(value or ""))

    def evidence_link(value, label):
        try:
            url = urlsplit(value)
            safe = url.scheme == "https" or (
                url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1"))
            if safe and url.hostname and not url.username and not url.password:
                return '<a href="' + esc(value) + '" target="_blank" rel="noreferrer">' + esc(label) + "</a>"
        except ValueError:
            pass
        return esc(value)

    def row(title, detail, task=None, artifact=None):
        link = " " + evidence_link(artifact, "Artifact") if artifact and artifact != "-" else ""
        report = read_report(data, task) if task else ""
        # Keep worker prose literal. Only web or localhost demo addresses become links.
        parts = re.split(r"""(https?://[^\s<>()"'`]+)""", report)
        report_html = "".join(evidence_link(part, part) if n % 2 else esc(part)
                              for n, part in enumerate(parts))
        receipt = ("<details><summary>Worker handoff</summary><pre>" + report_html + "</pre></details>"
                   if report else "")
        log = read_lane_file(data / task / "session.log", task, tail=True) if task else ""
        if log:
            receipt += "<details><summary>Session log</summary><pre>" + esc(log) + "</pre></details>"
        return "<li><strong>" + esc(title) + "</strong>" + esc(detail) + link + receipt + "</li>"

    sections = []
    if snapshot is not None:
        decisions = [row(d.get("question") or d["summary"], d["id"]) for d in snapshot["decisions_open"]]
        landed = snapshot["landed"]
        landed_ids = {r["id"] for r in landed if r.get("owner", "(main)") == "(main)"}
        results = [row(d["what"], d["id"], d["id"] if d.get("owner", "(main)") == "(main)" else None,
                       d.get("artifact")) for d in landed]
        active = []
        for task in snapshot["in_flight"]:
            task_id = task["id"]
            if task_id in landed_ids:
                continue
            # Bearings can report an unverified TUI after the worker has explicitly signed off.
            state, doing = task["state"], task.get("doing")
            status_lines = read_lane_file(data.parent / "state" / (task_id + ".status"), task_id, tail=True).splitlines()
            done = re.fullmatch(r"done(?: \[at=\d+\])?:\s*(.*)", status_lines[-1]) if status_lines else None
            if done:
                state, doing = "done", done[1]
            detail = " · ".join(str(v) for v in (task.get("repo"), "Worker finished" if state == "done" else state, doing) if v)
            item = row(task.get("name") or task_id, detail, task_id)
            (results if state == "done" else active).append(item)
        # The lead owns the decision on a blocker. Only First Mate's open decisions reach the top.
        for title, items, empty in (
            ("Needs your decision", decisions, "No open decisions."),
            ("Results and demos", results, "No completed work in this snapshot."),
            ("In progress", active, "No active tasks in this snapshot."),
        ):
            body = "<ul>" + "".join(items) + "</ul>" if items else '<p class="empty">' + empty + "</p>"
            sections.append("<section><h2>" + title + "</h2>" + body + "</section>")
        for omission in snapshot.get("omitted", []):
            surface = omission.get("surface", "")
            if "showing" in surface and any(label in surface for label in ("landed", "decision", "in-flight")):
                sections.append("<p><small>" + esc(surface) + "</small></p>")
        for gate in snapshot.get("gates", []):
            if gate.get("id") == "(main-inventory)":
                sections.append('<p data-alert>' + esc(gate.get("title")) + "</p>")
    verified = (" · Last verified <time datetime=" + '"' + esc(snapshot["generated"]) + '">'
                + esc(snapshot["generated"]) + '</time><span id="age"></span>') if snapshot else ""
    freshness = "<p>" + esc(status) + verified + "</p>"
    return TEMPLATE.read_text(encoding="utf-8").replace("<!-- AI_KIT_FRESHNESS -->", freshness).replace(
        "<!-- AI_KIT_ROWS -->", "\n".join(sections))


def observe(root):
    command = [str(root / "bin/fm-bearings-snapshot.sh"), "--json", "--all-in-flight"]
    # Native collection uses shell pipelines; cancel the whole query on timeout or shutdown.
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        raw = process.communicate(timeout=60)[0]
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    if process.returncode:
        raise RuntimeError("First Mate's bearings query failed")
    snapshot = json.loads(raw)
    if snapshot.get("schema") != "fm-bearings.v1":
        raise ValueError("unexpected First Mate snapshot schema")
    return snapshot


def change_token(home):
    entries = []
    for pattern in ("state/*.meta", "state/*.status", "data/backlog.md", "data/*/report.md", "data/*/session.log"):
        for path in home.glob(pattern):
            try:
                info = path.lstat()
                entries.append((str(path), info.st_mtime_ns, info.st_size))
            except FileNotFoundError:
                continue
    return sorted(entries)


def open_board(home, page, explicit):
    port = int(os.environ.get("AI_ORCHESTRATE_BOARD_PORT", "4388"))
    if not 1 <= port <= 65535:
        raise ValueError("AI_ORCHESTRATE_BOARD_PORT must be between 1 and 65535")
    env = dict(os.environ, LAVISH_AXI_STATE_DIR=str(home / "state/ai-kit-lavish"),
               LAVISH_AXI_PORT=str(port), LAVISH_AXI_HOST="127.0.0.1", LAVISH_AXI_LINK_HOST="127.0.0.1",
               LAVISH_AXI_PUBLIC_URL="", LAVISH_AXI_ALLOWED_HOSTS="", LAVISH_AXI_DISCOVER_ALL_INTERFACES="",
               LAVISH_AXI_TELEMETRY="0")
    args = ["lavish-axi", str(page), "--reopen" if explicit else "--no-open"]
    result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=25, check=False)
    if result.returncode:
        raise RuntimeError("Lavish could not open the local board: " + (result.stderr or result.stdout)[:500].strip())
    match = re.search(r'^\s*url:\s*"?(http://(?:127\.0\.0\.1|localhost):[0-9]+/[^"\s]+)', result.stdout, re.M)
    if not match or re.search(r'^\s*status:\s*"?user-ended', result.stdout, re.M):
        raise RuntimeError("Lavish has no open board session; use 'ai orchestrate board' to reopen it")
    return match[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("watch", "open"))
    args = parser.parse_args()
    home = Path(os.environ["FM_HOME"]).resolve()
    root = Path(os.environ.get("FM_ROOT_OVERRIDE", str(home))).resolve()
    state = home / "state"
    # Lavish serves sibling assets; this directory contains only the overview.
    directory = home / ".lavish/ai-kit-overview"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    page = directory / "index.html"
    link = state / "ai-kit-board.url"
    data = home / "data"
    last = None

    def refresh(status):
        nonlocal last
        try:
            snapshot = observe(root)
            content = render(snapshot, data, status)
            last = snapshot
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.TimeoutExpired) as err:
            print("AI Kit board:", err, file=sys.stderr, flush=True)
            if last is None and page.exists() and "<time datetime=" in page.read_text(encoding="utf-8"):
                return  # Keep the previous verified view and its explicit observation time.
            content = render(last, data, "Refresh failed")
        write_atomic(page, content)

    with (state / "ai-kit-board.lock").open("a") as lock:
        if args.action == "open":
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not page.exists():
                    raise RuntimeError("The first snapshot is starting; retry in a moment")
            else:
                refresh("Snapshot · Automatic refresh is paused")
            url = open_board(home, page, explicit=True)
            write_atomic(link, url + "\n")
            print(url, flush=True)
            return
        parent = os.getppid()
        while os.getppid() == parent:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(1)
        else:
            return

        def stop(*_):
            raise KeyboardInterrupt
        signal.signal(signal.SIGTERM, stop)
        try:
            if not page.exists():
                write_atomic(page, render(None, data, "Waiting for the first snapshot"))
            if link.exists():
                link.unlink()
            try:
                url = open_board(home, page, explicit=False)
                write_atomic(link, url + "\n")
                print("Fleet overview:", url, flush=True)
            except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as err:
                print("AI Kit board:", err, file=sys.stderr, flush=True)
            previous = None
            checked = 0
            while os.getppid() == parent:
                token = change_token(home)
                if token != previous or time.monotonic() - checked >= REFRESH_SECONDS:
                    refresh("Watching First Mate")
                    previous, checked = token, time.monotonic()
                time.sleep(3)
        finally:
            if last is not None:
                write_atomic(page, render(last, data, "Automatic refresh is paused"))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as error:
        sys.exit(str(error))
