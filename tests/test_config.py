#!/usr/bin/env python3
"""Tests for config helpers (Git-Bash path healing)."""

import os
import sys
import unittest

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..", "scripts")
sys.path.insert(0, os.path.abspath(_SCRIPTS))

import config  # noqa: E402


class TestFixMsysPath(unittest.TestCase):
    def test_heals_git_bash_prefix(self):
        self.assertEqual(
            config.fix_msys_path("C:/Program Files/Git/home/media/music"),
            "/home/media/music")

    def test_heals_backslash_variant(self):
        self.assertEqual(
            config.fix_msys_path("C:\\Program Files\\Git\\home\\media"),
            "/home/media")

    def test_keeps_plain_linux_path(self):
        self.assertEqual(config.fix_msys_path("/home/media/music"),
                         "/home/media/music")

    def test_keeps_windows_path(self):
        self.assertEqual(config.fix_msys_path("D:/Music/Playlist"),
                         "D:/Music/Playlist")

    def test_empty(self):
        self.assertEqual(config.fix_msys_path(""), "")


if __name__ == "__main__":
    unittest.main()