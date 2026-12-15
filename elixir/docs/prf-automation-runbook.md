# PRF Symphony operator runbook

This runbook describes the PRF coding, review, and staging path. It assumes the host has the
configured JJ repositories, repo scopes, workspace roots, `bb`, `jj`, Git, Python 3, and Linear
credentials. Interactive/JJQ work owns `agent-c-staging`; Symphony owns `symphony-staging`. Their
writers must not move the other lane's bookmark.

## Choose work and workspace scope

- Use one Linear issue and one Symphony workspace for an independent change that can be reviewed
  and accepted by itself.
- Use a parent issue as the assignment when its child tasks share implementation context or must be
  accepted as one unit. The parent workflow treats the child acceptance criteria as its scope and
  expects child evidence in the handoff.
- Do not group unrelated issues only to reduce workspace count. A bundle is one candidate and one
  review/staging unit, so a blocker in one child blocks the bundle.
- Independent candidates can be reviewed concurrently and staged together when their combined
  changes are compatible. Each issue workspace is pinned to its creation base; the agent must not
  rebase it when staging moves.

## Start and monitor the lanes

1. Put the host repo config, JJ repo paths, workspace roots, and `LINEAR_API_KEY` in the local
   `.env` or export them in the launch shell. The checked-in launcher loads `.env` automatically.
2. Start the intended lane with a supported role name, for example `./symphony coding` or
   `./symphony reviewer`. The launcher runs the configured preflight and acquires the lane lock
   before starting Symphony; a failed preflight stops launch.
3. Coding hands off a committed candidate in Linear `In Review`. The reviewer independently checks
   that exact candidate. An approved decision is recorded in the pending queue before the host runs
   any candidate-controlled command; it does not yet change `symphony-staging` or mark the issue
   Done. Automatic `routine-source` candidates go directly to isolated qualification, while
   higher-risk profiles remain queued for operator-selected batch qualification.
4. Inspect current lane activity with `./scripts/agents-status`. A completed worker invocation is
   not evidence that an issue passed review or staging.

## Run the operator procedure with Codex

The operator steps below can be assigned to a Codex agent running on the configured PRF host. The
agent should use this runbook and the existing host commands as its procedure; no new daemon or
merge service is needed. Give it a bounded task such as:

> Advance eligible PRF candidates through staging qualification and prepare the next integration
> review using `docs/prf-automation-runbook.md`. Inspect the pending queue and relevant Linear issue
> scope, then select only a compatible batch whose combined behavior you can explain. Run the
> documented qualification command and verify its batch record and receipts before proceeding.
> Assemble the explicitly selected staging histories against the current `integration` target,
> resolve no conflicts by guessing, run the configured full validation on the exact assembled tree,
> and retain the required digest-bound evidence. Capture the pre-review staging-stability snapshot,
> create a fresh integration-review issue with the required labels and state, then prepare its
> manifest. Consume a fresh one-use promoter challenge with `symphony_integration_review.py authorize`
> before routing the issue through the existing integration-reviewer lane. If that authorization is
> unavailable, stop before routing and report the handoff needed. Otherwise monitor the host result.
> If review requests code changes, preserve the decision and evidence, create a linked coding repair
> issue in the affected PRF project with the `symphony-pilot` label, exact findings, and acceptance
> checks, and route it through the normal coding and review lanes. Wait for the repair candidate to
> pass review and staging qualification, then build
> and submit a fresh aggregate candidate under a new integration-review issue. Never reuse a stale
> manifest, candidate, decision, or authorization. Stop on host/environment blockers or after two
> repair cycles and report what needs intervention. Keep candidate, target, issue list, and evidence
> identities consistent throughout. Do not publish `main`.

