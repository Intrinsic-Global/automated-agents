# Symphony AWS/systemd deployment templates

These are **user-level** systemd units for one Symphony host. They do not provision AWS
resources. They assume the existing EC2/EBS/FSx host and the qualified Symphony checkout,
then run exactly:

- one long-running integration coordinator;
- the coding lane (four concurrent coding agents by default);
- the independent reviewer lane (two concurrent reviewers by default);
- one long-running `integration-reviewer` lane;
- one periodic `agents-status` refresh.

Keep `symphony-stage-reviewed.py` and the coordinator implementation unchanged; these
units only supply process supervision and literal environment.

## Host assumptions

| Item | Assumption |
| --- | --- |
| EC2 | 16 vCPU / 64 GiB RAM, for example `m7i.4xlarge` or `m7g.4xlarge`; Ubuntu 22.04/24.04 on the same architecture as the qualified toolchain |
| OS user | `ubuntu` (replace `/home/ubuntu` below if the AMI uses another user) |
| Checkout | `/home/ubuntu/Code/symphony` with `elixir/` built and `mise`, `jj`, `bb`, `bwrap`, `flock`, `python3`, and Codex available |
| EBS | Encrypted gp3 volume mounted at `/data/symphony` for source checkouts, workspaces, logs, and local state |
| FSx | FSx for Lustre (or the host's existing shared evidence volume) mounted at `/mnt/fsx`; Symphony evidence lives below `/mnt/fsx/symphony` |
| Administration | AWS SSM Session Manager; no public inbound SSH is required. SSH can be proxied through SSM |
| Process model | One coordinator, one coding lane, one independent reviewer lane, and one integration-reviewer lane on this host; not active-active across hosts |

Suggested paths (the examples use them; adjust both the env files and the units if the
checkout lives elsewhere):

| Path | Storage | Purpose |
| --- | --- | --- |
| `/home/ubuntu/Code/symphony/elixir` | EBS root | Symphony checkout and launcher |
| `/data/symphony/Code/prf-dev` | EBS | Trusted `prf-dev` CLI/policy checkout |
| `/data/symphony/Code/prf` | EBS | Protected PRF JJ repository (`PRF_JJ_REPO`, coordinator and reviewer source) |
| `/data/symphony/workspaces` | EBS | High-churn reviewer workspaces |
| `/data/symphony/logs` | EBS | Per-lane Symphony logs read by `agents-status` |
| `/data/symphony/state/lanes` | EBS | Lane quarantine/state |
| `/data/symphony/state/prf-dev/candidates.jsonl` | EBS | Candidate registry supplied to the coordinator |
| `/data/symphony/state/prf-dev/dispositions.jsonl` | EBS | Commit disposition ledger supplied to the coordinator |
| `/mnt/fsx/symphony/integration-cycles` | FSx | Coordinator `<cycle-id>.json` state plus per-cycle evidence |
| `/mnt/fsx/symphony/integration-reviews` | FSx | Review manifests, authorizations, decisions, and records |
| `/mnt/fsx/symphony/evidence` | FSx | Retained staging/promotion/validation exports from the operator runbook |

FSx is for durable evidence, not active-active coordination. Keep a single coordinator
writer. Before enabling the units, create the isolated-validation mountpoint and verify
the mounts and permissions as `ubuntu`:

```bash
sudo install -d -m 755 /workspace
```

Validation also needs the Clojure toolchain/caches outside the hidden home (`CLJ_TOOLS_JAR`,
`CLJ_CONFIG`, `GITLIBS`, and a `deps.edn` under `CLJ_CONFIG` pointing `:mvn/local-repo` at the
provisioned Maven cache). Private signing keys must be available only to the host-side
signing context, not the candidate workspace.

```bash
findmnt /data/symphony
findmnt /mnt/fsx
touch /data/symphony/.write-test /mnt/fsx/symphony/.write-test
rm /data/symphony/.write-test /mnt/fsx/symphony/.write-test
```

## EnvironmentFile rules (no shell expansion)

`EnvironmentFile=` is parsed by systemd, **not** by a shell. A line such as
`SYMPHONY_COORDINATOR_ROOT=$HOME/cycles` would store the literal text `$HOME/cycles`,
not `/home/ubuntu/cycles`. The same applies to `${VAR}`, `~`, command substitution,
and `A=$B` references to earlier lines.

Use one of these patterns instead:

1. **Literal absolute values in the env file** (preferred for paths and secrets), or
2. **A wrapper that builds arguments after the env file is loaded.** The coordinator
   unit uses `deploy/symphony-integration-coordinator` for this; systemd also does not
   shell-expand `ExecStart`.

The examples contain only literal values. Install them outside the checkout, edit the
absolute paths, and restrict permissions:

```bash
cd /home/ubuntu/Code/symphony/elixir
install -d -m 700 /home/ubuntu/.config/symphony
install -m 600 deploy/integration-coordinator.env.example \
  /home/ubuntu/.config/symphony/integration-coordinator.env
install -m 600 deploy/integration-reviewer.env.example \
  /home/ubuntu/.config/symphony/integration-reviewer.env
install -m 600 deploy/coding.env.example \
  /home/ubuntu/.config/symphony/coding.env
install -m 600 deploy/reviewer.env.example \
  /home/ubuntu/.config/symphony/reviewer.env
install -m 600 deploy/agents-status.env.example \
  /home/ubuntu/.config/symphony/agents-status.env
```

Replace every `replace-with-*` placeholder. Do not commit the installed env files.
The reviewer unit explicitly sets `SYMPHONY_ENV_FILE=/dev/null`; otherwise the
`./symphony` launcher would source its own `.env` with shell syntax in addition to
the systemd env file. The coordinator's `SYMPHONY_COORDINATOR_ROOT` must be the same
directory passed as `--cycle-root`; the status timer reads that same directory.

## Install and enable

```bash
# User services must survive logout on a headless EC2 host.
sudo loginctl enable-linger ubuntu

cd /home/ubuntu/Code/symphony/elixir
chmod +x deploy/symphony-integration-coordinator
install -d -m 755 /home/ubuntu/.config/systemd/user
install -m 644 deploy/symphony-integration-coordinator.service \
  deploy/symphony-integration-reviewer.service \
  deploy/symphony-coding.service \
  deploy/symphony-reviewer.service \
  deploy/symphony-agents-status.service \
  deploy/symphony-agents-status.timer \
  /home/ubuntu/.config/systemd/user/

systemctl --user daemon-reload
systemctl --user enable --now \
  symphony-integration-coordinator.service \
  symphony-coding.service \
  symphony-reviewer.service \
  symphony-integration-reviewer.service \
  symphony-agents-status.timer
```

Before the first applied cycle, set `SYMPHONY_COORDINATOR_AUTO_STABILITY_SNAPSHOT=1`
(the supplied default) so the coordinator captures a per-cycle staging-stability
snapshot before authorization and passes it through to promotion. Alternatively,
capture one with `prf-dev integration stability snapshot` and set
`PRF_DEV_INTEGRATION_STABILITY_SNAPSHOT` (or a precomputed
`PRF_DEV_INTEGRATION_STABILITY_REPORT`). Configure the integration-promoter trust
policy, challenge state/response paths, and the trusted authorization helper. The
coordinator calls `symphony_integration_review.py authorize` before routing the review
issue; the helper must write the decrypted response to
`PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE` without exposing it to candidate code.
The supplied `symphony_promoter_auth.py` implements this contract: it issues a fresh
one-use challenge, decrypts it with the host-only age identity configured by
`SYMPHONY_PROMOTER_AGE_IDENTITY`, and atomically writes the response. Keep that identity
on local EBS (for example `/data/symphony/state/private/`) and make its public
recipient the one registered in the integration-promoter trust policy. Set
`SYMPHONY_COORDINATOR_AUTH_COMMAND` to the helper path and
`PRF_DEV_INTEGRATION_TARGET_REF` when the target is not `integration`. Every authorize
attempt obtains a fresh challenge, so a consumed one-use verifier is never replayed.

The coding lane's staging hook and the coordinator must share
`PRF_DEV_CANDIDATE_REGISTRY`, `PRF_DEV_DISPOSITION_LEDGER`, and
`SYMPHONY_WORKSPACES_ROOT`. The hook registers/admit each candidate at the staging
commit point; the coordinator then reads those records through
`SYMPHONY_COORDINATOR_REGISTRY` and `SYMPHONY_COORDINATOR_LEDGER`. Set
`SYMPHONY_COORDINATOR_ADVANCE_STAGING=1` to let the coordinator run
`symphony-stage-reviewed.py --qualify-pending` for reviewed pending records before
planning. A staging failure is recorded but does not block already-admitted
unrelated candidates.

Set `SYMPHONY_COORDINATOR_REPAIR_COMMAND` to the supplied
`symphony_repair_dispatch.py` to let the coding lane pick up repair findings. The
dispatcher only reopens existing issues named by the bounded repair task: it posts the
exact findings, removes `symphony-pilot-review`, preserves other labels, and moves the
issue to In Progress (or Todo). It never creates issues, changes scope/policy, or
approves work. Leave it empty to retain tasks for manual dispatch. Set
`SYMPHONY_REVIEWER_ID=symphony-integration-reviewer` so promotion admission records the
independent reviewer identity.

Start with `SYMPHONY_COORDINATOR_APPLY=0` (the default). The coordinator performs the
plan/assembly/isolated-validation steps, then prepares the review manifest when a
review issue is known. With no review issue, the cycle stops at `needs-review-issue`
after validation; set `SYMPHONY_COORDINATOR_REVIEW_ISSUE` to an existing review issue
to reach `prepared`. The long-running process keeps polling after either stop.
Review the cycle summary and evidence, then set `SYMPHONY_COORDINATOR_APPLY=1` and
restart the coordinator when authorization/routing/recording are intended:

```bash
systemctl --user restart symphony-integration-coordinator.service
systemctl --user status symphony-integration-coordinator.service
journalctl --user -u symphony-integration-coordinator.service -f
systemctl --user start symphony-agents-status.service
cat /home/ubuntu/Code/symphony/elixir/status.md
systemctl --user list-timers symphony-agents-status.timer
```

`status.md` retains the existing per-lane table. When the coordinator directory exists
and contains valid cycle state, it also shows a compact `## Integration coordinator`
line with the current cycle, phase/status, review issue, issues, age, and blockers.
Malformed or unrelated JSON files are ignored.

## Restart policies

| Unit | Policy | Operational note |
| --- | --- | --- |
| `symphony-integration-coordinator.service` | `Restart=on-failure`, 15s delay, 5 starts / 300s | The long-running process loops every `SYMPHONY_COORDINATOR_INTERVAL` seconds. A blocked cycle is durable state, not a crash; inspect blockers rather than repeatedly restarting. State is resumed after a real restart. |
| `symphony-coding.service` | `Restart=on-failure`, 20s delay, 5 starts / 300s | Four concurrent coding agents in one lane. Do not run `symphony both` or a second coding owner beside it. |
| `symphony-reviewer.service` | `Restart=on-failure`, 20s delay, 5 starts / 300s | Two independent reviewers in one lane. Keep its workspace root distinct from the integration-reviewer lane. |
| `symphony-integration-reviewer.service` | `Restart=on-failure`, 20s delay, 5 starts / 300s | The launcher holds the lane's `flock`; a second owner exits and backs off. Do not bypass the lock or run `symphony both` beside this unit. |
| `symphony-agents-status.service` | `Type=oneshot`, no restart | The timer retries on the next tick. A failed refresh does not affect any lane. |

After the start limit is hit, fix the cause, then run
`systemctl --user reset-failed <unit>` before starting it again.

## Bounded concurrency and capacity

The 16 vCPU / 64 GiB host is not a reason to raise Symphony's concurrency. The
templates bound work at four levels:

1. **One coordinator process.** The wrapper takes a non-blocking `flock` in
   `$XDG_RUNTIME_DIR`, so a manual run cannot overlap the service. Its loop is
   sequential, and only one host should write the cycle root.
2. **Bounded lane concurrency.** `WORKFLOW.md` allows four coding agents and
   `WORKFLOW.reviewer.md` allows two independent reviewers. The integration-reviewer
   lane remains at `max_concurrent_agents: 1`, `max_turns: 1`, and zero retries;
   the launcher's per-workspace `flock` rejects duplicate lane owners.
3. **One status refresh at a time.** The timer activates a `Type=oneshot` service;
   systemd will not start a second copy while the first is active.
4. **Optional cgroup ceilings.** Add drop-ins if other workloads share the host,
   for example:

   ```bash
   mkdir -p /home/ubuntu/.config/systemd/user/symphony-integration-reviewer.service.d
   cat > /home/ubuntu/.config/systemd/user/symphony-integration-reviewer.service.d/resources.conf <<'EOF'
   [Service]
   CPUQuota=1200%
   MemoryMax=48G
   TasksMax=2048
   EOF
   systemctl --user daemon-reload
   systemctl --user restart symphony-integration-reviewer.service
   ```

   Leave CPU/memory headroom for the coordinator's validation subprocesses, the OS,
and any interactive session; measure before changing the workflow's agent limits.

## Conflict radar

Run the read-only conflict scan from a timer or before dispatching new work:

```bash
python3 /home/ubuntu/Code/symphony/elixir/scripts/symphony_conflict_scan.py \
  --repo-config /home/ubuntu/Code/symphony/elixir/symphony-repos.json \
  --output /data/symphony/state/conflict-scan.json
```

It reports overlapping files and, when both commits exist in one Git store, a
non-mutating `git merge-tree` result. Treat overlaps as scheduling hints, not as
automatic dispatch blocks. A `symphony.conflict-scan.v1` file is emitted for the
dispatcher or a periodic status job to consume.

## SSM and SSH access

Session Manager is sufficient and avoids opening port 22:

```bash
aws ssm start-session --target i-0123456789abcdef0
sudo -iu ubuntu
systemctl --user status symphony-integration-coordinator.service
journalctl --user -u symphony-integration-reviewer.service --since today
```

For OpenSSH over SSM, install the Session Manager plugin and use a local
`~/.ssh/config` entry (this is local shell configuration, not an EnvironmentFile):

```sshconfig
Host symphony-ec2
  HostName i-0123456789abcdef0
  User ubuntu
  ProxyCommand sh -c "aws ssm start-session --target %h --document-name AWS-StartSSHSession --parameters portNumber=%p"
```

The instance needs the SSM agent, an instance profile permitting Session Manager,
and either NAT or the SSM/SSMMessages/EC2Messages VPC endpoints. Do not put AWS
credentials or Linear tokens in the unit files themselves.