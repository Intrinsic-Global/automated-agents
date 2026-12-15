#!/usr/bin/env python3
"""Read-only conflict radar for active Symphony candidate branches.

The scan is deliberately small: it uses existing producer Git refs and the
configured JJ staging bookmark, reports overlapping files, and performs a
non-mutating ``git merge-tree`` check when both candidate commits are available
in one repository.  It never blocks dispatch by itself.
"""
from __future__ import annotations

import argparse
import itertools
import json
import os
from pathlib import Path
import re
import subprocess
import time


ISSUE_ID = re.compile(r"^[A-Z][A-Z0-9]+-[0-9]+$")


def run(argv, *, cwd=None, check=True):
    result = subprocess.run(
        [str(item) for item in argv],
        cwd=str(cwd) if cwd is not None else None,
        text=True,
        capture_output=True,
        check=False,
    )
    if check and result.returncode:
        raise RuntimeError(
            f"{argv[0]} failed ({result.returncode}): "
            f"{(result.stderr or result.stdout).strip()[-800:]}"
        )
    return result


def resolve_path(value):
    return Path(os.path.expandvars(os.path.expanduser(str(value)))).resolve()


def jj_commit(repo, revision):
    result = run(["jj", "--ignore-working-copy", "-R", str(repo), "log", "--no-graph",
                  "-r", revision, "-T", "commit_id"], check=False)
    value = result.stdout.strip()
    if result.returncode or not re.fullmatch(r"[0-9a-f]{40}", value):
        raise RuntimeError(f"cannot resolve {revision} in {repo}")
    return value


def candidate_records(document, base_ref, active_hours, now):
    records = []
    for repo_name, cfg in (document.get("repos") or {}).items():
        if cfg.get("workspace_only"):
            continue
        repo_value = cfg.get("jj_repo")
        producer_value = cfg.get("producer_root")
        if not repo_value or not producer_value:
            continue
        repo = resolve_path(repo_value)
        producer_root = resolve_path(producer_value)
        if not (repo / ".jj").is_dir() or not producer_root.is_dir():
            continue
        staging = cfg.get("staging_bookmark", "symphony-staging")
        prefix = cfg.get("bookmark_prefix", "symphony/")
        try:
            staging_commit = jj_commit(repo, staging)
        except RuntimeError:
            continue
        for workspace in sorted(producer_root.iterdir()):
            issue = workspace.name
            if not ISSUE_ID.fullmatch(issue) or not (workspace / ".git").is_dir():
                continue
            branch = f"{prefix}{issue}"
            candidate = run(
                ["git", "-C", str(workspace), "rev-parse", f"refs/heads/{branch}"],
                check=False,
            )
            if candidate.returncode or not re.fullmatch(r"[0-9a-f]{40}", candidate.stdout.strip()):
                continue
            candidate = candidate.stdout.strip()
            timestamp = run(
                ["git", "-C", str(workspace), "show", "-s", "--format=%ct", candidate],
                check=False,
            )
            if timestamp.returncode:
                continue
            try:
                changed_at = int(timestamp.stdout.strip())
            except ValueError:
                continue
            if active_hours > 0 and now - changed_at > active_hours * 3600:
                continue
            base = run(
                ["git", "-C", str(workspace), "merge-base", staging_commit, candidate],
                check=False,
            )
            if base.returncode or not re.fullmatch(r"[0-9a-f]{40}", base.stdout.strip()):
                continue
            base = base.stdout.strip()
            changed = run(
                ["git", "-C", str(workspace), "diff", "--name-only", f"{base}..{candidate}"],
                check=False,
            )
            if changed.returncode:
                continue
            files = sorted({line for line in changed.stdout.splitlines() if line})
            if not files:
                continue
            records.append({
                "repo": repo_name,
                "issue": issue,
                "workspace": str(workspace),
                "base_commit": base,
                "candidate_commit": candidate,
                "changed_at": changed_at,
                "files": files,
            })
    return records


def overlaps(records):
    result = []
    for left, right in itertools.combinations(records, 2):
        if left["repo"] != right["repo"]:
            continue
        shared = sorted(set(left["files"]) & set(right["files"]))
        if shared:
            result.append({
                "repo": left["repo"],
                "issues": [left["issue"], right["issue"]],
                "files": shared,
            })
    return result


def merge_conflict(repo, left, right):
    """Return a non-mutating pairwise merge-tree result when objects are local."""
    present = run(["git", "-C", str(repo), "cat-file", "-e", f"{right['candidate_commit']}^{{commit}}"],
                  check=False)
    if present.returncode:
        return {"status": "unavailable", "reason": "candidate objects are not in one Git store"}
    result = run(
        ["git", "-C", str(repo), "merge-tree", "--write-tree",
         left["candidate_commit"], right["candidate_commit"]],
        check=False,
    )
    if result.returncode == 0:
        return {"status": "clean", "tree": result.stdout.strip()}
    if result.returncode == 1:
        return {
            "status": "conflict",
            "detail": (result.stdout + result.stderr).strip()[-1200:],
        }
    return {"status": "unavailable", "reason": (result.stderr or result.stdout).strip()[-800:]}


def conflict_pairs(records):
    findings = []
    for left, right in itertools.combinations(records, 2):
        if left["repo"] != right["repo"]:
            continue
        shared = sorted(set(left["files"]) & set(right["files"]))
        if not shared:
            continue
        workspace = Path(left["workspace"])
        result = merge_conflict(workspace, left, right)
        findings.append({
            "repo": left["repo"],
            "issues": [left["issue"], right["issue"]],
            "files": shared,
            "merge": result,
        })
    return findings


def scan(document, *, base_ref="integration", active_hours=24, now=None):
    now = int(time.time()) if now is None else int(now)
    records = candidate_records(document, base_ref, active_hours, now)
    return {
        "schema": "symphony.conflict-scan.v1",
        "generated_at": now,
        "active_candidates": records,
        "overlaps": overlaps(records),
        "conflicts": conflict_pairs(records),
        "claim_boundary": (
            "read-only overlap/conflict hints; not a semantic dependency analysis "
            "and not a dispatch block"
        ),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-config", type=Path, required=True)
    parser.add_argument("--base-ref", default="integration")
    parser.add_argument("--active-hours", type=int, default=24)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--fail-on-conflict", action="store_true")
    args = parser.parse_args(argv)
    document = json.loads(args.repo_config.read_text(encoding="utf-8"))
    result = scan(document, base_ref=args.base_ref, active_hours=args.active_hours)
    payload = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload, encoding="utf-8")
    print(payload, end="")
    return 1 if args.fail_on_conflict and result["conflicts"] else 0


if __name__ == "__main__":
    raise SystemExit(main())