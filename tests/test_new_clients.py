#!/usr/bin/env python3
"""Unit tests for kuwo_client, audius_client, and kugou_client modules.

Uses mocked HTTP responses so tests are fast and deterministic.
Run with:  python -m unittest tests.test_new_clients -v
"""

import hashlib
import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..", "scripts")
sys.path.insert(0, os.path.abspath(_SCRIPTS))

import audius_client
import kugou_client
import kuwo_client


def _mock_urlopen(json_data=None, raw_bytes=None, status=200):
    mock_resp = MagicMock()
    mock_resp.status = status
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.headers = {"Content-Type": "application/json"}
    if raw_bytes is not None:
        mock_resp.read.return_value = raw_bytes
    elif json_data is not None:
        mock_resp.read.return_value = json.dumps(json_data).encode("utf-8")
    else:
        mock_resp.read.return_value = b""
    return mock_resp


# ─── Kuwo ────────────────────────────────────────────────────────────────

class TestKuwoSearch(unittest.TestCase):

    @patch("urllib.request.urlopen")
    def test_search_returns_results(self, mock_open):
        api_response = {
            "abslist": [
                {
                    "MUSICRID": "MUSIC_12345",
                    "SONGNAME": "稻香",
                    "ARTIST": "周杰伦",
                    "ALBUM": "魔杰座",
                    "DURATION": "223",
                    "hts_MVPIC": "https://img.kuwo.cn/pic.jpg",
                }
            ]
        }
        mock_open.return_value = _mock_urlopen(api_response)

        results = kuwo_client.search("周杰伦 稻香")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "稻香")
        self.assertEqual(results[0]["artist"], "周杰伦")
        self.assertEqual(results[0]["music_id"], "12345")
        self.assertEqual(results[0]["duration"], 223)

    @patch("urllib.request.urlopen")
    def test_search_alternative_field_names(self, mock_open):
        api_response = {
            "abslist": [
                {
                    "musicrid": "MUSIC_99999",
                    "name": "Song",
                    "artist": "Artist",
                    "album": "Album",
                    "duration": "180",
                }
            ]
        }
        mock_open.return_value = _mock_urlopen(api_response)

        results = kuwo_client.search("test")
        self.assertEqual(results[0]["music_id"], "99999")
        self.assertEqual(results[0]["title"], "Song")

    @patch("urllib.request.urlopen")
    def test_search_skips_missing_rid(self, mock_open):
        api_response = {
            "abslist": [
                {"MUSICRID": "", "SONGNAME": "No ID"},
                {"MUSICRID": "MUSIC_111", "SONGNAME": "Valid"},
            ]
        }
        mock_open.return_value = _mock_urlopen(api_response)

        results = kuwo_client.search("test")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "Valid")

    def test_search_empty_query(self):
        self.assertEqual(kuwo_client.search(""), [])
        self.assertEqual(kuwo_client.search(None), [])

    @patch("urllib.request.urlopen")
    def test_search_network_error(self, mock_open):
        mock_open.side_effect = Exception("network error")
        self.assertEqual(kuwo_client.search("test"), [])


class TestKuwoDownloadUrl(unittest.TestCase):

    @patch("urllib.request.urlopen")
    def test_fallback_success(self, mock_open):
        api_response = {"data": {"url": "https://cdn.kuwo.cn/song.flac"}}
        mock_open.return_value = _mock_urlopen(api_response)

        url = kuwo_client.get_download_url("12345", quality="lossless")
        self.assertEqual(url, "https://cdn.kuwo.cn/song.flac")

    @patch("urllib.request.urlopen")
    def test_all_fallbacks_fail(self, mock_open):
        mock_open.side_effect = Exception("network error")
        url = kuwo_client.get_download_url("12345")
        self.assertIsNone(url)

    def test_missing_id_returns_none(self):
        self.assertIsNone(kuwo_client.get_download_url(""))
        self.assertIsNone(kuwo_client.get_download_url(None))


