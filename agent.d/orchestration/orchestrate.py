"""Launch the Gemini lead in an AI Kit-owned First Mate checkout."""
import argparse
import contextlib
import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import board_server

HERE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share"))
inherited_fleet = Path(os.environ["FM_HOME"]) if os.environ.get("FM_HOME") else None
if inherited_fleet and not (inherited_fleet / ".git/ai-kit-fleet").is_file():
    inherited_fleet = None
FLEET_HOME = Path(os.environ.get("AI_ORCHESTRATE_HOME") or inherited_fleet or DATA / "ai-kit-fleet").expanduser().resolve()
SOURCE = Path(os.environ.get("AI_FIRSTMATE_SOURCE") or DATA / "firstmate").expanduser().resolve()
REVISION = "bcdeaba5771f94d83071d9776a74117f0792613b"
UPSTREAM = "https://github.com/kunchenguid/firstmate.git"
MODEL = os.environ.get("AGENT_GEMINI_MODEL") or "gemini-4-neon[context=1m,reasoning_effort=xhigh]"
USAGE = """ai orchestrate [--continue] [--] [PROMPT ...]
ai orchestrate prepare | doctor | board | status [TASK]
ai orchestrate board share [--http | --https] [--address IP] [--port PORT] [--cert FILE --key FILE]
ai orchestrate board local | pin | unshare
ai orchestrate enroll REPO [--name NAME]
ai orchestrate goal TASK --minutes N
ai orchestrate allow-check TASK --kind {build,test} --name NAME --minutes N
ai orchestrate check TASK --kind {build,test} --name NAME --minutes N [--lane LANE] -- COMMAND ...
ai orchestrate dispatch TASK LANE ROLE [--pass PASS] -- FIRST_MATE_SPAWN_ARGUMENTS ...
ai orchestrate steer TASK LANE --pass PASS -- MESSAGE ...
ai orchestrate close LANE [--reason TEXT]

Finished and timed-out worker windows close automatically. See Session log on the board.

Start in your development folder or checkout. The lead can read that workspace.
Enroll only repositories where you want workers to run. Commits stay local.
Use -- before a prompt that starts with a command name."""


def run(*args, **kwargs):
    return subprocess.run(list(map(str, args)), check=True, **kwargs)


def helper(name, *args, **kwargs):
    return run(sys.executable, HERE / (name + ".py"), *args, **kwargs)


def shared_board():
    return helper("board_network", "ensure", stdout=subprocess.PIPE, text=True).stdout.strip()


def show_board_pin():
    pin = board_server.read_pin(FLEET_HOME) or "not saved (run 'ai orchestrate board pin' to set one)"
    print(f"Board PIN: {pin}", file=sys.stderr, flush=True)


def board_command(args):
    if args[:1] in (["share"], ["pin"], ["unshare"]):
        helper("board_network", *args)
    elif args == ["local"]:
        helper("board", "open")
    elif not args:
        url = shared_board()
        if url:
            print(url, flush=True)
            show_board_pin()
        else:
            helper("board", "open")
    else:
        raise ValueError("See 'ai orchestrate --help' for board commands.")


@contextlib.contextmanager
def lock(path, exclusive_session=False):
    with path.open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | (fcntl.LOCK_NB if exclusive_session else 0))
        except BlockingIOError:
            raise ValueError("The lead is already running for this fleet. Use its terminal or 'ai orchestrate board'.") from None
        yield


def atomic_text(path, content):
    if path.is_file() and path.read_text() == content:
        return
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
        file.write(content)
    os.replace(file.name, path)


def update_brief(path, text):
    start = "<!-- ai-kit standing instructions -->"
    end = "<!-- end ai-kit standing instructions -->"
    old = path.read_text() if path.exists() else ""
    managed = start + "\n" + text.strip() + "\n" + end
    if start in old or end in old:
        if old.count(start) != 1 or old.count(end) != 1 or old.index(start) > old.index(end):
            raise ValueError(f"Repair the AI Kit instruction markers in {path} before continuing.")
        left, _, rest = old.partition(start)
        content = left + managed + rest.partition(end)[2]
    else:
        content = (old.rstrip() + "\n\n" if old.strip() else "") + managed + "\n"
    atomic_text(path, content)


