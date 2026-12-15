#!/usr/bin/env python3
"""Emit narrow outer-bwrap mounts for the Symphony host and agent sandbox."""
import json
import os
from pathlib import Path
import sys


def expand_path(value):
    return Path(os.path.expandvars(os.path.expanduser(value))).resolve()


def env_path(name, default):
    value = os.environ.get(name)
    return expand_path(value if value else default)


def jj_store(repo):
    metadata = repo / ".jj" / "repo"
    if metadata.is_dir():
        return metadata.resolve()
    if not metadata.is_file():
        return None
    pointer = metadata.read_text(encoding="utf-8").strip()
    if not pointer or pointer == "repo-local":
        return None
    return (metadata.parent / pointer).resolve()


def main(role):
    worktree = expand_path(os.environ["SYMPHONY_ELIXIR_ROOT"])
    code_root = expand_path(os.environ["CODE_ROOT"])
    workspaces = expand_path(os.environ["SYMPHONY_WORKSPACES_ROOT"])
    if not worktree.is_dir() or not workspaces.is_dir():
        raise ValueError("Symphony worktree and workspace root must exist")

    read_only = {worktree}
    read_write = {
        workspaces,
        env_path("SYMPHONY_LOGS_ROOT", str(code_root / ".symphony-logs")),
        env_path("SYMPHONY_INTEGRATION_REVIEW_DIR", str(code_root / ".symphony-integration-reviews")),
        env_path("SYMPHONY_STATE_DIR", str(workspaces / ".symphony-state")),
    }

    configured_repos = set()
    source_repo = os.environ.get("SYMPHONY_JJ_SOURCE_REPO")
    if source_repo:
        configured_repos.add(expand_path(source_repo))
    if role.startswith("reviewer") or role.endswith("reviewer"):
        repo_config = os.environ.get("SYMPHONY_REPO_CONFIG")
        if repo_config and Path(repo_config).is_file():
            document = json.loads(Path(repo_config).read_text(encoding="utf-8"))
            for value in document.get("repos", {}).values():
                repo = value.get("jj_repo")
                if isinstance(repo, str) and repo:
                    candidate = expand_path(repo)
                    if candidate.is_dir():
                        configured_repos.add(candidate)
        shared_repo = os.environ.get("SYMPHONY_JJ_REPO")
        if shared_repo:
            candidate = expand_path(shared_repo)
            if candidate.is_dir():
                configured_repos.add(candidate)
        for name in (
            "PRF_DEV_ROOT",
            "PRF_DEV_JJ_REPO",
            "PRF_DEV_QUALIFICATION_POLICY_ROOT",
            "PRF_DEV_ROUTINE_TRUST_POLICY",
            "PRF_DEV_INTEGRATION_AGENT_TRUST_POLICY",
            "PRF_DEV_INTEGRATION_STABILITY_SNAPSHOT",
            "PRF_DEV_INTEGRATION_STABILITY_REPORT",
            "CLJ_TOOLS_JAR",
            "CLJ_CONFIG",
            "GITLIBS",
            "CLOJURE_CLI_LOCAL_REPO",
            "JAVA_HOME",
        ):
            value = os.environ.get(name)
            if value:
                configured_path = expand_path(value)
                if configured_path.exists():
                    read_only.add(configured_path)
        routine_records = os.environ.get("PRF_DEV_ROUTINE_RECORDS_ROOT")
        if routine_records:
            read_write.add(expand_path(routine_records))

    for repo in configured_repos:
        if not repo.is_dir():
            continue
        read_only.add(repo)
        store = jj_store(repo)
        if store is not None:
            if role.startswith("reviewer") or role.endswith("reviewer"):
                read_write.add(store)
            else:
                read_only.add(store)

    # The outer host can run trusted hooks, while Codex receives its separate
    # per-issue writable root from workflow policy. Never mount CODE_ROOT as a
    # whole: that tree can contain SSH keys and other operator secrets.
    paths = {path for path in read_only | read_write if path.exists()}
    directories = set()
    for path in paths:
        if path.is_file():
            directories.add(path.parent)
        if path != code_root and code_root not in path.parents:
            directories.add(path.parent)
        parent = path.parent
        while parent != code_root and code_root in parent.parents:
            directories.add(parent)
            parent = parent.parent

    output = []
    for directory in sorted(directories, key=lambda item: (len(item.parts), str(item))):
        output.append(("dir", directory))
    for path in sorted(read_only - read_write, key=str):
        if path.exists():
            output.append(("ro", path))
    for path in sorted(read_write, key=str):
        if path.exists():
            output.append(("rw", path))

    for kind, path in output:
        print(f"{kind}\t{path}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: symphony_mount_plan.py <role>")
    try:
        main(sys.argv[1])
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as error:
        raise SystemExit(f"Symphony mount plan rejected: {error}")
