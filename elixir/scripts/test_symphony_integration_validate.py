#!/usr/bin/env python3
"""Tests for the isolated integration-validation helper."""
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import symphony_integration_validate as helper


class FakeStageReviewed:
    def __init__(self, exit_code=0):
        self.exit_code = exit_code
        self.calls = []

    def _run_isolated(self, argv, cwd, signer_keys, extra_mask_paths=None, log=None):
        self.calls.append({
            "argv": list(argv),
            "cwd": cwd,
            "signer_keys": list(signer_keys),
            "extra_mask_paths": list(extra_mask_paths or []),
        })
        return {
            "schema": helper.SCHEMA,
            "configured_argv": list(argv),
            "argv": ["/run/symphony-tools/command", *list(argv)[1:]],
            "runner_argv": ["/usr/bin/bwrap"],
            "masked_signer_keys": list(signer_keys),
            "command": " ".join(argv),
            "executable": "/usr/bin/true",
            "cwd": str(cwd),
            "started_at_unix_ns": 1,
            "finished_at_unix_ns": 2,
            "exit_code": self.exit_code,
            "output": "ok" if self.exit_code == 0 else "failed",
        }


class IsolatedValidationHelperTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.artifact = self.root / "artifact.json"
        self.addCleanup(self.temp.cleanup)

    def run_helper(self, fake, expected_tree):
        argv = [
            "--repo", str(self.repo),
            "--workspace", str(self.workspace),
            "--artifact", str(self.artifact),
            "--expected-tree", expected_tree,
            "--signer-key", "/keys/stager",
            "--mask-path", "/secrets/token",
            "--", "bb", "validate",
        ]
        stdout = io.StringIO()
        with patch.object(helper, "load_stage_reviewed", return_value=fake), \
                patch.object(helper, "candidate_tree", side_effect=["a" * 40, "a" * 40]), \
                contextlib.redirect_stdout(stdout):
            result = helper.main(argv)
        return result, json.loads(stdout.getvalue())

    def test_writes_private_execution_artifact_and_passes_tree_check(self):
        fake = FakeStageReviewed()
        result, summary = self.run_helper(fake, "a" * 40)
        self.assertEqual(0, result)
        self.assertEqual("passed", summary["status"])
        self.assertEqual("bb validate", summary["configured_command"])
        self.assertEqual(1, len(fake.calls))
        self.assertEqual(["/keys/stager"], fake.calls[0]["signer_keys"])
        self.assertEqual(["/secrets/token"], fake.calls[0]["extra_mask_paths"])
        artifact = json.loads(self.artifact.read_text())
        self.assertEqual(helper.SCHEMA, artifact["schema"])
        self.assertEqual("a" * 40, artifact["candidate_tree_before"])
        self.assertEqual("a" * 40, artifact["candidate_tree_after"])
        self.assertEqual(0o400, os.stat(self.artifact).st_mode & 0o777)
        with self.assertRaises(RuntimeError):
            helper.write_artifact(self.artifact, artifact)

    def test_tree_mutation_fails_even_when_command_exits_zero(self):
        fake = FakeStageReviewed()
        with patch.object(helper, "load_stage_reviewed", return_value=fake), \
                patch.object(helper, "candidate_tree", side_effect=["a" * 40, "b" * 40]), \
                contextlib.redirect_stdout(io.StringIO()):
            result = helper.main([
                "--repo", str(self.repo), "--workspace", str(self.workspace),
                "--artifact", str(self.artifact), "--expected-tree", "a" * 40,
                "--", "bb", "validate",
            ])
        self.assertEqual(1, result)
        artifact = json.loads(self.artifact.read_text())
        self.assertEqual("b" * 40, artifact["candidate_tree_after"])

    def test_failed_command_returns_its_exit_status(self):
        fake = FakeStageReviewed(exit_code=7)
        result, summary = self.run_helper(fake, "a" * 40)
        self.assertEqual(7, result)
        self.assertEqual("failed", summary["status"])


if __name__ == "__main__":
    unittest.main()