def check_home():
    marker = FLEET_HOME / ".git/ai-kit-fleet"
    if not marker.is_file() or marker.read_text().strip() != REVISION:
        raise ValueError(f"{FLEET_HOME} is not an AI Kit-managed First Mate home at the supported revision. Set AI_ORCHESTRATE_HOME to a fresh path.")
    actual = run("git", "-C", FLEET_HOME, "rev-parse", "HEAD", stdout=subprocess.PIPE, text=True).stdout.strip()
    if actual != REVISION:
        raise ValueError(f"Unexpected First Mate revision in {FLEET_HOME}. Expected {REVISION}, found {actual}.")


def prepare():
    FLEET_HOME.parent.mkdir(parents=True, exist_ok=True)
    with lock(FLEET_HOME.parent / ("." + FLEET_HOME.name + ".prepare.lock")):
        if not FLEET_HOME.exists():
            local_source = SOURCE.is_dir()
            if not local_source and "AI_FIRSTMATE_SOURCE" in os.environ:
                raise ValueError(f"AI_FIRSTMATE_SOURCE is missing: {SOURCE}")
            with tempfile.TemporaryDirectory(prefix=".ai-kit-clone-", dir=FLEET_HOME.parent) as temp:
                clone = Path(temp) / "fleet"
                run("git", "clone", "--quiet", "--no-hardlinks", "--no-checkout", "--", SOURCE if local_source else UPSTREAM, clone)
                run("git", "-C", clone, "checkout", "--quiet", "--detach", REVISION)
                for name in ("config", "state", "data", "projects"):
                    (clone / name).mkdir(mode=0o700)
                (clone / ".git/ai-kit-fleet").write_text(REVISION + "\n")
                clone.chmod(0o700)
                clone.rename(FLEET_HOME)
        check_home()
        pony_dir = os.environ.get("PONYTAIL_DIR")
        pony = Path(pony_dir or DATA / "ponytail") / "AGENTS.md"
        if not pony.is_file():
            if pony_dir:
                raise ValueError(f"Ponytail instructions missing at {pony}. Correct or unset PONYTAIL_DIR.")
            pony = HERE.parent / "ponytail/AGENTS.md"
        common = pony.read_text().rstrip() + "\n"
        config = FLEET_HOME / "config"
        update_brief(config / "brief-include.md", common + "\n" + (HERE.parent / "firstmate-brief.md").read_text())
        update_brief(config / "branch-prompt-include.md", common)
        launcher = os.environ.get("AI_KIT_LAUNCHER") or shutil.which("ai")
        if not launcher:
            raise ValueError("Run preparation through the installed AI Kit launcher.")
        atomic_text(config / "ai-kit-launcher", str(Path(launcher).resolve()) + "\n")
        rules = FLEET_HOME / ".cursor/rules"
        rules.mkdir(exist_ok=True)
        atomic_text(rules / "ai-kit.mdc", (HERE / "lead.mdc").read_text())
        for name in ("fleet-ledger", "spawn-base-primary-checkout"):
            if not (config / name).exists():
                (config / name).touch()
        prefs = FLEET_HOME / "data/captain.md"
        if not prefs.exists():
            template = SOURCE / "data/captain.md"
            prefs.write_text(template.read_text() if template.is_file() else
                             "# Captain preferences\n\nKeep all commits local until I ask to publish. Ask before landing a local branch.\n")
        helper("worker", "prepare", FLEET_HOME, FLEET_HOME)


