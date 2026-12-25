"""AI Kit's role-aware entry into First Mate's native, supervised worker lanes."""
import argparse
import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile

from board import read_lane_file
from budget import Budget

HERE = Path(__file__).resolve().parent
ROLE_DIR = HERE.parent / "agents"
ROLES = tuple(sorted(p.stem for p in ROLE_DIR.glob("*.md")))
HARNESS = ("cursor", "codex", "claude")


def fail(message):
    raise ValueError(message)


def slug(value):
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}", value):
        fail("Invalid task or project ID: " + value)
    return value


def write(path, data, mode=0o600):
    if path.exists() and path.read_bytes() == data:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
    os.chmod(tmp.name, mode)
    os.replace(tmp.name, path)


def encoded(value):
    return (json.dumps(value, indent=2, sort_keys=True) + "\n").encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def patch_once(body, anchor, replacement):
    if body.count(anchor) != 1:
        fail("Unsupported First Mate version: expected one native worker integration point for " + anchor[:60])
    return body.replace(anchor, replacement)


def prepare(source, runtime):
    runtime = Path(runtime).resolve()
    source = Path(source).resolve()
    git = runtime / ".git"
    revision = subprocess.check_output(["git", "-C", runtime, "rev-parse", "HEAD"], text=True).strip()
    if not git.is_dir() or (git / "ai-kit-fleet").read_text().strip() != revision:
        fail("Refusing to adapt a checkout outside the AI Kit managed fleet.")
    manifest = git / "ai-kit-worker-adapters.json"
    prior = json.loads(manifest.read_text()) if manifest.exists() else {}
    worker = shlex.quote(str(HERE / "worker.py"))
    env_worker = shlex.quote(str(HERE / "worker-env.sh"))
    updates = {}
    for name in ("spawn", "send", "control", "promote", "git-strip-ai-trailers"):
        path = runtime / "bin" / ("fm-" + name + ".sh")
        original = subprocess.check_output(["git", "-C", source, "show", revision + ":bin/" + path.name])
        current = path.read_bytes()
        body = original.decode()
        guard = {
            "spawn": 'case "${1:-}" in -h|--help) ;; *) [ -n "${AI_KIT_DISPATCH_LANE:-}" ] && [ "${1:-}" = "$AI_KIT_DISPATCH_LANE" ] || { echo "Use ai orchestrate dispatch for budgeted specialist work." >&2; exit 2; } ;; esac',
            "send": 'case "${1:-}" in --help) ;; *) [ -n "${AI_KIT_STEER_LANE:-}" ] && [ "${1:-}" = "$AI_KIT_STEER_LANE" ] || { echo "Use ai orchestrate steer for a budgeted correction." >&2; exit 2; } ;; esac',
            "control": 'if [ "${2:-}" = relaunch ] && [ "${1:-}" != "${AI_KIT_DISPATCH_LANE:-}" ]; then echo "Use ai orchestrate dispatch with --relaunch for this lane." >&2; exit 2; fi',
            "promote": 'case "${1:-}" in -h|--help) ;; *) echo "Create a local-only ship lane through ai orchestrate dispatch for this original task." >&2; exit 2 ;; esac',
        }.get(name)
        if guard:
            body = patch_once(body, "\nset -eu\n", "\nset -eu\n" + guard + "\n")
        if name == "git-strip-ai-trailers":
            point = "  for name in $FM_GIT_CLIENT_HOOKS; do\n"
            body = patch_once(body, point, point + """    if [ "$name" = pre-push ] && [ -z "$guard_src" ]; then
      write_executable "$hooks_dir/pre-push" <<'EOF' || return 1
#!/bin/sh
echo "AI Kit delivery is local-only. Ask the operator to publish this commit." >&2
exit 1
EOF
      continue
    fi
""")
        if name == "spawn":
            # First Mate already provides a scoped hooksPath and chains repo hooks.
            # Keep the local-only pre-push hook even in homes that retain AI trailers.
            point = 'elif [ "$KEEP_AI_TRAILERS" = 0 ]; then\n  "$FM_ROOT/bin/fm-git-strip-ai-trailers.sh" install "$GIT_HOOKS_DIR" "$WT"'
            body = patch_once(body, point, 'else\n  strip_args=()\n  [ "$KEEP_AI_TRAILERS" = 0 ] || strip_args=(--no-strip)\n  "$FM_ROOT/bin/fm-git-strip-ai-trailers.sh" install "${strip_args[@]+"${strip_args[@]}"}" "$GIT_HOOKS_DIR" "$WT"')
            body = patch_once(body, '      cat "$SOURCE_BRIEF" &&', '      cat "$SOURCE_BRIEF" &&\n      FM_HOME="$FM_HOME" python3 ' + worker + ' brief "$ID" &&')
            for anchor in ("false CLAUDE_CODE_SEND_FEEDBACK=0 claude __CLAUDEPERMFLAG__", "codex __MODELFLAG____EFFORTFLAG____CODEXAPPROVALFLAG__ --disable hooks", "__CURSORBIN__ --trust --yolo __MODELFLAG__"):
                replacement = anchor.replace(" claude ", " __AIKITENV__ claude ") if " claude " in anchor else "__AIKITENV__ " + anchor
                if anchor.startswith("__CURSORBIN__"):
                    replacement = replacement.replace("--yolo ", "--yolo --sandbox disabled ")
                body = patch_once(body, anchor, replacement)
            point = 'LAUNCH=${LAUNCH//__WORKTREE__/$sq_worktree}'
            body = patch_once(body, point, point + '\nAI_KIT_ENV="env AGENT_DIRENV=$(shell_quote "${AGENT_DIRENV:-1}") AGENT_NO_GPG_SIGN=$(shell_quote "${AGENT_NO_GPG_SIGN:-1}") bash $(shell_quote ' + env_worker + ') $(shell_quote "$PROJ_ABS") $sq_worktree $(shell_quote "$ID")"\nLAUNCH=${LAUNCH//__AIKITENV__/$AI_KIT_ENV}')
        new = body.encode()
        if current not in (original, new) and digest(current) != prior.get(name):
            fail("Private changes in " + str(path) + ". Reconcile them before refreshing adapters.")
        updates[name] = (path, new)
    for path, data in updates.values():
        write(path, data, path.stat().st_mode & 0o777)
    write(manifest, encoded({k: digest(data) for k, (_, data) in updates.items()}))


