#!/usr/bin/env bash
set -euo pipefail

action=${1:-}
workspace=${2:-}
issue=$(basename "${workspace:-}")
source_repo=${SYMPHONY_JJ_SOURCE_REPO:-}
workspace_root=${SYMPHONY_JJ_WORKSPACE_ROOT:-${SYMPHONY_WORKSPACE_ROOT:-}}
source_revision=${SYMPHONY_JJ_SOURCE_REVISION:-@-}
eligibility_script=${SYMPHONY_ELIGIBILITY_SCRIPT:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)/symphony_eligibility.py}

fail() {
  printf 'prf-dev workspace adapter: %s\n' "$*" >&2
  exit 1
}

eligibility_check() {
  local phase=$1 output
  if ! output=$(python3 "$eligibility_script" check --issue "$issue" --phase "$phase" 2>&1); then
    printf '%s\n' "$output" >&2
    fail "eligibility $phase rejected $issue"
  fi
}

record_workspace_base() {
  local base=$1 fresh=${2:-}
  local -a args=(--issue "$issue" --workspace "$workspace" --staging-base "$base")
  [[ "$fresh" == fresh ]] && args+=(--fresh)
  python3 "$eligibility_script" record-workspace "${args[@]}" >/dev/null
}

[[ "$action" == create ]] || fail "expected action 'create'"
[[ "$issue" == PRO-106 ]] || fail "this workflow only accepts PRO-106"
[[ -n "$workspace" && "$workspace" == /* ]] || fail 'workspace path must be absolute'
[[ -n "$source_repo" && "$source_repo" == /* ]] || fail 'SYMPHONY_JJ_SOURCE_REPO must be absolute'
[[ -n "$workspace_root" && "$workspace_root" == /* ]] || fail 'SYMPHONY_JJ_WORKSPACE_ROOT must be absolute'
command -v jj >/dev/null || fail 'jj is required'

source_repo=$(cd "$source_repo" 2>/dev/null && pwd -P) || fail "source repository is unavailable: $source_repo"
[[ -f "$source_repo/pyproject.toml" ]] || fail "expected prf-dev pyproject.toml is missing: $source_repo"
[[ -f "$source_repo/src/prf_dev/integration.py" ]] || fail "Python JJ integration guard is missing: $source_repo"
[[ ! -L "$source_repo/.jj" && ! -L "$source_repo/.jj/repo" ]] || fail 'source JJ metadata must not be symlinked'
jj --ignore-working-copy -R "$source_repo" root >/dev/null 2>&1 || fail "source is not a usable JJ repository: $source_repo"
remote=$(jj --ignore-working-copy -R "$source_repo" git remote list | awk '$1 == "origin" { print $2 }')
[[ "$remote" == https://github.com/protocol-robustness/prf-dev.git ]] || fail "unexpected prf-dev origin: ${remote:-missing}"

workspace_root=$(mkdir -p "$workspace_root" && cd "$workspace_root" && pwd -P)
parent=$(dirname "$workspace")
mkdir -p "$parent"
parent=$(cd "$parent" && pwd -P)
workspace="$parent/$(basename "$workspace")"
case "$workspace/" in
  "$workspace_root/"*) ;;
  *) fail "workspace is outside configured workspace root: $workspace" ;;
esac

if [[ -e "$workspace" || -L "$workspace" ]]; then
  [[ ! -L "$workspace" && -d "$workspace" ]] || fail "refusing unsafe existing workspace path: $workspace"
  resolved_workspace=$(cd "$workspace" && pwd -P) || fail "workspace path cannot be resolved: $workspace"
  [[ "$resolved_workspace" == "$workspace" ]] || fail "workspace path resolves elsewhere: $resolved_workspace"
  if [[ -e "$workspace/.jj" ]]; then
    [[ ! -L "$workspace/.jj" && ! -L "$workspace/.jj/repo" ]] || fail 'workspace JJ metadata must not be symlinked'
    jj --ignore-working-copy -R "$workspace" root >/dev/null 2>&1 || fail "existing workspace has unusable JJ data: $workspace"
    [[ -f "$workspace/src/prf_dev/integration.py" ]] || fail "existing workspace is not based on prf-dev: $workspace"
    [[ -d "$workspace/.jj/repo" ]] || fail "existing workspace uses the shared prf-dev JJ store; preserve it and create a fresh isolated workspace: $workspace"
    remote_list=$(jj --ignore-working-copy -R "$workspace" git remote list)
    [[ -z "$remote_list" ]] || fail "isolated workspace has unexpected JJ remotes: $remote_list"
    jj --ignore-working-copy -R "$workspace" log -r symphony-base --no-graph -T commit_id >/dev/null || fail 'isolated workspace is missing its pinned base bookmark'
    jj --ignore-working-copy -R "$workspace" log -r "symphony/$issue" --no-graph -T commit_id >/dev/null || fail 'isolated workspace is missing its issue bookmark'
    existing_base=$(jj --ignore-working-copy -R "$workspace" log -r symphony-base --no-graph -T commit_id)
    local_bookmarks=$(jj --ignore-working-copy -R "$workspace" bookmark list --all)
    if printf '%s\n' "$local_bookmarks" | rg -q '^(main|integration|agent-c-staging|symphony-staging|origin/|.*@origin:)'; then
      fail "isolated workspace exposes a protected or remote bookmark: $local_bookmarks"
    fi
    state_file="${SYMPHONY_STATE_DIR:-$SYMPHONY_WORKSPACES_ROOT/.symphony-state}/issues/$issue.json"
    [[ -f "$state_file" ]] || fail "existing workspace has no provenance record; preserve it and reconcile explicitly: $workspace"
    recorded_base=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("staging_base") or "")' "$state_file") || fail "workspace provenance is unreadable: $state_file"
    [[ "$recorded_base" == "$existing_base" ]] || fail "workspace pinned base changed: recorded=$recorded_base actual=$existing_base"
    record_workspace_base "$existing_base"
    eligibility_check resume
    exit 0
  fi
  [[ -z "$(find "$workspace" -mindepth 1 -maxdepth 1 -print -quit)" ]] || fail "refusing to initialize non-empty path: $workspace"
  rmdir "$workspace"
fi

eligibility_check dispatch
base=$(jj --ignore-working-copy -R "$source_repo" log --no-graph -r "$source_revision" -T commit_id) || fail "could not resolve prf-dev base revision $source_revision"
[[ "$base" =~ ^[0-9a-f]{40}$ ]] || fail "invalid prf-dev base commit: $base"
source_git=$(jj --ignore-working-copy -R "$source_repo" git root) || fail 'cannot locate source prf-dev Git object store'
seed_root="$workspace_root/.symphony-seeds"
mkdir -p "$seed_root"
seed_repo="$seed_root/$issue.git"
[[ ! -e "$seed_repo" && ! -L "$seed_repo" ]] || fail "isolated seed already exists; preserve it and reconcile explicitly: $seed_repo"
git init --bare -q "$seed_repo"
git -C "$seed_repo" fetch --no-tags "$source_git" "$base:refs/heads/symphony-base" >/dev/null
jj git clone --no-colocate --branch symphony-base "$seed_repo" "$workspace" >/dev/null
jj -R "$workspace" bookmark create symphony-base --revision 'symphony-base@origin' >/dev/null
jj -R "$workspace" git remote remove origin >/dev/null
jj -R "$workspace" bookmark create "symphony/$issue" --revision symphony-base >/dev/null
[[ -f "$workspace/src/prf_dev/integration.py" ]] || fail "created workspace is missing the Python JJ integration guard: $workspace"
[[ -d "$workspace/.jj/repo" ]] || fail "created workspace is not using an isolated JJ store: $workspace"
[[ -z "$(jj --ignore-working-copy -R "$workspace" git remote list)" ]] || fail 'created isolated workspace still has a remote'
local_bookmarks=$(jj --ignore-working-copy -R "$workspace" bookmark list --all)
if printf '%s\n' "$local_bookmarks" | rg -q '^(main|integration|agent-c-staging|symphony-staging|origin/|.*@origin:)'; then
  fail "created isolated workspace exposes a protected or remote bookmark: $local_bookmarks"
fi
record_workspace_base "$base" fresh
eligibility_check resume
printf 'Created local prf-dev JJ workspace %s from %s at %s\n' "$workspace" "$source_repo" "$base"