def enroll(args):
    parser = argparse.ArgumentParser(prog="ai orchestrate enroll")
    parser.add_argument("repo", type=Path)
    parser.add_argument("--name")
    opt = parser.parse_args(args)
    root = Path(run("git", "-C", opt.repo, "rev-parse", "--show-toplevel", stdout=subprocess.PIPE, text=True).stdout.rstrip("\n")).resolve()
    git_dir = run("git", "-C", root, "rev-parse", "--absolute-git-dir", stdout=subprocess.PIPE, text=True).stdout.strip()
    common = run("git", "-C", root, "rev-parse", "--path-format=absolute", "--git-common-dir", stdout=subprocess.PIPE, text=True).stdout.strip()
    if Path(git_dir).resolve() != Path(common).resolve() or root == FLEET_HOME or FLEET_HOME in root.parents:
        raise ValueError("Enroll the repository's primary checkout outside the fleet.")
    if any(ord(c) < 32 for c in str(root)):
        raise ValueError("Repository paths cannot contain control characters.")
    name = opt.name or root.name
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise ValueError("Supply --name with a project name made of letters, digits, dots, dashes or underscores.")
    run("git", "-C", root, "rev-parse", "--verify", "HEAD^{commit}", stdout=subprocess.DEVNULL)
    link = FLEET_HOME / "projects" / name
    registry = FLEET_HOME / "data/projects.md"
    with lock(FLEET_HOME / "state/ai-kit-enroll.lock"):
        before = registry.read_text() if registry.exists() else ""
        row = re.compile(r"^- " + re.escape(name) + r" (?:\[|-)").match
        rows = [line for line in before.splitlines() if row(line)]
        exists = link.is_symlink() or link.exists()
        if exists and (not link.is_symlink() or link.resolve() != root):
            raise ValueError(f"Project name {name} is taken. Supply a different --name.")
        description = "Existing checkout " + json.dumps(str(root), ensure_ascii=False)
        if rows and (len(rows) != 1 or not rows[0].startswith(f"- {name} [local-only] - ") or
                     (not exists and not rows[0].startswith(f"- {name} [local-only] - {description} (added "))):
            raise ValueError(f"Existing registry entry for {name} needs reconciliation in {registry}.")
        for entry in link.parent.iterdir():
            if entry != link and entry.resolve() == root:
                raise ValueError(f"{root} is already enrolled as {entry.name}.")
        # Write the local-only posture first so upstream sync never sees an unregistered checkout.
        if not rows:
            date = datetime.date.today().isoformat()
            atomic_text(registry, (before.rstrip("\n") + "\n" if before else "") +
                        f"- {name} [local-only] - {description} (added {date})\n")
        if not exists:
            try:
                link.symlink_to(root, target_is_directory=True)
            except OSError:
                if not rows:
                    atomic_text(registry, before)
                raise
    print(f"{name} → {root} (local-only)")


def doctor():
    missing = [c for c in ("cursor-agent", "claude", "codex", "git", "jq", "node", "tmux",
                            "timeout", "treehouse", "lavish-axi", "tasks-axi", "quota-axi", "gh", "gh-axi",
                            "chrome-devtools-axi", "no-mistakes") if not shutil.which(c)]
    if missing:
        raise ValueError("Missing fleet tools on PATH: " + ", ".join(missing) + ". See the AI Kit orchestration setup in README.md.")
    # Reuse the same credential/catalogue probes as install.sh, without running inference.
    run(sys.executable, HERE.parent / "providers.py", "--required")
    env = dict(os.environ, FM_BOOTSTRAP_DETECT_ONLY="1", FM_BOOTSTRAP_NETWORK="skip")
    result = run(FLEET_HOME / "bin/fm-bootstrap.sh", env=env, cwd=FLEET_HOME, capture_output=True, text=True, timeout=60)
    if result.stdout.strip():
        print(result.stdout.rstrip())
    if re.search(r"^(MISSING|OUTDATED|PRESENTATION_UNAVAILABLE|CREW_DISPATCH):", result.stdout, re.M):
        raise ValueError("First Mate reported a dependency or configuration issue above.")
    print(f"First Mate {REVISION[:7]} · {FLEET_HOME}\nLead: {MODEL}\nDelivery: local-only")


