#!/usr/bin/env python3
"""Read the versioned Symphony repository scope for an issue."""
import argparse
import fnmatch
import json
import os
from pathlib import Path

from local_env import load_local_env

load_local_env()

DEFAULT_CONFIG = Path(__file__).resolve().parents[1] / 'symphony-repos.json'
FIELDS = (
    'name', 'remote', 'jj_repo', 'producer_root', 'reviewer_root',
    'staging_bookmark', 'bookmark_prefix', 'workspace_prefix', 'validation',
)


def load(path=None):
    path = Path(path or os.environ.get('SYMPHONY_REPO_CONFIG') or DEFAULT_CONFIG).expanduser()
    document = json.loads(os.path.expandvars(path.read_text(encoding='utf-8')))
    if document.get('schema') != 'symphony-repo-scopes.v1':
        raise SystemExit('unsupported repo config schema: ' + str(document.get('schema')))
    return document


def resolve_repo_name(document, issue):
    """Resolve an exact issue mapping first, then a unique wildcard mapping."""
    mapping = document.get('issue_repos', {})
    if issue in mapping:
        return mapping[issue]
    matches = {
        repo_name
        for pattern, repo_name in mapping.items()
        if any(token in pattern for token in ('*', '?', '['))
        and fnmatch.fnmatchcase(issue, pattern)
    }
    if len(matches) > 1:
        raise SystemExit('ambiguous repository scope for ' + issue + ': ' + ', '.join(sorted(matches)))
    return next(iter(matches)) if matches else None


def resolve(document, issue):
    repo_name = resolve_repo_name(document, issue)
    if not repo_name:
        raise SystemExit('no repository scope configured for ' + issue)
    repo = document.get('repos', {}).get(repo_name)
    if not repo:
        raise SystemExit('unknown repository for ' + issue + ': ' + repo_name)
    result = dict(repo)
    result['name'] = repo_name
    result['scopes'] = repo.get('issues', {})
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--issue', required=True)
    parser.add_argument('--field', required=True, choices=FIELDS + ('scopes', 'repo'))
    parser.add_argument('--config', default=None)
    args = parser.parse_args()
    result = resolve(load(args.config), args.issue)
    value = result[args.field]
    if isinstance(value, (dict, list)):
        print(json.dumps(value, separators=(',', ':')))
    else:
        print(value)


if __name__ == '__main__':
    main()
