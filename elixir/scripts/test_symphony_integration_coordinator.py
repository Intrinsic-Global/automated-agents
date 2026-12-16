#!/usr/bin/env python3
"""Unit tests for the deterministic integration coordinator."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import symphony_integration_coordinator as coordinator_module
from symphony_integration_coordinator import (
    CommandResult,
    CommandRunner,
    Coordinator,
)
import symphony_integration_review as review_contract


TARGET_COMMIT = "1" * 40
TARGET_TREE = "2" * 40
SOURCE_COMMIT = "a" * 40
SOURCE_TREE = "b" * 40
CANDIDATE_A = "c" * 64
CANDIDATE_B = "d" * 64
CANDIDATE_DEP = "e" * 64


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def command_result(argv, returncode=0, stdout="", stderr="", cwd=None):
    return CommandResult(
        argv=[str(item) for item in argv],
        cwd=str(cwd) if cwd is not None else None,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
        started_at=1_000,
        finished_at=1_001,
    )


class FakeRunner(CommandRunner):
    """Scripted subprocess boundary.

    The handler receives (argv, cwd) and returns a CommandResult or a
    (returncode, stdout, stderr) tuple.  Every call is recorded so tests can
    assert both ordering and the absence of repeated side effects.
    """

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def run(self, argv, *, cwd=None, env=None, timeout=None):
        argv = [str(item) for item in argv]
        self.calls.append({
            "argv": argv,
            "cwd": str(cwd) if cwd is not None else None,
            "env": dict(env) if env is not None else None,
        })
        result = self.handler(argv, cwd)
        if isinstance(result, CommandResult):
            return result
        if result is None:
            return command_result(argv, cwd=cwd)
        returncode, stdout, stderr = result
        return command_result(argv, returncode=returncode, stdout=stdout, stderr=stderr, cwd=cwd)

    def commands(self, *words):
        return [
            call for call in self.calls
            if all(any(word in argument for argument in call["argv"]) for word in words)
        ]

    def validation_calls(self):
        helper = Path(coordinator_module.VALIDATION_HELPER).name
        return [
            call for call in self.calls
            if len(call["argv"]) > 1 and Path(call["argv"][1]).name == helper
        ]

    def index_of(self, *words):
        for index, call in enumerate(self.calls):
            if all(any(word in argument for argument in call["argv"]) for word in words):
                return index
        raise AssertionError(f"no command contains {words!r}: {self.calls!r}")


class FakeLinear:
    def __init__(self, identifier="PRO-900"):
        self.identifier = identifier
        self.created = []
        self.routed = []

    def create_issue(self, settings, *, title, description):
        self.created.append({"settings": settings, "title": title, "description": description})
        return {
            "id": "linear-issue-id",
            "identifier": self.identifier,
            "url": f"https://linear.example/{self.identifier}",
        }

    def route_issue(self, settings, *, identifier, state_name, labels):
        self.routed.append(
            {"identifier": identifier, "state_name": state_name, "labels": list(labels)}
        )
        return {
            "status": "routed",
            "issue": identifier,
            "issue_id": "linear-issue-id",
            "state": state_name,
            "labels": list(labels),
        }


class CoordinatorHarness:
    """Builds the coordinator inputs and scripted external command results."""

    UNSET = object()

    def __init__(self, root: Path, *, candidate_ids=UNSET, review_issue="PRO-900"):
        self.root = root
        self.repo = root / "repo"
        self.repo.mkdir()
        self.registry = root / "registry.jsonl"
        self.registry.write_text("", encoding="utf-8")
        self.ledger = root / "ledger.jsonl"
        self.ledger.write_text("", encoding="utf-8")
        self.cycle_root = root / "cycles"
        self.review_root = root / "reviews"
        self.review_root.mkdir()
        if candidate_ids is self.UNSET:
            self.candidate_ids = [CANDIDATE_A]
        else:
            self.candidate_ids = list(candidate_ids) if candidate_ids else []
        self.review_issue = review_issue
        self.plan_status = "dependency-closed"
        self.plan_blockers = []
        self.plan_candidates = None
        self.cycle_plan_status = "ready-for-assembly"
        self.cycle_plan_blockers = []
        self.cycle_plan_blocked_candidates = set()
        self.cycle_plan_hook = None
        self.cycle_plan_calls = 0
        self.disposition_calls = []
        self.validation_returncodes = [0, 0]
        self.validation_stdout = ["validate ok", "backstop ok"]
        self.validation_tree_before = {}
        self.validation_tree_after = {}
        self.validation_helper_failures = set()
        self.validation_helper_returncodes = {}
        self.validation_helper_writes = True
        self.multi_commit_assembly = False
        self.promotion_written = False
        self.epoch_written = False
        self.verify_returncode = 0
        self.record_returncode = 0
        self.authorize_returncode = 0
        self.auth_helper_returncode = 0
        self.auth_helper_writes_response = True
        self.last_env = None
        self.prepare_writes = True
        self.authorize_writes = True
        self.runner = FakeRunner(self._handle)

    # -- builders ---------------------------------------------------------
    def write_ledger(self, events):
        self.ledger.write_text(
            "".join(json.dumps({"event": event}) + "\n" for event in events),
            encoding="utf-8",
        )

    def args(self, *, apply=False, extra=None):
        argv = [
            "--repo", str(self.repo),
            "--registry", str(self.registry),
            "--ledger", str(self.ledger),
            "--cycle-root", str(self.cycle_root),
            "--review-root", str(self.review_root),
        ]
        if self.review_issue:
            argv.extend(["--review-issue", self.review_issue])
        if self.candidate_ids:
            argv.extend(["--candidate-ids", *self.candidate_ids])
        if apply:
            argv.append("--apply")
        if extra:
            argv.extend(extra)
        return coordinator_module.build_parser().parse_args(argv)

    def env(self, **overrides):
        env = {
            "PRF_DEV_BIN": "/usr/bin/prf-dev",
            "SYMPHONY_COORDINATOR_VALIDATION_COMMANDS": json.dumps(
                [["bb", "validate"], ["bb", "backstop"]]
            ),
            "PRF_DEV_INTEGRATION_STABILITY_SNAPSHOT": "/tmp/pre-review-stability-snapshot.json",
        }
        env.update(overrides)
        return env

    def auth_env(self, **overrides):
        env = {
            "PRF_DEV_INTEGRATION_REPOSITORY_ID": "protocol-robustness-framework",
            "PRF_DEV_INTEGRATION_AGENT_TRUST_POLICY": str(self.root / "trust.json"),
            "PRF_DEV_INTEGRATION_AGENT_AUTH_STATE": str(self.root / "auth-state.json"),
            "PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE": str(self.root / "auth-response.json"),
        }
        env.update(overrides)
        return env

    def apply_env(self, **overrides):
        values = {
            "LINEAR_API_KEY": "token",
            "SYMPHONY_COORDINATOR_LINEAR_TEAM_ID": "team-id",
            "SYMPHONY_COORDINATOR_AUTH_COMMAND": "/opt/auth-helper",
        }
        values.update(self.auth_env())
        values.update(overrides)
        return self.env(**values)

    def cycle_plan(self, selected=None, *, status=None, blockers=None):
        return {
            "schema": coordinator_module.CYCLE_PLAN_SCHEMA,
            "status": status if status is not None else self.cycle_plan_status,
            "snapshots": {
                "integration": {
                    "ref": "integration",
                    "commit": TARGET_COMMIT,
                    "tree": TARGET_TREE,
                },
                "interactive": {"ref": "agent-c-staging", "commit": "3" * 40, "tree": "4" * 40},
                "symphony": {"ref": "symphony-staging", "commit": "5" * 40, "tree": "6" * 40},
            },
            "selected_candidate_ids": list(selected or self.candidate_ids),
            "replay_plan": [],
            "blockers": list(blockers if blockers is not None else self.cycle_plan_blockers),
        }

    def cycle_plan_response(self, selected):
        self.cycle_plan_calls += 1
        status = self.cycle_plan_status
        blockers = None
        if self.cycle_plan_hook is not None:
            hooked = self.cycle_plan_hook(list(selected), self.cycle_plan_calls)
            if hooked is not None:
                status, blockers = hooked
        elif self.cycle_plan_blocked_candidates:
            bad = [
                candidate_id for candidate_id in selected
                if candidate_id in self.cycle_plan_blocked_candidates
            ]
            if bad:
                status = "blocked"
                blockers = [
                    f"{candidate_id} has no verified lane admission receipt"
                    for candidate_id in bad
                ]
        return status, json.dumps(
            self.cycle_plan(selected, status=status, blockers=blockers)
        )

    def plan(self, requested):
        if self.plan_candidates is None:
            candidates = [
                {
                    "candidate_id": candidate_id,
                    "candidate": {
                        "issue_refs": [f"PRO-{100 + index}"],
                        "dependencies": [],
                    },
                }
                for index, candidate_id in enumerate(requested)
            ]
        else:
            candidates = self.plan_candidates
        # Real `prf-dev candidate plan` output has only `candidates` in
        # dependency order; `selected_candidate_ids` belongs to cycle-plan.
        return {
            "schema": coordinator_module.PLAN_SCHEMA,
            "status": self.plan_status,
            "blockers": list(self.plan_blockers),
            "candidates": candidates,
        }

    def assembly(self, output: Path, workspace: Path, selected):
        replayed = [
            {
                "source_commit": "7" * 40,
                "source_tree": "8" * 40,
                "replayed_commit": SOURCE_COMMIT,
                "replayed_tree": SOURCE_TREE,
            }
        ]
        parents = [TARGET_COMMIT]
        if self.multi_commit_assembly:
            first_replay = "9" * 40
            replayed = [
                {
                    "source_commit": "6" * 40,
                    "source_tree": "5" * 40,
                    "replayed_commit": first_replay,
                    "replayed_tree": "4" * 40,
                },
                *replayed,
            ]
            # For a multi-commit replay the final commit's parent is the
            # preceding replay, not the integration baseline.
            parents = [first_replay]
        return {
            "schema": coordinator_module.ASSEMBLY_SCHEMA,
            "status": "assembled",
            "plan": self.cycle_plan(selected),
            "workspace": str(workspace),
            "workspace_name": "prf-cycle-test",
            "commit": SOURCE_COMMIT,
            "tree": SOURCE_TREE,
            "parents": parents,
            "replayed_commits": replayed,
            "conflicted": False,
        }

    # -- command handler --------------------------------------------------
    @staticmethod
    def _option(argv, name):
        return argv[argv.index(name) + 1]

    @staticmethod
    def _option_values(argv, name):
        values = []
        for item in argv[argv.index(name) + 1:]:
            if item.startswith("--"):
                break
            values.append(item)
        return values

    @staticmethod
    def _option_values_all(argv, name):
        values = []
        for index, item in enumerate(argv[:-1]):
            if item == name:
                values.append(argv[index + 1])
        return values

    def _handle_validation_helper(self, argv):
        separator = argv.index("--")
        options = argv[2:separator]
        command = argv[separator + 1:]
        artifact_path = Path(self._option(options, "--artifact"))
        workspace = Path(self._option(options, "--workspace"))
        expected_tree = self._option(options, "--expected-tree")
        signer_keys = self._option_values_all(options, "--signer-key")
        mask_paths = self._option_values_all(options, "--mask-path")
        known = [["bb", "validate"], ["bb", "backstop"]]
        index = known.index(command) if command in known else 0
        if index in self.validation_helper_failures:
            return (
                self.validation_helper_returncodes.get(index, 1),
                "",
                "isolated validation helper failed",
            )
        if not self.validation_helper_writes:
            return 0, "", ""
        workspace.mkdir(parents=True, exist_ok=True)
        returncode = self.validation_returncodes[index] if index < len(self.validation_returncodes) else 0
        stdout = self.validation_stdout[index] if index < len(self.validation_stdout) else ""
        before_tree = self.validation_tree_before.get(index, SOURCE_TREE)
        after_tree = self.validation_tree_after.get(index, SOURCE_TREE)
        runtime = ["/run/symphony-tools/command", *command[1:]]
        executable = command[0] if "/" in command[0] else f"/usr/bin/{command[0]}"
        runner = [
            "/usr/bin/bwrap", "--die-with-parent", "--unshare-user", "--unshare-pid",
            "--unshare-net", "--cap-drop", "ALL", "--ro-bind", "/", "/",
            "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/run", "--tmpfs", "/tmp",
            "--tmpfs", "/home", "--dir", "/run/symphony-tools", "--ro-bind",
            executable, "/run/symphony-tools/command", "--dir", "/workspace",
            "--bind", str(workspace.resolve()), "/workspace", "--chdir", "/workspace",
        ]
        for path in [*signer_keys, *mask_paths]:
            resolved = str(Path(path).resolve())
            if resolved == "/home" or Path("/home") in Path(resolved).parents:
                continue
            runner.extend(["--ro-bind", "/dev/null", resolved])
        runner.extend(["--", *runtime])
        artifact = {
            "schema": "symphony.command-execution.v1",
            "configured_argv": command,
            "argv": runtime,
            "runner_argv": runner,
            "masked_signer_keys": [str(Path(key).resolve()) for key in signer_keys],
            "command": shlex.join(runtime),
            "executable": executable,
            "cwd": str(workspace.resolve()),
            "started_at_unix_ns": 1_000_000_000,
            "finished_at_unix_ns": 1_000_000_001,
            "exit_code": returncode,
            "output": stdout,
            "output_truncated": False,
            "candidate_tree_before": before_tree,
            "candidate_tree_after": after_tree,
        }
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        artifact_path.write_text(
            json.dumps(artifact, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        helper_returncode = self.validation_helper_returncodes.get(index)
        if helper_returncode is None:
            helper_returncode = returncode
            if before_tree != expected_tree or after_tree != expected_tree:
                helper_returncode = 1
        payload = {
            "status": "passed" if helper_returncode == 0 else "failed",
            "artifact": str(artifact_path.resolve()),
            "sha256": sha256_file(artifact_path),
            "exit_code": returncode,
            "candidate_tree_before": before_tree,
            "candidate_tree_after": after_tree,
        }
        return helper_returncode, json.dumps(payload), "" if helper_returncode == 0 else "validation failed"

    def _handle(self, argv, cwd):
        if argv[1:3] == ["candidate", "plan"]:
            requested = self._option_values(argv, "--candidate-ids")
            return (
                0 if self.plan_status == "dependency-closed" else 1,
                json.dumps(self.plan(requested)),
                "",
            )
        if argv[1:3] == ["candidate", "cycle-plan"]:
            selected = self._option_values(argv, "--candidate-ids")
            status, payload = self.cycle_plan_response(selected)
            return (0 if status == "ready-for-assembly" else 1, payload, "")
        if argv[1:3] == ["candidate", "disposition"]:
            if len(argv) < 4 or argv[3] != "record":
                raise AssertionError(f"unexpected disposition command: {argv}")
            lane = self._option(argv, "--lane")
            commit = self._option(argv, "--commit")
            status = self._option(argv, "--status")
            issue_refs = self._option_values(argv, "--issue-refs")
            reason = self._option(argv, "--reason")
            candidate_id = (
                self._option(argv, "--candidate-id")
                if "--candidate-id" in argv else None
            )
            event = {
                "lane": lane,
                "commit": commit,
                "status": status,
                "candidate_id": candidate_id,
                "issue_refs": issue_refs,
                "reason": reason,
            }
            with self.ledger.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps({"event": event}) + "\n")
            self.disposition_calls.append({
                "lane": lane,
                "commit": commit,
                "status": status,
                "candidate_id": candidate_id,
                "issue_refs": issue_refs,
                "reason": reason,
                "argv": list(argv),
            })
            return 0, json.dumps({"status": "recorded", "event": event}), ""
        if argv[1:3] == ["candidate", "cycle-assemble"]:
            output = Path(self._option(argv, "--output"))
            workspace = Path(self._option(argv, "--workspace"))
            workspace.mkdir(parents=True, exist_ok=True)
            selected = self._option_values(argv, "--candidate-ids")
            assembly = self.assembly(output, workspace, selected)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(assembly, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            return 0, json.dumps(assembly), ""
        if len(argv) > 1 and Path(argv[1]).name == coordinator_module.VALIDATION_HELPER.name:
            return self._handle_validation_helper(argv)
        if argv[0] == "bb":
            raise AssertionError("candidate validation command executed directly on host")
        if len(argv) >= 3 and argv[1].endswith("symphony_integration_review.py"):
            action = argv[2]
            if action == "prepare":
                issue = self._option(argv, "--issue")
                source = self._option(argv, "--source-commit")
                target_ref = self._option(argv, "--target-ref")
                staging = Path(self._option(argv, "--staging-record"))
                issues = self._option_values(argv, "--issues")
                review_root = Path(self._option(argv, "--review-root"))
                manifest_path = review_root / "manifests" / f"{issue}.json"
                if self.prepare_writes:
                    manifest = {
                        "schema": coordinator_module.MANIFEST_SCHEMA,
                        "issue": issue,
                        "repo": str(self.repo.resolve()),
                        "source_commit": source,
                        "source_tree": SOURCE_TREE,
                        "target_ref": target_ref,
                        "target_commit": TARGET_COMMIT,
                        "target_tree": TARGET_TREE,
                        "reviewed_commits": [SOURCE_COMMIT],
                        "issues": issues,
                        "staging_record": str(staging),
                        "staging_sha256": sha256_file(staging),
                    }
                    manifest_path.parent.mkdir(parents=True, exist_ok=True)
                    manifest_path.write_text(
                        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
                    )
                return 0, json.dumps({"status": "prepared", "manifest": str(manifest_path)}), ""
            if action == "authorize":
                issue = self._option(argv, "--issue")
                review_root = Path(self._option(argv, "--review-root"))
                authorization_path = review_root / "authorizations" / f"{issue}.json"
                if self.authorize_writes:
                    manifest = json.loads(
                        (review_root / "manifests" / f"{issue}.json").read_text(encoding="utf-8")
                    )
                    document = {
                        "schema": coordinator_module.AUTHORIZATION_SCHEMA,
                        "issue": issue,
                        "repository_id": "protocol-robustness-framework",
                        "source_commit": manifest["source_commit"],
                        "source_tree": manifest["source_tree"],
                        "target_ref": manifest["target_ref"],
                        "target_commit": manifest["target_commit"],
                        "authorization": {
                                                    "schema": "prf-dev.interactive-agent-authentication.v1",
                                                    "status": "authenticated",
                                                    "principal": "agent-c-staging",
                                                    "workspace_id": "agent-c-staging",
                                                    "role": "integration-promoter",
                                                    "repository_id": "protocol-robustness-framework",
                                                    "source_ref": manifest["source_commit"],
                                                    "commit": manifest["source_commit"],
                                                    "tree": manifest["source_tree"],
                                                    "target_ref": manifest["target_ref"],
                                                    "target_commit": manifest["target_commit"],
                                                    "challenge_id": "test-challenge",
                                                },
                    }
                    authorization_path.parent.mkdir(parents=True, exist_ok=True)
                    authorization_path.write_text(
                        json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8"
                    )
                return (
                    self.authorize_returncode,
                    json.dumps({"status": "authorized"}) if self.authorize_returncode == 0 else "",
                    "" if self.authorize_returncode == 0 else "authorization failed",
                )
            raise AssertionError(f"unexpected review action: {action}")
        if argv[1:4] == ["integration", "stability", "snapshot"]:
            output = Path(self._option(argv, "--output"))
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps({"observed_at": 1_000, "refs": {}}) + "\n", encoding="utf-8")
            return 0, json.dumps({"status": "snapshotted", "output": str(output)}), ""
        if argv[1:3] == ["integration", "verify"]:
            output = Path(self._option(argv, "--output"))
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps({"status": "verified"}) + "\n", encoding="utf-8")
            return (
                self.verify_returncode,
                json.dumps({"status": "verified"}) if self.verify_returncode == 0 else "",
                "" if self.verify_returncode == 0 else "verification failed",
            )
        if argv[1:3] == ["candidate", "cycle-record"]:
            output = Path(self._option(argv, "--output"))
            assembly_path = Path(self._option(argv, "--assembly"))
            promotion_path = Path(self._option(argv, "--promotion"))
            assembly = json.loads(assembly_path.read_text(encoding="utf-8"))
            epoch = {
                "schema": coordinator_module.EPOCH_SCHEMA,
                "status": "integrated",
                "selected_candidates": assembly["plan"]["selected_candidate_ids"],
                "assembly": {
                    "ref": str(assembly_path.resolve()),
                    "sha256": sha256_file(assembly_path),
                    "commit": assembly["commit"],
                    "tree": assembly["tree"],
                },
                "promotion": {
                    "ref": str(promotion_path.resolve()),
                    "sha256": sha256_file(promotion_path),
                },
            }
            if self.record_returncode == 0:
                output.parent.mkdir(parents=True, exist_ok=True)
                output.write_text(json.dumps(epoch, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                self.epoch_written = True
                return 0, json.dumps(epoch), ""
            return self.record_returncode, "", "cycle-record failed"
        if argv[0].endswith("auth-helper"):
            if self.auth_helper_writes_response and self.last_env:
                response = self.last_env.get("PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE", "")
                if response:
                    path = Path(response)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text('{"response":"fixture"}\n', encoding="utf-8")
            return (
                self.auth_helper_returncode,
                "",
                "" if self.auth_helper_returncode == 0 else "helper failed",
            )
        if argv[0] == "repair-helper":
            return 0, "", ""
        raise AssertionError(f"unexpected command: {argv}")

    def write_promotion(self, review_root: Path, issue="PRO-900"):
        promotion = {
            "schema": coordinator_module.PROMOTION_SCHEMA,
            "status": "promoted",
            "source": {"commit": SOURCE_COMMIT, "tree": SOURCE_TREE},
            "target_before": {"commit": TARGET_COMMIT, "tree": TARGET_TREE},
            "result": {"ref": "integration", "commit": SOURCE_COMMIT, "tree": SOURCE_TREE},
        }
        path = review_root / "promotions" / f"{issue}-promotion.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(promotion, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        self.promotion_written = True
        return path

    def make_coordinator(self, args, env=None, linear=None):
        resolved_env = env if env is not None else self.env()
        self.last_env = resolved_env
        return Coordinator(
            args,
            runner=self.runner,
            env=resolved_env,
            clock=lambda: 2_000,
            linear_client_factory=(lambda token: linear) if linear is not None else None,
        )


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)

    def pending_directory(self, repo="prf"):
        directory = self.root / "workspaces" / "staging-integrations" / "pending" / repo
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def write_pending(self, directory, name, issue, *, repo="prf", schema="symphony-pending-stage.v1"):
        path = directory / name
        path.write_text(json.dumps({
            "schema": schema,
            "repo": repo,
            "issue": issue,
            "candidate_sha": "a" * 40,
            "base_sha": "b" * 40,
        }), encoding="utf-8")
        return path

    def stage_handler(self, harness, returncode=0):
        original = harness.runner.handler

        def handle(argv, cwd):
            if len(argv) > 1 and Path(argv[1]).name == coordinator_module.STAGE_SCRIPT.name:
                return returncode, "", "staging failed" if returncode else ""
            return original(argv, cwd)

        return handle

    def staging_args(self, harness, *extra):
        return harness.args(extra=["--advance-staging", "--stage-repo-name", "prf", *extra])

    def test_pending_staging_issues_filters_records_and_preserves_order(self):
        directory = self.pending_directory()
        self.write_pending(directory, "20-second.json", "PRO-20")
        self.write_pending(directory, "10-first.json", "PRO-10")
        self.write_pending(directory, "duplicate.json", "PRO-20")
        self.write_pending(directory, "wrong-schema.json", "PRO-30", schema="other.v1")
        self.write_pending(directory, "wrong-repo.json", "PRO-40", repo="other")
        self.write_pending(directory, "invalid-issue.json", "not-an-issue")
        (directory / "broken.json").write_text("{not json", encoding="utf-8")

        issues = coordinator_module.pending_staging_issues(
            {"SYMPHONY_WORKSPACES_ROOT": str(self.root / "workspaces")}, "prf"
        )

        self.assertEqual(["PRO-10", "PRO-20"], issues)

    def test_advance_staging_qualifies_pending_before_planning(self):
        directory = self.pending_directory()
        self.write_pending(directory, "PRO-10.json", "PRO-10")
        self.write_pending(directory, "PRO-20.json", "PRO-20")
        harness = CoordinatorHarness(self.root)
        harness.runner.handler = self.stage_handler(harness)
        env = harness.env(SYMPHONY_WORKSPACES_ROOT=str(self.root / "workspaces"))

        state = harness.make_coordinator(self.staging_args(harness), env=env).run_once()

        self.assertEqual("prepared", state["phase"])
        self.assertEqual(["PRO-10", "PRO-20"], state["staging_advance"]["issues"])
        self.assertEqual(0, state["staging_advance"]["returncode"])
        stage_calls = harness.runner.commands("--qualify-pending")
        self.assertEqual(1, len(stage_calls))
        argv = stage_calls[0]["argv"]
        self.assertEqual(["--qualify-pending", "prf", "PRO-10", "PRO-20"], argv[-4:])
        stage_index = harness.runner.index_of("--qualify-pending")
        plan_index = harness.runner.index_of("candidate", "plan")
        self.assertLess(stage_index, plan_index)

    def test_failed_staging_batch_falls_back_to_independent_candidates(self):
        directory = self.pending_directory()
        self.write_pending(directory, "PRO-10.json", "PRO-10")
        self.write_pending(directory, "PRO-20.json", "PRO-20")
        harness = CoordinatorHarness(self.root)
        original = harness.runner.handler
        stage_calls = []

        def handle(argv, cwd):
            if len(argv) > 1 and Path(argv[1]).name == coordinator_module.STAGE_SCRIPT.name:
                stage_calls.append(argv)
                issue_args = argv[argv.index("--qualify-pending") + 2:]
                if len(issue_args) > 1:
                    return 1, "", "one candidate invalidates the batch"
                return 0, "", ""
            return original(argv, cwd)

        harness.runner.handler = handle
        env = harness.env(SYMPHONY_WORKSPACES_ROOT=str(self.root / "workspaces"))

        state = harness.make_coordinator(self.staging_args(harness), env=env).run_once()

        self.assertEqual("prepared", state["phase"])
        self.assertEqual(0, state["staging_advance"]["returncode"])
        self.assertEqual(1, state["staging_advance"]["batch_returncode"])
        self.assertEqual(3, len(stage_calls))
        self.assertEqual(
            [["PRO-10", "PRO-20"], ["PRO-10"], ["PRO-20"]],
            [call[call.index("--qualify-pending") + 2:] for call in stage_calls],
        )

    def test_staging_failure_does_not_block_admitted_candidates(self):
        directory = self.pending_directory()
        self.write_pending(directory, "PRO-10.json", "PRO-10")
        harness = CoordinatorHarness(self.root)
        harness.runner.handler = self.stage_handler(harness, returncode=1)
        env = harness.env(SYMPHONY_WORKSPACES_ROOT=str(self.root / "workspaces"))

        state = harness.make_coordinator(self.staging_args(harness), env=env).run_once()

        self.assertEqual("prepared", state["phase"])
        self.assertEqual(1, state["staging_advance"]["returncode"])
        self.assertTrue(any(
            entry.get("phase") == "staging" and entry.get("status") == "blocked"
            for entry in state["history"]
        ))
        self.assertTrue(harness.runner.commands("candidate", "plan"))

    def test_staging_advance_is_opt_in(self):
        directory = self.pending_directory()
        self.write_pending(directory, "PRO-10.json", "PRO-10")
        harness = CoordinatorHarness(self.root)
        env = harness.env(SYMPHONY_WORKSPACES_ROOT=str(self.root / "workspaces"))

        state = harness.make_coordinator(harness.args(), env=env).run_once()

        self.assertNotIn("staging_advance", state)
        self.assertFalse(harness.runner.commands("--qualify-pending"))

    def test_first_pending_candidate_can_bootstrap_an_empty_ledger(self):
        directory = self.pending_directory()
        self.write_pending(directory, "PRO-10.json", "PRO-10")
        harness = CoordinatorHarness(self.root, candidate_ids=[])
        original = harness.runner.handler
        stage_calls = []

        def handle(argv, cwd):
            if len(argv) > 1 and Path(argv[1]).name == coordinator_module.STAGE_SCRIPT.name:
                stage_calls.append(argv)
                harness.write_ledger([{
                    "lane": "symphony",
                    "commit": "a" * 40,
                    "status": "INCLUDE",
                    "candidate_id": CANDIDATE_A,
                    "issue_refs": ["PRO-10"],
                    "reason": "admitted after staging",
                }])
                return 0, "", ""
            return original(argv, cwd)

        harness.runner.handler = handle
        env = harness.env(SYMPHONY_WORKSPACES_ROOT=str(self.root / "workspaces"))
        coordinator = harness.make_coordinator(self.staging_args(harness), env=env)

        first = coordinator.run_once()
        second = coordinator.run_once()

        self.assertEqual("prepared", first["phase"])
        self.assertEqual(["PRO-10"], first["staging_advance"]["issues"])
        self.assertEqual("prepared", second["phase"])
        self.assertEqual(1, len(stage_calls), "successful staging must not be repeated")

    def test_failed_bootstrap_staging_backs_off_without_blocking_discovery(self):
        directory = self.pending_directory()
        self.write_pending(directory, "PRO-10.json", "PRO-10")
        harness = CoordinatorHarness(self.root, candidate_ids=[])
        harness.runner.handler = self.stage_handler(harness, returncode=1)
        env = harness.env(SYMPHONY_WORKSPACES_ROOT=str(self.root / "workspaces"))
        coordinator = harness.make_coordinator(self.staging_args(harness), env=env)

        first = coordinator.run_once()
        second = coordinator.run_once()

        self.assertEqual("blocked", first["phase"])
        self.assertEqual("discover", first["blocked_phase"])
        self.assertEqual("blocked", second["phase"])
        self.assertEqual(1, len(harness.runner.commands("--qualify-pending")))

    def test_dependency_closure_is_used_for_cycle_plan_and_staging(self):
        harness = CoordinatorHarness(self.root)
        harness.plan_candidates = [
            {
                "candidate_id": CANDIDATE_DEP,
                "candidate": {"issue_refs": ["PRO-100"], "dependencies": []},
            },
            {
                "candidate_id": CANDIDATE_A,
                "candidate": {"issue_refs": ["PRO-101"], "dependencies": [CANDIDATE_DEP]},
            },
        ]
        state = harness.make_coordinator(harness.args()).run_once()

        self.assertEqual("prepared", state["phase"])
        self.assertEqual("dry-run", state["status"])
        self.assertEqual([CANDIDATE_DEP, CANDIDATE_A], state["selected_candidate_ids"])
        self.assertEqual(["PRO-100", "PRO-101"], state["issues"])
        cycle_plan_call = harness.runner.commands("cycle-plan")[0]["argv"]
        self.assertEqual(
            [CANDIDATE_DEP, CANDIDATE_A],
            harness._option_values(cycle_plan_call, "--candidate-ids"),
        )
        self.assertTrue(harness.runner.commands("candidate", "plan"))
        staging = json.loads(Path(state["staging_record"]).read_text(encoding="utf-8"))
        self.assertEqual(coordinator_module.STAGING_SCHEMA, staging["schema"])
        self.assertEqual("admitted", staging["status"])
        self.assertEqual(SOURCE_COMMIT, staging["source_commit"])
        self.assertEqual(TARGET_COMMIT, staging["target_commit"])
        self.assertEqual([SOURCE_COMMIT], staging["included_commits"])
        self.assertEqual(["PRO-100", "PRO-101"], staging["issues"])
        self.assertEqual(
            ["bb validate", "bb backstop"],
            [item["command"] for item in staging["validation_evidence"]],
        )
        for item in staging["validation_evidence"]:
            self.assertEqual(SOURCE_TREE, item["tree"])
            self.assertEqual(sha256_file(Path(item["ref"])), item["sha256"])
        saved = json.loads(Path(harness.cycle_root / f"{state['cycle_id']}.json").read_text())
        self.assertEqual(state["cycle_id"], saved["cycle_id"])
        self.assertIn("commands", saved)
        self.assertIn("attempts", saved)
        self.assertGreaterEqual(saved["attempts"]["plan"], 1)
        self.assertTrue(all("stdout" in command for command in saved["commands"]))

    def test_blocked_cycle_resumes_same_state_on_next_pass(self):
        harness = CoordinatorHarness(self.root)
        harness.plan_status = "blocked"
        harness.plan_blockers = ["temporary planner outage"]
        coordinator = harness.make_coordinator(harness.args())
        first = coordinator.run_once()
        self.assertEqual("blocked", first["phase"])
        self.assertEqual("plan", first["blocked_phase"])
        cycle_id = first["cycle_id"]

        harness.plan_status = "dependency-closed"
        harness.plan_blockers = []
        second = coordinator.run_once()

        self.assertEqual(cycle_id, second["cycle_id"])
        self.assertEqual("prepared", second["phase"])
        self.assertEqual("dry-run", second["status"])

    def test_new_candidate_set_supersedes_a_blocked_unmapped_cycle(self):
        harness = CoordinatorHarness(self.root)
        harness.cycle_plan_status = "blocked"
        harness.cycle_plan_blockers = ["unmapped infrastructure blocker"]
        first = harness.make_coordinator(harness.args()).run_once()
        self.assertEqual("blocked", first["status"])

        harness.candidate_ids = [CANDIDATE_B]
        harness.cycle_plan_status = "ready-for-assembly"
        harness.cycle_plan_blockers = []
        harness.plan_candidates = [
            {
                "candidate_id": CANDIDATE_B,
                "candidate": {"issue_refs": ["PRO-200"], "dependencies": []},
            }
        ]
        second = harness.make_coordinator(harness.args()).run_once()
        self.assertEqual("prepared", second["phase"])
        self.assertNotEqual(first["cycle_id"], second["cycle_id"])
        self.assertEqual([CANDIDATE_B], second["candidate_ids"])

    def test_staging_admission_is_accepted_by_review_contract(self):
        harness = CoordinatorHarness(self.root)
        state = harness.make_coordinator(harness.args()).run_once()
        staging_path = Path(state["staging_record"])
        manifest = {
            "repo": str(harness.repo.resolve()),
            "source_commit": SOURCE_COMMIT,
            "source_tree": SOURCE_TREE,
            "target_commit": TARGET_COMMIT,
            "target_tree": TARGET_TREE,
            "reviewed_commits": [SOURCE_COMMIT],
            "issues": ["PRO-100"],
        }
        stage, executions = review_contract.validate_staging_record(staging_path, manifest)
        self.assertEqual(coordinator_module.STAGING_SCHEMA, stage["schema"])
        self.assertEqual(["bb validate", "bb backstop"],
                         [item["command"] for item in executions])
        self.assertTrue(all(Path(item["ref"]).is_file() for item in executions))

    def test_repair_task_is_emitted_and_dispatched_for_failed_validation(self):
        harness = CoordinatorHarness(self.root)
        harness.validation_returncodes[0] = 1
        state = harness.make_coordinator(
            harness.args(apply=True, extra=["--repair-command", "repair-helper"])
        ).run_once()
        self.assertEqual("blocked", state["phase"])
        self.assertEqual("validate", state["blocked_phase"])
        task_path = Path(state["repair_task"])
        self.assertTrue(task_path.is_file())
        task = json.loads(task_path.read_text())
        self.assertEqual(coordinator_module.REPAIR_SCHEMA, task["schema"])
        self.assertEqual("qualification-failure", task["classification"])
        self.assertEqual(1, task["attempt"])
        self.assertTrue(harness.runner.commands("repair-helper"))
        self.assertEqual("validate:1", state["repair_dispatched_key"])

    def test_candidate_ids_are_derived_from_latest_include_dispositions(self):
        harness = CoordinatorHarness(self.root, candidate_ids=[])
        rows = [
            {"event": {"lane": "interactive", "commit": "1" * 40, "status": "INCLUDE",
                       "candidate_id": CANDIDATE_A, "issue_refs": ["PRO-1"]}},
            {"event": {"lane": "interactive", "commit": "1" * 40, "status": "HOLD",
                       "candidate_id": None, "issue_refs": ["PRO-1"]}},
            {"event": {"lane": "symphony", "commit": "2" * 40, "status": "INCLUDE",
                       "candidate_id": CANDIDATE_B, "issue_refs": ["PRO-2"]}},
            {"event": {"lane": "symphony", "commit": "3" * 40, "status": "INCLUDE",
                       "candidate_id": CANDIDATE_DEP, "issue_refs": ["PRO-3"]}},
            {"event": {"lane": "symphony", "commit": "3" * 40, "status": "INTEGRATED",
                       "candidate_id": None, "issue_refs": ["PRO-3"]}},
        ]
        harness.ledger.write_text(
            "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
        )
        harness.plan_candidates = [
            {
                "candidate_id": CANDIDATE_B,
                "candidate": {"issue_refs": ["PRO-2"], "dependencies": []},
            }
        ]
        state = harness.make_coordinator(harness.args()).run_once()

        self.assertEqual("prepared", state["phase"])
        plan_call = harness.runner.commands("plan")[0]["argv"]
        self.assertEqual(
            [CANDIDATE_B],
            harness._option_values(plan_call, "--candidate-ids"),
        )
        self.assertEqual([CANDIDATE_B], state["candidate_ids"])

    def test_candidate_plan_block_stops_before_cycle_plan(self):
        harness = CoordinatorHarness(self.root)
        harness.plan_status = "blocked"
        harness.plan_blockers = ["missing dependency deadbeef"]
        state = harness.make_coordinator(harness.args()).run_once()

        self.assertEqual("blocked", state["phase"])
        self.assertEqual("plan", state["blocked_phase"])
        self.assertTrue(any("missing dependency" in item for item in state["blockers"]))
        self.assertFalse(harness.runner.commands("cycle-plan"))
        self.assertFalse(harness.runner.commands("cycle-assemble"))

    def test_cycle_plan_block_stops_before_assembly(self):
        harness = CoordinatorHarness(self.root)
        harness.cycle_plan_status = "blocked"
        harness.cycle_plan_blockers = ["interactive commit has no disposition"]
        state = harness.make_coordinator(harness.args()).run_once()

        self.assertEqual("blocked", state["phase"])
        self.assertEqual("plan", state["blocked_phase"])
        self.assertTrue(any("no disposition" in item for item in state["blockers"]))
        self.assertFalse(harness.runner.commands("cycle-assemble"))

    def test_cycle_plan_candidate_blocker_is_held_and_unrelated_candidate_assembles(self):
        harness = CoordinatorHarness(
            self.root, candidate_ids=[CANDIDATE_A, CANDIDATE_B]
        )
        harness.cycle_plan_blocked_candidates = {CANDIDATE_A}
        commit_a = "a" * 40
        commit_b = "b" * 40
        harness.write_ledger([
            {"lane": "interactive", "commit": commit_a, "status": "INCLUDE",
             "candidate_id": CANDIDATE_A, "issue_refs": ["PRO-1"]},
            {"lane": "symphony", "commit": commit_b, "status": "INCLUDE",
             "candidate_id": CANDIDATE_B, "issue_refs": ["PRO-2"]},
        ])

        state = harness.make_coordinator(
            harness.args(apply=True), env=harness.env()
        ).run_once()

        self.assertEqual("prepared", state["phase"])
        self.assertEqual(1, len(harness.disposition_calls))
        call = harness.disposition_calls[0]
        self.assertEqual("interactive", call["lane"])
        self.assertEqual(commit_a, call["commit"])
        self.assertEqual("HOLD", call["status"])
        self.assertEqual(["PRO-1"], call["issue_refs"])
        self.assertIn(CANDIDATE_A, call["reason"])
        ledger = [
            json.loads(line)["event"]
            for line in harness.ledger.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual("HOLD", ledger[-1]["status"])
        self.assertIsNone(ledger[-1]["candidate_id"])
        cycle_calls = harness.runner.commands("cycle-plan")
        self.assertEqual(2, len(cycle_calls))
        self.assertEqual(
            [CANDIDATE_A, CANDIDATE_B],
            harness._option_values(cycle_calls[0]["argv"], "--candidate-ids"),
        )
        self.assertEqual(
            [CANDIDATE_B],
            harness._option_values(cycle_calls[1]["argv"], "--candidate-ids"),
        )
        assemble_calls = harness.runner.commands("cycle-assemble")
        self.assertTrue(assemble_calls)
        self.assertEqual(
            [CANDIDATE_B],
            harness._option_values(assemble_calls[0]["argv"], "--candidate-ids"),
        )
        held = state["held_candidates"]
        self.assertEqual([CANDIDATE_A], [row["candidate_id"] for row in held])
        self.assertIn(CANDIDATE_A, held[0]["reason"])
        self.assertEqual(
            [{"lane": "interactive", "commit": commit_a, "issue_refs": ["PRO-1"]}],
            held[0]["commits"],
        )
        summary = coordinator_module.summary(state)
        self.assertEqual(
            [CANDIDATE_A],
            [row["candidate_id"] for row in summary["held_candidates"]],
        )

    def test_cycle_plan_commit_blocker_is_mapped_through_latest_ledger(self):
        harness = CoordinatorHarness(self.root, candidate_ids=[CANDIDATE_B])
        commit_a = "a" * 40
        commit_b = "b" * 40
        harness.write_ledger([
            {"lane": "interactive", "commit": commit_a, "status": "INCLUDE",
             "candidate_id": CANDIDATE_A, "issue_refs": ["PRO-1"]},
            {"lane": "symphony", "commit": commit_b, "status": "INCLUDE",
             "candidate_id": CANDIDATE_B, "issue_refs": ["PRO-2"]},
        ])
        blocker = (
            "interactive commit is INCLUDE but is outside the selected "
            f"dependency closure: {commit_a}"
        )
        harness.cycle_plan_hook = lambda selected, call: (
            ("blocked", [blocker]) if call == 1 else None
        )

        state = harness.make_coordinator(
            harness.args(apply=True), env=harness.env()
        ).run_once()

        self.assertEqual("prepared", state["phase"])
        self.assertEqual(1, len(harness.disposition_calls))
        self.assertEqual(commit_a, harness.disposition_calls[0]["commit"])
        self.assertEqual(
            [CANDIDATE_A],
            [row["candidate_id"] for row in state["held_candidates"]],
        )
        self.assertTrue(harness.runner.commands("cycle-assemble"))

    def test_dependency_closure_pulling_held_candidate_back_stops(self):
        harness = CoordinatorHarness(
            self.root, candidate_ids=[CANDIDATE_A, CANDIDATE_B]
        )
        harness.plan_candidates = [
            {
                "candidate_id": CANDIDATE_B,
                "candidate": {"issue_refs": ["PRO-2"], "dependencies": [CANDIDATE_A]},
            },
            {
                "candidate_id": CANDIDATE_A,
                "candidate": {"issue_refs": ["PRO-1"], "dependencies": []},
            },
        ]
        harness.cycle_plan_blocked_candidates = {CANDIDATE_A}
        harness.write_ledger([
            {"lane": "interactive", "commit": "a" * 40, "status": "INCLUDE",
             "candidate_id": CANDIDATE_A, "issue_refs": ["PRO-1"]},
            {"lane": "symphony", "commit": "b" * 40, "status": "INCLUDE",
             "candidate_id": CANDIDATE_B, "issue_refs": ["PRO-2"]},
        ])

        state = harness.make_coordinator(
            harness.args(apply=True), env=harness.env()
        ).run_once()

        self.assertEqual("blocked", state["phase"])
        self.assertEqual(1, len(harness.disposition_calls))
        self.assertFalse(harness.runner.commands("cycle-assemble"))
        self.assertTrue(
            any("pulled held candidate" in item for item in state["blockers"])
        )
        self.assertEqual(
            [CANDIDATE_A],
            [row["candidate_id"] for row in state["held_candidates"]],
        )
        self.assertEqual(1, len(harness.runner.commands("cycle-plan")))

    def test_unmappable_cycle_plan_blocker_fails_closed_without_ledger_mutation(self):
        harness = CoordinatorHarness(
            self.root, candidate_ids=[CANDIDATE_A, CANDIDATE_B]
        )
        harness.cycle_plan_status = "blocked"
        harness.cycle_plan_blockers = ["interactive staging ancestry is unknown"]
        harness.write_ledger([
            {"lane": "interactive", "commit": "a" * 40, "status": "INCLUDE",
             "candidate_id": CANDIDATE_A, "issue_refs": ["PRO-1"]},
            {"lane": "symphony", "commit": "b" * 40, "status": "INCLUDE",
             "candidate_id": CANDIDATE_B, "issue_refs": ["PRO-2"]},
        ])
        before = harness.ledger.read_bytes()

        state = harness.make_coordinator(
            harness.args(apply=True), env=harness.env()
        ).run_once()

        self.assertEqual("blocked", state["phase"])
        self.assertEqual("plan", state["blocked_phase"])
        self.assertEqual([], harness.disposition_calls)
        self.assertEqual(before, harness.ledger.read_bytes())
        self.assertFalse(harness.runner.commands("cycle-assemble"))
        self.assertEqual([], state["held_candidates"])
        self.assertTrue(
            any("not candidate-specific" in item for item in state["blockers"])
        )

    def test_hold_is_not_repeated_when_plan_resumes(self):
        harness = CoordinatorHarness(
            self.root, candidate_ids=[CANDIDATE_A, CANDIDATE_B]
        )
        harness.write_ledger([
            {"lane": "interactive", "commit": "a" * 40, "status": "INCLUDE",
             "candidate_id": CANDIDATE_A, "issue_refs": ["PRO-1"]},
            {"lane": "symphony", "commit": "b" * 40, "status": "INCLUDE",
             "candidate_id": CANDIDATE_B, "issue_refs": ["PRO-2"]},
        ])

        def hook(selected, _call):
            if CANDIDATE_A in selected:
                return "blocked", [
                    f"{CANDIDATE_A} has no verified lane admission receipt"
                ]
            return "blocked", ["interactive staging ancestry is unknown"]

        harness.cycle_plan_hook = hook
        first = harness.make_coordinator(
            harness.args(apply=True), env=harness.env()
        ).run_once()
        self.assertEqual("blocked", first["phase"])
        self.assertEqual(1, len(harness.disposition_calls))
        held_before = list(first["held_candidates"])

        second = harness.make_coordinator(
            harness.args(apply=True), env=harness.env()
        ).run_once()

        self.assertEqual("blocked", second["phase"])
        self.assertEqual(1, len(harness.disposition_calls))
        self.assertEqual(held_before, second["held_candidates"])
        cycle_calls = harness.runner.commands("cycle-plan")
        self.assertEqual(
            [CANDIDATE_B],
            harness._option_values(cycle_calls[-1]["argv"], "--candidate-ids"),
        )

    def test_dry_run_reports_would_hold_without_mutating_ledger(self):
        harness = CoordinatorHarness(
            self.root, candidate_ids=[CANDIDATE_A, CANDIDATE_B]
        )
        harness.cycle_plan_blocked_candidates = {CANDIDATE_A}
        harness.write_ledger([
            {"lane": "interactive", "commit": "a" * 40, "status": "INCLUDE",
             "candidate_id": CANDIDATE_A, "issue_refs": ["PRO-1"]},
            {"lane": "symphony", "commit": "b" * 40, "status": "INCLUDE",
             "candidate_id": CANDIDATE_B, "issue_refs": ["PRO-2"]},
        ])
        before = harness.ledger.read_bytes()

        state = harness.make_coordinator(harness.args(apply=False)).run_once()

        self.assertEqual("blocked", state["phase"])
        self.assertEqual([], harness.disposition_calls)
        self.assertEqual(before, harness.ledger.read_bytes())
        self.assertFalse(harness.runner.commands("cycle-assemble"))
        self.assertEqual([], state["held_candidates"])
        would_hold = state["would_hold_candidates"]
        self.assertEqual(
            [CANDIDATE_A], [row["candidate_id"] for row in would_hold]
        )
        self.assertIn(CANDIDATE_A, would_hold[0]["reason"])
        summary = coordinator_module.summary(state)
        self.assertEqual(
            [CANDIDATE_A],
            [row["candidate_id"] for row in summary["would_hold_candidates"]],
        )

    def test_dry_run_prepares_and_stops_without_authorization_or_linear(self):
        harness = CoordinatorHarness(self.root)
        linear = FakeLinear()
        state = harness.make_coordinator(harness.args(apply=False), linear=linear).run_once()

        self.assertEqual("prepared", state["phase"])
        self.assertEqual("dry-run", state["status"])
        self.assertTrue(harness.runner.commands("symphony_integration_review.py", "prepare"))
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "authorize"))
        self.assertFalse(harness.runner.commands("auth-helper"))
        self.assertEqual([], linear.created)
        self.assertEqual([], linear.routed)
        self.assertFalse(harness.runner.commands("cycle-record"))

    def test_apply_without_linear_config_stops_at_prepared(self):
        harness = CoordinatorHarness(self.root)
        state = harness.make_coordinator(harness.args(apply=True), env=harness.env()).run_once()

        self.assertEqual("prepared", state["phase"])
        self.assertEqual("linear-config-missing", state["status"])
        self.assertTrue(any("LINEAR_API_KEY" in item for item in state["blockers"]))
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "authorize"))

    def test_apply_with_token_but_without_team_stops_at_prepared(self):
        harness = CoordinatorHarness(self.root)
        env = harness.env(LINEAR_API_KEY="token")
        state = harness.make_coordinator(harness.args(apply=True), env=env).run_once()

        self.assertEqual("prepared", state["phase"])
        self.assertEqual("linear-config-missing", state["status"])
        self.assertTrue(any("team configuration" in item for item in state["blockers"]))

    def test_auto_stability_snapshot_is_bound_into_authorization(self):
        harness = CoordinatorHarness(self.root)
        env = harness.apply_env(
            SYMPHONY_COORDINATOR_AUTO_STABILITY_SNAPSHOT="1",
            PRF_DEV_INTEGRATION_STABILITY_SNAPSHOT="",
        )
        coordinator = harness.make_coordinator(harness.args(apply=True), env=env, linear=FakeLinear())

        state = coordinator.run_once()

        self.assertEqual("awaiting-promotion", state["phase"])
        snapshot = Path(state["stability_snapshot"])
        self.assertTrue(snapshot.is_file())
        self.assertEqual(
            ["integration", "stability", "snapshot"],
            harness.runner.commands("stability", "snapshot")[0]["argv"][1:4],
        )
        authorize = harness.runner.commands("symphony_integration_review.py", "authorize")[0]
        self.assertEqual(str(snapshot), authorize["env"]["PRF_DEV_INTEGRATION_STABILITY_SNAPSHOT"])

    def test_prepare_authorize_and_route_flow_uses_trusted_helper(self):
        harness = CoordinatorHarness(self.root, review_issue=None)
        linear = FakeLinear(identifier="PRO-900")
        env = harness.apply_env(
            SYMPHONY_COORDINATOR_AUTH_COMMAND="/opt/auth-helper --profile integration",
        )
        state = harness.make_coordinator(harness.args(apply=True), env=env, linear=linear).run_once()

        self.assertEqual("awaiting-promotion", state["phase"])
        self.assertEqual("waiting", state["status"])
        self.assertEqual("PRO-900", state["review_issue"])
        self.assertEqual(1, len(linear.created))
        self.assertIn(state["cycle_id"], linear.created[0]["title"])
        self.assertEqual(1, len(linear.routed))
        self.assertEqual("In Review", linear.routed[0]["state_name"])
        self.assertEqual(
            ["symphony-integration", "symphony-integration-review"],
            linear.routed[0]["labels"],
        )
        helper_call = harness.runner.commands("auth-helper")[0]
        self.assertEqual(
            ["/opt/auth-helper", "--profile", "integration", str(harness.repo),
             "PRO-900", SOURCE_COMMIT, TARGET_COMMIT],
            helper_call["argv"],
        )
        self.assertEqual(
            env["PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE"],
            helper_call["env"]["PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE"],
        )
        # The helper writes the configured response path; it cannot mutate the
        # coordinator's environment, so the authorize child receives the same
        # explicitly configured PRF_DEV_INTEGRATION_* values.
        self.assertTrue(Path(env["PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE"]).is_file())
        authorize_call = harness.runner.commands("symphony_integration_review.py", "authorize")[0]
        self.assertEqual(
            env["PRF_DEV_INTEGRATION_REPOSITORY_ID"],
            authorize_call["env"]["PRF_DEV_INTEGRATION_REPOSITORY_ID"],
        )
        self.assertEqual(
            env["PRF_DEV_INTEGRATION_AGENT_AUTH_STATE"],
            authorize_call["env"]["PRF_DEV_INTEGRATION_AGENT_AUTH_STATE"],
        )
        prepare_index = harness.runner.index_of("symphony_integration_review.py", "prepare")
        helper_index = harness.runner.index_of("auth-helper")
        authorize_index = harness.runner.index_of("symphony_integration_review.py", "authorize")
        self.assertLess(prepare_index, helper_index)
        self.assertLess(helper_index, authorize_index)
        self.assertEqual(
            coordinator_module.AUTHORIZATION_SCHEMA,
            json.loads(Path(state["authorization_record"]).read_text())["schema"],
        )

    def test_authorize_retry_obtains_a_fresh_one_use_helper_challenge(self):
        harness = CoordinatorHarness(self.root, review_issue=None)
        linear = FakeLinear(identifier="PRO-900")
        env = harness.apply_env(SYMPHONY_COORDINATOR_AUTH_COMMAND="/opt/auth-helper")
        coordinator = harness.make_coordinator(harness.args(apply=True), env=env, linear=linear)
        harness.auth_helper_returncode = 1
        first = coordinator.run_once()

        self.assertEqual("blocked", first["phase"])
        self.assertEqual("authorize", first["blocked_phase"])
        self.assertEqual(1, len(harness.runner.commands("auth-helper")))
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "authorize"))

        harness.auth_helper_returncode = 0
        second = coordinator.run_once()

        self.assertEqual("awaiting-promotion", second["phase"])
        self.assertEqual(2, len(harness.runner.commands("auth-helper")))
        self.assertEqual(1, len(harness.runner.commands("symphony_integration_review.py", "authorize")))

    def test_auth_helper_does_not_replace_required_auth_env(self):
        harness = CoordinatorHarness(self.root)
        for missing in coordinator_module.AUTH_ENV:
            env = harness.apply_env()
            env.pop(missing)
            state = harness.make_coordinator(
                harness.args(apply=True), env=env, linear=FakeLinear()
            ).run_once()

            self.assertEqual("blocked", state["phase"])
            self.assertEqual("authorize", state["blocked_phase"])
            self.assertTrue(
                any(missing in item for item in state["blockers"]),
                (missing, state["blockers"]),
            )
        self.assertFalse(harness.runner.commands("auth-helper"))
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "authorize"))

    def test_resume_from_prepared_skips_completed_phases(self):
        harness = CoordinatorHarness(self.root)
        first = harness.make_coordinator(harness.args(apply=False)).run_once()
        self.assertEqual("prepared", first["phase"])

        resumed_runner = FakeRunner(harness._handle)
        resumed = Coordinator(
            harness.args(apply=False),
            runner=resumed_runner,
            env=harness.env(),
            clock=lambda: 3_000,
        )
        state = resumed.run_once()
        self.assertEqual("prepared", state["phase"])
        self.assertEqual([], resumed_runner.calls)

        # Now apply from the same prepared state: only authorization/routing
        # should happen; plan, assembly, validation, and prepare stay skipped.
        harness.runner = resumed_runner
        linear = FakeLinear()
        env = harness.apply_env()
        applied = Coordinator(
            harness.args(apply=True),
            runner=resumed_runner,
            env=env,
            clock=lambda: 4_000,
            linear_client_factory=lambda token: linear,
        ).run_once()
        self.assertEqual("awaiting-promotion", applied["phase"])
        self.assertFalse(resumed_runner.commands("candidate", "plan"))
        self.assertFalse(resumed_runner.commands("candidate", "cycle-assemble"))
        self.assertFalse(resumed_runner.commands("symphony_integration_review.py", "prepare"))
        self.assertTrue(resumed_runner.commands("symphony_integration_review.py", "authorize"))
        self.assertEqual(1, len(linear.routed))

        # A third pass must not repeat authorization or routing.
        resumed_runner.calls.clear()
        again = Coordinator(
            harness.args(apply=True),
            runner=resumed_runner,
            env=env,
            clock=lambda: 5_000,
            linear_client_factory=lambda token: linear,
        ).run_once()
        self.assertEqual("awaiting-promotion", again["phase"])
        self.assertEqual([], resumed_runner.calls)
        self.assertEqual(1, len(linear.routed))

    def test_promotion_is_verified_and_recorded_once(self):
        harness = CoordinatorHarness(self.root)
        env = harness.apply_env()
        linear = FakeLinear()
        first = harness.make_coordinator(harness.args(apply=True), env=env, linear=linear).run_once()
        self.assertEqual("awaiting-promotion", first["phase"])
        harness.write_promotion(harness.review_root)

        recorded = harness.make_coordinator(harness.args(apply=True), env=env, linear=linear).run_once()
        self.assertEqual("recorded", recorded["phase"])
        self.assertEqual("complete", recorded["status"])
        self.assertEqual(1, len(harness.runner.commands("integration", "verify")))
        self.assertEqual(1, len(harness.runner.commands("candidate", "cycle-record")))
        self.assertTrue(Path(recorded["epoch_record"]).is_file())

        harness.runner.calls.clear()
        repeated = harness.make_coordinator(harness.args(apply=True), env=env, linear=linear).run_once()
        self.assertEqual("recorded", repeated["phase"])
        self.assertEqual([], harness.runner.calls)
        self.assertEqual(1, len(linear.routed))
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "authorize"))

    def test_existing_epoch_is_adopted_without_calling_cycle_record(self):
        harness = CoordinatorHarness(self.root)
        env = harness.apply_env()
        linear = FakeLinear()
        harness.make_coordinator(harness.args(apply=True), env=env, linear=linear).run_once()
        promotion = harness.write_promotion(harness.review_root)

        # Simulate a crash after prf-dev wrote the epoch but before the
        # coordinator persisted its final state.
        state_path = next(harness.cycle_root.glob("*.json"))
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assembly_path = Path(state["assembly_record"])
        assembly = json.loads(assembly_path.read_text(encoding="utf-8"))
        epoch = {
            "schema": coordinator_module.EPOCH_SCHEMA,
            "status": "integrated",
            "assembly": {
                "ref": str(assembly_path.resolve()),
                "sha256": sha256_file(assembly_path),
                "commit": assembly["commit"],
                "tree": assembly["tree"],
            },
            "promotion": {
                "ref": str(promotion.resolve()),
                "sha256": sha256_file(promotion),
            },
        }
        epoch_path = Path(state["assembly_record"]).parent / "integration-epoch.json"
        epoch_path.write_text(json.dumps(epoch, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        recorded = harness.make_coordinator(harness.args(apply=True), env=env, linear=linear).run_once()
        self.assertEqual("recorded", recorded["phase"])
        self.assertFalse(harness.runner.commands("candidate", "cycle-record"))
        self.assertTrue(harness.runner.commands("integration", "verify"))

    def test_missing_validation_config_fails_closed(self):
        harness = CoordinatorHarness(self.root)
        missing = self.root / "does-not-exist.json"
        args = harness.args(extra=["--validation-config", str(missing)])
        state = harness.make_coordinator(args).run_once()

        self.assertEqual("blocked", state["phase"])
        self.assertEqual("validate", state["blocked_phase"])
        self.assertTrue(any("validation config" in item for item in state["blockers"]))
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "prepare"))
        self.assertFalse(harness.runner.validation_calls())
        self.assertFalse(list(harness.cycle_root.glob("*/staging-admission.json")))

    def test_failed_validation_blocks_before_prepare(self):
        harness = CoordinatorHarness(self.root)
        harness.validation_returncodes = [0, 1]
        harness.validation_stdout = ["validate ok", "backstop failed"]
        state = harness.make_coordinator(harness.args()).run_once()

        self.assertEqual("blocked", state["phase"])
        self.assertEqual("validate", state["blocked_phase"])
        self.assertTrue(any("bb backstop" in item for item in state["blockers"]))
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "prepare"))
        staging = list(harness.cycle_root.glob("*/staging-admission.json"))
        self.assertEqual([], staging)

    def test_validation_uses_isolated_helper_and_command_execution_artifacts(self):
        harness = CoordinatorHarness(self.root)
        env = harness.env(
            PRF_DEV_ROUTINE_CODER_KEY="/keys/coder",
            PRF_DEV_ROUTINE_REVIEWER_KEY="/keys/reviewer",
            PRF_DEV_ROUTINE_STAGER_KEY="/keys/stager",
            SYMPHONY_MASKED_CREDENTIAL_PATHS=os.pathsep.join(
                ["/secrets/alpha", "/secrets/beta"]
            ),
        )
        state = harness.make_coordinator(harness.args(), env=env).run_once()

        self.assertEqual("prepared", state["phase"])
        calls = harness.runner.validation_calls()
        self.assertEqual(2, len(calls))
        commands = []
        for call in calls:
            argv = call["argv"]
            self.assertEqual(sys.executable, argv[0])
            self.assertEqual(str(coordinator_module.VALIDATION_HELPER), argv[1])
            separator = argv.index("--")
            commands.append(argv[separator + 1:])
            self.assertEqual(
                ["/keys/coder", "/keys/reviewer", "/keys/stager"],
                harness._option_values_all(argv, "--signer-key"),
            )
            self.assertEqual(
                ["/secrets/alpha", "/secrets/beta"],
                harness._option_values_all(argv, "--mask-path"),
            )
            self.assertEqual(str(harness.repo.resolve()), harness._option(argv, "--repo"))
            self.assertEqual(SOURCE_TREE, harness._option(argv, "--expected-tree"))
        self.assertEqual([["bb", "validate"], ["bb", "backstop"]], commands)

        staging = json.loads(Path(state["staging_record"]).read_text(encoding="utf-8"))
        self.assertEqual(
            ["bb validate", "bb backstop"],
            [item["command"] for item in staging["validation_evidence"]],
        )
        for item in staging["validation_evidence"]:
            self.assertEqual({"command", "status", "tree", "ref", "sha256"}, set(item))
            self.assertEqual("passed", item["status"])
            self.assertEqual(SOURCE_TREE, item["tree"])
            artifact_path = Path(item["ref"])
            self.assertEqual(sha256_file(artifact_path), item["sha256"])
            artifact = json.loads(artifact_path.read_text(encoding="utf-8"))
            self.assertEqual("symphony.command-execution.v1", artifact["schema"])
            self.assertEqual(0, artifact["exit_code"])
            self.assertEqual(SOURCE_TREE, artifact["candidate_tree_before"])
            self.assertEqual(SOURCE_TREE, artifact["candidate_tree_after"])
            self.assertEqual(item["command"], shlex.join(artifact["configured_argv"]))
            self.assertEqual(artifact["command"], shlex.join(artifact["argv"]))
            self.assertEqual("/run/symphony-tools/command", artifact["argv"][0])
            self.assertIn("--unshare-net", artifact["runner_argv"])
            self.assertIn("--tmpfs", artifact["runner_argv"])
            self.assertIn("/home", artifact["runner_argv"])
            self.assertEqual(
                ["/keys/coder", "/keys/reviewer", "/keys/stager"],
                artifact["masked_signer_keys"],
            )

        # The aggregate staging record must remain consumable by the
        # independent integration review contract (exact commands, tree,
        # external artifact refs, and digests).
        manifest = {
            "repo": str(harness.repo.resolve()),
            "source_commit": SOURCE_COMMIT,
            "target_commit": TARGET_COMMIT,
            "source_tree": SOURCE_TREE,
            "target_tree": TARGET_TREE,
            "reviewed_commits": [SOURCE_COMMIT],
            "issues": ["PRO-100"],
        }
        stage, normalized = review_contract.validate_staging_record(
            Path(state["staging_record"]), manifest
        )
        self.assertEqual("admitted", stage["status"])
        self.assertEqual(2, len(normalized))

    def test_validation_rejects_candidate_tree_mutation(self):
        harness = CoordinatorHarness(self.root)
        harness.validation_tree_after[1] = "f" * 40
        state = harness.make_coordinator(harness.args()).run_once()

        self.assertEqual("blocked", state["phase"])
        self.assertEqual("validate", state["blocked_phase"])
        self.assertTrue(
            any(
                "did not preserve the assembled candidate tree" in item
                and "bb backstop" in item
                and "f" * 40 in item
                for item in state["blockers"]
            )
        )
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "prepare"))
        self.assertEqual([], list(harness.cycle_root.glob("*/staging-admission.json")))

    def test_validation_rejects_wrong_tree_before_command(self):
        harness = CoordinatorHarness(self.root)
        harness.validation_tree_before[0] = "e" * 40
        harness.validation_tree_after[0] = "e" * 40
        state = harness.make_coordinator(harness.args()).run_once()

        self.assertEqual("blocked", state["phase"])
        self.assertEqual("validate", state["blocked_phase"])
        self.assertTrue(
            any(
                "did not preserve the assembled candidate tree" in item
                and "bb validate" in item
                for item in state["blockers"]
            )
        )
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "prepare"))

    def test_isolated_validation_helper_failure_blocks_before_prepare(self):
        harness = CoordinatorHarness(self.root)
        harness.validation_helper_failures.add(0)
        state = harness.make_coordinator(harness.args()).run_once()

        self.assertEqual("blocked", state["phase"])
        self.assertEqual("validate", state["blocked_phase"])
        self.assertTrue(
            any("isolated validation helper exited" in item for item in state["blockers"])
        )
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "prepare"))
        self.assertEqual([], list(harness.cycle_root.glob("*/staging-admission.json")))

    def test_isolated_validation_helper_must_leave_artifact(self):
        harness = CoordinatorHarness(self.root)
        harness.validation_helper_writes = False
        state = harness.make_coordinator(harness.args()).run_once()

        self.assertEqual("blocked", state["phase"])
        self.assertEqual("validate", state["blocked_phase"])
        self.assertTrue(
            any("did not leave a regular artifact" in item for item in state["blockers"])
        )
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "prepare"))

    def test_isolated_validation_helper_nonzero_after_artifact_blocks(self):
        harness = CoordinatorHarness(self.root)
        harness.validation_helper_returncodes[0] = 2
        state = harness.make_coordinator(harness.args()).run_once()

        self.assertEqual("blocked", state["phase"])
        self.assertEqual("validate", state["blocked_phase"])
        self.assertTrue(
            any("isolated validation helper exited 2" in item for item in state["blockers"])
        )
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "prepare"))

    def test_multi_commit_assembly_is_accepted_and_staged(self):
        harness = CoordinatorHarness(self.root)
        harness.multi_commit_assembly = True
        state = harness.make_coordinator(harness.args()).run_once()

        self.assertEqual("prepared", state["phase"])
        staging = json.loads(Path(state["staging_record"]).read_text(encoding="utf-8"))
        self.assertEqual(["9" * 40, SOURCE_COMMIT], staging["included_commits"])
        self.assertEqual(TARGET_COMMIT, staging["target_commit"])

    def test_existing_staging_evidence_is_adopted_without_rerunning_validation(self):
        harness = CoordinatorHarness(self.root)
        first = harness.make_coordinator(harness.args()).run_once()
        self.assertEqual("prepared", first["phase"])
        state_path = harness.cycle_root / f"{first['cycle_id']}.json"
        # Simulate losing coordinator state after all durable evidence was
        # written.  The same deterministic cycle recovers from artifacts.
        state_path.unlink()
        harness.runner.calls.clear()

        resumed = harness.make_coordinator(harness.args()).run_once()
        self.assertEqual("prepared", resumed["phase"])
        self.assertEqual([], harness.runner.validation_calls())
        self.assertFalse(harness.runner.commands("auth-helper"))
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "prepare"))
        self.assertTrue(Path(resumed["review_manifest"]).is_file())

    def test_existing_staging_evidence_for_another_candidate_is_rejected(self):
        harness = CoordinatorHarness(self.root)
        first = harness.make_coordinator(harness.args()).run_once()
        staging_path = Path(first["staging_record"])
        staging = json.loads(staging_path.read_text(encoding="utf-8"))
        staging["source_commit"] = "f" * 40
        staging_path.write_text(json.dumps(staging, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        state_path = harness.cycle_root / f"{first['cycle_id']}.json"
        state_path.unlink()
        harness.runner.calls.clear()

        blocked = harness.make_coordinator(harness.args()).run_once()
        self.assertEqual("blocked", blocked["phase"])
        self.assertEqual("validate", blocked["blocked_phase"])
        self.assertTrue(any("does not match this cycle" in item for item in blocked["blockers"]))
        self.assertEqual([], harness.runner.validation_calls())

    def test_review_already_submitted_skips_authorization_and_routing(self):
        harness = CoordinatorHarness(self.root)
        env = harness.apply_env()
        linear = FakeLinear()
        first = harness.make_coordinator(harness.args(apply=True), env=env, linear=linear).run_once()
        self.assertEqual("awaiting-promotion", first["phase"])
        decision = {
            "schema": "symphony.integration-review-decision.v1",
            "status": "changes_requested",
            "source_commit": SOURCE_COMMIT,
            "target_commit": TARGET_COMMIT,
            "source_tree": SOURCE_TREE,
            "target_tree": TARGET_TREE,
            "reviewed_commits": [SOURCE_COMMIT],
            "reviewer": "symphony-integration-reviewer",
            "issues": ["PRO-100"],
            "findings": ["needs a repair"],
        }
        decision_path = harness.review_root / "decisions" / "PRO-900.json"
        decision_path.parent.mkdir(parents=True, exist_ok=True)
        decision_path.write_text(json.dumps(decision, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        harness.runner.calls.clear()
        linear.routed.clear()

        blocked = harness.make_coordinator(harness.args(apply=True), env=env, linear=linear).run_once()
        self.assertEqual("blocked", blocked["phase"])
        self.assertEqual("review", blocked["blocked_phase"])
        self.assertTrue(any("needs a repair" in item for item in blocked["blockers"]))
        self.assertEqual([], harness.runner.commands("symphony_integration_review.py", "authorize"))
        self.assertEqual([], linear.routed)

    def test_missing_review_issue_without_apply_stops_at_validated(self):
        harness = CoordinatorHarness(self.root, review_issue=None)
        state = harness.make_coordinator(harness.args()).run_once()

        self.assertEqual("validated", state["phase"])
        self.assertEqual("needs-review-issue", state["status"])
        self.assertTrue(any("--review-issue" in item for item in state["blockers"]))
        self.assertFalse(harness.runner.commands("symphony_integration_review.py", "prepare"))


if __name__ == "__main__":
    unittest.main()