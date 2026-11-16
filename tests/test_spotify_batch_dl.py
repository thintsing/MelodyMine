#!/usr/bin/env python3
"""Regression tests for spotify_batch_dl.download_track output identification.

Concurrent workers share one output directory; the old before/after directory
diff let a worker tag a file downloaded by another worker. The fix reads the
final path yt-dlp prints via --print after_move:filepath.
"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..", "scripts")
sys.path.insert(0, os.path.abspath(_SCRIPTS))

import spotify_batch_dl as sb  # noqa: E402


class TestDownloadTrackOwnFile(unittest.TestCase):
    def test_returns_own_file_not_concurrent_neighbor(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)

            def fake_stream(cmd, env=None, lines_capture=None):
                self.assertIn("after_move:filepath", cmd)
                (out / "neighbor song.mp3").write_bytes(b"x")
                mine = out / "my song.mp3"
                mine.write_bytes(b"x")
                if lines_capture is not None:
                    lines_capture.append(str(mine))
                return 0

            with mock.patch.object(sb, "run_streaming", side_effect=fake_stream):
                got = sb.download_track("A", "T", out, python_exe="py", ffmpeg_exe="ff")
            self.assertEqual(got, out / "my song.mp3")

    def test_nonzero_exit_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(sb, "run_streaming", return_value=1):
                got = sb.download_track("A", "T", Path(td), python_exe="py", ffmpeg_exe="ff")
            self.assertIsNone(got)

    def test_no_printed_path_returns_none(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)

            def fake_stream(cmd, env=None, lines_capture=None):
                (out / "unreported.mp3").write_bytes(b"x")
                return 0

            with mock.patch.object(sb, "run_streaming", side_effect=fake_stream):
                got = sb.download_track("A", "T", out, python_exe="py", ffmpeg_exe="ff")
            self.assertIsNone(got)


if __name__ == "__main__":
    unittest.main()