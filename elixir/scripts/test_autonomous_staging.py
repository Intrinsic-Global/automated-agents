#!/usr/bin/env python3
"""Deterministic safety checks for the routine automatic-staging path."""
import importlib.util
import json
import os
import hashlib
from pathlib import Path
import shutil
import subprocess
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
            policy = root / 'policies/qualification-profiles.v1.json'
            policy.write_text('{}')
            module.write_text(
                'import hashlib, json\n'
                'def load_policy(path):\n'
                ' raw=path.read_bytes(); return json.loads(raw), hashlib.sha256(raw).hexdigest()\n'
                'def classify_paths(paths, policy):\n'
                ' return {"profile_id":"routine-source", "automated_source_staging":True, "changed_paths":sorted(paths)}\n'
            )
            result = gate.candidate_qualification_profile(
                {
                    'qualification_policy_root': directory,
                    'qualification_policy_module_sha256': hashlib.sha256(module.read_bytes()).hexdigest(),
                    'qualification_policy_sha256': hashlib.sha256(policy.read_bytes()).hexdigest(),
                },
                ['src/example.clj'],
            )
            self.assertEqual('routine-source', result['profile_id'])
            self.assertEqual(['src/example.clj'], result['changed_paths'])
            self.assertEqual(64, len(result['policy_sha256']))

    def test_profile_classifier_rejects_tampered_module(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module = root / 'src/prf_dev/qualification.py'
            module.parent.mkdir(parents=True)
            (root / 'policies').mkdir()
            policy = root / 'policies/qualification-profiles.v1.json'
            policy.write_text('{}')
            module.write_text('raise RuntimeError("must not execute")\n')
            with self.assertRaisesRegex(RuntimeError, 'module differs from its configured digest'):
                gate.candidate_qualification_profile(
                    {
                        'qualification_policy_root': directory,
                        'qualification_policy_module_sha256': '0' * 64,
                        'qualification_policy_sha256': hashlib.sha256(policy.read_bytes()).hexdigest(),
                    },
                    ['src/example.clj'],
                )

    def test_missing_policy_root_fails_closed(self):
        with self.assertRaisesRegex(RuntimeError, 'separately configured qualification policy root'):
            gate.candidate_qualification_profile({}, ['src/example.clj'])

    def test_isolated_execution_fails_closed_without_workspace_mountpoint(self):
        if Path('/workspace').is_dir():
            self.skipTest('host has a /workspace mountpoint')
        if shutil.which('bwrap') is None:
            self.skipTest('bwrap is unavailable')
        with tempfile.TemporaryDirectory() as directory:
            workspace = Path(directory) / 'candidate'
            workspace.mkdir()
            with self.assertRaisesRegex(RuntimeError, 'requires a host /workspace mountpoint'):
                gate._run_isolated(['/bin/sh', '-c', 'true'], workspace, [])

    @unittest.skipUnless(Path('/workspace').is_dir(), 'requires the host /workspace mountpoint')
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

    def _exercise_auto_process(self, profile):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            issue = 'PRO-1'
            candidate = 'a' * 40
            base = 'b' * 40
            reviewer = root / 'reviewer' / issue
            reviewer.mkdir(parents=True)
            decision = reviewer / 'review-decision.json'
            decision.write_text(json.dumps({
                'schema': 'symphony-pilot-review-decision.v1',
                'issue': issue,
                'verdict': 'approved',
                'candidate_sha': candidate,
                'base_sha': base,
                'reviewed_tests': ['bb backstop:fast'],
                'finding': 'A substantive independent review finding.',
            }))
            producer = root / 'producer' / issue
            (producer / '.git').mkdir(parents=True)
            repo = root / 'repo'
            (repo / '.jj').mkdir(parents=True)
            config = {
                'name': 'prf',
                'producer_root': str(root / 'producer'),
                'reviewer_root': str(root / 'reviewer'),
                'jj_repo': str(repo),
                'staging_bookmark': 'symphony-staging',
                'bookmark_prefix': 'symphony/',
                'scopes': {issue: ['src/']},
                'validation': [['bb', 'validate']],
                'candidate_validation': [['bb', 'backstop:fast']],
                'format_command': ['bb', 'fmt'],
                'auto_qualify_single_candidate': True,
            }

            def fake_run(argv, **kwargs):
                if 'rev-parse' in argv:
                    return candidate
                if 'merge-base' in argv:
                    return ''
                if 'diff' in argv:
                    return 'src/example.clj'
                raise AssertionError(f'unexpected host command: {argv!r}')

            def fake_jj(repo, *args, **kwargs):
                if args and args[0] == 'log':
                    revision_expr = args[3] if len(args) > 3 else ''
                    if f'({base}) & ancestors(symphony-staging)' in revision_expr:
                        return base
                    return ''
                return ''

            def fake_jj_commit(repo, revision):
                if revision == 'symphony-staging':
                    return base
                return candidate

            stage_root = root / 'staging-integrations'
            with patch.object(gate, 'STAGE_ROOT', stage_root), \
                    patch.object(gate, 'REPO_CONFIG_PATH', str(root / 'symphony-repos.json')), \
                    patch.object(gate, 'resolve_repo', return_value=config), \
                    patch.object(gate, 'candidate_qualification_profile', return_value=profile), \
                    patch.object(gate, 'git_stack', return_value=[{'sha': candidate, 'subject': 'candidate'}]), \
                    patch.object(gate, 'run', side_effect=fake_run) as run_mock, \
                    patch.object(gate, 'jj', side_effect=fake_jj), \
                    patch.object(gate, 'linear_issue', return_value={'id': 'linear-id', 'state': {'name': 'In Review'}}), \
                    patch.object(gate, 'claim_review', return_value=True), \
                    patch.object(gate, 'linear_comment'), \
                    patch.object(gate, 'stage_eligibility', return_value={'status': 'eligible'}), \
                    patch.object(gate, 'jj_commit', side_effect=fake_jj_commit), \
                    patch.object(gate, 'qualify_pending') as qualify_mock:
                gate.process(decision)
            pending = list((stage_root / 'pending' / 'prf').glob('*.json'))
            self.assertEqual(1, len(pending))
            record = json.loads(pending[0].read_text())
            self.assertEqual(candidate, record['candidate_sha'])
            self.assertEqual(profile, record['qualification_profile'])
            self.assertFalse(any('bb' in call.args[0] for call in run_mock.call_args_list))
            return qualify_mock

    def test_automatic_process_queues_before_isolated_qualification(self):
        qualify = self._exercise_auto_process({
            'profile_id': 'routine-source',
            'automated_source_staging': True,
        })
        self.assertTrue(qualify.call_args.kwargs['automatic'])
        self.assertIsNotNone(qualify.call_args.kwargs['held_lock'])

    def test_non_automated_profile_queues_for_manual_batch_instead_of_blocking(self):
        qualify = self._exercise_auto_process({
            'profile_id': 'qualification-policy',
            'automated_source_staging': False,
        })
        qualify.assert_not_called()

    def test_private_record_dir_allows_multiple_runs_for_one_issue(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'records'
            candidate_a = 'a' * 40
            candidate_b = 'b' * 40
            first = gate._private_record_dir(root, 'PRO-1', candidate_a, 'run-1')
            second = gate._private_record_dir(root, 'PRO-1', candidate_a, 'run-2')
            third = gate._private_record_dir(root, 'PRO-1', candidate_b, 'run-3')
            self.assertNotEqual(first, second)
            self.assertNotEqual(first.parent, third)
            self.assertTrue(second.is_dir())
            with self.assertRaises(FileExistsError):
                gate._private_record_dir(root, 'PRO-1', candidate_a, 'run-1')

    def test_non_home_signer_key_is_explicitly_masked(self):
        with tempfile.TemporaryDirectory(prefix='symphony-mask-test-') as raw:
            root = Path(raw)
            workspace = root / 'candidate'
            workspace.mkdir()
            key = root / 'stager.key'
            key.write_text('private fixture\n')
            key.chmod(0o600)
            completed = subprocess.CompletedProcess([], 0)
            with patch.dict(os.environ, {'HOME': str(root)}), \
                    patch.object(gate.Path, 'is_dir', return_value=True), \
                    patch.object(gate.subprocess, 'run', return_value=completed) as run_mock:
                output = gate._run_isolated(['/bin/sh', '-c', 'true'], workspace, [str(key)])
            runner = run_mock.call_args.args[0]
            self.assertIn(str(key.resolve()), runner)
            index = runner.index(str(key.resolve()))
            self.assertEqual(['--ro-bind', '/dev/null', str(key.resolve())], runner[index - 2:index + 1])
            self.assertEqual(0, output['exit_code'])

    def test_held_staging_lock_is_not_reacquired(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(gate, 'STAGE_ROOT', Path(directory)):
                with gate.staging_lock('prf', 'symphony-staging') as lock:
                    with gate.staging_lock('prf', 'symphony-staging', held_lock=lock):
                        pass

    def test_routine_mode_requires_separate_signers_and_enabled_host_config(self):
        with patch.dict(os.environ, {'PRF_DEV_ROUTINE_SIGNING_ENABLED': '0'}, clear=False):
            with self.assertRaisesRegex(RuntimeError, 'requires PRF_DEV_ROUTINE_SIGNING_ENABLED=1'):
                gate._routine_signing_config()


if __name__ == '__main__':
    unittest.main()