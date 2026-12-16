"""Focused tests for the optional integration-coordinator section of agents-status."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().with_name("agents-status.py")
SPEC = importlib.util.spec_from_file_location("agents_status", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
agents_status = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(agents_status)

SCHEMA = "symphony.integration-coordinator-cycle.v1"


def write_cycle(root: Path, cycle_id: str, **overrides) -> Path:
    document = {
        "schema": SCHEMA,
        "cycle_id": cycle_id,
        "phase": "prepared",
        "status": "dry-run",
        "blocked_phase": None,
        "blockers": [],
        "candidate_ids": ["candidate-a"],
        "selected_candidate_ids": ["candidate-a"],
        "issues": ["PRO-1"],
        "review_issue": None,
        "created_at": 1_000,
        "updated_at": 2_000,
    }
    document.update(overrides)
    path = root / f"{cycle_id}.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


class AgentsStatusCoordinatorTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        self.temporary.cleanup()

    def test_existing_markdown_has_no_coordinator_section_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(agents_status.coordinator_root())
        output = agents_status.markdown([], Path("/logs"))
        self.assertNotIn("Integration coordinator", output)
        self.assertTrue(output.endswith("Refresh with `./scripts/agents-status`.\n"))

    def test_missing_or_unrelated_state_is_ignored(self):
        with patch.dict(
            os.environ,
            {"SYMPHONY_COORDINATOR_ROOT": str(self.root / "missing")},
            clear=True,
        ):
            self.assertIsNone(agents_status.coordinator_root())

        (self.root / "broken.json").write_text("not json", encoding="utf-8")
        (self.root / "binary.json").write_bytes(b"\xff\xfe\x00")
        (self.root / "other.json").write_text(
            json.dumps({"schema": "other.v1", "status": "ignored"}), encoding="utf-8"
        )
        self.assertEqual([], agents_status.collect_coordinator_cycles(self.root))
        self.assertIsNone(agents_status.coordinator_status(self.root))

    def test_newest_active_cycle_is_selected(self):
        write_cycle(
            self.root,
            "cycle-recorded-newer",
            phase="recorded",
            status="complete",
            updated_at=9_000,
        )
        write_cycle(self.root, "cycle-active-old", phase="validated", updated_at=3_000)
        write_cycle(
            self.root,
            "cycle-active-new",
            phase="awaiting-promotion",
            status="waiting",
            updated_at=8_000,
        )

        status = agents_status.coordinator_status(self.root)

        assert status is not None
        self.assertEqual("cycle-active-new", status["cycle_id"])
        self.assertEqual("awaiting-promotion", status["phase"])
        self.assertEqual("waiting", status["status"])
        self.assertEqual(3, status["cycle_count"])
        self.assertEqual(2, status["active_cycle_count"])

    def test_throughput_counts_promotions_and_accepted_candidates_separately(self):
        now = int(time.time())
        write_cycle(
            self.root,
            "cycle-today",
            phase="recorded",
            status="complete",
            selected_candidate_ids=["candidate-a", "candidate-b"],
            updated_at=now,
        )
        write_cycle(
            self.root,
            "cycle-yesterday",
            phase="recorded",
            status="complete",
            selected_candidate_ids=["candidate-c"],
            updated_at=now - 86_400,
        )
        write_cycle(self.root, "cycle-active", phase="validated", updated_at=now - 10)

        status = agents_status.coordinator_status(self.root)
        assert status is not None
        self.assertEqual(
            {
                "promotions_today": 1,
                "accepted_candidates_today": 2,
                "daily_target": 12,
            },
            status["throughput"],
        )
        output = agents_status.markdown([], Path("/logs"), status)
        self.assertIn("integrated today 1/12 promotions (2 candidates)", output)

    def test_compact_markdown_includes_cycle_identity_and_blockers(self):
        write_cycle(
            self.root,
            "cycle-blocked",
            phase="blocked",
            status="blocked",
            blocked_phase="validate",
            blockers=["bb backstop failed", "missing evidence"],
            issues=["PRO-1", "PRO-2", "PRO-3", "PRO-4", "PRO-5"],
            review_issue="PRO-9",
            updated_at=2_000,
        )
        status = agents_status.coordinator_status(self.root)
        output = agents_status.markdown([], Path("/logs"), status)

        self.assertIn("## Integration coordinator", output)
        self.assertIn("`cycle-blocked`", output)
        self.assertIn("phase `blocked (validate)`", output)
        self.assertIn("review `PRO-9`", output)
        self.assertIn("issues PRO-1, PRO-2, PRO-3, PRO-4 +1", output)
        self.assertIn("Blockers: bb backstop failed, missing evidence", output)
        self.assertTrue(output.endswith("Refresh with `./scripts/agents-status`.\n"))

    def test_json_output_adds_coordinator_only_when_state_exists(self):
        argv = ["agents-status.py", "--logs-root", str(self.root / "logs"), "--json"]
        with patch.dict(os.environ, {}, clear=True), patch.object(sys, "argv", argv):
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(0, agents_status.main())
        self.assertNotIn("coordinator", json.loads(stdout.getvalue()))

        write_cycle(self.root, "cycle-json", phase="validated", status="ok")
        with patch.dict(
            os.environ,
            {"SYMPHONY_COORDINATOR_ROOT": str(self.root)},
            clear=True,
        ), patch.object(sys, "argv", argv):
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(0, agents_status.main())
        payload = json.loads(stdout.getvalue())
        self.assertEqual("cycle-json", payload["coordinator"]["cycle_id"])
        self.assertEqual("validated", payload["coordinator"]["phase"])
        self.assertEqual("ok", payload["coordinator"]["status"])
        self.assertIn("updated_at", payload["coordinator"])

    def test_json_output_keeps_existing_agents_shape(self):
        argv = ["agents-status.py", "--logs-root", str(self.root / "logs"), "--json"]
        with patch.dict(os.environ, {}, clear=True), patch.object(sys, "argv", argv):
            with contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(0, agents_status.main())
        payload = json.loads(stdout.getvalue())
        self.assertEqual(["logs_root", "agents"], list(payload))
        self.assertEqual([], payload["agents"])
        self.assertTrue(re.fullmatch(r"/.*/logs", payload["logs_root"]))


if __name__ == "__main__":
    unittest.main()