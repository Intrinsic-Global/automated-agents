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

# Symphony hook adapter. Each new coding workspace gets its own JJ/Git store,
# seeded with only the pinned source commit. Existing workspaces are never
# converted, removed, or reset; legacy shared-store workspaces fail closed.
# Usage: jj_workspace_adapter.sh create <workspace-path>

action=${1:-}
workspace=${2:-}
source_repo=${SYMPHONY_JJ_SOURCE_REPO:-}
source_revision=${SYMPHONY_JJ_SOURCE_REVISION:-symphony-staging}
workspace_root=${SYMPHONY_JJ_WORKSPACE_ROOT:-${SYMPHONY_WORKSPACE_ROOT:-}}
eligibility_script=${SYMPHONY_ELIGIBILITY_SCRIPT:-$script_dir/symphony_eligibility.py}

fail() {
  printf 'jj workspace adapter: %s\n' "$*" >&2
  exit 1
}

eligibility_check() {
  local phase=$1
  local output
  if ! output=$(python3 "$eligibility_script" check --issue "$issue" --phase "$phase" 2>&1); then
    printf '%s\n' "$output" >&2
    fail "eligibility $phase rejected $issue"
  fi
}

record_workspace_base() {
  local base=$1
  shift || true
  python3 "$eligibility_script" record-workspace \
    --issue "$issue" \
    --workspace "$workspace" \
    --staging-base "$base" "$@" >/dev/null
}

assert_workspace_recorded() {
  local pinned_base=$1
  local state_file="${SYMPHONY_STATE_DIR:-$SYMPHONY_WORKSPACES_ROOT/.symphony-state}/issues/$issue.json"
  [[ -f "$state_file" ]] || fail "existing JJ workspace has no provenance record; preserve it and reconcile explicitly: $workspace"
  local recorded_workspace
  recorded_workspace=$(python3 -c 'import json,sys; value=json.load(open(sys.argv[1], encoding="utf-8")); print(value.get("workspace") or "")' "$state_file") ||
    fail "existing workspace provenance record is unreadable: $state_file"
  [[ -n "$recorded_workspace" ]] || fail "existing JJ workspace is not pinned to an issue; preserve it and reconcile explicitly: $workspace"
  [[ "$recorded_workspace" == "$workspace" ]] ||
    fail "workspace provenance mismatch: recorded=$recorded_workspace actual=$workspace"
  local recorded_base
  recorded_base=$(python3 -c 'import json,sys; value=json.load(open(sys.argv[1], encoding="utf-8")); print(value.get("staging_base") or "")' "$state_file") ||
    fail "existing workspace base provenance is unreadable: $state_file"
  [[ "$recorded_base" == "$pinned_base" ]] ||
    fail "workspace pinned base changed: recorded=$recorded_base actual=$pinned_base"
}

check_expected_source() {
  [[ -f "$workspace/deps.edn" ]] || fail "expected Clojure repository is missing deps.edn: $workspace"
}

check_isolated_repo() {
  [[ ! -L "$workspace/.jj" && ! -L "$workspace/.jj/repo" ]] || fail "workspace JJ metadata must not be symlinked: $workspace"
  [[ -d "$workspace/.jj/repo" ]] ||
    fail "workspace uses a legacy shared JJ store; preserve it and create a fresh isolated workspace: $workspace"
  local remotes bookmarks
  remotes=$(jj --ignore-working-copy -R "$workspace" git remote list) || fail "cannot inspect workspace JJ remotes"
  [[ -z "$remotes" ]] || fail "isolated workspace has unexpected JJ remotes: $remotes"
  bookmarks=$(jj --ignore-working-copy -R "$workspace" bookmark list --all)
  if printf '%s\n' "$bookmarks" | rg -q '^(main|integration|symphony-staging|origin/|.*@origin:)'; then
    fail "isolated workspace exposes a protected or remote bookmark: $bookmarks"
  fi
  jj --ignore-working-copy -R "$workspace" log -r "symphony/$issue" --no-graph -T commit_id >/dev/null 2>&1 ||
    fail "isolated workspace is missing its issue bookmark symphony/$issue"
}

