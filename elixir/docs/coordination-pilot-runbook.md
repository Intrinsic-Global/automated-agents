# LLM coordination pilot runbook

This runbook covers one restricted pilot of the experimental Symphony coordinator. It does not
qualify production use, reviewer independence, staging, integration, or publication. Keep
`coordination.enabled: false` except for the pilot host and pilot issue.

## Local compatibility snapshot

On 2026-11-21, the Codex CLI available in the implementation environment reported version `0.171.0`.
`codex app-server generate-json-schema --experimental` produced
`codex_app_server_protocol.schemas.json` with SHA-256
`fe3f0cc67ec5f581743c802ee6e1369c32328d24f91faf4c6f5c697935db642c`. The generated schema declares
`thread/start`, `thread/resume`, `turn/start`, `turn/interrupt`, `turn/steer`, and
`item/tool/requestUserInput`.

This is a local schema snapshot only: it does not prove the configured Symphony host uses this
binary, that the live app-server completes those exchanges, or that the launcher enforces the
intended OS boundary. In this environment `CODEX_BIN` is unset in the shell, `.env.example` points
to `$HOME/.local/bin/codex`, and `~/sandbox/codex` cannot be runtime-checked because its referenced
`blwrap-args.sh` helper is absent. Do not use this snapshot as pilot-host qualification evidence.

