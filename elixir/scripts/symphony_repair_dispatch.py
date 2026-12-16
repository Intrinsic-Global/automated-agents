#!/usr/bin/env python3
"""Requeue existing Linear issues from a bounded Symphony repair task.

This is the trusted ``SYMPHONY_COORDINATOR_REPAIR_COMMAND`` adapter.  It only
reopens issues named by a ``symphony.repair-task.v1`` document: it posts the
exact coordinator findings, returns the issue to the coding lane, and removes
the review handoff label.  It never creates issues, changes scope or policy,
approves work, or talks to a source-hosting provider.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Callable, Mapping, Sequence
import urllib.request


REPAIR_SCHEMA = "symphony.repair-task.v1"
RESULT_SCHEMA = "symphony-repair-dispatch-result.v1"
LINEAR_GRAPHQL_URL = "https://api.linear.app/graphql"
SUPPORTED_CLASSIFICATIONS = frozenset(
    {
        "qualification-failure",
        "textual-conflict",
        "review-findings",
        "promotion-blocker",
    }
)
REVIEW_LABEL = "symphony-pilot-review"
PILOT_LABEL = "symphony-pilot"
IN_PROGRESS = "In Progress"
TODO = "Todo"
ISSUE_ID = re.compile(r"^[A-Z][A-Z0-9]+-[0-9]+$")

Transport = Callable[[str, dict[str, Any]], Any]

ISSUE_QUERY = """
query SymphonyRepairIssue($id: String!) {
  issue(id: $id) {
    id
    identifier
    state { id name }
    team {
      id
      states(first: 100) {
        nodes { id name type }
        pageInfo { hasNextPage }
      }
    }
    labels(first: 100) {
      nodes { id name }
      pageInfo { hasNextPage }
    }
  }
}
"""

COMMENT_MUTATION = """
mutation SymphonyRepairComment($issueId: String!, $body: String!) {
  commentCreate(input: {issueId: $issueId, body: $body}) {
    success
    comment { id url }
  }
}
"""

UPDATE_MUTATION = """
mutation SymphonyRepairIssue($id: String!, $input: IssueUpdateInput!) {
  issueUpdate(id: $id, input: $input) {
    success
    issue {
      id
      identifier
      state { id name }
      labels(first: 100) {
        nodes { id name }
        pageInfo { hasNextPage }
      }
    }
  }
}
"""


class RepairDispatchError(RuntimeError):
    """The task or Linear response is not safe to act on."""


class LinearClient:
    """Minimal Linear GraphQL client with replaceable test transports.

    ``transport`` is a callable accepting ``(query, variables)`` and returning
    the decoded GraphQL response.  ``opener`` matches
    ``urllib.request.urlopen(request, timeout=...)`` for HTTP-level tests.
    """

    def __init__(
        self,
        token: str = "",
        *,
        timeout: int = 20,
        opener: Callable[..., Any] | None = None,
        transport: Transport | None = None,
    ) -> None:
        self.token = token
        self.timeout = timeout
        self.opener = opener
        self.transport = transport

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        if self.transport is not None:
            try:
                if callable(self.transport):
                    payload = self.transport(query, variables)
                elif callable(getattr(self.transport, "graphql", None)):
                    payload = self.transport.graphql(query, variables)
                else:
                    raise RepairDispatchError(
                        "Linear transport must be callable or expose graphql(query, variables)"
                    )
            except RepairDispatchError:
                raise
            except Exception as exc:
                raise RepairDispatchError(f"Linear transport failed: {exc}") from exc
        else:
            if not self.token and self.opener is None:
                raise RepairDispatchError("LINEAR_API_KEY is required for Linear repair dispatch")
            request = urllib.request.Request(
                LINEAR_GRAPHQL_URL,
                data=json.dumps({"query": query, "variables": variables}).encode(),
                headers={"Content-Type": "application/json", "Authorization": self.token},
                method="POST",
            )
            opener = self.opener or urllib.request.urlopen
            try:
                with opener(request, timeout=self.timeout) as response:
                    payload = json.load(response)
            except (OSError, ValueError) as exc:
                raise RepairDispatchError(f"Linear request failed: {exc}") from exc
        if not isinstance(payload, dict):
            raise RepairDispatchError("Linear GraphQL response is not a JSON object")
        if payload.get("errors"):
            detail = json.dumps(payload["errors"], sort_keys=True)[:800]
            raise RepairDispatchError(f"Linear GraphQL rejected the request: {detail}")
        if "data" in payload:
            data = payload.get("data")
            if not isinstance(data, dict):
                raise RepairDispatchError("Linear GraphQL response has no data")
            return data
        if any(key in payload for key in ("issue", "commentCreate", "issueUpdate")):
            # HTTP always returns the GraphQL envelope.  Accepting the data
            # object directly keeps lightweight test transports simple.
            return payload
        raise RepairDispatchError("Linear GraphQL response has no data")


def load_repair_task(path: str | Path) -> dict[str, Any]:
    task_path = Path(path).expanduser()
    try:
        payload = json.loads(task_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RepairDispatchError(f"cannot read repair task {task_path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise RepairDispatchError("repair task must be a JSON object")
    return payload


def _classification(task: dict[str, Any]) -> str:
    if task.get("schema") != REPAIR_SCHEMA:
        raise RepairDispatchError("repair task schema must be symphony.repair-task.v1")
    classification = task.get("classification")
    if not isinstance(classification, str) or not classification.strip():
        raise RepairDispatchError("repair task classification is missing or malformed")
    return classification


def _issues(task: dict[str, Any]) -> list[str]:
    values = task.get("issues")
    if not isinstance(values, list):
        raise RepairDispatchError("repair task issues must be a list")
    if any(not isinstance(value, str) or not ISSUE_ID.fullmatch(value) for value in values):
        raise RepairDispatchError("repair task contains an invalid issue identifier")
    # A repeated identifier is one existing issue, not permission to comment or
    # transition it repeatedly.
    return list(dict.fromkeys(values))


def _required_text(task: dict[str, Any], field: str) -> str:
    value = task.get(field)
    if not isinstance(value, str) or not value.strip():
        raise RepairDispatchError(f"repair task {field} is missing or malformed")
    return value


def _action(task: dict[str, Any], classification: str, issues: list[str]) -> dict[str, Any]:
    attempt = task.get("attempt")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt < 1:
        raise RepairDispatchError("repair task attempt must be a positive integer")
    max_attempts = task.get("max_attempts")
    if max_attempts is not None:
        if (
            isinstance(max_attempts, bool)
            or not isinstance(max_attempts, int)
            or max_attempts < 1
        ):
            raise RepairDispatchError("repair task max_attempts must be a positive integer")
        if attempt > max_attempts:
            raise RepairDispatchError("repair task attempt exceeds max_attempts")
    findings = task.get("findings")
    if not isinstance(findings, list) or not findings:
        raise RepairDispatchError("repair task findings must be a non-empty list")
    if any(not isinstance(item, str) or not item.strip() for item in findings):
        raise RepairDispatchError("repair task findings must contain non-empty strings")
    return {
        "classification": classification,
        "cycle_id": _required_text(task, "cycle_id"),
        "attempt": attempt,
        "findings": list(findings),
        "claim_boundary": _required_text(task, "claim_boundary"),
        "issues": issues,
    }


def build_comment(action: Mapping[str, Any]) -> str:
    findings = "\n".join(f"- {item}" for item in action["findings"])
    return (
        "Symphony automated repair requeue.\n\n"
        f"Classification: {action['classification']}\n"
        f"Cycle id: {action['cycle_id']}\n"
        f"Attempt: {action['attempt']}\n"
        f"Findings:\n{findings}\n"
        f"Claim boundary: {action['claim_boundary']}"
    )


def _connection_nodes(value: Any, description: str) -> list[Any]:
    if not isinstance(value, dict) or not isinstance(value.get("nodes"), list):
        raise RepairDispatchError(f"Linear {description} connection is malformed")
    page_info = value.get("pageInfo")
    if page_info is not None:
        if not isinstance(page_info, dict):
            raise RepairDispatchError(f"Linear {description} pagination is malformed")
        if page_info.get("hasNextPage"):
            raise RepairDispatchError(
                f"Linear {description} exceeds one page; refusing a partial mutation"
            )
    return value["nodes"]


def _identified_node(value: Any, description: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise RepairDispatchError(f"Linear {description} is malformed")
    node_id = value.get("id")
    name = value.get("name")
    if not isinstance(node_id, str) or not node_id:
        raise RepairDispatchError(f"Linear {description} has no id")
    if not isinstance(name, str) or not name:
        raise RepairDispatchError(f"Linear {description} has no name")
    return {"id": node_id, "name": name}


def _target_state(states: list[dict[str, str]], identifier: str) -> dict[str, str]:
    in_progress = [state for state in states if state["name"].casefold() == IN_PROGRESS.casefold()]
    if len(in_progress) > 1:
        raise RepairDispatchError(f"Linear team has multiple {IN_PROGRESS} states for {identifier}")
    if in_progress:
        return in_progress[0]
    todo = [state for state in states if state["name"].casefold() == TODO.casefold()]
    if len(todo) > 1:
        raise RepairDispatchError(f"Linear team has multiple {TODO} states for {identifier}")
    if todo:
        return todo[0]
    raise RepairDispatchError(
        f"Linear team for {identifier} has neither {IN_PROGRESS} nor {TODO}"
    )


def _issue_snapshot(client: LinearClient, identifier: str) -> dict[str, Any]:
    data = client.graphql(ISSUE_QUERY, {"id": identifier})
    issue = data.get("issue")
    if not isinstance(issue, dict):
        raise RepairDispatchError(f"Linear issue {identifier} was not found")
    if issue.get("identifier") != identifier:
        raise RepairDispatchError(
            f"Linear issue lookup mismatch: requested {identifier}, got {issue.get('identifier')!r}"
        )
    issue_id = issue.get("id")
    if not isinstance(issue_id, str) or not issue_id:
        raise RepairDispatchError(f"Linear issue {identifier} has no internal id")
    state = issue.get("state")
    from_state = (
        state.get("name")
        if isinstance(state, dict) and isinstance(state.get("name"), str)
        else None
    )
    team = issue.get("team")
    if not isinstance(team, dict):
        raise RepairDispatchError(f"Linear issue {identifier} has no team")
    state_nodes = _connection_nodes(team.get("states"), f"team states for {identifier}")
    states = [_identified_node(node, f"workflow state for {identifier}") for node in state_nodes]
    target = _target_state(states, identifier)

    label_nodes = _connection_nodes(issue.get("labels"), f"labels for {identifier}")
    labels = [_identified_node(node, f"issue label for {identifier}") for node in label_nodes]
    if len({label["id"] for label in labels}) != len(labels):
        raise RepairDispatchError(f"Linear issue {identifier} returned duplicate label ids")
    removed = [label for label in labels if label["name"].casefold() == REVIEW_LABEL.casefold()]
    retained = [label for label in labels if label["name"].casefold() != REVIEW_LABEL.casefold()]
    return {
        "identifier": identifier,
        "issue_id": issue_id,
        "from_state": from_state,
        "target_state": target,
        "removed_labels": removed,
        "retained_labels": retained,
    }


def _update_input(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    update: dict[str, Any] = {"stateId": snapshot["target_state"]["id"]}
    if snapshot["removed_labels"]:
        # Linear replaces the complete label set.  Preserve every label except
        # the review handoff; in particular never add or remove symphony-pilot.
        update["labelIds"] = [label["id"] for label in snapshot["retained_labels"]]
    return update


def _create_comment(client: LinearClient, issue_id: str, body: str) -> dict[str, Any]:
    data = client.graphql(COMMENT_MUTATION, {"issueId": issue_id, "body": body})
    result = data.get("commentCreate")
    if not isinstance(result, dict) or result.get("success") is not True:
        raise RepairDispatchError("Linear did not confirm the repair comment")
    comment = result.get("comment")
    if not isinstance(comment, dict) or not isinstance(comment.get("id"), str) or not comment["id"]:
        raise RepairDispatchError("Linear repair comment response is malformed")
    return {
        "comment_id": comment["id"],
        "comment_url": comment.get("url") if isinstance(comment.get("url"), str) else None,
    }


def _update_issue(client: LinearClient, snapshot: Mapping[str, Any]) -> None:
    update = _update_input(snapshot)
    data = client.graphql(UPDATE_MUTATION, {"id": snapshot["issue_id"], "input": update})
    result = data.get("issueUpdate")
    if not isinstance(result, dict) or result.get("success") is not True:
        raise RepairDispatchError(f"Linear did not confirm reopening {snapshot['identifier']}")
    issue = result.get("issue")
    if not isinstance(issue, dict):
        raise RepairDispatchError(f"Linear reopen response for {snapshot['identifier']} is malformed")
    if issue.get("id") not in (None, snapshot["issue_id"]):
        raise RepairDispatchError(f"Linear reopened a different issue for {snapshot['identifier']}")
    if issue.get("identifier") not in (None, snapshot["identifier"]):
        raise RepairDispatchError(f"Linear reopened a different identifier for {snapshot['identifier']}")
    state = issue.get("state")
    if not isinstance(state, dict) or state.get("name") != snapshot["target_state"]["name"]:
        raise RepairDispatchError(f"Linear did not move {snapshot['identifier']} to the requested state")
    if state.get("id") not in (None, snapshot["target_state"]["id"]):
        raise RepairDispatchError(f"Linear moved {snapshot['identifier']} to a different state")
    if issue.get("labels") is not None:
        returned = [
            _identified_node(node, f"updated label for {snapshot['identifier']}")
            for node in _connection_nodes(
                issue.get("labels"), f"updated labels for {snapshot['identifier']}"
            )
        ]
        if any(label["name"].casefold() == REVIEW_LABEL.casefold() for label in returned):
            raise RepairDispatchError(f"Linear did not remove {REVIEW_LABEL} from {snapshot['identifier']}")
        if snapshot["removed_labels"]:
            expected = {label["id"] for label in snapshot["retained_labels"]}
            if {label["id"] for label in returned} != expected:
                raise RepairDispatchError(
                    f"Linear changed labels other than {REVIEW_LABEL} on {snapshot['identifier']}"
                )


def _base_result(status: str, classification: str, dry_run: bool) -> dict[str, Any]:
    return {
        "schema": RESULT_SCHEMA,
        "status": status,
        "ok": True,
        "classification": classification,
        "dry_run": bool(dry_run),
        "mutated": False,
    }


def dispatch_task(
    task: dict[str, Any],
    *,
    api_key: str | None = None,
    transport: Transport | None = None,
    opener: Callable[..., Any] | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate a repair task and apply its bounded Linear mutations."""
    classification = _classification(task)
    if classification not in SUPPORTED_CLASSIFICATIONS:
        result = _base_result("skipped", classification, dry_run)
        result.update(
            {
                "reason": "unsupported-classification",
                "action": "none",
                "issues": [],
            }
        )
        return result

    issue_identifiers = _issues(task)
    if not issue_identifiers:
        result = _base_result("skipped", classification, dry_run)
        result.update({"reason": "no-issues", "action": "none", "issues": []})
        return result

    action = _action(task, classification, issue_identifiers)
    comment_body = build_comment(action)
    has_injected_transport = transport is not None or opener is not None
    if not has_injected_transport and not (api_key and api_key.strip()):
        if not dry_run:
            raise RepairDispatchError("LINEAR_API_KEY is required for Linear repair dispatch")
        # A dry-run remains useful for checking a task on a host where the
        # coordinator credential is deliberately unavailable.  It makes no
        # Linear reads or writes in that mode.
        result = _base_result("dry-run", classification, True)
        result.update(
            {
                "action": "would-reopen",
                "linear_validated": False,
                "cycle_id": action["cycle_id"],
                "attempt": action["attempt"],
                "comment_body": comment_body,
                "issues": [
                    {"identifier": identifier, "action": "would-reopen"}
                    for identifier in issue_identifiers
                ],
            }
        )
        return result

    client = LinearClient(api_key or "", transport=transport, opener=opener)

    # Resolve every issue before the first mutation so an identifier, team
    # state, or label-shape mismatch cannot leave a partially dispatched set.
    snapshots = [_issue_snapshot(client, identifier) for identifier in issue_identifiers]
    if dry_run:
        result = _base_result("dry-run", classification, True)
        result.update(
            {
                "action": "would-reopen",
                "linear_validated": True,
                "cycle_id": action["cycle_id"],
                "attempt": action["attempt"],
                "comment_body": comment_body,
                "issues": [
                    {
                        "identifier": item["identifier"],
                        "issue_id": item["issue_id"],
                        "from_state": item["from_state"],
                        "to_state": item["target_state"]["name"],
                        "removed_labels": [label["name"] for label in item["removed_labels"]],
                    }
                    for item in snapshots
                ],
            }
        )
        return result

    completed = []
    for snapshot in snapshots:
        comment = _create_comment(client, snapshot["issue_id"], comment_body)
        _update_issue(client, snapshot)
        completed.append(
            {
                "identifier": snapshot["identifier"],
                "issue_id": snapshot["issue_id"],
                "from_state": snapshot["from_state"],
                "to_state": snapshot["target_state"]["name"],
                "removed_labels": [label["name"] for label in snapshot["removed_labels"]],
                **comment,
            }
        )
    result = _base_result("ok", classification, False)
    result.update(
        {
            "action": "reopened",
            "mutated": True,
            "cycle_id": action["cycle_id"],
            "attempt": action["attempt"],
            "issues": completed,
        }
    )
    return result


# A short alias is convenient for embedders and keeps the transport injectable.
dispatch = dispatch_task


def main(
    argv: Sequence[str] | str | None = None,
    *,
    transport: Transport | None = None,
    opener: Callable[..., Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", help="path to symphony.repair-task.v1 JSON")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="validate the task and Linear state without posting or updating",
    )
    if argv is None:
        args = parser.parse_args()
    elif isinstance(argv, (str, Path)):
        args = parser.parse_args([str(argv)])
    else:
        args = parser.parse_args([str(item) for item in argv])

    environment = os.environ if env is None else env
    try:
        task = load_repair_task(args.task)
        result = dispatch_task(
            task,
            api_key=environment.get("LINEAR_API_KEY"),
            transport=transport,
            opener=opener,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        result = {
            "schema": RESULT_SCHEMA,
            "status": "error",
            "ok": False,
            "error": str(exc),
        }
        print(json.dumps(result, indent=2, sort_keys=True))
        return 1

    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())