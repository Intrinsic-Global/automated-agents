#!/usr/bin/env python3
"""Constrained per-issue post-review admission gate, then Linear Done.

Runs only as a Symphony *host-side after_run hook*; never from Codex.
With SYMPHONY_REPO_CONFIG set, the issue's versioned repository scope selects the
JJ repo, producer/reviewer roots, staging bookmark, allowed paths and validation.
Without it, the legacy PRF symphony-staging behavior is preserved.
The gate never modifies GitHub main, publishes, deploys or changes authority.
"""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import types
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent / 'scripts'))
from repo_config import resolve_repo_name
from symphony_staging_lock import staging_lock as _shared_staging_lock
from symphony_staging_lock import staging_lock_path as _shared_staging_lock_path
try:
    import symphony_eligibility as eligibility
except Exception:  # pragma: no cover - the gate must fail closed if preflight is unavailable
    eligibility = None

ISSUE = None
BOOKMARK = None
LABEL = 'symphony-pilot-review'
CODE_ROOT = Path(os.environ.get('SYMPHONY_WORKSPACES_ROOT', str(Path.home() / '.local/share/symphony/workspaces'))).expanduser()
PRODUCER = None
STAGE_ROOT = CODE_ROOT / 'staging-integrations'
RE_SHA = re.compile(r'^[0-9a-f]{40}$')
BB = os.environ.get('SYMPHONY_BB','bb')
SCOPES = {
    'PRO-72': [
        'src/resolver_sim/composition/command_lineage.clj',
        'test/resolver_sim/composition/command_lineage_test.clj',
        'CHANGELOG.md',
    ],
    'PRO-48': [
        'docs/deployments/BOUNDED_CONFIGURATION_REMAINING_PLAN.md',
        'etc/deployments/baselines/README.md',
        'etc/deployments/baselines/bounded-configuration-release-sources.current.v3.json',
        'etc/deployments/bounded-configuration-local-candidate-v4/',
        'test/resolver_sim/configuration_review_candidate_v4_test.clj',
    ],
    'PRO-94': [
        'docs/specs/NETWORK_CHECKPOINT_PROTOCOL_V1.md',
        'src/resolver_sim/hash/canonical.clj',
        'src/resolver_sim/network/checkpoint.clj',
        'test/resolver_sim/network/checkpoint_fresh_process.clj',
        'test/resolver_sim/network/checkpoint_test.clj',
    ],
    'PRO-108': [
        'docs/reference/usage.md',
        'src/resolver_sim/commands/invariants_run.clj',
        'src/resolver_sim/commands/verify_run.clj',
        'test/resolver_sim/commands/invariants_run_test.clj',
    ],
    'PRO-96': ['docs/allocation-proofs/pro-rata-provenance-coverage-v1.md'],
    'PRO-34': ['src/resolver_sim/', 'test/resolver_sim/', 'CHANGELOG.md'],
    'PRO-35': ['src/resolver_sim/', 'test/resolver_sim/', 'CHANGELOG.md'],
    'PRO-36': ['src/resolver_sim/', 'test/resolver_sim/', 'CHANGELOG.md'],
    'PRO-27': ['src/', 'test/', 'scripts/forensic/', 'examples/', 'CHANGELOG.md'],
    'PRO-56': ['src/', 'test/', 'scripts/forensic/', 'examples/', 'CHANGELOG.md'],
    'PRO-65': ['src/resolver_sim/composition/', 'test/resolver_sim/composition/', 'CHANGELOG.md'],
    'PRO-69': [
        'src/resolver_sim/composition/fixtures.clj',
        'src/resolver_sim/composition/execution.clj',
        'src/resolver_sim/composition/compiler.clj',
        'src/resolver_sim/composition/contract.clj',
        'test/resolver_sim/composition/execution_test.clj',
        'test/resolver_sim/composition/compiler_test.clj',
        'test/resolver_sim/composition/contract_test.clj',
        'CHANGELOG.md',
    ],
    'PRO-67': [
        'src/resolver_sim/composition/fixtures.clj',
        'src/resolver_sim/composition/compiler.clj',
        'src/resolver_sim/composition/execution.clj',
        'test/resolver_sim/composition/compiler_test.clj',
        'test/resolver_sim/composition/execution_test.clj',
        'CHANGELOG.md',
    ],
    'PRO-68': [
        'src/resolver_sim/composition/fixtures.clj',
        'src/resolver_sim/composition/compiler.clj',
        'test/resolver_sim/composition/compiler_test.clj',
        'CHANGELOG.md',
    ],
    'PRO-70': [
        'src/resolver_sim/composition/fixtures.clj',
        'src/resolver_sim/composition/contract.clj',
        'src/resolver_sim/composition/compiler.clj',
        'src/resolver_sim/composition/execution.clj',
        'test/resolver_sim/composition/contract_test.clj',
        'test/resolver_sim/composition/compiler_test.clj',
        'test/resolver_sim/composition/execution_test.clj',
        'CHANGELOG.md',
    ],
    'PRO-66': [
        'src/resolver_sim/composition/execution.clj',
        'src/resolver_sim/composition/compiler.clj',
        'src/resolver_sim/composition/contract.clj',
        'test/resolver_sim/composition/execution_test.clj',
        'test/resolver_sim/composition/compiler_test.clj',
        'test/resolver_sim/composition/contract_test.clj',
        'CHANGELOG.md',
    ],
}


REPO_CONFIG_PATH = os.environ.get('SYMPHONY_REPO_CONFIG')


def load_repo_config():
    if not REPO_CONFIG_PATH:
        return None
    path = Path(REPO_CONFIG_PATH).expanduser()
    if not path.is_file():
        raise RuntimeError('SYMPHONY_REPO_CONFIG is missing: ' + str(path))
    document = json.loads(os.path.expandvars(path.read_text(encoding='utf-8')))
    if document.get('schema') != 'symphony-repo-scopes.v1':
        raise RuntimeError('Unsupported repo config schema: ' + str(document.get('schema')))
    repos = document.get('repos')
    issue_repos = document.get('issue_repos')
    if not isinstance(repos, dict) or not isinstance(issue_repos, dict):
        raise RuntimeError('Repo config must define repos and issue_repos maps')
    return document


def resolve_repo(issue):
    document = load_repo_config()
    if document is None:
        return {
            'name': 'prf',
            'remote': 'git@github.com:protocol-robustness/protocol-robustness-framework.git',
            'jj_repo': os.environ.get('SYMPHONY_JJ_REPO', ''),
            'producer_root': str(CODE_ROOT / 'prf-coder-v2'),
            'reviewer_root': str(CODE_ROOT / 'prf-reviewer-v1'),
            'staging_bookmark': 'symphony-staging',
            'bookmark_prefix': 'symphony/',
            'workspace_prefix': 'symphony-stage',
            'validation': [['bb', 'validate'], ['bb', 'backstop']],
            'format_command': ['bb', 'fmt'],
            'scopes': SCOPES,
        }
    repo_name = resolve_repo_name(document, issue)
    if not repo_name:
        raise RuntimeError('No repository scope configured for ' + issue)
    if repo_name not in document['repos']:
        raise RuntimeError('Unknown repository for ' + issue + ': ' + repo_name)
    cfg = dict(document['repos'][repo_name])
    cfg['name'] = repo_name
    cfg['scopes'] = cfg.get('issues', {})
    return cfg


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def candidate_qualification_profile(repo_cfg, changed_paths):
    """Classify from a digest-pinned, independently controlled prf-dev policy root."""
    root_value = repo_cfg.get('qualification_policy_root')
    if not root_value:
        raise RuntimeError('Automatic staging requires a separately configured qualification policy root')
    expected_module = str(repo_cfg.get('qualification_policy_module_sha256', ''))
    expected_policy = str(repo_cfg.get('qualification_policy_sha256', ''))
    if not re.fullmatch(r'[0-9a-f]{64}', expected_module) or not re.fullmatch(r'[0-9a-f]{64}', expected_policy):
        raise RuntimeError('Automatic staging requires pinned qualification module and policy SHA-256 digests')
    root = Path(root_value).expanduser().resolve()
    module_path = root / 'src' / 'prf_dev' / 'qualification.py'
    policy_path = root / 'policies' / 'qualification-profiles.v1.json'
    if not module_path.is_file() or not policy_path.is_file():
        raise RuntimeError('Pinned qualification policy module or profile set is unavailable: ' + str(root))
    if module_path.is_symlink() or policy_path.is_symlink():
        raise RuntimeError('Pinned qualification policy module and profile set must be regular files')
    module_bytes = module_path.read_bytes()
    if hashlib.sha256(module_bytes).hexdigest() != expected_module:
        raise RuntimeError('Pinned qualification policy module differs from its configured digest')
    if _sha256(policy_path) != expected_policy:
        raise RuntimeError('Pinned qualification policy profile set differs from its configured digest')
    module = types.ModuleType('symphony_pinned_qualification')
    module.__file__ = str(module_path)
    module.__package__ = 'prf_dev'
    exec(compile(module_bytes, str(module_path), 'exec'), module.__dict__)
    policy, digest = module.load_policy(policy_path)
    if digest != expected_policy:
        raise RuntimeError('Qualification policy module returned an unexpected policy digest')
    profile = module.classify_paths(changed_paths, policy)
    profile['policy_sha256'] = digest
    return profile


def path_allowed(path, allowed_paths):
    return any(path == p or (p.endswith('/') and path.startswith(p)) for p in allowed_paths)


def git_stack(producer, base, candidate, allowed_paths):
    shas = run(['git', '-C', str(producer), 'rev-list', '--reverse', f'{base}..{candidate}']).splitlines()
    if not shas:
        raise RuntimeError('Reviewed candidate has no commits above its base')
    entries = []
    for sha in shas:
        if not RE_SHA.fullmatch(sha):
            raise RuntimeError('Invalid commit in candidate stack: ' + sha)
        subject = run(['git', '-C', str(producer), 'show', '-s', '--format=%s', sha])
        files = run(['git', '-C', str(producer), 'diff-tree', '--no-commit-id', '--name-only', '-r', sha]).splitlines()
        disallowed = [path for path in files if not path_allowed(path, allowed_paths)]
        if disallowed:
            raise RuntimeError(f'Candidate stack commit {sha} changed outside the approved paths: {disallowed!r}')
        entries.append({'sha': sha, 'subject': subject})
    if entries[-1]['sha'] != candidate:
        raise RuntimeError('Reviewed candidate is not the tip of the producer stack')
    return entries


def run(argv, cwd=None, log=None, check=True):
    argv = [str(a) for a in argv]
    p = subprocess.run(argv, cwd=cwd, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if log is not None:
        with open(log, 'a', encoding='utf-8') as f:
            f.write('$ ' + ' '.join(argv) + f'\nexit={p.returncode}\n{p.stdout}\n')
    if check and p.returncode:
        raise RuntimeError(f'{argv[0]} failed ({p.returncode}): {p.stdout[-900:]}')
    return p.stdout.strip()


def _routine_signing_config():
    """Load host-only routine signer settings; never pass them into candidate code."""
    if os.environ.get('PRF_DEV_ROUTINE_SIGNING_ENABLED', '').lower() not in ('1', 'true', 'yes'):
        raise RuntimeError('PRF routine-source staging requires PRF_DEV_ROUTINE_SIGNING_ENABLED=1')

    required = {
        'trust_policy': 'PRF_DEV_ROUTINE_TRUST_POLICY',
        'coder_principal': 'PRF_DEV_ROUTINE_CODER_PRINCIPAL',
        'coder_key': 'PRF_DEV_ROUTINE_CODER_KEY',
        'reviewer_principal': 'PRF_DEV_ROUTINE_REVIEWER_PRINCIPAL',
        'reviewer_key': 'PRF_DEV_ROUTINE_REVIEWER_KEY',
        'stager_principal': 'PRF_DEV_ROUTINE_STAGER_PRINCIPAL',
        'stager_key': 'PRF_DEV_ROUTINE_STAGER_KEY',
    }
    missing = [env_name for env_name in required.values() if not os.environ.get(env_name)]
    if missing:
        raise RuntimeError('Missing host routine-signing settings: ' + ', '.join(missing))

    config = {name: os.environ[env_name] for name, env_name in required.items()}
    config['trust_policy'] = Path(config['trust_policy']).expanduser()
    if config['trust_policy'].is_symlink() or not config['trust_policy'].is_file():
        raise RuntimeError('Routine trust policy must be a regular host-side file')
    config['trust_policy'] = config['trust_policy'].resolve()

    for name in ('coder_key', 'reviewer_key', 'stager_key'):
        key = Path(config[name]).expanduser()
        if key.is_symlink() or not key.is_file():
            raise RuntimeError(f'{name} must be a regular host-side private key file')
        mode = stat.S_IMODE(key.stat().st_mode)
        if mode & 0o077:
            raise RuntimeError(f'{name} must not be accessible by group or other users')
        config[name] = key.resolve()

    principals = [config['coder_principal'], config['reviewer_principal'], config['stager_principal']]
    keys = [config['coder_key'], config['reviewer_key'], config['stager_key']]
    if len(set(principals)) != 3 or len(set(keys)) != 3:
        raise RuntimeError('Routine coder, reviewer, and stager principals and keys must be distinct')

    executable = os.environ.get('PRF_DEV_BIN')
    if not executable:
        dev_root = os.environ.get('PRF_DEV_JJ_REPO')
        executable = str(Path(dev_root).expanduser() / 'bin' / 'prf-dev') if dev_root else 'prf-dev'
    resolved_executable = shutil.which(executable)
    if resolved_executable is None:
        raise RuntimeError('PRF_DEV_BIN does not resolve to an executable: ' + executable)
    config['prf_dev_bin'] = str(Path(resolved_executable).resolve())
    config['records_root'] = Path(os.environ.get(
        'PRF_DEV_ROUTINE_RECORDS_ROOT', str(STAGE_ROOT / 'routine-records'))).expanduser().resolve()
    config['masked_signer_keys'] = [str(key) for key in keys]
    masked_credentials = set(config['masked_signer_keys'])
    home = Path.home()
    for path in (
        home / '.codex' / 'auth.json', home / '.aws' / 'credentials', home / '.aws' / 'config',
        home / '.netrc', home / '.npmrc', home / '.pypirc', home / '.docker' / 'config.json',
        home / '.config' / 'gh' / 'hosts.yml', Path(__file__).resolve().parent / '.env',
    ):
        if path.is_file():
            masked_credentials.add(str(path.resolve()))
    ssh_root = home / '.ssh'
    if ssh_root.is_dir():
        for path in ssh_root.iterdir():
            if path.is_file() and path.name.startswith('id_') and not path.name.endswith('.pub'):
                masked_credentials.add(str(path.resolve()))
    for raw_path in os.environ.get('SYMPHONY_MASKED_CREDENTIAL_PATHS', '').split(os.pathsep):
        if raw_path.strip():
            path = Path(raw_path.strip()).expanduser()
            if path.is_symlink():
                path = path.resolve()
            if not path.is_file():
                raise RuntimeError('Configured masked credential path must be a regular file: ' + str(path))
            masked_credentials.add(str(path.resolve()))
    for env_name in (
        'PRF_DEV_INTEGRATION_AGENT_AUTH_STATE',
        'PRF_DEV_INTEGRATION_AGENT_AUTH_RESPONSE',
    ):
        raw_path = os.environ.get(env_name, '').strip()
        if raw_path:
            path = Path(raw_path).expanduser()
            if path.is_file():
                masked_credentials.add(str(path.resolve()))
                if env_name.endswith('_STATE'):
                    lock = path.with_name(path.name + '.lock')
                    if lock.is_file():
                        masked_credentials.add(str(lock.resolve()))
    review_root = Path(os.environ.get(
        'SYMPHONY_INTEGRATION_REVIEW_DIR',
        str(Path(os.environ.get('CODE_ROOT', Path.home() / 'Code')) / '.symphony-integration-reviews'),
    )).expanduser()
    for directory in ('authorizations', 'promotions', 'stability'):
        for path in (review_root / directory).glob('*.json'):
            if path.is_file():
                masked_credentials.add(str(path.resolve()))
    config['masked_host_credentials'] = sorted(masked_credentials - set(config['masked_signer_keys']))
    return config


def _private_directory(path, description, *, exist_ok):
    path.mkdir(mode=0o700, exist_ok=exist_ok)
    metadata = path.lstat()
    if (stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode)
            or metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) & 0o077):
        raise RuntimeError(f'{description} must be a private directory owned by the current user')
    return path


