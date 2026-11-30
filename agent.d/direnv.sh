# direnv normalises paths inconsistently: `direnv allow` resolves symlinks, while
# `direnv exec` only cleans the path. Feed both the PHYSICAL path so the token
# `allow` writes is the one `exec` looks up.
direnv_phys() { (cd -P -- "$1" 2>/dev/null && pwd -P); }

# Direnv's inherited state describes the environment of whatever launched US,
# not the directory we are asking about. That matters more than it
# sounds: `direnv status --json` reports the caller's "loadedRC" right next to the
# directory's "foundRC", each with its own "allowed" field, so a probe run from
# inside any direnv-active shell — including the agent this script itself starts
# under `direnv exec` — would otherwise see somebody else's allowed .envrc and
# conclude that THIS one is allowed. Scrub that state from every direnv call,
# preserving configuration such as DIRENV_CONFIG and DIRENV_BASH.
direnv_scrub=(env)
for _dv in DIRENV_DIFF DIRENV_DIR DIRENV_FILE DIRENV_WATCHES DIRENV_IN_ENVRC; do
  direnv_scrub+=(-u "$_dv")
done
unset _dv

# direnv_run <args...> — direnv, scrubbed and on a clock. The timeout is not
# belt-and-braces: an .envrc that reads stdin, or one symlinked to a FIFO with no
# writer, hangs `allow`/`exec` indefinitely and the agent would never start. Only
# the short-lived probes get it; the launch itself must be able to run for hours.
# Bash job control gives each child its own process group, so cancellation also
# reaches the .envrc's children. This works with macOS Bash 3.2 and requires no
# GNU timeout. The watchdog and any surviving children are always reaped/killed.
direnv_run() (
  set -m
  command_pid="" watchdog_pid=""
  trap '
    [ -z "$command_pid" ] || kill -KILL -- "-$command_pid" 2>/dev/null || true
    [ -z "$watchdog_pid" ] || kill -KILL -- "-$watchdog_pid" 2>/dev/null || true
    wait 2>/dev/null || true
  ' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit 129' HUP
  "${direnv_scrub[@]}" direnv "$@" </dev/null &
  command_pid=$!
  (
    sleep 20
    kill -TERM -- "-$command_pid" 2>/dev/null || exit 0
    sleep 1
    kill -KILL -- "-$command_pid" 2>/dev/null || true
  ) >/dev/null 2>&1 &
  watchdog_pid=$!
  status=0
  wait "$command_pid" 2>/dev/null || status=$?
  # `return`, not `exit`: inside $( ), Bash 3.2 implements `exit` by unwinding to
  # the command substitution, which restores the caller's stderr before the EXIT
  # trap runs, so the trap's "Killed: 9 ( sleep 20; ... )" job notice escaped a
  # caller's 2>/dev/null and reached the terminal.
  return "$status"
)

# direnv_ok <dir> — true when direnv can RUN a command for <dir>: nothing is in
# scope, or what is loads without error. `direnv exec` is the probe on purpose —
# it is the exact code path the launch uses, so the probe cannot disagree with it.
# This is NOT the question "is it allowed": on an explicitly DENIED .envrc, direnv
# exec still runs the command, silently, with no environment, and exits 0.
direnv_ok() { direnv_run exec "$(direnv_phys "$1")" true >/dev/null 2>&1; }

# direnv_current — the trust checks below parse `direnv status --json`, which needs
# direnv 2.33+. An older direnv is treated as absent, not as blocking every .envrc.
direnv_current() { direnv_run version 2.33.0 >/dev/null 2>&1; }

# direnv_allowed <dir> — STRICT, and fails CLOSED. True only when direnv positively
# reports that the .envrc it found for <dir> is allowed. False for blocked (1),
# explicitly denied (2), no .envrc at all, and for any output we cannot parse.
#
# Only "foundRC" is consulted, and only after the surrounding blob is sliced away:
# scrubbing DIRENV_* already removes the caller's "loadedRC", and this makes a
# stray second "allowed" harmless even if it does not. Failing closed on
# unparseable output is deliberate — this predicate gates granting trust, so an
# unrecognised direnv must disable the feature, never wave it through.
# An optional second argument pins WHICH .envrc the answer is about: direnv
# searches upward, so without it "allowed" might be describing an ancestor's file.
# bless_envrc passes the exact path it is about to bless; the launch decision
# leaves it off, because inheriting an allowed parent .envrc is legitimate there.
direnv_allowed() {
  local json found rcpath
  # status may read/hash an .envrc too; reject FIFOs and directories before
  # calling it, just as the trust-copy check does before allowing a file.
  if [ -e "$1/.envrc" ] && [ ! -f "$1/.envrc" ]; then return 1; fi
  json="$( cd "$(direnv_phys "$1")" 2>/dev/null && direnv_run status --json 2>/dev/null )" || return 1
  case "$json" in *'"foundRC"'*) ;; *) return 1 ;; esac
  found="${json#*\"foundRC\"}"
  found="${found%%\"loadedRC\"*}"
  case "$found" in *'"allowed"'*) ;; *) return 1 ;; esac
  if [ -n "${2:-}" ]; then
    rcpath="${found#*\"path\"}"; rcpath="${rcpath#*\"}"; rcpath="${rcpath%%\"*}"
    [ "$rcpath" = "$2" ] || return 1
  fi
  printf '%s' "$found" | grep -qE '"allowed"[[:space:]]*:[[:space:]]*0'
}

