#!/usr/bin/env python3
"""Tests for the trusted integration-promoter challenge helper."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import symphony_promoter_auth as promoter_auth


SOURCE_COMMIT = "a" * 40
TARGET_COMMIT = "b" * 40
CHALLENGE_ID = "12345678-1234-4123-8123-123456789abc"


def canonical(value) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode()


class FakeRunner:
    """Scripted prf-dev/age boundary; never invokes either host binary."""

    def __init__(self, *, response_path, plaintext, source_commit=SOURCE_COMMIT,
                 target_commit=TARGET_COMMIT, fail_age=False, reject_top_level=False):
        self.response_path = Path(response_path)
        self.plaintext = plaintext
        self.source_commit = source_commit
        self.target_commit = target_commit
        self.fail_age = fail_age
        self.reject_top_level = reject_top_level
        self.calls = []
        self.issue_observations = []
        self.age_calls = []

    @staticmethod
    def _option(argv, name):
        return argv[argv.index(name) + 1]

    def __call__(self, argv, *, cwd=None, check=False):
        argv = [str(item) for item in argv]
        self.calls.append({"argv": argv, "cwd": cwd, "check": check})
        if "agent-challenge" in argv:
            if self.reject_top_level and argv[1] == "agent-challenge":
                return subprocess.CompletedProcess(
                    argv, 2, b"", b"prf-dev: error: invalid choice: 'agent-challenge'"
                )
            state = Path(self._option(argv, "--state-file"))
            challenge = Path(self._option(argv, "--challenge-file"))
            self.issue_observations.append({
                "state_exists": state.exists() or state.is_symlink(),
                "challenge_exists": challenge.exists() or challenge.is_symlink(),
                "response_exists": self.response_path.exists() or self.response_path.is_symlink(),
            })
            state.parent.mkdir(parents=True, exist_ok=True)
            challenge.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "schema": "prf-dev.interactive-agent-challenge.v1",
                "challenge_id": CHALLENGE_ID,
                "workspace_id": "agent-c-staging",
                "role": "integration-promoter",
                "repository_id": self._option(argv, "--repository-id"),
                "source_ref": self._option(argv, "--ref"),
                "target_ref": self._option(argv, "--target-ref"),
                "target_commit": self.target_commit,
                "commit": self.source_commit,
                "tree": "c" * 40,
                "nonce": "test-nonce",
            }
            state.write_text(json.dumps({
                "schema": "prf-dev.interactive-agent-challenge-state.v1",
                "status": "pending",
                "policy_root": "sha256:test",
                "payload": payload,
            }), encoding="utf-8")
            challenge.write_bytes(b"encrypted challenge")
            receipt = {
                "schema": "prf-dev.interactive-agent-challenge-receipt.v1",
                "status": "issued",
                "challenge_id": CHALLENGE_ID,
                "commit": self.source_commit,
                "target_commit": self.target_commit,
                "expires_at": "2026-01-01T00:01:30Z",
            }
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(receipt).encode(), b""
            )
        if Path(argv[0]).name.startswith("age"):
            self.age_calls.append(argv)
            if self.fail_age:
                return subprocess.CompletedProcess(argv, 1, b"", b"bad identity")
            return subprocess.CompletedProcess(argv, 0, self.plaintext, b"")
        raise AssertionError(f"unexpected command: {argv}")


class PromoterAuthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.private = self.root / "private"
        self.private.mkdir(mode=0o700)
        self.state = self.private / "promoter-state.json"
        self.challenge = Path(str(self.state) + ".challenge.age")
        self.response = self.private / "promoter-response.json"
        self.identity = self.private / "promoter-age.key"
        self.identity.write_text("AGE-SECRET-KEY-TEST\n", encoding="utf-8")
        self.trust_policy = self.private / "trust-policy.json"
        self.trust_policy.write_text("{}\n", encoding="utf-8")
        self.payload = {
            "schema": "prf-dev.interactive-agent-challenge.v1",
            "challenge_id": CHALLENGE_ID,
            "workspace_id": "agent-c-staging",
            "role": "integration-promoter",
            "repository_id": "protocol-robustness-framework",
            "source_ref": SOURCE_COMMIT,
            "target_ref": "integration",
            "target_commit": TARGET_COMMIT,
            "commit": SOURCE_COMMIT,
            "tree": "c" * 40,
            "nonce": "test-nonce",
        }
        self.plaintext = canonical(self.payload)
        self.env_values = {
            "PRF_DEV_BIN": "/usr/bin/prf-dev",
            "PRF_DEV_INTEGRATION_REPOSITORY_ID": "protocol-robustness-framework",
            "PRF_DEV_INTEGRATION_AGENT_TRUST_POLICY": str(self.trust_policy),
            "PRF_DEV_INTEGRATION_AGENT_AUTH_STATE": str(self.state),
            "PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE": str(self.response),
            "SYMPHONY_PROMOTER_AGE_IDENTITY": str(self.identity),
        }
        self.addCleanup(self.temp.cleanup)

    def fake(self, **overrides):
        values = {
            "response_path": self.response,
            "plaintext": self.plaintext,
        }
        values.update(overrides)
        return FakeRunner(**values)

    def invoke(self, *, env=None, runner=None, argv=None):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            returncode = promoter_auth.main(
                argv or [
                    str(self.repo), "PRO-900", SOURCE_COMMIT, TARGET_COMMIT,
                ],
                env=self.env_values if env is None else env,
                runner=runner,
            )
        return returncode, json.loads(stdout.getvalue())

    def assert_private_response(self):
        self.assertEqual(self.plaintext, self.response.read_bytes())
        self.assertEqual(0o600, stat.S_IMODE(self.response.stat().st_mode))
        self.assertEqual(
            [], list(self.response.parent.glob(f".{self.response.name}.*.tmp"))
        )

    def test_issues_decrypts_and_atomically_installs_response(self):
        runner = self.fake()
        with mock.patch.object(promoter_auth.os, "replace", wraps=os.replace) as replace:
            returncode, status = self.invoke(runner=runner)

        self.assertEqual(0, returncode)
        self.assertEqual("response-ready", status["status"])
        self.assertEqual(CHALLENGE_ID, status["challenge_id"])
        self.assertEqual(str(self.response), status["response_file"])
        self.assert_private_response()
        self.assertEqual(1, replace.call_count)
        temporary, destination = replace.call_args.args
        self.assertEqual(self.response, destination)
        self.assertNotEqual(self.response, Path(temporary))
        self.assertEqual(self.response.parent, Path(temporary).parent)

        challenge_call = runner.calls[0]["argv"]
        self.assertEqual(
            [
                "/usr/bin/prf-dev", "agent-challenge",
                "--repo", str(self.repo),
                "--repository-id", "protocol-robustness-framework",
                "--workspace-id", "agent-c-staging",
                "--trust-policy", str(self.trust_policy),
                "--challenge-file", str(self.challenge),
                "--state-file", str(self.state),
                "--ref", SOURCE_COMMIT,
                "--role", "integration-promoter",
                "--target-ref", "integration",
                "--ttl-seconds", "90",
            ],
            challenge_call,
        )
        self.assertEqual(
            ["age", "--decrypt", "--identity", str(self.identity), str(self.challenge)],
            runner.age_calls[0],
        )

    def test_target_ref_and_prf_dev_resolution_are_configurable(self):
        env = dict(self.env_values)
        env.pop("PRF_DEV_BIN")
        env["PRF_DEV_ROOT"] = str(self.root / "prf-dev")
        env["PRF_DEV_INTEGRATION_TARGET_REF"] = "integration-next"
        runner = self.fake()
        returncode, status = self.invoke(env=env, runner=runner)
        self.assertEqual(0, returncode)
        self.assertEqual("integration-next", status["target_ref"])
        argv = runner.calls[0]["argv"]
        self.assertEqual(str(self.root / "prf-dev" / "bin" / "prf-dev"), argv[0])
        self.assertEqual(
            "integration-next", argv[argv.index("--target-ref") + 1]
        )

        env = dict(self.env_values)
        env["PRF_DEV_BIN"] = "/opt/prf-dev --profile integration"
        runner = self.fake()
        returncode, _ = self.invoke(env=env, runner=runner)
        self.assertEqual(0, returncode)
        self.assertEqual(
            ["/opt/prf-dev", "--profile", "integration"],
            runner.calls[0]["argv"][:3],
        )

    def test_missing_required_environment_is_an_error(self):
        for name in (*promoter_auth.REQUIRED_ENV, promoter_auth.IDENTITY_ENV):
            with self.subTest(name=name):
                env = dict(self.env_values)
                env.pop(name)
                runner = self.fake()
                returncode, status = self.invoke(env=env, runner=runner)
                self.assertEqual(1, returncode)
                self.assertEqual("error", status["status"])
                self.assertIn(name, status["error"])
                self.assertEqual([], runner.calls)
                self.assertFalse(self.response.exists())

    def test_stale_regular_artifacts_are_removed_and_reissued(self):
        self.state.write_text("old state", encoding="utf-8")
        self.challenge.write_bytes(b"old challenge")
        self.response.write_bytes(b"old response")
        runner = self.fake()
        returncode, status = self.invoke(runner=runner)

        self.assertEqual(0, returncode)
        self.assertEqual(
            ["challenge state", "encrypted challenge", "challenge response"],
            status["replaced_stale"],
        )
        self.assertEqual({
            "state_exists": False,
            "challenge_exists": False,
            "response_exists": False,
        }, runner.issue_observations[0])
        self.assert_private_response()
        self.assertEqual("pending", json.loads(self.state.read_text())["status"])

    def test_consumed_response_is_never_replayed(self):
        consumed = {
            "schema": "prf-dev.interactive-agent-challenge-state.v1",
            "status": "consumed",
            "policy_root": "sha256:test",
            "payload": self.payload,
        }
        self.state.write_text(json.dumps(consumed), encoding="utf-8")
        self.challenge.write_bytes(b"old challenge")
        self.response.write_bytes(b"previously consumed response")
        runner = self.fake()
        returncode, status = self.invoke(runner=runner)

        self.assertEqual(0, returncode)
        self.assertEqual("consumed", status["previous_state_status"])
        self.assertEqual(1, len([
            call for call in runner.calls if "agent-challenge" in call["argv"]
        ]))
        self.assertEqual(1, len(runner.age_calls))
        self.assertNotEqual(b"previously consumed response", self.response.read_bytes())
        self.assert_private_response()

    def test_non_regular_stale_state_is_refused(self):
        self.state.mkdir()
        runner = self.fake()
        returncode, status = self.invoke(runner=runner)
        self.assertEqual(1, returncode)
        self.assertIn("regular file", status["error"])
        self.assertEqual([], runner.calls)
        self.assertTrue(self.state.is_dir())

    def test_symlink_state_is_refused_without_touching_target(self):
        target = self.root / "target-state.json"
        target.write_text("keep me", encoding="utf-8")
        self.state.symlink_to(target)
        runner = self.fake()
        returncode, status = self.invoke(runner=runner)
        self.assertEqual(1, returncode)
        self.assertIn("symlink", status["error"])
        self.assertEqual("keep me", target.read_text(encoding="utf-8"))
        self.assertEqual([], runner.calls)

    def test_symlink_response_is_refused_without_touching_target(self):
        target = self.root / "target-response.json"
        target.write_text("keep me", encoding="utf-8")
        self.response.symlink_to(target)
        runner = self.fake()
        returncode, status = self.invoke(runner=runner)
        self.assertEqual(1, returncode)
        self.assertIn("symlink", status["error"])
        self.assertEqual("keep me", target.read_text(encoding="utf-8"))
        self.assertEqual([], runner.calls)

    def test_symlink_identity_is_refused(self):
        target = self.root / "identity.key"
        target.write_text("AGE-SECRET-KEY-TEST\n", encoding="utf-8")
        self.identity.unlink()
        self.identity.symlink_to(target)
        runner = self.fake()
        returncode, status = self.invoke(runner=runner)
        self.assertEqual(1, returncode)
        self.assertIn("symlink", status["error"])
        self.assertEqual([], runner.calls)

    def test_auth_paths_inside_repo_are_rejected(self):
        cases = {
            "PRF_DEV_INTEGRATION_AGENT_AUTH_STATE": self.repo / "state.json",
            "PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE": self.repo / "response.json",
        }
        for name, path in cases.items():
            with self.subTest(name=name):
                env = dict(self.env_values)
                env[name] = str(path)
                runner = self.fake()
                returncode, status = self.invoke(env=env, runner=runner)
                self.assertEqual(1, returncode)
                self.assertIn("outside the repository", status["error"])
                self.assertEqual([], runner.calls)
                self.assertFalse(path.exists())

    def test_auth_artifact_cannot_replace_trust_policy_or_identity(self):
        for name, path in (
            ("PRF_DEV_INTEGRATION_AGENT_AUTH_STATE", self.trust_policy),
            ("PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE", self.identity),
        ):
            with self.subTest(name=name):
                env = dict(self.env_values)
                env[name] = str(path)
                runner = self.fake()
                returncode, status = self.invoke(env=env, runner=runner)
                self.assertEqual(1, returncode)
                self.assertIn("trust policy or age identity", status["error"])
                self.assertEqual([], runner.calls)
                self.assertTrue(path.is_file())

    def test_age_failure_leaves_no_partial_response(self):
        runner = self.fake(fail_age=True)
        returncode, status = self.invoke(runner=runner)
        self.assertEqual(1, returncode)
        self.assertIn("age challenge decryption failed", status["error"])
        self.assertFalse(self.response.exists())
        self.assertEqual(
            [], list(self.response.parent.glob(f".{self.response.name}.*.tmp"))
        )

    def test_routine_command_fallback_supports_current_prf_dev(self):
        runner = self.fake(reject_top_level=True)
        returncode, status = self.invoke(runner=runner)
        self.assertEqual(0, returncode)
        self.assertEqual("response-ready", status["status"])
        self.assertEqual("agent-challenge", runner.calls[0]["argv"][1])
        self.assertEqual(
            ["routine", "agent-challenge"], runner.calls[1]["argv"][1:3]
        )
        self.assert_private_response()

    def test_invalid_commit_arguments_are_rejected(self):
        runner = self.fake()
        returncode, status = self.invoke(
            runner=runner,
            argv=[str(self.repo), "PRO-900", "not-a-commit", TARGET_COMMIT],
        )
        self.assertEqual(1, returncode)
        self.assertIn("40-character", status["error"])
        self.assertEqual([], runner.calls)


if __name__ == "__main__":
    unittest.main()