#!/usr/bin/env bash
# Exercise public commands using a real upstream clone and disposable local repositories.
set -euo pipefail
support=$(cd -P "$(dirname "$0")/.." && pwd)
kit=${AI:-"$support/../bin/ai"}
[ -x "$kit" ] || kit="$support/../ai"
export AI_FIRSTMATE_SOURCE=${AI_FIRSTMATE_SOURCE:-"${XDG_DATA_HOME:-$HOME/.local/share}/firstmate"}
[ -d "$AI_FIRSTMATE_SOURCE/.git" ] || { echo "Set AI_FIRSTMATE_SOURCE to run this integration test." >&2; exit 77; }
scratch=$(mktemp -d "${TMPDIR:-/tmp}/ai-kit-fleet-cli.XXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
export AI_ORCHESTRATE_HOME="$scratch/private fleet" XDG_DATA_HOME="$scratch/data"
unset PONYTAIL_DIR
mkdir -p "$scratch/other"
for repo in "$scratch/repo.one" "$scratch/other/repo.one"; do
  git init -q "$repo"
  git -C "$repo" -c user.name=test -c user.email=test@example.invalid -c commit.gpgsign=false commit -q --allow-empty -m init
done

"$kit" orchestrate prepare
bundled=$(cat "$support/ponytail/AGENTS.md")
[[ "$bundled" == '# Ponytail'* ]]
for brief in brief-include.md branch-prompt-include.md; do
  [[ $(cat "$AI_ORCHESTRATE_HOME/config/$brief") == *"$bundled"* ]]
done
mkdir -p "$XDG_DATA_HOME/ponytail"
echo 'Local Ponytail checkout.' > "$XDG_DATA_HOME/ponytail/AGENTS.md"
"$kit" orchestrate prepare
grep -Fxq 'Local Ponytail checkout.' "$AI_ORCHESTRATE_HOME/config/brief-include.md"
export PONYTAIL_DIR="$scratch/custom ponytail"
if "$kit" orchestrate prepare 2>"$scratch/error"; then exit 1; fi
grep -Fq "$PONYTAIL_DIR/AGENTS.md" "$scratch/error"
mkdir -p "$PONYTAIL_DIR"
echo 'Reusable test instructions.' > "$PONYTAIL_DIR/AGENTS.md"
printf '\nLocal note.\n' >> "$AI_ORCHESTRATE_HOME/config/brief-include.md"
"$kit" orchestrate enroll "$scratch/repo.one"
"$kit" orchestrate enroll "$scratch/repo.one"
if "$kit" orchestrate enroll "$scratch/other/repo.one"; then exit 1; fi
"$kit" orchestrate enroll "$scratch/other/repo.one" --name second
[ "$(wc -l < "$AI_ORCHESTRATE_HOME/data/projects.md")" -eq 2 ]
[ "$(cd -P "$AI_ORCHESTRATE_HOME/projects/repo.one" && pwd)" = "$(cd -P "$scratch/repo.one" && pwd)" ]
grep -q '^Local note\.$' "$AI_ORCHESTRATE_HOME/config/brief-include.md"
[ "$(grep -c '^Reusable test instructions\.$' "$AI_ORCHESTRATE_HOME/config/brief-include.md")" -eq 1 ]
"$kit" orchestrate goal task-a --minutes 60
"$kit" orchestrate status task-a | grep -q task-a
[ -z "$(git -C "$scratch/repo.one" status --porcelain)" ]
echo 'Orchestration CLI checks passed.'