def home_dir():
    home = Path(os.environ["FM_HOME"]).resolve()
    if not (home / ".git/ai-kit-fleet").is_file():
        fail("AI Kit workers require a managed fleet home.")
    if Path(os.environ.get("FM_ROOT_OVERRIDE") or home).resolve() != home:
        fail("Managed workers require the same code and fleet home.")
    for key in ("FM_STATE_OVERRIDE", "FM_CONFIG_OVERRIDE", "FM_PROJECTS_OVERRIDE", "FM_DATA_OVERRIDE"):
        if os.environ.get(key):
            fail("Managed fleets use their own directories; unset " + key)
    return home


def budget(*args):
    subprocess.run([sys.executable, str(HERE / "budget.py"), *args], check=True)


def state_path(home, lane):
    return home / "state" / "ai-kit-workers" / (slug(lane) + ".json")


@contextlib.contextmanager
def locked(path):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield json.loads(path.read_text()) if path.exists() else {}


def lane_meta(home, lane):
    path = home / "state" / (slug(lane) + ".meta")
    if path.is_symlink():
        fail("Refusing symlinked lane metadata.")
    if not path.is_file():
        return {}
    meta = dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)
    if (meta.get("backend", "tmux") != "tmux" or meta.get("endpoint_task_id", lane) != lane
            or meta.get("kind", "ship") not in ("ship", "scout")):
        fail("Expected this lane's tmux endpoint.")
    return meta


def tmux_target(meta):
    session, _, name = meta.get("window", "").partition(":")
    if not session or not name or ":" in name:
        return None
    return session, name


