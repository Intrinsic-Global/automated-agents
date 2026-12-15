# Symphony Elixir

This directory contains the Elixir/OTP implementation of this Symphony fork. It follows the
repository's [`SPEC.md`](../SPEC.md) and adds optional admission checks and review/staging
integrations. The service is experimental; review host hooks, workflows, and sandbox settings before
using it with a project.

## How it works

Symphony polls a configured issue tracker, creates an isolated workspace for each issue, and starts
Codex in app-server mode with a project workflow prompt. It can expose a Phoenix dashboard and JSON
API when enabled in configuration.

When enabled, coordination evaluates normal coding-worker completions and eligible worker failures.
It refreshes Linear before planning and again before authorization, includes bounded recent comments
and validated worker findings/requests as untrusted task data, independently verifies a claimed clean
candidate when present, and records an idempotent action.
The durable store allows at most one unresolved coordination action per assignment, including across
separate orchestrator processes.
Before planning, it durably stores the bounded context under a per-execution identity. Authorized
actions retain the same context snapshot; planner failures keep their context available for
recovery and audit. Contexts and action records stay in the private coordination state root and are
validated against their digests when read.
Failed runs can only continue through the existing bounded failure-retry path or block; they cannot
request review without a verified candidate. A normal `continue` uses the existing bounded coding
continuation; `request_review` only acknowledges an already routed Linear review handoff with the
configured state and labels. The independent reviewer remains its own Linear-polled lane.
After the handoff is durably recorded, the coding lane releases its in-memory issue claim so a
reviewer-requested return to an active state can be dispatched for rework. The coding prompt carries
up to eight recent Linear comments, capped at 2,048 characters each and explicitly marked untrusted,
so reviewer findings reach a rework turn without requiring the model to fetch comments itself.
The coordinator cannot dispatch reviewer work directly or accept review, staging, integration, or
publication. Its `complete` proposal is enabled only after host eligibility verifies the exact
candidate's recorded independent review and a non-legacy staging receipt against the current
staging history and validated tree. Completion is recorded locally in the durable coordination
store; it does not change Linear state or any bookmark, and the terminal action suppresses repeat
dispatch after restart. Workflow configuration accepts a `coordination` section that is disabled by default.
Enabling it requires an empty planner workspace and private planner Codex home, configured through
host environment variables. Planner app-server launches disable shell, unified-exec, apps, browser,
and MCP tools; the planner process receives a minimal environment rather than inheriting Symphony's
host credentials.

The coordinator enforces decision, coding-execution, delegation-depth, repeated-no-progress,
review-cycle and coordination-cycle age limits from durable assignment history. Age is measured from the first
durable coding result. Delegation and reconciliation remain disabled unless an explicit target is
configured. `delegation_targets` is an explicit host-configured list of recipient lane roles. A
recipient workflow opts in with its own `role` and
  `accept_delegations: true`, and claims only queued messages whose assignment and pending durable
action match. Each lane must share the same coordination `state_root`; the recipient's own workflow
and eligibility rules still gate execution. A specialist result is persisted and returned to the
originating coordinator, which plans the next step from the validated report; candidate-less reports
cannot request review. Cross-agent `reconcile` uses the same durable report route and consumes the
same delegation-depth and token budgets. `allow_coding_delegation` remains a compatibility switch
for same-role coding handoffs. Only lanes that own coordination decisions need a planner workspace and private Codex
home. `max_total_tokens_per_assignment` can cap cumulative worker usage after host token
telemetry is qualified; its default of `0` disables this cap, and enabling it fails closed when any
prior execution lacks a reported token total.

Before any worker dispatch, Symphony checks for an unresolved durable coordination action. A
matching recorded continuation may proceed; an action left behind without its in-memory continuation
identity is marked uncertain and the issue workspace is quarantined for reconciliation. This avoids
blindly replaying work after a host restart.

For a restricted single-issue trial, follow the [LLM coordination pilot runbook](docs/coordination-pilot-runbook.md).
It requires host-side confirmation of the actual sandbox and credential boundaries and does not
authorize staging or integration.

## Prerequisites