class TestKuwoAntiserver(unittest.TestCase):
    """antiserver.kuwo.cn: first-party last resort, MP3 only."""

    URL = "https://kw-er.kuwo.cn/abc/resource/30106/trackmedia/M5000.mp3"

    @patch("urllib.request.urlopen")
    def test_used_when_aggregators_return_nothing(self, mock_open):
        with patch.object(kuwo_client, "_FALLBACK_APIS", []):
            mock_open.return_value = _mock_urlopen(raw_bytes=self.URL.encode())
            self.assertEqual(kuwo_client.get_download_url("12345"), self.URL)

    @patch("urllib.request.urlopen")
    def test_requests_the_mp3_rid(self, mock_open):
        with patch.object(kuwo_client, "_FALLBACK_APIS", []):
            mock_open.return_value = _mock_urlopen(raw_bytes=self.URL.encode())
            kuwo_client.get_download_url("12345")
        sent = mock_open.call_args[0][0].full_url
        self.assertIn("antiserver.kuwo.cn/anti.s", sent)
        self.assertIn("rid=MUSIC_12345", sent)
        self.assertIn("format=mp3", sent)

    @patch("urllib.request.urlopen")
    def test_flac_refusal_returns_none(self, mock_open):
        with patch.object(kuwo_client, "_FALLBACK_APIS", []):
            mock_open.return_value = _mock_urlopen(raw_bytes=b"refuse request!")
            self.assertIsNone(kuwo_client.get_download_url("12345"))

    @patch("urllib.request.urlopen")
    def test_empty_body_returns_none(self, mock_open):
        with patch.object(kuwo_client, "_FALLBACK_APIS", []):
            mock_open.return_value = _mock_urlopen(raw_bytes=b"")
            self.assertIsNone(kuwo_client.get_download_url("12345"))

    @patch("urllib.request.urlopen")
    def test_aggregator_still_wins(self, mock_open):
        mock_open.return_value = _mock_urlopen({"data": {"url": "https://cdn.kuwo.cn/s.flac"}})
        self.assertEqual(kuwo_client.get_download_url("12345"), "https://cdn.kuwo.cn/s.flac")
        self.assertNotIn("antiserver", mock_open.call_args[0][0].full_url)


class TestKuwoLyrics(unittest.TestCase):

    @patch("urllib.request.urlopen")
    def test_formats_lrc_timestamps(self, mock_open):
        mock_open.return_value = _mock_urlopen(json_data={
            "code": 200,
            "data": {"lrclist": [
                {"lineLyric": "稻香 - 周杰伦", "time": "0.0"},
                {"lineLyric": "对这个世界如果你有太多的抱怨", "time": "30.94"},
                {"lineLyric": "回家吧 回到最初的美好", "time": "189.48"},
            ]},
        })
        self.assertEqual(
            kuwo_client.get_lyrics("440613"),
            "[00:00.00]稻香 - 周杰伦\n"
            "[00:30.94]对这个世界如果你有太多的抱怨\n"
            "[03:09.48]回家吧 回到最初的美好",
        )

    @patch("urllib.request.urlopen")
    def test_rounds_up_to_next_minute(self, mock_open):
        mock_open.return_value = _mock_urlopen(json_data={
            "code": 200,
            "data": {"lrclist": [{"lineLyric": "line", "time": "59.999"}]},
        })
        self.assertEqual(kuwo_client.get_lyrics("1"), "[01:00.00]line")

    @patch("urllib.request.urlopen")
    def test_skips_blank_and_bad_rows(self, mock_open):
        mock_open.return_value = _mock_urlopen(json_data={
            "code": 200,
            "data": {"lrclist": [
                {"lineLyric": "", "time": "1.0"},
                {"lineLyric": "real line", "time": "not-a-number"},
            ]},
        })
        self.assertEqual(kuwo_client.get_lyrics("1"), "[00:00.00]real line")

    @patch("urllib.request.urlopen")
    def test_song_without_lyrics(self, mock_open):
        # The API answers 200 with an empty data object for unknown ids.
        mock_open.return_value = _mock_urlopen(json_data={"code": 200, "data": {}})
        self.assertIsNone(kuwo_client.get_lyrics("999999999"))

    @patch("urllib.request.urlopen")
    def test_network_error(self, mock_open):
        mock_open.side_effect = Exception("network error")
        self.assertIsNone(kuwo_client.get_lyrics("440613"))

    def test_missing_id_returns_none(self):
        self.assertIsNone(kuwo_client.get_lyrics(""))
        self.assertIsNone(kuwo_client.get_lyrics(None))


