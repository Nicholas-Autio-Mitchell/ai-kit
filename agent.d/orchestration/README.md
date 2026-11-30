# Running the AI Kit fleet

`ai orchestrate` opens an interactive Cursor session with Gemini 4 Carbon,
1M context, High reasoning effort and full-auto shell access. Carbon chooses
from your seven specialist roles and dispatches each assignment through Cursor,
Claude or Codex. First Mate supervises their tmux sessions and Treehouse
worktrees. Model access depends on the accounts signed in on this machine.

## Set up a machine

1. Install AI Kit from a clean clone and put the installed command on your
   `PATH`. Sign in to Cursor Agent, Claude Code, Codex and the GitHub CLI on
   this machine.
2. Install Python 3.8+, Git, tmux, jq, Node, GNU coreutils and First Mate's tmux
   dependencies. These include `treehouse`, `no-mistakes`, `lavish-axi`,
   `tasks-axi`, `quota-axi`, `gh-axi` and `chrome-devtools-axi`. On macOS,
   Homebrew's coreutils `gnubin` directory supplies the unprefixed GNU
   commands, including `timeout`. Make these tools available on the
   noninteractive shell's `PATH`. [First Mate setup](https://github.com/kunchenguid/firstmate#quick-start)
3. Install Ponytail's Claude and Codex plugins and its user-level Cursor
   hooks. Keep the Ponytail checkout at
   `${XDG_DATA_HOME:-~/.local/share}/ponytail`, or set `PONYTAIL_DIR` to its
   absolute path. Its `AGENTS.md` supplies the common worker instructions,
   including for Codex workers with lifecycle hooks disabled.
   [Ponytail installation](https://github.com/DietrichGebert/ponytail/blob/main/INSTALL.md)
4. Run `ai orchestrate doctor`. It prepares the private First Mate checkout and
   checks tools, sign-in and model catalogues without starting a model turn.
   For projects with an `.envrc`, install direnv 2.33+ and allow the reviewed
   environment in the primary checkout so workers can load it.

## Assign work

Start from a single checkout or the directory containing several repositories.
Carbon can read across the launch directory. Ask it to make changes in a named
repository, or enroll that repository yourself.

```bash
cd ~/dev
ai orchestrate enroll ./service
ai orchestrate
```

Enrollment links an existing primary Git checkout with at least one commit.
Use `enroll ./other/service --name other-service` for another checkout with
the same name. Workers begin from the project's committed base. The chronicler
can take over the writer's worktree to record tests and commit. Landing a branch
and publishing its commits each require your direction.

Open `ai orchestrate board` in another shell to see decisions, completed work
and active tasks. The local Lavish board refreshes while the lead is running
and shows its last observation time. After a restart, `ai orchestrate` reopens
the fleet and `ai orchestrate --continue` also resumes Cursor's latest
conversation in that fleet.

## Grant more time

An original task gets 30 minutes of active work and up to three correction
passes, shared by every specialist and repository working on that task.
Parallel workers consume elapsed time once. To extend a task, tell Carbon
“Give api-fix 90 minutes total and allow its integration suite 45 minutes.”
You can also set these values in the terminal.

```bash
ai orchestrate goal api-fix --minutes 90
ai orchestrate allow-check api-fix --kind test --name integration --minutes 45
ai orchestrate status api-fix
```

The goal preserves elapsed time and the correction count. To use a named
allowance, an active worker runs the command from its assigned worktree.

```bash
ai orchestrate check api-fix --lane api-fix-coder --kind test --name integration --minutes 45 -- make integration
```

Use `--kind build` for a build. Retries share the named allowance. Active time
pauses while all active workers are in registered checks. When the task runs
out of time, the supervisor stops workers and preserves their worktrees.

## Local state

`ai orchestrate prepare` creates a private fleet under
`${XDG_DATA_HOME:-~/.local/share}/ai-kit-fleet` at a pinned First Mate commit.
It uses a local `firstmate` checkout beside that directory when available, or
clones upstream. Keep the fleet directory across upgrades to retain enrolled
projects, task budgets and handoff reports.

| Setting | Purpose |
| --- | --- |
| `AI_ORCHESTRATE_HOME` | Create a separate fleet at an unused path or reopen an existing AI Kit fleet. |
| `AI_FIRSTMATE_SOURCE` | Use another source checkout containing the pinned First Mate commit. |
| `AI_ORCHESTRATE_BOARD_PORT` | Set the loopback port for Lavish (default 4388). |
| `AGENT_GEMINI_MODEL` | Select another available Cursor model for the lead and standalone Gemini sessions. See `cursor-agent models`. |
