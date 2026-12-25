#!/usr/bin/env bash
# update-clis.sh — before an agent or lead launch, run each installed provider
# CLI's own updater, in parallel. Never fatal: a failure or a timeout warns and
# the installed version launches. AGENT_UPDATE=0 skips it. Bash 3.2 compatible.
# --firstmate REVISION UPSTREAM also checks upstream HEAD without updating the fleet.
set -u

[ "${AGENT_UPDATE:-1}" = 0 ] && exit 0

logs="$(mktemp -d "${TMPDIR:-/tmp}/ai-kit-updates.XXXXXX")" || exit 0
case "$logs" in /*) ;; *) logs="$PWD/$logs" ;; esac   # a relative TMPDIR
trap 'rm -rf -- "$logs"' EXIT
# Die of Ctrl-C (Bash 3.2's wait alone would exit 130), so the launcher stops too.
# The updaters run on to completion: an interrupted installer is worse than a finished one.
trap 'rm -rf -- "$logs"; trap - INT; kill -INT $$' INT
# Resolve and run from /: neither the user's project (an .npmrc, say) nor a relative
# PATH entry can steer a global update, and an updater still running after Ctrl-C
# keeps a working directory that exists (the log directory is removed on exit).
cd / || exit 0

warn_tail() {
  # One line per progress redraw (CRLF and blank lines squeezed), printable ASCII only,
  # 200 columns; awk also ends an unterminated last line, so the next banner line starts clean.
  LC_ALL=C tr -s '\r' '\n' <"$1" | tail -n 5 | LC_ALL=C tr -cd '\012\040-\176' \
    | LC_ALL=C awk '{ print "      " substr($0, 1, 200) }' >&2
}

limit=()
fm_limit=()
# shortcut: no bound without GNU timeout (stock macOS); add a portable one if a hang is reported.
if command -v timeout >/dev/null 2>&1; then
  limit=(timeout -k 10 300)
  fm_limit=(timeout -k 5 30)
fi

fm_pid=""
if [ "$#" -eq 3 ] && [ "$1" = --firstmate ]; then
  fm_revision=$2
  fm_upstream=$3
  ( GIT_TERMINAL_PROMPT=0 ${fm_limit[@]+"${fm_limit[@]}"} git ls-remote -- "$fm_upstream" HEAD \
      </dev/null >"$logs/head" 2>"$logs/git"; exit $? ) >/dev/null 2>&1 &
  fm_pid=$!
fi

clis=()
names=""
for cli in claude codex cursor-agent; do
  if command -v "$cli" >/dev/null 2>&1; then
    clis+=("$cli")
    names="${names:+$names, }$cli"
  fi
done

pids=()
for cli in ${clis[@]+"${clis[@]}"}; do
  # The subshell keeps bash's "PID Killed" notice for a crashed updater off the
  # terminal (it still exits 128+N), and no pipe of the caller's open after Ctrl-C.
  ( ${limit[@]+"${limit[@]}"} "$cli" update </dev/null >"$logs/$cli" 2>&1; exit $? ) >/dev/null 2>&1 &
  pids+=("$!")
done
[ -z "$names" ] || echo "updates:       $names (AGENT_UPDATE=0 skips)" >&2

i=0
for cli in ${clis[@]+"${clis[@]}"}; do
  status=0
  wait "${pids[i]}" || status=$?
  i=$((i + 1))
  [ "$status" -ne 0 ] || continue
  # 137: timeout's KILL, 10 s after an ignored TERM.
  if [ "${#limit[@]}" -gt 0 ] && { [ "$status" -eq 124 ] || [ "$status" -eq 137 ]; }; then
    echo "WARN: $cli update timed out after 300s; the installed version will be launched." >&2
  else
    echo "WARN: $cli update failed (exit $status); the installed version will be launched." >&2
  fi
  warn_tail "$logs/$cli"
done

if [ -n "$fm_pid" ]; then
  status=0
  wait "$fm_pid" || status=$?
  remote=$(LC_ALL=C awk 'NF == 2 && $2 == "HEAD" && length($1) == 40 && $1 ~ /^[0-9a-fA-F]+$/ {
    print tolower($1); exit
  }' "$logs/head")
  pinned=$(printf '%s' "$fm_revision" | LC_ALL=C tr 'A-F' 'a-f')
  if [ "$status" -ne 0 ] || [ -z "$remote" ]; then
    reason="exit $status"
    case "$status" in
      0) reason="no valid HEAD" ;;
      124|137) [ "${#fm_limit[@]}" -eq 0 ] || reason="timed out after 30s" ;;
    esac
    echo "WARN: FirstMate version check failed ($reason); continuing with the pinned revision." >&2
    warn_tail "$logs/git"
    warn_tail "$logs/head"
  elif [ "$remote" != "$pinned" ]; then
    echo "WARN: FirstMate update available (pinned ${pinned:0:7}, upstream ${remote:0:7}); not auto-updated." >&2
  fi
fi
exit 0