The agent may execute the existing staging qualification command, create the integration review,
and route it only after the required promoter authorization is available. It must not treat a
reviewer approval as promoter authority. Promotion requires a valid, one-use
`integration-promoter` authorization bound to the exact candidate and current target; the
authorization must come from the configured trusted challenge process or an explicitly approved
host policy. If it is unavailable, stop before routing and report the handoff needed. Do not expose
the decrypted response or challenge state in the agent workspace or task transcript.

At the end, have Codex report the selected issues, source and target commits, validation commands
and evidence locations, review issue, promotion result (if authorized), and any reconciliation
needed. A successful command exit alone is not completion: verify the recorded refs, receipts, and
Linear states described below. This task can be rerun after a blocker only after inspecting retained
records and deciding whether it is safe to retry; never repeat a consumed authorization.

## Inspect and qualify pending candidates

Run these commands from `elixir/` in a shell with the host environment loaded:

```bash
python3 symphony-stage-reviewed.py --list-pending prf
```

Review each selected candidate's issue, changed paths, pinned base, and related Linear scope. Select
only candidates whose combined behavior is understood and compatible. The queue rejects exact path
overlaps, but different paths can still be semantically coupled. Use separate batches when in doubt.

Pass the complete explicit issue list; the command does not consume every queued candidate:

```bash
python3 symphony-stage-reviewed.py --qualify-pending prf PRO-123 PRO-124
```

The host locks the staging lane, rechecks candidate provenance and Linear state, combines selected
candidates with current `symphony-staging`, rejects conflicts, runs configured full validation once,
and advances only `symphony-staging` after validation succeeds. It writes a durable batch record
and per-candidate receipts. Linear issues move to Done only after accepted staging receipts are
written. This is **operator-selected batch qualification**, not automatic merge-per-issue.

Automatic `routine-source` staging additionally requires the host signing settings from
`.env.example`. The host first records the pending candidate, then runs configured candidate checks
on the reviewed source commit, formatting, and full validation on the combined staging tree inside
Bubblewrap, records one digest-bound execution artifact per command, and passes those receipts to
`prf-dev routine stage`. The signed routine record is verified against the exact staging result
before the staging bookmark moves and again afterward. Missing signer configuration, an unavailable
Bubblewrap namespace, failed validation, or a changed tree blocks staging. The sandbox receives no
inherited Symphony credentials, hides host `/home`, provides private disposable `/tmp` and `/run`
scratch filesystems, mounts the candidate workspace as its only writable host-backed project path at
`/workspace`, mounts the invoked check executable read-only, and masks configured host credential
files outside the hidden home. The host must provide the `/workspace` mountpoint (normally through
its image or launcher) and any toolchain caches outside the hidden home. For Clojure checks, set
`CLJ_TOOLS_JAR`, `CLJ_CONFIG` (with a `deps.edn` pointing `:mvn/local-repo` at the provisioned cache),
and `GITLIBS` to those host paths; the reduced environment forwards them. The signed artifact records
configured and executed argv, runner argv, exit status, timestamps, output, and the exact tree
tested; it is host evidence, not cryptographic process attestation. Production use still requires
independent verification of the deployed launcher and host boundary.

The qualification policy root, module SHA-256, and profile-set SHA-256 must be configured together.
The host verifies both digests before loading the module; an unpinned or changed policy fails closed
and does not fall back to host execution. Compute the pins with
`sha256sum "$PRF_DEV_QUALIFICATION_POLICY_ROOT/src/prf_dev/qualification.py" "$PRF_DEV_QUALIFICATION_POLICY_ROOT/policies/qualification-profiles.v1.json"`.
Profiles that do not permit automatic staging remain queued for operator-selected batch
qualification.

If conflict or validation fails, the pending records remain and staging is not advanced. Preserve
the logs and workspaces, resolve the underlying issue, and require a new reviewed candidate when
the candidate changes. If a failure occurs after staging advanced, inspect the batch record,
receipts, staging bookmark, and Linear state before retrying; do not blindly rerun qualification.

## Promote staging to integration

