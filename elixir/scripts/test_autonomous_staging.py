#!/usr/bin/env python3
"""Deterministic safety checks for the routine automatic-staging path."""
import importlib.util
import json
import os
import hashlib
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch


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

    def test_routine_execution_record_binds_actual_runner_and_masks_environment(self):
        bwrap = shutil.which('bwrap')
        if bwrap is None:
            self.skipTest('bwrap is unavailable')
        with tempfile.TemporaryDirectory(prefix='symphony-execution-test-') as raw:
            root = Path(raw)
            workspace = root / 'candidate'
            workspace.mkdir()
            key = root / 'stager.key'
            key.write_text('private fixture\n')
            key.chmod(0o600)
            with patch.dict(os.environ, {'SYMPHONY_TEST_SECRET': 'top-secret'}):
                command = ['/bin/sh', '-c', f'test -z "$SYMPHONY_TEST_SECRET" && test ! -s {key} && printf isolated-pass']
                output = gate._run_isolated(
                    command,
                    workspace, [str(key)],
                )
            self.assertEqual(0, output['exit_code'])
            self.assertIn('isolated-pass', output['output'])
            self.assertEqual(command, output['configured_argv'])
            self.assertEqual(['/run/symphony-tools/command', *command[1:]], output['argv'])
            self.assertIn('--unshare-net', output['runner_argv'])
            self.assertIn('--tmpfs /home', ' '.join(output['runner_argv']))
            self.assertIn(str(workspace.resolve()), output['runner_argv'])
            self.assertIn('/workspace', output['runner_argv'])
            self.assertIn(str(key.resolve()), output['masked_signer_keys'])
            run_dir = root / 'evidence'
            run_dir.mkdir(mode=0o700)
            receipt = gate._record_execution(run_dir, 0, output, 'a' * 40, 'a' * 40)
            artifact = json.loads(Path(receipt['ref']).read_text())
            self.assertEqual('symphony.command-execution.v1', artifact['schema'])
            self.assertEqual(hashlib.sha256(Path(receipt['ref']).read_bytes()).hexdigest(), receipt['sha256'])
            self.assertEqual('passed', receipt['status'])

    def test_routine_mode_requires_separate_signers_and_enabled_host_config(self):
        with patch.dict(os.environ, {'PRF_DEV_ROUTINE_SIGNING_ENABLED': '0'}, clear=False):
            with self.assertRaisesRegex(RuntimeError, 'requires PRF_DEV_ROUTINE_SIGNING_ENABLED=1'):
                gate._routine_signing_config()


if __name__ == '__main__':
    unittest.main()
