#!/usr/bin/env bash
# Runs in the worker pane after First Mate has allocated or recovered its worktree.
set -euo pipefail
unset AI_KIT_DISPATCH_LANE AI_KIT_STEER_LANE
project=$1
work_dir=$(cd -P "$2" && pwd)
lane=$3
shift 3
export FM_TASK_ID="$lane" AI_ORCHESTRATE_HOME="${FM_HOME:?missing First Mate home}" FM_ROOT_OVERRIDE="$FM_HOME"
# Exec replaces this shell on success. Failed launch checks must wake the lead.
trap 'rc=$?; if [ "$rc" -ne 0 ]; then printf "blocked [at=%s]: Worker launch checks failed in %s (exit %s); inspect the pane.\n" "$(date +%s)" "$work_dir" "$rc" >> "$FM_HOME/state/$lane.status"; fi' EXIT
support=$(cd -P "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
python3 "$support/orchestration/worker.py" live "$lane"
[ "$(pwd -P)" = "$work_dir" ] || { echo "First Mate pane left the assigned worktree." >&2; exit 1; }
provider=$(command -v "$1") || { echo "Worker provider missing: $1" >&2; exit 127; }
shift
main_worktree=$(cd -P "$project" && pwd)
if [ "${provider##*/}" = codex ]; then
  # Pass the enrolled project and allocated worktree to this Codex process only.
  # TOML inline-table keys preserve literal dots and quotes in filesystem paths.
  trust=$(python3 -c 'import json, sys; print("projects={" + ",".join(json.dumps(p, ensure_ascii=False) + "={trust_level=\"trusted\"}" for p in dict.fromkeys(sys.argv[1:])) + "}")' "$main_worktree" "$work_dir")
  # Codex normally filters variables containing KEY. Git requires each indexed
  # config key alongside its value for the scoped hooksPath and signing settings.
  set -- -c "$trust" -c agents.enabled=false -c 'shell_environment_policy.filters.GIT_CONFIG_KEY_*=include' "$@"
fi
# Match standalone AI Kit signing behavior and preserve First Mate's existing Git hooks.
if [ "${AGENT_NO_GPG_SIGN:-1}" != 0 ]; then
  idx=${GIT_CONFIG_COUNT:-0}
  [[ "$idx" =~ ^[0-9]+$ ]] || { echo "Invalid GIT_CONFIG_COUNT" >&2; exit 1; }
  export "GIT_CONFIG_KEY_${idx}=commit.gpgsign" "GIT_CONFIG_VALUE_${idx}=false"
  export GIT_CONFIG_COUNT=$((10#$idx + 1))
fi
if [ "${AGENT_DIRENV:-1}" = 0 ]; then exec "$provider" "$@"; fi

. "$support/direnv.sh"
if [ ! -f "$main_worktree/.envrc" ] && ! find_envrc "$work_dir" >/dev/null; then
  exec "$provider" "$@"
fi
if ! command -v direnv >/dev/null || ! direnv_current; then
  echo "This worker has a project environment. Install direnv 2.33+ or explicitly disable it." >&2
  exit 1
fi
link_envrc "$work_dir" || true
bless_envrc "$work_dir" || true
if ! direnv_allowed "$work_dir" || ! direnv_ok "$work_dir"; then
  printf 'Worker environment unavailable in %s. Review its .envrc and the enrolled source before relaunch.\n' "$work_dir" >&2
  exit 1
fi
exec "${direnv_scrub[@]}" direnv exec "$work_dir" "$provider" "$@"