def _private_record_dir(root, issue, candidate, run_id):
    if not re.fullmatch(r'[A-Z][A-Z0-9]*-[0-9]+', issue) or not RE_SHA.fullmatch(candidate):
        raise RuntimeError('Invalid issue or candidate identity for routine evidence directory')
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', str(run_id)) or str(run_id) in {'.', '..'}:
        raise RuntimeError('Invalid routine evidence run identity')
    path = _private_directory(root, 'Routine records root', exist_ok=True)
    for component in (issue, candidate):
        path = _private_directory(path / component, 'Routine evidence directory', exist_ok=True)
    return _private_directory(path / str(run_id), 'Routine evidence run directory', exist_ok=False)


def _write_private(path, data):
    """Create immutable private evidence and sync it before returning its digest."""
    encoded = (json.dumps(data, sort_keys=True, indent=2) + '\n').encode()
    return _write_private_bytes(path, encoded)


def _write_private_bytes(path, encoded):
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, 'O_NOFOLLOW'):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    try:
        with os.fdopen(fd, 'wb', closefd=False) as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
    finally:
        os.close(fd)
    directory_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory_fd)
    finally:
        os.close(directory_fd)
    os.chmod(path, 0o400)
    return hashlib.sha256(encoded).hexdigest()


def _run_isolated(argv, cwd, signer_keys, extra_mask_paths=None, log=None):
    """Run candidate-controlled code in the qualified Bubblewrap namespace."""
    command = [str(value) for value in argv]
    if not command or not command[0]:
        raise RuntimeError('Isolated qualification command must not be empty')
    working = Path(cwd).resolve()
    if not working.is_dir():
        raise RuntimeError('Isolated qualification working directory is missing: ' + str(working))
    executable = shutil.which(command[0]) if '/' not in command[0] else command[0]
    if executable is None or not Path(executable).is_file() or not os.access(executable, os.X_OK):
        raise RuntimeError('Configured qualification command executable cannot be resolved: ' + command[0])
    executable = str(Path(executable).resolve())
    runtime_command = ['/run/symphony-tools/command', *command[1:]]
    bwrap = shutil.which('bwrap')
    if bwrap is None:
        raise RuntimeError('bwrap is required for signed routine-source staging')
    bwrap = str(Path(bwrap).resolve())
    if not Path('/workspace').is_dir():
        raise RuntimeError(
            'Isolated qualification requires a host /workspace mountpoint; '
            'create it in the host image or launcher before staging'
        )
    runner = [bwrap, '--die-with-parent', '--unshare-user', '--unshare-pid', '--unshare-net',
              '--cap-drop', 'ALL', '--ro-bind', '/', '/', '--proc', '/proc', '--dev', '/dev',
              '--tmpfs', '/run', '--tmpfs', '/tmp', '--tmpfs', '/home',
              '--dir', '/run/symphony-tools', '--ro-bind', executable, '/run/symphony-tools/command',
              '--dir', '/workspace',
              '--bind', str(working), '/workspace', '--chdir', '/workspace']
    masked_paths = []
    for key in [*signer_keys, *(extra_mask_paths or [])]:
        resolved = str(Path(key).resolve())
        # The qualified namespace hides /home. Explicit masks must cover every
        # credential outside it, even when the host HOME is not below /home.
        if resolved == '/home' or Path('/home') in Path(resolved).parents:
            continue
        if not Path(resolved).is_file():
            raise RuntimeError('Configured isolated-execution mask is not a regular file: ' + resolved)
        if resolved not in masked_paths:
            runner.extend(['--ro-bind', '/dev/null', resolved])
            masked_paths.append(resolved)
    runner.extend(['--', *runtime_command])

    # Do not leak Linear, Codex, or signer configuration through the inherited environment.
    safe_env = {
        'PATH': '/run/symphony-tools:/usr/local/bin:/usr/bin:/bin',
        'HOME': '/tmp',
        'TMPDIR': '/tmp',
        'XDG_CACHE_HOME': '/tmp/.cache',
        'XDG_CONFIG_HOME': '/tmp/.config',
        'XDG_DATA_HOME': '/tmp/.local/share',
        'LANG': os.environ.get('LANG', 'C.UTF-8'),
        'LC_ALL': os.environ.get('LC_ALL', 'C.UTF-8'),
    }
    for name in ('CLJ_TOOLS_JAR', 'CLJ_CONFIG', 'GITLIBS', 'CLOJURE_CLI_LOCAL_REPO', 'JAVA_HOME'):
        value = os.environ.get(name)
        if not value:
            continue
        expanded = Path(os.path.expandvars(value)).expanduser()
        # The inner namespace hides /home. Forward only toolchain paths that
        # remain visible through the read-only host root.
        if expanded.is_absolute() and (expanded == Path('/home') or Path('/home') in expanded.parents):
            continue
        safe_env[name] = value
    timeout = int(os.environ.get('SYMPHONY_ISOLATED_TIMEOUT_SECONDS', '3600'))
    if timeout < 1:
        raise RuntimeError('SYMPHONY_ISOLATED_TIMEOUT_SECONDS must be positive')
    output_limit = 1024 * 1024
    started = time.time_ns()
    with tempfile.TemporaryFile(prefix='symphony-execution-output-') as output_file:
        try:
            result = subprocess.run(runner, cwd=working, env=safe_env,
                                    stdout=output_file, stderr=subprocess.STDOUT, timeout=timeout)
            exit_code = result.returncode
        except subprocess.TimeoutExpired:
            exit_code = 124
        finished = time.time_ns()
        size = output_file.tell()
        output_file.seek(max(0, size - output_limit))
        output = output_file.read().decode(errors='replace')
    truncated = size > output_limit
    if truncated:
        output = f'[output truncated to the final {output_limit} bytes]\n' + output
    if log is not None:
        with open(log, 'a', encoding='utf-8') as stream:
            stream.write('$ ' + shlex.join(command) + ' [isolated with Bubblewrap]'
                         + f'\nexit={exit_code}\n')
    return {
        'schema': 'symphony.command-execution.v1',
        'configured_argv': command,
        'argv': runtime_command,
        'runner_argv': runner,
        'masked_signer_keys': [str(Path(key).resolve()) for key in signer_keys],
        'command': shlex.join(runtime_command),
        'executable': executable,
        'cwd': str(working),
        'started_at_unix_ns': started,
        'finished_at_unix_ns': finished,
        'exit_code': exit_code,
        'output': output,
        'output_truncated': truncated,
    }


def _record_execution(run_dir, index, result, tree_before, tree_after):
    result['candidate_tree_before'] = tree_before
    result['candidate_tree_after'] = tree_after
    artifact_path = run_dir / f'execution-{index:02d}.json'
    digest = _write_private(artifact_path, result)
    return {
        'command': result['command'],
        'status': 'passed' if result['exit_code'] == 0 and tree_before == tree_after else 'failed',
        'tree': tree_before,
        'ref': str(artifact_path),
        'sha256': digest,
    }


def _run_tree_bound_checks(repo, workspace, commands, expected_commit, expected_tree,
                          signing, run_dir, index, log):
    if not commands:
        raise RuntimeError('Routine-source staging requires non-empty configured qualification commands')
    receipts = []
    for command in commands:
        argv = [BB if str(part).lower() == 'bb' else str(part) for part in command]
        if jj_commit(workspace, '@') != expected_commit:
            raise RuntimeError('Qualification workspace changed before a configured command started')
        result = _run_isolated(argv, workspace, signing['masked_signer_keys'],
                               extra_mask_paths=signing['masked_host_credentials'], log=log)
        run(['jj', '-R', str(workspace), 'status'])
        after_commit = jj_commit(workspace, '@')
        after_tree = commit_tree(repo, after_commit)
        receipt = _record_execution(run_dir, index, result, expected_tree, after_tree)
        receipts.append(receipt)
        index += 1
        if receipt['status'] != 'passed':
            raise RuntimeError(
                f'Isolated qualification failed or changed its tree; inspect private artifact {receipt["ref"]}')
        if after_commit != expected_commit:
            raise RuntimeError('Qualification changed the immutable workspace commit')
    return receipts, index


def _routine_candidate_checks(repo, record, repo_cfg, signing, run_dir, log):
    commands = repo_cfg.get('candidate_validation') or []
    if not commands:
        raise RuntimeError('Routine-source staging requires configured candidate_validation commands')
    workspace = STAGE_ROOT / 'candidate-checks' / repo_cfg['name'] / f'{record["issue"]}-{record["candidate_sha"][:12]}-{run_dir.name}'
    workspace.parent.mkdir(parents=True, exist_ok=True)
    name = f'symphony-candidate-check-{record["issue"].lower()}-{run_dir.name}'
    run(['jj', '--at-operation', '@', '-R', str(repo), 'workspace', 'add', '--name', name,
         '--revision', record['candidate_sha'], '--message',
         f'Run isolated routine candidate checks for {record["issue"]}', str(workspace)])
    parent = jj_commit(workspace, '@-')
    commit = jj_commit(workspace, '@')
    tree = commit_tree(repo, commit)
    if parent != record['candidate_sha'] or tree != commit_tree(repo, record['candidate_sha']):
        raise RuntimeError('Routine candidate check workspace does not have the exact reviewed candidate as its parent and tree')
    return _run_tree_bound_checks(repo, workspace, commands, commit, tree,
                                  signing, run_dir, 0, log)[0]


def _run_routine_cli(signing, args):
    output = run([signing['prf_dev_bin'], *args])
    try:
        return json.loads(output)
    except json.JSONDecodeError as exc:
        raise RuntimeError('prf-dev routine command did not return a JSON record') from exc


