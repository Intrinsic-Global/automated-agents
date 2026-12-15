#!/usr/bin/env python3
"""Register admitted Symphony staging candidates with prf-dev and disposition them.

This adapter is intentionally a thin wrapper around the existing ``prf-dev
candidate`` contracts.  It is called at the staging commit point, while the
lane bookmark still equals the receipt tip, so an exact admission can be
recorded without weakening the registry's checks.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Callable


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def candidate_id(submission: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(submission)).hexdigest()


def run_command(argv, *, cwd=None, check=True):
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
            f"{(result.stderr or result.stdout).strip()[-1200:]}"
        )
    return result


def resolve_prf_dev(env=None) -> str:
    env = env if env is not None else os.environ
    configured = env.get("PRF_DEV_BIN", "").strip()
    if configured:
        return configured
    root = env.get("PRF_DEV_JJ_REPO", "").strip() or env.get("PRF_DEV_ROOT", "").strip()
    if root:
        return str(Path(root).expanduser() / "bin" / "prf-dev")
    return "prf-dev"


def resolve_integration_base(repo: Path, candidate: str, integration_ref: str = "integration",
                             runner: Callable[..., Any] = run_command) -> str:
    """Return a common ancestor of the candidate and current integration."""
    expression = f"heads(::({candidate}) & ::({integration_ref}))"
    result = runner(
        ["jj", "--ignore-working-copy", "-R", str(repo), "log", "--no-graph",
         "-r", expression, "-T", 'commit_id ++ "\\n"'],
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            f"cannot resolve integration base for {candidate}: "
            f"{(result.stderr or result.stdout).strip()[-800:]}"
        )
    commits = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if len(commits) != 1:
        raise RuntimeError(
            f"candidate {candidate} has {len(commits)} integration merge bases; "
            "an exact integration base is required"
        )
    return commits[0]


def candidate_commits(repo: Path, base: str, candidate: str,
                      runner: Callable[..., Any] = run_command) -> list[str]:
    result = runner(
        ["jj", "--ignore-working-copy", "-R", str(repo), "log", "--no-graph",
         "--reversed", "-r", f"{base}..{candidate}", "-T", 'commit_id ++ "\\n"'],
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            f"cannot list candidate range {base}..{candidate}: "
            f"{(result.stderr or result.stdout).strip()[-800:]}"
        )
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def latest_dispositions(path: Path) -> dict[tuple[str, str], dict[str, Any]]:
    if not path.exists():
        return {}
    if path.is_symlink():
        raise RuntimeError(f"disposition ledger must not be a symlink: {path}")
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            event = row.get("event") if isinstance(row, dict) and "event" in row else row
            if not isinstance(event, dict):
                continue
            lane = event.get("lane")
            commit = event.get("commit")
            if isinstance(lane, str) and isinstance(commit, str):
                latest[(lane, commit)] = event
    return latest


def admission_exists(registry: Path, candidate_id: str, staging_commit: str) -> bool:
    path = Path(str(registry) + ".admissions.jsonl")
    if not path.is_file() or path.is_symlink():
        return False
    try:
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                if not line.strip():
                    continue
                row = json.loads(line)
                admission = row.get("admission") if isinstance(row, dict) and "admission" in row else row
                if (isinstance(admission, dict)
                        and admission.get("candidate_id") == candidate_id
                        and admission.get("staging_commit") == staging_commit):
                    return True
    except (OSError, json.JSONDecodeError):
        return False
    return False


def sync_staging_receipt(
    receipt: dict[str, Any],
    *,
    repo: Path,
    registry: Path,
    ledger: Path,
    prf_dev: str,
    runner: Callable[..., Any] = run_command,
) -> dict[str, Any]:
    """Capture/register/admit one Symphony receipt and disposition its commits.

    The caller must invoke this while the lane bookmark still equals the
    receipt's ``new_staging_sha``.  A stale tip is reported, not forced.
    """
    if receipt.get("schema") != "symphony-staging-receipt.v1":
        raise RuntimeError("registry sync requires symphony-staging-receipt.v1")
    issue = receipt.get("issue")
    candidate_sha = receipt.get("candidate_sha")
    base_sha = receipt.get("base_sha")
    staging_sha = receipt.get("new_staging_sha")
    if not all(isinstance(value, str) and value for value in (issue, candidate_sha, base_sha, staging_sha)):
        raise RuntimeError("staging receipt is missing candidate/base/staging identity")
    repository_id = str(receipt.get("repository_id") or receipt.get("repo") or "prf")
    lane_ref = str(receipt.get("staging_bookmark") or "symphony-staging")
    integration_ref = str(receipt.get("integration_ref") or "integration")
    integration_base = resolve_integration_base(repo, candidate_sha, integration_ref, runner=runner)
    scope = f"{issue}: " + ", ".join(receipt.get("changed_paths") or [])
    evidence_refs = [str(receipt.get("receipt_path") or "")]
    if receipt.get("log"):
        evidence_refs.append(str(receipt["log"]))
    evidence_refs = [value for value in evidence_refs if value]
    with tempfile.TemporaryDirectory(prefix="symphony-candidate-") as raw:
        submission_path = Path(raw) / "candidate.json"
        capture = runner(
            [prf_dev, "candidate", "capture", "--repo", str(repo), "--lane", "symphony",
             "--repository-id", repository_id, "--workspace-id", issue,
             "--source-ref", candidate_sha, "--integration-base-ref", integration_base,
             "--lane-base-ref", base_sha, "--issue-refs", issue,
             "--scope", scope, "--evidence-refs", *evidence_refs,
             "--output", str(submission_path)],
            check=False,
        )
        if capture.returncode:
            raise RuntimeError(
                f"candidate capture failed: {(capture.stderr or capture.stdout).strip()[-1000:]}"
            )
        submission = json.loads(submission_path.read_text(encoding="utf-8"))
        cid = candidate_id(submission)
        registered = runner(
            [prf_dev, "candidate", "register", "--repo", str(repo),
             "--registry", str(registry), "--submission", str(submission_path)],
            check=False,
        )
        if registered.returncode:
            raise RuntimeError(
                f"candidate register failed: {(registered.stderr or registered.stdout).strip()[-1000:]}"
            )

    admission = None
    current_tip = runner(
        ["jj", "--ignore-working-copy", "-R", str(repo), "log", "--no-graph",
         "-r", lane_ref, "-T", "commit_id"],
        check=False,
    ).stdout.strip()
    if admission_exists(registry, cid, staging_sha):
        # A previous attempt may have admitted the candidate before crashing
        # while the bookmark still equals the receipt tip.  Never replay the
        # admission side effect; continue with idempotent disposition repair.
        admission = {"status": "already-admitted", "candidate_id": cid}
    elif current_tip == staging_sha:
        admitted = runner(
            [prf_dev, "candidate", "admit", "--repo", str(repo),
             "--registry", str(registry), "--candidate-id", cid,
             "--lane-ref", lane_ref, "--receipt", str(receipt["receipt_path"])],
            check=False,
        )
        if admitted.returncode:
            raise RuntimeError(
                f"candidate admission failed: {(admitted.stderr or admitted.stdout).strip()[-1000:]}"
            )
        admission = json.loads(admitted.stdout)
    else:
        return {
            "status": "stale-tip",
            "candidate_id": cid,
            "issue": issue,
            "lane_ref": lane_ref,
            "expected_tip": staging_sha,
            "actual_tip": current_tip,
            "included_commits": [],
            "skipped_dispositions": [],
        }

    commits = candidate_commits(repo, base_sha, candidate_sha, runner=runner)
    existing = latest_dispositions(ledger)
    recorded = []
    skipped = []
    for commit in commits:
        event = existing.get(("symphony", commit))
        if event is not None:
            status = event.get("status")
            if status == "INCLUDE" and event.get("candidate_id") == cid:
                skipped.append({"commit": commit, "status": status})
                continue
            if status in {"HOLD", "EXCLUDE", "INTEGRATED", "SUPERSEDED"}:
                skipped.append({"commit": commit, "status": status})
                continue
            if status == "INCLUDE" and event.get("candidate_id") != cid:
                skipped.append({"commit": commit, "status": "include-other-candidate"})
                continue
        disposition = runner(
            [prf_dev, "candidate", "disposition", "record", "--repo", str(repo),
             "--ledger", str(ledger), "--lane", "symphony", "--commit", commit,
             "--status", "INCLUDE", "--issue-refs", issue,
             "--reason", f"admitted Symphony candidate {issue} ({cid})",
             "--candidate-id", cid, "--integration-ref", integration_ref],
            check=False,
        )
        if disposition.returncode:
            raise RuntimeError(
                f"disposition failed for {commit}: "
                f"{(disposition.stderr or disposition.stdout).strip()[-1000:]}"
            )
        recorded.append(commit)
    return {
        "status": "registered",
        "candidate_id": cid,
        "issue": issue,
        "admission": admission,
        "included_commits": recorded,
        "skipped_dispositions": skipped,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--registry", required=True, type=Path)
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--prf-dev", default=None)
    args = parser.parse_args(argv)
    receipt = json.loads(args.receipt.read_text(encoding="utf-8"))
    if not receipt.get("receipt_path"):
        receipt["receipt_path"] = str(args.receipt)
    result = sync_staging_receipt(
        receipt,
        repo=args.repo.expanduser().resolve(),
        registry=args.registry.expanduser().resolve(),
        ledger=args.ledger.expanduser().resolve(),
        prf_dev=args.prf_dev or resolve_prf_dev(),
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())