# ─── Audius ──────────────────────────────────────────────────────────────

class TestAudiusSearch(unittest.TestCase):

    @patch("urllib.request.urlopen")
    def test_search_returns_results(self, mock_open):
        api_response = {
            "data": [
                {
                    "id": "track_abc123",
                    "title": "Sunrise",
                    "duration": 240,
                    "artwork": {"1000x1000": "https://art.example.com/1000.jpg"},
                    "user": {"name": "DJ Test"},
                }
            ]
        }
        mock_open.return_value = _mock_urlopen(api_response)

        results = audius_client.search("sunrise")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "Sunrise")
        self.assertEqual(results[0]["artist"], "DJ Test")
        self.assertEqual(results[0]["track_id"], "track_abc123")
        self.assertEqual(results[0]["duration"], 240)
        self.assertEqual(results[0]["artwork_url"], "https://art.example.com/1000.jpg")

    @patch("urllib.request.urlopen")
    def test_search_artwork_fallback(self, mock_open):
        api_response = {
            "data": [
                {
                    "id": "track_xyz",
                    "title": "Song",
                    "duration": 180,
                    "artwork": {"150x150": "https://art.example.com/150.jpg"},
                    "user": {"name": "Artist"},
                }
            ]
        }
        mock_open.return_value = _mock_urlopen(api_response)

        results = audius_client.search("test")
        self.assertEqual(results[0]["artwork_url"], "https://art.example.com/150.jpg")

    @patch("urllib.request.urlopen")
    def test_search_skips_missing_id(self, mock_open):
        api_response = {
            "data": [
                {"id": "", "title": "No ID"},
                {"id": "track_ok", "title": "Valid", "duration": 100, "user": {"name": "A"}},
            ]
        }
        mock_open.return_value = _mock_urlopen(api_response)

        results = audius_client.search("test")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["track_id"], "track_ok")

    def test_search_empty_query(self):
        self.assertEqual(audius_client.search(""), [])
        self.assertEqual(audius_client.search(None), [])

    @patch("urllib.request.urlopen")
    def test_search_network_error(self, mock_open):
        mock_open.side_effect = Exception("network error")
        self.assertEqual(audius_client.search("test"), [])


class TestAudiusStreamUrl(unittest.TestCase):

    def test_stream_url_format(self):
        url = audius_client.get_stream_url("track_abc123")
        self.assertIn("track_abc123/stream", url)
        self.assertIn("app_name=", url)

    def test_missing_id_returns_none(self):
        self.assertIsNone(audius_client.get_stream_url(""))
        self.assertIsNone(audius_client.get_stream_url(None))


# ─── Kugou ───────────────────────────────────────────────────────────────

