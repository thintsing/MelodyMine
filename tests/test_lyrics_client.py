#!/usr/bin/env python3
"""Unit tests for lyrics_client module.

Uses mocked HTTP responses so tests are fast and deterministic.
Run with:  python -m unittest tests.test_lyrics_client -v
"""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..", "scripts")
sys.path.insert(0, os.path.abspath(_SCRIPTS))

import lyrics_client


def _mock_urlopen(json_data=None, status=200):
    mock_resp = MagicMock()
    mock_resp.status = status
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.headers = {"Content-Type": "application/json"}
    if json_data is not None:
        mock_resp.read.return_value = json.dumps(json_data).encode("utf-8")
    else:
        mock_resp.read.return_value = b""
    return mock_resp


class TestLyricsSearch(unittest.TestCase):

    @patch("urllib.request.urlopen")
    def test_search_returns_results(self, mock_open):
        api_response = [
            {
                "trackName": "稻香",
                "artistName": "周杰伦",
                "albumName": "魔杰座",
                "duration": 223,
                "instrumental": False,
                "syncedLyrics": "[00:10.00]歌词内容",
                "plainLyrics": "歌词内容",
            }
        ]
        mock_open.return_value = _mock_urlopen(api_response)

        results = lyrics_client.search("周杰伦 稻香")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "稻香")
        self.assertEqual(results[0]["artist"], "周杰伦")
        self.assertEqual(results[0]["synced_lyrics"], "[00:10.00]歌词内容")
        self.assertEqual(results[0]["plain_lyrics"], "歌词内容")

    @patch("urllib.request.urlopen")
    def test_search_filters_instrumental(self, mock_open):
        api_response = [
            {
                "trackName": "Song",
                "artistName": "Artist",
                "albumName": "Album",
                "duration": 200,
                "instrumental": True,
                "syncedLyrics": None,
                "plainLyrics": None,
            }
        ]
        mock_open.return_value = _mock_urlopen(api_response)

        results = lyrics_client.search("Artist Song")
        self.assertEqual(len(results), 0)

    @patch("urllib.request.urlopen")
    def test_search_filters_empty_lyrics(self, mock_open):
        api_response = [
            {
                "trackName": "Song",
                "artistName": "Artist",
                "albumName": "Album",
                "duration": 200,
                "instrumental": False,
                "syncedLyrics": None,
                "plainLyrics": None,
            }
        ]
        mock_open.return_value = _mock_urlopen(api_response)

        results = lyrics_client.search("Artist Song")
        self.assertEqual(len(results), 0)

    @patch("urllib.request.urlopen")
    def test_search_respects_limit(self, mock_open):
        api_response = [
            {
                "trackName": f"Song{i}",
                "artistName": "Artist",
                "albumName": "Album",
                "duration": 200,
                "instrumental": False,
                "syncedLyrics": f"Lyrics {i}",
                "plainLyrics": f"Lyrics {i}",
            }
            for i in range(10)
        ]
        mock_open.return_value = _mock_urlopen(api_response)

        results = lyrics_client.search("Artist", limit=3)
        self.assertEqual(len(results), 3)

    def test_search_empty_query(self):
        self.assertEqual(lyrics_client.search(""), [])
        self.assertEqual(lyrics_client.search(None), [])

    @patch("urllib.request.urlopen")
    def test_search_network_error(self, mock_open):
        mock_open.side_effect = Exception("network error")
        results = lyrics_client.search("test query")
        self.assertEqual(results, [])


class TestGetLyrics(unittest.TestCase):

    @patch("urllib.request.urlopen")
    def test_direct_lookup_success(self, mock_open):
        api_response = {
            "trackName": "稻香",
            "artistName": "周杰伦",
            "albumName": "魔杰座",
            "duration": 223,
            "syncedLyrics": "[00:10.00]对这个世界如果你有许多的抱怨",
            "plainLyrics": "对这个世界如果你有许多的抱怨",
        }
        mock_open.return_value = _mock_urlopen(api_response)

        result = lyrics_client.get_lyrics("周杰伦", "稻香", album="魔杰座")
        self.assertIsNotNone(result)
        self.assertIn("synced_lyrics", result)
        self.assertIn("plain_lyrics", result)
        self.assertTrue(result["synced_lyrics"].startswith("[00:10.00]"))

    @patch("urllib.request.urlopen")
    def test_direct_lookup_falls_back_to_search(self, mock_open):
        direct_response = {
            "trackName": "Song",
            "artistName": "Artist",
            "syncedLyrics": None,
            "plainLyrics": None,
        }
        search_response = [
            {
                "trackName": "Song",
                "artistName": "Artist",
                "albumName": "Album",
                "duration": 200,
                "instrumental": False,
                "syncedLyrics": "[00:05.00]Lyrics",
                "plainLyrics": "Lyrics",
            }
        ]
        mock_open.side_effect = [
            _mock_urlopen(direct_response),
            _mock_urlopen(search_response),
        ]

        result = lyrics_client.get_lyrics("Artist", "Song")
        self.assertIsNotNone(result)
        self.assertEqual(result["synced_lyrics"], "[00:05.00]Lyrics")

    def test_get_lyrics_no_title(self):
        self.assertIsNone(lyrics_client.get_lyrics("Artist", ""))
        self.assertIsNone(lyrics_client.get_lyrics("Artist", None))

    @patch("urllib.request.urlopen")
    def test_get_lyrics_all_fail(self, mock_open):
        mock_open.side_effect = Exception("network error")
        result = lyrics_client.get_lyrics("Artist", "Song")
        self.assertIsNone(result)


