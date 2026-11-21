---
tracker:
  kind: linear
  provider:
    project_slug: "researcher-challenges-v0-dfe8a65db477"
    api_key: $LINEAR_API_KEY
  required_labels:
    - symphony-pilot
    - symphony-pilot-review
  active_states:
    - In Review
  terminal_states:
    - Done
    - Canceled
    - Cancelled
    - Duplicate
polling:
  interval_ms: 15000
workspace:
  root: $SYMPHONY_WORKSPACE_ROOT
  cleanup_on_terminal: false
hooks:
  timeout_ms: 3600000
  after_create: |
    set -eu
    $SYMPHONY_ELIXIR_ROOT/scripts/repo_review_checkout.sh init "$PWD"
    test "$(git rev-parse --is-inside-work-tree)" = true
  before_run: |
    set -eu
    $SYMPHONY_ELIXIR_ROOT/scripts/repo_review_checkout.sh before "$PWD"
  after_run: |
    set -eu
    if [ -f ./review-decision.json ]; then
      $SYMPHONY_ELIXIR_ROOT/scripts/review_decision_record.sh ./review-decision.json
    fi
    $SYMPHONY_ELIXIR_ROOT/scripts/review_attempt_finish.sh
    if [ -f ./review-decision.json ]; then
      SYMPHONY_REPO_CONFIG=$SYMPHONY_ELIXIR_ROOT/symphony-repos.json \
        python3 $SYMPHONY_ELIXIR_ROOT/symphony-stage-reviewed.py ./review-decision.json
    fi
agent:
  max_concurrent_agents: 1
  max_turns: 1
  max_continuation_retries: 0
codex:
  turn_timeout_ms: 720000
  max_tool_calls_per_turn: 30
  max_tokens_per_turn: 100000
  command: $CODEX_BIN --config 'model="gpt-6-luna"' --config model_reasoning_effort=medium app-server
  approval_policy: never
  stall_timeout_ms: 3900000
  thread_sandbox: workspace-write
  turn_sandbox_policy:
    type: workspaceWrite
    writableRoots:
      - $SYMPHONY_CURRENT_WORKSPACE
    readOnlyAccess:
      type: fullAccess
    networkAccess: false
---

# Researcher Challenges independent reviewer — {{ issue.identifier }}

Issue: {{ issue.identifier }} — {{ issue.title }}
Description: {{ issue.description }}

You are the independent reviewer. You cannot approve your own work. Do not modify the candidate source, do not merge, deploy, publish, broadcast, or change authority. Write only `review-decision.json` in this workspace.

## Repository scope

The host configuration is `$SYMPHONY_ELIXIR_ROOT/symphony-repos.json` (schema `symphony-repo-scopes.v1`). Resolve this issue with:

```bash
python3 $SYMPHONY_ELIXIR_ROOT/scripts/repo_config.py --issue {{ issue.identifier }} --field name
python3 $SYMPHONY_ELIXIR_ROOT/scripts/repo_config.py --issue {{ issue.identifier }} --field scopes
python3 $SYMPHONY_ELIXIR_ROOT/scripts/repo_config.py --issue {{ issue.identifier }} --field validation
```

The `before_run` hook fetches `refs/remotes/producer/{{ issue.identifier }}` from the configured producer checkout. Verify `git rev-parse HEAD` equals that ref. Also read the latest Codex Workpad, if one exists, and extract the candidate SHA it names. A missing Workpad is not by itself a blocker when the producer ref and issue evidence pin the candidate. If a Workpad names a candidate and `HEAD` differs, the handoff is stale: do not approve, move the issue back to In Progress, keep `symphony-pilot`, and remove `symphony-pilot-review`.

## Review requirements

1. Verify the exact candidate SHA, base SHA, repository identity and changed paths against the configured scope.
2. Inspect the issue's direct sub-issues. When reviewing a parent, read every child's full description, acceptance criteria, comments and blockers; verify the candidate and workpad against each child with a child-by-child evidence checklist. Do not require separate parent prose when the child tasks define the scope.
3. Inspect the committed diff for correctness, fail-closed behavior, scope drift, generated artifacts, and any deployment/publishing/authority side effect.
4. Run the configured validation commands in this checkout, plus any focused tests needed for the acceptance criteria. Record exact commands, pass/fail counts and exit status.
5. Check cross-repository dependencies and pinned revisions named by the issue or its children. A mismatched or unavailable dependency is a blocker; do not substitute. For a parent, do not approve while any child acceptance item is unverified or any required child prerequisite remains unresolved.
6. Keep limitations explicit. Do not claim public-chain, production, governance or owner approval that you did not independently observe.

If the reviewed issue is a parent, confirm that the host repository configuration has an explicit allowed-path scope for the aggregate candidate. Child descriptions define implementation intent and acceptance; they do not replace the host's path allowlist. If no scope is configured, treat this as a host blocker and do not write an approval decision.

## Outcomes

- **Code/document finding:** post a structured review with the exact failure and reproduction, remove only `symphony-pilot-review`, set the issue to `In Progress`, and stop.
- **Host/environment blocker:** post the exact missing item, remove both pilot labels, leave the issue `In Review`, and stop.
- **Independently accepted:** write `review-decision.json` as the last step with exactly:

```json
{"schema":"symphony-pilot-review-decision.v1","issue":"{{ issue.identifier }}","verdict":"approved","candidate_sha":"<40 lowercase hex>","base_sha":"<40 lowercase hex>","reviewed_tests":["<exact command>"],"finding":"<substantive independent finding>"}
```

Leave the issue `In Review`. The host `after_run` hook runs the fast candidate screen and queues the approved candidate; it does not move `symphony-staging`, create an accepted staging receipt, or mark the issue Done. The operator batch-qualification command combines compatible candidates, runs configured full validation once, and only then advances `symphony-staging`, records accepted receipts, and marks those issues Done. Integration promotion remains separate.

For a parent issue, the approved decision must establish that every direct child's acceptance criteria are met. The required final state is that all direct child issues and then the parent are `Done`, after the combined candidate passes host staging qualification. Do not represent open, canceled, or duplicate children as completed work.
