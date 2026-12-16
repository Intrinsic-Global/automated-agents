#!/usr/bin/env python3
"""Create and decrypt the one-use integration-promoter challenge.

This is the trusted ``SYMPHONY_COORDINATOR_AUTH_COMMAND`` helper.  It issues a
fresh challenge for the configured repository, decrypts it with the host-only
promoter age identity, and atomically installs the canonical response expected
by ``symphony_integration_review.py authorize``.  An existing response is never
adopted: every invocation issues a new challenge.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import tempfile
from typing import Any, Callable, Mapping


STATUS_SCHEMA = "symphony.promoter-auth.v1"
WORKSPACE_ID = "agent-c-staging"
ROLE = "integration-promoter"
TTL_SECONDS = 90
DEFAULT_TARGET_REF = "integration"
HEX40 = re.compile(r"^[0-9a-f]{40}$")
REQUIRED_ENV = (
    "PRF_DEV_INTEGRATION_REPOSITORY_ID",
    "PRF_DEV_INTEGRATION_AGENT_TRUST_POLICY",
    "PRF_DEV_INTEGRATION_AGENT_AUTH_STATE",
    "PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE",
)
IDENTITY_ENV = "SYMPHONY_PROMOTER_AGE_IDENTITY"

Runner = Callable[..., subprocess.CompletedProcess]


class PromoterAuthError(Exception):
    pass


def run_process(argv, *, cwd=None, check=False) -> subprocess.CompletedProcess:
    """Run one host command without a shell and capture byte output.

    The runner is deliberately the only subprocess boundary so tests can fake
    both ``prf-dev`` and ``age``.
    """
    try:
        return subprocess.run(
            [str(item) for item in argv],
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PromoterAuthError(f"cannot run {Path(str(argv[0])).name}: {exc}") from exc


def _bytes(value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    return str(value).encode()


def _detail(result: subprocess.CompletedProcess) -> str:
    stderr = _bytes(result.stderr).decode("utf-8", errors="replace").strip()
    stdout = _bytes(result.stdout).decode("utf-8", errors="replace").strip()
    return (stderr or stdout or f"exit status {result.returncode}")[-1200:]


def _required_env(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "")
    if not isinstance(value, str) or not value.strip():
        raise PromoterAuthError(f"{name} is required")
    return value.strip()


def _optional_env(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "")
    return value.strip() if isinstance(value, str) else ""


def _configured_path(value: str) -> Path:
    return Path(value).expanduser()


def _reject_symlink(path: Path, label: str) -> None:
    if path.is_symlink():
        raise PromoterAuthError(f"{label} must not be a symlink: {path}")


def _resolve_repo(value: str) -> Path:
    repo = _configured_path(value)
    try:
        repo = repo.resolve(strict=True)
    except OSError as exc:
        raise PromoterAuthError(f"repository does not exist: {repo}") from exc
    if not repo.is_dir():
        raise PromoterAuthError(f"repository is not a directory: {repo}")
    return repo


def _outside_repo(path: Path, repo: Path, label: str) -> None:
    try:
        path.resolve().relative_to(repo)
    except ValueError:
        return
    raise PromoterAuthError(f"{label} must be outside the repository: {path}")


def _validate_artifact(path: Path, repo: Path, label: str) -> None:
    _reject_symlink(path, label)
    if path.exists() and not path.is_file():
        raise PromoterAuthError(f"{label} must be a regular file when present: {path}")
    _outside_repo(path, repo, label)


def _private_directory(path: Path, label: str) -> None:
    _reject_symlink(path, label)
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise PromoterAuthError(f"cannot create {label}: {path}: {exc}") from exc
    if not path.is_dir():
        raise PromoterAuthError(f"{label} is not a directory: {path}")


def _existing_state_status(path: Path) -> str | None:
    if path.is_symlink() or not path.is_file():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    status = document.get("status") if isinstance(document, dict) else None
    return status if isinstance(status, str) else None


def _remove_stale(paths: list[tuple[str, Path]]) -> list[str]:
    """Remove regular leftovers; refuse symlinks and non-regular files."""
    removed = []
    for label, path in paths:
        if not path.exists() and not path.is_symlink():
            continue
        try:
            metadata = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(metadata.st_mode):
            raise PromoterAuthError(
                f"refusing to remove {label} because it is not a regular file: {path}"
            )
        path.unlink()
        removed.append(label)
    return removed


def resolve_prf_dev(env: Mapping[str, str]) -> list[str]:
    configured = _optional_env(env, "PRF_DEV_BIN")
    if configured:
        try:
            return shlex.split(configured)
        except ValueError as exc:
            raise PromoterAuthError(f"PRF_DEV_BIN is malformed: {exc}") from exc
    root = _optional_env(env, "PRF_DEV_ROOT")
    if root:
        return [str(_configured_path(root) / "bin" / "prf-dev")]
    return ["prf-dev"]


def resolve_age(env: Mapping[str, str]) -> list[str]:
    configured = _optional_env(env, "AGE_BIN")
    if not configured:
        return ["age"]
    try:
        return shlex.split(configured)
    except ValueError as exc:
        raise PromoterAuthError(f"AGE_BIN is malformed: {exc}") from exc


def _challenge_argv(
    prf_dev: list[str],
    command: tuple[str, ...],
    *,
    repo: Path,
    repository_id: str,
    trust_policy: Path,
    challenge_file: Path,
    state_file: Path,
    source_commit: str,
    target_ref: str,
) -> list[str]:
    return [
        *prf_dev,
        *command,
        "--repo", str(repo),
        "--repository-id", repository_id,
        "--workspace-id", WORKSPACE_ID,
        "--trust-policy", str(trust_policy),
        "--challenge-file", str(challenge_file),
        "--state-file", str(state_file),
        "--ref", source_commit,
        "--role", ROLE,
        "--target-ref", target_ref,
        "--ttl-seconds", str(TTL_SECONDS),
    ]


def _parser_rejected_command(result: subprocess.CompletedProcess) -> bool:
    if result.returncode != 2:
        return False
    text = (_bytes(result.stderr) + b" " + _bytes(result.stdout)).decode(
        "utf-8", errors="replace"
    )
    return "invalid choice" in text or "unknown command" in text


def _issue_challenge(
    runner: Runner,
    prf_dev: list[str],
    *,
    repo: Path,
    repository_id: str,
    trust_policy: Path,
    challenge_file: Path,
    state_file: Path,
    source_commit: str,
    target_ref: str,
) -> tuple[subprocess.CompletedProcess, list[str]]:
    options = {
        "repo": repo,
        "repository_id": repository_id,
        "trust_policy": trust_policy,
        "challenge_file": challenge_file,
        "state_file": state_file,
        "source_commit": source_commit,
        "target_ref": target_ref,
    }
    argv = _challenge_argv(prf_dev, ("agent-challenge",), **options)
    result = runner(argv, cwd=repo, check=False)
    if result.returncode == 0:
        return result, argv
    # Current prf-dev releases expose this as `routine agent-challenge`.
    # Keep the documented top-level form first for compatible wrappers.
    if _parser_rejected_command(result):
        nested = _challenge_argv(prf_dev, ("routine", "agent-challenge"), **options)
        result = runner(nested, cwd=repo, check=False)
        if result.returncode == 0:
            return result, nested
    raise PromoterAuthError(f"prf-dev agent-challenge failed: {_detail(result)}")


def _receipt(result: subprocess.CompletedProcess) -> dict[str, Any]:
    text = _bytes(result.stdout).decode("utf-8", errors="replace").strip()
    if not text:
        return {}
    try:
        document = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            return {}
        try:
            document = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            return {}
    return document if isinstance(document, dict) else {}


def _decrypt_response(
    runner: Runner,
    age: list[str],
    *,
    repo: Path,
    identity: Path,
    challenge_file: Path,
) -> bytes:
    argv = [*age, "--decrypt", "--identity", str(identity), str(challenge_file)]
    result = runner(argv, cwd=repo, check=False)
    if result.returncode:
        raise PromoterAuthError(f"age challenge decryption failed: {_detail(result)}")
    plaintext = _bytes(result.stdout)
    if not plaintext:
        raise PromoterAuthError("age produced an empty challenge response")
    if len(plaintext) > 16_384:
        raise PromoterAuthError("decrypted challenge response exceeds the size limit")
    return plaintext


def _atomic_write_private(path: Path, payload: bytes) -> None:
    """Write a private sibling temp file and atomically replace ``path``."""
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise


def issue_promoter_response(
    repo_value: str,
    review_issue: str,
    source_commit: str,
    target_commit: str,
    *,
    env: Mapping[str, str],
    runner: Runner = run_process,
) -> dict[str, Any]:
    """Issue, decrypt, and install one fresh promoter response."""
    if not review_issue.strip():
        raise PromoterAuthError("review issue must not be empty")
    if not HEX40.fullmatch(source_commit) or not HEX40.fullmatch(target_commit):
        raise PromoterAuthError("source and target commits must be exact 40-character hex commits")

    repository_id = _required_env(env, "PRF_DEV_INTEGRATION_REPOSITORY_ID")
    trust_policy = _configured_path(
        _required_env(env, "PRF_DEV_INTEGRATION_AGENT_TRUST_POLICY")
    )
    state_file = _configured_path(
        _required_env(env, "PRF_DEV_INTEGRATION_AGENT_AUTH_STATE")
    )
    response_file = _configured_path(
        _required_env(env, "PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE")
    )
    identity = _configured_path(_required_env(env, IDENTITY_ENV))
    target_ref = _optional_env(env, "PRF_DEV_INTEGRATION_TARGET_REF") or DEFAULT_TARGET_REF

    repo = _resolve_repo(repo_value)
    _reject_symlink(trust_policy, "agent trust policy")
    if not trust_policy.is_file():
        raise PromoterAuthError(f"agent trust policy is missing: {trust_policy}")
    _reject_symlink(identity, "promoter age identity")
    if not identity.is_file():
        raise PromoterAuthError(f"promoter age identity is missing: {identity}")

    challenge_file = Path(str(state_file) + ".challenge.age")
    artifacts = (
        ("challenge state", state_file),
        ("encrypted challenge", challenge_file),
        ("challenge response", response_file),
    )
    for label, path in artifacts:
        _validate_artifact(path, repo, label)

    resolved_artifacts = [path.resolve() for _, path in artifacts]
    if len(set(resolved_artifacts)) != len(resolved_artifacts):
        raise PromoterAuthError("challenge state, challenge, and response paths must be distinct")
    protected = {trust_policy.resolve(), identity.resolve()}
    for label, path in artifacts:
        if path.resolve() in protected:
            raise PromoterAuthError(f"{label} must not overwrite the trust policy or age identity")

    # Create directories before touching stale files so a path failure cannot
    # destroy evidence from a prior attempt.
    _private_directory(state_file.parent, "challenge state directory")
    _private_directory(challenge_file.parent, "encrypted challenge directory")
    _private_directory(response_file.parent, "challenge response directory")

    previous_state_status = _existing_state_status(state_file)
    removed = _remove_stale(list(artifacts))

    prf_dev = resolve_prf_dev(env)
    age = resolve_age(env)
    challenge_result, _ = _issue_challenge(
        runner,
        prf_dev,
        repo=repo,
        repository_id=repository_id,
        trust_policy=trust_policy,
        challenge_file=challenge_file,
        state_file=state_file,
        source_commit=source_commit,
        target_ref=target_ref,
    )
    # Only the encrypted challenge is needed to decrypt.  prf-dev owns the
    # verifier state; its absence here is left for authorize to report.
    _reject_symlink(challenge_file, "encrypted challenge")
    if not challenge_file.is_file():
        raise PromoterAuthError(f"prf-dev did not create the encrypted challenge: {challenge_file}")

    receipt = _receipt(challenge_result)
    receipt_commit = receipt.get("commit")
    if isinstance(receipt_commit, str) and receipt_commit != source_commit:
        raise PromoterAuthError("issued challenge does not match the requested source commit")
    receipt_target = receipt.get("target_commit")
    if isinstance(receipt_target, str) and receipt_target != target_commit:
        raise PromoterAuthError("issued challenge does not match the requested target commit")

    plaintext = _decrypt_response(
        runner, age, repo=repo, identity=identity, challenge_file=challenge_file
    )
    _atomic_write_private(response_file, plaintext)

    result: dict[str, Any] = {
        "schema": STATUS_SCHEMA,
        "status": "response-ready",
        "review_issue": review_issue,
        "repository_id": repository_id,
        "workspace_id": WORKSPACE_ID,
        "role": ROLE,
        "source_commit": source_commit,
        "target_commit": target_commit,
        "target_ref": target_ref,
        "state_file": str(state_file),
        "challenge_file": str(challenge_file),
        "response_file": str(response_file),
        "response_sha256": hashlib.sha256(plaintext).hexdigest(),
    }
    if isinstance(receipt.get("challenge_id"), str):
        result["challenge_id"] = receipt["challenge_id"]
    if isinstance(receipt.get("expires_at"), str):
        result["expires_at"] = receipt["expires_at"]
    if previous_state_status:
        result["previous_state_status"] = previous_state_status
    if removed:
        result["replaced_stale"] = removed
    return result


def _error_status(review_issue: str, message: str) -> str:
    return json.dumps({
        "schema": STATUS_SCHEMA,
        "status": "error",
        "review_issue": review_issue,
        "error": message,
    }, indent=2, sort_keys=True)


def main(argv: list[str] | None = None, *, env: Mapping[str, str] | None = None,
         runner: Runner | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("repo")
    parser.add_argument("review_issue")
    parser.add_argument("source_commit")
    parser.add_argument("target_commit")
    args = parser.parse_args(argv)

    environment = os.environ if env is None else env
    try:
        result = issue_promoter_response(
            args.repo,
            args.review_issue,
            args.source_commit,
            args.target_commit,
            env=environment,
            runner=run_process if runner is None else runner,
        )
    except (PromoterAuthError, OSError) as exc:
        print(_error_status(args.review_issue, str(exc)))
        return 1
    except Exception as exc:
        print(_error_status(args.review_issue, str(exc)))
        return 1
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())