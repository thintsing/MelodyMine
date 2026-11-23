#!/usr/bin/env python3
"""Tests for the MCP server argv builders and the _run wrapper (no mcp needed)."""

import os
import sys
import unittest
from unittest import mock

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..", "scripts")
sys.path.insert(0, os.path.abspath(_SCRIPTS))

import mcp_server  # noqa: E402


class TestArgvBuilders(unittest.TestCase):
    def test_search_argv(self):
        argv = mcp_server.build_search_argv("周杰伦 稻香", "kuwo", 10)
        self.assertIn("search", argv)
        self.assertIn("--json", argv)
        self.assertIn("--platform", argv)
        self.assertIn("kuwo", argv)
        self.assertEqual(argv[-1], "10")

    def test_download_argv_defaults(self):
        argv = mcp_server.build_download_argv("query")
        self.assertIn("download", argv)
        self.assertIn("--format", argv)
        self.assertIn("auto", argv)
        self.assertNotIn("--platform", argv)

    def test_playlist_argv(self):
        argv = mcp_server.build_playlist_argv("p.json", quality="mp3",
                                              concurrent=6, upload_plex=True)
        self.assertIn("spotify_batch_dl.py", " ".join(argv))
        self.assertIn("--quality", argv)
        self.assertIn("--upload-plex", argv)

    def test_dups_argv_dry_run(self):
        argv = mcp_server.build_dups_argv("p.json")
        self.assertNotIn("--delete", argv)

    def test_lyrics_sync_argv(self):
        argv = mcp_server.build_lyrics_sync_argv("/music", dry_run=False)
        self.assertNotIn("--dry-run", argv)


class TestRunWrapper(unittest.TestCase):
    def test_run_success(self):
        fake = mock.Mock(returncode=0, stdout="ok\n", stderr="")
        with mock.patch.object(mcp_server.subprocess, "run", return_value=fake):
            res = mcp_server._run(["echo", "hi"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["stdout"], "ok")

    def test_run_failure_trims_stderr(self):
        fake = mock.Mock(returncode=1, stdout="", stderr="x" * 5000)
        with mock.patch.object(mcp_server.subprocess, "run", return_value=fake):
            res = mcp_server._run(["false"])
        self.assertFalse(res["ok"])
        self.assertLessEqual(len(res["stderr_tail"]), 2000)

    def test_run_timeout(self):
        with mock.patch.object(mcp_server.subprocess, "run",
                               side_effect=mcp_server.subprocess.TimeoutExpired("x", 1)):
            res = mcp_server._run(["sleep", "1"])
        self.assertFalse(res["ok"])
        self.assertIn("timed out", res["stderr_tail"])


if __name__ == "__main__":
    unittest.main()