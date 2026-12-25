#!/usr/bin/env bash
# Native First Mate spawn with its own fake tmux, a real git worktree and no model call.
set -euo pipefail
export LC_ALL=C
support=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
source_home=${1:-${AI_FIRSTMATE_SOURCE:-${XDG_DATA_HOME:-$HOME/.local/share}/firstmate}}
. "$source_home/tests/fixtures.sh"
scratch=$(mktemp -d "${TMPDIR:-/tmp}/ai-kit-worker.XXXXXX")
trap 'chmod -R u+w -- "$scratch"; rm -rf -- "$scratch"' EXIT
export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=commit.gpgsign GIT_CONFIG_VALUE_0=false
export FM_HOME="$scratch/fleet home" FM_BACKEND=tmux FM_SPAWN_NO_GUARD=1
unset FM_ROOT_OVERRIDE FM_STATE_OVERRIDE FM_CONFIG_OVERRIDE FM_DATA_OVERRIDE FM_PROJECTS_OVERRIDE FM_TASK_ID
git clone -q --no-hardlinks "$source_home" "$FM_HOME"
git -C "$FM_HOME" rev-parse HEAD > "$FM_HOME/.git/ai-kit-fleet"
tool=(python3 "$support/orchestration/worker.py")
"${tool[@]}" prepare "$source_home" "$FM_HOME"
"${tool[@]}" prepare "$FM_HOME" "$FM_HOME"
fm_test_spawn_home "$FM_HOME" codex
if "$FM_HOME/bin/fm-spawn.sh" demo projects/repo.test 2>/dev/null; then exit 1; fi
fm_git_worktree "$scratch/original" "$scratch/worktree" worker
ln -s "$scratch/original" "$FM_HOME/projects/repo.test"
printf '%s\n' '- repo.test [local-only] - fixture (added 2026-11-30)' > "$FM_HOME/data/projects.md"
fm_test_spawn_brief "$FM_HOME" demo
printf '\nDelivery contract: mode=local-only\n' >> "$FM_HOME/data/demo/brief.md"
export FM_FAKE_PANE_PATH="$scratch/worktree" FM_FAKE_LAUNCH_LOG="$scratch/launch" TMUX='fake,1,0'
fakebin=$(fm_test_make_spawn_fakebin "$scratch/fake" codex)
export PATH="$fakebin:$PATH" CODEX_HOME="$scratch/codex-home"
export XDG_DATA_HOME="$scratch/xdg-data" XDG_CONFIG_HOME="$scratch/xdg-config"
mkdir -p "$CODEX_HOME" "$XDG_DATA_HOME" "$XDG_CONFIG_HOME"
"${tool[@]}" dispatch goal.1 demo precision-coder --pass 1 -- projects/repo.test --harness codex --model fixture-model --effort high
grep -Fq 'worker-env.sh' "$FM_FAKE_LAUNCH_LOG"
grep -Fq -- '--disable hooks' "$FM_FAKE_LAUNCH_LOG"
grep -Fq 'Assignment' "$FM_HOME/data/demo/launch-brief.md" || grep -Fq 'Assigned AI Kit specialist' "$FM_HOME/data/demo/launch-brief.md"
grep -Fq 'goal.1 --kind test' "$FM_HOME/data/demo/launch-brief.md"
grep -Fq 'mode=local-only' "$FM_HOME/state/demo.meta"
if "${tool[@]}" steer goal.1 demo --pass 1 -- "another request in the same round" 2>"$scratch/repeat.log"; then exit 1; fi
grep -Fq 'already has a different or unconfirmed instruction' "$scratch/repeat.log"
git init -q --bare "$scratch/destination.git"
if git -C "$scratch/worktree" -c "core.hooksPath=$FM_HOME/state/demo.git-hooks" push "$scratch/destination.git" HEAD:refs/heads/test 2>"$scratch/push.log"; then exit 1; fi
grep -Fq 'AI Kit delivery is local-only' "$scratch/push.log"
if git --git-dir="$scratch/destination.git" show-ref --quiet; then exit 1; fi
if "${tool[@]}" dispatch goal.2 demo critic -- --relaunch --harness codex --model fixture-model; then exit 1; fi
# Reuse First Mate's window inventory and model a shell until launch.
mv "$fakebin/tmux" "$fakebin/tmux-spawn"
cat > "$fakebin/tmux" <<'SH'
#!/bin/sh
echo "$*" >> "$FM_HOME/tmux.log"
case "$*" in
  *'#{pane_current_command}'*)
    if [ -s "$FM_FAKE_LAUNCH_LOG" ]; then echo codex; else echo bash; fi
    exit 0 ;;
