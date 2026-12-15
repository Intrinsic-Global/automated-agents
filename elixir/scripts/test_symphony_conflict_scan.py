#!/usr/bin/env python3
"""Tests for the read-only candidate conflict scanner."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import symphony_conflict_scan as scan


def run(args, cwd=None):
    return subprocess.run(args, cwd=cwd, check=True, text=True, capture_output=True).stdout.strip()


def commit_file(repo, name, content, message):
    (repo / name).write_text(content, encoding="utf-8")
    run(["git", "-C", str(repo), "add", name])
    run(["git", "-C", str(repo), "commit", "-m", message])
    return run(["git", "-C", str(repo), "rev-parse", "HEAD"])


class ConflictScanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name) / "repo"
        self.repo.mkdir()
        run(["git", "init", "-q", str(self.repo)])
        run(["git", "-C", str(self.repo), "config", "user.name", "Test"])
        run(["git", "-C", str(self.repo), "config", "user.email", "test@example.invalid"])
        self.base = commit_file(self.repo, "shared.txt", "base\n", "base")
        self.default_branch = run(["git", "-C", str(self.repo), "branch", "--show-current"])
        run(["git", "-C", str(self.repo), "checkout", "-q", "-b", "symphony/PRO-1"])
        self.left = commit_file(self.repo, "shared.txt", "left\n", "left")
        run(["git", "-C", str(self.repo), "checkout", "-q", "-b", "symphony/PRO-2", self.base])
        self.right = commit_file(self.repo, "shared.txt", "right\n", "right")
        run(["git", "-C", str(self.repo), "checkout", "-q", self.default_branch])

    def tearDown(self):
        self.temp.cleanup()

    def record(self, issue, commit):
        return {
            "repo": "prf",
            "issue": issue,
            "workspace": str(self.repo),
            "base_commit": self.base,
            "candidate_commit": commit,
            "changed_at": 0,
            "files": ["shared.txt"],
        }

    def test_overlap_and_merge_conflict_are_reported(self):
        records = [self.record("PRO-1", self.left), self.record("PRO-2", self.right)]
        self.assertEqual(1, len(scan.overlaps(records)))
        findings = scan.conflict_pairs(records)
        self.assertEqual(1, len(findings))
        self.assertEqual("conflict", findings[0]["merge"]["status"])

    def test_disjoint_files_do_not_overlap(self):
        left = self.record("PRO-1", self.left)
        right = dict(self.record("PRO-2", self.right), files=["other.txt"])
        self.assertEqual([], scan.overlaps([left, right]))
        self.assertEqual([], scan.conflict_pairs([left, right]))


if __name__ == "__main__":
    unittest.main()