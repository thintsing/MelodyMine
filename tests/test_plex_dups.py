#!/usr/bin/env python3
"""Tests for plex_dups matching and album-context classification."""

import os
import sys
import unittest

_SCRIPTS = os.path.join(os.path.dirname(__file__), "..", "scripts")
sys.path.insert(0, os.path.abspath(_SCRIPTS))

import plex_dups  # noqa: E402

TRACKS = [
    {"artist": "Lady Gaga", "title": "Bad Romance"},
    {"artist": "Lady Gaga", "title": "Poker Face"},
]


def _paths(*texts):
    return [t.encode("utf-8") for t in texts]


class TestMatching(unittest.TestCase):
    def test_matches_artist_and_title(self):
        paths = _paths("/m/自己制作/Globe Hot/Lady Gaga - Bad Romance.flac")
        matches = plex_dups.match_tracks(paths, TRACKS)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0][2], "Bad Romance")

    def test_ignores_unrelated_files(self):
        paths = _paths("/m/beyond/Lady Gaga tribute notes.txt")
        self.assertEqual(plex_dups.match_tracks(paths, TRACKS), [])


class TestAlbumContext(unittest.TestCase):
    def test_numbered_album_is_kept(self):
        paths = _paths(
            "/m/专辑/Lady Gaga - Live MAYHEM/01. Bad Romance.flac",
            "/m/专辑/Lady Gaga - Live MAYHEM/02. Poker Face.flac",
            "/m/专辑/Lady Gaga - Live MAYHEM/03. Other.flac",
            "/m/专辑/Lady Gaga - Live MAYHEM/04. More.flac",
        )
        matches = plex_dups.match_tracks(paths, TRACKS)
        delete, keep = plex_dups.classify(matches, paths)
        self.assertEqual(len(keep), 2)
        self.assertEqual(len(delete), 0)

    def test_loose_singles_are_deleted(self):
        paths = _paths(
            "/m/singles/Globe Hot/Lady Gaga - Bad Romance.flac",
            "/m/singles/Globe Hot/Someone - Track A.flac",
            "/m/singles/Globe Hot/Someone - Track B.flac",
            "/m/singles/Globe Hot/Someone - Track C.flac",
        )
        matches = plex_dups.match_tracks(paths, TRACKS)
        delete, keep = plex_dups.classify(matches, paths)
        self.assertEqual(len(delete), 1)
        self.assertEqual(len(keep), 0)

    def test_include_album_context_flag_deletes_all(self):
        paths = _paths(
            "/m/Lady Gaga live/01. Bad Romance.flac",
            "/m/Lady Gaga live/02. Other.flac",
            "/m/Lady Gaga live/03. More.flac",
        )
        matches = plex_dups.match_tracks(paths, TRACKS)
        delete, keep = plex_dups.classify(matches, paths, include_album_context=True)
        self.assertEqual(len(delete), 1)
        self.assertEqual(len(keep), 0)


if __name__ == "__main__":
    unittest.main()