- Elixir 1.19.5 and Erlang/OTP 28 (versions are pinned in `mise.toml`).
- [mise](https://mise.jdx.dev/) to install the pinned runtimes.
- Codex CLI and credentials for the configured tracker.
- Python 3 and PyYAML for launcher and eligibility preflights (enabled by default).

## Set up

From this directory:

```bash
mise install
mise trust
mise exec -- mix setup
cp .env.example .env
cp WORKFLOW.example.md WORKFLOW.md
```

Edit `.env` for local paths and `WORKFLOW.md` for your tracker, project, and Codex policy. The
launcher and helper scripts load `.env`; when starting the service directly, source it first with
`set -a; source .env; set +a`. Keep credentials in environment variables; do not commit a real
`WORKFLOW.md` containing secrets.

For Linear, set `LINEAR_API_KEY`. Other adapters and their required settings are described below.

## Run

```bash
mise exec -- mix build
mise exec -- ./bin/symphony ./WORKFLOW.md
```

Optional flags include `--logs-root PATH` and `--port PORT` (enables the Phoenix dashboard/API).
Without an explicit workflow path, Symphony reads `./WORKFLOW.md`.

## Agent status summary

Generate `status.md` from every lane's current and rotated Symphony logs:

```bash
./scripts/agents-status
```

The table shows each lane's latest agent invocation separately from its dispatch scans over the
last 15 minutes. Scans are scheduler polls, not agent invocations. It includes the age and freshness
of the latest log event so old failures are not mistaken for current ones. “Completed” means the worker invocation ended; it does not mean Linear
moved the issue to Done. “Recent” means there was recent log activity, not that the process is
confirmed alive. The report does not infer process liveness. It reads `$SYMPHONY_LOGS_ROOT` when
set, otherwise `~/Code/.symphony-logs`. The generated file is local and ignored by Git. Use
`--output PATH` to write elsewhere or `--json` to print machine-readable records. Run the command
again to refresh it.

When `SYMPHONY_COORDINATOR_ROOT` points at the integration coordinator's `--cycle-root`
directory and that directory exists, the report also includes a compact integration-coordinator
line: the newest non-`recorded` cycle (falling back to the newest cycle), its phase/status,
review issue, included issues, update age, and any blockers. Unrelated or malformed JSON is
ignored, and the section is omitted entirely when no coordinator state is configured or present.
The JSON form adds a `coordinator` object only under the same condition. See
[`deploy/README.md`](deploy/README.md) for the user-level systemd timer that refreshes the report.

## Configuration

`WORKFLOW.md` contains YAML front matter and a Markdown body used as the Codex prompt. Start from
[`WORKFLOW.example.md`](WORKFLOW.example.md). The included role-specific workflow files are
examples; adapt them to your own repositories before use.

A minimal workflow looks like this:

```yaml
tracker:
  kind: linear
  provider:
    project_slugs:
      - "your-project-slug"
    api_key: $LINEAR_API_KEY
workspace:
  root: ~/code/workspaces
hooks:
  after_create: |
    git clone https://github.com/your-org/your-repository.git .
agent:
  max_concurrent_agents: 2
  max_turns: 10
  max_continuation_retries: 3
codex:
  command: codex app-server
```

Tracker tools run host-side with configured credentials; Symphony removes declared tracker credentials
from the Codex child environment. Raw provider tools retain the access granted to the configured
credential, so use credentials with appropriate scope.

Normally completed workers that leave an issue active are continued only up to
`agent.max_continuation_retries`. Continuation and failure retry counts are persisted under the
workspace root and survive an orchestrator restart; exceeding a configured limit quarantines the
issue for operator reconciliation. This bounds repeated invocations, while `max_turns` bounds turns
inside one invocation.

Reviewer workflows also claim a durable review identity before Codex starts. It hashes the issue
description, repository, exact candidate commit and tree, pinned base, declared scope, and review
policy version; comments and ordinary tracker metadata are excluded. A completed, crashed, or
inconclusive attempt blocks automatic review of that same identity. A changed candidate or policy
creates a new identity. Each reviewer workflow sets a 12 minute turn timeout, 30 tool-call limit,
and 100,000-token limit. Token limits take effect when Codex reports usage, so one response can
exceed the configured value before the supervisor sees it. The 100,000-token value is a provisional
ceiling and should be adjusted from observed successful review usage.

An operator can authorize one deliberate retry of a blocked review identity with:

```bash
python3 scripts/symphony_eligibility.py authorize-review-retry \
  --issue PRO-123 --identity REVIEW_ID --reason "candidate reconciled after failed run"
```

The identity is printed by the `check --phase review` and `claim-review` commands and stored in the
per-issue state record.

The orchestrator accepts an injectable runner module at its runner boundary. ExUnit uses this to run
a deterministic coder and independent reviewer through real issue dispatch, workspace creation,
JJ candidate creation, and tracker-state transitions without Codex credentials.

Eligibility checks use `scripts/symphony_eligibility.py` and `symphony-repos.json` by default. Set
`SYMPHONY_REPO_CONFIG` to select another config file. The checked-in example config is intentionally
absent: create one for your environment using the schema described by the scripts and workflows.
Admission can be disabled with `SYMPHONY_ELIGIBILITY_ENFORCE=0`; only do so after reviewing how that
changes your workflow's checks.

PRF issue workspaces keep the exact `symphony-staging` base recorded when they are created. This
bookmark is the automated Symphony lane; interactive/JJQ work continues to use `agent-c-staging`.
The refs are intentionally separate so their writers cannot race on one staging bookmark. If
Symphony staging advances while an independent issue is still being coded, the agent may continue from that
pinned base; the host does not rebase the workspace. Review and staging admission accept an older
base only when it remains an ancestor of current staging. The host combines each reviewed candidate
with current `symphony-staging`, rejects conflicts or diverged history, and records it in the pending
staging queue before executing any candidate-controlled command. The PRF host configuration
auto-qualifies one `routine-source` candidate at a time when its profile and Linear dependency
receipts permit it. Automatic admission fails closed unless the separately configured, digest-pinned
prf-dev policy module and profile set match their configured SHA-256 values. The host runs candidate
checks, formatting, full validation, and the staging audit against the exact tree, then advances only
`symphony-staging` and records the profile and qualification receipt. It never batches unrelated
candidates automatically, so cross-issue semantic compatibility is not inferred from path separation.
Higher-risk profiles are queued for the explicit operator batch route rather than rejected or
automatically executed. Inspect pending candidates with `--list-pending prf`; the explicit
`--qualify-pending prf <ISSUE ...>` path remains available for separately reviewed batch handling.
A durable batch record is retained under staging-integrations/batch-records. Integration still
requires review and qualification of the exact combined interactive and Symphony histories; neither
lane may advance the other's staging bookmark.

`routine-source` admission also requires `PRF_DEV_ROUTINE_SIGNING_ENABLED=1` and host-only
coder, reviewer, and stager signing configuration. Symphony reruns the configured candidate checks
on the exact reviewed commit and full validation on the exact combined staging tree, both inside
Bubblewrap with networking disabled, host home hidden, private temporary scratch filesystems, the
candidate mounted as the only writable host-backed project path, and the check executable mounted
read-only. The host must provide the `/workspace` mountpoint and make any required toolchain caches
available outside the hidden home; an unavailable mountpoint or cache blocks admission rather than
falling back to host execution. It writes digest-bound
`symphony.command-execution.v1` artifacts, passes them to `prf-dev routine stage --execution-receipts`,
and verifies the resulting signed record before and after advancing `symphony-staging`. Missing
configuration, a failed command, a changed tree, or failed signature verification blocks admission.
Candidate checks receive a reduced environment; list other host credential files outside the hidden
home in
`SYMPHONY_MASKED_CREDENTIAL_PATHS`. These host-generated artifacts do not cryptographically
authenticate the Symphony process or host. See the signing variables in `.env.example` and the
[PRF staging runbook](docs/prf-automation-runbook.md).
Linear blockers remain strict and require the full batch's accepted staging receipt.
Conflict and validation failures preserve pending records without moving staging. If receipt writing
or a Linear update fails after staging advances, reconcile the staging result and logs before retrying.

On the interactive `agent-c-staging` JJ repo, `jjq run` is configured for `bb backstop:fast` to
keep the per-candidate feedback loop short. Set or inspect that repo-local setting with
`jjq config check_command 'bb backstop:fast'` and `jjq config check_command`. Before advancing
`integration`, operators still run the configured full validation against the exact assembled
interactive + Symphony candidate and retain passing evidence as described in the runbook below.

The schema supports tracker selection, workspace paths, hooks, concurrency and retry limits, Codex
policy, logging, and optional server settings. See `../SPEC.md` and
`lib/symphony_elixir/config/schema.ex` for the complete field definitions.

For the PRF host workflow, workspace granularity, pending candidate qualification, and recovery
steps, see the [PRF Symphony operator runbook](docs/prf-automation-runbook.md). Staging qualification
requires an operator to choose a compatible batch; promotion from staging to integration remains a
separate guarded repository operation. For an assembled candidate, pin a review manifest with
`scripts/symphony_integration_review.py prepare`, capture the staging-stability snapshot, and use
`scripts/symphony_integration_review.py authorize` to consume the short-lived promoter challenge
before routing. Then run the isolated `./symphony integration-reviewer` lane using the
`symphony-integration` and `symphony-integration-review` labels. Its host hooks require exact-tree
aggregate validation evidence, use the retained promoter authorization, generate a fresh stability
report from the snapshot, and run the `prf-dev integration preflight/promote/verify` gate after
independent approval. Promotion advances only local `integration`; publishing `main` remains
separate.

For unattended operation, `scripts/symphony_integration_coordinator.py` drives the same
contracts as a deterministic state machine: it plans a dependency-closed candidate selection,
assembles it in an isolated JJ workspace, runs validation through the Bubblewrap helper, prepares
the aggregate staging record and integration-review manifest, obtains pre-routing promoter
authorization, and waits for the existing integration-reviewer lane to promote and verify. It then
records the integration epoch. Candidate-specific blockers are isolated with durable HOLD
dispositions under `--apply`; unmappable blockers fail closed. Blocked validation, conflict, or
review states also emit a bounded `symphony.repair-task.v1` handoff for a trusted repair
dispatcher. The coordinator is dry-run by default and stores resumable state under
`--cycle-root`; AWS user services and environment examples are in
[`deploy/README.md`](deploy/README.md).

For PRF lane launches, `./symphony` validates the selected workflow's project or exact issue scope,
state, routing labels, workspace mount, and host tools before launch. It holds a `flock` lock for the lane's workspace root
so a second systemd, tmux, or manual process cannot own the same lane. PRF workflows retain terminal
workspaces; clear `.symphony-quarantined` only after reconciling the workspace and passing its
eligibility preflight. Use `scripts/symphony_eligibility.py clear-quarantine --issue ISSUE
--candidate SHA` to bind the reconciled candidate, validate its published producer revision and
staging base, then clear the durable issue quarantine record and workspace markers; do not remove
markers directly. Quarantine is stored under the configured workspace root even when an attempt
fails before creating its per-issue workspace, and dispatch skips quarantined issues after restart.

The default coding and reviewer workflows use `excluded_project_slugs`: they accept
`symphony-pilot` issues from every Linear project except projects assigned to dedicated pro-rata,
protected-operations, researcher-challenges, and forensic workflows. Those dedicated workflows
remain restricted to their own project. Use either `project_slug`/`project_slugs` to allow specific
projects or `excluded_project_slugs` to accept every project except the listed ones. Use
`issue_identifiers` for a workflow bound to specific issue identifiers and
`excluded_issue_identifiers` to keep those issues out of a broader poll.

The local `coding-pro-106` role uses `WORKFLOW.pro-106.md` and a separate JJ workspace based on
`prf-dev`'s current revision. Run it directly with `./symphony coding-pro-106`. It is intentionally
excluded from the generic coding poll. This lane does not publish a candidate or update review
state; its repository has no configured Symphony staging bookmark or candidate handoff yet.

## Tracker adapters

- **Linear:** configure `provider.project_slugs` (or the legacy single `provider.project_slug`),
  `provider.excluded_project_slugs`, or exact `provider.issue_identifiers`, and `provider.api_key`;
  the key defaults to `LINEAR_API_KEY`.
  Optional assignee routing uses `LINEAR_ASSIGNEE`.
- **GitHub Issues:** configure `provider.repo` as `owner/repo`; token defaults to `GITHUB_TOKEN`.
  Set active and terminal states explicitly (`open` and `closed`). Pull requests are not dispatched.
- **Jira Cloud:** configure `provider.base_url`, `email`, `api_token`, and `project_key`; credentials
  default to `JIRA_BASE_URL`, `JIRA_EMAIL`, and `JIRA_API_TOKEN`.
- **Asana:** configure the provider workspace/project and token; token defaults to `ASANA_ACCESS_TOKEN`.
- **GitLab:** configure the provider project and token; token defaults to `GITLAB_TOKEN`.

Each adapter scopes issue reads to its configured projects or repository. Provider tools may still
access anything permitted by the configured credential.

## Development

```bash
mise exec -- mix test
mise exec -- mix specs.check
```

The Elixir-specific contributor notes are in [`AGENTS.md`](AGENTS.md). The scripts under `scripts/`
include eligibility checks, health inspection, and review/staging helpers; read their usage and the
corresponding workflow before enabling host-side actions.
