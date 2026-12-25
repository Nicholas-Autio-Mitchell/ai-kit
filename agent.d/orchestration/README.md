# Running the AI Kit fleet

`ai orchestrate` opens an interactive Cursor session with Gemini 4 Neon,
1M context, Extra High reasoning effort and full-auto shell access. The lead
chooses from your seven specialist roles and dispatches each assignment through
Cursor, Claude or Codex. First Mate supervises their tmux sessions and Treehouse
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
3. Run `ai orchestrate doctor`. It prepares the private First Mate checkout and
   checks tools, sign-in and model catalogues without starting a model turn.
   For projects with an `.envrc`, install direnv 2.33+ and allow the reviewed
   environment in the primary checkout so workers can load it.

AI Kit bundles [Ponytail's worker instructions](https://github.com/DietrichGebert/ponytail/blob/c01848810e995f356b91dfcf5d1d24fa8c5dda67/AGENTS.md)
in `agent.d/ponytail`. Workers receive them even when lifecycle hooks are disabled.
If `${XDG_DATA_HOME:-~/.local/share}/ponytail/AGENTS.md` exists, AI Kit uses
that copy instead. Set `PONYTAIL_DIR` to choose another checkout. An explicit
path takes precedence and must contain `AGENTS.md`.
[Ponytail's provider plugins and hooks](https://github.com/DietrichGebert/ponytail/blob/main/INSTALL.md)
are optional and installed separately.

## Assign work

Start from a single checkout or the directory containing several repositories.
The lead can read across the launch directory. Ask it to make changes in a named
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

The Lavish board opens in explore mode and shows decisions, results, active tasks and the last observation time.
Worker windows close automatically after completion, failure or a confirmed timeout.
Workers awaiting a decision or reporting a blocker stay open for steering.
Use `ai orchestrate close LANE [--reason TEXT]` to stop a worker and close its window manually.
The board shows recent entries from `data/LANE/session.log` under **Session log**, including the last status, worktree and revision.
The branch and worktree remain available for the next role.

After a restart, `ai orchestrate` reopens the fleet and
`ai orchestrate --continue` also resumes Cursor's latest conversation.
Each lead launch runs the installed `claude`, `codex` and `cursor-agent` updaters in parallel with a read-only check of First Mate's upstream HEAD.
If the upstream revision differs from the pin or the check fails, the lead warns and continues with the pinned checkout.
Set `AGENT_UPDATE=0` to skip both the updates and the check while Codex workers are running, because an applied Codex update can interrupt them.

## Open the board from another machine

On each AI Kit server, run `ai orchestrate board share` for HTTPS (default
port 4389) or `ai orchestrate board share --http` for HTTP (default port
8080). Enter your PIN at the prompt and open the printed `/ai-kit/board/`
address from a browser on the same network or VPN. Both modes require the
PIN to read the overview. Plain HTTP sends the PIN, session cookie and
board contents unencrypted. The shared overview keeps refreshing after the
lead exits.

When sharing is enabled, `ai orchestrate` and `ai orchestrate board` show the saved PIN on a separate line on stderr.
The board command keeps stdout URL-only.
Treat terminal output and captured stderr as private.
If the fleet has only a verifier, run `ai orchestrate board pin` to save a PIN for display.

For a dedicated HTTP listener, run `ai orchestrate board share --http --address SERVER_IP --port 8080`
with the server's LAN IP. Allow inbound TCP on the chosen port from the
clients that should reach the page. From a client, run
`curl --noproxy '*' -kI --connect-timeout 5 BOARD_URL` with the printed URL.
A `401 Unauthorized` response confirms the PIN page is reachable. This probe
sends no PIN.

```bash
ai orchestrate board                        # print the URL or reopen the shared listener
ai orchestrate board share --address IP     # choose the server's LAN or VPN address
ai orchestrate board pin                    # change the PIN and expire existing sessions
ai orchestrate board unshare                # turn off network access
ai orchestrate board local                  # open the loopback Lavish view
```

HTTPS sharing uses OpenSSL to generate a private per-server certificate. On the
first visit, compare the SHA-256 fingerprint printed by `board share` with
the certificate in your browser. For a certificate already trusted by your client, pass
`--cert FILE --key FILE` to `board share`. The certificate must cover the IP
you share.
The fleet's private `config/ai-kit-board-access/` directory holds the generated key, the PIN verifier (`pin.json`) and a plaintext copy (`pin`, mode `0600`).
After a server reboot, run `ai orchestrate board` or launch the lead to start sharing again.

## Grant more time

An original task gets 30 minutes of active work and up to three correction
passes, shared by every specialist and repository working on that task.
Parallel workers consume elapsed time once. To extend a task, tell the lead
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