def _routine_sign_stage(repo, repo_cfg, record, old, staged_commit, execution_receipts,
                        signing, run_dir):
    """Bind the verified Symphony review and actual staging runs into prf-dev records."""
    decision_path = Path(record['decision_path']).resolve()
    decision_bytes = decision_path.read_bytes()
    if hashlib.sha256(decision_bytes).hexdigest() != record['review_decision_sha256']:
        raise RuntimeError('Reviewer decision changed before routine signing')
    decision_evidence = run_dir / 'review-decision.json'
    _write_private_bytes(decision_evidence, decision_bytes)

    candidate_evidence = run_dir / 'candidate-submission-evidence.json'
    _write_private(candidate_evidence, {
        'schema': 'symphony.routine-candidate-evidence.v1',
        'issue': record['issue'],
        'repository_id': os.environ.get('PRF_DEV_ROUTINE_REPOSITORY_ID', 'prf'),
        'candidate_commit': record['candidate_sha'],
        'candidate_tree': commit_tree(repo, record['candidate_sha']),
        'base_commit': record['base_sha'],
        'changed_paths': record['changed_paths'],
        'review_decision_sha256': record['review_decision_sha256'],
        'staging_lane': 'symphony-staging',
    })

    submission = run_dir / 'submission.json'
    review = run_dir / 'review.json'
    staging_receipt = run_dir / 'staging.json'
    receipts_path = run_dir / 'execution-receipts.json'
    _write_private(receipts_path, execution_receipts)
    repository_id = os.environ.get('PRF_DEV_ROUTINE_REPOSITORY_ID', 'prf')

    _run_routine_cli(signing, [
        'routine', 'submit', '--repo', repo, '--repository-id', repository_id,
        '--issue', record['issue'], '--base-ref', record['base_sha'],
        '--candidate-ref', record['candidate_sha'], '--signer', signing['coder_principal'],
        '--key', signing['coder_key'], '--evidence', candidate_evidence,
        '--trust-policy', signing['trust_policy'], '--output', submission,
    ])
    _run_routine_cli(signing, [
        'routine', 'review', '--submission', submission, '--verdict', 'approved',
        '--signer', signing['reviewer_principal'], '--key', signing['reviewer_key'],
        '--evidence', decision_evidence, '--trust-policy', signing['trust_policy'],
        '--output', review,
    ])
    _run_routine_cli(signing, [
        'routine', 'stage', '--repo', repo, '--submission', submission, '--review', review,
        '--staging-base-ref', record['base_sha'], '--staged-ref', staged_commit,
        '--signer', signing['stager_principal'], '--key', signing['stager_key'],
        '--execution-receipts', receipts_path, '--trust-policy', signing['trust_policy'],
        '--output', staging_receipt,
    ])
    return {
        'submission': str(submission),
        'review': str(review),
        'staging_receipt': str(staging_receipt),
        'execution_receipts': str(receipts_path),
        'staging_result_commit': staged_commit,
    }


def _verify_routine_stage(signing, repo, issue, candidate, staging_ref, attestation):
    result = _run_routine_cli(signing, [
        'routine', 'verify', '--repo', repo,
        '--repository-id', os.environ.get('PRF_DEV_ROUTINE_REPOSITORY_ID', 'prf'),
        '--issue', issue, '--candidate-ref', candidate, '--staging-ref', staging_ref,
        '--submission', attestation['submission'], '--review', attestation['review'],
        '--staging-receipt', attestation['staging_receipt'], '--trust-policy', signing['trust_policy'],
    ])
    if result.get('status') != 'verified':
        raise RuntimeError('prf-dev routine verification did not return verified status')


def jj(repo, *args, log=None):
    # A JJ read command can snapshot an active dirty working copy. Avoid doing
    # that to the operator's existing workspace; staging test copies may snapshot.
    argv = ['jj']
    updates_working_copy = tuple(args[:2]) == ('workspace', 'add')
    if not updates_working_copy:
        argv.append('--ignore-working-copy')
    return run([*argv, '-R', str(repo), *args], log=log)


def commit_tree(repo, rev):
    return run(['git', '-C', str(repo), 'rev-parse', f'{rev}^{{tree}}'])


def jj_commit(repo, rev):
    out = jj(repo, 'log', '--no-graph', '-r', rev, '-T', 'commit_id')
    if not RE_SHA.fullmatch(out):
        raise RuntimeError(f'Ambiguous/missing JJ revision: {rev}: {out[:200]}')
    return out