esac
exec "$(dirname "$0")/tmux-spawn" "$@"
SH
chmod +x "$fakebin/tmux"
export FM_CONTROL_LAUNCH_WAIT=3
: > "$FM_FAKE_LAUNCH_LOG"
echo "keep this edit" > "$scratch/worktree/uncommitted"
echo "done [at=123]: tested" >> "$FM_HOME/state/demo.status"
log="$FM_HOME/data/demo/session.log"
"${tool[@]}" close missing
if "${tool[@]}" close ../demo 2>/dev/null; then exit 1; fi
AI_KIT_CLOSE_OFFSET=0 "${tool[@]}" close demo --reason failed
[ ! -e "$log" ]
AI_ORCHESTRATE_HOME="$FM_HOME" python3 "$support/orchestration/orchestrate.py" close demo --reason $'review\nready'
"${tool[@]}" close demo
[ "$(wc -l < "$log")" -eq 1 ]
[ "$(grep -Fxc 'kill-window -t =firstmate:=fm-demo' "$FM_HOME/tmux.log")" -eq 1 ]
[ ! -s "$fakebin/.spawn-window" ]
grep -Eq '^[0-9-]+T[0-9:]+Z reason=review ready ' "$log"
grep -Fq "worktree=$scratch/worktree branch=fm/demo HEAD=$(git -C "$scratch/worktree" rev-parse --short HEAD)" "$log"
grep -Fq 'lane=demo role=precision-coder assignment=1/precision-coder window=firstmate:fm-demo status=done [at=123]: tested' "$log"
python3 -c 'import os,sys; assert os.stat(sys.argv[1]).st_mode & 0o777 == 0o600' "$log"
for role in precision-coder chronicler; do
  "${tool[@]}" dispatch goal.1 demo "$role" -- --relaunch --harness codex --model fixture-model
  grep -Fxq fm-demo "$fakebin/.spawn-window"
  grep -Fxq 'keep this edit' "$scratch/worktree/uncommitted"
  : > "$FM_FAKE_LAUNCH_LOG"
  "${tool[@]}" close demo --reason 'done'
done
[ "$(grep -Fxc "new-window -d -t =firstmate -n fm-demo -c $scratch/worktree" "$FM_HOME/tmux.log")" -eq 2 ]
grep -Fq 'Continue as chronicler' "$FM_HOME/data/demo/launch-brief.md"
[ "$(wc -l < "$log")" -eq 3 ]
grep -Fq 'assignment=1/chronicler' "$log"
if command -v direnv >/dev/null && direnv version 2.33; then
  printf 'export AI_KIT_TEST_RECEIPT=leased\n' > "$scratch/original/.envrc"
  direnv allow "$scratch/original"
  cd "$scratch/worktree"
  bash "$support/orchestration/worker-env.sh" "$scratch/original" "$PWD" demo bash -c '[ "$AI_KIT_TEST_RECEIPT" = leased ]'
  rm .envrc
  printf 'export AI_KIT_TEST_RECEIPT=wrong\n' > .envrc
  if bash "$support/orchestration/worker-env.sh" "$scratch/original" "$PWD" demo true; then exit 1; fi
  grep -Fq 'Worker launch checks failed' "$FM_HOME/state/demo.status"
fi
echo 'First Mate native worker integration passed.'
