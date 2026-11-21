#!/usr/bin/env python3
"""Check the restricted outer mount plan."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


PLAN = Path(__file__).with_name("symphony_mount_plan.py")


class MountPlanTests(unittest.TestCase):
    def test_reviewer_has_write_mount_only_for_host_jj_store(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Code"
            worktree = root / "symphony/elixir"
            workspaces = root / ".symphony-workspaces"
            repo = root / ".workspaces/source"
            (repo / ".jj/repo").mkdir(parents=True)
            worktree.mkdir(parents=True)
            workspaces.mkdir()
            secret_dir = root / "challenge-001-keys"
            secret_dir.mkdir()
            config = worktree / "symphony-repos.json"
            config.write_text(json.dumps({"repos": {"prf": {"jj_repo": str(repo)}}}))
            env = os.environ.copy()
            env.update({
                "CODE_ROOT": str(root),
                "SYMPHONY_ELIXIR_ROOT": str(worktree),
                "SYMPHONY_WORKSPACES_ROOT": str(workspaces),
                "SYMPHONY_JJ_SOURCE_REPO": str(repo),
                "SYMPHONY_REPO_CONFIG": str(config),
                "SYMPHONY_LOGS_ROOT": str(root / ".symphony-logs"),
                "SYMPHONY_INTEGRATION_REVIEW_DIR": str(root / ".symphony-integration-reviews"),
                "SYMPHONY_STATE_DIR": str(workspaces / ".symphony-state"),
            })
            plans = {}
            for role in ("coding", "reviewer"):
                result = subprocess.run(
                    ["python3", str(PLAN), role], env=env, text=True,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
                )
                plans[role] = result.stdout.splitlines()
            self.assertNotIn(f"ro	{root}", plans["coding"])
            self.assertNotIn(f"rw	{root}", plans["reviewer"])
            self.assertIn(f"rw	{workspaces}", plans["reviewer"])
            self.assertIn(f"ro	{repo}", plans["coding"])
            self.assertIn(f"ro	{repo / '.jj/repo'}", plans["coding"])
            self.assertIn(f"rw	{repo / '.jj/repo'}", plans["reviewer"])
            self.assertFalse(any("challenge-001-keys" in line for values in plans.values() for line in values))


if __name__ == "__main__":
    unittest.main()