Integration must assemble the explicitly selected `agent-c-staging` and `symphony-staging` histories
into one candidate based on the current `integration` bookmark. Review and validate that exact
assembled candidate, including its combined commit range, before promotion. Create it in a temporary
JJ workspace, never in either staging workspace:

```bash
workspace_parent=$(mktemp -d /tmp/prf-integration-candidate.XXXXXX)
candidate_workspace="$workspace_parent/candidate"
jj -R "$PRF_JJ_REPO" workspace add --name "prf-integration-$(basename "$workspace_parent")" \
  --revision integration "$candidate_workspace"
jj -R "$candidate_workspace" new integration agent-c-staging symphony-staging \
  -m "Assemble reviewed staging streams for integration"
jj --ignore-working-copy -R "$candidate_workspace" log --no-graph -r @ -T commit_id
```

Record that exact candidate commit and resolve conflicts. Run the configured full validation against
the assembled candidate and retain its output outside the checkout. This is the required full gate
before `integration` moves, even when each interactive `jjq run` used only `bb backstop:fast` and
staging qualification already passed. The integration reviewer requires receipts for both
`bb validate` and `bb backstop` on this exact candidate; fast-check evidence alone cannot admit it.
Prepare a
`prf-dev.staging-admission.v1` aggregate record binding that candidate, current integration target,
ordered commit range, selected Linear issues, and digest-bound passing validation receipts. The
integration reviewer will refuse to launch without that record. Then prepare a dedicated
integration-review issue naming the candidate and all included issues. Before routing it to
Symphony, pin the candidate, target, and qualification record in an immutable host manifest:

The staging record follows `../../../prf-dev/schemas/staging-admission.v1.json`. Its `source_commit` and
`source_tree` are the assembled candidate; its `target_commit` and `target_tree` are the current
integration base; `included_commits` is the exact ordered range from target to candidate; and
`issues` lists each included Linear issue once. `validation_evidence` contains one entry per required
command, each with `status: passed`, the exact candidate tree, the command string, an absolute log
path outside the checkout, and that log's SHA-256. The reviewer host rechecks those files and
digests immediately before promotion.

Pin the candidate, target, and qualification record in an immutable host manifest first:

```bash
python3 "$SYMPHONY_ELIXIR_ROOT/scripts/symphony_integration_review.py" prepare \
  --repo "$PRF_JJ_REPO" \
  --issue PRO-900 \
  --source-commit <assembled-candidate-commit> \
  --target-ref integration \
  --staging-record /path/to/aggregate-staging-admission.json \
  --issues PRO-123 PRO-124
```

Capture the staging-stability snapshot before routing, using the same staging refs and a quiet
window of at least 600 seconds. The after-run hook waits for any remaining portion of that window
(up to `SYMPHONY_STABILITY_WAIT_SECONDS`, default 600) and then writes a fresh report, so the report
does not expire during a long review. If the staging refs change while it waits, the generated
report is blocked and promotion stops.

Then obtain the separate one-use integration-promoter authorization. The independent reviewer does
not authorize promotion. Configure the host-only `PRF_DEV_INTEGRATION_*` paths in `.env`; keep the
challenge, decrypted response, and challenge state outside all agent/reviewer workspaces. For
example:

```bash
"$PRF_DEV_BIN" routine agent-challenge \
  --repo "$PRF_JJ_REPO" \
  --repository-id protocol-robustness-framework \
  --workspace-id agent-c-staging \
  --trust-policy "$PRF_DEV_INTEGRATION_AGENT_TRUST_POLICY" \
  --challenge-file /path/to/private/integration-promoter.challenge \
  --state-file "$PRF_DEV_INTEGRATION_AGENT_AUTH_STATE" \
  --ref <assembled-candidate-commit> \
  --role integration-promoter \
  --target-ref integration
```

Complete the configured agent challenge and place its decrypted response at
`$PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE`. Immediately consume it into a retained, candidate-bound
authorization record before routing; this avoids the short challenge TTL expiring during the review:

