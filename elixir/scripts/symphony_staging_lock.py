#!/usr/bin/env python3
"""Shared advisory lock for Symphony staging bookmark writers."""
from __future__ import annotations

import fcntl
import re
from contextlib import contextmanager
from pathlib import Path


def staging_lock_path(stage_root, repo_name, staging):
    stage_root = Path(stage_root)
    lock_name = 'agent-' + re.sub(
        r'[^a-z0-9]+', '-', (str(repo_name) + '-' + str(staging)).lower()
    ) + '.lock'
    stage_root.mkdir(parents=True, exist_ok=True)
    return stage_root / lock_name


@contextmanager
def staging_lock(stage_root, repo_name, staging, held_lock=None):
    """Hold the lane lock, or reuse a caller-owned descriptor."""
    if held_lock is not None:
        yield held_lock
        return
    with open(staging_lock_path(stage_root, repo_name, staging), 'a+', encoding='utf-8') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock