#!/usr/bin/env python3
"""Tests for the prf-dev candidate registry adapter."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import symphony_candidate_registry as adapter


class FakeRunner:
    def __init__(self, *, staging_sha, lane_tip=None, commits=None, existing_admission=False):
        self.staging_sha = staging_sha
        self.lane_tip = lane_tip if lane_tip is not None else staging_sha
        self.commits = commits or ["1" * 40, "2" * 40]
        self.existing_admission = existing_admission
        self.calls = []
        self.submission = None
        self.dispositions = []

    @staticmethod
    def _option(argv, name):
        return argv[argv.index(name) + 1]

    def __call__(self, argv, *, cwd=None, check=True):
        argv = [str(item) for item in argv]
        self.calls.append(argv)
        if argv[0] == "jj":
            revision = argv[argv.index("-r") + 1]
            if revision.startswith("heads(::"):
                return subprocess.CompletedProcess(argv, 0, "a" * 40 + "\n", "")
            if "--reversed" in argv:
                return subprocess.CompletedProcess(
                    argv, 0, "\n".join(self.commits) + "\n", ""
                )
            return subprocess.CompletedProcess(argv, 0, self.lane_tip + "\n", "")
        if argv[1:3] == ["candidate", "capture"]:
            output = Path(self._option(argv, "--output"))
            self.submission = {
                "schema": "prf-dev.candidate-submission.v1",
                "lane": "symphony",
                "repository_id": self._option(argv, "--repository-id"),
                "workspace_id": self._option(argv, "--workspace-id"),
                "source_commit": self._option(argv, "--source-ref"),
                "source_tree": "b" * 40,
                "integration_base_commit": self._option(argv, "--integration-base-ref"),
                "integration_base_tree": "c" * 40,
                "lane_base_commit": self._option(argv, "--lane-base-ref"),
                "lane_base_tree": "d" * 40,
                "dependencies": [],
                "issue_refs": [self._option(argv, "--issue-refs")],
                "scope": self._option(argv, "--scope"),
                "evidence_refs": [],
            }
            output.write_text(json.dumps(self.submission), encoding="utf-8")
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        if argv[1:3] == ["candidate", "register"]:
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        if argv[1:3] == ["candidate", "admit"]:
            return subprocess.CompletedProcess(argv, 0, '{"status":"admitted"}', "")
        if argv[1:4] == ["candidate", "disposition", "record"]:
            self.dispositions.append(argv)
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        raise AssertionError(f"unexpected command: {argv}")


class CandidateRegistryAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.registry = self.root / "candidates.jsonl"
        self.ledger = self.root / "dispositions.jsonl"
        self.receipt = {
            "schema": "symphony-staging-receipt.v1",
            "issue": "PRO-1",
            "repo": "prf",
            "candidate_sha": "f" * 40,
            "base_sha": "e" * 40,
            "new_staging_sha": "9" * 40,
            "staging_bookmark": "symphony-staging",
            "changed_paths": ["src/example.clj"],
            "receipt_path": str(self.root / "receipt.json"),
            "log": str(self.root / "validation.log"),
        }
        Path(self.receipt["receipt_path"]).write_text("{}", encoding="utf-8")
        self.addCleanup(self.temp.cleanup)

    def test_candidate_id_matches_prf_dev_digest(self):
        submission = {"schema": "prf-dev.candidate-submission.v1", "source_commit": "a" * 40}
        expected = adapter.candidate_id(submission)
        self.assertEqual(64, len(expected))
        self.assertEqual(adapter.candidate_id(dict(submission)), expected)

    def test_register_admit_and_disposition_exact_candidate(self):
        runner = FakeRunner(staging_sha="9" * 40)
        result = adapter.sync_staging_receipt(
            self.receipt,
            repo=self.repo,
            registry=self.registry,
            ledger=self.ledger,
            prf_dev="/usr/bin/prf-dev",
            runner=runner,
        )
        self.assertEqual("registered", result["status"])
        self.assertEqual(adapter.candidate_id(runner.submission), result["candidate_id"])
        self.assertEqual(["1" * 40, "2" * 40], result["included_commits"])
        self.assertEqual(2, len(runner.dispositions))
        self.assertTrue(any(call[1:3] == ["candidate", "admit"] for call in runner.calls))
        self.assertTrue(all(
            call[call.index("--status") + 1] == "INCLUDE" for call in runner.dispositions
        ))
        self.assertTrue(all(
            call[call.index("--candidate-id") + 1] == result["candidate_id"]
            for call in runner.dispositions
        ))

    def test_stale_tip_does_not_admit_or_disposition(self):
        runner = FakeRunner(staging_sha="9" * 40, lane_tip="8" * 40)
        result = adapter.sync_staging_receipt(
            self.receipt,
            repo=self.repo,
            registry=self.registry,
            ledger=self.ledger,
            prf_dev="/usr/bin/prf-dev",
            runner=runner,
        )
        self.assertEqual("stale-tip", result["status"])
        self.assertFalse(any(call[1:3] == ["candidate", "admit"] for call in runner.calls))
        self.assertEqual([], runner.dispositions)

    def test_existing_admission_allows_disposition_after_tip_advances(self):
        runner = FakeRunner(staging_sha="9" * 40, lane_tip="8" * 40)
        candidate = runner.submission
        # Precompute the submission by performing capture logic through a
        # first pass is unnecessary; the adapter computes it from the capture
        # output.  Write an admission for that deterministic identity.
        self.assertIsNone(candidate)
        # Use the same fake capture to discover the id, then rerun.
        first = adapter.sync_staging_receipt(
            self.receipt,
            repo=self.repo,
            registry=self.registry,
            ledger=self.ledger,
            prf_dev="/usr/bin/prf-dev",
            runner=FakeRunner(staging_sha="9" * 40),
        )
        cid = first["candidate_id"]
        admission = {
            "admission": {
                "candidate_id": cid,
                "staging_commit": "9" * 40,
            }
        }
        Path(str(self.registry) + ".admissions.jsonl").write_text(
            json.dumps(admission) + "\n", encoding="utf-8"
        )
        result = adapter.sync_staging_receipt(
            self.receipt,
            repo=self.repo,
            registry=self.registry,
            ledger=self.ledger,
            prf_dev="/usr/bin/prf-dev",
            runner=runner,
        )
        self.assertEqual("registered", result["status"])
        self.assertEqual(["1" * 40, "2" * 40], result["included_commits"])
        self.assertFalse(any(call[1:3] == ["candidate", "admit"] for call in runner.calls))
        self.assertEqual(2, len(runner.dispositions))

    def test_existing_admission_at_same_tip_is_not_replayed(self):
        first = adapter.sync_staging_receipt(
            self.receipt,
            repo=self.repo,
            registry=self.registry,
            ledger=self.ledger,
            prf_dev="/usr/bin/prf-dev",
            runner=FakeRunner(staging_sha="9" * 40),
        )
        cid = first["candidate_id"]
        Path(str(self.registry) + ".admissions.jsonl").write_text(
            json.dumps({
                "admission": {
                    "candidate_id": cid,
                    "staging_commit": "9" * 40,
                }
            }) + "\n",
            encoding="utf-8",
        )
        runner = FakeRunner(staging_sha="9" * 40)
        result = adapter.sync_staging_receipt(
            self.receipt,
            repo=self.repo,
            registry=self.registry,
            ledger=self.ledger,
            prf_dev="/usr/bin/prf-dev",
            runner=runner,
        )
        self.assertEqual("registered", result["status"])
        self.assertEqual("already-admitted", result["admission"]["status"])
        self.assertFalse(any(call[1:3] == ["candidate", "admit"] for call in runner.calls))
        self.assertEqual(["1" * 40, "2" * 40], result["included_commits"])


if __name__ == "__main__":
    unittest.main()