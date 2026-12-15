#!/usr/bin/env python3
"""Run one integration-coordinator validation command in Bubblewrap.

The coordinator supplies the exact candidate workspace and the configured
signer-key/credential masks.  Process isolation is delegated to the same
``_run_isolated`` implementation used by routine-source staging, and the
retained artifact is a ``symphony.command-execution.v1`` record bound to the
candidate tree before and after execution.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
from types import ModuleType


SCHEMA = "symphony.command-execution.v1"
STAGE_REVIEWED = Path(__file__).resolve().parents[1] / "symphony-stage-reviewed.py"
HEX40 = re.compile(r"^[0-9a-f]{40}$")


def load_stage_reviewed() -> ModuleType:
    path = STAGE_REVIEWED
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(f"symphony-stage-reviewed.py is missing or unsafe: {path}")
    spec = importlib.util.spec_from_file_location("symphony_stage_reviewed", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load isolated execution support from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def candidate_tree(module: ModuleType, repo: Path, workspace: Path, *, snapshot: bool) -> str:
    if snapshot:
        # Snapshot working-copy changes into JJ before reading the resulting
        # commit/tree.  This is what makes a candidate command that edits the
        # workspace observable as a different tree.
        module.run(["jj", "-R", str(workspace), "status"])
    commit = module.jj_commit(workspace, "@")
    tree = module.commit_tree(git_root(repo), commit)
    if not HEX40.fullmatch(tree):
        raise RuntimeError(f"cannot resolve candidate tree for {commit}")
    return tree


def git_root(repo: Path) -> Path:
    """Find the backing Git worktree for a JJ workspace or repository root."""
    if (repo / ".git").exists():
        return repo
    pointer = repo / ".jj" / "repo"
    if pointer.is_file():
        store = (pointer.parent / pointer.read_text(encoding="utf-8").strip()).resolve()
    elif pointer.is_dir():
        store = pointer.resolve()
    else:
        raise RuntimeError(f"JJ repository has no backing store: {repo}")
    for candidate in (store.parent.parent, *store.parents):
        if (candidate / ".git").exists():
            return candidate
    raise RuntimeError(f"JJ repository has no discoverable backing Git worktree: {repo}")


def write_artifact(path: Path, document: dict) -> str:
    """Create a private, immutable command-execution artifact."""
    path = Path(path)
    if path.is_symlink() or path.exists():
        raise RuntimeError(f"refusing to overwrite an existing validation artifact: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(document, indent=2, sort_keys=True) + "\n").encode()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    try:
        with os.fdopen(descriptor, "wb", closefd=False) as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(descriptor)
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    os.chmod(path, 0o400)
    return hashlib.sha256(payload).hexdigest()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path, help="backing JJ/Git repository")
    parser.add_argument("--workspace", required=True, type=Path, help="candidate workspace")
    parser.add_argument("--artifact", required=True, type=Path, help="new command-execution artifact")
    parser.add_argument("--expected-tree", required=True, help="exact assembled candidate tree")
    parser.add_argument(
        "--signer-key",
        dest="signer_keys",
        action="append",
        default=[],
        help="host private key to mask inside the isolated namespace; repeatable",
    )
    parser.add_argument(
        "--mask-path",
        dest="mask_paths",
        action="append",
        default=[],
        help="additional host credential path to mask; repeatable",
    )
    parser.add_argument("command", nargs=argparse.REMAINDER, help="validation argv after --")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    command = list(args.command)
    if command[:1] == ["--"]:
        command = command[1:]
    if not command or any(not str(part) for part in command):
        parser.error("validation command must be a non-empty argv after --")
    command = [str(part) for part in command]
    if not HEX40.fullmatch(args.expected_tree):
        parser.error("--expected-tree must be an exact 40-hex Git tree")
    repo = args.repo.expanduser().resolve()
    workspace = args.workspace.expanduser().resolve()
    artifact_path = args.artifact.expanduser()
    if not repo.is_dir():
        parser.error(f"repository is missing: {repo}")
    if not workspace.is_dir():
        parser.error(f"candidate workspace is missing: {workspace}")

    module = load_stage_reviewed()
    before_tree = candidate_tree(module, repo, workspace, snapshot=False)
    result = module._run_isolated(
        command,
        workspace,
        list(args.signer_keys),
        extra_mask_paths=list(args.mask_paths),
    )
    after_tree = candidate_tree(module, repo, workspace, snapshot=True)

    artifact = dict(result)
    if artifact.get("schema") != SCHEMA:
        raise RuntimeError("isolated execution did not return a symphony.command-execution.v1 record")
    artifact["candidate_tree_before"] = before_tree
    artifact["candidate_tree_after"] = after_tree
    digest = write_artifact(artifact_path, artifact)
    exit_code = result.get("exit_code")
    if isinstance(exit_code, bool) or not isinstance(exit_code, int):
        raise RuntimeError("isolated execution returned an invalid exit status")
    tree_matches = before_tree == args.expected_tree and after_tree == args.expected_tree
    status = "passed" if exit_code == 0 and tree_matches else "failed"
    print(
        json.dumps(
            {
                "status": status,
                "artifact": str(artifact_path.resolve()),
                "sha256": digest,
                "command": result.get("command"),
                "configured_command": " ".join(command),
                "exit_code": exit_code,
                "candidate_tree_before": before_tree,
                "candidate_tree_after": after_tree,
            },
            sort_keys=True,
        )
    )
    if exit_code != 0:
        return exit_code if 0 < exit_code < 256 else 1
    return 0 if tree_matches else 1


if __name__ == "__main__":
    raise SystemExit(main())