def launch(args):
    resume = args[:1] == ["--continue"]
    if resume:
        args = args[1:]
    if args[:1] == ["--"]:
        args = args[1:]
    elif args and args[0].startswith("-"):
        raise ValueError(f"Unknown option {args[0]}. See 'ai orchestrate --help'.")
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ValueError("The lead needs an interactive terminal for First Mate's completion hooks.")
    if not shutil.which("cursor-agent"):
        raise ValueError("Cursor Agent CLI is required for the lead. Install it from https://cursor.com/docs/cli/installation.")
    context = Path.cwd().resolve()
    cli = ["cursor-agent", "--workspace", str(FLEET_HOME), "--model", MODEL, "--trust", "--yolo", "--sandbox", "disabled"]
    if context != FLEET_HOME:
        cli += ["--add-dir", str(context)]
    if resume:
        cli.append("--continue")
    if args:
        cli += ["--", " ".join(args)]
    with lock(FLEET_HOME / "state/ai-kit-lead.lock", exclusive_session=True):
        subprocess.call(["bash", str(HERE.parent / "update-clis.sh"), "--firstmate", REVISION, UPSTREAM])
        helper("budget", "ensure-watch")
        try:
            board_url = shared_board()
        except subprocess.CalledProcessError:
            print("The shared board could not start. The local board is available.", file=sys.stderr)
            board_url = ""
        # The board and the lead may share an interactive terminal. Keep the background server's output in the fleet.
        with (FLEET_HOME / "state/ai-kit-board.log").open("ab") as log:
            companion = subprocess.Popen([sys.executable, str(HERE / "board.py"), "watch"],
                                         cwd=FLEET_HOME, stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        try:
            print(f"Lead · {context}\nBoard: {board_url or 'ai orchestrate board local'}", file=sys.stderr, flush=True)
            if board_url:
                show_board_pin()
            return subprocess.call(cli, cwd=FLEET_HOME)
        finally:
            companion.terminate()
            try:
                companion.wait(timeout=8)
            except subprocess.TimeoutExpired:
                companion.kill()
                companion.wait()


def main(args):
    if args[:1] in (["--help"], ["-h"], ["help"]) or args in (["board", "--help"], ["board", "-h"]):
        print(USAGE)
        return 0
    action = args[0] if args else ""
    os.environ.update(FM_HOME=str(FLEET_HOME), FM_ROOT_OVERRIDE=str(FLEET_HOME), FM_BACKEND="tmux", AI_ORCHESTRATE_HOME=str(FLEET_HOME))
    # A caller can have a different First Mate home active. Keep every task and project lookup inside this fleet.
    for key in ("FM_STATE_OVERRIDE", "FM_DATA_OVERRIDE", "FM_CONFIG_OVERRIDE", "FM_PROJECTS_OVERRIDE"):
        os.environ.pop(key, None)
    if action in ("status", "check", "allow-check", "goal", "dispatch", "steer", "close", "board"):
        if args[:2] == ["board", "share"] and not FLEET_HOME.exists():
            prepare()
        else:
            check_home()
        if action == "board":
            board_command(args[1:])
        elif action in ("dispatch", "steer", "close"):
            helper("worker", action, *args[1:])
        else:
            helper("budget", *args)
        return 0
    prepare()
    if action == "enroll":
        enroll(args[1:])
    elif action in ("prepare", "doctor"):
        if len(args) != 1:
            raise ValueError(f"{action} takes no arguments.")
        if action == "doctor":
            doctor()
        else:
            print(f"Fleet ready at {FLEET_HOME}")
    else:
        return launch(args)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"ai orchestrate: {error}", file=sys.stderr)
        sys.exit(error.returncode if isinstance(error, subprocess.CalledProcessError) and error.returncode > 0 else 1)
    except KeyboardInterrupt:
        sys.exit(130)
