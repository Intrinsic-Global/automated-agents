#!/usr/bin/env python3
"""Deterministic safety checks for the routine automatic-staging path."""
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest


GATE = Path(__file__).resolve().parents[1] / 'symphony-stage-reviewed.py'
SPEC = importlib.util.spec_from_file_location('symphony_stage_reviewed_test', GATE)
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)


class EligibilityStub:
    def __init__(self, state_path):
        self._state_path = state_path

    def state_path(self, _issue):
        return self._state_path


class AutomaticStagingTests(unittest.TestCase):
    def test_automatic_qualification_is_single_candidate_only(self):
        with self.assertRaisesRegex(RuntimeError, 'one exact reviewed candidate'):
            gate.qualify_pending('prf', ['PRO-1', 'PRO-2'], automatic=True)

    def test_automatic_staging_rejects_missing_linear_dependency_receipts(self):
        original = gate.eligibility
        with tempfile.TemporaryDirectory() as directory:
            gate.eligibility = EligibilityStub(Path(directory) / 'missing-state.json')
            try:
                with self.assertRaisesRegex(RuntimeError, 'Eligibility state is missing'):
                    gate.stage_eligibility('PRO-1', 'a' * 40, require_receipts=True)
            finally:
                gate.eligibility = original

    def test_profile_classifier_loads_only_the_configured_policy_root(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module = root / 'src/prf_dev/qualification.py'
            module.parent.mkdir(parents=True)
            (root / 'policies').mkdir()
            (root / 'policies/qualification-profiles.v1.json').write_text('{}')
            module.write_text(
                'import hashlib, json\n'
                'def load_policy(path):\n'
                ' raw=path.read_bytes(); return json.loads(raw), hashlib.sha256(raw).hexdigest()\n'
                'def classify_paths(paths, policy):\n'
                ' return {"profile_id":"routine-source", "automated_source_staging":True, "changed_paths":sorted(paths)}\n'
            )
            result = gate.candidate_qualification_profile(
                {'qualification_policy_root': directory}, ['src/example.clj'])
            self.assertEqual('routine-source', result['profile_id'])
            self.assertEqual(['src/example.clj'], result['changed_paths'])
            self.assertEqual(64, len(result['policy_sha256']))

    def test_missing_policy_root_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, 'separately configured qualification policy root'):
            gate.candidate_qualification_profile({}, ['src/example.clj'])


if __name__ == '__main__':
    unittest.main()