The local `codex sandbox -- sh -c 'printf sandbox-smoke-ok'` check failed with
`app-server socket directory must be a user-owned directory with mode 0700`. Inspection showed
`/tmp/codex-daemon-1000` is a read-only tmpfs mount with mode `000` in this execution environment.
This matches the nested-sandbox failure documented in
[openai/codex issue 53799](https://github.com/openai/codex/issues/53799). The reproduction there
explains that an enclosing Codex sandbox masks this shared daemon directory and an inner Codex
sandbox then rejects its mode. The local result therefore does not establish that the deployment
host's launcher or permissions are broken; Codex 0.171.0 and the target launcher have not been
tested outside this enclosing sandbox. Do not chmod or unmask the socket directory. Re-run the
smoke check from the actual pilot host's ordinary operator shell, outside a Codex-managed sandbox,
and record that host's mount and permission evidence. If the same error occurs there, treat it as a
host compatibility blocker and leave coordination disabled.

## Pilot boundary

- Use one fresh, non-critical Linear issue that is already eligible for the coding lane. Do not use
  a production incident, protected operation, deployment, custody change, or issue requiring
  publication.
- Use a fresh disposable repository/workspace under the configured Symphony workspace root. Do not
  adopt an existing interactive agent workspace or share its writable JJ store.
- Use credentials already authorised for that coding task. The coordinator itself must run in its
  separate empty planner workspace and private Codex home, with no repository write tools, tracker
  write credentials, staging credentials, or publication credentials.
- The planner launch disables shell, unified-exec, app, browser and MCP tools; it also receives a
  minimal child-process environment with the private Codex home and only the executable/search-path,
  locale and temporary-directory values needed to start Codex. Host credentials are not inherited.
- Confirm the actual launcher, child-process environment, writable mounts, Codex sandbox, and JJ
  store boundary on the target host. If those boundaries cannot be demonstrated, restrict the pilot
  to an unprivileged disposable repository and make no protected-ref isolation claim.
- Keep independent review and all staging/integration/publication gates in their existing lanes.
  This pilot does not authorize any bookmark movement.

## Configure

1. Record the Symphony source revision and host configuration revision used for the pilot.
2. Run a host-side preflight before enabling coordination. Do not run this from inside a coding
   workspace or save its output in public evidence:

   ```bash
   : "${SYMPHONY_COORDINATION_WORKSPACE:?set a dedicated planner workspace}"
   : "${SYMPHONY_COORDINATION_CODEX_HOME:?set a private planner Codex home}"
   : "${SYMPHONY_COORDINATION_STATE_ROOT:?set a private coordination state root}"
   : "${SYMPHONY_JJ_SOURCE_REPO:?set the qualified source JJ repository}"
   test -d "$SYMPHONY_COORDINATION_WORKSPACE"
   test -d "$SYMPHONY_COORDINATION_CODEX_HOME"
   test -d "$(dirname "$SYMPHONY_COORDINATION_STATE_ROOT")"
   test -d "$SYMPHONY_JJ_SOURCE_REPO/.jj"
   command -v bwrap >/dev/null
   command -v jj >/dev/null
   "${CODEX_BIN:-codex}" --version
   if [[ "${CODEX_BIN:-}" == */sandbox/codex ]]; then
     test -r "$(dirname "$CODEX_BIN")/blwrap-args.sh"
   fi
   schema_dir=$(mktemp -d)
   "${CODEX_BIN:-codex}" app-server generate-json-schema --experimental --out "$schema_dir"
   sha256sum "$schema_dir/codex_app_server_protocol.schemas.json"
   rm -rf "$schema_dir"
   ```

   Confirm the planner workspace is empty, the planner Codex home and state root are outside all
   source and coding workspaces, and the launcher’s effective writable mounts match the intended
   pilot boundary. Record the Codex version and schema digest in private host evidence. If any
   required path or command is unavailable, leave coordination disabled.
   When using `~/sandbox/codex`, verify the installed wrapper and its argument helper are from the
   same deployment. The wrapper must mount the `CODEX_HOME` supplied by Symphony as the planner's
   private home; it must not substitute the operator's normal Codex home.
3. Create a new empty planner workspace outside all source repositories and coding workspaces. Create
   a separate private Codex home for the planner. Authenticate it only as required to run Codex; do
   not copy tracker, reviewer, staging, or publication credentials into it.
4. Set host environment variables for `SYMPHONY_COORDINATION_WORKSPACE`,
   `SYMPHONY_COORDINATION_CODEX_HOME`, and `SYMPHONY_COORDINATION_STATE_ROOT`. Keep the state root
   private and outside source repositories. Do not add secrets to `WORKFLOW.md`.
5. In the host-owned pilot `WORKFLOW.md`, enable coordination and set conservative limits, for
   example:

   ```yaml
   coordination:
     enabled: true
     planner_workspace: $SYMPHONY_COORDINATION_WORKSPACE
     planner_codex_home: $SYMPHONY_COORDINATION_CODEX_HOME
     state_root: $SYMPHONY_COORDINATION_STATE_ROOT
     max_decisions_per_assignment: 4
     max_consecutive_no_progress: 1
     max_review_cycles: 1
     max_agent_executions: 3
     max_tokens_per_decision: 4000
     max_concurrent_decisions: 1
     max_active_age_ms: 21600000
   ```

   Keep the existing tracker labels, state routing, coding workflow, and candidate checks. Do not
   broaden eligible projects or issue labels to make the pilot easier to dispatch.
6. Validate configuration and run the existing deterministic coordination tests before starting the
   host. Start only the intended coding lane and confirm the planner workspace and Codex home resolve
   to the dedicated paths.

## Run one assignment

1. Put exactly one approved pilot issue into the existing coding lane. Record its Linear ID, allowed
   scope, acceptance criteria, repository, workspace, and base revision before dispatch.
2. Observe the normal coding worker and wait for it to terminate. A planner decision must not start a
   second worker while the first worker remains active.
3. Confirm Symphony independently verified the candidate commit, tree, base ancestry, clean worktree,
   and workspace containment. An agent's structured result alone is not sufficient.
4. Inspect the durable coordination action and its context digest, refreshed Linear state, policy
   validation, planner execution identity, and result. Planner failure or stale Linear state must
   leave the assignment blocked without dispatch.
5. If the decision is `continue`, confirm it uses the ordinary bounded coding continuation and
   retains the same assignment/workspace policy. If it is `request_review`, confirm the issue already
   satisfies the configured review state and labels and let the existing reviewer lane handle it. A
   coordinator decision is not review approval. If it is `block`, preserve the blocker and evidence.
6. Stop after the configured limit or one review handoff. Do not manually change protected refs or
   promote a candidate as part of this pilot.

For an abnormal worker exit, the planner can only choose `continue` or `block`. A continuation uses
the existing failure retry budget and backoff. If that retry cannot be scheduled, the action is
recorded as blocked; the coordinator cannot turn a failed or unverified run into a review handoff.

## Reconcile and roll back

- For an interrupted planner or worker, inspect the per-assignment coordination journal, action
  status, active worker registry, workspace, and Linear state before restarting. Do not replay an
  action whose dispatch outcome is uncertain.
- On host restart, Symphony blocks a fresh dispatch when an `intent`, `dispatched`, or `uncertain`
  coordination action has no matching in-memory continuation identity. It records an uncertain
  outcome and quarantines the assignment workspace for operator reconciliation. Do not clear that
  quarantine or mark the action complete until the prior worker and its effects are identified.
- After confirming no prior worker remains and reconciling its workspace and external effects, close
  the action as blocked with an operator reason and evidence reference:

  ```bash
  mix coordination.reconcile --assignment LINEAR_ISSUE_ID --action ACTION_ID \
    --reason "Inspected prior worker and reconciled its workspace effects" \
    --evidence "private-evidence:recovery-record"
  ```

  This command cannot mark an action completed or clear the workspace quarantine. Run the existing
  lane eligibility preflight and quarantine-clear procedure separately before allowing another run.
- Disable coordination in the host workflow and restart the service to stop new planner evaluations.
  Drain or stop any active coding worker through the existing operational procedure. Retain the
  coordination state root, worker logs, candidate workspace, and Linear issue for diagnosis; do not
  clean or reset the workspace as rollback.
- Report missing or unverifiable evidence explicitly. Do not treat local simulation, a planner
  rationale, or a worker claim as an external acceptance receipt.

## Pilot exit criteria

The pilot is a successful demonstration only if the same issue can be traced through fresh Linear
reads, bounded coordinator context, a valid decision, deterministic policy validation, durable
action intent, one existing worker path, and independently verified candidate identity, without
expanding authority. Record the actual host boundary evidence and any failure/recovery observations.
This does not complete V1: live specialist delegation, a complete reviewer-finding → repair → fresh
review → staging cycle, crash-injection coverage on the deployed host, and an independently qualified
end-to-end pilot remain outstanding. Specialist delegation is implemented with role-restricted
durable message routing and deterministic tests: the recipient returns an unverified structured
report, its lane parks, and the originating coordinator evaluates the report before any follow-up.
For rework, bounded recent Linear comments are included in the coding prompt as untrusted task data;
that routing has deterministic coverage but has not been qualified in a live review/repair cycle.