[[ "$action" == create ]] || fail "expected action 'create'"
[[ -n "$workspace" && "$workspace" == /* ]] || fail "workspace path must be absolute"
[[ -n "$source_repo" && "$source_repo" == /* ]] || fail "SYMPHONY_JJ_SOURCE_REPO must be absolute"
[[ -n "$workspace_root" && "$workspace_root" == /* ]] || fail "SYMPHONY_JJ_WORKSPACE_ROOT must be absolute"
command -v jj >/dev/null || fail "jj is required"

source_repo=$(cd "$source_repo" 2>/dev/null && pwd -P) || fail "source repo is unavailable"
workspace_root=$(mkdir -p "$workspace_root" && cd "$workspace_root" && pwd -P)
parent=$(dirname "$workspace")
mkdir -p "$parent"
parent=$(cd "$parent" && pwd -P)
workspace="$parent/$(basename "$workspace")"
issue=$(basename "$workspace")
[[ "$issue" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || fail "invalid issue workspace name: $issue"
cd "$parent"

case "$workspace/" in
  "$workspace_root/"*) ;;
  *) fail "workspace is outside configured workspace root: $workspace" ;;
esac

if [[ -e "$workspace" || -L "$workspace" ]]; then
  [[ ! -L "$workspace" ]] || fail "refusing symlink workspace path: $workspace"
  [[ -d "$workspace" ]] || fail "workspace path exists and is not a directory: $workspace"
  resolved_workspace=$(cd "$workspace" 2>/dev/null && pwd -P) || fail "workspace path cannot be resolved: $workspace"
  case "$resolved_workspace/" in
    "$workspace_root/"*) ;;
    *) fail "resolved workspace is outside configured workspace root: $resolved_workspace" ;;
  esac
  if [[ -e "$workspace/.jj" ]]; then
    jj --ignore-working-copy -R "$workspace" root >/dev/null 2>&1 || fail "existing .jj data is not a usable jj workspace: $workspace"
    check_expected_source
    check_isolated_repo
    existing_base=$(jj --ignore-working-copy -R "$workspace" log -r 'symphony-base' --no-graph -T commit_id)
    assert_workspace_recorded "$existing_base"
    record_workspace_base "$existing_base"
    eligibility_check resume
    exit 0
  fi
  [[ -z "$(find "$workspace" -mindepth 1 -maxdepth 1 -print -quit)" ]] || fail "refusing to initialize non-empty existing path: $workspace"
  rmdir "$workspace"
fi

eligibility_check dispatch
staging_base=$(jj --ignore-working-copy -R "$source_repo" log -r "$source_revision" --no-graph -T commit_id)
[[ "$staging_base" =~ ^[0-9a-f]{40}$ ]] || fail "could not resolve a pinned staging base from $source_revision"
source_git=$(jj --ignore-working-copy -R "$source_repo" git root) || fail "cannot locate source Git object store"
seed_root="$workspace_root/.symphony-seeds"
mkdir -p "$seed_root"
seed_repo="$seed_root/$issue.git"
[[ ! -e "$seed_repo" && ! -L "$seed_repo" ]] || fail "isolated seed already exists; preserve it and reconcile explicitly: $seed_repo"
git init --bare -q "$seed_repo"
git -C "$seed_repo" fetch --no-tags "$source_git" "$staging_base:refs/heads/symphony-base" >/dev/null
jj git clone --no-colocate --branch symphony-base "$seed_repo" "$workspace" >/dev/null
jj -R "$workspace" bookmark create symphony-base --revision 'symphony-base@origin' >/dev/null
jj -R "$workspace" git remote remove origin >/dev/null
jj -R "$workspace" bookmark create "symphony/$issue" --revision symphony-base >/dev/null
check_expected_source
check_isolated_repo
record_workspace_base "$staging_base" --fresh

printf 'Created local jj workspace %s from %s\n' "$workspace" "$source_repo"
