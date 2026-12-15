#!/usr/bin/env python3
"""Tests for exact and wildcard repository scope resolution."""
import unittest

from repo_config import resolve, resolve_repo_name


class RepoConfigTests(unittest.TestCase):
    def setUp(self):
        self.document = {
            "schema": "symphony-repo-scopes.v1",
            "repos": {
                "prf": {"jj_repo": "/tmp/prf", "issues": {"PRO-1": ["src/"]}},
                "prf-evm": {"jj_repo": "/tmp/prf-evm", "issues": {"PRO-1": ["contracts/"]}},
            },
            "issue_repos": {
                "PRO-1": "prf-evm",
                "PRO-*": "prf",
            },
        }

    def test_exact_mapping_wins_over_wildcard(self):
        self.assertEqual("prf-evm", resolve_repo_name(self.document, "PRO-1"))
        self.assertEqual("prf-evm", resolve(self.document, "PRO-1")["name"])

    def test_wildcard_resolves_dynamic_integration_review_issue(self):
        self.assertEqual("prf", resolve_repo_name(self.document, "PRO-901"))
        self.assertEqual("prf", resolve(self.document, "PRO-901")["name"])

    def test_unknown_issue_without_wildcard_returns_none(self):
        document = {"issue_repos": {"PRO-1": "prf-evm"}}
        self.assertIsNone(resolve_repo_name(document, "PRO-901"))

    def test_ambiguous_wildcards_fail_closed(self):
        document = {"issue_repos": {"PRO-*": "prf", "*-901": "prf-evm"}}
        with self.assertRaises(SystemExit):
            resolve_repo_name(document, "PRO-901")


if __name__ == "__main__":
    unittest.main()