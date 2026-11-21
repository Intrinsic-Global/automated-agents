#!/usr/bin/env python3
"""Exercise isolated JJ workspace creation and candidate export on temp repos."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "scripts/jj_workspace_adapter.sh"
EXPORT = ROOT / "scripts/jj_export_candidate.sh"
PRF_DEV_ADAPTER = ROOT / "scripts/prf_dev_workspace_adapter.sh"


def run(args, *, env, cwd=None, check=True):
    return subprocess.run(
        [str(arg) for arg in args],
        cwd=cwd,
        env=env,
        check=check,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


class IsolatedJJWorkspaceTests(unittest.TestCase):
    def test_prf_dev_issue_workspace_is_not_linked_to_the_shared_store(self):
        with tempfile.TemporaryDirectory(prefix="symphony-prf-dev-isolation-") as temp:
            root = Path(temp)
            source = root / "source"
            workspace_root = root / "workspaces"
            workspace = workspace_root / "PRO-106"
            source.mkdir()
            env = os.environ.copy()
            env.update(
                {
                    "JJ_CONFIG": "",
                    "XDG_CONFIG_HOME": str(root / "xdg"),
                    "SYMPHONY_ENV_FILE": str(root / "empty.env"),
                    "SYMPHONY_JJ_SOURCE_REPO": str(source),
                    "SYMPHONY_JJ_SOURCE_REVISION": "@-",
                    "SYMPHONY_JJ_WORKSPACE_ROOT": str(workspace_root),
                    "SYMPHONY_WORKSPACES_ROOT": str(workspace_root),
                    "SYMPHONY_ELIGIBILITY_SCRIPT": str(root / "eligibility.py"),
                }
            )
            (root / "empty.env").write_text("", encoding="utf-8")
            (root / "eligibility.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
            run(["git", "init", "-q", "-b", "main", source], env=env)
            run(["git", "-C", source, "config", "user.name", "Fixture"], env=env)
            run(["git", "-C", source, "config", "user.email", "fixture@example.test"], env=env)
            (source / "pyproject.toml").write_text("[project]\nname='prf-dev'\n", encoding="utf-8")
            (source / "src/prf_dev").mkdir(parents=True)
            (source / "src/prf_dev/integration.py").write_text("# fixture\n", encoding="utf-8")
            run(["git", "-C", source, "add", "."], env=env)
            run(["git", "-C", source, "commit", "-qm", "fixture base"], env=env)
            run(["jj", "git", "init", "--colocate", source], env=env)
            run(
                [
                    "jj",
                    "-R",
                    source,
                    "git",
                    "remote",
                    "add",
                    "origin",
                    "https://github.com/protocol-robustness/prf-dev.git",
                ],
                env=env,
            )
            run([PRF_DEV_ADAPTER, "create", workspace], env=env)
            self.assertTrue((workspace / ".jj/repo").is_dir())
            self.assertEqual(
                "",
                run(["jj", "--ignore-working-copy", "-R", workspace, "git", "remote", "list"], env=env).stdout.strip(),
            )
            bookmarks = run(
                ["jj", "--ignore-working-copy", "-R", workspace, "bookmark", "list", "--all"], env=env
            ).stdout
            self.assertIn("symphony-base", bookmarks)
            self.assertIn("symphony/PRO-106", bookmarks)
            self.assertNotIn("agent-c-staging", bookmarks)
            self.assertNotIn("main", bookmarks)

    def test_new_workspace_has_only_pinned_base_and_exports_candidate(self):
        with tempfile.TemporaryDirectory(prefix="symphony-jj-isolation-test-") as temp:
            root = Path(temp)
            source = root / "source"
            workspace_root = root / "workspaces"
            workspace = workspace_root / "PRO-100"
            producer_root = root / "producers"
            source.mkdir()

            env = os.environ.copy()
            env.update(
                {
                    "JJ_CONFIG": "",
                    "XDG_CONFIG_HOME": str(root / "xdg"),
                    "SYMPHONY_ENV_FILE": str(root / "empty.env"),
                    "SYMPHONY_JJ_SOURCE_REPO": str(source),
                    "SYMPHONY_JJ_SOURCE_REVISION": "symphony-staging",
                    "SYMPHONY_JJ_WORKSPACE_ROOT": str(workspace_root),
                    "SYMPHONY_WORKSPACES_ROOT": str(workspace_root),
                    "SYMPHONY_PRODUCER_ROOT": str(producer_root),
                    "SYMPHONY_ELIGIBILITY_SCRIPT": str(root / "eligibility.py"),
                }
            )
            (root / "empty.env").write_text("", encoding="utf-8")
            (root / "eligibility.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")

            run(["git", "init", "-q", "-b", "main", source], env=env)
            run(["git", "-C", source, "config", "user.name", "Fixture"], env=env)
            run(["git", "-C", source, "config", "user.email", "fixture@example.test"], env=env)
            (source / "deps.edn").write_text("{}\n", encoding="utf-8")
            (source / "src").mkdir()
            source_file = source / "src/example.clj"
            source_file.write_text("(ns example)\n", encoding="utf-8")
            run(["git", "-C", source, "add", "."], env=env)
            run(["git", "-C", source, "commit", "-qm", "main-only commit"], env=env)
            main_commit = run(["git", "-C", source, "rev-parse", "HEAD"], env=env).stdout.strip()

            source_file.write_text("(ns example)\n;; staging\n", encoding="utf-8")
            run(["git", "-C", source, "add", "."], env=env)
            run(["git", "-C", source, "commit", "-qm", "staging commit"], env=env)
            staging_commit = run(["git", "-C", source, "rev-parse", "HEAD"], env=env).stdout.strip()
            run(["git", "-C", source, "branch", "symphony-staging", staging_commit], env=env)
            run(["jj", "git", "init", "--colocate", source], env=env)

            run([ADAPTER, "create", workspace], env=env)
            self.assertTrue((workspace / ".jj/repo").is_dir())
            remotes = run(["jj", "--ignore-working-copy", "-R", workspace, "git", "remote", "list"], env=env).stdout.strip()
            self.assertEqual("", remotes)
            bookmarks = run(["jj", "--ignore-working-copy", "-R", workspace, "bookmark", "list", "--all"], env=env).stdout
            self.assertIn("symphony-base", bookmarks)
            self.assertIn("symphony/PRO-100", bookmarks)
            self.assertNotIn("main", bookmarks)
            self.assertNotIn("symphony-staging", bookmarks)
            candidate_base = run(
                ["jj", "--ignore-working-copy", "-R", workspace, "log", "-r", "symphony-base", "--no-graph", "-T", "commit_id"],
                env=env,
            ).stdout.strip()
            self.assertEqual(staging_commit, candidate_base)
            self.assertNotEqual(main_commit, candidate_base)

            source_file = workspace / "src/example.clj"
            source_file.write_text("(ns example)\n;; candidate\n", encoding="utf-8")
            run(["jj", "-R", workspace, "bookmark", "set", "symphony/PRO-100", "--revision", "@"], env=env)
            candidate = run(
                ["jj", "--ignore-working-copy", "-R", workspace, "log", "-r", "symphony/PRO-100", "--no-graph", "-T", "commit_id"],
                env=env,
            ).stdout.strip()
            run([EXPORT, "PRO-100", workspace], env=env)
            exported = run(
                ["git", "-C", producer_root / "PRO-100", "rev-parse", "refs/heads/symphony/PRO-100"],
                env=env,
            ).stdout.strip()
            self.assertEqual(candidate, exported)

    def test_legacy_shared_workspace_is_preserved_and_rejected(self):
        with tempfile.TemporaryDirectory(prefix="symphony-jj-legacy-test-") as temp:
            root = Path(temp)
            source = root / "source"
            workspace_root = root / "workspaces"
            workspace = workspace_root / "PRO-101"
            source.mkdir()
            workspace_root.mkdir()
            env = os.environ.copy()
            env.update(
                {
                    "JJ_CONFIG": "",
                    "XDG_CONFIG_HOME": str(root / "xdg"),
                    "SYMPHONY_ENV_FILE": str(root / "empty.env"),
                    "SYMPHONY_JJ_SOURCE_REPO": str(source),
                    "SYMPHONY_JJ_WORKSPACE_ROOT": str(workspace_root),
                    "SYMPHONY_WORKSPACES_ROOT": str(workspace_root),
                    "SYMPHONY_ELIGIBILITY_SCRIPT": str(root / "eligibility.py"),
                }
            )
            (root / "empty.env").write_text("", encoding="utf-8")
            (root / "eligibility.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
            run(["git", "init", "-q", "-b", "main", source], env=env)
            run(["git", "-C", source, "config", "user.name", "Fixture"], env=env)
            run(["git", "-C", source, "config", "user.email", "fixture@example.test"], env=env)
            (source / "deps.edn").write_text("{}\n", encoding="utf-8")
            run(["git", "-C", source, "add", "."], env=env)
            run(["git", "-C", source, "commit", "-qm", "fixture"], env=env)
            run(["jj", "git", "init", "--colocate", source], env=env)
            run(["jj", "-R", source, "workspace", "add", workspace, "--name", "legacy-test", "--revision", "@", "--quiet"], env=env)
            repo_pointer = (workspace / ".jj/repo").read_text(encoding="utf-8")

            result = run([ADAPTER, "create", workspace], env=env, check=False)
            self.assertNotEqual(0, result.returncode)
            self.assertIn("legacy shared JJ store", result.stderr)
            self.assertEqual(repo_pointer, (workspace / ".jj/repo").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
