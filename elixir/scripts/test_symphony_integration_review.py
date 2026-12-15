"""Tests for exact candidate binding in the aggregate integration reviewer handoff."""

import importlib.util
import hashlib
import json
from io import BytesIO
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from argparse import Namespace
from unittest.mock import patch

SCRIPT = Path(__file__).with_name("symphony_integration_review.py")
PRF_DEV_ROOT = Path(__file__).resolve().parents[3] / "prf-dev"
sys.path.insert(0, str(PRF_DEV_ROOT / "src"))
from prf_dev.integration import JJRepository, staging_stability_snapshot, check_staging_stability


spec = importlib.util.spec_from_file_location("symphony_integration_review", SCRIPT)
review = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = review
spec.loader.exec_module(review)


def run(args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class IntegrationReviewHandoffTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.config = self.root / "config"
        self.config.mkdir()
        self.old_xdg = os.environ.get("XDG_CONFIG_HOME")
        os.environ["XDG_CONFIG_HOME"] = str(self.config)
        run(["jj", "git", "init", "--colocate", str(self.repo)])
        run(["jj", "-R", str(self.repo), "config", "set", "--repo", "user.name", "Test Reviewer"])
        run(["jj", "-R", str(self.repo), "config", "set", "--repo", "user.email", "reviewer@example.invalid"])
        run(["jj", "--ignore-working-copy", "-R", str(self.repo), "bookmark", "create", "integration", "-r", "@"])
        (self.repo / "feature.txt").write_text("review candidate\n", encoding="utf-8")
        run(["jj", "-R", str(self.repo), "new", "-m", "candidate change"])
        self.source = review.resolve(self.repo, "@")
        self.target = review.resolve(self.repo, "integration")
        run(["jj", "--ignore-working-copy", "-R", str(self.repo), "bookmark", "create", "main", "-r", self.target])
        for ref in ("agent-c-staging", "symphony-staging"):
            run(["jj", "--ignore-working-copy", "-R", str(self.repo), "bookmark", "create", ref, "-r", self.source])
        self.remote = self.root / "origin.git"
        run(["git", "init", "--bare", str(self.remote)])
        run(["jj", "-R", str(self.repo), "git", "remote", "add", "origin", str(self.remote)])
        run(["git", "-C", str(self.repo), "push", "origin", f"{self.target}:refs/heads/main"])
        run(["jj", "-R", str(self.repo), "git", "fetch", "--remote", "origin", "--branch", "main"])
        now = int(time.time())
        snapshot = staging_stability_snapshot(JJRepository(self.repo), observed_at=now - 601)
        snapshot_path = self.root / "staging-stability-snapshot.json"
        snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")
        self.stability_snapshot_path = snapshot_path
        self.stability_path = self.root / "staging-stability-check.json"
        stability = check_staging_stability(JJRepository(self.repo), snapshot_path, now=now)
        self.stability_path.write_text(json.dumps(stability), encoding="utf-8")
        self.review_root = self.root / "review-evidence"
        self.issue = "PRO-900"
        self.validation_path = self.root / "validation.log"
        self.validation_path.write_text("backstop passed\n", encoding="utf-8")

    def tearDown(self):
        if self.old_xdg is None:
            os.environ.pop("XDG_CONFIG_HOME", None)
        else:
            os.environ["XDG_CONFIG_HOME"] = self.old_xdg
        self.temp.cleanup()

    def manifest(self):
        return json_load(self.review_root / "manifests" / f"{self.issue}.json")

    def prepare(self, issues):
        stage_path = self.root / f"staging-{len(issues)}.json"
        stage_path.write_text(json.dumps({
            "schema": "prf-dev.staging-admission.v1", "status": "admitted",
            "source_commit": self.source, "target_commit": self.target,
            "source_tree": review.tree(self.repo, self.source), "target_tree": review.tree(self.repo, self.target),
            "included_commits": review.exact_range(self.repo, self.target, self.source), "issues": issues,
            "validation_evidence": [{
                "command": command, "status": "passed", "tree": review.tree(self.repo, self.source),
                "ref": str(self.validation_path), "sha256": hashlib.sha256(self.validation_path.read_bytes()).hexdigest(),
            } for command in ("bb validate", "bb backstop")],
        }), encoding="utf-8")
        return review.prepare(Namespace(
            issue=self.issue, repo=self.repo, source_commit=self.source, target_ref="integration",
            issues=issues, staging_record=stage_path, review_root=self.review_root,
        ))

    def decision_document(self, manifest, status="approved", findings=None):
        return {
            "schema": "symphony.integration-review-decision.v1", "status": status,
            "source_commit": manifest["source_commit"], "target_commit": manifest["target_commit"],
            "source_tree": manifest["source_tree"], "target_tree": manifest["target_tree"],
            "reviewed_commits": manifest["reviewed_commits"], "reviewer": "symphony-integration-reviewer",
            "issues": manifest["issues"], "findings": findings or [],
        }

    def authorization_document(self, manifest):
        return {
            "schema": "prf-dev.interactive-agent-authentication.v1",
            "status": "authenticated", "principal": "agent-c-staging",
            "workspace_id": "agent-c-staging",
            "role": "integration-promoter", "repository_id": "protocol-robustness-framework",
            "source_ref": manifest["source_commit"],
            "commit": manifest["source_commit"], "tree": manifest["source_tree"],
            "target_ref": "integration", "target_commit": manifest["target_commit"],
            "trust_policy_root": "sha256:" + "f" * 64,
            "challenge_id": "test-challenge", "consumed_at": int(time.time()),
        }

    def write_decision(self, directory, manifest, status="approved", findings=None):
        path = Path(directory) / "review-decision.json"
        path.write_text(json.dumps(self.decision_document(manifest, status, findings)), encoding="utf-8")
        return path

    def authorize_record(self, manifest, authorization, with_snapshot=False):
        env = {
            "PRF_DEV_ROOT": str(PRF_DEV_ROOT),
            "PRF_DEV_INTEGRATION_REPOSITORY_ID": "protocol-robustness-framework",
            "PRF_DEV_INTEGRATION_AGENT_TRUST_POLICY": str(self.root / "trust.json"),
            "PRF_DEV_INTEGRATION_AGENT_AUTH_STATE": str(self.root / "auth-state.json"),
            "PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE": str(self.root / "auth-response.json"),
        }
        if with_snapshot:
            env["PRF_DEV_INTEGRATION_STABILITY_SNAPSHOT"] = str(self.stability_snapshot_path)
        with patch.dict(os.environ, env, clear=False), \
                patch("prf_dev.agent_auth.verify_response", return_value=authorization) as verify_auth:
            authorized = review.authorize(Namespace(
                issue=self.issue, repo=self.repo, review_root=self.review_root,
            ))
        return authorized, verify_auth

    def test_pre_routing_promoter_authorization_is_retained_for_the_review(self):
        self.prepare(["PRO-101"])
        manifest = self.manifest()
        authorization = self.authorization_document(manifest)
        with patch.dict(os.environ, {
            "PRF_DEV_ROOT": str(PRF_DEV_ROOT),
            "PRF_DEV_INTEGRATION_REPOSITORY_ID": "protocol-robustness-framework",
            "PRF_DEV_INTEGRATION_STABILITY_SNAPSHOT": str(self.stability_snapshot_path),
            "PRF_DEV_INTEGRATION_AGENT_TRUST_POLICY": str(self.root / "trust.json"),
            "PRF_DEV_INTEGRATION_AGENT_AUTH_STATE": str(self.root / "auth-state.json"),
            "PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE": str(self.root / "auth-response.json"),
        }), patch("prf_dev.agent_auth.verify_response", return_value=authorization) as verify_auth:
            authorized = review.authorize(Namespace(
                issue=self.issue, repo=self.repo, review_root=self.review_root,
            ))
        self.assertEqual("authorized", authorized["status"])
        self.assertTrue(Path(authorized["authorization_record"]).is_file())
        self.assertTrue(Path(authorized["stability_snapshot"]).is_file())
        verify_auth.assert_called_once()

        decision_path = self.write_decision(self.root, manifest)
        with patch.dict(os.environ, {
            "SYMPHONY_REVIEWER_ID": "symphony-integration-reviewer",
            "PRF_DEV_ROOT": str(PRF_DEV_ROOT),
            "PRF_DEV_INTEGRATION_STABILITY_REPORT": str(self.root / "missing-report.json"),
        }, clear=False), patch(
            "symphony_integration_review.transition_review_issue_to_state", return_value="done"
        ), patch(
            "prf_dev.agent_auth.verify_response",
            side_effect=AssertionError("pre-routing authorization should be reused"),
        ):
            for name in ("PRF_DEV_INTEGRATION_REPOSITORY_ID", "PRF_DEV_INTEGRATION_AGENT_TRUST_POLICY",
                         "PRF_DEV_INTEGRATION_AGENT_AUTH_STATE", "PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE",
                         "PRF_DEV_INTEGRATION_STABILITY_SNAPSHOT"):
                os.environ.pop(name, None)
            result = review.record(Namespace(
                issue=self.issue, repo=self.repo, review_root=self.review_root, decision=decision_path,
            ))
        self.assertEqual("promoted", result["promotion_status"], result)
        self.assertEqual(authorized["authorization_record"], result["promotion_authorization_record"])

    def test_staging_record_race_cannot_substitute_unpinned_bytes(self):
        self.prepare(["PRO-101"])
        manifest = self.manifest()
        decision_path = self.write_decision(self.root, manifest)
        authorization = self.authorization_document(manifest)
        self.authorize_record(manifest, authorization)
        original_validate = review.validate_staging_record
        mutated = [False]

        def mutate_after_read(path, manifest_arg, payload=None):
            result = original_validate(path, manifest_arg, payload)
            if payload is not None and not mutated[0]:
                mutated[0] = True
                path.write_text('{"changed":"after-pinned-read"}\n', encoding="utf-8")
            return result

        with patch.dict(os.environ, {
            "SYMPHONY_REVIEWER_ID": "symphony-integration-reviewer",
            "PRF_DEV_ROOT": str(PRF_DEV_ROOT),
            "PRF_DEV_INTEGRATION_STABILITY_REPORT": str(self.stability_path),
        }), patch(
            "symphony_integration_review.transition_review_issue_to_state", return_value="todo"
        ), patch.object(review, "validate_staging_record", side_effect=mutate_after_read):
            result = review.record(Namespace(
                issue=self.issue, repo=self.repo, review_root=self.review_root, decision=decision_path,
            ))
        self.assertTrue(mutated[0])
        self.assertEqual("blocked", result["promotion_status"], result)
        self.assertEqual(self.target, review.resolve(self.repo, "integration"))
        self.assertTrue(Path(result["admission_record"]).is_file())

    def test_stability_snapshot_produces_a_fresh_promotion_report(self):
        self.prepare(["PRO-101"])
        manifest = self.manifest()
        decision_path = self.write_decision(self.root, manifest)
        authorization = self.authorization_document(manifest)
        self.authorize_record(manifest, authorization, with_snapshot=True)
        with patch.dict(os.environ, {
            "SYMPHONY_REVIEWER_ID": "symphony-integration-reviewer",
            "PRF_DEV_ROOT": str(PRF_DEV_ROOT),
            "PRF_DEV_INTEGRATION_STABILITY_REPORT": str(self.root / "missing-report.json"),
        }), patch(
            "symphony_integration_review.transition_review_issue_to_state", return_value="done"
        ):
            result = review.record(Namespace(
                issue=self.issue, repo=self.repo, review_root=self.review_root, decision=decision_path,
            ))
        self.assertEqual("promoted", result["promotion_status"], result)
        stability_path = self.review_root / "promotions" / f"{self.issue}-stability.json"
        self.assertEqual("stable", json_load(stability_path)["status"])

    def test_stability_waits_only_for_the_remaining_quiet_window(self):
        snapshot = self.root / "wait-snapshot.json"
        snapshot.write_text(json.dumps({"observed_at": 999_900}), encoding="utf-8")
        with patch.object(review.time, "time", return_value=1_000_000), \
                patch.object(review.time, "sleep") as sleep:
            review._wait_for_stability_window(snapshot)
        sleep.assert_called_once_with(500)

        snapshot.write_text(json.dumps({"observed_at": 999_000}), encoding="utf-8")
        with patch.object(review.time, "time", return_value=1_000_000), \
                patch.object(review.time, "sleep") as sleep:
            review._wait_for_stability_window(snapshot)
        sleep.assert_not_called()

    def test_prepares_context_and_records_exact_aggregate_review(self):
        prepared = self.prepare(["PRO-101", "PRO-102"])
        self.assertEqual("prepared", prepared["status"])
        manifest = self.manifest()

        workspace = self.root / "reviewer"
        workspace.mkdir()
        with patch("symphony_integration_review.subprocess.run", wraps=subprocess.run) as run_spy:
            context = review.context(Namespace(
                issue=self.issue, repo=self.repo, review_root=self.review_root, workspace=workspace,
            ))
        self.assertEqual("ready", context["status"])
        context_doc = json_load(workspace / "review-context.json")
        self.assertEqual("candidate.diff", context_doc["candidate_diff"])
        self.assertEqual("staging-admission.json", context_doc["staging_admission"])
        candidate_diff = (workspace / context_doc["candidate_diff"]).read_bytes()
        self.assertEqual(hashlib.sha256(candidate_diff).hexdigest(), context_doc["candidate_diff_sha256"])
        git_diff_calls = [call.args[0] for call in run_spy.call_args_list if "diff" in call.args[0]]
        self.assertTrue(git_diff_calls)
        self.assertFalse(any("--unified=0" in args for args in git_diff_calls))
        staging_copy = (workspace / context_doc["staging_admission"]).read_bytes()
        self.assertEqual(manifest["staging_sha256"], hashlib.sha256(staging_copy).hexdigest())

        decision = {
            "schema": "symphony.integration-review-decision.v1",
            "status": "approved",
            "source_commit": manifest["source_commit"],
            "target_commit": manifest["target_commit"],
            "source_tree": manifest["source_tree"],
            "target_tree": manifest["target_tree"],
            "reviewed_commits": manifest["reviewed_commits"],
            "reviewer": "symphony-integration-reviewer",
            "issues": manifest["issues"],
            "findings": [],
        }
        decision_path = workspace / "review-decision.json"
        decision_path.write_text(json.dumps(decision), encoding="utf-8")
        authorization = {
            "schema": "prf-dev.interactive-agent-authentication.v1",
            "status": "authenticated", "principal": "agent-c-staging",
            "workspace_id": "agent-c-staging",
            "role": "integration-promoter", "repository_id": "protocol-robustness-framework",
            "source_ref": manifest["source_commit"],
            "commit": manifest["source_commit"], "tree": manifest["source_tree"],
            "target_ref": "integration", "target_commit": manifest["target_commit"],
            "trust_policy_root": "sha256:" + "f" * 64,
            "challenge_id": "test-challenge", "consumed_at": int(time.time()),
        }
        authorized, verify_auth = self.authorize_record(manifest, authorization)
        with patch.dict(os.environ, {
            "SYMPHONY_REVIEWER_ID": "symphony-integration-reviewer",
            "PRF_DEV_ROOT": str(PRF_DEV_ROOT),
            "PRF_DEV_INTEGRATION_STABILITY_REPORT": str(self.stability_path),
        }), patch("symphony_integration_review.transition_review_issue_to_state", return_value="done"):
            result = review.record(Namespace(
                issue=self.issue, repo=self.repo, review_root=self.review_root, decision=decision_path,
            ))

        verify_auth.assert_called_once()
        self.assertEqual("integration-promoter", verify_auth.call_args.kwargs["role"])
        self.assertEqual(manifest["source_commit"], verify_auth.call_args.kwargs["ref"])
        self.assertEqual("integration", verify_auth.call_args.kwargs["target_ref"])
        self.assertEqual("protocol-robustness-framework", verify_auth.call_args.kwargs["repository_id"])
        self.assertEqual("agent-c-staging", verify_auth.call_args.kwargs["workspace_id"])
        self.assertEqual("authorized", authorized["status"])
        self.assertEqual("approved", result["status"])
        self.assertEqual("promoted", result["promotion_status"], result)
        record = json_load(Path(result["review_record"]))
        self.assertEqual("prf-dev.integration-review.v1", record["schema"])
        self.assertEqual(manifest["reviewed_commits"], record["reviewed_commits"])
        self.assertEqual(manifest["issues"], record["issues"])

    def test_approved_review_without_separate_promoter_authorization_does_not_promote(self):
        self.prepare(["PRO-101"])
        manifest = self.manifest()
        decision_path = self.root / "decision.json"
        decision_path.write_text(json.dumps({
            "schema": "symphony.integration-review-decision.v1", "status": "approved",
            "source_commit": manifest["source_commit"], "target_commit": manifest["target_commit"],
            "source_tree": manifest["source_tree"], "target_tree": manifest["target_tree"],
            "reviewed_commits": manifest["reviewed_commits"], "reviewer": "symphony-integration-reviewer",
            "issues": manifest["issues"], "findings": [],
        }), encoding="utf-8")
        with patch.dict(os.environ, {
            "SYMPHONY_REVIEWER_ID": "symphony-integration-reviewer",
            "PRF_DEV_ROOT": str(PRF_DEV_ROOT),
            "PRF_DEV_INTEGRATION_STABILITY_REPORT": str(self.stability_path),
        }, clear=False), patch("symphony_integration_review.transition_review_issue_to_state", return_value="todo"):
            for name in ("PRF_DEV_INTEGRATION_REPOSITORY_ID", "PRF_DEV_INTEGRATION_AGENT_TRUST_POLICY",
                         "PRF_DEV_INTEGRATION_AGENT_AUTH_STATE", "PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE"):
                os.environ.pop(name, None)
            result = review.record(Namespace(
                issue=self.issue, repo=self.repo, review_root=self.review_root, decision=decision_path,
            ))
        self.assertEqual("blocked", result["promotion_status"])
        self.assertEqual(self.target, review.resolve(self.repo, "integration"))
        self.assertEqual(
            "independent integration-promoter authorization is not configured",
            result["reason"],
        )
        self.assertTrue(Path(result["admission_record"]).is_file())

    def test_prepare_and_context_accept_a_jj_workspace_path(self):
        workspace = self.root / "workspace"
        run(["jj", "-R", str(self.repo), "workspace", "add", "--name", "review-workspace",
             "--revision", self.source, str(workspace)])
        stage_path = self.root / "workspace-staging.json"
        source_tree = review.tree(self.repo, self.source)
        target_tree = review.tree(self.repo, self.target)
        stage_path.write_text(json.dumps({
            "schema": "prf-dev.staging-admission.v1", "status": "admitted",
            "source_commit": self.source, "target_commit": self.target,
            "source_tree": source_tree, "target_tree": target_tree,
            "included_commits": review.exact_range(self.repo, self.target, self.source),
            "issues": ["PRO-101"],
            "validation_evidence": [{
                "command": command, "status": "passed", "tree": source_tree,
                "ref": str(self.validation_path),
                "sha256": hashlib.sha256(self.validation_path.read_bytes()).hexdigest(),
            } for command in ("bb validate", "bb backstop")],
        }), encoding="utf-8")

        prepared = review.prepare(Namespace(
            issue=self.issue, repo=workspace, source_commit=self.source, target_ref="integration",
            issues=["PRO-101"], staging_record=stage_path, review_root=self.review_root,
        ))
        self.assertEqual("prepared", prepared["status"])
        self.assertEqual(str(workspace.resolve()), self.manifest()["repo"])

        reviewer = self.root / "reviewer-workspace"
        reviewer.mkdir()
        context = review.context(Namespace(
            issue=self.issue, repo=workspace, review_root=self.review_root, workspace=reviewer,
        ))
        self.assertEqual("ready", context["status"])
        self.assertTrue((reviewer / "candidate.diff").is_file())
        self.assertTrue((reviewer / "staging-admission.json").is_file())

    def test_record_rejects_decision_for_a_different_candidate(self):
        self.prepare(["PRO-101"])
        manifest = self.manifest()
        decision_path = self.root / "decision.json"

        decision_path.write_text(json.dumps({
            "schema": "symphony.integration-review-decision.v1", "status": "approved",
            "source_commit": "0" * 40, "target_commit": manifest["target_commit"],
            "source_tree": manifest["source_tree"], "target_tree": manifest["target_tree"],
            "reviewed_commits": manifest["reviewed_commits"], "reviewer": "symphony-integration-reviewer",
            "issues": manifest["issues"], "findings": [],
        }), encoding="utf-8")
        with patch.dict(os.environ, {"SYMPHONY_REVIEWER_ID": "symphony-integration-reviewer"}):
            with self.assertRaisesRegex(review.ReviewError, "does not bind"):
                review.record(Namespace(
                    issue=self.issue, repo=self.repo, review_root=self.review_root, decision=decision_path,
                ))

    def test_changes_requested_is_retained_without_approval_and_blocks_repeat_turns(self):
        self.prepare(["PRO-101"])
        manifest = self.manifest()
        decision_path = self.root / "decision.json"

        decision_path.write_text(json.dumps({
            "schema": "symphony.integration-review-decision.v1", "status": "changes_requested",
            "source_commit": manifest["source_commit"], "target_commit": manifest["target_commit"],
            "source_tree": manifest["source_tree"], "target_tree": manifest["target_tree"],
            "reviewed_commits": manifest["reviewed_commits"], "reviewer": "symphony-integration-reviewer",
            "issues": manifest["issues"], "findings": [{"finding": "fix candidate"}],
        }), encoding="utf-8")
        with patch.dict(os.environ, {"SYMPHONY_REVIEWER_ID": "symphony-integration-reviewer"}):
            result = review.record(Namespace(
                issue=self.issue, repo=self.repo, review_root=self.review_root, decision=decision_path,
            ))
        self.assertEqual("not-approved", result["status"])
        self.assertFalse((self.review_root / "records" / f"{self.issue}.json").exists())
        with self.assertRaisesRegex(review.ReviewError, "already has a retained decision"):
            review.context(Namespace(
                issue=self.issue, repo=self.repo, review_root=self.review_root, workspace=self.root,
            ))

    def test_context_blocks_when_integration_target_moves_after_preparation(self):
        self.prepare(["PRO-101"])
        run(["jj", "--ignore-working-copy", "-R", str(self.repo), "bookmark", "set", "integration", "-r", self.source])
        with self.assertRaisesRegex(review.ReviewError, "changed after review preparation"):
            review.context(Namespace(
                issue=self.issue, repo=self.repo, review_root=self.review_root, workspace=self.root,
            ))

    def test_linear_issue_moves_only_from_in_review_to_requested_state(self):
        issue = {
            "id": "linear-id",
            "identifier": self.issue,
            "state": {"name": "In Review"},
            "team": {"states": {"nodes": [{"id": "todo-id", "name": "Todo"},
                                               {"id": "done-id", "name": "Done"}]}},
        }
        responses = [
            BytesIO(json.dumps({"data": {"issue": issue}}).encode()),
            BytesIO(json.dumps({"data": {"issueUpdate": {"success": True,
                       "issue": {"state": {"name": "Done"}}}}}).encode()),
        ]
        with patch.dict(os.environ, {"LINEAR_API_KEY": "test-key"}), \
                patch.object(review.urllib.request, "urlopen", side_effect=responses):
            self.assertEqual("done", review.transition_review_issue_to_state(self.issue, "Done"))

        issue["state"] = {"name": "Canceled"}
        with patch.dict(os.environ, {"LINEAR_API_KEY": "test-key"}), \
                patch.object(review.urllib.request, "urlopen", return_value=BytesIO(
                    json.dumps({"data": {"issue": issue}}).encode()
                )):
            with self.assertRaisesRegex(review.ReviewError, "changed state"):
                review.transition_review_issue_to_state(self.issue, "Todo")


def json_load(path: Path):
    import json

    return json.loads(path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