class TestKuwoFallback(unittest.TestCase):
    """Kuwo covers CJK tracks LRCLIB misses, and returns timestamps."""

    @staticmethod
    def _result(artist, title, music_id):
        return {"artist": artist, "title": title, "music_id": music_id,
                "album": "", "duration": 0, "pic_url": ""}

    def test_rank_demotes_accompaniment_and_derivatives(self):
        results = [
            self._result("张杰", "默(现场版伴奏)", "1"),
            self._result("张杰", "默 (Live)", "2"),
            self._result("张杰", "默", "3"),
        ]
        ranked = lyrics_client._rank_matches(results, "张杰", "默")
        self.assertEqual([r["music_id"] for r in ranked], ["3", "2", "1"])

    def test_rank_drops_unrelated_songs(self):
        results = [
            self._result("张杰", "天下", "1"),
            self._result("李琛", "窗外", "2"),
        ]
        self.assertEqual(lyrics_client._rank_matches(results, "谢天笑", "窗外"),
                         [])

    def test_rank_matches_live_version_of_the_right_song(self):
        results = [self._result("张杰", "默 (歌手2017现场版)", "7")]
        ranked = lyrics_client._rank_matches(results, "张杰", "默")
        self.assertEqual([r["music_id"] for r in ranked], ["7"])

    def test_rank_ignores_artist_when_unknown(self):
        results = [self._result("任何人", "默", "9")]
        self.assertEqual(len(lyrics_client._rank_matches(results, "", "默")), 1)

    @patch("kuwo_client.get_lyrics", return_value="[00:00.00]默 - 张杰")
    @patch("kuwo_client.search")
    def test_kuwo_lyrics_uses_best_match(self, mock_search, mock_get):
        mock_search.return_value = [
            self._result("张杰", "默(伴奏)", "1"),
            self._result("张杰", "默", "2"),
        ]
        self.assertEqual(lyrics_client._get_lyrics_kuwo("张杰", "默", 10),
                         "[00:00.00]默 - 张杰")
        mock_get.assert_called_once_with("2", timeout=10)

    @patch("kuwo_client.get_lyrics", return_value=None)
    @patch("kuwo_client.search")
    def test_kuwo_no_lyrics(self, mock_search, mock_get):
        mock_search.return_value = [self._result("张杰", "默", "2")]
        self.assertIsNone(lyrics_client._get_lyrics_kuwo("张杰", "默", 10))

    @patch("kuwo_client.search", return_value=[])
    def test_kuwo_no_search_results(self, mock_search):
        self.assertIsNone(lyrics_client._get_lyrics_kuwo("张杰", "默", 10))

    @patch("lyrics_client._get_lyrics_kuwo", return_value="[00:00.00]kuwo line")
    @patch("lyrics_client._get_lyrics_lrclib",
           return_value={"synced_lyrics": "", "plain_lyrics": "plain text"})
    def test_kuwo_synced_beats_lrclib_plain(self, mock_lrclib, mock_kuwo):
        result = lyrics_client.get_lyrics("张杰", "默")
        self.assertEqual(result["synced_lyrics"], "[00:00.00]kuwo line")
        self.assertEqual(result["plain_lyrics"], "plain text")

    @patch("lyrics_client._get_lyrics_kuwo")
    @patch("lyrics_client._get_lyrics_lrclib",
           return_value={"synced_lyrics": "[00:01.00]lrclib", "plain_lyrics": "p"})
    def test_lrclib_synced_short_circuits(self, mock_lrclib, mock_kuwo):
        lyrics_client.get_lyrics("Artist", "Song")
        mock_kuwo.assert_not_called()

    @patch("lyrics_client._get_lyrics_migu", return_value=None)
    @patch("lyrics_client._get_lyrics_kuwo", return_value=None)
    @patch("lyrics_client._get_lyrics_lrclib", return_value=None)
    def test_all_sources_empty(self, mock_lrclib, mock_kuwo, mock_migu):
        self.assertIsNone(lyrics_client.get_lyrics("Artist", "Song"))