# find_envrc <dir> — nearest .envrc/.env at or above <dir>, mirroring direnv's own
# upward search. Empty output means direnv has nothing to load there.
find_envrc() {
  local d="$1"
  [ -n "$d" ] || return 1
  while :; do
    [ -e "$d/.envrc" ] && { printf '%s\n' "$d/.envrc"; return 0; }
    [ -e "$d/.env" ]   && { printf '%s\n' "$d/.env";   return 0; }
    [ "$d" = "/" ] && return 1
    d="$(dirname "$d")"
  done
}

# link_envrc <dir> — give <dir> an .envrc of its own, pointing at the main
# worktree's. The target is absolute so the link survives `git worktree move`.
# Never clobbers: a repo post-checkout hook may already have made this exact link,
# and the checked-out branch may carry a committed .envrc of its own. A DANGLING
# link is replaced — it points nowhere, so there is nothing to preserve.
link_envrc() {
  local dir="$1" src="$main_worktree/.envrc" rc="$1/.envrc"
  [ -f "$src" ] || return 1
  if [ -e "$rc" ]; then
    return 1
  elif [ -L "$rc" ]; then
    rm -f -- "$rc"
  fi
  ln -s "$src" "$rc" 2>/dev/null
}

# envrc_trusted_copy <rc> <src> — is <rc> the same .envrc as <src>, such that
# <src>'s existing blessing may be extended to it? True for the symlink we create,
# and for a byte-identical file (e.g. one a branch happens to have committed).
envrc_trusted_copy() {
  # -f, not -e, and it is load-bearing on both sides. -f follows symlinks and is
  # true only for a REGULAR file, which rules out a directory named .envrc (direnv
  # skips those and keeps walking up, so `allow` would bless an ancestor while we
  # inspected something else) and a symlink to a FIFO or socket (where `cmp` and
  # `direnv allow` read the stream twice and can be served different bytes each
  # time — a deterministic version of the race below, and a hang besides).
  [ -f "$1" ] && [ -f "$2" ] || return 1
  # Bash compares device/inode directly; this follows symlinks on both platforms.
  [ "$1" -ef "$2" ] && return 0
  cmp -s "$1" "$2"
}

# bless_envrc <dir> — extend the main worktree's existing direnv trust to <dir>'s
# copy. Deliberately conservative: it refuses to allow an .envrc whose contents the
# user has not already allowed, and refuses while the source itself is blocked, so
# `ai` can only ever propagate trust, never manufacture it.
#
# The DIRECTORY is passed to `direnv allow`, never "$dir/.envrc", and this is the
# whole trick. Given a file, direnv resolves symlinks over the entire path — so it
# blesses the shared target and leaves the worktree blocked, while still exiting 0.
# Given a directory it resolves only the directory and then joins ".envrc" plainly,
# recording the worktree's own path, which is the one `direnv exec` looks up. The
# `-e "$rc"` guard matters here too: `allow` on a directory searches UPWARD, so
# without it an empty worktree would bless some parent's .envrc instead.
bless_envrc() {
  local dir="$1" src="$main_worktree/.envrc" rc="$1/.envrc" phys
  phys="$(direnv_phys "$dir")"
  [ -f "$rc" ] || return 1
  # Already blessed: nothing to do. (Worth checking — it is the common case on
  # relaunch, and it keeps --fix from reporting repairs it did not make.)
  direnv_allowed "$dir" "$phys/.envrc" && return 1
  envrc_trusted_copy "$rc" "$src" || return 1
  direnv_allowed "$main_worktree" "$(direnv_phys "$main_worktree")/.envrc" || return 1
  direnv_run allow "$phys" >/dev/null 2>&1 || return 1
  # Re-check what we just blessed. `direnv allow` re-reads the file, so anything
  # able to write $rc between the comparison above and this point would otherwise
  # have arbitrary content blessed. Deliberately no `direnv deny` on failure:
  # deny resolves symlinks the same way allow does, so it would revoke the SHARED
  # source instead of this copy. Report and refuse to load it.
  if ! envrc_trusted_copy "$rc" "$src"; then
    echo "WARN: $rc changed while it was being allowed — not loading it." >&2
    return 1
  fi
  direnv_allowed "$dir" "$phys/.envrc"
}
