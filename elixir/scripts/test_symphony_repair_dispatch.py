#!/usr/bin/env python3
"""Tests for the bounded Symphony repair dispatcher."""
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout

import symphony_repair_dispatch as dispatcher


PILOT = {"id": "label-pilot", "name": "symphony-pilot"}
REVIEW = {"id": "label-review", "name": "symphony-pilot-review"}
OTHER = {"id": "label-other", "name": "needs-triage"}
IN_PROGRESS = {"id": "state-progress", "name": "In Progress", "type": "started"}
TODO = {"id": "state-todo", "name": "Todo", "type": "unstarted"}
IN_REVIEW = {"id": "state-review", "name": "In Review", "type": "started"}


def make_task(**overrides):
    task = {
        "schema": "symphony.repair-task.v1",
        "cycle_id": "cycle-abc123",
        "classification": "qualification-failure",
        "phase": "validate",
        "issues": ["PRO-1"],
        "candidate_ids": ["candidate-a"],
        "review_issue": None,
        "findings": ["bb validate exited 1", "exact evidence is missing"],
        "attempt": 1,
        "max_attempts": 2,
        "claim_boundary": (
            "repair the exact finding with a new candidate; independent review and "
            "requalification are required; never modify qualification policy or self-approve"
        ),
    }
    task.update(overrides)
    return task


def make_issue(
    identifier="PRO-1",
    *,
    issue_id=None,
    state=IN_REVIEW,
    labels=None,
    states=None,
):
    suffix = identifier.split("-")[-1]
    return {
        "id": issue_id or f"issue-{suffix}",
        "identifier": identifier,
        "state": {"id": state["id"], "name": state["name"]},
        "team": {
            "id": "team-1",
            "states": {
                "nodes": copy.deepcopy(states if states is not None else [IN_PROGRESS, TODO, IN_REVIEW]),
                "pageInfo": {"hasNextPage": False},
            },
        },
        "labels": {
            "nodes": copy.deepcopy(labels if labels is not None else [PILOT, REVIEW]),
            "pageInfo": {"hasNextPage": False},
        },
    }


class FakeLinearTransport:
    """In-memory Linear double; records queries and all mutation variables."""

    def __init__(self, issues):
        self.issues = copy.deepcopy(issues)
        self.calls = []
        self.comments = []
        self.updates = []
        self.query_override = None

    @property
    def mutation_count(self):
        return len(self.comments) + len(self.updates)

    def __call__(self, query, variables):
        self.calls.append({"query": query, "variables": copy.deepcopy(variables)})
        if "query SymphonyRepairIssue" in query:
            if self.query_override is not None:
                return copy.deepcopy(self.query_override)
            issue = self.issues.get(variables["id"])
            return {"data": {"issue": copy.deepcopy(issue)}}
        if "commentCreate" in query:
            self.comments.append(copy.deepcopy(variables))
            return {
                "data": {
                    "commentCreate": {
                        "success": True,
                        "comment": {
                            "id": f"comment-{len(self.comments)}",
                            "url": f"https://linear.app/prf/comment/{len(self.comments)}",
                        },
                    }
                }
            }
        if "issueUpdate" in query:
            self.updates.append(copy.deepcopy(variables))
            return {"data": {"issueUpdate": self._update(variables)}}
        raise AssertionError(f"unexpected GraphQL operation: {query}")

    def _update(self, variables):
        issue = next(
            (item for item in self.issues.values() if item["id"] == variables["id"]),
            None,
        )
        if issue is None:
            return {"success": False, "issue": None}
        update = variables["input"]
        states = {item["id"]: item for item in issue["team"]["states"]["nodes"]}
        if update.get("stateId") not in states:
            return {"success": False, "issue": None}
        state = states[update["stateId"]]
        issue["state"] = {"id": state["id"], "name": state["name"]}
        if "labelIds" in update:
            labels = {item["id"]: item for item in issue["labels"]["nodes"]}
            if any(label_id not in labels for label_id in update["labelIds"]):
                return {"success": False, "issue": None}
            issue["labels"]["nodes"] = [copy.deepcopy(labels[item]) for item in update["labelIds"]]
        return {
            "success": True,
            "issue": {
                "id": issue["id"],
                "identifier": issue["identifier"],
                "state": copy.deepcopy(issue["state"]),
                "labels": copy.deepcopy(issue["labels"]),
            },
        }


class RepairDispatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)

    def write_task(self, task, name="repair-task.json"):
        path = self.root / name
        path.write_text(json.dumps(task), encoding="utf-8")
        return path

    def run_main(self, argv, *, transport=None, opener=None, env=None):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = dispatcher.main(argv, transport=transport, opener=opener, env=env)
        return code, json.loads(stdout.getvalue())

    def test_reopens_issue_and_replaces_only_the_review_label(self):
        task = make_task(
            findings=["bb validate exited 1", "line one\nline two"],
            attempt=2,
            cycle_id="cycle-exact",
            claim_boundary="repair only this exact finding; independent review is required",
        )
        transport = FakeLinearTransport(
            {"PRO-1": make_issue(labels=[PILOT, REVIEW, OTHER])}
        )

        result = dispatcher.dispatch_task(task, transport=transport)

        self.assertEqual("ok", result["status"])
        self.assertEqual("reopened", result["action"])
        self.assertTrue(result["mutated"])
        self.assertEqual("PRO-1", result["issues"][0]["identifier"])
        self.assertEqual(1, len(transport.comments))
        comment = transport.comments[0]
        self.assertEqual("issue-1", comment["issueId"])
        self.assertIn("Classification: qualification-failure", comment["body"])
        self.assertIn("Cycle id: cycle-exact", comment["body"])
        self.assertIn("Attempt: 2", comment["body"])
        self.assertIn("- bb validate exited 1", comment["body"])
        self.assertIn("- line one\nline two", comment["body"])
        self.assertIn("Claim boundary: repair only this exact finding", comment["body"])

        self.assertEqual(1, len(transport.updates))
        update = transport.updates[0]
        self.assertEqual("issue-1", update["id"])
        self.assertEqual("state-progress", update["input"]["stateId"])
        self.assertEqual(["label-pilot", "label-other"], update["input"]["labelIds"])
        self.assertEqual(
            ["symphony-pilot", "needs-triage"],
            [item["name"] for item in transport.issues["PRO-1"]["labels"]["nodes"]],
        )
        self.assertFalse(
            any("issueCreate" in call["query"] for call in transport.calls),
            "repair dispatch must never create issues",
        )

    def test_review_label_absent_leaves_label_mutation_untouched(self):
        transport = FakeLinearTransport(
            {"PRO-1": make_issue(labels=[PILOT, OTHER])}
        )

        result = dispatcher.dispatch_task(make_task(), transport=transport)

        self.assertEqual("ok", result["status"])
        self.assertEqual(["label-pilot", "label-other"], [
            item["id"] for item in transport.issues["PRO-1"]["labels"]["nodes"]
        ])
        self.assertNotIn("labelIds", transport.updates[0]["input"])
        self.assertEqual(["symphony-pilot", "needs-triage"], [
            item["name"] for item in transport.issues["PRO-1"]["labels"]["nodes"]
        ])

    def test_todo_is_used_only_when_in_progress_does_not_exist(self):
        transport = FakeLinearTransport(
            {"PRO-1": make_issue(states=[TODO, IN_REVIEW])}
        )

        result = dispatcher.dispatch_task(make_task(), transport=transport)

        self.assertEqual("ok", result["status"])
        self.assertEqual("state-todo", transport.updates[0]["input"]["stateId"])
        self.assertEqual("Todo", result["issues"][0]["to_state"])

    def test_missing_target_states_fail_before_any_mutation(self):
        transport = FakeLinearTransport(
            {"PRO-1": make_issue(states=[IN_REVIEW])}
        )

        with self.assertRaisesRegex(dispatcher.RepairDispatchError, "neither In Progress nor Todo"):
            dispatcher.dispatch_task(make_task(), transport=transport)

        self.assertEqual(0, transport.mutation_count)

    def test_dry_run_queries_and_prints_plan_without_mutating(self):
        path = self.write_task(make_task())
        transport = FakeLinearTransport(
            {"PRO-1": make_issue(labels=[PILOT, REVIEW, OTHER])}
        )

        code, result = self.run_main(
            ["--dry-run", str(path)], transport=transport, env={}
        )

        self.assertEqual(0, code)
        self.assertEqual("dry-run", result["status"])
        self.assertEqual("would-reopen", result["action"])
        self.assertFalse(result["mutated"])
        self.assertTrue(result["linear_validated"])
        self.assertIn("exact evidence is missing", result["comment_body"])
        self.assertEqual(1, len(transport.calls))
        self.assertEqual(0, transport.mutation_count)
        self.assertEqual(["symphony-pilot-review"], result["issues"][0]["removed_labels"])

    def test_dry_run_without_api_key_is_task_only_and_does_not_mutate(self):
        path = self.write_task(make_task(issues=["PRO-1", "PRO-2"]))

        code, result = self.run_main([str(path), "--dry-run"], env={})

        self.assertEqual(0, code)
        self.assertEqual("dry-run", result["status"])
        self.assertFalse(result["linear_validated"])
        self.assertFalse(result["mutated"])
        self.assertEqual(
            ["PRO-1", "PRO-2"],
            [item["identifier"] for item in result["issues"]],
        )

    def test_unsupported_classification_exits_zero_without_api_key_or_mutation(self):
        path = self.write_task(
            make_task(classification="dependency-or-disposition", issues=["PRO-1"])
        )

        code, result = self.run_main([str(path)], env={})

        self.assertEqual(0, code)
        self.assertEqual("skipped", result["status"])
        self.assertEqual("unsupported-classification", result["reason"])
        self.assertFalse(result["mutated"])
        self.assertEqual([], result["issues"])

    def test_no_issues_exits_zero_without_api_key_or_mutation(self):
        path = self.write_task(make_task(issues=[]))

        code, result = self.run_main([str(path)], env={})

        self.assertEqual(0, code)
        self.assertEqual("skipped", result["status"])
        self.assertEqual("no-issues", result["reason"])
        self.assertFalse(result["mutated"])

    def test_no_issues_does_not_require_action_fields(self):
        task = make_task(issues=[])
        del task["findings"]
        del task["claim_boundary"]
        del task["attempt"]
        path = self.write_task(task)

        code, result = self.run_main([str(path)], env={})

        self.assertEqual(0, code)
        self.assertEqual("no-issues", result["reason"])

    def test_malformed_json_fails_closed_with_json_error(self):
        path = self.root / "bad.json"
        path.write_text("{not json", encoding="utf-8")

        code, result = self.run_main([str(path)], env={})

        self.assertEqual(1, code)
        self.assertEqual("error", result["status"])
        self.assertFalse(result["ok"])

    def test_malformed_task_fields_fail_before_transport(self):
        cases = [
            make_task(schema="wrong.schema"),
            make_task(issues=["not-an-issue"]),
            make_task(findings=[]),
            make_task(claim_boundary=""),
            make_task(attempt=0),
            make_task(attempt=3, max_attempts=2),
            make_task(cycle_id=None),
        ]
        for index, task in enumerate(cases):
            with self.subTest(case=index):
                path = self.write_task(task, f"bad-{index}.json")
                transport = FakeLinearTransport({"PRO-1": make_issue()})
                code, result = self.run_main([str(path)], transport=transport, env={})
                self.assertEqual(1, code)
                self.assertEqual("error", result["status"])
                self.assertEqual(0, len(transport.calls))

    def test_api_identifier_mismatch_fails_before_mutation(self):
        transport = FakeLinearTransport({"PRO-1": make_issue()})
        transport.issues["PRO-1"]["identifier"] = "PRO-999"

        with self.assertRaisesRegex(dispatcher.RepairDispatchError, "lookup mismatch"):
            dispatcher.dispatch_task(make_task(), transport=transport)

        self.assertEqual(0, transport.mutation_count)

    def test_graphql_errors_fail_closed(self):
        transport = FakeLinearTransport({"PRO-1": make_issue()})
        transport.query_override = {"errors": [{"message": "denied"}]}

        with self.assertRaisesRegex(dispatcher.RepairDispatchError, "GraphQL rejected"):
            dispatcher.dispatch_task(make_task(), transport=transport)

        self.assertEqual(0, transport.mutation_count)

    def test_multi_issue_preflights_every_issue_before_mutating(self):
        task = make_task(issues=["PRO-1", "PRO-2"])
        transport = FakeLinearTransport(
            {
                "PRO-1": make_issue("PRO-1"),
                "PRO-2": make_issue("PRO-2", states=[IN_REVIEW]),
            }
        )

        with self.assertRaisesRegex(dispatcher.RepairDispatchError, "neither In Progress nor Todo"):
            dispatcher.dispatch_task(task, transport=transport)

        self.assertEqual(2, len(transport.calls))
        self.assertEqual(0, transport.mutation_count)

    def test_multi_issue_reopens_each_issue_once_in_task_order(self):
        task = make_task(issues=["PRO-2", "PRO-1", "PRO-2"])
        transport = FakeLinearTransport(
            {
                "PRO-1": make_issue("PRO-1"),
                "PRO-2": make_issue("PRO-2"),
            }
        )

        result = dispatcher.dispatch_task(task, transport=transport)

        self.assertEqual(["PRO-2", "PRO-1"], [item["identifier"] for item in result["issues"]])
        self.assertEqual(2, len(transport.comments))
        self.assertEqual(2, len(transport.updates))
        self.assertEqual(
            ["issue-2", "issue-1"],
            [item["issueId"] for item in transport.comments],
        )
        for comment in transport.comments:
            self.assertIn("bb validate exited 1", comment["body"])
            self.assertIn("exact evidence is missing", comment["body"])

    def test_missing_api_key_fails_closed_for_actionable_task(self):
        with self.assertRaisesRegex(dispatcher.RepairDispatchError, "LINEAR_API_KEY"):
            dispatcher.dispatch_task(make_task(), api_key=None)

    def test_urllib_client_uses_api_key_and_linear_graphql_endpoint(self):
        captured = {}
        response = io.BytesIO(json.dumps({"data": {"viewer": {"id": "viewer-1"}}}).encode())

        class Opener:
            def __call__(self, request, timeout):
                captured["request"] = request
                captured["timeout"] = timeout
                return response

        client = dispatcher.LinearClient("lin_api_test", timeout=7, opener=Opener())
        data = client.graphql("query Test { viewer { id } }", {"key": "value"})

        self.assertEqual("viewer-1", data["viewer"]["id"])
        request = captured["request"]
        self.assertEqual(dispatcher.LINEAR_GRAPHQL_URL, request.full_url)
        self.assertEqual("lin_api_test", request.get_header("Authorization"))
        self.assertEqual("POST", request.get_method())
        self.assertEqual(
            {"query": "query Test { viewer { id } }", "variables": {"key": "value"}},
            json.loads(request.data.decode()),
        )
        self.assertEqual(7, captured["timeout"])


if __name__ == "__main__":
    unittest.main()