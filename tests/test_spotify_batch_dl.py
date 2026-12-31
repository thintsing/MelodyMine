#!/usr/bin/env python3
"""Tests for spotify_batch_dl: download guard, match pickers, tag writer."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..", "scripts")
sys.path.insert(0, os.path.abspath(_SCRIPTS))

import spotify_batch_dl as sb  # noqa: E402
from melodymine_common import find_ffmpeg  # noqa: E402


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


class TestMatchPickers(unittest.TestCase):
    def test_kuwo_requires_artist_match(self):
        results = [
            {"title": "Gossip", "artist": "Someone Else", "music_id": "1", "duration": 200},
            {"title": "Gossip", "artist": "Limage", "music_id": "2", "duration": 200},
        ]
        got = sb.pick_kuwo_result(results, "Limage", "Gossip")
        self.assertEqual(got["music_id"], "2")

    def test_kuwo_rejects_wrong_artist(self):
        results = [{"title": "Hello", "artist": "Adele", "music_id": "1", "duration": 200}]
        self.assertIsNone(sb.pick_kuwo_result(results, "colby!", "Hello"))

    def test_kuwo_rejects_distant_title(self):
        results = [{"title": "Completely Different", "artist": "Lady Gaga",
                    "music_id": "1", "duration": 200}]
        self.assertIsNone(sb.pick_kuwo_result(results, "Lady Gaga", "Bad Romance"))

    def test_youtube_rejects_junk_with_artist_in_channel(self):
        junk = [{"id": "x", "title": "What do all those terms mean?",
                 "channel": "Naya Care"}]
        self.assertIsNone(sb.pick_youtube_candidate(junk, "Naya", "Every Step Was Meant"))

    def test_youtube_picks_close_title(self):
        cands = [
            {"id": "junk", "title": "Naxal - South Indian Action Movie", "channel": "Films"},
            {"id": "good", "title": "Naya - Every Step Was Meant (Official Audio)",
             "channel": "Naya"},
        ]
        best = sb.pick_youtube_candidate(cands, "Naya", "Every Step Was Meant")
        self.assertEqual(best["id"], "good")


def _make_audio(ffmpeg, dest):
    subprocess.run([ffmpeg, "-y", "-loglevel", "error",
                    "-f", "lavfi", "-i", "sine=frequency=440:duration=0.4",
                    str(dest)], check=True, capture_output=True)
    return dest


class TestTagWriter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ffmpeg = find_ffmpeg()
        if not cls.ffmpeg:
            raise unittest.SkipTest("ffmpeg unavailable")

    def test_writes_id3_on_mp3(self):
        from mutagen import File
        with tempfile.TemporaryDirectory() as td:
            f = _make_audio(self.ffmpeg, Path(td) / "t.mp3")
            self.assertTrue(sb.write_tags(f, "Artist A", "Title T", "Album X", 7))
            tags = File(f).tags
            self.assertEqual(str(tags.get("TALB")), "Album X")
            self.assertEqual(str(tags.get("TRCK")), "7")

    def test_writes_vorbis_on_flac(self):
        from mutagen import File
        with tempfile.TemporaryDirectory() as td:
            f = _make_audio(self.ffmpeg, Path(td) / "t.flac")
            self.assertTrue(sb.write_tags(f, "Artist A", "Title T", "Album X", 9))
            audio = File(f)
            self.assertEqual(audio["album"], ["Album X"])
            self.assertEqual(audio["tracknumber"], ["9"])


class TestNeteaseFlacFallback(unittest.TestCase):
    """NetEase's FLAC tier via jfjt, tried after Kuwo and before YouTube."""

    def test_not_on_netease(self):
        with tempfile.TemporaryDirectory() as td, \
             mock.patch.object(sb.netease_client, "find_song", return_value=None):
            ok, reason = sb.try_netease_flac("A", "T", Path(td) / "x.flac")
        self.assertFalse(ok)
        self.assertEqual(reason, "not-on-netease")

    def test_rejects_non_flac_body(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "x.flac"
            with mock.patch.object(sb.netease_client, "find_song",
                                   return_value={"id": "1", "duration": 0, "pic_url": ""}), \
                 mock.patch.object(sb.netease_client, "get_download_url",
                                   return_value={"url": "http://x/a.mp3", "level": "exhigh", "size": ""}), \
                 mock.patch.object(sb, "_fetch_url", return_value=b"ID3" + b"\x00" * 100):
                ok, reason = sb.try_netease_flac("A", "T", dest)
            self.assertFalse(ok)
            self.assertIn("not-flac", reason)
            self.assertFalse(dest.exists())

    def test_accepts_flac(self):
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "x.flac"
            with mock.patch.object(sb.netease_client, "find_song",
                                   return_value={"id": "1", "duration": 0, "pic_url": ""}), \
                 mock.patch.object(sb.netease_client, "get_download_url",
                                   return_value={"url": "http://x/a.flac", "level": "jyeffect", "size": ""}), \
                 mock.patch.object(sb, "_fetch_url", return_value=b"fLaC" + b"\x00" * 128), \
                 mock.patch.object(sb, "embed_cover", return_value=True):
                ok, reason = sb.try_netease_flac("A", "T", dest)
            self.assertTrue(ok)
            self.assertEqual(reason, "flac")
            self.assertTrue(dest.exists())


if __name__ == "__main__":
    unittest.main()