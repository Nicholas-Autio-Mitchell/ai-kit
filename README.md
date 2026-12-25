# ai-kit

`ai` runs Claude Code, OpenAI Codex or Gemini through Cursor Agent in full-auto
mode, either on your current branch or in a separate git worktree. With
`ai orchestrate`, Gemini leads a team of specialists across repositories and
reports decisions and completed work on a dashboard. Install and sign in to
the provider CLIs you use; `ai` runs each CLI's own updater before every launch.

> **No sandbox, no approval prompts.** In place, the agent edits your working
> tree and can commit to your branch. Use `wt` for anything risky, and run `ai`
> only on repositories you trust.

## Install

```bash
git clone https://github.com/Nicholas-Autio-Mitchell/ai-kit.git && cd ai-kit && ./install.sh
```

The installer asks for the payload directory (default
`${XDG_DATA_HOME:-~/.local/share}/ai-kit`), a directory on your `PATH`
(`~/.local/bin`) and the command name (`ai`). `-y` accepts the defaults;
`--prefix DIR`, `--bin-dir DIR` and `--name NAME` set them.
`./install.sh --uninstall` (or `<prefix>/uninstall.sh`) removes it.

To upgrade, `git pull --ff-only && ./install.sh -y`. The installer finds the existing
install through its command (in the command directory or on your `PATH`) or at
the default directory, and reuses its settings; an option you pass still wins.
It says when it finds none; for an install it cannot find, pass `--prefix DIR`.

The commit is the version: the install's manifest records which commit of your
clone is installed (and when, and from where), and `ai --version` prints it. The
installer refuses a clone with uncommitted changes or untracked files, and lays
the install down from the commit itself, so the record is exact. `--allow-dirty`
installs the working tree anyway, recorded as `<commit>-dirty`; it is also what a
source that is not a git clone (a downloaded ZIP) needs, recorded as `unknown`.

Requires Linux or macOS, bash (macOS `/bin/bash` 3.2 works), git 2.31+, and
at least one of `claude`, `codex` or `cursor-agent` on your `PATH`. Python 3
enables provider sign-in and model checks during installation. Install direnv
2.33+ for worktree environments. Orchestration has additional per-machine
dependencies. [Fleet setup and usage](agent.d/orchestration/README.md)

## Usage

```
ai [wt] [claude|codex|gemini] [-b REF] [-n NAME] [--] [prompt...]
ai worktrees [--fix]
ai orchestrate [--continue] [--] [prompt...]
```

```bash
ai "Add a rate limiter to the API"         # Codex, in place
ai claude "Fix the failing auth test"      # Claude, in place
ai gemini "Review the rollout plan"        # Gemini via Cursor
ai                                         # interactive session, same setup
ai wt -n auth "Refactor the login flow"    # new branch + worktree, named auth
ai wt codex -b main "Start the v2 API"     # Codex, in a worktree cut from main
ai worktrees --fix                         # audit and repair this repo's worktrees
AGENT_CLAUDE_MODEL=sonnet ai claude        # override a default for one run
```

- **In place** (default) runs at the repository root, on your current branch.
- **`wt`** cuts a new branch from `-b REF` (default: your current branch) into a
  worktree under `<repo-parent>/<repo>.worktrees/`, and prints the commands to
  merge it back when the session ends.
- **`-n NAME`** names the Claude session, and with `wt` also the branch and
  worktree.
- **`ai worktrees`** audits this repo's worktrees and their direnv state;
  `--fix` applies the safe repairs.
- `codex` is the default agent. Put `--` before a prompt that starts with `-`.

## Orchestration

After running the fleet setup, start in the directory that contains your repositories.
The lead can read across that directory. Name a checkout when you ask for changes
and it can enroll that project and dispatch workers into isolated worktrees.

```bash
ai orchestrate doctor       # check fleet dependencies, sign-ins and model access
cd ~/dev
ai orchestrate              # talk to the lead
ai orchestrate board share  # share the PIN-protected board (use --http for plain HTTP)
ai orchestrate board        # show the shared URL and PIN, or open the local Lavish board
```

First Mate supervises workers using Cursor, Codex and Claude. Each task gets 30
minutes of active work and up to three correction passes across specialists.
You can grant a longer goal or a separate build or test allowance. Worker
commits stay local until you ask to publish. [Setup, time budgets and recovery](agent.d/orchestration/README.md)

## What a run does

- **Claude:** `--model opus` (the latest Opus), `--effort max`, no permission
  prompts (`--dangerously-skip-permissions`, falling back to
  `--permission-mode dontAsk`), and `--setting-sources user,project,local`.
- **Codex** (default): `gpt-6.3-astra` at its highest supported reasoning
  effort, the fast service tier, live web search, and
  `--dangerously-bypass-approvals-and-sandbox`.
- **Gemini** uses Gemini 4 Neon with 1M context and Extra High effort in
  Cursor's Run Everything mode. Use `cursor-agent models` to see your account's
  choices and `AGENT_GEMINI_MODEL` to select one.
- **Team** (Codex only): architect, researcher, precision-coder, test-engineer,
  critic, security-auditor and chronicler, installed as `.codex/agents/*.toml`,
  hidden from `git status`, and removed when the session ends. Edit them in
  `agent.d/`, commit, then re-run `./install.sh`. Claude runs without the team;
  Ponytail still applies.
- **Workflow** (Codex): the lead chooses the specialists a task needs. They use
  Ponytail and return findings to the lead, who decides on corrections. The
  chronicler keeps `DEVLOG.md` and commits milestones. Commits are unsigned
  unless `AGENT_NO_GPG_SIGN=0`.
- **direnv:** if direnv is installed and the repository's `.envrc` is allowed,
  each worktree gets it linked and allowed, and the agent runs under
  `direnv exec`. ai-kit never installs direnv.
- **Updates:** agent launches and the `ai orchestrate` lead launch first run
  each installed CLI's own updater (`claude update`, `codex update`,
  `cursor-agent update`) in parallel. A failure, or the 5-minute timeout where
  GNU `timeout` exists, warns and the installed version launches.
  The lead also checks for First Mate updates and warns without installing them.
  `AGENT_UPDATE=0` skips the updates and the check.
  Ctrl-C stops the launch and lets updates already in progress finish in the background.
  Per `codex update --help`, an applied Codex
  update can restart Codex's managed background server and interrupt active or
  queued work, so use `AGENT_UPDATE=0` while other Codex sessions or fleet
  workers are running.

Every default can be overridden for a run with an `AGENT_*` environment
variable; `ai --help` lists them.

Tests: `agent.d/tests/*.sh`.
