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

    def _exercise_auto_process(self, profile, order=None):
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
            original_pending_write = gate.write_pending_candidate

            def tracked_pending_write(record):
                if order is not None:
                    order.append('pending')
                return original_pending_write(record)

            def tracked_claim(_issue):
                if order is not None:
                    order.append('claim')
                return True

            with patch.object(gate, 'STAGE_ROOT', stage_root), \
                    patch.object(gate, 'REPO_CONFIG_PATH', str(root / 'symphony-repos.json')), \
                    patch.object(gate, 'resolve_repo', return_value=config), \
                    patch.object(gate, 'candidate_qualification_profile', return_value=profile), \
                    patch.object(gate, 'git_stack', return_value=[{'sha': candidate, 'subject': 'candidate'}]), \
                    patch.object(gate, 'run', side_effect=fake_run) as run_mock, \
                    patch.object(gate, 'jj', side_effect=fake_jj), \
                    patch.object(gate, 'linear_issue', return_value={'id': 'linear-id', 'state': {'name': 'In Review'}}), \
                    patch.object(gate, 'write_pending_candidate', side_effect=tracked_pending_write), \
                    patch.object(gate, 'claim_review', side_effect=tracked_claim), \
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

    def test_automatic_process_persists_pending_before_claiming_review(self):
        order = []
        self._exercise_auto_process({
            'profile_id': 'routine-source',
            'automated_source_staging': True,
        }, order=order)
        self.assertEqual(['pending', 'claim'], order)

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

    def test_pending_selection_snapshot_detects_queue_change_under_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pending = root / 'pending' / 'prf'
            pending.mkdir(parents=True)
            selected = pending / ('PRO-1-' + 'a' * 40 + '.json')
            unselected = pending / ('PRO-2-' + 'b' * 40 + '.json')
            selected.write_text(json.dumps({
                'schema': 'symphony-pending-stage.v1',
                'repo': 'prf',
                'issue': 'PRO-1',
                'candidate_sha': 'a' * 40,
            }), encoding='utf-8')
            unselected.write_text(json.dumps({
                'schema': 'symphony-pending-stage.v1',
                'repo': 'prf',
                'issue': 'PRO-2',
                'candidate_sha': 'b' * 40,
            }), encoding='utf-8')
            with patch.object(gate, 'STAGE_ROOT', root):
                before = gate._pending_selection_snapshot('prf', {'PRO-1'})
                self.assertEqual('PRO-1', before[0][0])
                self.assertEqual('a' * 40, before[0][1])
                self.assertEqual(64, len(before[0][2]))
                # A change to an unrelated pending issue must not block the
                # selected candidate.
                unselected.write_text(unselected.read_text().replace('b' * 40, 'c' * 40))
                self.assertEqual(before, gate._pending_selection_snapshot('prf', {'PRO-1'}))
                # Replacing the selected candidate while waiting for the lock
                # must fail the exact-record comparison.
                selected.write_text(selected.read_text().replace('a' * 40, 'd' * 40))
                self.assertNotEqual(before, gate._pending_selection_snapshot('prf', {'PRO-1'}))

    def test_routine_mode_requires_separate_signers_and_enabled_host_config(self):
        with patch.dict(os.environ, {'PRF_DEV_ROUTINE_SIGNING_ENABLED': '0'}, clear=False):
            with self.assertRaisesRegex(RuntimeError, 'requires PRF_DEV_ROUTINE_SIGNING_ENABLED=1'):
                gate._routine_signing_config()

    def _journal_fixture(self, root, state='finalizing', issue='PRO-1',
                         candidate='a' * 40, base='b' * 40,
                         old='1' * 40, new='c' * 40):
        decision_dir = root / 'reviewer' / issue
        decision_dir.mkdir(parents=True, exist_ok=True)
        decision = decision_dir / 'review-decision.json'
        decision.write_text('{}')
        entry = {
            'issue': issue,
            'candidate_sha': candidate,
            'base_sha': base,
            'changed_paths': ['src/example.clj'],
            'candidate_commits': [{'sha': candidate, 'subject': 'candidate'}],
            'reviewed_tests': ['bb test'],
            'decision_path': str(decision),
            'producer': str(root / 'producer' / issue),
            'qualification_profile': None,
            'audit': {'required': False, 'verdict': 'not-run', 'path': None},
            'finalization': {},
        }
        journal = {
            'schema': 'symphony-staging-batch-journal.v1',
            'batch_id': 'batch-test',
            'repo': 'test',
            'staging_bookmark': 'symphony-staging',
            'state': state,
            'old_staging_sha': old,
            'new_staging_sha': new,
            'validated_tree': 'd' * 40,
            'validation': [['/bin/true']],
            'validation_log': str(root / 'validation.log'),
            'execution_receipts': [],
            'routine_attestation': None,
            'batch_record': str(root / 'stage' / 'batch-records' / 'test' / 'batch-test.json'),
            'candidates': [entry],
            'prepared_at': '2026-01-01T00:00:00Z',
        }
        return journal, entry, decision

    def test_atomic_json_write_fsyncs_file_and_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'nested' / 'record.json'
            with patch.object(gate.os, 'fsync', wraps=os.fsync) as fsync_mock, \
                    patch.object(gate.os, 'replace', wraps=os.replace) as replace_mock:
                gate.atomic_write_json(target, {'schema': 'example.v1'})
            self.assertEqual({'schema': 'example.v1'}, json.loads(target.read_text()))
            self.assertGreaterEqual(fsync_mock.call_count, 2)
            replace_mock.assert_called_once()
            self.assertFalse(list(target.parent.glob('*.tmp')))

    def test_prepared_journal_is_written_before_bookmark_and_retry_skips_bookmark(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            issue = 'PRO-1'
            candidate = 'a' * 40
            base = 'b' * 40
            old = '1' * 40
            new = 'c' * 40
            tree = 'd' * 40
            reviewer = root / 'reviewer' / issue
            reviewer.mkdir(parents=True)
            decision = reviewer / 'review-decision.json'
            decision.write_text(json.dumps({
                'schema': 'symphony-pilot-review-decision.v1',
                'issue': issue,
                'verdict': 'approved',
                'candidate_sha': candidate,
                'base_sha': base,
                'reviewed_tests': ['bb test'],
                'finding': 'A substantive independent review finding.',
            }))
            producer = root / 'producer' / issue
            (producer / '.git').mkdir(parents=True)
            repo = root / 'repo'
            (repo / '.jj').mkdir(parents=True)
            config = {
                'schema': 'symphony-repo-scopes.v1',
                'repos': {
                    'test': {
                        'jj_repo': str(repo),
                        'producer_root': str(root / 'producer'),
                        'reviewer_root': str(root / 'reviewer'),
                        'staging_bookmark': 'symphony-staging',
                        'bookmark_prefix': 'symphony/',
                        'validation': [['/bin/true']],
                        'issues': {issue: ['src/']},
                    },
                },
                'issue_repos': {issue: 'test'},
            }
            config_path = root / 'symphony-repos.json'
            config_path.write_text(json.dumps(config))
            pending_record = {
                'schema': 'symphony-pending-stage.v1',
                'issue': issue,
                'repo': 'test',
                'decision_path': str(decision),
                'review_decision_sha256': hashlib.sha256(decision.read_bytes()).hexdigest(),
                'candidate_sha': candidate,
                'base_sha': base,
                'bookmark': 'symphony/PRO-1',
                'producer': str(producer),
                'changed_paths': ['src/example.clj'],
                'qualification_profile': None,
                'candidate_commits': [{'sha': candidate, 'subject': 'candidate'}],
                'reviewed_tests': ['bb test'],
                'staging_tip_at_screen': old,
                'queued_at': '2026-01-01T00:00:00Z',
            }
            pending_dir = root / 'stage' / 'pending' / 'test'
            pending_dir.mkdir(parents=True)
            (pending_dir / f'{issue}-{candidate}.json').write_text(json.dumps(pending_record))
            state = {'bookmark_set': 0, 'journal_states_at_bookmark': []}

            def fake_run(argv, **kwargs):
                argv = [str(part) for part in argv]
                if argv[0] == 'git':
                    if 'rev-parse' in argv:
                        return candidate
                    if 'merge-base' in argv:
                        return ''
                    if 'diff' in argv:
                        return 'src/example.clj'
                if argv[0] == 'jj' and 'workspace' in argv and 'add' in argv:
                    Path(argv[-1]).mkdir(parents=True, exist_ok=True)
                    return ''
                return ''

            def fake_jj(repo_arg, *args, **kwargs):
                if args and args[0] == 'bookmark' and 'set' in args:
                    state['bookmark_set'] += 1
                    journal_dir = root / 'stage' / 'batch-journals' / 'test'
                    state['journal_states_at_bookmark'] = [
                        json.loads(path.read_text())['state']
                        for path in journal_dir.glob('*.json')
                    ]
                    return ''
                if args and args[0] == 'git':
                    return ''
                if args and args[0] == 'log':
                    expression = args[3] if len(args) > 3 else ''
                    if 'conflicts()' in expression:
                        return ''
                    if f'({base}) & ancestors(symphony-staging)' in expression:
                        return base
                    if f'({old}) & ancestors({new})' in expression:
                        return old
                    if f'({new}) & ancestors(symphony-staging)' in expression:
                        return new
                    if 'ancestors(symphony-staging)' in expression:
                        return candidate if state['bookmark_set'] else ''
                    return ''
                return ''

            def fake_jj_commit(repo_arg, revision):
                if revision == 'symphony-staging':
                    return new if state['bookmark_set'] else old
                if revision in {'@', '@-'}:
                    return new
                return candidate

            def fake_staging_receipt(repo_arg, repo_cfg, candidate_sha, base_sha, stack,
                                     old_sha, new_sha, mode, validated_tree, stage_log,
                                     validation, reviewed_tests, audit, profile=None,
                                     execution_receipts=None, routine_attestation=None):
                path = root / 'state' / 'receipts' / f'{issue}-{candidate_sha[:12]}.json'
                receipt = {
                    'issue': issue,
                    'candidate_sha': candidate_sha,
                    'new_staging_sha': new_sha,
                    'receipt_path': str(path),
                }
                gate.atomic_write_json(path, receipt)
                return receipt

            class EligibilityFinalizationStub:
                def state_dir(self):
                    return root / 'state'

                def load_state(self, _issue, _cfg=None, _explicit=None):
                    return {}

                def record_staging(self, *_args, **_kwargs):
                    return None

            patches = [
                patch.object(gate, 'STAGE_ROOT', root / 'stage'),
                patch.object(gate, 'REPO_CONFIG_PATH', str(config_path)),
                patch.object(gate, 'run', side_effect=fake_run),
                patch.object(gate, 'jj', side_effect=fake_jj),
                patch.object(gate, 'jj_commit', side_effect=fake_jj_commit),
                patch.object(gate, 'commit_tree', return_value=tree),
                patch.object(gate, 'jj_op_id', return_value='op-id'),
                patch.object(gate, 'stage_eligibility', return_value={'status': 'eligible'}),
                patch.object(gate, 'maybe_audit', return_value={'required': False, 'verdict': 'not-run', 'path': None}),
                patch.object(gate, 'staging_receipt', side_effect=fake_staging_receipt),
                patch.object(gate, 'eligibility', EligibilityFinalizationStub()),
                patch.object(gate, 'linear_issue_for', return_value={
                    'id': 'linear-id',
                    'state': {'name': 'In Review'},
                    'team': {'states': {'nodes': [{'id': 'done-id', 'name': 'Done'}]}},
                }),
                patch.object(gate, 'linear_comment'),
                patch.object(gate, 'close_parent_children', return_value=[]),
                patch.object(gate, 'graphql', return_value={
                    'issueUpdate': {'success': True, 'issue': {'state': {'name': 'Done'}}},
                }),
            ]
            for active in patches:
                active.start()
            try:
                with patch.object(gate, '_finalize_batch_candidate',
                                  side_effect=RuntimeError('injected finalization fault')):
                    with self.assertRaisesRegex(RuntimeError, 'injected finalization fault'):
                        gate.qualify_pending('test', [issue])
                journals = list((root / 'stage' / 'batch-journals' / 'test').glob('*.json'))
                self.assertEqual(1, len(journals))
                journal = json.loads(journals[0].read_text())
                self.assertEqual('finalizing', journal['state'])
                self.assertEqual(['prepared'], state['journal_states_at_bookmark'])
                self.assertEqual(1, state['bookmark_set'])

                gate.qualify_pending('test', [issue])
                self.assertEqual(1, state['bookmark_set'], 'resume must not move the bookmark again')
                journal = json.loads(journals[0].read_text())
                self.assertEqual('completed', journal['state'])
                result = json.loads((reviewer / 'integration-result.json').read_text())
                self.assertEqual(candidate, result['candidate_sha'])
                self.assertEqual(new, result['new_staging_sha'])
                self.assertFalse((pending_dir / f'{issue}-{candidate}.json').exists())
                gate.qualify_pending('test', [issue])
                self.assertEqual(1, state['bookmark_set'])
                # Crash window: the journal is completed before the pending
                # record is archived. The completed journal must still win.
                gate.write_pending_candidate(pending_record)
                gate.qualify_pending('test', [issue])
                self.assertFalse((pending_dir / f'{issue}-{candidate}.json').exists())
                self.assertEqual(1, state['bookmark_set'])
            finally:
                for active in reversed(patches):
                    active.stop()

    def test_resume_prepared_journal_at_old_tip_reruns_without_finalizing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal, _entry, _decision = self._journal_fixture(root, state='prepared')
            with patch.object(gate, 'STAGE_ROOT', root / 'stage'), \
                    patch.object(gate, 'jj_commit', return_value=journal['old_staging_sha']), \
                    patch.object(gate, '_finalize_batch_candidate') as finalize_mock:
                gate.write_batch_journal(journal)
                result = gate._resume_journal_locked(
                    journal, root / 'repo',
                    {'name': 'test', 'staging_bookmark': 'symphony-staging'}, [], True)
                self.assertEqual('rerun', result['status'])
                finalize_mock.assert_not_called()
                abandoned = (root / 'stage' / 'batch-journals' / 'test'
                             / 'abandoned' / 'batch-test.json')
                self.assertEqual('abandoned', json.loads(abandoned.read_text())['state'])
                self.assertEqual([], gate.load_batch_journals('test', include_completed=True))

    def test_resume_fails_closed_when_qualified_commit_is_not_in_staging(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal, _entry, _decision = self._journal_fixture(root, state='staged')
            with patch.object(gate, 'STAGE_ROOT', root / 'stage'), \
                    patch.object(gate, 'jj_commit', return_value='e' * 40), \
                    patch.object(gate, 'jj', return_value=''), \
                    patch.object(gate, '_finalize_batch_candidate') as finalize_mock:
                gate.write_batch_journal(journal)
                with self.assertRaisesRegex(RuntimeError, 'holding fail-closed'):
                    gate._resume_journal_locked(
                        journal, root / 'repo',
                        {'name': 'test', 'staging_bookmark': 'symphony-staging'}, [], False)
            finalize_mock.assert_not_called()

    def test_finalization_skips_duplicate_comment_and_done_when_receipt_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal, entry, decision = self._journal_fixture(root, state='finalizing')
            receipt_path = root / 'state' / 'receipts' / f"PRO-1-{'a' * 12}.json"
            receipt = {
                'issue': 'PRO-1',
                'candidate_sha': 'a' * 40,
                'new_staging_sha': journal['new_staging_sha'],
                'receipt_path': str(receipt_path),
            }
            gate.atomic_write_json(receipt_path, receipt)
            entry['finalization']['receipt_path'] = str(receipt_path)
            with patch.object(gate, 'STAGE_ROOT', root / 'stage'), \
                    patch.object(gate, 'eligibility', None), \
                    patch.object(gate, 'staging_receipt') as receipt_mock, \
                    patch.object(gate, 'jj', return_value='a' * 40), \
                    patch.object(gate, 'linear_issue_for', return_value={
                        'id': 'linear-id',
                        'state': {'name': 'In Review'},
                        'team': {'states': {'nodes': [{'id': 'done-id', 'name': 'Done'}]}},
                    }), \
                    patch.object(gate, 'linear_comment') as comment_mock, \
                    patch.object(gate, 'close_parent_children', return_value=[]) as children_mock, \
                    patch.object(gate, 'graphql', return_value={
                        'issueUpdate': {'success': True, 'issue': {'state': {'name': 'Done'}}},
                    }) as graphql_mock:
                first = gate._finalize_batch_candidate(
                    journal, entry, root / 'repo',
                    {'name': 'test', 'staging_bookmark': 'symphony-staging'})
                second = gate._finalize_batch_candidate(
                    journal, entry, root / 'repo',
                    {'name': 'test', 'staging_bookmark': 'symphony-staging'})
            self.assertEqual(first['receipt_path'], second['receipt_path'])
            receipt_mock.assert_not_called()
            comment_mock.assert_not_called()
            children_mock.assert_called_once()
            self.assertEqual(1, graphql_mock.call_count)
            self.assertTrue(entry['finalization']['linear_done'])

    def test_finalization_skips_all_linear_writes_when_issue_already_done(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal, entry, _decision = self._journal_fixture(root, state='finalizing')
            with patch.object(gate, 'STAGE_ROOT', root / 'stage'), \
                    patch.object(gate, 'eligibility', None), \
                    patch.object(gate, 'staging_receipt', return_value={
                        'issue': 'PRO-1',
                        'candidate_sha': 'a' * 40,
                        'new_staging_sha': journal['new_staging_sha'],
                        'receipt_path': str(root / 'receipt.json'),
                    }), \
                    patch.object(gate, 'jj', return_value='a' * 40), \
                    patch.object(gate, 'linear_issue_for', return_value={
                        'id': 'linear-id',
                        'state': {'name': 'Done'},
                        'team': {'states': {'nodes': [{'id': 'done-id', 'name': 'Done'}]}},
                    }), \
                    patch.object(gate, 'linear_comment') as comment_mock, \
                    patch.object(gate, 'graphql') as graphql_mock:
                gate._finalize_batch_candidate(
                    journal, entry, root / 'repo',
                    {'name': 'test', 'staging_bookmark': 'symphony-staging'})
            comment_mock.assert_not_called()
            graphql_mock.assert_not_called()
            self.assertEqual('already-done', entry['finalization']['linear_done'])


    def test_process_startup_resumes_journal_without_duplicate_linear_writes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            journal, entry, decision = self._journal_fixture(root, state='finalizing')
            decision.write_text(json.dumps({
                'schema': 'symphony-pilot-review-decision.v1',
                'issue': 'PRO-1',
                'verdict': 'approved',
                'candidate_sha': 'a' * 40,
                'base_sha': 'b' * 40,
                'reviewed_tests': ['bb test'],
                'finding': 'A substantive independent review finding.',
            }))
            receipt_path = root / 'state' / 'receipts' / f"PRO-1-{'a' * 12}.json"
            receipt = {
                'issue': 'PRO-1',
                'candidate_sha': 'a' * 40,
                'new_staging_sha': journal['new_staging_sha'],
                'receipt_path': str(receipt_path),
            }
            gate.atomic_write_json(receipt_path, receipt)
            entry['finalization']['receipt_path'] = str(receipt_path)
            repo = root / 'repo'
            repo.mkdir()
            config = {
                'name': 'test',
                'jj_repo': str(repo),
                'producer_root': str(root / 'producer'),
                'reviewer_root': str(root / 'reviewer'),
                'staging_bookmark': 'symphony-staging',
                'bookmark_prefix': 'symphony/',
                'scopes': {'PRO-1': ['src/']},
            }
            with patch.object(gate, 'STAGE_ROOT', root / 'stage'), \
                    patch.object(gate, 'resolve_repo', return_value=config), \
                    patch.object(gate, 'eligibility', None), \
                    patch.object(gate, 'jj_commit', return_value=journal['new_staging_sha']), \
                    patch.object(gate, 'jj', side_effect=lambda _repo, *args, **kwargs: (
                        journal['old_staging_sha']
                        if f"({journal['old_staging_sha']}) & ancestors({journal['new_staging_sha']})"
                        in (args[3] if len(args) > 3 else '')
                        else 'a' * 40)), \
                    patch.object(gate, 'staging_receipt') as receipt_mock, \
                    patch.object(gate, 'linear_issue_for', return_value={
                        'id': 'linear-id',
                        'state': {'name': 'Done'},
                        'team': {'states': {'nodes': [{'id': 'done-id', 'name': 'Done'}]}},
                    }), \
                    patch.object(gate, 'linear_issue',
                                 side_effect=AssertionError('startup resume must not re-enter staging')), \
                    patch.object(gate, 'linear_comment') as comment_mock, \
                    patch.object(gate, 'close_parent_children') as children_mock, \
                    patch.object(gate, 'graphql') as graphql_mock:
                gate.write_batch_journal(journal)
                gate.process(decision)
                gate.process(decision)
                stored = gate.load_batch_journals('test', include_completed=True)[0]
            self.assertEqual('completed', stored['state'])
            self.assertTrue((decision.with_name('integration-result.json')).is_file())
            receipt_mock.assert_not_called()
            comment_mock.assert_not_called()
            children_mock.assert_not_called()
            graphql_mock.assert_not_called()


if __name__ == '__main__':
    unittest.main()