class TestSaveLrc(unittest.TestCase):

    def test_save_synced_lyrics(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audio_path = os.path.join(tmpdir, "song.mp3")
            open(audio_path, "w").close()

            synced = "[00:10.00]Line 1\n[00:15.00]Line 2"
            lrc_path = lyrics_client.save_lrc(audio_path, synced)

            self.assertIsNotNone(lrc_path)
            self.assertTrue(lrc_path.endswith(".lrc"))
            self.assertTrue(os.path.isfile(lrc_path))

            with open(lrc_path, encoding="utf-8") as f:
                content = f.read()
            self.assertEqual(content, synced)

    def test_save_plain_lyrics_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audio_path = os.path.join(tmpdir, "song.mp3")
            open(audio_path, "w").close()

            plain = "Line 1\nLine 2\nLine 3"
            lrc_path = lyrics_client.save_lrc(audio_path, "", plain_lyrics=plain)

            self.assertIsNotNone(lrc_path)
            with open(lrc_path, encoding="utf-8") as f:
                content = f.read()
            self.assertEqual(content, plain)

    def test_save_prefers_synced_over_plain(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audio_path = os.path.join(tmpdir, "song.mp3")
            open(audio_path, "w").close()

            synced = "[00:10.00]Synced line"
            plain = "Plain line"
            lrc_path = lyrics_client.save_lrc(audio_path, synced, plain_lyrics=plain)

            with open(lrc_path, encoding="utf-8") as f:
                content = f.read()
            self.assertEqual(content, synced)

    def test_save_no_lyrics(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audio_path = os.path.join(tmpdir, "song.mp3")
            open(audio_path, "w").close()

            result = lyrics_client.save_lrc(audio_path, "", plain_lyrics="")
            self.assertIsNone(result)

    def test_save_no_filepath(self):
        result = lyrics_client.save_lrc(None, "lyrics")
        self.assertIsNone(result)

    def test_save_cleans_noise(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            audio_path = os.path.join(tmpdir, "song.mp3")
            open(audio_path, "w").close()

            lrc_path = lyrics_client.save_lrc(
                audio_path, "\ufeff[00:01.00]第一句\r\n[00:05.00]\r\n\r\n[00:09.00]第二句\n")

            with open(lrc_path, encoding="utf-8") as f:
                self.assertEqual(f.read(), "[00:01.00]第一句\n[00:09.00]第二句")


class TestCleanLrc(unittest.TestCase):

    def test_drops_timestamp_only_and_blank_lines(self):
        raw = "\ufeff[00:01.00]第一句\r\n[00:05.00]\r\n\r\n[00:09.00]第二句\n"
        self.assertEqual(lyrics_client.clean_lrc(raw),
                         "[00:01.00]第一句\n[00:09.00]第二句")

    def test_strips_zero_width_characters(self):
        self.assertEqual(lyrics_client.clean_lrc("\u200b[00:01.00]歌词\u00a0"), "[00:01.00]歌词")

    def test_empty_input(self):
        self.assertEqual(lyrics_client.clean_lrc(""), "")
        self.assertEqual(lyrics_client.clean_lrc(None), "")


class TestLrcDuration(unittest.TestCase):

    def test_last_timestamp_wins(self):
        self.assertEqual(lyrics_client.lrc_duration("[00:01.00]a\n[01:02.50]b"), 62.5)

    def test_hour_form(self):
        self.assertEqual(lyrics_client.lrc_duration("[01:00:00]x"), 3600)

    def test_no_timestamps(self):
        self.assertIsNone(lyrics_client.lrc_duration("plain text"))


class TestDurationGuard(unittest.TestCase):
    """Wrong lyrics are worse than none, so implausible candidates are dropped."""

    def test_unknown_audio_length_accepts_anything(self):
        self.assertTrue(lyrics_client._duration_matches(
            {"synced_lyrics": "[10:00.00]x"}, None))

    def test_declared_length_mismatch_rejected(self):
        self.assertFalse(lyrics_client._duration_matches({"duration": 223}, 400))

    def test_declared_length_close_enough(self):
        self.assertTrue(lyrics_client._duration_matches({"duration": 223}, 230))

    def test_lyrics_longer_than_audio_rejected(self):
        self.assertFalse(lyrics_client._duration_matches(
            {"synced_lyrics": "[08:00.00]x"}, 200))

    def test_lyrics_far_too_short_rejected(self):
        self.assertFalse(lyrics_client._duration_matches(
            {"synced_lyrics": "[00:20.00]x"}, 300))

    def test_plain_lyrics_cannot_be_judged(self):
        self.assertTrue(lyrics_client._duration_matches({"plain_lyrics": "text"}, 300))

    @patch("lyrics_client._get_lyrics_migu", return_value="[03:00.00]migu")
    @patch("lyrics_client._get_lyrics_kuwo", return_value="[03:00.00]kuwo")
    @patch("lyrics_client._get_lyrics_lrclib",
           return_value={"synced_lyrics": "[00:10.00]x", "plain_lyrics": "", "duration": 60})
    def test_mismatched_lrclib_falls_through(self, mock_lrclib, mock_kuwo, mock_migu):
        result = lyrics_client.get_lyrics("Artist", "Song", duration=300)
        self.assertEqual(result["synced_lyrics"], "[03:00.00]kuwo")

    @patch("lyrics_client._get_lyrics_migu", return_value=None)
    @patch("lyrics_client._get_lyrics_kuwo", return_value=None)
    @patch("lyrics_client._get_lyrics_lrclib",
           return_value={"synced_lyrics": "[00:10.00]x", "plain_lyrics": "", "duration": 60})
    def test_mismatched_candidate_yields_nothing(self, mock_lrclib, mock_kuwo, mock_migu):
        self.assertIsNone(lyrics_client.get_lyrics("Artist", "Song", duration=300))


class TestMiguFallback(unittest.TestCase):
    """Migu resolves audio only for VIP tiers, but its lyric files are public."""

    @staticmethod
    def _text_response(text):
        resp = MagicMock()
        resp.__enter__.return_value = resp
        resp.read.return_value = text.encode("utf-8")
        return resp

    @patch("urllib.request.urlopen")
    def test_migu_uses_best_match(self, mock_open):
        payload = {"songResultData": {"result": [
            {"name": "默(现场版伴奏)", "singers": [{"name": "张杰"}], "lyricUrl": "https://x/bad"},
            {"name": "默", "singers": [{"name": "张杰"}], "lyricUrl": "https://x/good"},
        ]}}
        mock_open.side_effect = [
            _mock_urlopen(payload),
            self._text_response("[00:01.00]默 - 张杰"),
        ]

        self.assertEqual(lyrics_client._get_lyrics_migu("张杰", "默", 10),
                         "[00:01.00]默 - 张杰")
        self.assertEqual(mock_open.call_args_list[1][0][0].full_url, "https://x/good")

    @patch("urllib.request.urlopen")
    def test_migu_ignores_unrelated_results(self, mock_open):
        mock_open.return_value = _mock_urlopen({"songResultData": {"result": [
            {"name": "天下", "singers": [{"name": "张杰"}], "lyricUrl": "https://x/other"},
        ]}})
        self.assertIsNone(lyrics_client._get_lyrics_migu("张杰", "默", 10))

    @patch("urllib.request.urlopen")
    def test_migu_skips_lyrics_without_timestamps(self, mock_open):
        payload = {"songResultData": {"result": [
            {"name": "默", "singers": [{"name": "张杰"}], "lyricUrl": "https://x/plain"},
        ]}}
        mock_open.side_effect = [_mock_urlopen(payload), self._text_response("没有时间轴")]

        self.assertIsNone(lyrics_client._get_lyrics_migu("张杰", "默", 10))

    @patch("urllib.request.urlopen", side_effect=Exception("network error"))
    def test_migu_network_error(self, mock_open):
        self.assertIsNone(lyrics_client._get_lyrics_migu("张杰", "默", 10))

    @patch("lyrics_client._get_lyrics_kuwo", return_value=None)
    @patch("lyrics_client._get_lyrics_lrclib", return_value=None)
    @patch("lyrics_client._get_lyrics_migu", return_value="[00:02.00]migu")
    def test_migu_is_last_resort(self, mock_migu, mock_lrclib, mock_kuwo):
        result = lyrics_client.get_lyrics("Artist", "Song")
        self.assertEqual(result["synced_lyrics"], "[00:02.00]migu")


if __name__ == "__main__":
    unittest.main()
