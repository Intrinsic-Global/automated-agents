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
    def test_empty_optional_paths_do_not_make_worktree_writable(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "Code"
            worktree = root / "symphony/elixir"
            workspaces = root / ".symphony-workspaces"
            repo = root / ".workspaces/source"
            (repo / ".jj/repo").mkdir(parents=True)
            worktree.mkdir(parents=True)
            workspaces.mkdir()
            (workspaces / ".symphony-state").mkdir()
            config = worktree / "symphony-repos.json"
            config.write_text(json.dumps({"repos": {"prf": {"jj_repo": str(repo)}}}))
            env = os.environ.copy()
            env.update({
                "CODE_ROOT": str(root),
                "SYMPHONY_ELIXIR_ROOT": str(worktree),
                "SYMPHONY_WORKSPACES_ROOT": str(workspaces),
                "SYMPHONY_JJ_SOURCE_REPO": str(repo),
                "SYMPHONY_REPO_CONFIG": str(config),
                "SYMPHONY_LOGS_ROOT": "",
                "SYMPHONY_INTEGRATION_REVIEW_DIR": "",
                "SYMPHONY_STATE_DIR": "",
            })
            result = subprocess.run(
                ["python3", str(PLAN), "reviewer"], env=env, text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
            )
            lines = result.stdout.splitlines()
            self.assertNotIn(f"rw\t{worktree}", lines)
            self.assertIn(f"ro\t{worktree}", lines)
            self.assertIn(f"rw\t{workspaces / '.symphony-state'}", lines)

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
            prf_dev = root / "prf-dev"
            prf_dev.mkdir()
            policy_root = root / "pinned-policy"
            policy_root.mkdir()
            auth_state = secret_dir / "agent-state.json"
            auth_state.write_text("{}")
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
                "PRF_DEV_ROOT": str(prf_dev),
                "PRF_DEV_QUALIFICATION_POLICY_ROOT": str(policy_root),
                "PRF_DEV_INTEGRATION_AGENT_AUTH_STATE": str(auth_state),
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
            self.assertIn(f"rw\t{repo / '.jj/repo'}", plans["reviewer"])
            self.assertIn(f"ro\t{prf_dev}", plans["reviewer"])
            self.assertIn(f"ro\t{policy_root}", plans["reviewer"])
            self.assertFalse(any(str(prf_dev) in line for line in plans["coding"]))
            self.assertFalse(any(str(policy_root) in line for line in plans["coding"]))
            self.assertFalse(any(str(secret_dir) in line for values in plans.values() for line in values))
            self.assertFalse(any("challenge-001-keys" in line for values in plans.values() for line in values))


if __name__ == "__main__":
    unittest.main()