class TestKugouSearch(unittest.TestCase):

    @patch("urllib.request.urlopen")
    def test_search_returns_results(self, mock_open):
        api_response = {
            "data": {
                "lists": [
                    {
                        "hash": "ABCDEF1234567890",
                        "songname": "稻香",
                        "singername": "周杰伦",
                        "album_name": "魔杰座",
                        "duration": 223,
                        "cover_url": "https://img.kugou.cn/pic.jpg",
                    }
                ]
            }
        }
        mock_open.return_value = _mock_urlopen(api_response)

        results = kugou_client.search("周杰伦 稻香")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["title"], "稻香")
        self.assertEqual(results[0]["artist"], "周杰伦")
        self.assertEqual(results[0]["hash"], "ABCDEF1234567890")
        self.assertEqual(results[0]["duration"], 223)

    @patch("urllib.request.urlopen")
    def test_search_singers_array(self, mock_open):
        api_response = {
            "data": {
                "lists": [
                    {
                        "hash": "HASH001",
                        "SongName": "Duet",
                        "Singers": [{"name": "Alice"}, {"name": "Bob"}],
                        "AlbumName": "Album",
                        "Duration": 200,
                    }
                ]
            }
        }
        mock_open.return_value = _mock_urlopen(api_response)

        results = kugou_client.search("Duet")
        self.assertEqual(results[0]["artist"], "Alice, Bob")

    @patch("urllib.request.urlopen")
    def test_search_timelen_to_duration(self, mock_open):
        api_response = {
            "data": {
                "lists": [
                    {
                        "hash": "HASH002",
                        "songname": "Song",
                        "singername": "Artist",
                        "timelen": 180000,
                    }
                ]
            }
        }
        mock_open.return_value = _mock_urlopen(api_response)

        results = kugou_client.search("test")
        self.assertEqual(results[0]["duration"], 180)

    @patch("urllib.request.urlopen")
    def test_search_skips_missing_hash(self, mock_open):
        api_response = {
            "data": {
                "lists": [
                    {"hash": "", "songname": "No Hash"},
                    {"hash": "VALIDHASH", "songname": "Valid"},
                ]
            }
        }
        mock_open.return_value = _mock_urlopen(api_response)

        results = kugou_client.search("test")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["hash"], "VALIDHASH")

    def test_search_empty_query(self):
        self.assertEqual(kugou_client.search(""), [])
        self.assertEqual(kugou_client.search(None), [])

    @patch("urllib.request.urlopen")
    def test_search_network_error(self, mock_open):
        mock_open.side_effect = Exception("network error")
        self.assertEqual(kugou_client.search("test"), [])


class TestKugouDownloadUrl(unittest.TestCase):

    @patch("urllib.request.urlopen")
    def test_fallback_success(self, mock_open):
        api_response = {"data": {"url": "https://cdn.kugou.cn/song.flac"}}
        mock_open.return_value = _mock_urlopen(api_response)

        url = kugou_client.get_download_url("HASH001", quality="lossless")
        self.assertEqual(url, "https://cdn.kugou.cn/song.flac")

    @patch("urllib.request.urlopen")
    def test_tracker_fallback(self, mock_open):
        tracker_response = {"url": "https://tracker.kugou.cn/song.mp3"}
        mock_open.side_effect = [
            Exception("haitang fail"),
            Exception("cocodownloader fail"),
            _mock_urlopen(tracker_response),
        ]

        url = kugou_client.get_download_url("HASH001")
        self.assertEqual(url, "https://tracker.kugou.cn/song.mp3")

    @patch("urllib.request.urlopen")
    def test_all_methods_fail(self, mock_open):
        mock_open.side_effect = Exception("network error")
        url = kugou_client.get_download_url("HASH001")
        self.assertIsNone(url)

    def test_missing_hash_returns_none(self):
        self.assertIsNone(kugou_client.get_download_url(""))
        self.assertIsNone(kugou_client.get_download_url(None))


