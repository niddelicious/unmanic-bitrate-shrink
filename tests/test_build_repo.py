"""The published repository points Unmanic at the GitHub mirror, never at git.nidde.nu."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from typing import Any, Dict

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))

import build_repo  # noqa: E402

GITHUB = "https://raw.githubusercontent.com/niddelicious/unmanic-bitrate-shrink/repo/"


class BaseUrlTest(unittest.TestCase):
    def build(self, base_url: str) -> Dict[str, Any]:
        with tempfile.TemporaryDirectory() as out:
            build_repo.build(out, base_url, build_repo.discover())
            with open(os.path.join(out, "repo.json"), encoding="utf-8") as f:
                data: Dict[str, Any] = json.load(f)
            return data

    def test_default_base_url_is_the_github_mirror(self) -> None:
        self.assertEqual(build_repo.DEFAULT_BASE_URL, GITHUB)

    def test_default_base_url_is_not_forgejo(self) -> None:
        self.assertNotIn("git.nidde.nu", build_repo.DEFAULT_BASE_URL)

    def test_repo_json_uses_the_given_base_url(self) -> None:
        repo = self.build(GITHUB)["repo"]
        self.assertEqual(repo["repo_data_directory"], GITHUB)
        self.assertEqual(repo["repo_data_url"], GITHUB + "repo.json")

    def test_repo_json_has_no_forgejo_urls_with_the_default(self) -> None:
        text = json.dumps(self.build(build_repo.DEFAULT_BASE_URL))
        self.assertNotIn("git.nidde.nu", text)

    def test_publish_workflow_uses_the_github_mirror(self) -> None:
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
        with open(os.path.join(root, ".forgejo", "workflows", "publish.yml"), encoding="utf-8") as f:
            workflow = f.read()
        self.assertIn(f"PUBLIC_BASE_URL: {GITHUB}", workflow)
        self.assertNotIn("/raw/branch/repo/", workflow)


if __name__ == "__main__":
    unittest.main()