def window_exists(session, name):
    result = subprocess.run(["tmux", "list-windows", "-t", "=" + session, "-F", "#{window_name}"],
                            capture_output=True, text=True, timeout=5, env=dict(os.environ, LC_ALL="C"))
    if result.returncode:
        if ("can't find session:" in result.stderr or "no server running" in result.stderr
                or re.search(r"error connecting to .* \((No such file or directory|Connection refused)\)", result.stderr)):
            return False
        fail("Cannot inspect tmux windows: " + result.stderr.strip())
    return name in result.stdout.splitlines()


def reopen(meta):
    worktree = meta.get("worktree")
    target = tmux_target(meta)
    if target and worktree and Path(worktree).is_dir() and not window_exists(*target):
        session, name = target
        subprocess.run(["tmux", "new-window", "-d", "-t", "=" + session, "-n", name, "-c", worktree],
                       check=True, timeout=5)


def session_log(home, lane, record, meta, reason, present):
    directory = home / "data" / lane
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        fail("Refusing symlinked lane directory.")
    path = directory / "session.log"
    status = read_lane_file(home / "state" / (lane + ".status"), lane, tail=True).splitlines()
    last = status[-1][:1024] if status else "-"
    identity = (f"lane={lane} role={record.get('role', '-')} assignment={record.get('assignment', '-')} "
                f"window={meta.get('window', '-')} status={last}")
    prior = read_lane_file(path, lane, tail=True).splitlines()
    if not present and prior and prior[-1].endswith(" " + identity):
        return
    worktree = meta.get("worktree", "")
    head = ""
    if worktree:
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            head = subprocess.run(["git", "-C", worktree, "rev-parse", "--short", "HEAD"],
                                  capture_output=True, text=True, timeout=5).stdout.strip()
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    line = (f"{stamp} reason={reason[:256]} worktree={worktree or '-'} branch={meta.get('branch', '-')} "
            f"HEAD={head or '-'} {identity}")
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            fail("Expected a private session log.")
        os.fchmod(fd, 0o600)
        print(" ".join(line.splitlines()), file=stream)


def close(home, lane, reason):
    if not (home / "state" / (slug(lane) + ".meta")).is_file():
        return
    with locked(state_path(home, lane)) as record:
        meta = lane_meta(home, lane)
        if not meta:
            return
        clock = Budget(home)
        offset = os.environ.get("AI_KIT_CLOSE_OFFSET")
        # A relaunch may have won the lane lock while this close was queued.
        if offset is not None and not clock.close_pending(lane, reason, int(offset)):
            return
        target = tmux_target(meta)
        present = target and window_exists(*target)
        if present:
            session, name = target
            stopped = (offset is not None and reason == "timeout") or clock.stop(lane)
            if window_exists(*target):
                if not stopped:
                    fail("First Mate could not confirm worker exit. Keeping the window open.")
                result = subprocess.run(["tmux", "kill-window", "-t", f"={session}:={name}"],
                                        capture_output=True, timeout=5)
                if result.returncode and window_exists(*target):
                    fail("Cannot close tmux window " + meta["window"])
        if offset is None:
            clock.manual_close(lane)
        session_log(home, lane, record, meta, reason, present)


def parse_command(command, args):
    if "--" not in args:
        fail("Use -- before native launch arguments or the steering message.")
    index = args.index("--")
    parser = argparse.ArgumentParser(prog="ai orchestrate " + command)
    parser.add_argument("root", type=slug)
    parser.add_argument("lane", type=slug)
    if command == "dispatch":
        parser.add_argument("role", choices=ROLES)
    parser.add_argument("--pass", dest="correction", choices=("1", "2", "3"), required=command == "steer")
    return parser.parse_args(args[:index]), args[index + 1:]


