#!/usr/bin/env python3
"""Audited revert commit for a prior Symphony staging admission.

Creates a new commit on the configured staging bookmark that restores the
pre-integration tree. It never rewrites published history and never touches
Linear, deployments or external services.

Usage: symphony-stage-revert.py INTEGRATION_RESULT.json --reason "why"
Requires SYMPHONY_REPO_CONFIG when the admission used a repo-scoped config.
"""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent / 'scripts'))
from local_env import load_local_env
from repo_config import resolve_repo_name
from symphony_staging_lock import staging_lock as staging_lock_for_root

load_local_env()

CODE_ROOT = Path(os.environ.get('SYMPHONY_WORKSPACES_ROOT', str(Path.home() / '.local/share/symphony/workspaces'))).expanduser()
STAGE_ROOT = CODE_ROOT / 'staging-integrations'
RE_SHA = re.compile(r'^[0-9a-f]{40}$')


def run(argv, cwd=None):
    p = subprocess.run([str(a) for a in argv], cwd=cwd, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if p.returncode:
        raise RuntimeError(f"{argv[0]} failed ({p.returncode}): {p.stdout[-900:]}")
    return p.stdout.strip()


def jj(repo, *args):
    return run(['jj', '--ignore-working-copy', '-R', str(repo), *args])


def commit_tree(repo, rev):
    return run(['git', '-C', str(repo), 'rev-parse', f'{rev}^{{tree}}'])


def jj_commit(repo, rev):
    out = jj(repo, 'log', '--no-graph', '-r', rev, '-T', 'commit_id')
    if not RE_SHA.fullmatch(out):
        raise RuntimeError('Ambiguous/missing revision: ' + rev)
    return out


def load_config():
    path = Path(os.environ.get('SYMPHONY_REPO_CONFIG') or (Path(__file__).resolve().parent / 'symphony-repos.json')).expanduser()
    document = json.loads(os.path.expandvars(path.read_text(encoding='utf-8')))
    if document.get('schema') != 'symphony-repo-scopes.v1':
        raise RuntimeError('Unsupported repo config schema')
    return document


def read_json(path, label):
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(f'{label} is missing or unsafe: {path}')
    return json.loads(path.read_text(encoding='utf-8'))


def atomic_write_json(path, document):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f'.{path.name}.', dir=str(path.parent))
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            stream.write(json.dumps(document, indent=2) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def result_record(intent):
    return {
        'schema': 'symphony-stage-revert.v1',
        'issue': intent['issue'],
        'repo': intent['repo'],
        'staging_bookmark': intent['staging_bookmark'],
        'integration_tip': intent['integration_tip'],
        'pre_integration_tip': intent['pre_integration_tip'],
        'revert_commit': intent['revert_commit'],
        'revert_tree': intent['revert_tree'],
        'reason': intent['reason'],
        'created_at': intent.get('created_at') or time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'workspace': intent['workspace'],
    }


def finalize_revert(intent, result_path):
    record = result_record(intent)
    if result_path.exists():
        if result_path.is_symlink():
            raise RuntimeError('Revert result must not be a symlink: ' + str(result_path))
        existing = json.loads(result_path.read_text(encoding='utf-8'))
        if existing.get('revert_commit') != record['revert_commit']:
            raise RuntimeError('Existing revert result does not match the recovery intent')
    else:
        atomic_write_json(result_path, record)
    intent['state'] = 'completed'
    intent['completed_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    atomic_write_json(intent['intent_path'], intent)
    print(json.dumps(record, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('result')
    parser.add_argument('--reason', required=True)
    args = parser.parse_args()
    result_path = Path(args.result).resolve()
    result = read_json(result_path, 'Integration result')
    issue = result['issue']
    config = load_config()
    repo_name = resolve_repo_name(config, issue)
    if not repo_name:
        raise RuntimeError('No repository scope for ' + issue)
    cfg = config['repos'][repo_name]
    repo = Path(cfg['jj_repo']).expanduser().resolve()
    staging = result.get('staging_bookmark') or cfg['staging_bookmark']
    old = result['old_staging_sha']
    new = result['new_staging_sha']
    if not RE_SHA.fullmatch(old) or not RE_SHA.fullmatch(new):
        raise RuntimeError('Invalid integration-result SHAs')
    old_tree = commit_tree(repo, old)
    intent_path = result_path.with_name('revert-intent.json')

    with staging_lock_for_root(STAGE_ROOT, repo_name, staging):
        current = jj_commit(repo, staging)
        intent = None
        if intent_path.is_file() or intent_path.is_symlink():
            intent = read_json(intent_path, 'Revert recovery intent')
            expected = {
                'issue': issue,
                'repo': repo_name,
                'staging_bookmark': staging,
                'integration_tip': new,
                'pre_integration_tip': old,
            }
            if any(intent.get(key) != value for key, value in expected.items()):
                raise RuntimeError('Revert recovery intent does not match this integration result')
            intent['intent_path'] = str(intent_path)
        elif current == new:
            target = STAGE_ROOT / f'{issue}-{new[:12]}-revert-{int(time.time())}'
            intent = {
                'schema': 'symphony-stage-revert-intent.v1',
                'state': 'prepared',
                'issue': issue,
                'repo': repo_name,
                'staging_bookmark': staging,
                'integration_tip': new,
                'pre_integration_tip': old,
                'workspace': str(target),
                'reason': args.reason,
                'created_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                'intent_path': str(intent_path),
            }
            atomic_write_json(intent_path, intent)
        elif result_path.with_name('revert-result.json').is_file():
            prior = read_json(result_path.with_name('revert-result.json'), 'Prior revert result')
            if prior.get('revert_commit') == current:
                print(json.dumps(prior, indent=2))
                return
            raise RuntimeError(
                f'Staging tip {current} is not the recorded integration tip {new}; refusing stale revert')
        else:
            raise RuntimeError(
                f'Staging tip {current} is not the recorded integration tip {new}; refusing stale revert')

        if intent.get('revert_commit'):
            if current == intent['revert_commit']:
                finalize_revert(intent, result_path.with_name('revert-result.json'))
                return
            if current != new:
                raise RuntimeError(
                    f'Staging tip {current} is not the recorded integration tip {new}; refusing stale revert')
            revert = intent['revert_commit']
            target = Path(intent['workspace'])
        else:
            target = Path(intent['workspace'])
            if not target.is_dir():
                workspace = f'symphony-revert-{issue.lower()}-{new[:12]}'
                run(['jj', '-R', str(repo), 'workspace', 'add', '--name', workspace,
                     '--revision', new, '--message',
                     f'Revert {issue} integration {new} ({args.reason})', str(target)])
            run(['jj', '-R', str(target), 'restore', '--from', old])
            run(['jj', '-R', str(target), 'commit', '-m',
                 f'Revert {issue} integration {new} ({args.reason})'])
            revert = jj_commit(target, '@-')
            revert_tree = commit_tree(repo, revert)
            if revert_tree != old_tree:
                raise RuntimeError('Revert tree does not match the pre-integration tree')
            intent['revert_commit'] = revert
            intent['revert_tree'] = revert_tree
            atomic_write_json(intent_path, intent)

        if jj(target, 'log', '--no-graph', '-r',
              f'({new}) & ancestors({revert})', '-T', 'commit_id') != new:
            raise RuntimeError('Revert is not a descendant of the integration tip')
        if jj_commit(repo, staging) != new:
            raise RuntimeError('Staging advanced concurrently; refusing to overwrite it')
        jj(target, 'bookmark', 'set', '--revision', revert, staging)
        if jj_commit(repo, staging) != revert:
            raise RuntimeError('Staging bookmark did not move to the revert commit')
        intent['state'] = 'staged'
        atomic_write_json(intent_path, intent)
        finalize_revert(intent, result_path.with_name('revert-result.json'))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        sys.exit('Revert blocked: ' + str(exc))