#!/usr/bin/env python3
"""Deterministic coordinator for one cross-lane PRF integration cycle.

The coordinator is deliberately a small, stdlib-only state machine.  It never
merges, reviews, or promotes by itself: it calls the existing ``prf-dev`` and
``symphony_integration_review.py`` contracts, records their exact outputs, and
stops at an explicit handoff when authority or configuration is missing.

Default operation is a dry run.  A dry run still performs the read-only plan,
isolated assembly, exact-tree validation, and (when a review issue is known)
the immutable review-manifest preparation, then stops at ``prepared``.  It does
not consume promoter authorization, mutate Linear, or record an integration
epoch.  ``--apply`` plus Linear team configuration enables those side effects.

Validation commands are resolved, in order, from:

* repeated ``--validation-command`` arguments (shell-like strings or JSON argv);
* ``SYMPHONY_COORDINATOR_VALIDATION_COMMANDS`` (a JSON list of commands);
* ``--validation-config`` / ``SYMPHONY_COORDINATOR_CONFIG`` (``validation`` or
  ``validation_commands`` in a JSON object);
* ``--repo-config`` / ``SYMPHONY_REPO_CONFIG`` / ``symphony-repos.json`` under
  the selected ``--repo-config-name`` (default ``prf``), using its
  ``validation`` array.

No implicit validation command is ever invented.  Missing or malformed
validation configuration fails closed before the assembly is admitted.
Candidate commands are never executed on the host: each one is delegated to
the isolated validation helper, which reuses the Bubblewrap execution path
from ``symphony-stage-reviewed.py`` and writes a
``symphony.command-execution.v1`` artifact.  The coordinator verifies the
artifact's exit status and tree binding before using it as staging evidence.

State is written atomically to ``<cycle-root>/<cycle-id>.json``.  Artifacts for
the cycle live under ``<cycle-root>/<cycle-id>/``.  A rerun loads that state and
skips completed phases whose evidence still exists; a crash between a command
and its state update is recovered from the durable artifact instead of
repeating a non-idempotent external action.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Sequence


SCHEMA = "symphony.integration-coordinator-cycle.v1"
STAGING_ADVANCE_SCHEMA = "symphony.staging-advance.v1"
STAGING_RETRY_SECONDS = 300
PLAN_SCHEMA = "prf-dev.dependency-closed-selection.v1"
CYCLE_PLAN_SCHEMA = "prf-dev.integration-cycle-plan.v1"
ASSEMBLY_SCHEMA = "prf-dev.integration-cycle-assembly.v1"
STAGING_SCHEMA = "prf-dev.staging-admission.v1"
MANIFEST_SCHEMA = "symphony.integration-review-manifest.v1"
AUTHORIZATION_SCHEMA = "symphony.integration-promoter-authorization.v1"
PROMOTION_SCHEMA = "prf-dev.integration-promotion.v1"
EPOCH_SCHEMA = "prf-dev.integration-epoch.v2"
REQUIRED_INTEGRATION_VALIDATION = {"bb validate", "bb backstop"}
EXECUTION_SCHEMA = "symphony.command-execution.v1"
REPAIR_SCHEMA = "symphony.repair-task.v1"
REVIEW_SCRIPT = Path(__file__).resolve().with_name("symphony_integration_review.py")
VALIDATION_HELPER = Path(__file__).resolve().with_name("symphony_integration_validate.py")
STAGE_SCRIPT = Path(__file__).resolve().with_name("symphony-stage-reviewed.py")
DEFAULT_REPO_CONFIG = Path(__file__).resolve().parents[1] / "symphony-repos.json"
ISSUE_ID = re.compile(r"^[A-Z][A-Z0-9]+-[0-9]+$")
HEX40 = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
BLOCKER_HEX40 = re.compile(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])")
BLOCKER_HEX64 = re.compile(r"(?<![0-9a-f])[0-9a-f]{64}(?![0-9a-f])")
DEFAULT_LABELS = ("symphony-integration", "symphony-integration-review")
COMPLETED_PHASE = {
    "plan": "planned",
    "assemble": "assembled",
    "validate": "validated",
    "create-review": "review-created",
    "prepare": "prepared",
    "authorize": "authorized",
    "route": "routed",
    "verify": "verified",
    "record": "recorded",
}
PHASE_RANK = {
    "initialized": 0,
    "planned": 1,
    "assembled": 2,
    "validated": 3,
    "review-created": 3,
    "prepared": 4,
    "authorized": 5,
    "routed": 6,
    "awaiting-promotion": 6,
    "verified": 7,
    "recorded": 8,
}
AUTH_ENV = (
    "PRF_DEV_INTEGRATION_REPOSITORY_ID",
    "PRF_DEV_INTEGRATION_AGENT_TRUST_POLICY",
    "PRF_DEV_INTEGRATION_AGENT_AUTH_STATE",
    "PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE",
)
VALIDATION_SIGNER_KEY_ENV = (
    "PRF_DEV_ROUTINE_CODER_KEY",
    "PRF_DEV_ROUTINE_REVIEWER_KEY",
    "PRF_DEV_ROUTINE_STAGER_KEY",
)
VALIDATION_AUTH_MASK_ENV = (
    "PRF_DEV_INTEGRATION_AGENT_AUTH_STATE",
    "PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE",
)
MAX_STATE_OUTPUT = 256 * 1024


class CoordinatorError(Exception):
    """A configuration or contract error that must fail closed."""


class BlockedPhase(CoordinatorError):
    def __init__(self, blockers: Sequence[str]):
        super().__init__("; ".join(blockers))
        self.blockers = list(blockers)


def canonical_json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def atomic_write_bytes(path: Path, payload: bytes, *, create_only: bool = False) -> None:
    """Write bytes durably, either replacing state or creating evidence once."""
    path = Path(path)
    if path.is_symlink():
        raise CoordinatorError(f"refusing to write a symlinked path: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if create_only and path.exists():
        raise FileExistsError(str(path))
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        if create_only:
            try:
                os.link(temporary, path)
            except FileExistsError:
                raise
        else:
            os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def atomic_write_json(path: Path, document: Any, *, create_only: bool = False) -> None:
    atomic_write_bytes(
        path,
        (json.dumps(document, indent=2, sort_keys=True) + "\n").encode(),
        create_only=create_only,
    )


def truncate_output(value: str, limit: int = MAX_STATE_OUTPUT) -> tuple[str, bool]:
    if len(value) <= limit:
        return value, False
    return value[-limit:], True


@dataclass(frozen=True)
class CommandResult:
    argv: list[str]
    cwd: str | None
    returncode: int
    stdout: str
    stderr: str
    started_at: int
    finished_at: int

    @property
    def ok(self) -> bool:
        return self.returncode == 0

    def as_dict(self) -> dict[str, Any]:
        stdout, stdout_truncated = truncate_output(self.stdout)
        stderr, stderr_truncated = truncate_output(self.stderr)
        document: dict[str, Any] = {
            "argv": list(self.argv),
            "cwd": self.cwd,
            "returncode": self.returncode,
            "stdout": stdout,
            "stderr": stderr,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }
        if stdout_truncated:
            document["stdout_truncated"] = True
        if stderr_truncated:
            document["stderr_truncated"] = True
        return document


class CommandRunner:
    """Subprocess boundary used by every external command."""

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        timeout: int | None = None,
    ) -> CommandResult:
        raise NotImplementedError


class SubprocessRunner(CommandRunner):
    def __init__(self, clock: Callable[[], int] = lambda: int(time.time())):
        self.clock = clock

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        timeout: int | None = None,
    ) -> CommandResult:
        started = int(self.clock())
        command = [str(item) for item in argv]
        try:
            completed = subprocess.run(
                command,
                cwd=str(cwd) if cwd is not None else None,
                env=env,
                check=False,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
            )
            return CommandResult(
                argv=command,
                cwd=str(cwd) if cwd is not None else None,
                returncode=completed.returncode,
                stdout=completed.stdout,
                stderr=completed.stderr,
                started_at=started,
                finished_at=int(self.clock()),
            )
        except subprocess.TimeoutExpired as exc:
            return CommandResult(
                argv=command,
                cwd=str(cwd) if cwd is not None else None,
                returncode=124,
                stdout=exc.stdout or "",
                stderr=(exc.stderr or "") + f"\ncommand timed out after {timeout} seconds",
                started_at=started,
                finished_at=int(self.clock()),
            )
        except OSError as exc:
            return CommandResult(
                argv=command,
                cwd=str(cwd) if cwd is not None else None,
                returncode=127,
                stdout="",
                stderr=str(exc),
                started_at=started,
                finished_at=int(self.clock()),
            )


@dataclass(frozen=True)
class ValidationCommand:
    argv: list[str]

    @property
    def display(self) -> str:
        return shlex.join(self.argv)


@dataclass(frozen=True)
class LinearSettings:
    team_id: str | None
    team_key: str | None
    project_id: str | None
    state_name: str
    labels: tuple[str, ...]

    @property
    def has_team(self) -> bool:
        return bool(self.team_id or self.team_key)


class LinearClient:
    """Minimal Linear GraphQL transport; replaceable in tests."""

    def __init__(self, token: str, *, timeout: int = 20, opener: Callable[..., Any] | None = None):
        self.token = token
        self.timeout = timeout
        self.opener = opener

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        request = urllib.request.Request(
            "https://api.linear.app/graphql",
            data=json.dumps({"query": query, "variables": variables}).encode(),
            headers={"Content-Type": "application/json", "Authorization": self.token},
            method="POST",
        )
        opener = self.opener or urllib.request.urlopen
        try:
            with opener(request, timeout=self.timeout) as response:
                payload = json.load(response)
        except (OSError, json.JSONDecodeError) as exc:
            raise CoordinatorError(f"Linear request failed: {exc}") from exc
        if payload.get("errors"):
            raise CoordinatorError("Linear GraphQL rejected the request: " + json.dumps(payload["errors"])[:800])
        data = payload.get("data")
        if not isinstance(data, dict):
            raise CoordinatorError("Linear GraphQL response has no data")
        return data

    def resolve_team(self, settings: LinearSettings) -> dict[str, Any]:
        fields = "id key name states{nodes{id name}} labels{nodes{id name}}"
        if settings.team_id:
            data = self.graphql(
                f"query($id:String!){{team(id:$id){{{fields}}}}}",
                {"id": settings.team_id},
            )
            team = data.get("team")
            if not isinstance(team, dict) or team.get("id") != settings.team_id:
                raise CoordinatorError("Linear team lookup did not match the configured team id")
            return team
        if settings.team_key:
            data = self.graphql(
                f"query($key:String!){{teams(filter:{{key:{{eq:$key}}}}){{nodes{{{fields}}}}}}}",
                {"key": settings.team_key},
            )
            teams = ((data.get("teams") or {}).get("nodes") or [])
            if len(teams) != 1 or teams[0].get("key") != settings.team_key:
                raise CoordinatorError("Linear team key did not resolve to exactly one team")
            return teams[0]
        raise CoordinatorError("Linear team configuration is missing")

    def find_issue_by_title(self, team_id: str, title: str) -> dict[str, Any] | None:
        data = self.graphql(
            "query($teamId:ID!,$title:String!){issues(filter:{team:{id:{eq:$teamId}},"
            "title:{eq:$title}}){nodes{id identifier url}}}",
            {"teamId": team_id, "title": title},
        )
        issues = ((data.get("issues") or {}).get("nodes") or [])
        if len(issues) > 1:
            raise CoordinatorError("multiple Linear issues match the deterministic review title")
        return issues[0] if issues else None

    def create_issue(
        self,
        settings: LinearSettings,
        *,
        title: str,
        description: str,
    ) -> dict[str, Any]:
        team = self.resolve_team(settings)
        existing = self.find_issue_by_title(team["id"], title)
        if existing:
            identifier = existing.get("identifier")
            if not isinstance(identifier, str) or not ISSUE_ID.fullmatch(identifier):
                raise CoordinatorError("existing Linear review issue has an invalid identifier")
            return existing
        issue_input: dict[str, Any] = {
            "teamId": team["id"],
            "title": title,
            "description": description,
        }
        if settings.project_id:
            issue_input["projectId"] = settings.project_id
        data = self.graphql(
            "mutation($input:IssueCreateInput!){issueCreate(input:$input)"
            "{success issue{id identifier url}}}",
            {"input": issue_input},
        )
        result = data.get("issueCreate") or {}
        issue = result.get("issue") or {}
        identifier = issue.get("identifier")
        if not result.get("success") or not isinstance(identifier, str) or not ISSUE_ID.fullmatch(identifier):
            raise CoordinatorError("Linear did not create a valid integration review issue")
        return issue

    def route_issue(
        self,
        settings: LinearSettings,
        *,
        identifier: str,
        state_name: str,
        labels: Sequence[str],
    ) -> dict[str, Any]:
        team = self.resolve_team(settings)
        data = self.graphql(
            "query($id:String!){issue(id:$id){id identifier state{name} "
            "team{id states{nodes{id name}} labels{nodes{id name}}} labels{nodes{id name}}}}",
            {"id": identifier},
        )
        issue = data.get("issue")
        if not isinstance(issue, dict) or issue.get("identifier") != identifier:
            raise CoordinatorError("Linear integration review issue lookup did not match its identifier")
        if (issue.get("team") or {}).get("id") != team["id"]:
            raise CoordinatorError("integration review issue belongs to a different Linear team")
        states = ((issue.get("team") or {}).get("states") or {}).get("nodes") or []
        matching_states = [item for item in states if item.get("name") == state_name]
        if len(matching_states) != 1:
            raise CoordinatorError(f"Linear team does not expose one unique {state_name} state")
        team_labels = ((issue.get("team") or {}).get("labels") or {}).get("nodes") or []
        label_ids = {item.get("name"): item.get("id") for item in team_labels if item.get("name")}
        missing = [name for name in labels if name not in label_ids]
        if missing:
            label_data = self.graphql(
                "query($names:[String!]){issueLabels(filter:{name:{in:$names}}){nodes{id name}}}",
                {"names": list(labels)},
            )
            for item in ((label_data.get("issueLabels") or {}).get("nodes") or []):
                if item.get("name"):
                    label_ids[item["name"]] = item.get("id")
            missing = [name for name in labels if not label_ids.get(name)]
        if missing:
            raise CoordinatorError("Linear team is missing required review labels: " + ", ".join(missing))
        required_ids = {label_ids[name] for name in labels}
        existing_ids = {
            item.get("id")
            for item in ((issue.get("labels") or {}).get("nodes") or [])
            if item.get("id")
        }
        desired_ids = sorted(existing_ids | required_ids)
        current_state = (issue.get("state") or {}).get("name")
        if current_state == state_name and required_ids.issubset(existing_ids):
            return {
                "status": "already-routed",
                "issue": identifier,
                "issue_id": issue.get("id"),
                "state": state_name,
                "labels": list(labels),
            }
        updated = self.graphql(
            "mutation($id:String!,$input:IssueUpdateInput!){issueUpdate(id:$id,input:$input)"
            "{success issue{id identifier state{name} labels{nodes{id name}}}}}",
            {"id": issue["id"], "input": {"stateId": matching_states[0]["id"], "labelIds": desired_ids}},
        ).get("issueUpdate") or {}
        updated_issue = updated.get("issue") or {}
        if not updated.get("success") or (updated_issue.get("state") or {}).get("name") != state_name:
            raise CoordinatorError(f"Linear did not confirm the integration review transition to {state_name}")
        return {
            "status": "routed",
            "issue": identifier,
            "issue_id": issue.get("id"),
            "state": state_name,
            "labels": list(labels),
        }


def parse_command_spec(spec: Any) -> list[str]:
    if isinstance(spec, str):
        text = spec.strip()
        if not text:
            raise CoordinatorError("validation command must not be empty")
        if text.startswith("["):
            try:
                value = json.loads(text)
            except json.JSONDecodeError as exc:
                raise CoordinatorError("validation command JSON is invalid") from exc
            return parse_command_spec(value)
        argv = shlex.split(text)
    elif isinstance(spec, (list, tuple)):
        argv = [str(item) for item in spec]
    else:
        raise CoordinatorError("validation command must be a string or argv list")
    if not argv or any(not item for item in argv):
        raise CoordinatorError("validation command must be a non-empty argv list")
    return argv


def parse_command_list(value: Any) -> list[ValidationCommand]:
    """Parse a list of command specs.

    Each item may be a shell-like string or an argv list.  The repository
    config's ``validation`` field is a list of argv lists; environment and
    coordinator configs may also use a list of command strings.  A flat list
    whose first item is a bare executable (for example ``["bb", "validate"]``)
    is treated as one argv, while a flat list of full command strings (for
    example ``["bb validate", "bb backstop"]``) is treated as multiple
    commands.
    """
    if isinstance(value, str):
        return [ValidationCommand(parse_command_spec(value))]
    if not isinstance(value, (list, tuple)) or not value:
        raise CoordinatorError("validation commands must be a non-empty list")
    if all(isinstance(item, str) for item in value):
        if any(character.isspace() for character in value[0]):
            return [ValidationCommand(parse_command_spec(item)) for item in value]
        return [ValidationCommand(list(value))]
    return [ValidationCommand(parse_command_spec(item)) for item in value]


def pending_staging_records(env: dict[str, str], repo_name: str) -> list[dict[str, str]]:
    workspaces = Path(env.get(
        "SYMPHONY_WORKSPACES_ROOT", str(Path.home() / ".local/share/symphony/workspaces")
    )).expanduser()
    directory = workspaces / "staging-integrations" / "pending" / repo_name
    if not directory.is_dir() or directory.is_symlink():
        return []
    records: list[dict[str, str]] = []
    seen: set[str] = set()
    for path in sorted(directory.glob("*.json")):
        if path.is_symlink() or not path.is_file():
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        issue = record.get("issue")
        candidate = record.get("candidate_sha")
        if (
            record.get("schema") == "symphony-pending-stage.v1"
            and record.get("repo") == repo_name
            and isinstance(issue, str)
            and ISSUE_ID.fullmatch(issue)
            and HEX40.fullmatch(str(candidate or ""))
            and HEX40.fullmatch(str(record.get("base_sha") or ""))
            and issue not in seen
        ):
            seen.add(issue)
            records.append({"issue": issue, "candidate_sha": str(candidate)})
    return records


def pending_staging_issues(env: dict[str, str], repo_name: str) -> list[str]:
    return [record["issue"] for record in pending_staging_records(env, repo_name)]


def load_validation_commands(args: argparse.Namespace, env: dict[str, str]) -> list[ValidationCommand]:
    cli_commands = getattr(args, "validation_commands", None)
    if cli_commands:
        commands = []
        for spec in cli_commands:
            commands.append(ValidationCommand(parse_command_spec(spec)))
        return commands

    explicit_config = getattr(args, "validation_config", None) or env.get("SYMPHONY_COORDINATOR_CONFIG")
    if explicit_config:
        path = Path(explicit_config).expanduser()
        if path.is_symlink() or not path.is_file():
            raise CoordinatorError(f"validation config is missing or unsafe: {path}")
        try:
            document = read_json(path)
        except (OSError, json.JSONDecodeError) as exc:
            raise CoordinatorError("validation config is unreadable JSON") from exc
        if not isinstance(document, dict):
            raise CoordinatorError("validation config must be a JSON object")
        value = document.get("validation_commands", document.get("validation"))
        if value is None:
            raise CoordinatorError("validation config has no validation_commands")
        return parse_command_list(value)

    env_commands = env.get("SYMPHONY_COORDINATOR_VALIDATION_COMMANDS")
    if env_commands:
        try:
            return parse_command_list(json.loads(env_commands))
        except json.JSONDecodeError as exc:
            raise CoordinatorError("SYMPHONY_COORDINATOR_VALIDATION_COMMANDS is not valid JSON") from exc

    repo_config = getattr(args, "repo_config", None) or env.get("SYMPHONY_REPO_CONFIG")
    config_path = Path(repo_config).expanduser() if repo_config else DEFAULT_REPO_CONFIG
    if repo_config and (config_path.is_symlink() or not config_path.is_file()):
        raise CoordinatorError(f"repository config is missing or unsafe: {config_path}")
    if not config_path.is_file():
        raise CoordinatorError(
            "validation commands are not configured; set --validation-command, "
            "SYMPHONY_COORDINATOR_VALIDATION_COMMANDS, or a repository validation config"
        )
    try:
        document = json.loads(os.path.expandvars(config_path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError) as exc:
        raise CoordinatorError("repository config is unreadable JSON") from exc
    repo_name = (
        getattr(args, "repo_config_name", None)
        or env.get("SYMPHONY_COORDINATOR_REPO_NAME")
        or "prf"
    )
    repo_config_doc = (document.get("repos") or {}).get(repo_name)
    if not isinstance(repo_config_doc, dict):
        raise CoordinatorError(f"repository config has no repo named {repo_name}")
    value = repo_config_doc.get("validation")
    if value is None:
        raise CoordinatorError(f"repository config for {repo_name} has no validation commands")
    return parse_command_list(value)


def resolve_prf_dev_argv(env: dict[str, str]) -> list[str]:
    configured = env.get("PRF_DEV_BIN", "").strip()
    if configured:
        return shlex.split(configured)
    root = env.get("PRF_DEV_ROOT", "").strip()
    if root:
        return [str(Path(root).expanduser() / "bin" / "prf-dev")]
    default = Path(__file__).resolve().parents[3] / "prf-dev" / "bin" / "prf-dev"
    if default.is_file():
        return [str(default)]
    discovered = shutil.which("prf-dev")
    if discovered:
        return [discovered]
    return [str(default)]


def parse_path_list(value: str) -> list[str]:
    """Parse a path-list setting, accepting a JSON list or PATH-style text."""
    text = value.strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            document = json.loads(text)
        except json.JSONDecodeError as exc:
            raise CoordinatorError("validation isolation path list is not valid JSON") from exc
        if not isinstance(document, list) or any(not isinstance(item, str) for item in document):
            raise CoordinatorError("validation isolation path list must contain only strings")
        return [item for item in document if item.strip()]
    return [item for item in text.split(os.pathsep) if item.strip()]


def resolve_validation_isolation(
    args: argparse.Namespace,
    env: dict[str, str],
) -> tuple[list[str], list[str]]:
    """Return signer keys and extra credential paths to hide from validation.

    Explicit coordinator settings are combined with the same routine signer
    and masked-credential variables used by ``symphony-stage-reviewed.py``.
    Integration auth state/response files are masked when they already exist;
    the response may legitimately be created later by the trusted auth helper.
    """
    signer_keys = list(getattr(args, "validation_signer_keys", None) or [])
    configured_keys = env.get("SYMPHONY_COORDINATOR_VALIDATION_SIGNER_KEYS", "")
    if configured_keys.strip():
        signer_keys.extend(parse_path_list(configured_keys))
    for name in VALIDATION_SIGNER_KEY_ENV:
        value = env.get(name, "").strip()
        if value:
            signer_keys.append(value)

    mask_paths = list(getattr(args, "validation_mask_paths", None) or [])
    for name in (
        "SYMPHONY_COORDINATOR_VALIDATION_MASK_PATHS",
        "SYMPHONY_MASKED_CREDENTIAL_PATHS",
    ):
        value = env.get(name, "")
        if value.strip():
            mask_paths.extend(parse_path_list(value))
    for name in VALIDATION_AUTH_MASK_ENV:
        raw = env.get(name, "").strip()
        if not raw:
            continue
        path = Path(raw).expanduser()
        if path.is_file():
            mask_paths.append(str(path))
            if name.endswith("_STATE"):
                lock = path.with_name(path.name + ".lock")
                if lock.is_file():
                    mask_paths.append(str(lock))

    def dedupe(values: list[str]) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for value in values:
            if value not in seen:
                seen.add(value)
                result.append(value)
        return result

    return dedupe(signer_keys), dedupe(mask_paths)


def default_review_root(env: dict[str, str]) -> Path:
    configured = env.get("SYMPHONY_INTEGRATION_REVIEW_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    code_root = Path(env.get("CODE_ROOT", str(Path.home() / "Code"))).expanduser()
    return code_root / ".symphony-integration-reviews"


def resolve_linear_settings(args: argparse.Namespace, env: dict[str, str]) -> LinearSettings:
    labels = getattr(args, "linear_labels", None)
    if not labels:
        configured = env.get("SYMPHONY_COORDINATOR_LINEAR_LABELS", "").strip()
        labels = [item.strip() for item in configured.split(",") if item.strip()] if configured else list(DEFAULT_LABELS)
    return LinearSettings(
        team_id=(
            getattr(args, "linear_team_id", None)
            or env.get("SYMPHONY_COORDINATOR_LINEAR_TEAM_ID")
            or env.get("SYMPHONY_LINEAR_TEAM_ID")
            or env.get("LINEAR_TEAM_ID")
            or None
        ),
        team_key=(
            getattr(args, "linear_team_key", None)
            or env.get("SYMPHONY_COORDINATOR_LINEAR_TEAM_KEY")
            or env.get("SYMPHONY_COORDINATOR_LINEAR_TEAM")
            or env.get("SYMPHONY_LINEAR_TEAM_KEY")
            or env.get("LINEAR_TEAM_KEY")
            or env.get("LINEAR_TEAM")
            or None
        ),
        project_id=getattr(args, "linear_project_id", None) or env.get("SYMPHONY_COORDINATOR_LINEAR_PROJECT_ID")
        or env.get("LINEAR_PROJECT_ID") or None,
        state_name=getattr(args, "linear_state", None)
        or env.get("SYMPHONY_COORDINATOR_LINEAR_STATE") or "In Review",
        labels=tuple(labels),
    )


def read_ledger_events(ledger: Path) -> list[dict[str, Any]]:
    """Read ledger events in append order without assuming an entry envelope."""
    if ledger.is_symlink() or not ledger.is_file():
        raise CoordinatorError(f"disposition ledger is missing or unsafe: {ledger}")
    events: list[dict[str, Any]] = []
    try:
        with ledger.open(encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                row = json.loads(line)
                event = row.get("event") if isinstance(row, dict) and "event" in row else row
                if not isinstance(event, dict):
                    raise CoordinatorError(f"ledger entry {line_number} has no event")
                lane = event.get("lane")
                commit = event.get("commit")
                if not isinstance(lane, str) or not isinstance(commit, str):
                    raise CoordinatorError(f"ledger entry {line_number} has no lane/commit")
                events.append(event)
    except (OSError, json.JSONDecodeError) as exc:
        raise CoordinatorError(f"disposition ledger is unreadable: {exc}") from exc
    return events


def latest_ledger_events(events: Sequence[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for event in events:
        latest[(event["lane"], event["commit"])] = event
    return latest


def derive_candidate_ids(ledger: Path) -> list[str]:
    """Return the deterministic set of candidates with current INCLUDE commits.

    Only the latest event for each (lane, commit) is considered, so an INCLUDE
    followed by HOLD/INTEGRATED/SUPERSEDED is not selected again.
    """
    latest = latest_ledger_events(read_ledger_events(ledger))
    candidate_ids = {
        event.get("candidate_id")
        for event in latest.values()
        if event.get("status") == "INCLUDE"
        and isinstance(event.get("candidate_id"), str)
        and event["candidate_id"].strip()
    }
    return sorted(candidate_ids)


def cycle_identity(
    repo: Path,
    registry: Path,
    candidate_ids: Sequence[str],
    review_issue: str | None,
    *,
    target_ref: str,
    interactive_ref: str,
    symphony_ref: str,
) -> str:
    payload = {
        "repo": str(repo.expanduser().resolve()),
        "registry": str(registry.expanduser().resolve()),
        "candidate_ids": list(candidate_ids),
        "review_issue": review_issue,
        "target_ref": target_ref,
        "interactive_ref": interactive_ref,
        "symphony_ref": symphony_ref,
    }
    return "cycle-" + sha256_bytes(canonical_json(payload))[:20]


class Coordinator:
    def __init__(
        self,
        args: argparse.Namespace,
        *,
        runner: CommandRunner | None = None,
        env: dict[str, str] | None = None,
        clock: Callable[[], int] = lambda: int(time.time()),
        linear_client_factory: Callable[[str], LinearClient] | None = None,
    ):
        self.args = args
        self.env = env if env is not None else os.environ.copy()
        self.clock = clock
        self.runner = runner or SubprocessRunner(clock)
        self.linear_client_factory = linear_client_factory or (lambda token: LinearClient(token))
        self.repo = Path(args.repo).expanduser().resolve()
        self.registry = Path(args.registry).expanduser().resolve()
        self.ledger = Path(args.ledger).expanduser().resolve()
        self.cycle_root = Path(args.cycle_root).expanduser().resolve()
        review_root_arg = getattr(args, "review_root", None)
        self.review_root = (
            Path(review_root_arg).expanduser().resolve()
            if review_root_arg is not None
            else default_review_root(self.env).resolve()
        )
        self.target_ref = getattr(args, "target_ref", "integration")
        self.interactive_ref = getattr(args, "interactive_ref", "agent-c-staging")
        self.symphony_ref = getattr(args, "symphony_ref", "symphony-staging")
        self.review_script = REVIEW_SCRIPT
        self.prf_dev = resolve_prf_dev_argv(self.env)
        self.linear_settings = resolve_linear_settings(args, self.env)
        self.linear_token = self.env.get("LINEAR_API_KEY", "").strip()
        self.cycle_dir: Path | None = None
        self.state_path: Path | None = None

    # ------------------------------------------------------------------ state
    def _now(self) -> int:
        return int(self.clock())

    def _new_state(self, candidate_ids: Sequence[str], cycle_id: str) -> dict[str, Any]:
        now = self._now()
        return {
            "schema": SCHEMA,
            "cycle_id": cycle_id,
            "phase": "initialized",
            "status": "pending",
            "blocked_phase": None,
            "created_at": now,
            "updated_at": now,
            "repo": str(self.repo.resolve()),
            "registry": str(self.registry.resolve()),
            "ledger": str(self.ledger.resolve()),
            "cycle_root": str(self.cycle_root.resolve()),
            "target_ref": self.target_ref,
            "interactive_ref": self.interactive_ref,
            "symphony_ref": self.symphony_ref,
            "candidate_ids": list(candidate_ids),
            "selected_candidate_ids": [],
            "held_candidates": [],
            "would_hold_candidates": [],
            "issues": [],
            "review_issue": getattr(self.args, "review_issue", None),
            "review_issue_source": "explicit" if getattr(self.args, "review_issue", None) else None,
            "reviewer_workspace_root": (
                str(Path(getattr(self.args, "reviewer_workspace_root")).expanduser())
                if getattr(self.args, "reviewer_workspace_root", None) is not None
                else None
            ),
            "reviewer_workspace": (
                str(
                    Path(getattr(self.args, "reviewer_workspace_root")).expanduser()
                    / getattr(self.args, "review_issue")
                )
                if getattr(self.args, "reviewer_workspace_root", None) is not None
                and getattr(self.args, "review_issue", None)
                else None
            ),
            "phases": {},
            "attempts": {},
            "commands": [],
            "blockers": [],
            "history": [],
        }

    def _normalize_state(self, state: dict[str, Any]) -> dict[str, Any]:
        state.setdefault("schema", SCHEMA)
        state.setdefault("phase", "initialized")
        state.setdefault("status", "pending")
        state.setdefault("blocked_phase", None)
        state.setdefault("phases", {})
        state.setdefault("attempts", {})
        state.setdefault("commands", [])
        state.setdefault("blockers", [])
        state.setdefault("history", [])
        state.setdefault("selected_candidate_ids", [])
        state.setdefault("held_candidates", [])
        state.setdefault("would_hold_candidates", [])
        state.setdefault("issues", [])
        state.setdefault("candidate_ids", [])
        state.setdefault("review_issue", getattr(self.args, "review_issue", None))
        state.setdefault(
            "review_issue_source",
            "explicit" if getattr(self.args, "review_issue", None) else None,
        )
        state.setdefault("reviewer_workspace_root", None)
        return state

    def _state_file(self, cycle_id: str) -> Path:
        return self.cycle_root / f"{cycle_id}.json"

    def _artifact_dir(self, cycle_id: str) -> Path:
        return self.cycle_root / cycle_id

    def _load_state(self, cycle_id: str) -> dict[str, Any] | None:
        path = self._state_file(cycle_id)
        if not path.exists():
            return None
        if path.is_symlink() or not path.is_file():
            raise CoordinatorError(f"cycle state is missing or unsafe: {path}")
        try:
            state = read_json(path)
        except (OSError, json.JSONDecodeError) as exc:
            raise CoordinatorError(f"cycle state is unreadable: {path}") from exc
        if not isinstance(state, dict) or state.get("schema") != SCHEMA:
            raise CoordinatorError(f"cycle state has an unsupported schema: {path}")
        state = self._normalize_state(state)
        self.state_path = path
        self.cycle_dir = self._artifact_dir(state.get("cycle_id", cycle_id))
        return state

    def _save(self, state: dict[str, Any]) -> None:
        if self.state_path is None:
            cycle_id = state["cycle_id"]
            self.state_path = self._state_file(cycle_id)
            self.cycle_dir = self._artifact_dir(cycle_id)
        state["updated_at"] = self._now()
        atomic_write_json(self.state_path, state)

    def _find_existing_state(
        self,
        *,
        derived_ids: Sequence[str],
        explicit_ids: Sequence[str] | None,
        review_issue: str | None,
    ) -> dict[str, Any] | None:
        if explicit_ids is not None:
            cycle_id = cycle_identity(
                self.repo,
                self.registry,
                explicit_ids,
                review_issue,
                target_ref=self.target_ref,
                interactive_ref=self.interactive_ref,
                symphony_ref=self.symphony_ref,
            )
            return self._load_state(cycle_id)
        if derived_ids:
            cycle_id = cycle_identity(
                self.repo,
                self.registry,
                derived_ids,
                review_issue,
                target_ref=self.target_ref,
                interactive_ref=self.interactive_ref,
                symphony_ref=self.symphony_ref,
            )
            found = self._load_state(cycle_id)
            if found is not None:
                return found
        if not self.cycle_root.is_dir():
            return None
        matches = []
        for path in sorted(self.cycle_root.glob("*.json")):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                state = read_json(path)
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(state, dict) or state.get("schema") != SCHEMA:
                continue
            if state.get("repo") != str(self.repo.resolve()):
                continue
            if state.get("registry") != str(self.registry.resolve()):
                continue
            if review_issue is not None and state.get("review_issue") != review_issue:
                continue
            matches.append(state)
        if not matches:
            return None

        def updated_key(item: dict[str, Any]) -> int:
            try:
                return int(item.get("updated_at", 0))
            except (TypeError, ValueError):
                return 0

        requested = set(explicit_ids if explicit_ids is not None else derived_ids)
        matching = [
            state for state in matches
            if set(state.get("candidate_ids") or []) == requested
        ]
        if matching:
            active = [state for state in matching if state.get("phase") != "recorded"]
            chosen = max(active or matching, key=updated_key)
            if chosen.get("phase") == "recorded" and derived_ids:
                return None
            self.state_path = self._state_file(chosen["cycle_id"])
            self.cycle_dir = self._artifact_dir(chosen["cycle_id"])
            return self._normalize_state(chosen)

        # A previous blocked/dry-run cycle may be superseded by a new candidate
        # set, but a cycle that already consumed authorization, routed review,
        # or moved promotion evidence must finish before another one starts.
        protected_phases = {"authorized", "routed", "awaiting-promotion", "verified"}
        protected = [
            state for state in matches
            if state.get("phase") in protected_phases
            or state.get("status") == "in_progress"
        ]
        if not protected:
            return None
        chosen = max(protected, key=updated_key)
        self.state_path = self._state_file(chosen["cycle_id"])
        self.cycle_dir = self._artifact_dir(chosen["cycle_id"])
        return self._normalize_state(chosen)

    def _load_or_create_state(self) -> dict[str, Any] | None:
        explicit = getattr(self.args, "candidate_ids", None)
        explicit_ids = list(explicit) if explicit else None
        derived_ids: list[str] = []
        if explicit_ids is None:
            derived_ids = derive_candidate_ids(self.ledger)
        existing = self._find_existing_state(
            derived_ids=derived_ids,
            explicit_ids=explicit_ids,
            review_issue=getattr(self.args, "review_issue", None),
        )
        if existing is not None:
            return existing
        candidate_ids = explicit_ids if explicit_ids is not None else derived_ids
        if not candidate_ids:
            raise CoordinatorError(
                "no candidate IDs were supplied and the ledger has no current INCLUDE candidate"
            )
        cycle_id = cycle_identity(
            self.repo,
            self.registry,
            candidate_ids,
            getattr(self.args, "review_issue", None),
            target_ref=self.target_ref,
            interactive_ref=self.interactive_ref,
            symphony_ref=self.symphony_ref,
        )
        state = self._new_state(candidate_ids, cycle_id)
        self.state_path = self._state_file(cycle_id)
        self.cycle_dir = self._artifact_dir(cycle_id)
        self._save(state)
        return state

    # --------------------------------------------------------------- commands
    def _record_command(self, state: dict[str, Any], phase: str, result: CommandResult) -> None:
        entry = result.as_dict()
        entry["phase"] = phase
        state["commands"].append(entry)
        state["updated_at"] = self._now()

    def _run(
        self,
        state: dict[str, Any],
        phase: str,
        argv: Sequence[str],
        *,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        timeout: int | None = None,
    ) -> CommandResult:
        kwargs: dict[str, Any] = {}
        if cwd is not None:
            kwargs["cwd"] = cwd
        if env is not None:
            kwargs["env"] = env
        if timeout is not None:
            kwargs["timeout"] = timeout
        result = self.runner.run(argv, **kwargs)
        self._record_command(state, phase, result)
        self._save(state)
        return result

    @staticmethod
    def _result_detail(result: CommandResult) -> str:
        detail = result.stderr.strip() or result.stdout.strip()
        if len(detail) > 2000:
            detail = detail[-2000:]
        return detail or f"exit status {result.returncode}"

    @staticmethod
    def _parse_json_result(result: CommandResult, label: str) -> dict[str, Any]:
        if result.returncode not in (0, 1):
            detail = result.stderr.strip() or result.stdout.strip() or "no output"
            raise CoordinatorError(f"{label} failed (exit {result.returncode}): {detail[-1000:]}")
        text = result.stdout.strip()
        if not text:
            detail = result.stderr.strip()
            suffix = f": {detail[-1000:]}" if detail else ""
            raise CoordinatorError(f"{label} produced no JSON output (exit {result.returncode}){suffix}")
        try:
            document = json.loads(text)
        except json.JSONDecodeError:
            start = text.find("{")
            end = text.rfind("}")
            if start < 0 or end <= start:
                raise CoordinatorError(f"{label} produced malformed JSON (exit {result.returncode})")
            try:
                document = json.loads(text[start : end + 1])
            except json.JSONDecodeError as exc:
                raise CoordinatorError(f"{label} produced malformed JSON (exit {result.returncode})") from exc
        if not isinstance(document, dict):
            raise CoordinatorError(f"{label} JSON output is not an object")
        return document

    # ---------------------------------------------------------------- phases
    def _phase_status(self, state: dict[str, Any], name: str) -> str | None:
        entry = (state.get("phases") or {}).get(name)
        if isinstance(entry, dict):
            return entry.get("status")
        return None

    def _phase_complete(self, state: dict[str, Any], name: str) -> bool:
        status = self._phase_status(state, name)
        if status is not None:
            return status == "complete"
        # Compatibility with a hand-recovered state file that only records the
        # high-level phase.  Artifact checks below still guard the filesystem.
        rank = PHASE_RANK.get(state.get("phase", "initialized"), 0)
        required = PHASE_RANK[COMPLETED_PHASE[name]]
        return rank >= required

    def _begin_phase(self, state: dict[str, Any], name: str) -> dict[str, Any]:
        now = self._now()
        attempts = int(state.get("attempts", {}).get(name, 0)) + 1
        state.setdefault("attempts", {})[name] = attempts
        entry = state.setdefault("phases", {}).setdefault(name, {})
        entry["status"] = "in_progress"
        entry["attempts"] = attempts
        entry["started_at"] = now
        entry.pop("blocked_at", None)
        state["phase"] = COMPLETED_PHASE[name]
        state["status"] = "in_progress"
        state["blocked_phase"] = None
        self._save(state)
        return entry

    def _complete_phase(self, state: dict[str, Any], name: str, **fields: Any) -> None:
        now = self._now()
        entry = state.setdefault("phases", {}).setdefault(name, {})
        entry["status"] = "complete"
        entry["completed_at"] = now
        entry.update(fields)
        state["phase"] = COMPLETED_PHASE[name]
        state["status"] = "ok"
        state["blocked_phase"] = None
        state["blockers"] = []
        state["history"].append({"phase": name, "status": "complete", "at": now})
        self._save(state)

    def _repair_task_path(self, state: dict[str, Any]) -> Path:
        return self._artifact_dir(state["cycle_id"]) / "repair-task.json"

    @staticmethod
    def _repair_classification(phase: str) -> str:
        return {
            "validate": "qualification-failure",
            "assemble": "textual-conflict",
            "review": "review-findings",
            "plan": "dependency-or-disposition",
            "promotion": "promotion-blocker",
        }.get(phase, "integration-blocker")

    def _record_repair_task(
        self, state: dict[str, Any], phase: str, blockers: Sequence[str]
    ) -> None:
        """Persist a bounded repair handoff and optionally dispatch it."""
        task = {
            "schema": REPAIR_SCHEMA,
            "cycle_id": state["cycle_id"],
            "classification": self._repair_classification(phase),
            "phase": phase,
            "issues": list(state.get("issues") or []),
            "candidate_ids": list(state.get("selected_candidate_ids") or []),
            "review_issue": state.get("review_issue"),
            "assembly_record": state.get("assembly_record"),
            "staging_record": state.get("staging_record"),
            "review_manifest": state.get("review_manifest"),
            "findings": [str(item) for item in blockers],
            "attempt": int(state.get("repair_attempt", 0)) + 1,
            "max_attempts": 2,
            "created_at": self._now(),
            "claim_boundary": (
                "repair the exact finding with a new candidate; independent review and "
                "requalification are required; never modify qualification policy or self-approve"
            ),
        }
        if task["attempt"] > task["max_attempts"]:
            return
        path = self._repair_task_path(state)
        atomic_write_json(path, task)
        state["repair_task"] = str(path)
        state["repair_attempt"] = task["attempt"]
        command = getattr(self.args, "repair_command", None) or self.env.get(
            "SYMPHONY_COORDINATOR_REPAIR_COMMAND", ""
        ).strip()
        dispatch_key = f"{phase}:{task['attempt']}"
        if not command or not getattr(self.args, "apply", False):
            return
        if state.get("repair_dispatched_key") == dispatch_key:
            return
        result = self._run(
            state,
            "repair",
            [*shlex.split(command), str(path)],
            cwd=self.repo,
            env=self._configured_child_env(),
        )
        if result.returncode != 0:
            state.setdefault("history", []).append(
                {
                    "phase": "repair",
                    "status": "dispatch-failed",
                    "at": self._now(),
                    "detail": self._result_detail(result),
                }
            )
            self._save(state)
            return
        state["repair_dispatched_key"] = dispatch_key
        state["repair_dispatched_at"] = self._now()
        state.setdefault("history", []).append(
            {"phase": "repair", "status": "dispatched", "at": self._now()}
        )
        self._save(state)

    def _block(self, state: dict[str, Any], name: str, blockers: Sequence[str]) -> dict[str, Any]:
        now = self._now()
        entry = state.setdefault("phases", {}).setdefault(name, {})
        entry["status"] = "blocked"
        entry["blocked_at"] = now
        state["phase"] = "blocked"
        state["status"] = "blocked"
        state["blocked_phase"] = name
        state["blockers"] = [str(item) for item in blockers if str(item)]
        state["history"].append(
            {"phase": name, "status": "blocked", "at": now, "blockers": list(state["blockers"])}
        )
        self._save(state)
        try:
            self._record_repair_task(state, name, state["blockers"])
        except Exception as exc:
            state["history"].append(
                {"phase": "repair", "status": "task-error", "detail": str(exc), "at": self._now()}
            )
            self._save(state)
        return state

    def _step(self, state: dict[str, Any], name: str, action: Callable[[], None]) -> bool:
        try:
            action()
        except BlockedPhase as exc:
            self._block(state, name, exc.blockers)
            return False
        except CoordinatorError as exc:
            self._block(state, name, [str(exc)])
            return False
        except Exception as exc:  # fail closed with evidence, never silently continue
            self._block(state, name, [f"{type(exc).__name__}: {exc}"])
            return False
        # The action completed without raising.  Do not use the state's
        # previous status as the result: a resumed cycle may still carry the
        # ``blocked`` marker from the attempt that is now being retried.
        return True

    def _staging_advance_enabled(self) -> bool:
        return bool(
            getattr(self.args, "advance_staging", False)
            or self.env.get("SYMPHONY_COORDINATOR_ADVANCE_STAGING", "").lower()
            in {"1", "true", "yes"}
        )

    def _staging_repo_name(self) -> str:
        return (
            getattr(self.args, "stage_repo_name", None)
            or self.env.get("SYMPHONY_COORDINATOR_STAGE_REPO")
            or "prf"
        )

    def _staging_state_path(self, repo_name: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", repo_name).strip("-") or "repo"
        return self.cycle_root / f"staging-advance-{safe}.json"

    def _load_staging_advance_state(self, repo_name: str) -> dict[str, Any]:
        path = self._staging_state_path(repo_name)
        if not path.exists():
            now = self._now()
            return {
                "schema": STAGING_ADVANCE_SCHEMA,
                "cycle_id": path.stem,
                "repo": repo_name,
                "phase": "staging",
                "status": "ready",
                "commands": [],
                "history": [],
                "created_at": now,
                "updated_at": now,
            }
        if path.is_symlink() or not path.is_file():
            raise CoordinatorError(f"staging-advance state is missing or unsafe: {path}")
        try:
            state = read_json(path)
        except (OSError, json.JSONDecodeError) as exc:
            raise CoordinatorError(f"staging-advance state is unreadable: {path}") from exc
        if not isinstance(state, dict) or state.get("schema") != STAGING_ADVANCE_SCHEMA:
            raise CoordinatorError(f"staging-advance state has an unsupported schema: {path}")
        state.setdefault("commands", [])
        state.setdefault("history", [])
        return state

    def _advance_staging_before_discovery(self) -> dict[str, Any] | None:
        """Advance reviewed pending staging work before candidate discovery.

        This must run before ``_load_or_create_state``: on a fresh host the
        first pending candidate is also the first registry/ledger entry, so
        requiring a cycle state first would deadlock the autonomous path.
        """
        if not self._staging_advance_enabled():
            return None
        repo_name = self._staging_repo_name()
        records = pending_staging_records(self.env, repo_name)
        if not records:
            return None
        issues = [record["issue"] for record in records]
        signature = sha256_bytes(canonical_json(records))
        try:
            state = self._load_staging_advance_state(repo_name)
            previous = state.get("staging_advance") or {}
            if previous.get("signature") == signature:
                if previous.get("returncode") == 0:
                    return previous
                try:
                    last_attempt = int(state.get("updated_at", 0))
                except (TypeError, ValueError):
                    last_attempt = 0
                if self._now() - last_attempt < STAGING_RETRY_SECONDS:
                    return previous
            state.pop("staging_advance", None)
            state_path = self._staging_state_path(repo_name)
            saved_path, saved_dir = self.state_path, self.cycle_dir
            self.state_path = state_path
            self.cycle_dir = self.cycle_root / f"{state_path.stem}-artifacts"
            try:
                self._advance_staging(state, repo_name=repo_name, issues=issues)
                advance = state.get("staging_advance")
                if isinstance(advance, dict):
                    advance["signature"] = signature
                    state["staging_advance"] = advance
                self._save(state)
            finally:
                self.state_path, self.cycle_dir = saved_path, saved_dir
            return state.get("staging_advance")
        except Exception as exc:
            # Staging advancement is an optimization for already-admitted
            # candidates and must never make the coordinator unavailable.
            return {
                "repo": repo_name,
                "issues": issues,
                "returncode": 1,
                "error": f"{type(exc).__name__}: {exc}",
            }

    def _advance_staging(
        self,
        state: dict[str, Any],
        *,
        repo_name: str | None = None,
        issues: Sequence[str] | None = None,
    ) -> None:
        """Optionally advance the existing pending staging queue first."""
        if not self._staging_advance_enabled():
            return
        repo_name = repo_name or self._staging_repo_name()
        issues = list(issues) if issues is not None else pending_staging_issues(self.env, repo_name)
        if not issues:
            return
        result = self._run(
            state,
            "staging",
            [sys.executable, str(STAGE_SCRIPT), "--qualify-pending", repo_name, *issues],
            cwd=self.repo,
            env=self._configured_child_env(),
            timeout=3600,
        )
        attempts = [{"issues": list(issues), "returncode": result.returncode}]
        final_result = result
        if result.returncode != 0 and len(issues) > 1:
            # A batch is an optimization, not a shared fate.  If one candidate
            # invalidates the combined qualification, retry each issue alone
            # so eligible unrelated candidates can still advance.
            singles = []
            failed_result = None
            for issue in issues:
                single = self._run(
                    state,
                    "staging",
                    [sys.executable, str(STAGE_SCRIPT), "--qualify-pending", repo_name, issue],
                    cwd=self.repo,
                    env=self._configured_child_env(),
                    timeout=3600,
                )
                singles.append({"issues": [issue], "returncode": single.returncode})
                if single.returncode != 0 and failed_result is None:
                    failed_result = single
            attempts.extend(singles)
            failures = [attempt for attempt in singles if attempt["returncode"] != 0]
            returncode = 1 if failures else 0
            if failures:
                final_result = failed_result or result
        else:
            returncode = result.returncode
        state["staging_advance"] = {
            "repo": repo_name,
            "issues": issues,
            "returncode": returncode,
            "batch_returncode": result.returncode,
            "attempts": attempts,
        }
        self._save(state)
        if returncode != 0:
            # A staging failure must not prevent already-admitted unrelated
            # candidates from progressing.  The plan below will still enforce
            # exact admission/disposition evidence for anything it selects.
            state.setdefault("history", []).append(
                {
                    "phase": "staging",
                    "status": "blocked",
                    "at": self._now(),
                    "detail": self._result_detail(final_result),
                }
            )
            self._save(state)

    def _ensure_plan(self, state: dict[str, Any]) -> None:
        if self._phase_complete(state, "plan"):
            return
        self._begin_phase(state, "plan")
        state["would_hold_candidates"] = []
        candidate_ids = list(state.get("candidate_ids") or [])
        if not candidate_ids:
            raise BlockedPhase(["no candidate IDs are available for planning"])
        held_ids = self._held_candidate_ids(state)
        remaining = [item for item in candidate_ids if item not in held_ids]
        if not remaining:
            raise BlockedPhase(["every candidate is held by AA-01 isolation"])
        while True:
            selected = self._run_candidate_plan(state, remaining)
            pulled_back = sorted(set(selected) & held_ids)
            if pulled_back:
                # A dependent candidate must not silently re-import a held one.
                raise BlockedPhase(
                    ["candidate dependency closure pulled held candidate(s) back into the cycle: "
                     + ", ".join(pulled_back)]
                )
            cycle_plan, cycle_result = self._run_cycle_plan(state, selected)
            blockers = [
                str(item) for item in (cycle_plan.get("blockers") or []) if str(item)
            ]
            if cycle_plan.get("status") == "ready-for-assembly":
                if cycle_result.returncode != 0:
                    raise BlockedPhase(
                        [f"candidate cycle-plan returned success JSON with exit {cycle_result.returncode}: "
                         f"{self._result_detail(cycle_result)}"]
                    )
                break
            if not blockers:
                blockers = ["candidate cycle-plan is blocked"]
            mapping = self._map_cycle_plan_blockers(state, cycle_plan)
            if not getattr(self.args, "apply", False):
                if mapping.get("ok"):
                    state["would_hold_candidates"] = self._would_hold_records(state, mapping)
                    self._save(state)
                    raise BlockedPhase(
                        ["candidate cycle-plan blocked; dry-run would hold candidate(s) "
                         + ", ".join(sorted(mapping["candidates"]))
                         + "; rerun with --apply to isolate them",
                         *[f"candidate cycle-plan blocked: {item}" for item in blockers]]
                    )
                raise BlockedPhase([f"candidate cycle-plan blocked: {item}" for item in blockers])
            if not mapping.get("ok"):
                raise BlockedPhase(
                    ["candidate cycle-plan blockers are not candidate-specific; "
                     f"refusing HOLD and failing closed: {mapping.get('reason')}",
                     *[f"candidate cycle-plan blocked: {item}" for item in blockers]]
                )
            new_candidates = set(mapping["candidates"]) - held_ids
            if not new_candidates:
                raise BlockedPhase(
                    ["candidate cycle-plan remains blocked by already-held candidate(s) "
                     + ", ".join(sorted(mapping["candidates"]))
                     + "; refusing to repeat HOLD",
                     *[f"candidate cycle-plan blocked: {item}" for item in blockers]]
                )
            self._hold_candidates(state, mapping)
            held_ids = self._held_candidate_ids(state)
            remaining = [item for item in candidate_ids if item not in held_ids]
            if not remaining:
                raise BlockedPhase(
                    ["candidate cycle-plan isolation held every candidate: "
                     + ", ".join(sorted(held_ids))]
                )
        planned_selection = cycle_plan.get("selected_candidate_ids")
        if isinstance(planned_selection, list) and planned_selection:
            if set(planned_selection) != set(selected):
                raise BlockedPhase(["candidate cycle-plan selected a different dependency closure"])
            state["selected_candidate_ids"] = list(planned_selection)
        snapshots = cycle_plan.get("snapshots") or {}
        integration = snapshots.get("integration") or {}
        if not HEX40.fullmatch(str(integration.get("commit", ""))) or not HEX40.fullmatch(
            str(integration.get("tree", ""))
        ):
            raise BlockedPhase(["candidate cycle-plan has no exact integration target snapshot"])
        state["target"] = integration
        self._complete_phase(
            state,
            "plan",
            selected_candidate_ids=list(state["selected_candidate_ids"]),
            issues=list(state["issues"]),
            plan_sha256=sha256_bytes(canonical_json(cycle_plan)),
        )

    def _run_candidate_plan(
        self, state: dict[str, Any], candidate_ids: Sequence[str]
    ) -> list[str]:
        plan_result = self._run(
            state,
            "plan",
            [*self.prf_dev, "candidate", "plan", "--registry", str(self.registry),
             "--candidate-ids", *candidate_ids],
            cwd=self.repo,
        )
        plan = self._parse_json_result(plan_result, "candidate plan")
        state["plan"] = plan
        if plan.get("schema") != PLAN_SCHEMA:
            raise BlockedPhase(["candidate plan returned an unsupported schema"])
        if plan.get("status") != "dependency-closed":
            blockers = plan.get("blockers") or ["candidate plan is blocked"]
            raise BlockedPhase([f"candidate plan blocked: {item}" for item in blockers])
        if plan_result.returncode != 0:
            raise BlockedPhase(
                [f"candidate plan returned success JSON with exit {plan_result.returncode}: "
                 f"{self._result_detail(plan_result)}"]
            )
        selected = plan.get("selected_candidate_ids")
        if not isinstance(selected, list) or not selected:
            selected = [row.get("candidate_id") for row in plan.get("candidates", []) if row.get("candidate_id")]
        if not selected or any(
            not isinstance(item, str) or not item.strip() or item.startswith("-")
            for item in selected
        ):
            raise BlockedPhase(["candidate plan did not return a valid dependency-closed selection"])
        state["selected_candidate_ids"] = list(selected)
        state["issues"] = self._issues_from_plan(plan, selected)
        self._save(state)
        return list(selected)

    def _run_cycle_plan(
        self, state: dict[str, Any], selected: Sequence[str]
    ) -> tuple[dict[str, Any], CommandResult]:
        cycle_result = self._run(
            state,
            "plan",
            [*self.prf_dev, "candidate", "cycle-plan", "--repo", str(self.repo),
             "--registry", str(self.registry), "--ledger", str(self.ledger),
             "--candidate-ids", *selected, "--integration-ref", self.target_ref,
             "--interactive-ref", self.interactive_ref, "--symphony-ref", self.symphony_ref],
            cwd=self.repo,
        )
        cycle_plan = self._parse_json_result(cycle_result, "candidate cycle-plan")
        state["cycle_plan"] = cycle_plan
        if cycle_plan.get("schema") != CYCLE_PLAN_SCHEMA:
            raise BlockedPhase(["candidate cycle-plan returned an unsupported schema"])
        return cycle_plan, cycle_result

    # ------------------------------------------------------- AA-01 isolation
    @staticmethod
    def _held_candidate_record(
        state: dict[str, Any], candidate_id: str
    ) -> dict[str, Any] | None:
        for record in state.get("held_candidates") or []:
            if isinstance(record, dict) and record.get("candidate_id") == candidate_id:
                return record
        return None

    @classmethod
    def _held_candidate_ids(cls, state: dict[str, Any]) -> set[str]:
        return {
            record.get("candidate_id")
            for record in state.get("held_candidates") or []
            if isinstance(record, dict) and isinstance(record.get("candidate_id"), str)
        }

    def _map_cycle_plan_blockers(
        self, state: dict[str, Any], cycle_plan: dict[str, Any]
    ) -> dict[str, Any]:
        """Map every cycle-plan blocker to the candidate(s) that must be isolated.

        Candidate IDs are authoritative when present. Otherwise a blocker is
        mapped through a 40-hex commit ID to the candidate on the latest ledger
        event for that commit. Any blocker that cannot be mapped uniquely fails
        closed: the caller must not mutate the ledger.
        """
        blockers = [
            str(item) for item in (cycle_plan.get("blockers") or []) if str(item)
        ]
        if not blockers:
            return {"ok": False, "reason": "cycle-plan returned no blockers"}
        try:
            latest = latest_ledger_events(read_ledger_events(self.ledger))
        except CoordinatorError as exc:
            return {"ok": False, "reason": str(exc)}
        known_candidates = {
            item for item in (state.get("candidate_ids") or []) if isinstance(item, str)
        }
        known_candidates.update(
            item for item in (state.get("selected_candidate_ids") or []) if isinstance(item, str)
        )
        for source in (state.get("plan") or {}, cycle_plan):
            for row in source.get("candidates") or []:
                if isinstance(row, dict) and isinstance(row.get("candidate_id"), str):
                    known_candidates.add(row["candidate_id"])
            for candidate_id in source.get("selected_candidate_ids") or []:
                if isinstance(candidate_id, str):
                    known_candidates.add(candidate_id)
        commit_candidates: dict[str, set[str]] = {}
        for (_lane, commit), event in latest.items():
            candidate_id = event.get("candidate_id")
            if isinstance(candidate_id, str) and HEX64.fullmatch(candidate_id):
                known_candidates.add(candidate_id)
                commit_candidates.setdefault(commit, set()).add(candidate_id)
        by_candidate: dict[str, list[str]] = {}
        unmapped: list[str] = []
        for blocker in blockers:
            commits = BLOCKER_HEX40.findall(blocker)
            candidate_tokens = BLOCKER_HEX64.findall(blocker)
            mapped = {token for token in candidate_tokens if token in known_candidates}
            if not commits:
                # A 64-hex token in a commit-free blocker is a candidate ID;
                # patch digests are only meaningful alongside commit IDs.
                mapped.update(candidate_tokens)
            if not mapped:
                for commit in commits:
                    owners = commit_candidates.get(commit)
                    if not owners or len(owners) != 1:
                        mapped = set()
                        break
                    mapped.update(owners)
            if not mapped:
                unmapped.append(blocker)
                continue
            for candidate_id in mapped:
                by_candidate.setdefault(candidate_id, []).append(blocker)
        if unmapped:
            return {
                "ok": False,
                "reason": "unmapped blocker(s): " + " | ".join(unmapped),
                "unmapped": unmapped,
            }
        return {
            "ok": True,
            "candidates": set(by_candidate),
            "by_candidate": by_candidate,
        }

    @staticmethod
    def _current_include_rows(
        latest: dict[tuple[str, str], dict[str, Any]], candidate_id: str
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for (lane, commit), event in sorted(latest.items()):
            if event.get("status") != "INCLUDE" or event.get("candidate_id") != candidate_id:
                continue
            issue_refs = [
                item for item in (event.get("issue_refs") or [])
                if isinstance(item, str) and item.strip()
            ]
            rows.append({"lane": lane, "commit": commit, "issue_refs": issue_refs})
        return rows

    @staticmethod
    def _candidate_issue_refs(
        state: dict[str, Any], candidate_id: str, rows: Sequence[dict[str, Any]]
    ) -> list[str]:
        issues: list[str] = []

        def add(values: Any) -> None:
            for value in values or []:
                if isinstance(value, str) and value.strip() and value not in issues:
                    issues.append(value)

        for row in rows:
            add(row.get("issue_refs"))
        if issues:
            return issues
        for row in (state.get("plan") or {}).get("candidates") or []:
            if isinstance(row, dict) and row.get("candidate_id") == candidate_id:
                candidate = row.get("candidate") or {}
                add(candidate.get("issue_refs") or row.get("issue_refs"))
        return issues

    @staticmethod
    def _hold_reason(candidate_id: str, blockers: Sequence[str]) -> str:
        detail = "; ".join(str(item) for item in blockers if str(item))
        if len(detail) > 1200:
            detail = detail[:1197] + "..."
        return (
            f"AA-01 candidate isolation: candidate {candidate_id} was excluded "
            f"from the integration cycle: {detail}"
        )

    def _candidate_hold_record(
        self,
        state: dict[str, Any],
        candidate_id: str,
        blockers: Sequence[str],
        latest: dict[tuple[str, str], dict[str, Any]],
        *,
        timestamp_key: str,
    ) -> dict[str, Any]:
        rows = self._current_include_rows(latest, candidate_id)
        return {
            "candidate_id": candidate_id,
            "reason": self._hold_reason(candidate_id, blockers),
            "blockers": list(blockers),
            "commits": rows,
            "issue_refs": self._candidate_issue_refs(state, candidate_id, rows),
            timestamp_key: self._now(),
        }

    def _would_hold_records(
        self, state: dict[str, Any], mapping: dict[str, Any]
    ) -> list[dict[str, Any]]:
        latest = latest_ledger_events(read_ledger_events(self.ledger))
        return [
            self._candidate_hold_record(
                state,
                candidate_id,
                mapping["by_candidate"][candidate_id],
                latest,
                timestamp_key="would_hold_at",
            )
            for candidate_id in sorted(mapping["candidates"])
        ]

    def _hold_candidates(self, state: dict[str, Any], mapping: dict[str, Any]) -> None:
        latest = latest_ledger_events(read_ledger_events(self.ledger))
        for candidate_id in sorted(set(mapping["candidates"])):
            if self._held_candidate_record(state, candidate_id) is not None:
                continue
            record = self._candidate_hold_record(
                state,
                candidate_id,
                mapping["by_candidate"][candidate_id],
                latest,
                timestamp_key="held_at",
            )
            for row in record["commits"]:
                # A prf-dev HOLD event requires candidate_id to be null, so the
                # candidate identity is preserved in the reason and cycle state.
                result = self._run(
                    state,
                    "plan",
                    [*self.prf_dev, "candidate", "disposition", "record",
                     "--repo", str(self.repo), "--ledger", str(self.ledger),
                     "--lane", row["lane"], "--commit", row["commit"],
                     "--status", "HOLD",
                     "--issue-refs", *record["issue_refs"],
                     "--reason", record["reason"],
                     "--integration-ref", self.target_ref],
                    cwd=self.repo,
                )
                if result.returncode != 0:
                    raise BlockedPhase(
                        [f"failed to record HOLD for candidate {candidate_id} "
                         f"({row['lane']},{row['commit']}): {self._result_detail(result)}"]
                    )
            state.setdefault("held_candidates", []).append(record)
            self._save(state)

    def _issues_from_plan(self, plan: dict[str, Any], selected: Sequence[str]) -> list[str]:
        issues: list[str] = []
        for row in plan.get("candidates", []):
            if not isinstance(row, dict):
                continue
            if row.get("candidate_id") not in set(selected):
                continue
            candidate = row.get("candidate") or {}
            for issue in candidate.get("issue_refs", []) or row.get("issue_refs", []) or []:
                if isinstance(issue, str) and ISSUE_ID.fullmatch(issue) and issue not in issues:
                    issues.append(issue)
        if issues:
            return issues
        # Fallback for a minimal registry: use the ledger's INCLUDE issue refs.
        try:
            if self.ledger.is_file() and not self.ledger.is_symlink():
                with self.ledger.open(encoding="utf-8") as stream:
                    for line in stream:
                        if not line.strip():
                            continue
                        row = json.loads(line)
                        event = row.get("event") if isinstance(row, dict) and "event" in row else row
                        if not isinstance(event, dict) or event.get("candidate_id") not in set(selected):
                            continue
                        if event.get("status") != "INCLUDE":
                            continue
                        for issue in event.get("issue_refs", []) or []:
                            if isinstance(issue, str) and ISSUE_ID.fullmatch(issue) and issue not in issues:
                                issues.append(issue)
        except (OSError, json.JSONDecodeError):
            return []
        return issues

    def _assembly_path(self, state: dict[str, Any]) -> Path:
        return Path(state.get("assembly_record") or (self._artifact_dir(state["cycle_id"]) / "assembly.json"))

    def _staging_path(self, state: dict[str, Any]) -> Path:
        return Path(
            state.get("staging_record")
            or (self._artifact_dir(state["cycle_id"]) / "staging-admission.json")
        )

    def _epoch_path(self, state: dict[str, Any]) -> Path:
        return Path(state.get("epoch_record") or (self._artifact_dir(state["cycle_id"]) / "integration-epoch.json"))

    def _load_assembly(self, state: dict[str, Any]) -> dict[str, Any]:
        path = self._assembly_path(state)
        if path.is_symlink() or not path.is_file():
            raise BlockedPhase([f"assembly record is missing or unsafe: {path}"])
        try:
            assembly = read_json(path)
        except (OSError, json.JSONDecodeError) as exc:
            raise BlockedPhase([f"assembly record is unreadable: {path}"]) from exc
        if (
            not isinstance(assembly, dict)
            or assembly.get("schema") != ASSEMBLY_SCHEMA
            or assembly.get("status") != "assembled"
            or assembly.get("conflicted") is not False
        ):
            raise BlockedPhase(["assembly record is not a conflict-free assembled candidate"])
        state["assembly_record"] = str(path)
        return assembly

    def _ensure_assemble(self, state: dict[str, Any]) -> None:
        if self._phase_complete(state, "assemble"):
            path = self._assembly_path(state)
            if path.is_file() and not path.is_symlink():
                assembly = self._load_assembly(state)
                if not state.get("cycle_plan"):
                    state["cycle_plan"] = assembly.get("plan") or {}
                    self._save(state)
                return
            if path.is_symlink():
                raise BlockedPhase(["assembly record path must not be a symlink"])
            # The state claims completion but the evidence is gone.  Rebuild it
            # through prf-dev's resumable assembly contract below.
        self._begin_phase(state, "assemble")
        output = self._assembly_path(state)
        workspace = self._artifact_dir(state["cycle_id"]) / "assembly-workspace"
        if output.is_file() and not output.is_symlink():
            try:
                existing = read_json(output)
            except (OSError, json.JSONDecodeError) as exc:
                raise BlockedPhase(["existing assembly record is unreadable; preserve it"]) from exc
            if existing.get("status") == "assembled" and existing.get("conflicted") is False:
                self._validate_assembly_binding(state, existing)
                state["assembly_record"] = str(output)
                self._complete_phase(state, "assemble", assembly_record=str(output))
                return
            if existing.get("status") == "blocked-conflicts":
                raise BlockedPhase(["assembly is blocked by unresolved conflicts; preserve the workspace"])
            if existing.get("status") != "preparing":
                raise BlockedPhase(["existing assembly record is not resumable; preserve it and start a new cycle"])
        elif output.is_symlink():
            raise BlockedPhase(["assembly record path must not be a symlink"])
        selected = list(state.get("selected_candidate_ids") or [])
        if not selected:
            raise BlockedPhase(["dependency-closed candidate selection is missing"])
        result = self._run(
            state,
            "assemble",
            [*self.prf_dev, "candidate", "cycle-assemble", "--repo", str(self.repo),
             "--registry", str(self.registry), "--ledger", str(self.ledger),
             "--candidate-ids", *selected, "--workspace", str(workspace),
             "--output", str(output), "--integration-ref", self.target_ref,
             "--interactive-ref", self.interactive_ref, "--symphony-ref", self.symphony_ref],
            cwd=self.repo,
        )
        assembly = self._parse_json_result(result, "candidate cycle-assemble")
        state["assembly"] = assembly
        if assembly.get("schema") != ASSEMBLY_SCHEMA:
            raise BlockedPhase(["cycle-assemble did not return an assembly record"])
        if assembly.get("status") != "assembled" or assembly.get("conflicted") is not False:
            blockers = assembly.get("blockers") or ["cycle assembly is blocked or conflicted"]
            raise BlockedPhase([f"cycle-assemble blocked: {item}" for item in blockers])
        if result.returncode != 0:
            raise BlockedPhase(
                [f"cycle-assemble returned success JSON with exit {result.returncode}: "
                 f"{self._result_detail(result)}"]
            )
        self._validate_assembly_binding(state, assembly)
        if not output.is_file() or output.is_symlink():
            raise BlockedPhase(["cycle-assemble did not leave a durable assembly record"])
        state["assembly_record"] = str(output)
        self._complete_phase(state, "assemble", assembly_record=str(output))

    def _validate_assembly_binding(self, state: dict[str, Any], assembly: dict[str, Any]) -> None:
        if not HEX40.fullmatch(str(assembly.get("commit", ""))) or not HEX40.fullmatch(
            str(assembly.get("tree", ""))
        ):
            raise BlockedPhase(["assembly record has no exact candidate commit/tree"])
        replayed = assembly.get("replayed_commits")
        if not isinstance(replayed, list) or not replayed:
            raise BlockedPhase(["assembly record has no replayed commit map"])
        if replayed[-1].get("replayed_commit") != assembly.get("commit"):
            raise BlockedPhase(["assembly replay map does not end at the candidate commit"])
        cycle_plan = state.get("cycle_plan") or assembly.get("plan") or {}
        planned_target = (cycle_plan.get("snapshots") or {}).get("integration") or {}
        assembly_plan = assembly.get("plan") if isinstance(assembly.get("plan"), dict) else None
        if assembly_plan:
            assembly_target = (assembly_plan.get("snapshots") or {}).get("integration") or {}
            if planned_target.get("commit") and assembly_target.get("commit") != planned_target.get("commit"):
                raise BlockedPhase(["assembly was created against a different integration target"])
            planned_ids = state.get("selected_candidate_ids") or cycle_plan.get("selected_candidate_ids")
            assembly_ids = assembly_plan.get("selected_candidate_ids")
            if planned_ids and assembly_ids and set(planned_ids) != set(assembly_ids):
                raise BlockedPhase(["assembly record belongs to a different candidate selection"])
            if cycle_plan.get("disposition_ledger_sha256") and (
                assembly_plan.get("disposition_ledger_sha256")
                != cycle_plan.get("disposition_ledger_sha256")
            ):
                raise BlockedPhase(["assembly record is bound to a different disposition ledger snapshot"])
        if not isinstance(assembly.get("parents"), list) or not assembly.get("parents"):
            raise BlockedPhase(["assembly record has no candidate parent identity"])

    def _validation_log_payload(
        self,
        command: ValidationCommand,
        result: CommandResult,
        *,
        attempt: int,
        tree: str,
    ) -> bytes:
        header = (
            f"command: {command.display}\n"
            f"argv: {json.dumps(command.argv)}\n"
            f"cwd: {result.cwd}\n"
            f"tree: {tree}\n"
            f"attempt: {attempt}\n"
            f"started_at: {result.started_at}\n"
            f"finished_at: {result.finished_at}\n"
            f"exit_status: {result.returncode}\n"
            "--- stdout ---\n"
        )
        return (
            header.encode()
            + result.stdout.encode()
            + b"\n--- stderr ---\n"
            + result.stderr.encode()
            + b"\n"
        )

    def _validate_staging(self, state: dict[str, Any], staging: dict[str, Any]) -> None:
        assembly = self._load_assembly(state)
        cycle_plan = state.get("cycle_plan") or assembly.get("plan") or {}
        target = (cycle_plan.get("snapshots") or {}).get("integration") or {}
        included = [item.get("replayed_commit") for item in assembly["replayed_commits"]]
        expected = {
            "schema": STAGING_SCHEMA,
            "status": "admitted",
            "source_commit": assembly.get("commit"),
            "source_tree": assembly.get("tree"),
            "target_commit": target.get("commit"),
            "target_tree": target.get("tree"),
            "included_commits": included,
            "issues": list(state.get("issues") or []),
        }
        if not isinstance(staging, dict):
            raise BlockedPhase(["existing staging admission is not a JSON object"])
        for key, value in expected.items():
            if staging.get(key) != value:
                raise BlockedPhase(
                    [f"existing staging admission does not match this cycle ({key}); preserve it"]
                )
        evidence = staging.get("validation_evidence")
        if not isinstance(evidence, list) or not evidence:
            raise BlockedPhase(["existing staging admission has no validation evidence"])

    def _validation_isolation(self) -> tuple[list[str], list[str]]:
        try:
            signer_keys, mask_paths = resolve_validation_isolation(self.args, self.env)
        except CoordinatorError as exc:
            raise BlockedPhase([str(exc)]) from exc
        # Match routine-source isolation: integration authorization and
        # promotion evidence outside the hidden home must not be readable by
        # candidate-controlled validation code.
        for directory in ("authorizations", "promotions", "stability"):
            for path in (self.review_root / directory).glob("*.json"):
                if path.is_file() and not path.is_symlink():
                    mask_paths.append(str(path.resolve()))
        seen: set[str] = set()
        unique_masks = []
        for path in mask_paths:
            if path not in seen:
                seen.add(path)
                unique_masks.append(path)
        return signer_keys, unique_masks

    def _validation_helper_argv(
        self,
        command: ValidationCommand,
        *,
        workspace: Path,
        artifact: Path,
        tree: str,
        signer_keys: Sequence[str],
        mask_paths: Sequence[str],
    ) -> list[str]:
        argv = [
            sys.executable,
            str(VALIDATION_HELPER),
            "--repo", str(self.repo),
            "--workspace", str(workspace),
            "--artifact", str(artifact),
            "--expected-tree", tree,
        ]
        for key in signer_keys:
            argv.extend(["--signer-key", str(key)])
        for path in mask_paths:
            argv.extend(["--mask-path", str(path)])
        argv.extend(["--", *command.argv])
        return argv

    @staticmethod
    def _load_validation_artifact(path: Path) -> tuple[dict[str, Any] | None, str | None]:
        if path.is_symlink() or not path.is_file():
            return None, "isolated validation helper did not leave a regular artifact"
        try:
            artifact = read_json(path)
        except (OSError, json.JSONDecodeError) as exc:
            return None, f"isolated validation artifact is unreadable: {exc}"
        if not isinstance(artifact, dict) or artifact.get("schema") != EXECUTION_SCHEMA:
            return None, "isolated validation artifact is not symphony.command-execution.v1"
        return artifact, None

    @staticmethod
    def _artifact_detail(artifact: dict[str, Any]) -> str:
        output = artifact.get("output")
        if not isinstance(output, str) or not output.strip():
            return ""
        detail = output.strip()
        if len(detail) > 1000:
            detail = detail[-1000:]
        return detail

    def _ensure_validate(self, state: dict[str, Any]) -> None:
        if self._phase_complete(state, "validate"):
            staging_path = self._staging_path(state)
            if staging_path.is_file() and not staging_path.is_symlink():
                state["staging_record"] = str(staging_path)
                return
            # The state claims completion but the evidence is gone.  Rebuild it
            # from the immutable assembly rather than admitting without proof.
        staging_path = self._staging_path(state)
        if staging_path.is_file() and not staging_path.is_symlink():
            try:
                existing_staging = read_json(staging_path)
            except (OSError, json.JSONDecodeError) as exc:
                raise BlockedPhase(["existing staging admission is unreadable; preserve it"]) from exc
            self._validate_staging(state, existing_staging)
            state["staging_record"] = str(staging_path)
            state["staging_sha256"] = sha256_file(staging_path)
            self._complete_phase(
                state,
                "validate",
                staging_record=str(staging_path),
                staging_sha256=state["staging_sha256"],
                adopted_existing=True,
            )
            return
        if staging_path.is_symlink():
            raise BlockedPhase(["existing staging admission is unsafe; preserve it"])
        self._begin_phase(state, "validate")
        assembly = self._load_assembly(state)
        try:
            commands = load_validation_commands(self.args, self.env)
        except CoordinatorError as exc:
            raise BlockedPhase([str(exc)]) from exc
        if not commands:
            raise BlockedPhase(["no validation commands are configured"])
        issues = list(state.get("issues") or [])
        if not issues:
            raise BlockedPhase(["selected candidates have no Linear issue references"])
        missing_required = REQUIRED_INTEGRATION_VALIDATION - {command.display for command in commands}
        if missing_required:
            raise BlockedPhase(
                ["aggregate integration validation is missing required commands: "
                 + ", ".join(sorted(missing_required))]
            )
        cycle_plan = state.get("cycle_plan") or assembly.get("plan") or {}
        target = (cycle_plan.get("snapshots") or {}).get("integration") or {}
        if not HEX40.fullmatch(str(target.get("commit", ""))) or not HEX40.fullmatch(
            str(target.get("tree", ""))
        ):
            raise BlockedPhase(["planned integration target snapshot is missing"])
        included = [item.get("replayed_commit") for item in assembly["replayed_commits"]]
        if not included or any(not isinstance(item, str) or not HEX40.fullmatch(item) for item in included):
            raise BlockedPhase(["assembly replay map has malformed replayed commits"])
        workspace = Path(assembly.get("workspace") or "")
        if workspace.is_symlink() or not workspace.is_dir():
            raise BlockedPhase(["assembly workspace is missing or unsafe for isolated validation"])
        signer_keys, mask_paths = self._validation_isolation()
        attempt = int(state["attempts"]["validate"])
        validation_root = self._artifact_dir(state["cycle_id"]) / "validation"
        while (validation_root / f"attempt-{attempt:03d}").exists():
            attempt += 1
        state["attempts"]["validate"] = attempt
        evidence: list[dict[str, Any]] = []
        failures: list[str] = []
        for index, command in enumerate(commands, 1):
            artifact_path = (
                validation_root
                / f"attempt-{attempt:03d}"
                / f"{index:02d}.json"
            )
            helper_argv = self._validation_helper_argv(
                command,
                workspace=workspace,
                artifact=artifact_path,
                tree=assembly["tree"],
                signer_keys=signer_keys,
                mask_paths=mask_paths,
            )
            result = self._run(
                            state, "validate", helper_argv, cwd=self.repo, env=self._configured_child_env()
                        )
            artifact, artifact_error = self._load_validation_artifact(artifact_path)
            reasons: list[str] = []
            if result.returncode != 0:
                reasons.append(
                    f"isolated validation helper exited {result.returncode}: "
                    f"{self._result_detail(result)}"
                )
            if artifact_error is not None:
                reasons.append(artifact_error)
            elif artifact is not None:
                exit_code = artifact.get("exit_code")
                if isinstance(exit_code, bool) or not isinstance(exit_code, int):
                    reasons.append("isolated validation artifact has an invalid exit status")
                elif exit_code != 0:
                    detail = self._artifact_detail(artifact)
                    reasons.append(
                        f"validation failed: {command.display} (exit {exit_code}); "
                        f"evidence: {artifact_path}"
                        + (f"; {detail}" if detail else "")
                    )
                before_tree = artifact.get("candidate_tree_before")
                after_tree = artifact.get("candidate_tree_after")
                if before_tree != assembly["tree"] or after_tree != assembly["tree"]:
                    reasons.append(
                        f"validation did not preserve the assembled candidate tree: "
                        f"{command.display} (before {before_tree}, after {after_tree}, "
                        f"expected {assembly['tree']}); evidence: {artifact_path}"
                    )
            if reasons:
                failures.extend(reasons)
                continue
            # symphony_integration_review requires the configured command
            # identity (for example "bb validate").  The referenced artifact
            # retains _run_isolated's runtime argv/command contract for
            # prf-dev; those are deliberately separate fields.
            evidence.append(
                {
                    "command": command.display,
                    "status": "passed",
                    "tree": assembly["tree"],
                    "ref": str(artifact_path.resolve()),
                    "sha256": sha256_file(artifact_path),
                }
            )
        if failures:
            raise BlockedPhase(failures)
        staging = {
            "schema": STAGING_SCHEMA,
            "status": "admitted",
            "source_commit": assembly["commit"],
            "target_commit": target["commit"],
            "source_tree": assembly["tree"],
            "target_tree": target["tree"],
            "included_commits": included,
            "issues": issues,
            "validation_evidence": evidence,
        }
        if staging_path.exists() or staging_path.is_symlink():
            # A concurrent coordinator may have written it while validation
            # ran.  Adopt only an identical record; never overwrite evidence.
            if staging_path.is_symlink() or not staging_path.is_file():
                raise BlockedPhase(["existing staging admission is unsafe; preserve it"])
            try:
                existing = read_json(staging_path)
            except (OSError, json.JSONDecodeError) as exc:
                raise BlockedPhase(["existing staging admission is unreadable; preserve it"]) from exc
            if existing != staging:
                raise BlockedPhase(
                    ["existing staging admission belongs to a different validation attempt; preserve it"]
                )
        else:
            atomic_write_json(staging_path, staging, create_only=True)
        state["staging_record"] = str(staging_path)
        state["staging_sha256"] = sha256_file(staging_path)
        self._complete_phase(
            state,
            "validate",
            staging_record=str(staging_path),
            staging_sha256=state["staging_sha256"],
            validation_commands=[command.display for command in commands],
        )

    def _review_issue_known(self, state: dict[str, Any]) -> bool:
        issue = state.get("review_issue")
        if issue is None:
            return False
        if not isinstance(issue, str) or not ISSUE_ID.fullmatch(issue):
            raise BlockedPhase([f"invalid integration review issue identifier: {issue}"])
        if state.get("reviewer_workspace_root") and not state.get("reviewer_workspace"):
            state["reviewer_workspace"] = str(Path(state["reviewer_workspace_root"]) / issue)
        return True

    def _can_route(self) -> bool:
        return bool(
            getattr(self.args, "apply", False)
            and self.linear_token
            and self.linear_settings.has_team
        )

    def _create_review_issue(self, state: dict[str, Any]) -> None:
        if self._phase_complete(state, "create-review") and self._review_issue_known(state):
            return
        self._begin_phase(state, "create-review")
        if not self._can_route():
            raise BlockedPhase(["Linear issue creation requires --apply, LINEAR_API_KEY, and team config"])
        client = self.linear_client_factory(self.linear_token)
        title = f"Symphony integration review {state['cycle_id']}"
        issues = ", ".join(state.get("issues") or []) or "selected candidates"
        workspace = (
            str(Path(state["reviewer_workspace_root"]) / "<issue>")
            if state.get("reviewer_workspace_root")
            else None
        )
        description = "\n".join(
            [
                f"Deterministic integration cycle `{state['cycle_id']}`.",
                "",
                f"Included issues: {issues}",
                f"Assembly: `{state.get('assembly_record')}`",
                f"Staging admission: `{state.get('staging_record')}`",
                f"Candidate selection: {', '.join(state.get('selected_candidate_ids') or [])}",
                "",
                "The host prepares the immutable review manifest before routing. "
                "Promotion remains a separate guarded operation.",
            ]
            + ([f"Reviewer workspace root: `{workspace}`"] if workspace else [])
        )
        issue = client.create_issue(self.linear_settings, title=title, description=description)
        identifier = issue.get("identifier")
        if not isinstance(identifier, str) or not ISSUE_ID.fullmatch(identifier):
            raise BlockedPhase(["Linear returned an invalid integration review issue identifier"])
        state["review_issue"] = identifier
        state["review_issue_source"] = "created"
        if state.get("reviewer_workspace_root"):
            state["reviewer_workspace"] = str(
                Path(state["reviewer_workspace_root"]) / identifier
            )
        if issue.get("id"):
            state["review_issue_id"] = issue["id"]
        if issue.get("url"):
            state["review_issue_url"] = issue["url"]
        self._complete_phase(state, "create-review", review_issue=identifier)

    def _manifest_path(self, state: dict[str, Any]) -> Path:
        return self.review_root / "manifests" / f"{state['review_issue']}.json"

    def _authorization_path(self, state: dict[str, Any]) -> Path:
        return self.review_root / "authorizations" / f"{state['review_issue']}.json"

    def _decision_path(self, state: dict[str, Any]) -> Path:
        return self.review_root / "decisions" / f"{state['review_issue']}.json"

    def _review_record_path(self, state: dict[str, Any]) -> Path:
        return self.review_root / "records" / f"{state['review_issue']}.json"

    def _promotion_path(self, state: dict[str, Any]) -> Path:
        return self.review_root / "promotions" / f"{state['review_issue']}-promotion.json"

    def _preflight_path(self, state: dict[str, Any]) -> Path:
        return self.review_root / "promotions" / f"{state['review_issue']}-preflight.json"

    def _validate_manifest(self, state: dict[str, Any], manifest: dict[str, Any]) -> None:
        assembly = self._load_assembly(state)
        cycle_plan = state.get("cycle_plan") or assembly.get("plan") or {}
        target = (cycle_plan.get("snapshots") or {}).get("integration") or {}
        if manifest.get("schema") != MANIFEST_SCHEMA:
            raise BlockedPhase(["prepared review manifest has an unsupported schema"])
        expected = {
            "issue": state.get("review_issue"),
            "repo": str(self.repo.resolve()),
            "source_commit": assembly.get("commit"),
            "source_tree": assembly.get("tree"),
            "target_ref": self.target_ref,
            "target_commit": target.get("commit"),
        }
        for key, value in expected.items():
            if manifest.get(key) != value:
                raise BlockedPhase(
                    [f"existing review manifest does not match this cycle ({key}); use a new review issue"]
                )
        staging = self._staging_path(state)
        if not staging.is_file() or staging.is_symlink():
            raise BlockedPhase(["staging admission is missing for the prepared manifest"])
        if manifest.get("staging_sha256") != sha256_file(staging):
            raise BlockedPhase(["prepared review manifest is bound to different staging evidence"])

    def _ensure_prepare(self, state: dict[str, Any]) -> None:
        if self._phase_complete(state, "prepare"):
            manifest_path = self._manifest_path(state)
            if manifest_path.is_file() and not manifest_path.is_symlink():
                manifest = read_json(manifest_path)
                self._validate_manifest(state, manifest)
                state["review_manifest"] = str(manifest_path)
                return
            # Fall through and recreate a missing manifest below.
        self._begin_phase(state, "prepare")
        if not self._review_issue_known(state):
            raise BlockedPhase(["an integration review issue is required before preparation"])
        assembly = self._load_assembly(state)
        staging_path = self._staging_path(state)
        if staging_path.is_symlink() or not staging_path.is_file():
            raise BlockedPhase(["staging admission is missing; run validation first"])
        issues = list(state.get("issues") or [])
        if not issues:
            raise BlockedPhase(["selected candidates have no Linear issue references"])
        manifest_path = self._manifest_path(state)
        if manifest_path.exists() or manifest_path.is_symlink():
            if manifest_path.is_symlink() or not manifest_path.is_file():
                raise BlockedPhase(["existing review manifest is unsafe; preserve it"])
            try:
                manifest = read_json(manifest_path)
            except (OSError, json.JSONDecodeError) as exc:
                raise BlockedPhase(["existing review manifest is unreadable; preserve it"]) from exc
            self._validate_manifest(state, manifest)
            state["review_manifest"] = str(manifest_path)
            state["review_manifest_sha256"] = sha256_file(manifest_path)
            self._complete_phase(
                state, "prepare", review_manifest=str(manifest_path), adopted_existing=True
            )
            return
        result = self._run(
            state,
            "prepare",
            [sys.executable, str(self.review_script), "prepare",
             "--repo", str(self.repo), "--issue", state["review_issue"],
             "--source-commit", assembly["commit"], "--target-ref", self.target_ref,
             "--staging-record", str(staging_path), "--issues", *issues,
             "--review-root", str(self.review_root)],
            cwd=self.repo,
        )
        if result.returncode != 0:
            raise BlockedPhase([f"review prepare failed: {self._result_detail(result)}"])
        prepared = self._parse_json_result(result, "review prepare")
        if prepared.get("status") != "prepared":
            raise BlockedPhase(["review prepare did not report a prepared manifest"])
        if not manifest_path.is_file() or manifest_path.is_symlink():
            raise BlockedPhase(["review prepare did not leave a manifest"])
        manifest = read_json(manifest_path)
        self._validate_manifest(state, manifest)
        state["review_manifest"] = str(manifest_path)
        state["review_manifest_sha256"] = sha256_file(manifest_path)
        self._complete_phase(state, "prepare", review_manifest=str(manifest_path))

    def _auth_env_configured(self) -> bool:
        return all(self.env.get(name, "").strip() for name in AUTH_ENV)

    def _auto_stability_enabled(self) -> bool:
        return bool(
            getattr(self.args, "auto_stability_snapshot", False)
            or self.env.get("SYMPHONY_COORDINATOR_AUTO_STABILITY_SNAPSHOT", "").lower()
            in {"1", "true", "yes"}
        )

    def _configured_child_env(self) -> dict[str, str]:
        """Environment for trusted host-side helper subprocesses."""
        child = os.environ.copy()
        child.update(self.env)
        return child

    def _auth_child_env(self, state: dict[str, Any] | None = None) -> dict[str, str]:
        """Child environment for the trusted helper and review authorize.

        The helper is a separate process: it can write the configured response
        file but cannot mutate the coordinator's environment.  Always pass the
        coordinator's configured PRF_DEV_INTEGRATION_* values explicitly.
        """
        child = self._configured_child_env()
        if state and state.get("stability_snapshot"):
            child["PRF_DEV_INTEGRATION_STABILITY_SNAPSHOT"] = str(state["stability_snapshot"])
        return child

    def _ensure_stability_snapshot(self, state: dict[str, Any]) -> None:
        if state.get("stability_snapshot"):
            path = Path(str(state["stability_snapshot"]))
            if path.is_file() and not path.is_symlink():
                return
            raise BlockedPhase(["recorded stability snapshot is missing or unsafe"])
        if not self._auto_stability_enabled():
            return
        output = self._artifact_dir(state["cycle_id"]) / "stability-snapshot.json"
        if not output.exists():
            result = self._run(
                state,
                "stability",
                [
                    *self.prf_dev,
                    "integration",
                    "stability",
                    "snapshot",
                    "--repo",
                    str(self.repo),
                    "--staging-refs",
                    self.interactive_ref,
                    self.symphony_ref,
                    "--output",
                    str(output),
                ],
                cwd=self.repo,
                env=self._configured_child_env(),
                timeout=300,
            )
            if result.returncode != 0:
                raise BlockedPhase(
                    [f"stability snapshot failed: {self._result_detail(result)}"]
                )
        if output.is_symlink() or not output.is_file():
            raise BlockedPhase(["stability snapshot did not leave a regular file"])
        state["stability_snapshot"] = str(output)
        self._save(state)

    def _validate_authorization_record(self, state: dict[str, Any], path: Path) -> None:
        if path.is_symlink() or not path.is_file():
            raise BlockedPhase(["stored promoter authorization is missing or unsafe"])
        try:
            document = read_json(path)
        except (OSError, json.JSONDecodeError) as exc:
            raise BlockedPhase(["stored promoter authorization is unreadable"]) from exc
        assembly = self._load_assembly(state)
        cycle_plan = state.get("cycle_plan") or assembly.get("plan") or {}
        target = (cycle_plan.get("snapshots") or {}).get("integration") or {}
        expected = {
            "schema": AUTHORIZATION_SCHEMA,
            "issue": state.get("review_issue"),
            "source_commit": assembly.get("commit"),
            "source_tree": assembly.get("tree"),
            "target_ref": self.target_ref,
            "target_commit": target.get("commit"),
        }
        for key, value in expected.items():
            if document.get(key) != value:
                raise BlockedPhase(
                    [f"stored promoter authorization does not match this cycle ({key}); use a new review issue"]
                )
        authorization = document.get("authorization")
        required = {
            "schema": "prf-dev.interactive-agent-authentication.v1",
            "status": "authenticated",
            "principal": "agent-c-staging",
            "workspace_id": "agent-c-staging",
            "role": "integration-promoter",
            "repository_id": document.get("repository_id"),
            "source_ref": assembly.get("commit"),
            "commit": assembly.get("commit"),
            "tree": assembly.get("tree"),
            "target_ref": self.target_ref,
            "target_commit": target.get("commit"),
        }
        if not isinstance(authorization, dict) or any(
            authorization.get(key) != value for key, value in required.items()
        ):
            raise BlockedPhase(["stored promoter authorization payload does not prove the exact candidate"])
        if not isinstance(authorization.get("challenge_id"), str) or not authorization["challenge_id"]:
            raise BlockedPhase(["stored promoter authorization has no challenge identity"])

    def _ensure_authorize(self, state: dict[str, Any]) -> None:
        if self._phase_complete(state, "authorize"):
            path = self._authorization_path(state)
            if path.is_file() and not path.is_symlink():
                self._validate_authorization_record(state, path)
                state["authorization_record"] = str(path)
                return
            # Fall through and obtain a fresh authorization if the record is gone.
        self._begin_phase(state, "authorize")
        authorization_path = self._authorization_path(state)
        if authorization_path.exists() or authorization_path.is_symlink():
            self._validate_authorization_record(state, authorization_path)
            state["authorization_record"] = str(authorization_path)
            state["authorization_sha256"] = sha256_file(authorization_path)
            self._complete_phase(
                state, "authorize", authorization_record=str(authorization_path), adopted_existing=True
            )
            return
        if not self._auth_env_configured():
            missing = [name for name in AUTH_ENV if not self.env.get(name, "").strip()]
            raise BlockedPhase(
                [
                    "integration-promoter authorization requires "
                    + ", ".join(AUTH_ENV)
                    + " in the coordinator environment; missing: "
                    + ", ".join(missing)
                    + ". The auth helper may only write the configured response file; "
                    "it cannot configure the parent environment"
                ]
            )
        if not self._auto_stability_enabled() and not (
            self.env.get("PRF_DEV_INTEGRATION_STABILITY_SNAPSHOT", "").strip()
            or self.env.get("PRF_DEV_INTEGRATION_STABILITY_REPORT", "").strip()
        ):
            raise BlockedPhase(
                ["stability evidence is not configured; enable "
                 "SYMPHONY_COORDINATOR_AUTO_STABILITY_SNAPSHOT or set "
                 "PRF_DEV_INTEGRATION_STABILITY_SNAPSHOT or PRF_DEV_INTEGRATION_STABILITY_REPORT"]
            )
        # Capture the staging refs before the review is routed.  The snapshot
        # is copied into the review root by authorize and checked again before
        # promotion, so later staging movement cannot be hidden.
        self._ensure_stability_snapshot(state)
        helper = getattr(self.args, "auth_command", None) or self.env.get(
                    "SYMPHONY_COORDINATOR_AUTH_COMMAND", ""
                ).strip()
        if helper:
            assembly = self._load_assembly(state)
            cycle_plan = state.get("cycle_plan") or assembly.get("plan") or {}
            target = (cycle_plan.get("snapshots") or {}).get("integration") or {}
            helper_argv = [
                *shlex.split(helper),
                str(self.repo),
                state["review_issue"],
                assembly["commit"],
                target["commit"],
            ]
            # A challenge is one-use.  Always obtain a fresh one for each
            # authorize attempt; a previous failure may have consumed the
            # verifier state before the coordinator recorded the phase.
            result = self._run(
                state, "authorize", helper_argv, cwd=self.repo, env=self._auth_child_env(state)
            )
            if result.returncode != 0:
                raise BlockedPhase([f"trusted authorization helper failed: {self._result_detail(result)}"])
        result = self._run(
            state,
            "authorize",
            [sys.executable, str(self.review_script), "authorize",
             "--repo", str(self.repo), "--issue", state["review_issue"],
             "--review-root", str(self.review_root)],
            cwd=self.repo,
            env=self._auth_child_env(state),
        )
        if result.returncode != 0:
            raise BlockedPhase([f"review authorize failed: {self._result_detail(result)}"])
        authorized = self._parse_json_result(result, "review authorize")
        if authorized.get("status") != "authorized":
            raise BlockedPhase(["review authorize did not report an authorized record"])
        if not authorization_path.is_file() or authorization_path.is_symlink():
            raise BlockedPhase(["review authorize did not leave an authorization record"])
        self._validate_authorization_record(state, authorization_path)
        state["authorization_record"] = str(authorization_path)
        state["authorization_sha256"] = sha256_file(authorization_path)
        self._complete_phase(state, "authorize", authorization_record=str(authorization_path))

    def _review_submitted(self, state: dict[str, Any]) -> bool:
        return any(
            path.is_file() and not path.is_symlink()
            for path in (self._decision_path(state), self._review_record_path(state), self._promotion_path(state))
        )

    def _ensure_route(self, state: dict[str, Any]) -> None:
        if self._phase_complete(state, "route"):
            return
        if not self._review_issue_known(state):
            raise BlockedPhase(["no integration review issue is available for routing"])
        if self._review_submitted(state):
            self._complete_phase(
                state,
                "route",
                skipped="review evidence already exists; refusing to route a duplicate review",
            )
            return
        self._begin_phase(state, "route")
        client = self.linear_client_factory(self.linear_token)
        routed = client.route_issue(
            self.linear_settings,
            identifier=state["review_issue"],
            state_name=self.linear_settings.state_name,
            labels=self.linear_settings.labels,
        )
        state["linear_route"] = routed
        self._complete_phase(state, "route", linear_route=routed)

    def _promotion_is_bound(self, state: dict[str, Any], promotion: dict[str, Any]) -> bool:
        if promotion.get("schema") != PROMOTION_SCHEMA or promotion.get("status") != "promoted":
            return False
        assembly = self._load_assembly(state)
        cycle_plan = state.get("cycle_plan") or assembly.get("plan") or {}
        target = (cycle_plan.get("snapshots") or {}).get("integration") or {}
        source = promotion.get("source") or {}
        target_before = promotion.get("target_before") or {}
        return (
            source.get("commit") == assembly.get("commit")
            and source.get("tree") == assembly.get("tree")
            and target_before.get("commit") == target.get("commit")
        )

    def _ensure_verify(self, state: dict[str, Any]) -> None:
        if self._phase_complete(state, "verify"):
            return
        self._begin_phase(state, "verify")
        promotion_path = self._promotion_path(state)
        if promotion_path.is_symlink() or not promotion_path.is_file():
            raise BlockedPhase(["promotion evidence is missing or unsafe"])
        try:
            promotion = read_json(promotion_path)
        except (OSError, json.JSONDecodeError) as exc:
            raise BlockedPhase(["promotion evidence is unreadable"]) from exc
        if not self._promotion_is_bound(state, promotion):
            raise BlockedPhase(["promotion evidence does not bind this exact assembly and integration target"])
        verification_path = self._artifact_dir(state["cycle_id"]) / "verification.json"
        result = self._run(
            state,
            "verify",
            [*self.prf_dev, "integration", "verify", "--repo", str(self.repo),
             "--record", str(promotion_path), "--output", str(verification_path)],
            cwd=self.repo,
        )
        if result.returncode != 0:
            raise BlockedPhase([f"promotion verification failed: {self._result_detail(result)}"])
        verification = self._parse_json_result(result, "integration verify")
        if verification.get("status") != "verified":
            raise BlockedPhase(["integration verify did not report verified promotion evidence"])
        state["promotion_record"] = str(promotion_path)
        state["promotion_sha256"] = sha256_file(promotion_path)
        state["verification_record"] = str(verification_path)
        state["verification"] = verification
        self._complete_phase(state, "verify", verification_record=str(verification_path))

    def _validate_epoch(self, state: dict[str, Any], epoch: dict[str, Any]) -> None:
        if epoch.get("schema") != EPOCH_SCHEMA or epoch.get("status") != "integrated":
            raise BlockedPhase(["existing integration epoch is not a completed integration record"])
        assembly_path = self._assembly_path(state)
        promotion_path = self._promotion_path(state)
        expected = {
            "assembly": {
                "sha256": sha256_file(assembly_path),
                "commit": self._load_assembly(state).get("commit"),
                "tree": self._load_assembly(state).get("tree"),
            },
            "promotion_sha256": sha256_file(promotion_path),
        }
        assembly_ref = epoch.get("assembly") or {}
        promotion_ref = epoch.get("promotion") or {}
        if assembly_ref.get("sha256") != expected["assembly"]["sha256"]:
            raise BlockedPhase(["existing integration epoch belongs to a different assembly"])
        if assembly_ref.get("commit") != expected["assembly"]["commit"] or assembly_ref.get(
            "tree"
        ) != expected["assembly"]["tree"]:
            raise BlockedPhase(["existing integration epoch candidate identity does not match"])
        if promotion_ref.get("sha256") != expected["promotion_sha256"]:
            raise BlockedPhase(["existing integration epoch belongs to a different promotion"])

    def _ensure_record(self, state: dict[str, Any]) -> None:
        if self._phase_complete(state, "record"):
            epoch_path = self._epoch_path(state)
            if epoch_path.is_file() and not epoch_path.is_symlink():
                self._validate_epoch(state, read_json(epoch_path))
                state["epoch_record"] = str(epoch_path)
                return
            # Fall through and let prf-dev idempotently recover the epoch.
        self._begin_phase(state, "record")
        promotion_path = self._promotion_path(state)
        if promotion_path.is_symlink() or not promotion_path.is_file():
            raise BlockedPhase(["promotion evidence is missing; refusing to record an epoch"])
        if not self._phase_complete(state, "verify"):
            raise BlockedPhase(["promotion has not been verified by this coordinator"])
        epoch_path = self._epoch_path(state)
        if epoch_path.exists() or epoch_path.is_symlink():
            if epoch_path.is_symlink() or not epoch_path.is_file():
                raise BlockedPhase(["existing integration epoch is unsafe; preserve it"])
            try:
                epoch = read_json(epoch_path)
            except (OSError, json.JSONDecodeError) as exc:
                raise BlockedPhase(["existing integration epoch is unreadable; preserve it"]) from exc
            self._validate_epoch(state, epoch)
            state["epoch_record"] = str(epoch_path)
            self._complete_phase(state, "record", epoch_record=str(epoch_path), adopted_existing=True)
            return
        result = self._run(
            state,
            "record",
            [*self.prf_dev, "candidate", "cycle-record", "--repo", str(self.repo),
             "--assembly", str(self._assembly_path(state)), "--promotion", str(promotion_path),
             "--ledger", str(self.ledger), "--output", str(epoch_path)],
            cwd=self.repo,
        )
        if result.returncode != 0:
            raise BlockedPhase([f"candidate cycle-record failed: {self._result_detail(result)}"])
        epoch = self._parse_json_result(result, "candidate cycle-record")
        if epoch.get("status") != "integrated":
            raise BlockedPhase(["candidate cycle-record did not report an integrated epoch"])
        if not epoch_path.is_file() or epoch_path.is_symlink():
            raise BlockedPhase(["candidate cycle-record did not leave an integration epoch"])
        self._validate_epoch(state, read_json(epoch_path))
        state["epoch_record"] = str(epoch_path)
        self._complete_phase(state, "record", epoch_record=str(epoch_path))

    def _poll_promotion(self, state: dict[str, Any]) -> dict[str, Any]:
        promotion_path = self._promotion_path(state)
        if promotion_path.is_file() and not promotion_path.is_symlink():
            state["promotion_record"] = str(promotion_path)
            if not self._phase_complete(state, "verify"):
                if not self._step(state, "verify", lambda: self._ensure_verify(state)):
                    return state
            if not self._phase_complete(state, "record"):
                if not self._step(state, "record", lambda: self._ensure_record(state)):
                    return state
            state["phase"] = "recorded"
            state["status"] = "complete"
            state["blockers"] = []
            self._save(state)
            return state
        if promotion_path.is_symlink():
            return self._block(state, "promotion", ["promotion evidence path must not be a symlink"])
        decision_path = self._decision_path(state)
        decision: dict[str, Any] | None = None
        if decision_path.is_file() and not decision_path.is_symlink():
            try:
                decision = read_json(decision_path)
            except (OSError, json.JSONDecodeError):
                return self._block(state, "review", ["review decision is unreadable"])
        if isinstance(decision, dict) and decision.get("status") == "changes_requested":
            findings = decision.get("findings") or []
            blockers = [f"integration review requested changes: {item}" for item in findings]
            return self._block(state, "review", blockers or ["integration review requested changes"])
        if isinstance(decision, dict) and decision.get("status") == "approved":
            preflight_path = self._preflight_path(state)
            if preflight_path.is_file() and not preflight_path.is_symlink():
                try:
                    preflight = read_json(preflight_path)
                except (OSError, json.JSONDecodeError):
                    preflight = None
                if isinstance(preflight, dict) and preflight.get("status") not in {None, "ready"}:
                    blockers = preflight.get("blockers") or ["integration preflight is blocked"]
                    return self._block(state, "promotion", [f"integration preflight blocked: {item}" for item in blockers])
        state["phase"] = "awaiting-promotion"
        state["status"] = "waiting"
        state["blocked_phase"] = None
        state["blockers"] = []
        state["history"].append(
            {"phase": "promotion", "status": "waiting", "at": self._now()}
        )
        self._save(state)
        return state

    # ------------------------------------------------------------------- run
    def run_once(self) -> dict[str, Any]:
        staging_advance = self._advance_staging_before_discovery()
        try:
            state = self._load_or_create_state()
        except CoordinatorError as exc:
            return {
                "schema": SCHEMA,
                "phase": "blocked",
                "status": "blocked",
                "blocked_phase": "discover",
                "blockers": [str(exc)],
                "created_at": self._now(),
                "updated_at": self._now(),
            }
        if state is None:
            return {
                "schema": SCHEMA,
                "phase": "blocked",
                "status": "blocked",
                "blocked_phase": "discover",
                "blockers": ["could not initialize cycle state"],
                "created_at": self._now(),
                "updated_at": self._now(),
            }
        if state.get("phase") == "recorded":
            return state

        if staging_advance is not None:
            if staging_advance.get("returncode") not in (0, None) \
                    and state.get("staging_advance") != staging_advance:
                state.setdefault("history", []).append({
                    "phase": "staging",
                    "status": "blocked",
                    "at": self._now(),
                    "detail": staging_advance.get("error")
                    or f"staging advance exited {staging_advance.get('returncode')}",
                })
            state["staging_advance"] = staging_advance
            self._save(state)

        steps = (
            ("plan", lambda: self._ensure_plan(state)),
            ("assemble", lambda: self._ensure_assemble(state)),
            ("validate", lambda: self._ensure_validate(state)),
        )
        for name, action in steps:
            if not self._step(state, name, action):
                return state

        try:
            review_issue_known = self._review_issue_known(state)
        except BlockedPhase as exc:
            self._block(state, "prepare", exc.blockers)
            return state

        if not review_issue_known:
            if getattr(self.args, "review_issue", None):
                state["review_issue"] = self.args.review_issue
                state["review_issue_source"] = "explicit"
                if state.get("reviewer_workspace_root"):
                    state["reviewer_workspace"] = str(
                        Path(state["reviewer_workspace_root"]) / self.args.review_issue
                    )
                self._save(state)
            elif self._can_route():
                if not self._step(state, "create-review", lambda: self._create_review_issue(state)):
                    return state
            else:
                state["phase"] = "validated"
                state["status"] = "needs-review-issue"
                state["blockers"] = [
                    "an integration review issue is required: pass --review-issue, or use "
                    "--apply with LINEAR_API_KEY and Linear team configuration"
                ]
                state["history"].append(
                    {"phase": "prepare", "status": "waiting", "at": self._now()}
                )
                self._save(state)
                return state

        if not self._step(state, "prepare", lambda: self._ensure_prepare(state)):
            return state

        if not getattr(self.args, "apply", False):
            state["phase"] = "prepared"
            state["status"] = "dry-run"
            state["blockers"] = []
            self._save(state)
            return state
        if not self.linear_token:
            state["phase"] = "prepared"
            state["status"] = "linear-config-missing"
            state["blockers"] = ["LINEAR_API_KEY is not set; stopping before authorization and routing"]
            self._save(state)
            return state
        if not self.linear_settings.has_team:
            state["phase"] = "prepared"
            state["status"] = "linear-config-missing"
            state["blockers"] = [
                "Linear team configuration is missing; set SYMPHONY_COORDINATOR_LINEAR_TEAM_ID "
                "or SYMPHONY_COORDINATOR_LINEAR_TEAM_KEY"
            ]
            self._save(state)
            return state

        review_already_submitted = self._review_submitted(state) or self._promotion_path(state).exists()
        if review_already_submitted:
            if not self._phase_complete(state, "authorize"):
                self._complete_phase(
                    state,
                    "authorize",
                    skipped="review/promotion evidence already exists; not consuming another authorization",
                )
        else:
            if not self._step(state, "authorize", lambda: self._ensure_authorize(state)):
                return state

        if review_already_submitted:
            if not self._phase_complete(state, "route"):
                self._complete_phase(
                    state,
                    "route",
                    skipped="review/promotion evidence already exists; refusing a duplicate review",
                )
        else:
            if not self._step(state, "route", lambda: self._ensure_route(state)):
                return state
        return self._poll_promotion(state)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="run one coordination pass (default)")
    mode.add_argument("--interval", type=float, help="repeat coordination passes every N seconds")
    parser.add_argument("--apply", action="store_true", help="authorize, route, and record (dry-run by default)")
    parser.add_argument("--repo", required=True, type=Path, help="JJ repository path")
    parser.add_argument("--registry", required=True, type=Path, help="prf-dev candidate registry JSONL")
    parser.add_argument("--ledger", required=True, type=Path, help="prf-dev commit disposition ledger JSONL")
    parser.add_argument("--cycle-root", required=True, type=Path, help="directory for per-cycle state and evidence")
    parser.add_argument("--candidate-ids", nargs="+", help="candidate IDs (default: current INCLUDE ledger rows)")
    parser.add_argument("--review-issue", help="existing Linear integration review issue identifier")
    parser.add_argument("--reviewer-workspace-root", type=Path, help="optional integration-reviewer workspace root")
    parser.add_argument("--target-ref", "--integration-ref", dest="target_ref", default="integration")
    parser.add_argument("--interactive-ref", default="agent-c-staging")
    parser.add_argument("--symphony-ref", default="symphony-staging")
    parser.add_argument("--review-root", type=Path, help="integration review evidence root")
    parser.add_argument(
        "--validation-command",
        dest="validation_commands",
        action="append",
        help="validation command (shell-like string or JSON argv); repeatable",
    )
    parser.add_argument("--validation-config", type=Path, help="JSON validation configuration")
    parser.add_argument(
        "--validation-signer-key",
        dest="validation_signer_keys",
        action="append",
        default=[],
        help="host private key to mask during isolated validation; repeatable",
    )
    parser.add_argument(
        "--validation-mask-path",
        dest="validation_mask_paths",
        action="append",
        default=[],
        help="additional host credential path to mask during isolated validation; repeatable",
    )
    parser.add_argument("--repo-config", type=Path, help="symphony-repos.json path")
    parser.add_argument("--repo-config-name", default=None, help="repo entry in symphony-repos.json (default: prf)")
    parser.add_argument("--auth-command", help="trusted authorization helper (overrides env)")
    parser.add_argument(
        "--auto-stability-snapshot",
        action="store_true",
        help="capture a per-cycle staging stability snapshot before authorization",
    )
    parser.add_argument(
        "--advance-staging",
        action="store_true",
        help="qualify the existing pending staging queue before planning",
    )
    parser.add_argument(
        "--stage-repo-name",
        help="repository name for --advance-staging (default: prf)",
    )
    parser.add_argument(
        "--repair-command",
        help="trusted repair dispatcher; receives the repair-task JSON path",
    )
    parser.add_argument("--linear-team-id", help="Linear team ID for integration review issues")
    parser.add_argument("--linear-team-key", help="Linear team key for integration review issues")
    parser.add_argument("--linear-project-id", help="optional Linear project ID")
    parser.add_argument("--linear-state", default=None, help="review state name (default: In Review)")
    parser.add_argument(
        "--linear-label",
        dest="linear_labels",
        action="append",
        help="required review label; repeatable (default: integration review labels)",
    )
    return parser


def summary(state: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "schema",
        "cycle_id",
        "phase",
        "status",
        "blocked_phase",
        "blockers",
        "candidate_ids",
        "selected_candidate_ids",
        "held_candidates",
        "would_hold_candidates",
        "issues",
        "review_issue",
        "assembly_record",
        "staging_record",
        "review_manifest",
        "authorization_record",
        "promotion_record",
        "epoch_record",
        "created_at",
        "updated_at",
        "repair_task",
        "repair_attempt",
        "repair_dispatched_key",
    )
    return {key: state[key] for key in keys if key in state}


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.interval is not None and args.interval <= 0:
        parser.error("--interval must be positive")
    if args.review_issue and not ISSUE_ID.fullmatch(args.review_issue):
        parser.error("--review-issue must be a Linear identifier such as PRO-123")
    coordinator = Coordinator(args)
    try:
        while True:
            state = coordinator.run_once()
            print(json.dumps(summary(state), indent=2, sort_keys=True))
            if args.interval is None:
                return 2 if state.get("status") == "blocked" else 0
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())