def dispatch(home, req, argv, record, path):
    parser = argparse.ArgumentParser(prog="ai orchestrate dispatch ... --", allow_abbrev=False)
    parser.add_argument("project", nargs="?")
    parser.add_argument("--scout", action="store_true")
    parser.add_argument("--relaunch", action="store_true")
    parser.add_argument("--mode", choices=["local-only"])
    parser.add_argument("--yolo", choices=["off"])
    parser.add_argument("--harness", choices=HARNESS, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--effort", choices=["default", "low", "medium", "high", "xhigh", "max", "ultra"])
    opts = parser.parse_args(argv)
    select = ["--harness", opts.harness, "--model", opts.model]
    if opts.effort and opts.effort != "default":
        select += ["--effort", opts.effort]
    meta = home / "state" / (req.lane + ".meta")
    active_round = record.get("assignment", "initial/").split("/", 1)[0]
    round_id = req.correction or active_round
    assignment = round_id + "/" + req.role
    if req.correction and active_round != "initial" and int(req.correction) < int(active_round):
        fail("This lane cannot reopen an earlier correction pass.")
    if opts.relaunch:
        if opts.scout or opts.project or opts.mode or opts.yolo or not (record and meta.is_file()):
            fail("Relaunch needs an existing lane and its new provider selection only.")
        # Enter each role once in the initial round and once per approved correction.
        # A repeat of the active assignment is a recovery; only the stopped-worker
        # path may relaunch it without consuming a new round.
        unchanged = record.get("assignment") == assignment
        if not unchanged and assignment in record["assignments"]:
            fail("Returning to a completed role needs a new correction pass.")
        if record["kind"] == "scout" and req.role == "chronicler":
            fail("The chronicler needs the original writable ship lane.")
        call = (["fm-spawn.sh", req.lane, "--relaunch", *select] if unchanged
                else ["fm-control.sh", req.lane, "relaunch", "--note",
                      f"Continue as {req.role} in this worktree. Read {home}/data/{req.lane}/report.md for the handoff.",
                      *select])
    else:
        if meta.exists():
            fail("Lane already exists. Use --relaunch to preserve its worktree.")
        name = (opts.project or "").split("/", 1)[-1]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name) or opts.project != "projects/" + name or not (home / "projects" / name).is_dir():
            fail("Use projects/<enrolled-alias> as the launch directory.")
        policy = subprocess.check_output([str(home / "bin/fm-project-mode.sh"), name], cwd=home, text=True).split()
        if policy != ["local-only", "off"]:
            fail("Enroll the repository in local-only mode before dispatch.")
        if opts.scout and (opts.mode or opts.yolo or req.role == "chronicler"):
            fail("A scout cannot commit or select a delivery mode.")
        record = {"root": req.root, "kind": "scout" if opts.scout else "ship", "passes": {}, "assignments": []}
        mode = ["--scout"] if opts.scout else ["--mode", "local-only", "--yolo", "off"]
        call = ["fm-spawn.sh", req.lane, opts.project, *mode, *select]
    extra = ["--pass-id", req.correction] if req.correction else []
    budget("admit", req.root, req.lane, "--assignment", *extra)
    if opts.relaunch:
        reopen(lane_meta(home, req.lane))
    old = path.read_bytes() if path.exists() else None
    if req.correction:
        record["passes"].setdefault(req.correction, ["dispatch", assignment])
    if assignment not in record["assignments"]:
        record["assignments"].append(assignment)
    record.update(role=req.role, assignment=assignment)
    old_meta = meta.read_bytes() if meta.exists() else None
    write(path, encoded(record))
    env = dict(os.environ, AI_KIT_DISPATCH_LANE=req.lane)
    result = subprocess.run([str(home / "bin" / call[0]), *call[1:]], cwd=home, env=env)
    if result.returncode:
        if not meta.exists():
            budget("cancel", req.root, req.lane)
        if not meta.exists() or meta.read_bytes() == old_meta:
            if old is not None:
                write(path, old)
            elif not meta.exists():
                path.unlink()
        raise SystemExit(result.returncode)
    budget("admit", req.root, req.lane)