class TestKuwoOfficialSignedUrl(unittest.TestCase):
    """mobi.s signed endpoint is tried first, before third-party aggregators."""

    FLAC = {"code": 200, "data": {"format": "flac", "bitrate": 2000,
                                  "url": "http://car-er.kuwo.cn/a.flac"}}

    @patch("urllib.request.urlopen")
    def test_signed_flac_beats_aggregators(self, mock_open):
        mock_open.return_value = _mock_urlopen(self.FLAC)
        with patch.object(kuwo_client, "_FALLBACK_APIS", [MagicMock()]):
            url = kuwo_client.get_download_url("123", quality="lossless")
        self.assertEqual(url, "http://car-er.kuwo.cn/a.flac")
        req = mock_open.call_args[0][0]
        self.assertIn("convert_url_with_sign", req.full_url)
        self.assertIn("br=2000kflac", req.full_url)
        self.assertIn("rid=123", req.full_url)
        # first source is the HD client that serves full VIP tracks
        self.assertIn("kwplayerhd_ar_4.3.0.8_tianbao_T1A_qirui.apk", req.full_url)
        ua = {k.lower(): v for k, v in req.headers.items()}.get("user-agent")
        self.assertEqual(ua, "okhttp/3.10.0")

    @patch("urllib.request.urlopen")
    def test_encrypted_mflac_is_skipped(self, mock_open):
        payload = {"code": 200, "data": {"format": "mflac", "bitrate": 20501,
                                         "url": "http://car.kuwo.cn/b.mflac"}}
        mock_open.return_value = _mock_urlopen(payload)
        with patch.object(kuwo_client, "_FALLBACK_APIS", []):
            self.assertIsNone(kuwo_client.get_download_url("123", quality="lossless"))

    @patch("urllib.request.urlopen")
    def test_preview_clip_is_skipped(self, mock_open):
        payload = {"code": 200, "data": {"format": "flac", "bitrate": 1,
                                         "url": "http://car.kuwo.cn/c.flac"}}
        mock_open.return_value = _mock_urlopen(payload)
        with patch.object(kuwo_client, "_FALLBACK_APIS", []):
            self.assertIsNone(kuwo_client.get_download_url("123", quality="lossless"))

    @patch("urllib.request.urlopen")
    def test_lossless_request_rejects_mp3_downgrade(self, mock_open):
        payload = {"code": 200, "data": {"format": "mp3", "bitrate": 128,
                                         "url": "http://car.kuwo.cn/d.mp3"}}
        mock_open.return_value = _mock_urlopen(payload)
        with patch.object(kuwo_client, "_FALLBACK_APIS", []):
            self.assertIsNone(kuwo_client.get_download_url("123", quality="lossless"))

    @patch("urllib.request.urlopen")
    def test_exhigh_accepts_mp3_and_asks_for_320k(self, mock_open):
        payload = {"code": 200, "data": {"format": "mp3", "bitrate": 320,
                                         "url": "http://car.kuwo.cn/e.mp3"}}
        mock_open.return_value = _mock_urlopen(payload)
        url = kuwo_client.get_download_url("123", quality="exhigh")
        self.assertEqual(url, "http://car.kuwo.cn/e.mp3")
        self.assertIn("br=320kmp3", mock_open.call_args[0][0].full_url)


class TestKugouTrackerAndTiers(unittest.TestCase):

    @patch("urllib.request.urlopen")
    def test_tracker_keeps_hash_case_for_key(self, mock_open):
        mock_open.return_value = _mock_urlopen({"url": "https://tracker.kugou.cn/a.mp3"})
        with patch.object(kugou_client, "_FALLBACK_APIS", []):
            url = kugou_client.get_download_url("ABCDEF1234")
        self.assertEqual(url, "https://tracker.kugou.cn/a.mp3")
        sent = mock_open.call_args[0][0].full_url
        self.assertIn("hash=ABCDEF1234", sent)
        key = hashlib.md5(b"ABCDEF1234kgcloudv2").hexdigest()
        self.assertIn(f"key={key}", sent)

    @patch("urllib.request.urlopen")
    def test_tracker_reads_mp3_url_array(self, mock_open):
        mock_open.return_value = _mock_urlopen(
            {"mp3Url": ["https://cdn.kugou.cn/n.flac", "https://backup.kg/x.flac"]})
        self.assertEqual(kugou_client._tracker_url("HASH"),
                         "https://cdn.kugou.cn/n.flac")

    @patch("urllib.request.urlopen")
    def test_tracker_paid_track_returns_none(self, mock_open):
        mock_open.return_value = _mock_urlopen({"status": 2, "error": "paid"})
        self.assertIsNone(kugou_client._tracker_url("HASH"))

    @patch("urllib.request.urlopen")
    def test_search_exposes_sq_and_hq_hashes(self, mock_open):
        api_response = {"data": {"lists": [{
            "hash": "H128", "SQFileHash": "HSQ", "HQFileHash": "HHQ",
            "songname": "秋酿", "singername": "房东的猫", "duration": 226,
        }]}}
        mock_open.return_value = _mock_urlopen(api_response)
        r = kugou_client.search("秋酿")[0]
        self.assertEqual(r["hash"], "H128")
        self.assertEqual(r["sq_hash"], "HSQ")
        self.assertEqual(r["hq_hash"], "HHQ")


if __name__ == "__main__":
    unittest.main()
