#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)
env_file=${SYMPHONY_ENV_FILE:-$script_dir/../.env}
if [[ -f "$env_file" ]]; then
  set -a
  # shellcheck disable=SC1090
  source "$env_file"
  set +a
fi

# Export an issue candidate from its isolated coding JJ store into the Git
# producer checkout expected by the reviewer and staging gate.
# Usage: jj_export_candidate.sh <issue-identifier> <candidate-workspace>

issue=${1:?usage: jj_export_candidate.sh <issue-identifier>}
candidate_workspace=${2:-}
bookmark="symphony/$issue"
producer_root=${SYMPHONY_PRODUCER_ROOT:-${SYMPHONY_WORKSPACES_ROOT:-$HOME/.local/share/symphony/workspaces}/producers}

[[ "$issue" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || {
  printf 'jj export: invalid issue identifier: %s\n' "$issue" >&2
  exit 1
}
[[ -n "$candidate_workspace" && "$candidate_workspace" == /* && -d "$candidate_workspace/.jj/repo" &&
   ! -L "$candidate_workspace" && ! -L "$candidate_workspace/.jj" && ! -L "$candidate_workspace/.jj/repo" ]] || {
  printf 'jj export: candidate workspace must be an isolated repo-local JJ workspace: %s\n' "$candidate_workspace" >&2
  exit 1
}
candidate_workspace=$(cd "$candidate_workspace" 2>/dev/null && pwd -P) || {
  printf 'jj export: candidate workspace path cannot be resolved\n' >&2
  exit 1
}
[[ "$(basename "$candidate_workspace")" == "$issue" ]] || {
  printf 'jj export: workspace issue does not match candidate issue: %s != %s\n' "$(basename "$candidate_workspace")" "$issue" >&2
  exit 1
}

git_repo=$(jj --ignore-working-copy -R "$candidate_workspace" git root) || {
  printf 'jj export: isolated candidate Git object store is unavailable: %s\n' "$candidate_workspace" >&2
  exit 1
}

if ! commit=$(jj --ignore-working-copy -R "$candidate_workspace" log -r "$bookmark" --no-graph -T commit_id 2>/dev/null); then
  printf 'jj export: no %s bookmark; candidate is not ready for review\n' "$bookmark" >&2
  exit 1
fi
[[ "$commit" =~ ^[0-9a-f]{40}$ ]] || {
  printf 'jj export: invalid commit for %s: %s\n' "$bookmark" "$commit" >&2
  exit 1
}
remotes=$(jj --ignore-working-copy -R "$candidate_workspace" git remote list)
[[ -z "$remotes" ]] || {
  printf 'jj export: refusing candidate workspace with remotes: %s\n' "$remotes" >&2
  exit 1
}

producer="$producer_root/$issue"
mkdir -p "$producer"
[[ -d "$producer/.git" ]] || git init -q "$producer"

git -C "$producer" fetch --no-tags "$git_repo" "+$commit:refs/heads/$bookmark"
exported=$(git -C "$producer" rev-parse "refs/heads/$bookmark")
[[ "$exported" == "$commit" ]] || {
  printf 'jj export: producer branch mismatch: %s != %s\n' "$exported" "$commit" >&2
  exit 1
}

eligibility_script=${SYMPHONY_ELIGIBILITY_SCRIPT:-$script_dir/symphony_eligibility.py}
python3 "$eligibility_script" record-candidate --issue "$issue" --candidate "$commit" >/dev/null

printf 'Exported %s -> %s (%s)\n' "$bookmark" "$producer" "$commit"