def steer(home, req, args, record, path):
    if not record or not (home / "state" / (req.lane + ".meta")).exists() or not args or not " ".join(args).strip():
        fail("Steering needs an existing lane and a nonempty correction message.")
    if args[0].startswith("--") and args[0] != "--resolve-key":
        fail("Steering accepts correction text and optional --resolve-key KEY.")
    message = digest(encoded(args))
    previous = record["passes"].get(req.correction)
    if previous:
        if previous == ["sent", message]:
            print("Correction already delivered.")
            return
        fail("This lane already has a different or unconfirmed instruction for that pass. Inspect its inbox.")
    active_round = record.get("assignment", "initial/").split("/", 1)[0]
    if active_round != "initial" and int(req.correction) < int(active_round):
        fail("This lane cannot reopen an earlier correction pass.")
    budget("admit", req.root, req.lane, "--assignment", "--pass-id", req.correction)
    assignment = req.correction + "/" + record["role"]
    if assignment not in record["assignments"]:
        record["assignments"].append(assignment)
    record["assignment"] = assignment
    record["passes"][req.correction] = ["pending", message]
    write(path, encoded(record))
    subprocess.run([str(home / "bin/fm-send.sh"), req.lane, *args], check=True, cwd=home,
                   env=dict(os.environ, AI_KIT_STEER_LANE=req.lane))
    record["passes"][req.correction] = ["sent", message]
    write(path, encoded(record))
    budget("admit", req.root, req.lane)


def main(argv):
    command, *args = argv
    if command == "prepare":
        prepare(*args)
        return
    home = home_dir()
    if command in ("live", "brief"):
        lane, = args
        record = json.loads(state_path(home, lane).read_text())
        if command == "live":
            budget("admit", record["root"], lane)
            return
        standing = home / "config/brief-include.md"
        source = home / "data" / lane / "brief.md"
        if standing.is_file() and standing.read_text().strip() not in source.read_text():
            # Older and hand-authored briefs can predate the current Ponytail contract.
            print("\n" + standing.read_text().strip())
        print("\n# Assigned AI Kit specialist\n")
        role = record["role"]
        print((ROLE_DIR / (role + ".md")).read_text().split("---\n", 2)[-1])
        print("Work in this assigned role until its deliverable is ready. Report to the lead. "
              "For a ship, a non-chronicler leaves the working diff in this lane and reports it for review. "
              "The chronicler takes over the same lane to document and commit the verified milestone. "
              "Scouts remain read-only in the project. Use the task's First Mate channel for reports.")
        launcher = home / "config/ai-kit-launcher"
        entry = launcher.read_text().rstrip("\n") if launcher.is_file() else "ai"
        check = [entry, "orchestrate", "check", record["root"], "--kind", "test", "--name", "integration", "--minutes", "60", "--lane", lane, "--", "make", "test"]
        print("For a separately timed named build or test, adapt this command to the approved check:", " ".join(map(shlex.quote, check)))
        print("Use the name and duration that the lead provisioned and the real command. Return to the lead when a new allowance is needed.")
        print("Write the handoff at", home / "data" / lane / "report.md",
              "with the reviewed paths or SHA, checks and outcomes, blockers, and demo instructions. "
              "Preserve earlier handoff evidence when the role changes.")
        return
    if command not in ("dispatch", "steer", "close"):
        fail("Unknown worker operation: " + command)
    if os.environ.get("FM_TASK_ID"):
        fail("Only the orchestrator may assign or close worker lanes.")
    if command == "close":
        parser = argparse.ArgumentParser(prog="ai orchestrate close")
        parser.add_argument("lane", type=slug)
        parser.add_argument("--reason", default="manual")
        req = parser.parse_args(args)
        close(home, req.lane, req.reason)
        return
    req, tail = parse_command(command, args)
    path = state_path(home, req.lane)
    with locked(path) as record:
        if record and record["root"] != req.root:
            fail("This lane already belongs to original task " + record["root"])
        if command == "dispatch":
            dispatch(home, req, tail, record, path)
        else:
            steer(home, req, tail, record, path)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        sys.exit("AI Kit worker: " + str(error))
