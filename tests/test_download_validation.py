#!/usr/bin/env python3
"""Tests for download integrity validation (DRM blobs, wrong-length files)."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..", "scripts")
sys.path.insert(0, os.path.abspath(_SCRIPTS))

import music_helper  # noqa: E402
from melodymine_common import find_ffmpeg  # noqa: E402
from metadata import verify_audio_file  # noqa: E402


def _make_mp3(ffmpeg, dest, seconds=2):
    subprocess.run([ffmpeg, "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}",
                    str(dest)], check=True, capture_output=True)
    return dest


class TestVerifyAudioFile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = find_ffmpeg(sys.executable)
        if not cls.ffmpeg:
            raise unittest.SkipTest("ffmpeg unavailable")

    def test_garbage_payload_is_rejected(self):
        # A DRM/encrypted blob: right size, unparseable content.
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "fake.mp3"
            f.write_bytes(bytes(range(256)) * 1024)  # 256 KB of noise
            res = verify_audio_file(str(f), python=sys.executable)
        self.assertFalse(res["ok"])
        self.assertIn("unrecognized audio", res.get("error", ""))

    def test_valid_audio_passes_with_duration(self):
        with tempfile.TemporaryDirectory() as td:
            f = _make_mp3(self.ffmpeg, Path(td) / "ok.mp3")
            res = verify_audio_file(str(f), python=sys.executable, min_size_kb=10)
        self.assertTrue(res["ok"])
        self.assertIn("duration_s", res)


class TestPreviewClipGuard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = find_ffmpeg(sys.executable)
        if not cls.ffmpeg:
            raise unittest.SkipTest("ffmpeg unavailable")

    def test_short_preview_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            f = _make_mp3(self.ffmpeg, Path(td) / "clip.mp3", seconds=2)
            err = music_helper._preview_clip_error(sys.executable, str(f), 240)
        self.assertIsNotNone(err)
        self.assertIn("preview clip", err)

    def test_overlong_file_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            f = _make_mp3(self.ffmpeg, Path(td) / "long.mp3", seconds=8)
            err = music_helper._preview_clip_error(sys.executable, str(f), 2)
        self.assertIsNotNone(err)
        self.assertIn("wrong-length", err)

    def test_normal_length_passes(self):
        with tempfile.TemporaryDirectory() as td:
            f = _make_mp3(self.ffmpeg, Path(td) / "song.mp3", seconds=2)
            err = music_helper._preview_clip_error(sys.executable, str(f), 2)
        self.assertIsNone(err)


if __name__ == "__main__":
    unittest.main()