def graphql(query, vars):
    token = os.environ.get('LINEAR_API_KEY')
    if not token:
        raise RuntimeError('Missing LINEAR_API_KEY; cannot update Linear')
    request = urllib.request.Request(
        'https://api.linear.app/graphql',
        data=json.dumps({'query': query, 'variables': vars}).encode(),
        headers={'Content-Type': 'application/json', 'Authorization': token},
        method='POST',
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        data = json.load(response)
    if data.get('errors'):
        raise RuntimeError('Linear GraphQL errors: '+str(data['errors'])[:400])
    return data['data']


def linear_issue():
    data = graphql('''query($id:String!){issue(id:$id){id identifier state{name} labels{nodes{id name}} team{states{nodes{id name}}}}}''', {'id': ISSUE})
    issue = data.get('issue')
    if not issue or issue['identifier'] != ISSUE:
        raise RuntimeError(f'Linear issue lookup does not match {ISSUE}')
    return issue


def linear_comment(issue_id, body):
    graphql('''mutation($input:CommentCreateInput!){commentCreate(input:$input){success}}''',
            {'input': {'issueId':issue_id, 'body':body}})


def linear_children(parent_id):
    """Return the parent's direct sub-issues, including their team Done states."""
    data = graphql('''query($parent:ID!){issues(filter:{parent:{id:{eq:$parent}}}){nodes{id identifier title state{name} team{states{nodes{id name}}}}}}''',
                   {'parent': parent_id})
    return data['issues']['nodes']


def close_parent_children(parent_issue, candidate, staging_tip):
    """Close every child only after the aggregate candidate has passed staging."""
    children = linear_children(parent_issue['id'])
    if not children:
        return []

    prepared = []
    for child in children:
        state_name = child['state']['name']
        if state_name == 'Done':
            continue
        if state_name in {'Canceled', 'Cancelled', 'Duplicate'}:
            raise RuntimeError(f"Parent acceptance cannot close {child['identifier']}: child is {state_name}")
        done_states = [state for state in child['team']['states']['nodes'] if state['name'] == 'Done']
        if len(done_states) != 1:
            raise RuntimeError(f"Could not identify unique Linear Done state for {child['identifier']}")
        prepared.append((child, done_states[0]['id']))

    for child, done_state_id in prepared:
        result = graphql('''mutation($id:String!,$input:IssueUpdateInput!){issueUpdate(id:$id,input:$input){success issue{state{name}}}}''',
                         {'id': child['id'], 'input': {'stateId': done_state_id}})
        if not result['issueUpdate']['success'] or result['issueUpdate']['issue']['state']['name'] != 'Done':
            raise RuntimeError(f"Linear did not confirm {child['identifier']} Done")
        linear_comment(child['id'], f"**Completed under parent {parent_issue['identifier']} after independent review and JJ staging passed.** Candidate `{candidate}` is included in staging `{staging_tip}`.")

    return [child['identifier'] for child in children]


def suspend_review(reason):
    """Best effort: avoid repeated review-staging failures; preserve other labels."""
    try:
        issue = linear_issue()
        if issue['state']['name'] != 'In Review':
            return
        labels = issue['labels']['nodes']
        ids = [x['id'] for x in labels if x['name'].lower() != LABEL]
        graphql('''mutation($id:String!,$input:IssueUpdateInput!){issueUpdate(id:$id,input:$input){success}}''',
                {'id':issue['id'], 'input':{'labelIds':ids}})
        linear_comment(issue['id'], '**Symphony staging blocked (no Done):** '+reason[:1500]+ '\nReview label removed to prevent repeat dispatch. Retained reviewer workspace and decision for diagnosis.')
    except Exception as e:
        print(f'Could not suspend reviewer dispatch: {e}', file=sys.stderr)


def claim_review(issue):
    """Remove the routing label before expensive integration work starts."""
    labels = issue['labels']['nodes']
    if not any(label['name'].lower() == LABEL for label in labels):
        print('Review already claimed or suspended; skipping automatic redispatch')
        return False
    label_ids = [label['id'] for label in labels if label['name'].lower() != LABEL]
    result = graphql(
        '''mutation($id:String!,$input:IssueUpdateInput!){issueUpdate(id:$id,input:$input){success}}''',
        {'id': issue['id'], 'input': {'labelIds': label_ids}},
    )
    if not result['issueUpdate']['success']:
        raise RuntimeError('Could not claim reviewer integration; review label remains active')
    linear_comment(issue['id'], '**Approved review claimed for host integration.** Automatic reviewer dispatch is suspended while the staging gate runs.')
    return True


def plan(decision_path):
    decision_path = decision_path.resolve()
    if not decision_path.is_file():
        raise RuntimeError('Decision file missing')
    issue = decision_path.parent.name
    if not re.fullmatch(r'[A-Z][A-Z0-9]*-[0-9]+', issue):
        raise RuntimeError('Decision file is not in an issue workspace: '+issue)
    cfg = resolve_repo(issue)
    expected_prefix = (Path(cfg['reviewer_root']).expanduser() / issue).resolve()
    if decision_path.parent != expected_prefix:
        raise RuntimeError('Decision file outside designated reviewer workspace')
    document = json.loads(decision_path.read_text(encoding='utf-8'))
    required = {'schema','issue','verdict','candidate_sha','base_sha','reviewed_tests','finding'}
    if set(document) != required or document['schema'] != 'symphony-pilot-review-decision.v1' or document['issue'] != issue or document['verdict'] != 'approved':
        raise RuntimeError('Invalid approval schema or scope')
    candidate, base = document['candidate_sha'], document['base_sha']
    if not RE_SHA.fullmatch(candidate) or not RE_SHA.fullmatch(base) or candidate == base:
        raise RuntimeError('Missing/invalid candidate and base SHA')
    producer = Path(cfg['producer_root']).expanduser() / issue
    bookmark = cfg.get('bookmark_prefix', 'symphony/') + issue
    if not producer.is_dir() or not (producer/'.git').exists():
        raise RuntimeError('Producer Git repository missing')
    if run(['git','-C',str(producer),'rev-parse','refs/heads/'+bookmark]) != candidate:
        raise RuntimeError('Producer branch advanced or SHA mismatch; re-review exact candidate')
    run(['git','-C',str(producer),'merge-base','--is-ancestor',base,candidate])
    files = run(['git','-C',str(producer),'diff','--name-only',f'{base}..{candidate}']).splitlines()
    allowed = cfg['scopes'].get(issue) or []
    if not allowed:
        raise RuntimeError('No approved paths configured for ' + issue)
    disallowed = [path for path in files if not path_allowed(path, allowed)]
    if not files or disallowed:
        raise RuntimeError(f'Candidate changed outside the approved paths for {issue}: '+repr(disallowed or files))
    stack = git_stack(producer, base, candidate, allowed)
    repo = Path(cfg['jj_repo']).expanduser().resolve()
    if not repo.is_dir() or not (repo/'.jj').is_dir():
        raise RuntimeError('Configured JJ repository is missing: ' + str(repo))
    staging = cfg['staging_bookmark']
    old = jj_commit(repo, staging)
    candidate_in_staging = jj(repo,'log','--no-graph','-r',f'({candidate}) & ancestors({staging})','-T','commit_id')
    if candidate_in_staging == candidate:
        mode = 'already-staged'
    else:
        staging_in_candidate = jj(repo,'log','--no-graph','-r',f'({staging}) & ancestors({candidate})','-T','commit_id')
        mode = 'fast-forward' if staging_in_candidate == old else 'merge'
    return {
        'issue': issue,
        'repo': cfg['name'],
        'staging_bookmark': staging,
        'staging_tip': old,
        'mode': mode,
        'candidate_sha': candidate,
        'base_sha': base,
        'candidate_commits': stack,
        'changed_paths': files,
        'validation': [' '.join(str(x) for x in c) for c in (cfg.get('validation') or [])],
    }


def jj_op_id(repo):
    try:
        return jj(repo, 'op', 'log', '--limit', '1', '-T', 'id')
    except Exception:
        return None


def stage_eligibility(issue, staging_tip, require_receipts=False):
    if eligibility is None:
        raise RuntimeError('eligibility preflight module is unavailable; refusing to stage')
    state_file = eligibility.state_path(issue)
    enforce = require_receipts or os.environ.get('SYMPHONY_ELIGIBILITY_STAGE_ENFORCE', '0').lower() in ('1', 'true', 'yes')
    allow_legacy = not require_receipts and os.environ.get('SYMPHONY_ELIGIBILITY_LEGACY', '1').lower() not in ('0', 'false', 'off', 'no')
    if not state_file.is_file():
        if enforce or not allow_legacy:
            raise RuntimeError('Eligibility state is missing; refusing the legacy staging bypass')
        return {'status': 'legacy-skipped'}
    result = eligibility.check_phase(
        issue,
        'stage',
        explicit_config=REPO_CONFIG_PATH,
        staging_tip=staging_tip,
    )
    if result.get('status') != 'eligible':
        raise RuntimeError('Eligibility blocked: ' + '; '.join(result.get('reasons') or [str(result.get('status'))]))
    for warning in result.get('warnings') or []:
        print('Staging eligibility warning: ' + str(warning), file=sys.stderr)
    return result


def maybe_audit(repo, candidate, old, new, validated_tree, target, stage_log, required_override=False):
    required = required_override or os.environ.get('SYMPHONY_REQUIRE_STAGING_AUDIT', '0').lower() in ('1', 'true', 'yes')
    if not required:
        return {'required': False, 'verdict': 'not-run', 'path': None}
    audit_script = Path(__file__).resolve().parent / 'scripts' / 'staging_audit.py'
    if not audit_script.is_file():
        raise RuntimeError('staging audit is required but scripts/staging_audit.py is missing')
    audit_path = Path(target) / 'staging-audit.json'
    run([sys.executable, str(audit_script), '--repo', str(repo), '--candidate', candidate,
         '--old', old, '--new', new, '--expected-tree', validated_tree,
         '--out', str(audit_path)], log=stage_log)
    data = json.loads(audit_path.read_text(encoding='utf-8'))
    if data.get('verdict') != 'pass':
        raise RuntimeError('Independent staging audit failed: ' + json.dumps(data)[:1000])
    return {'required': True, 'verdict': 'pass', 'path': str(audit_path)}


def staging_receipt(repo, repo_cfg, candidate, base, stack, old, new, mode, validated_tree,
                    stage_log, validation, reviewed_tests, audit, qualification_profile=None,
                    execution_receipts=None, routine_attestation=None):
    receipt = {
        'schema': 'symphony-staging-receipt.v1',
        'issue': ISSUE,
        'repo': repo_cfg['name'],
        'staging_bookmark': repo_cfg['staging_bookmark'],
        'candidate_sha': candidate,
        'base_sha': base,
        'candidate_commits': stack,
        'old_staging_sha': old,
        'new_staging_sha': new,
        'integration_mode': mode,
        'validated_tree': validated_tree,
        'source_roots': {
            'producer': str(PRODUCER),
            'jj_repo': str(repo),
        },
        'validation': [' '.join(str(x) for x in c) for c in validation],
        'tests': [' '.join(str(x) for x in c) for c in validation],
        'reviewed_tests': reviewed_tests,
        'qualification_profile': qualification_profile,
        'execution_receipts': execution_receipts or [],
        'routine_attestation': routine_attestation,
        'jj_operation_id': jj_op_id(repo),
        'audit': audit,
        'log': str(stage_log),
        'recorded_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
    }
    path = eligibility.write_receipt(ISSUE, receipt)
    receipt['receipt_path'] = str(path)
    return receipt


def _batch_record_from_journal(journal):
    return {
        'schema': 'symphony-staging-batch.v1',
        'batch_id': journal['batch_id'],
        'repo': journal['repo'],
        'staging_bookmark': journal['staging_bookmark'],
        'old_staging_sha': journal['old_staging_sha'],
        'new_staging_sha': journal['new_staging_sha'],
        'validated_tree': journal['validated_tree'],
        'validation': [' '.join(str(part) for part in command)
                       for command in journal.get('validation') or []],
        'validation_log': journal['validation_log'],
        'execution_receipts': journal.get('execution_receipts') or [],
        'routine_attestation': journal.get('routine_attestation'),
        'jj_operation_id': journal.get('jj_operation_id'),
        'candidates': [
            {
                'issue': entry['issue'],
                'candidate_sha': entry['candidate_sha'],
                'base_sha': entry['base_sha'],
                'changed_paths': entry['changed_paths'],
                'qualification_profile': entry.get('qualification_profile'),
            }
            for entry in journal['candidates']
        ],
        'qualified_at': journal.get('staged_at') or journal.get('prepared_at'),
    }


def _existing_candidate_receipt(journal, entry):
    """Return a matching already-written receipt, if finalization reached it."""
    paths = []
    finalization = entry.get('finalization') or {}
    if finalization.get('receipt_path'):
        paths.append(Path(finalization['receipt_path']))
    state_dir = getattr(eligibility, 'state_dir', None) if eligibility is not None else None
    if callable(state_dir):
        paths.append(Path(state_dir()) / 'receipts'
                     / f"{entry['issue']}-{entry['candidate_sha'][:12]}.json")
    seen = set()
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        if not path.is_file():
            continue
        if path.is_symlink():
            raise RuntimeError('Staging receipt must not be a symlink: ' + str(path))
        receipt = json.loads(path.read_text(encoding='utf-8'))
        if (receipt.get('issue') != entry['issue']
                or receipt.get('candidate_sha') != entry['candidate_sha']
                or receipt.get('new_staging_sha') != journal['new_staging_sha']):
            raise RuntimeError(f"Existing staging receipt does not match {entry['issue']} batch context")
        receipt['receipt_path'] = str(path)
        return receipt, path
    return None, None


def _record_staging_once(issue, receipt, repo_cfg):
    if eligibility is None:
        return
    try:
        state = eligibility.load_state(issue, repo_cfg)
    except Exception:
        state = None
    current = (state or {}).get('staging') or {}
    if (current.get('candidate_sha') == receipt.get('candidate_sha')
            and current.get('new_staging_sha') == receipt.get('new_staging_sha')):
        return
    eligibility.record_staging(issue, receipt, explicit_config=REPO_CONFIG_PATH)


def _read_integration_result(path, entry, new_staging_sha):
    if not path.is_file():
        return None
    if path.is_symlink():
        raise RuntimeError('Integration result must not be a symlink: ' + str(path))
    result = json.loads(path.read_text(encoding='utf-8'))
    if (result.get('issue') != entry['issue']
            or result.get('candidate_sha') != entry['candidate_sha']
            or result.get('new_staging_sha') != new_staging_sha):
        raise RuntimeError(f"Existing integration result does not match {entry['issue']} batch context")
    return result


def _finalize_batch_candidate(journal, entry, repo, repo_cfg):
    """Finalize one journaled candidate, checkpointing each externally visible step."""
    issue_id = entry['issue']
    candidate = entry['candidate_sha']
    staging = journal['staging_bookmark']
    new = journal['new_staging_sha']
    included = jj(repo, 'log', '--no-graph', '-r',
                  f'({candidate}) & ancestors({staging})', '-T', 'commit_id')
    if included != candidate:
        raise RuntimeError(f'{issue_id} candidate is absent from qualified staging history')
    global ISSUE, PRODUCER
    ISSUE = issue_id
    PRODUCER = Path(entry['producer'])
    finalization = entry.setdefault('finalization', {})

    receipt, receipt_path = _existing_candidate_receipt(journal, entry)
    receipt_preexisting = receipt is not None
    if receipt is None:
        receipt = staging_receipt(
            repo, repo_cfg, candidate, entry['base_sha'], entry['candidate_commits'],
            journal['old_staging_sha'], new, 'batch-merge', journal['validated_tree'],
            Path(journal['validation_log']), journal.get('validation') or [],
            entry['reviewed_tests'], entry.get('audit') or {'required': False, 'verdict': 'not-run', 'path': None},
            entry.get('qualification_profile'), journal.get('execution_receipts') or [],
            journal.get('routine_attestation'),
        )
        receipt_path = Path(receipt['receipt_path'])
    finalization['receipt_path'] = str(receipt_path)
    finalization['receipt_written'] = True
    _record_staging_once(issue_id, receipt, repo_cfg)
    finalization['eligibility_recorded'] = True
    if (not finalization.get('candidate_registry')
            or finalization.get('candidate_registry') == 'not-configured'):
        registry_result = _sync_candidate_registry(repo, receipt)
        if registry_result is None:
            finalization['candidate_registry'] = 'not-configured'
        elif registry_result.get('status') == 'error':
            finalization['candidate_registry_error'] = registry_result.get('error')
            # The bookmark has already moved, but the candidate is not yet
            # discoverable by the integration coordinator.  Checkpoint the
            # failure and keep the journal incomplete so resume retries the
            # idempotent registry/disposition handoff before completing.
            write_batch_journal(journal)
            raise RuntimeError(
                f"candidate registry sync failed for {issue_id}: "
                f"{registry_result.get('error')}"
            )
        else:
            finalization['candidate_registry'] = registry_result
            finalization.pop('candidate_registry_error', None)

    result_path = Path(entry['decision_path']).with_name('integration-result.json')
    result = {
        'schema': 'symphony-batch-result.v1',
        'batch_id': journal['batch_id'],
        'issue': issue_id,
        'repo': journal['repo'],
        'candidate_sha': candidate,
        'base_sha': entry['base_sha'],
        'old_staging_sha': journal['old_staging_sha'],
        'new_staging_sha': new,
        'validated_tree': journal['validated_tree'],
        'validation': journal.get('validation') or [],
        'validation_log': journal['validation_log'],
        'execution_receipts': journal.get('execution_receipts') or [],
        'routine_attestation': journal.get('routine_attestation'),
        'batch_record': journal['batch_record'],
        'receipt_path': str(receipt_path),
    }
    existing_result = _read_integration_result(result_path, entry, new)
    if existing_result:
        merged = dict(existing_result)
        merged.update(result)
        result = merged
    atomic_write_json(result_path, result)
    finalization['integration_result'] = str(result_path)
    write_batch_journal(journal)

    live_issue = linear_issue_for(issue_id)
    state_name = (live_issue.get('state') or {}).get('name')
    if state_name == 'Done':
        finalization['linear_done'] = 'already-done'
        finalization['linear_comment'] = finalization.get('linear_comment') or 'skipped-done'
        write_batch_journal(journal)
        return result
    if state_name != 'In Review':
        raise RuntimeError(f'{issue_id} is {state_name}; refusing finalization outside In Review')

    if not finalization.get('children_closed'):
        closed_children = close_parent_children(live_issue, candidate, new)
        if closed_children:
            result['closed_child_issues'] = closed_children
            atomic_write_json(result_path, result)
        finalization['children_closed'] = True
        write_batch_journal(journal)

    if not finalization.get('linear_comment'):
        if finalization.get('linear_comment_started') or receipt_preexisting:
            # A receipt written by an earlier attempt means the previous run may
            # already have commented before crashing. Prefer a missing comment to
            # a duplicate externally visible one.
            finalization['linear_comment'] = (
                'skipped-existing-receipt' if receipt_preexisting else 'skipped-after-crash')
        else:
            finalization['linear_comment_started'] = True
            write_batch_journal(journal)
            linear_comment(
                live_issue['id'],
                f'Batched staging qualification passed. Candidate {candidate} is included in '
                f'batch {journal["batch_id"]} at {new}. Full validation ran once on the combined '
                f'tree; log: {journal["validation_log"]}; batch record: {journal["batch_record"]}. '
                'Integration promotion remains separate.',
            )
            finalization['linear_comment'] = 'posted'
        write_batch_journal(journal)

    if not finalization.get('linear_done'):
        states = live_issue['team']['states']['nodes']
        done = [state['id'] for state in states if state['name'] == 'Done']
        if len(done) != 1:
            raise RuntimeError(f'Could not identify unique Done state for {issue_id}')
        update = graphql(
            '''mutation($id:String!,$input:IssueUpdateInput!){issueUpdate(id:$id,input:$input){success issue{state{name}}}}''',
            {'id': live_issue['id'], 'input': {'stateId': done[0]}})
        if not update['issueUpdate']['success'] or update['issueUpdate']['issue']['state']['name'] != 'Done':
            raise RuntimeError(f'Linear did not confirm {issue_id} Done after staging')
        finalization['linear_done'] = True
        write_batch_journal(journal)
    return result


def _resume_journal_locked(journal, repo, repo_cfg, pending, allow_rerun):
    """Resolve one incomplete journal without ever moving the bookmark twice."""
    if journal.get('repo') != repo_cfg.get('name'):
        raise RuntimeError('Batch journal repository does not match configuration')
    if journal.get('staging_bookmark') != repo_cfg.get('staging_bookmark'):
        raise RuntimeError('Batch journal staging bookmark does not match configuration')
    candidates = journal.get('candidates')
    if not isinstance(candidates, list) or not candidates:
        raise RuntimeError('Batch journal has no candidates')
    journal_pairs = _journal_candidate_pairs(journal)
    journal_pending = [record for record in pending
                       if record.get('issue') in _journal_issues(journal)]
    pending_pairs = {(record.get('issue'), record.get('candidate_sha')) for record in journal_pending}

    state = journal.get('state')
    if state == 'completed':
        _archive_journal_pending(journal['repo'], journal, pending)
        return {'status': 'completed', 'batch_id': journal['batch_id'],
                'issues': sorted(_journal_issues(journal))}
    if state not in {'prepared', 'staged', 'finalizing'}:
        raise RuntimeError('Cannot resume batch journal in state ' + str(state))

    old = journal.get('old_staging_sha')
    new = journal.get('new_staging_sha')
    if not RE_SHA.fullmatch(str(old or '')) or not RE_SHA.fullmatch(str(new or '')) or old == new:
        raise RuntimeError('Batch journal has invalid staging tips')
    staging = journal['staging_bookmark']
    current = jj_commit(repo, staging)
    if current == old:
        finalization_started = any(
            (entry.get('finalization') or {}) for entry in candidates)
        if state == 'prepared' or not finalization_started:
            if allow_rerun:
                if pending_pairs and pending_pairs != journal_pairs:
                    # A newer candidate may have replaced this batch's pending
                    # record. Retire the old record; leave the newer one alone.
                    _archive_journal_pending(journal['repo'], journal, pending)
                _abandon_batch_journal(journal, 'staging-remained-at-old-tip')
                return {'status': 'rerun', 'batch_id': journal['batch_id'],
                        'issues': sorted(_journal_issues(journal))}
            return {'status': 'rerun-needed', 'batch_id': journal['batch_id'],
                    'issues': sorted(_journal_issues(journal))}
        raise RuntimeError(
            f"Batch journal {journal['batch_id']} says staging advanced but {staging} is still at the old tip")

    if current != new:
        included = jj(repo, 'log', '--no-graph', '-r',
                      f'({new}) & ancestors({staging})', '-T', 'commit_id')
        if included != new:
            raise RuntimeError(
                f"Qualified batch {journal['batch_id']} is neither the staging tip nor its ancestor; holding fail-closed")
    for entry in candidates:
        candidate = entry['candidate_sha']
        if jj(repo, 'log', '--no-graph', '-r',
              f'({candidate}) & ancestors({staging})', '-T', 'commit_id') != candidate:
            raise RuntimeError(f"{entry['issue']} candidate is absent from qualified staging history")

    if state == 'prepared':
        # The bookmark may have moved before a post-move signature check
        # failed. Re-run that verification before any finalization, otherwise a
        # crash could turn an unverified staging result into an accepted one.
        if journal.get('routine_attestation'):
            signing = _routine_signing_config()
            first = candidates[0]
            _verify_routine_stage(
                signing, repo, first['issue'], first['candidate_sha'], staging,
                journal['routine_attestation'],
            )
        journal['state'] = 'staged'
        journal['staged_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        write_batch_journal(journal)
    journal['state'] = 'finalizing'
    write_batch_journal(journal)

    default_record = STAGE_ROOT / 'batch-records' / journal['repo'] / f"{journal['batch_id']}.json"
    journal['batch_record'] = str(journal.get('batch_record') or default_record)
    atomic_write_json(Path(journal['batch_record']), _batch_record_from_journal(journal))

    for entry in candidates:
        _finalize_batch_candidate(journal, entry, repo, repo_cfg)

    journal['state'] = 'completed'
    journal['completed_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    write_batch_journal(journal)
    _archive_journal_pending(journal['repo'], journal, pending)
    return {'status': 'finalized', 'batch_id': journal['batch_id'],
            'issues': sorted(_journal_issues(journal))}


def _resume_incomplete_batches_locked(repo_name, repo_cfg, repo, staging, pending, selected_issues,
                                      allow_rerun, selected_candidates=None, include_completed=False):
    journals = load_batch_journals(repo_name, staging=staging, include_completed=include_completed)
    journals = [journal for journal in journals if journal.get('state') != 'abandoned']
    if selected_issues is not None:
        selected = set(selected_issues)
        journals = [journal for journal in journals if _journal_issues(journal) == selected]
    if selected_candidates is not None:
        candidates = set(selected_candidates)
        journals = [journal for journal in journals
                    if _journal_candidate_pairs(journal) == candidates]
    if len(journals) > 1:
        incomplete = [journal for journal in journals if journal.get('state') != 'completed']
        if incomplete:
            journals = incomplete
        elif include_completed:
            journals = [max(journals, key=lambda journal: (
                str(journal.get('prepared_at') or ''), str(journal.get('updated_at') or '')))]
        if len(journals) > 1:
            raise RuntimeError('Multiple incomplete batch journals match the selected issues')
    if not journals:
        return {'status': 'none', 'finalized_issues': [], 'completed_issues': [],
                'rerun_issues': [], 'batch_ids': []}

    results = [
        _resume_journal_locked(journal, repo, repo_cfg, pending, allow_rerun)
        for journal in journals
    ]
    finalized = [issue for result in results if result['status'] == 'finalized'
                 for issue in result['issues']]
    completed = [issue for result in results if result['status'] == 'completed'
                 for issue in result['issues']]
    rerun = [issue for result in results if result['status'] in {'rerun', 'rerun-needed'}
             for issue in result['issues']]
    if finalized:
        status = 'finalized'
    elif completed:
        status = 'completed'
    elif any(result['status'] == 'rerun' for result in results):
        status = 'rerun'
    elif rerun:
        status = 'rerun-needed'
    else:
        status = 'none'
    return {
        'status': status,
        'finalized_issues': finalized,
        'completed_issues': completed,
        'rerun_issues': rerun,
        'batch_ids': [result['batch_id'] for result in results],
        'results': results,
    }


def resume_incomplete_batches_for_config(repo_name, repo_cfg, selected_issues=None,
                                         allow_rerun=False, selected_candidates=None,
                                         include_completed=False):
    """Startup recovery using the caller's already-resolved repository config."""
    if not batch_journal_dir(repo_name).is_dir():
        return {'status': 'none', 'finalized_issues': [], 'completed_issues': [],
                'rerun_issues': [], 'batch_ids': []}
    repo = Path(repo_cfg['jj_repo']).expanduser().resolve()
    staging = repo_cfg['staging_bookmark']
    with staging_lock(repo_name, staging):
        # Pending records select which journal may be resumed.  Read them only
        # after taking the same lock as staging writers so a concurrent queue
        # update cannot be paired with stale recovery context.
        pending = _pending_identities(repo_name)
        return _resume_incomplete_batches_locked(
            repo_name, repo_cfg, repo, staging, pending, selected_issues, allow_rerun,
            selected_candidates=selected_candidates, include_completed=include_completed)


def resume_incomplete_batches(repo_name, selected_issues=None, allow_rerun=True):
    """Startup recovery: finish journaled batches without re-advancing staging."""
    if not batch_journal_dir(repo_name).is_dir():
        return {'status': 'none', 'finalized_issues': [], 'completed_issues': [],
                'rerun_issues': [], 'batch_ids': []}
    document = load_repo_config()
    if not document or repo_name not in document.get('repos', {}):
        raise RuntimeError('Unknown configured repository: ' + repo_name)
    repo_cfg = dict(document['repos'][repo_name])
    repo_cfg['name'] = repo_name
    repo_cfg['scopes'] = repo_cfg.get('issues', {})
    result = resume_incomplete_batches_for_config(
        repo_name, repo_cfg, selected_issues, allow_rerun=allow_rerun)
    if allow_rerun and result['status'] == 'rerun':
        issues = result['rerun_issues'] or sorted(selected_issues or [])
        if issues:
            qualify_pending(repo_name, issues)
            result = dict(result, status='rerun-completed')
    return result


def _sync_candidate_registry(repo, receipt):
    """Best-effort registry handoff after the staging commit point."""
    registry_value = os.environ.get('PRF_DEV_CANDIDATE_REGISTRY', '').strip()
    ledger_value = os.environ.get('PRF_DEV_DISPOSITION_LEDGER', '').strip()
    if not registry_value or not ledger_value:
        return None
    try:
        from symphony_candidate_registry import resolve_prf_dev, sync_staging_receipt
        return sync_staging_receipt(
            receipt,
            repo=Path(repo),
            registry=Path(registry_value).expanduser(),
            ledger=Path(ledger_value).expanduser(),
            prf_dev=resolve_prf_dev(),
        )
    except Exception as exc:
        return {'status': 'error', 'error': str(exc)}


def pending_dir(repo_name):
    return STAGE_ROOT / 'pending' / repo_name


def pending_candidate_path(record):
    return pending_dir(record['repo']) / f"{record['issue']}-{record['candidate_sha']}.json"


def batch_journal_dir(repo_name):
    return STAGE_ROOT / 'batch-journals' / repo_name


def batch_journal_path(repo_name, batch_id):
    return batch_journal_dir(repo_name) / f'{batch_id}.json'


def _fsync_directory(path):
    descriptor = os.open(str(path), os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def atomic_write_json(path, document):
    """Atomically replace a JSON file and fsync both the file and its directory."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f'.{path.name}.', suffix='.tmp', dir=str(path.parent))
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, 'w', encoding='utf-8') as stream:
            stream.write(json.dumps(document, indent=2) + '\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return path


def write_batch_journal(journal):
    if journal.get('schema') != 'symphony-staging-batch-journal.v1':
        raise RuntimeError('Invalid batch journal schema')
    batch_id = str(journal.get('batch_id') or '')
    repo_name = str(journal.get('repo') or '')
    for value in (batch_id, repo_name):
        if not re.fullmatch(r'[A-Za-z0-9_.-]+', value) or value in {'.', '..'}:
            raise RuntimeError('Invalid batch journal identity')
    journal['updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    return atomic_write_json(batch_journal_path(repo_name, batch_id), journal)


def _abandon_batch_journal(journal, reason):
    journal['state'] = 'abandoned'
    journal['abandoned_reason'] = reason
    journal['abandoned_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    journal['updated_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    directory = batch_journal_dir(journal['repo']) / 'abandoned'
    atomic_write_json(directory / f"{journal['batch_id']}.json", journal)
    try:
        os.unlink(batch_journal_path(journal['repo'], journal['batch_id']))
    except FileNotFoundError:
        pass
    _fsync_directory(batch_journal_dir(journal['repo']))


def load_batch_journals(repo_name, staging=None, include_completed=False):
    directory = batch_journal_dir(repo_name)
    if not directory.is_dir():
        return []
    journals = []
    for path in sorted(directory.glob('*.json')):
        if path.is_symlink():
            raise RuntimeError('Batch journal must not be a symlink: ' + str(path))
        journal = json.loads(path.read_text(encoding='utf-8'))
        if journal.get('schema') != 'symphony-staging-batch-journal.v1' or journal.get('repo') != repo_name:
            raise RuntimeError('Invalid batch journal: ' + str(path))
        batch_id = str(journal.get('batch_id') or '')
        if (not re.fullmatch(r'[A-Za-z0-9_.-]+', batch_id) or batch_id in {'.', '..'}
                or path.name != f'{batch_id}.json'):
            raise RuntimeError('Invalid batch journal identity: ' + str(path))
        if staging is not None and journal.get('staging_bookmark') != staging:
            continue
        state = journal.get('state')
        if state not in {'prepared', 'staged', 'finalizing', 'completed', 'abandoned'}:
            raise RuntimeError('Invalid batch journal state in ' + str(path))
        if not include_completed and state in {'completed', 'abandoned'}:
            continue
        journals.append(journal)
    return journals


def _journal_issues(journal):
    issues = set()
    for entry in journal.get('candidates') or []:
        issue = entry.get('issue')
        if not re.fullmatch(r'[A-Z][A-Z0-9]*-[0-9]+', str(issue or '')):
            raise RuntimeError('Batch journal has an invalid candidate issue')
        issues.add(issue)
    if not issues:
        raise RuntimeError('Batch journal has no candidates')
    return issues


def _journal_candidate_pairs(journal):
    pairs = set()
    for entry in journal.get('candidates') or []:
        issue = entry.get('issue')
        candidate = entry.get('candidate_sha')
        if not re.fullmatch(r'[A-Z][A-Z0-9]*-[0-9]+', str(issue or '')) or not RE_SHA.fullmatch(str(candidate or '')):
            raise RuntimeError('Batch journal has an invalid candidate identity')
        pairs.add((issue, candidate))
    if not pairs:
        raise RuntimeError('Batch journal has no candidates')
    return pairs


def _pending_identities(repo_name):
    directory = pending_dir(repo_name)
    if not directory.is_dir():
        return []
    identities = []
    for path in sorted(directory.glob('*.json')):
        if path.is_symlink():
            raise RuntimeError('Pending staging record must not be a symlink: ' + str(path))
        record = json.loads(path.read_text(encoding='utf-8'))
        if record.get('schema') != 'symphony-pending-stage.v1' or record.get('repo') != repo_name:
            raise RuntimeError('Invalid pending staging record: ' + str(path))
        identities.append({
            'issue': record.get('issue'),
            'candidate_sha': record.get('candidate_sha'),
            'path': path,
        })
    return identities


def _pending_selection_snapshot(repo_name, selected_issues):
    """Return an exact, lock-comparable snapshot of the selected queue records."""
    selected = set(selected_issues)
    snapshot = []
    for record in _pending_identities(repo_name):
        if record.get('issue') not in selected:
            continue
        path = record['path']
        if path.is_symlink() or not path.is_file():
            raise RuntimeError('Pending staging record must be a regular file: ' + str(path))
        snapshot.append((
            str(record.get('issue')),
            str(record.get('candidate_sha')),
            hashlib.sha256(path.read_bytes()).hexdigest(),
        ))
    return sorted(snapshot)


def _archive_pending_paths(repo_name, batch_id, paths):
    archive = STAGE_ROOT / 'completed-pending' / repo_name / batch_id
    moved = []
    for path in paths:
        path = Path(path)
        if not path.is_file() and not path.is_symlink():
            continue
        archive.mkdir(parents=True, exist_ok=True)
        os.replace(path, archive / path.name)
        moved.append(str(path))
    if moved:
        _fsync_directory(archive)
    return moved


def _archive_journal_pending(repo_name, journal, pending=None):
    journal_pairs = _journal_candidate_pairs(journal)
    pending = _pending_identities(repo_name) if pending is None else pending
    paths = [record['path'] for record in pending
             if (record.get('issue'), record.get('candidate_sha')) in journal_pairs]
    return _archive_pending_paths(repo_name, journal['batch_id'], paths)


def staging_lock_path(repo_name, staging):
    return _shared_staging_lock_path(STAGE_ROOT, repo_name, staging)


def staging_lock(repo_name, staging, held_lock=None):
    return _shared_staging_lock(STAGE_ROOT, repo_name, staging, held_lock)


def linear_issue_for(identifier):
    global ISSUE
    previous = ISSUE
    ISSUE = identifier
    try:
        return linear_issue()
    finally:
        ISSUE = previous


def write_pending_candidate(record):
    directory = pending_dir(record['repo'])
    directory.mkdir(parents=True, exist_ok=True)
    path = pending_candidate_path(record)
    if path.is_symlink():
        raise RuntimeError(f'Pending candidate record must not be a symlink: {path}')
    if path.exists():
        existing = json.loads(path.read_text(encoding='utf-8'))
        stable = (
            'schema', 'issue', 'repo', 'decision_path', 'review_decision_sha256',
            'candidate_sha', 'base_sha', 'bookmark', 'producer', 'changed_paths',
            'qualification_profile', 'candidate_commits', 'reviewed_tests',
        )
        if all(existing.get(key) == record.get(key) for key in stable):
            return path
        raise RuntimeError(f'Pending candidate record already exists; inspect it before retrying: {path}')
    atomic_write_json(path, record)
    return path


def list_pending(repo_name):
    directory = pending_dir(repo_name)
    records = []
    if directory.is_dir():
        for path in sorted(directory.glob('*.json')):
            if path.is_symlink():
                raise RuntimeError('Pending staging record must not be a symlink: ' + str(path))
            record = json.loads(path.read_text(encoding='utf-8'))
            if record.get('schema') != 'symphony-pending-stage.v1' or record.get('repo') != repo_name:
                raise RuntimeError('Invalid pending staging record: ' + str(path))
            records.append({
                'issue': record.get('issue'),
                'candidate_sha': record.get('candidate_sha'),
                'staging_tip_at_screen': record.get('staging_tip_at_screen'),
                'changed_paths': record.get('changed_paths', []),
                'queued_at': record.get('queued_at'),
                'record': str(path),
            })
    print(json.dumps({'repo': repo_name, 'pending': records}, indent=2))


def qualify_pending(repo_name, selected_issues, automatic=False, held_lock=None):
    """Run the full gate once on a compatible batch, then advance trusted staging."""
    if not selected_issues:
        raise RuntimeError('Select one or more explicitly compatible pending issues')
    if automatic and len(selected_issues) != 1:
        raise RuntimeError('Automatic staging admits one exact reviewed candidate at a time')
    document = load_repo_config()
    if not document or repo_name not in document.get('repos', {}):
        raise RuntimeError('Unknown configured repository: ' + repo_name)
    repo_doc = document['repos'][repo_name]
    cfg = dict(repo_doc)
    cfg['name'] = repo_name
    cfg['scopes'] = cfg.get('issues', {})
    repo = Path(cfg['jj_repo']).expanduser().resolve()
    staging = cfg['staging_bookmark']
    directory = pending_dir(repo_name)
    selected = set(selected_issues)
    STAGE_ROOT.mkdir(parents=True, exist_ok=True)
    rerun_batch_ids = []
    if batch_journal_dir(repo_name).is_dir():
        with staging_lock(repo_name, staging, held_lock):
            # Recover journaled batches before relying on pending records: the
            # journal carries the full finalization context.
            pending_identities = _pending_identities(repo_name)
            selected_identities = [
                record for record in pending_identities if record.get('issue') in selected]
            complete_candidate_set = (
                len(selected_identities) == len(selected)
                and all(RE_SHA.fullmatch(str(record.get('candidate_sha') or ''))
                        for record in selected_identities)
            )
            selected_candidates = (
                {(record['issue'], record['candidate_sha']) for record in selected_identities}
                if complete_candidate_set else None
            )
            resume = _resume_incomplete_batches_locked(
                repo_name, cfg, repo, staging, pending_identities,
                selected_issues, allow_rerun=True,
                selected_candidates=selected_candidates,
                include_completed=True)
            if resume['status'] in {'finalized', 'completed'}:
                print(json.dumps({
                    'status': 'qualified',
                    'repo': repo_name,
                    'batch_ids': resume['batch_ids'],
                    'issues': resume['finalized_issues'] or resume['completed_issues'],
                    'resumed': True,
                }, indent=2))
                return
            rerun_batch_ids = resume['batch_ids'] if resume['status'] == 'rerun' else []
    if not directory.is_dir():
        raise RuntimeError('No pending staging candidates for ' + repo_name)
    pending = []
    selected = set(selected_issues)
    for path in sorted(directory.glob('*.json')):
        if path.is_symlink():
            raise RuntimeError('Pending staging record must not be a symlink: ' + str(path))
        record = json.loads(path.read_text(encoding='utf-8'))
        if (record.get('schema') != 'symphony-pending-stage.v1' or record.get('repo') != repo_name
                or not re.fullmatch(r'[A-Z][A-Z0-9]*-[0-9]+', str(record.get('issue', '')))
                or not RE_SHA.fullmatch(str(record.get('candidate_sha', '')))
                or not RE_SHA.fullmatch(str(record.get('base_sha', '')))):
            raise RuntimeError('Invalid pending staging record: ' + str(path))
        if selected and record.get('issue') not in selected:
            continue
        record['path'] = path
        pending.append(record)
    if not pending:
        raise RuntimeError('No pending candidates selected')
    if selected and selected != {record['issue'] for record in pending}:
        raise RuntimeError('Requested pending issue set was not found exactly')
    if len({record['issue'] for record in pending}) != len(pending):
        raise RuntimeError('Multiple pending candidates for one issue; reconcile first')
    repo_doc = document['repos'][repo_name]
    for record in pending:
        issue_id = record['issue']
        expected_producer = (Path(repo_doc['producer_root']).expanduser() / issue_id).resolve()
        expected_bookmark = repo_doc.get('bookmark_prefix', 'symphony/') + issue_id
        if (Path(record['producer']).expanduser().resolve() != expected_producer
                or record.get('bookmark') != expected_bookmark):
            raise RuntimeError(f'{issue_id} pending record has unexpected producer or bookmark provenance')
        decision_path = Path(record['decision_path']).resolve()
        expected_decision_root = (Path(repo_doc['reviewer_root']).expanduser() / issue_id).resolve()
        if decision_path.parent != expected_decision_root or not decision_path.is_file():
            raise RuntimeError(f'{issue_id} reviewer decision is missing or outside its designated workspace')
        decision_bytes = decision_path.read_bytes()
        if hashlib.sha256(decision_bytes).hexdigest() != record.get('review_decision_sha256'):
            raise RuntimeError(f'{issue_id} reviewer decision changed after it was queued')
        decision = json.loads(decision_bytes)
        if (decision.get('schema') != 'symphony-pilot-review-decision.v1'
                or decision.get('issue') != issue_id or decision.get('verdict') != 'approved'
                or decision.get('candidate_sha') != record['candidate_sha']
                or decision.get('base_sha') != record['base_sha']
                or decision.get('reviewed_tests') != record['reviewed_tests']):
            raise RuntimeError(f'{issue_id} pending record no longer matches its exact reviewer decision')
        producer = Path(record['producer']).expanduser().resolve()
        current = run(['git', '-C', str(producer), 'rev-parse', 'refs/heads/' + record['bookmark']])
        if current != record['candidate_sha']:
            raise RuntimeError(f'{issue_id} candidate changed after review; re-review required')
        allowed = repo_doc.get('issues', {}).get(issue_id) or []
        files = run(['git', '-C', str(producer), 'diff', '--name-only',
                     f"{record['base_sha']}..{record['candidate_sha']}"]).splitlines()
        if files != record['changed_paths'] or not files or any(not path_allowed(path, allowed) for path in files):
            raise RuntimeError(f'{issue_id} changed paths or configured scope differ from the queued candidate')
        stored_profile = record.get('qualification_profile')
        if stored_profile is not None and not isinstance(stored_profile, dict):
            raise RuntimeError(f'{issue_id} pending qualification profile is malformed')
        profile = None
        if repo_name == 'prf':
            if automatic:
                if stored_profile is None:
                    raise RuntimeError(f'{issue_id} automatic staging requires the profile pinned during review')
                profile = candidate_qualification_profile(repo_doc, files)
                if not profile.get('automated_source_staging'):
                    raise RuntimeError(f'{issue_id} profile {profile.get("profile_id")} does not permit automatic staging')
                if profile != stored_profile:
                    raise RuntimeError(f'{issue_id} qualification profile or policy digest changed after review')
            elif stored_profile is not None:
                # Manual batch qualification may proceed from the exact pinned
                # profile even when the automatic policy root is unavailable.
                try:
                    profile = candidate_qualification_profile(repo_doc, files)
                except RuntimeError:
                    profile = stored_profile
                else:
                    if profile != stored_profile:
                        raise RuntimeError(f'{issue_id} qualification profile or policy digest changed after review')
        record['_resolved_qualification_profile'] = profile
    path_owners = {}
    for record in pending:
        for changed_path in record['changed_paths']:
            path_owners.setdefault(changed_path, []).append(record['issue'])
    overlaps = {path: owners for path, owners in path_owners.items() if len(owners) > 1}
    if overlaps:
        raise RuntimeError('Batch candidates overlap; select a compatible subset: ' + json.dumps(overlaps, sort_keys=True))

    routine_source_mode = automatic or any(
        (record.get('_resolved_qualification_profile') or {}).get('profile_id') == 'routine-source'
        for record in pending
    )
    if routine_source_mode and len(pending) != 1:
        raise RuntimeError('Signed routine-source staging admits one exact reviewed candidate at a time')
    signing = _routine_signing_config() if routine_source_mode else None
    pending_snapshot = _pending_selection_snapshot(repo_name, selected)
    with staging_lock(repo_name, staging, held_lock):
        if _pending_selection_snapshot(repo_name, selected) != pending_snapshot:
            raise RuntimeError('Pending queue changed while waiting for the staging lock; inspect and retry')
        old = jj_commit(repo, staging)
        revisions = []
        for record in pending:
            issue_id = record['issue']
            live_issue = linear_issue_for(issue_id)
            if live_issue['state']['name'] != 'In Review':
                raise RuntimeError(f'{issue_id} is no longer In Review')
            if automatic:
                profile = record.get('_resolved_qualification_profile')
                if not profile or not profile.get('automated_source_staging'):
                    raise RuntimeError(f'{issue_id} qualification policy no longer permits automatic staging')
            stage_eligibility(issue_id, old, require_receipts=automatic or routine_source_mode)
            producer = Path(record['producer'])
            current = run(['git', '-C', str(producer), 'rev-parse', 'refs/heads/' + record['bookmark']])
            if current != record['candidate_sha']:
                raise RuntimeError(f'{issue_id} candidate changed after review; re-review required')
            remote = f"symphony_{issue_id.lower().replace('-', '')}_{record['candidate_sha'][:12]}"
            remotes = jj(repo, 'git', 'remote', 'list')
            if not any(line.split(' ', 1)[0] == remote for line in remotes.splitlines()):
                jj(repo, 'git', 'remote', 'add', remote, str(producer))
            elif str(producer) not in next((line for line in remotes.splitlines() if line.startswith(remote + ' ')), ''):
                raise RuntimeError(f'{issue_id} candidate remote points elsewhere')
            jj(repo, 'git', 'fetch', '--remote', remote, '--branch', record['bookmark'])
            revision = f"{record['bookmark']}@{remote}"
            if jj_commit(repo, revision) != record['candidate_sha']:
                raise RuntimeError(f'{issue_id} imported candidate SHA mismatch')
            base_in_staging = jj(repo, 'log', '--no-graph', '-r',
                                 f'({record["base_sha"]}) & ancestors({staging})', '-T', 'commit_id')
            if base_in_staging != record['base_sha']:
                raise RuntimeError(f'{issue_id} base is no longer an ancestor of current staging')
            already_in_staging = jj(repo, 'log', '--no-graph', '-r',
                                    f'({revision}) & ancestors({staging})', '-T', 'commit_id')
            if already_in_staging == record['candidate_sha']:
                raise RuntimeError(f'{issue_id} candidate is already in staging; reconcile its prior batch receipt before retrying')
            revisions.append(revision)

        batch_seed = '\n'.join([old, *sorted(r['candidate_sha'] for r in pending), str(time.time_ns())])
        batch_id = hashlib.sha256(batch_seed.encode()).hexdigest()[:16]
        target = STAGE_ROOT / 'batches' / repo_name / batch_id
        workspace_name = f'symphony-stage-batch-{repo_name}-{batch_id}'
        if target.exists():
            if batch_id not in rerun_batch_ids:
                raise RuntimeError(f'Existing batch workspace; preserve and inspect: {target}')
            archived = target.with_name(target.name + f'.stale-{time.time_ns()}')
            target.rename(archived)
            run(['jj', '--ignore-working-copy', '-R', str(repo),
                 'workspace', 'forget', workspace_name], check=False)
        args = ['jj', '--at-operation', '@', '-R', str(repo), 'workspace', 'add', '--name', workspace_name]
        for revision in [staging, *revisions]:
            args.extend(['--revision', revision])
        args.extend(['--message', f'Qualify reviewed staging batch {batch_id}', str(target)])
        run(args)
        conflicts = jj(target, 'log', '--no-graph', '-r', 'conflicts() & @', '-T', 'commit_id')
        if conflicts:
            raise RuntimeError('Combined batch has conflicts; staging was not advanced')
        log_path = STAGE_ROOT / f'batch-{repo_name}-{batch_id}-validation.log'
        routine_attestation = None
        execution_receipts = []
        run_dir = None
        if routine_source_mode:
            run_dir = _private_record_dir(
                signing['records_root'], pending[0]['issue'], pending[0]['candidate_sha'], batch_id)
            execution_receipts.extend(
                _routine_candidate_checks(repo, pending[0], cfg, signing, run_dir, log_path))
        format_command = cfg.get('format_command')
        if format_command:
            before_format = jj_commit(target, '@')
            before_format_tree = commit_tree(repo, before_format)
            command = [BB if str(part).lower() == 'bb' else part for part in format_command]
            if routine_source_mode:
                result = _run_isolated(command, target, signing['masked_signer_keys'],
                                       extra_mask_paths=signing['masked_host_credentials'], log=log_path)
            else:
                run(command, cwd=target, log=log_path)
            run(['jj', '-R', str(target), 'status'])
            after_format = jj_commit(target, '@')
            if routine_source_mode:
                format_receipt = _record_execution(
                    run_dir, len(execution_receipts), result, before_format_tree,
                    commit_tree(repo, after_format))
                execution_receipts.append(format_receipt)
                if format_receipt['status'] != 'passed':
                    raise RuntimeError(f'Isolated formatter failed or changed the tree; inspect private artifact {format_receipt["ref"]}')
            if after_format != before_format:
                raise RuntimeError('Formatter changed the combined candidate; reformat and re-review before qualification')
        before = jj_commit(target, '@')
        validated_tree = commit_tree(repo, before)
        validation = cfg.get('validation') or [['bb', 'validate'], ['bb', 'backstop']]
        if routine_source_mode:
            stage_receipts, _ = _run_tree_bound_checks(
                repo, target, validation, before, validated_tree,
                signing, run_dir, len(execution_receipts), log_path)
            execution_receipts.extend(stage_receipts)
        else:
            for command in validation:
                argv = [BB if str(part).lower() == 'bb' else part for part in command]
                run(argv, cwd=target, log=log_path)
            run(['jj', '-R', str(target), 'status'])
            if jj_commit(target, '@') != before:
                raise RuntimeError('Full validation changed the candidate tree; staging was not advanced')
        if jj_commit(repo, staging) != old:
            raise RuntimeError('Concurrent stage movement detected; staging was not advanced')
        audits = [
            maybe_audit(repo, record['candidate_sha'], old, before, validated_tree, target, log_path,
                        required_override=automatic or routine_source_mode)
            for record in pending
        ]
        if routine_source_mode:
            routine_attestation = _routine_sign_stage(
                repo, cfg, pending[0], old, before, execution_receipts, signing, run_dir)
            _verify_routine_stage(signing, repo, pending[0]['issue'], pending[0]['candidate_sha'],
                                  before, routine_attestation)
        batch_record_dir = STAGE_ROOT / 'batch-records' / repo_name
        batch_record_path = batch_record_dir / f'{batch_id}.json'
        journal_candidates = []
        for record, revision, audit in zip(pending, revisions, audits, strict=True):
            journal_candidates.append({
                'issue': record['issue'],
                'candidate_sha': record['candidate_sha'],
                'base_sha': record['base_sha'],
                'changed_paths': record['changed_paths'],
                'candidate_commits': record['candidate_commits'],
                'reviewed_tests': record['reviewed_tests'],
                'decision_path': str(record['decision_path']),
                'review_decision_sha256': record.get('review_decision_sha256'),
                'producer': str(record['producer']),
                'revision': revision,
                'qualification_profile': (
                    record.get('_resolved_qualification_profile')
                    or record.get('qualification_profile')),
                'audit': audit,
                'finalization': {},
            })
        journal = {
            'schema': 'symphony-staging-batch-journal.v1',
            'batch_id': batch_id,
            'repo': repo_name,
            'staging_bookmark': staging,
            'state': 'prepared',
            'old_staging_sha': old,
            'new_staging_sha': before,
            'validated_tree': validated_tree,
            'validation': validation,
            'validation_log': str(log_path),
            'execution_receipts': execution_receipts,
            'routine_attestation': routine_attestation,
            'batch_record': str(batch_record_path),
            'candidates': journal_candidates,
            'workspace': str(target),
            'prepared_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        }
        write_batch_journal(journal)
        jj(target, 'bookmark', 'set', '--revision', '@', staging, log=log_path)
        new = jj_commit(repo, staging)
        if new != before:
            raise RuntimeError('Staging bookmark differs from qualified batch tree')
        if routine_source_mode:
            _verify_routine_stage(signing, repo, pending[0]['issue'], pending[0]['candidate_sha'],
                                  staging, routine_attestation)
        journal['state'] = 'staged'
        journal['new_staging_sha'] = new
        journal['staged_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        journal['jj_operation_id'] = jj_op_id(repo)
        write_batch_journal(journal)
        atomic_write_json(batch_record_path, _batch_record_from_journal(journal))
        journal['state'] = 'finalizing'
        write_batch_journal(journal)
        for entry in journal['candidates']:
            _finalize_batch_candidate(journal, entry, repo, cfg)
        journal['state'] = 'completed'
        journal['completed_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
        write_batch_journal(journal)
        _archive_journal_pending(repo_name, journal, pending)
        print(json.dumps({'status': 'qualified', 'repo': repo_name, 'batch_id': batch_id,
                          'issues': [record['issue'] for record in pending], 'old_staging_sha': old,
                          'new_staging_sha': new, 'validation_log': str(log_path)}, indent=2))


def process(decision_path, dry_run=False, manual_apply=False, local=False):
    decision_path = decision_path.resolve()
    if not decision_path.is_file():
        return
    # Gate file is owned by the independent reviewer workspace. Its directory
    # name is the authoritative issue identifier for this decision.
    global ISSUE, BOOKMARK, PRODUCER
    ISSUE = decision_path.parent.name
    if not re.fullmatch(r'[A-Z][A-Z0-9]*-[0-9]+', ISSUE):
        raise RuntimeError('Decision file is not in an issue workspace: '+ISSUE)
    repo_cfg = resolve_repo(ISSUE)
    if repo_cfg.get('workspace_only'):
        raise RuntimeError('Repository has no configured Symphony review/staging handoff: ' + str(repo_cfg.get('name')))
    BOOKMARK = repo_cfg.get('bookmark_prefix', 'symphony/') + ISSUE
    PRODUCER = Path(repo_cfg['producer_root']).expanduser() / ISSUE
    expected_prefix = (Path(repo_cfg['reviewer_root']).expanduser() / ISSUE).resolve()
    if decision_path.parent != expected_prefix:
        raise RuntimeError('Decision file outside designated reviewer workspace')
    document = json.loads(decision_path.read_text(encoding='utf-8'))
    required = {'schema','issue','verdict','candidate_sha','base_sha','reviewed_tests','finding'}
    if set(document) != required or document['schema'] != 'symphony-pilot-review-decision.v1' or document['issue'] != ISSUE or document['verdict'] != 'approved':
        raise RuntimeError('Invalid approval schema or scope')
    candidate, base = document['candidate_sha'], document['base_sha']
    if not RE_SHA.fullmatch(candidate) or not RE_SHA.fullmatch(base) or candidate == base:
        raise RuntimeError('Missing/invalid candidate and base SHA')
    if not local:
        resume = resume_incomplete_batches_for_config(
            repo_cfg['name'], repo_cfg, [ISSUE],
            selected_candidates={(ISSUE, candidate)}, include_completed=True)
        if ISSUE in resume['finalized_issues'] or ISSUE in resume['completed_issues']:
            result_path = decision_path.with_name('integration-result.json')
            if result_path.is_file():
                print(result_path.read_text(encoding='utf-8'), end='')
            else:
                print(json.dumps({
                    'status': 'resumed',
                    'issue': ISSUE,
                    'repo': repo_cfg['name'],
                    'batch_ids': resume['batch_ids'],
                }, indent=2))
            return
    if not isinstance(document['reviewed_tests'], list) or not document['reviewed_tests'] or not all(isinstance(s,str) and len(s)>5 for s in document['reviewed_tests']):
        raise RuntimeError('Missing independent test record')
    if not isinstance(document['finding'],str) or len(document['finding']) < 25:
        raise RuntimeError('Missing substantive independent review finding')
    repo = Path(repo_cfg['jj_repo']).expanduser().resolve()
    if not repo.is_dir() or not (repo/'.jj').is_dir():
        raise RuntimeError('Configured JJ repository is missing: ' + str(repo))
    if not PRODUCER.is_dir() or not (PRODUCER/'.git').exists():
        raise RuntimeError('Producer Git repository missing')
    current = run(['git','-C',str(PRODUCER),'rev-parse','refs/heads/'+BOOKMARK])
    if current != candidate:
        raise RuntimeError('Producer branch advanced or SHA mismatch; re-review exact candidate')
    run(['git','-C',str(PRODUCER),'merge-base','--is-ancestor',base,candidate])
    files = run(['git','-C',str(PRODUCER),'diff','--name-only',f'{base}..{candidate}']).splitlines()
    allowed_paths = repo_cfg['scopes'].get(ISSUE)
    if not allowed_paths and REPO_CONFIG_PATH is None:
        allowed_paths = [line.strip() for line in re.split(r'[\n,]+', os.environ.get('SYMPHONY_ALLOWED_PATHS', '')) if line.strip()]
    if not allowed_paths:
        raise RuntimeError('No approved paths configured for ' + ISSUE + '; refusing to stage an unscoped candidate')
    disallowed = [path for path in files if not path_allowed(path, allowed_paths)]
    if not files or disallowed:
        raise RuntimeError(f'Candidate changed outside the approved paths for {ISSUE}: '+repr(disallowed or files))
    auto_configured = bool(repo_cfg.get('auto_qualify_single_candidate', False))
    automatic_enabled = auto_configured and not local
    qualification_profile = None
    if automatic_enabled:
        # Policy/configuration failures stop here. An unclassifiable candidate
        # must never silently fall back to host execution or automatic staging.
        qualification_profile = candidate_qualification_profile(repo_cfg, files)
    auto_qualify = bool(
        automatic_enabled and qualification_profile
        and qualification_profile.get('automated_source_staging')
    )
    stack = git_stack(PRODUCER, base, candidate, allowed_paths)
    if not local:
        issue = linear_issue()
        if issue['state']['name'] != 'In Review':
            raise RuntimeError('Linear issue is no longer In Review')
    staging = repo_cfg['staging_bookmark']
    full_validation = repo_cfg.get('validation') or [['bb', 'validate'], ['bb', 'backstop']]
    if local or repo_cfg['name'] != 'prf' or REPO_CONFIG_PATH is None:
        validation = full_validation
    else:
        validation = repo_cfg.get('candidate_validation') or [['bb', 'backstop:fast']]
    with staging_lock(repo_cfg['name'], staging) as lock:
        if not local:
            issue = linear_issue()
            if issue['state']['name'] != 'In Review':
                raise RuntimeError('Linear issue is no longer In Review')
            if not dry_run and not automatic_enabled:
                claimed = claim_review(issue)
                if not claimed and not manual_apply:
                    return
                if not claimed and manual_apply:
                    print('Explicit manual apply: proceeding with the saved approved decision')
        if not local:
            stage_eligibility(ISSUE, jj_commit(repo, staging), require_receipts=auto_qualify)
        old = jj_commit(repo,staging)
        # One uniquely named local remote per immutable reviewed commit. Never touch origin.
        remote = f'symphony_{ISSUE.lower().replace("-", "")}_{candidate[:12]}'
        remotes = jj(repo,'git','remote','list')
        if not any(line.split(' ',1)[0] == remote for line in remotes.splitlines()):
            jj(repo,'git','remote','add',remote,str(PRODUCER))
        else:
            if str(PRODUCER) not in next((line for line in remotes.splitlines() if line.startswith(remote+' ')), ''):
                raise RuntimeError('Existing candidate remote points elsewhere')
        jj(repo,'git','fetch','--remote',remote,'--branch',BOOKMARK)
        rev = f'{BOOKMARK}@{remote}'
        if jj_commit(repo,rev) != candidate:
            raise RuntimeError('Imported JJ revision differs from reviewed Git commit')
        base_in_staging = jj(repo, 'log', '--no-graph', '-r',
                             f'({base}) & ancestors({staging})', '-T', 'commit_id')
        if not local and base_in_staging != base:
            raise RuntimeError('Candidate base is no longer an ancestor of current staging')

        # Idempotence: the accepted candidate is already in the staging history.
        candidate_in_staging = jj(repo,'log','--no-graph','-r',f'({rev}) & ancestors({staging})','-T','commit_id')
        original_mode = None
        audit = {'required': False, 'verdict': 'not-run', 'path': None}
        if candidate_in_staging == candidate:
            if not local and repo_cfg['name'] == 'prf':
                raise RuntimeError(f'Candidate is already in {staging}; verify its existing full batch receipt before retrying')
            mode = 'already-staged'
            new = jj_commit(repo,staging)
            validated_tree = commit_tree(repo, new)
            if dry_run:
                print(json.dumps({
                    'dry_run': True,
                    'issue': ISSUE,
                    'repo': repo_cfg['name'],
                    'mode': mode,
                    'candidate_sha': candidate,
                    'base_sha': base,
                    'candidate_commits': stack,
                    'already_staged': True,
                    'bookmark_updated': False,
                    'linear_updated': False,
                }, indent=2))
                return
            stage_log = STAGE_ROOT/f'{ISSUE}-{candidate[:12]}-already-staged.log'
            stage_log.write_text(f'already integrated\nold/new stage={new}\ncandidate={candidate}\nmode={mode}\n')
            prior_path = decision_path.with_name('integration-result.json')
            if prior_path.is_file():
                try:
                    prior = json.loads(prior_path.read_text(encoding='utf-8'))
                except Exception:
                    prior = None
                if prior and prior.get('candidate_sha') == candidate and prior.get('old_staging_sha'):
                    old = prior['old_staging_sha']
                    new = prior.get('new_staging_sha', new)
                    original_mode = prior.get('integration_mode', mode)
                    validated_tree = prior.get('validated_tree', validated_tree)
                    stack = prior.get('candidate_commits', stack)
                    stage_log = Path(prior.get('log', str(stage_log)))
        else:
            if automatic_enabled and dry_run:
                print(json.dumps({
                    'dry_run': True,
                    'issue': ISSUE,
                    'repo': repo_cfg['name'],
                    'candidate_sha': candidate,
                    'base_sha': base,
                    'candidate_commits': stack,
                    'qualification_profile': qualification_profile,
                    'would_auto_qualify': auto_qualify,
                    'bookmark_updated': False,
                    'linear_updated': False,
                }, indent=2))
                return
            if automatic_enabled and not local:
                pending_record = {
                    'schema': 'symphony-pending-stage.v1',
                    'issue': ISSUE,
                    'repo': repo_cfg['name'],
                    'decision_path': str(decision_path),
                    'review_decision_sha256': hashlib.sha256(decision_path.read_bytes()).hexdigest(),
                    'candidate_sha': candidate,
                    'base_sha': base,
                    'bookmark': BOOKMARK,
                    'producer': str(PRODUCER),
                    'changed_paths': files,
                    'qualification_profile': qualification_profile,
                    'candidate_commits': stack,
                    'reviewed_tests': document['reviewed_tests'],
                    'staging_tip_at_screen': old,
                    'queued_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                    'fast_validation': [],
                    'fast_validation_log': None,
                }
                pending_path = pending_candidate_path(pending_record)
                pending_preexisting = pending_path.exists()
                if pending_preexisting:
                    if pending_path.is_symlink() or not pending_path.is_file():
                        raise RuntimeError(f'Pending candidate record is unsafe: {pending_path}')
                    existing_pending = json.loads(pending_path.read_text(encoding='utf-8'))
                    expected = {
                        'issue': ISSUE,
                        'candidate_sha': candidate,
                        'base_sha': base,
                        'review_decision_sha256': pending_record['review_decision_sha256'],
                        'decision_path': str(decision_path),
                    }
                    if any(existing_pending.get(key) != value for key, value in expected.items()):
                        raise RuntimeError(
                            f'Existing pending candidate does not match the approved decision: {pending_path}')
                else:
                    pending_path = write_pending_candidate(pending_record)
                # The durable pending/resume record is written before the
                # review label is removed. A crash after this point is
                # recoverable through --qualify-pending or startup resume.
                claimed = claim_review(issue)
                if not claimed and not manual_apply and not pending_preexisting:
                    print('Review already claimed; pending record retained for resume')
                    return
                if not claimed:
                    print('Resuming the previously claimed pending candidate')
                if auto_qualify:
                    if not pending_preexisting:
                        linear_comment(issue['id'], f'Independent review accepted exact candidate {candidate}. It is queued for isolated candidate checks, signed routine staging, full validation, and the staging audit; no staging bookmark has moved yet.')
                    qualify_pending(repo_cfg['name'], [ISSUE], automatic=True, held_lock=lock)
                else:
                    reason = 'the pinned profile does not permit automatic staging'
                    if not pending_preexisting:
                        linear_comment(issue['id'], f'Review approved and queued for operator-selected batch qualification because {reason}. Candidate {candidate} has not advanced {staging} and has no accepted staging receipt. Pending record: {pending_path}.')
                    print(json.dumps({'status': 'pending-full-qualification', 'issue': ISSUE,
                                      'repo': repo_cfg['name'], 'candidate_sha': candidate,
                                      'staging_tip': old, 'pending_record': str(pending_path)}, indent=2))
                return
            # Prefer a checked fast-forward when staging is an ancestor of the
            # accepted stack. Otherwise use a history-preserving merge commit.
            staging_in_candidate = jj(repo,'log','--no-graph','-r',f'({staging}) & ancestors({rev})','-T','commit_id')
            mode = 'fast-forward' if staging_in_candidate == old else 'merge'
            suffix = '-dry-run' if dry_run else ''
            target = STAGE_ROOT / f'{ISSUE}-{candidate[:12]}-{mode}{suffix}'
            workspace_name = f'symphony-stage-{ISSUE.lower()}-{candidate[:12]}-{mode}{suffix}'
            if target.exists():
                archived = target.with_name(target.name + f'.stale-{int(time.time())}')
                target.rename(archived)
            run(['jj','--ignore-working-copy','-R',str(repo),'workspace','forget',workspace_name], check=False)
            if mode == 'fast-forward':
                jj(repo,'workspace','add','--name',workspace_name,
                    '--revision',rev,'--message',f'Validate {ISSUE} reviewed stack for fast-forward',str(target))
                if jj_commit(target,'@-') != candidate:
                    raise RuntimeError('Fast-forward workspace is not based on the reviewed candidate')
            else:
                jj(repo,'workspace','add','--name',workspace_name,
                    '--revision',staging,'--revision',rev,'--message',f'Integrate {ISSUE} reviewed stack after independent review',str(target))
            log_suffix = '-dry-run-validation.log' if dry_run else '-validation.log'
            stage_log = STAGE_ROOT/f'{ISSUE}-{candidate[:12]}-{mode}{log_suffix}'
            format_command = repo_cfg.get('format_command')
            if format_command:
                format_command = [BB if str(part).lower() == 'bb' else part for part in format_command]
                run(format_command, cwd=target, log=stage_log)
                formatting_diff = run(['jj', '-R', str(target), 'diff', '--stat'])
                if formatting_diff.strip():
                    raise RuntimeError(
                        'Formatting changed the reviewed candidate; run bb fmt in the coding workspace, re-export and re-review. No bookmark update.'
                    )
            before_tests = jj_commit(target,'@')
            validated_tree = commit_tree(repo, before_tests)
            conflicts = jj(target,'log','--no-graph','-r','conflicts() & @','-T','commit_id')
            if conflicts:
                raise RuntimeError('JJ staging workspace contains conflicts; no bookmark update')
            for command in validation:
                command = [BB if str(part).lower() == 'bb' else part for part in command]
                try:
                    run(command,cwd=target,log=stage_log)
                except Exception:
                    if dry_run:
                        print(f'Dry-run validation log: {stage_log}', file=sys.stderr)
                    raise
            if not dry_run:
                audit = maybe_audit(repo, candidate, old, before_tests, validated_tree, target, stage_log)
            if dry_run:
                print(json.dumps({
                    'dry_run': True,
                    'issue': ISSUE,
                    'repo': repo_cfg['name'],
                    'mode': mode,
                    'candidate_sha': candidate,
                    'base_sha': base,
                    'candidate_commits': stack,
                    'validated_tree': validated_tree,
                    'validation_log': str(stage_log),
                    'bookmark_updated': False,
                    'linear_updated': False,
                }, indent=2))
                return
            if jj_commit(target,'@') != before_tests:
                raise RuntimeError('Validation mutated staging commit; no bookmark update')
            if jj_commit(repo,staging) != old:
                raise RuntimeError('Concurrent stage movement detected; no bookmark update')
            if mode == 'fast-forward':
                jj(repo,'bookmark','set','--revision',candidate,staging,log=stage_log)
                new = jj_commit(repo,staging)
                if new != candidate:
                    raise RuntimeError('Fast-forward bookmark did not advance to the reviewed candidate')
            else:
                jj(target,'bookmark','set','--revision','@',staging,log=stage_log)
                new = jj_commit(repo,staging)
                if new != before_tests:
                    raise RuntimeError('Stage bookmark mismatch after integration')
            if jj(repo,'log','--no-graph','-r',f'({rev}) & ancestors({staging})','-T','commit_id') != candidate:
                raise RuntimeError('Candidate not an ancestor of staged history')
            if jj(repo,'log','--no-graph','-r',f'({old}) & ancestors({staging})','-T','commit_id') != old:
                raise RuntimeError('Previous staging head not preserved in ancestry')
        report = {'issue':ISSUE,'repo':repo_cfg['name'],'staging_bookmark':staging,'integration_mode':mode,'original_integration_mode':original_mode,'candidate_sha':candidate,'base_sha':base,'candidate_commits':stack,'old_staging_sha':old,'new_staging_sha':new,'validated_tree':validated_tree,'readmitted':candidate_in_staging == candidate,'log':str(stage_log),'tests':[' '.join(str(x) for x in c) for c in validation],'reviewed_tests':document['reviewed_tests'],'audit':audit}
        if not local:
            receipt = staging_receipt(repo, repo_cfg, candidate, base, stack, old, new, mode,
                                      validated_tree, stage_log, validation,
                                      document['reviewed_tests'], audit)
            report['receipt_path'] = receipt.get('receipt_path')
            report['jj_operation_id'] = receipt.get('jj_operation_id')
            if eligibility is not None:
                eligibility.record_staging(ISSUE, receipt, explicit_config=REPO_CONFIG_PATH)
            registry_result = _sync_candidate_registry(repo, receipt)
            if registry_result is not None:
                report['candidate_registry'] = registry_result
        atomic_write_json(decision_path.with_name('integration-result.json'), report)
        if local:
            print(json.dumps(report,indent=2))
            return
        issue = linear_issue()
        if issue['state']['name'] != 'In Review':
            raise RuntimeError('Issue state changed before final acceptance')
        states = issue['team']['states']['nodes']
        done = [s['id'] for s in states if s['name']=='Done']
        if len(done)!=1:
            raise RuntimeError('Could not identify unique Linear Done state')
        closed_children = close_parent_children(issue, candidate, new)
        if closed_children:
            report['closed_child_issues'] = closed_children
            atomic_write_json(decision_path.with_name('integration-result.json'), report)
        linear_comment(issue['id'], f'**Independent review + JJ integration passed.** Repository `{repo_cfg["name"]}`; mode `{mode}`; reviewed stack `{len(stack)}` commit(s) ending `{candidate}` (base `{base}`) preserved in local `{staging}` tip `{new}` (previous `{old}`). Integration validation: ' + ', '.join(' '.join(str(x) for x in c) for c in validation) + f' passed. Full local log: `{stage_log}`. No GitHub main merge or chain deployment.')
        result = graphql('''mutation($id:String!,$input:IssueUpdateInput!){issueUpdate(id:$id,input:$input){success issue{state{name}}}}''',
            {'id':issue['id'],'input':{'stateId':done[0]}})
        if not result['issueUpdate']['success'] or result['issueUpdate']['issue']['state']['name'] != 'Done':
            raise RuntimeError('Linear did not confirm issue Done')
        print(json.dumps(report,indent=2))

if __name__ == '__main__':
    if sys.argv[1:2] == ['--list-pending']:
        if len(sys.argv) != 3:
            sys.exit('Usage: symphony-stage-reviewed.py --list-pending <repo-name>')
        try:
            list_pending(sys.argv[2])
        except Exception as e:
            sys.exit('Pending staging listing failed: ' + str(e))
        sys.exit(0)
    if sys.argv[1:2] == ['--qualify-pending']:
        if len(sys.argv) < 3:
            sys.exit('Usage: symphony-stage-reviewed.py --qualify-pending <repo-name> <ISSUE ...>')
        try:
            qualify_pending(sys.argv[2], sys.argv[3:])
        except Exception as e:
            sys.exit('Batched staging qualification blocked: ' + str(e))
        sys.exit(0)
    if sys.argv[1:2] == ['--preflight']:
        try:
            ISSUE = sys.argv[2] if len(sys.argv) > 2 else os.environ.get('SYMPHONY_ISSUE')
            if not ISSUE or not re.fullmatch(r'[A-Z][A-Z0-9]*-[0-9]+', ISSUE):
                raise RuntimeError('Set SYMPHONY_ISSUE or pass --preflight <ISSUE>')
            cfg = resolve_repo(ISSUE)
            BOOKMARK = cfg.get('bookmark_prefix', 'symphony/') + ISSUE
            PRODUCER = Path(cfg['producer_root']).expanduser() / ISSUE
            repo = Path(cfg['jj_repo']).expanduser().resolve()
            if not (repo/'.jj').is_dir():
                raise RuntimeError('Given repository has no .jj directory: ' + str(repo))
            staging = cfg['staging_bookmark']
            validation = cfg.get('validation') or [['bb','validate'],['bb','backstop']]
            print('Repo config:', REPO_CONFIG_PATH or '<legacy-prf>')
            print('Repo:', cfg['name'])
            print('JJ repo:', repo)
            print('Staging bookmark:', staging, '=', jj_commit(repo, staging))
            print('Git:', run(['git', '--version']))
            print('JJ:', run(['jj', '--version']))
            print('bb:', run([BB, '--version']))
            print('Issue:', ISSUE)
            print('Producer:', PRODUCER, 'exists:', PRODUCER.is_dir())
            print('Bookmark:', BOOKMARK)
            print('Allowed paths:', repr(cfg['scopes'].get(ISSUE) or os.environ.get('SYMPHONY_ALLOWED_PATHS','')))
            print('Validation:', [' '.join(str(x) for x in c) for c in validation])
            if cfg['name'] == 'prf':
                evm_root_value = os.environ.get('PRF_EVM_ROOT')
                if not evm_root_value:
                    raise RuntimeError('PRF_EVM_ROOT must be set in the local environment config')
                evm_root = Path(evm_root_value).expanduser().resolve()
                fixture = evm_root / 'evidence/composed-pro-rata-v2-settlement/manifest.json'
                print('PRF_EVM_ROOT:', evm_root, 'exists:', evm_root.is_dir())
                print('Composed settlement fixture:', fixture, 'exists:', fixture.is_file())
                if not evm_root.is_dir() or not fixture.is_file():
                    raise RuntimeError('PRF_EVM_ROOT or composed settlement manifest is missing')
            if cfg.get('auto_qualify_single_candidate'):
                if shutil.which('bwrap') is None:
                    raise RuntimeError('bwrap is required for automatic staging')
                if not Path('/workspace').is_dir():
                    raise RuntimeError(
                        'Automatic staging requires a host /workspace mountpoint'
                    )
                profile = candidate_qualification_profile(cfg, [])
                signing = _routine_signing_config()
                print('Automatic qualification profile:', profile.get('profile_id'))
                print('Automatic policy SHA-256:', profile.get('policy_sha256'))
                print('Routine signing principals:', signing['coder_principal'],
                      signing['reviewer_principal'], signing['stager_principal'])
            print('LINEAR_API_KEY present:', bool(os.environ.get('LINEAR_API_KEY')))
            print('Preflight read-only; no bookmark, issue, remote or working tree was changed')
        except Exception as e:
            sys.exit('Preflight blocked: '+str(e))
        sys.exit(0)
    plan_mode = sys.argv[1:2] == ['--plan']
    admit_local = sys.argv[1:2] == ['--admit-local']
    dry_run = sys.argv[1:2] == ['--dry-run']
    manual_apply = sys.argv[1:2] == ['--apply-approved']
    explicit_mode = plan_mode or admit_local or dry_run or manual_apply
    if len(sys.argv) != (3 if explicit_mode else 2):
        sys.exit('Usage: symphony-stage-reviewed.py --preflight [ISSUE] | --plan DECISION.json | --dry-run DECISION.json | --apply-approved DECISION.json | --admit-local DECISION.json | DECISION.json')
    path=Path(sys.argv[2] if explicit_mode else sys.argv[1])
    if not path.is_file():
        print('No approval decision: nothing to stage')
        sys.exit(0)
    try:
        if plan_mode:
            print(json.dumps(plan(path), indent=2))
        else:
            process(path, dry_run=dry_run, manual_apply=manual_apply, local=admit_local)
    except Exception as e:
        print('Integration blocked: '+str(e), file=sys.stderr)
        if not dry_run and not admit_local:
            suspend_review(str(e))
        sys.exit(1)