```bash
python3 "$SYMPHONY_ELIXIR_ROOT/scripts/symphony_integration_review.py" authorize \
  --repo "$PRF_JJ_REPO" \
  --issue PRO-900
```

Use a new integration-review issue ID for each attempt. The command rejects a candidate that does
not descend from current `integration`, records its exact tree and ordered commit range, and refuses
to overwrite an existing manifest or authorization record. Route that issue to the
`integration-reviewer` role with both `symphony-integration` and `symphony-integration-review` labels
in `In Review`:

```bash
./symphony integration-reviewer
```

The reviewer can read the pinned candidate from JJ but cannot modify it, update Linear, or move
bookmarks. The host `before_run` hook rechecks the candidate, integration target, and qualification
digest. On approval, `after_run` writes the formal `prf-dev.integration-review.v1` record and raw
decision, builds the aggregate admission, consumes the retained pre-routing promoter authorization,
refreshes the stability report from the pre-review snapshot, and runs `prf-dev` preflight,
conditional promotion, and verification. It moves only the local `integration` bookmark after all
checks pass, then marks the integration-review issue Done. Publishing `main` remains a separate
authorized action. A rejected review does not produce approval evidence; the host moves the review
issue to Todo and retains its findings. Do not rerun the model against that retained decision. For actionable code findings, the
Codex operator creates a linked repair issue in Todo in the affected PRF project with the
`symphony-pilot` label, exact finding, affected source issue(s), candidate/tree identity, and
acceptance checks. The normal coding and review lanes process that issue. Only after the repair
candidate passes review and staging qualification may the operator
assemble and validate a new aggregate candidate and prepare a new manifest under a new
integration-review issue. Link the repair issue to the prior review issue and affected source issue(s)
so the evidence trail remains intact. Host/environment blockers are not coding work: stop, retain
evidence, and report the needed host repair. A stale or blocked promotion also moves the review issue to
Todo and leaves integration unchanged; inspect its retained admission, preflight, and promotion
records before reconciliation. If promotion verifies but the Linear state update fails, reconcile
the already-promoted bookmark and record before closing the review issue.

The handoff artifacts are retained under `$SYMPHONY_INTEGRATION_REVIEW_DIR`: prepared manifests,
raw decisions, formal review records, aggregate admissions, preflight reports, and promotion
receipts. Preserve them with the aggregate staging record and validation logs. The one-issue
`prf-dev integration trigger` remains separate and is not used for this multi-issue lane.

## Repair and recovery

For an ordinary candidate conflict or failed check, keep it off the shared staging bookmark, resolve
it in its assigned workspace, rerun affected checks, publish a new candidate, and require review of
that exact candidate. For an integration-review finding, create a linked Todo repair issue for the
coding lane; do not send the integration-review issue itself to coding or reuse its pinned candidate.
Wait for the repair issue's independent review and accepted staging receipt before reassembling
integration. The repair issue must identify the original issue(s), integration-review attempt, exact
finding, and acceptance checks. Do not rewrite another agent's workspace or repair a protected
bookmark as a shortcut.

For protected history or authority-bearing repairs, follow PRO-90's separate sequence: assessment,
prior authorization, execution evidence, independent review, verification, and publication receipt
only when separately authorized. See `../../../prf-dev/docs/repairs.md` and its versioned schemas.
A local repair note or successful replay is provenance, not repair authorization or publication
approval.

## Token and retry limits

Coding workflows cap each turn at 50,000 reported tokens, 40 tool calls, and 15 minutes. Reviewer
workflows have their own limits. Token usage is observed when Codex reports it, so a response may
exceed the configured token ceiling before the supervisor stops the turn. These settings reduce
runaway work; they do not impose a hard provider billing limit. Continuation and failure retry
limits bound repeated invocations, and quarantined issues require operator reconciliation.
