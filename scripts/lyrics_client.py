#!/usr/bin/env python3
"""Lyrics client — fetch synced/plain lyrics, stdlib only.

Sources, in order: LRCLIB (free, no auth, well curated), then Kuwo and Migu,
which cover CJK tracks LRCLIB misses and return timestamps.
"""

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

from melodymine_common import (
    is_accompaniment,
    is_derivative,
    strip_version_tag,
    text_sim,
)

UA = "MelodyMine/1.0 (music-downloader; +https://github.com/thintsing/MelodyMine)"

_LRC_TS_RE = re.compile(r"\[(?:(\d{1,2}):)?(\d{1,2}):(\d{2})(?:\.(\d{1,3}))?\]")
_ZERO_WIDTH = "\ufeff\u200b\u200c\u200d\u2060\u00a0 \t"


def clean_lrc(text):
    """Drop BOM/zero-width noise, blank lines and timestamp-only lines.

    Providers ship LRC with stray invisible characters and empty cues that
    players render as blank scrolling lines.
    """
    if not text:
        return ""
    lines = []
    for raw in re.sub(r"\r\n?", "\n", str(text)).split("\n"):
        line = raw.strip(_ZERO_WIDTH).strip()
        if not line or _LRC_TS_RE.fullmatch(line):
            continue
        lines.append(line)
    return "\n".join(lines)


def lrc_duration(text):
    """Seconds at the last timestamp of an LRC, or None when it has none."""
    last = None
    for hours, minutes, seconds, frac in _LRC_TS_RE.findall(text or ""):
        stamp = (int(hours) if hours else 0) * 3600 + int(minutes) * 60 + int(seconds)
        if frac:
            stamp += int(frac) / (10 ** len(frac))
        last = stamp if last is None or stamp > last else last
    return last


def _duration_matches(candidate, audio_seconds):
    """Whether a lyric candidate plausibly belongs to a track this long.

    A source that states the track length is held to it; otherwise the last
    LRC timestamp has to fit inside the audio. Wrong lyrics are worse than
    none, so an implausible candidate is dropped rather than written.
    """
    if not audio_seconds or audio_seconds <= 0:
        return True
    declared = candidate.get("duration")
    if declared:
        return abs(float(declared) - audio_seconds) <= max(15.0, audio_seconds * 0.15)
    stamped = lrc_duration(candidate.get("synced_lyrics") or "")
    if stamped is None:
        return True
    return audio_seconds * 0.35 <= stamped <= audio_seconds + 20



def search(query, limit=5, timeout=10):
    """Search LRCLIB for lyrics.

    Returns list of dicts: {title, artist, album, duration, synced_lyrics, plain_lyrics}
    or empty list on failure.
    """
    if not query:
        return []

    params = urllib.parse.urlencode({"q": query})
    url = f"https://lrclib.net/api/search?{params}"

    req = urllib.request.Request(url)
    req.add_header("User-Agent", UA)

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []

    results = []
    for item in data if isinstance(data, list) else []:
        if item.get("instrumental"):
            continue
        synced = item.get("syncedLyrics") or ""
        plain = item.get("plainLyrics") or ""
        if not synced and not plain:
            continue
        results.append({
            "title": item.get("trackName", ""),
            "artist": item.get("artistName", ""),
            "album": item.get("albumName", ""),
            "duration": item.get("duration", 0),
            "synced_lyrics": synced,
            "plain_lyrics": plain,
        })
        if len(results) >= limit:
            break
    return results


def get_lyrics(artist, title, album=None, timeout=10, duration=None):
    """Fetch lyrics for a specific song, trying every configured source.

    LRCLIB goes first — it is well curated and needs no matching heuristics.
    Kuwo and Migu fill the gap LRCLIB has on CJK tracks, and they return
    timestamps, so either beats an LRCLIB plain-text-only hit.

    ``duration`` is the audio length in seconds; candidates that cannot
    belong to a track that long are rejected.

    Returns dict with synced_lyrics and plain_lyrics, or None on failure.
    """
    if not title:
        return None

    lrclib = _get_lyrics_lrclib(artist, title, album, timeout)
    if lrclib and not _duration_matches(lrclib, duration):
        lrclib = None
    if lrclib and lrclib.get("synced_lyrics"):
        return lrclib

    plain = (lrclib or {}).get("plain_lyrics", "")
    for source in (_get_lyrics_kuwo, _get_lyrics_migu):
        lrc = source(artist, title, timeout)
        if lrc and _duration_matches({"synced_lyrics": lrc}, duration):
            return {"synced_lyrics": lrc, "plain_lyrics": plain}
    return lrclib


def _get_lyrics_lrclib(artist, title, album, timeout):
    """LRCLIB lookup: direct artist/title hit first, then a search."""
    if artist:
        params = urllib.parse.urlencode({
            "artist_name": artist,
            "track_name": title,
            "album_name": album or "",
        })
        url = f"https://lrclib.net/api/get?{params}"
        req = urllib.request.Request(url)
        req.add_header("User-Agent", UA)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                synced = data.get("syncedLyrics") or ""
                plain = data.get("plainLyrics") or ""
                if synced or plain:
                    return {"synced_lyrics": synced, "plain_lyrics": plain,
                            "duration": data.get("duration")}
        except Exception:
            pass

    query = f"{artist} {title}".strip() if artist else title
    results = search(query, limit=3, timeout=timeout)
    if results:
        return {
            "synced_lyrics": results[0].get("synced_lyrics", ""),
            "plain_lyrics": results[0].get("plain_lyrics", ""),
            "duration": results[0].get("duration"),
        }
    return None


def _rank_matches(results, artist, title):
    """Results that could be this song, best first.

    Version tags are stripped before comparing so a live recording of the
    right song still matches — the CJK catalogues index most tracks as live or
    remaster editions. Backing tracks and clipped fragments are demoted:
    their lyric text is missing or partial.
    """
    want_title = strip_version_tag(title)
    scored = []
    for item in results:
        raw_title = item.get("title") or ""
        if text_sim(want_title, strip_version_tag(raw_title)) < 0.7:
            continue
        if artist and text_sim(artist, item.get("artist")) < 0.5:
            continue
        penalty = 0.0
        if is_accompaniment(raw_title):
            penalty += 0.4
        if is_derivative(raw_title):
            penalty += 0.2
        scored.append((penalty, item))
    scored.sort(key=lambda pair: pair[0])
    return [item for _, item in scored]


def _get_lyrics_kuwo(artist, title, timeout):
    """Kuwo lookup: search for the song, then pull lyrics by its music id."""
    import kuwo_client

    query = f"{artist} {title}".strip() if artist else title
    results = kuwo_client.search(query, limit=10, timeout=timeout)
    if not results:
        return None

    # A demoted candidate may be the only one Kuwo actually has lyrics for.
    for match in _rank_matches(results, artist, title)[:3]:
        lrc = kuwo_client.get_lyrics(match["music_id"], timeout=timeout)
        if lrc:
            return lrc
    return None


_MIGU_SEARCH_URL = "https://c.musicapp.migu.cn/v1.0/content/search_all.do"
_MIGU_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                   " (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"),
    "Accept": "application/json, text/plain, */*",
    "Origin": "https://h5.nf.migu.cn",
    "Referer": "https://h5.nf.migu.cn/",
    "ua": "Android_migu",
    "version": "6.8.8",
    "channel": "014021I",
    "subchannel": "014021I",
}


def _get_lyrics_migu(artist, title, timeout):
    """Migu lookup: search, then fetch the LRC the result points at.

    Migu resolves audio only for VIP tiers, but its lyric files are public.
    """
    query = f"{artist} {title}".strip() if artist else title
    params = urllib.parse.urlencode({
        "text": query,
        "pageNo": 1,
        "pageSize": 10,
        "isCopyright": 1,
        "sort": 1,
        "searchSwitch": json.dumps(
            {"song": 1, "album": 0, "singer": 0, "tagSong": 1, "mvSong": 0, "bestShow": 1},
            separators=(",", ":")),
    })
    req = urllib.request.Request(f"{_MIGU_SEARCH_URL}?{params}", headers=_MIGU_HEADERS)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None

    results = (data.get("songResultData") or {}).get("result") or []
    candidates = []
    for item in results:
        if not isinstance(item, dict):
            continue
        singers = item.get("singers") or item.get("singerList") or []
        candidates.append({
            "title": item.get("name") or item.get("songName") or "",
            "artist": ", ".join(s.get("name") for s in singers
                                if isinstance(s, dict) and s.get("name")),
            "lyric_url": item.get("lyricUrl") or "",
        })

    for match in _rank_matches(candidates, artist, title)[:3]:
        if not match["lyric_url"]:
            continue
        lrc = _fetch_text(match["lyric_url"], timeout)
        if lrc_duration(lrc) is not None:
            return lrc
    return None


def _fetch_text(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Referer": "https://y.migu.cn/"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "replace")
    except Exception:
        return ""


def save_lrc(filepath, synced_lyrics, plain_lyrics=None):
    """Save lyrics as .lrc file alongside the audio file.

    Prefers synced lyrics (with timestamps) if available.
    Returns the .lrc file path on success, None on failure.
    """
    if not filepath:
        return None

    lyrics = clean_lrc(synced_lyrics or plain_lyrics)
    if not lyrics:
        return None

    base = os.path.splitext(filepath)[0]
    lrc_path = base + ".lrc"

    try:
        with open(lrc_path, "w", encoding="utf-8") as f:
            f.write(lyrics)
        return lrc_path
    except Exception:
        return None


if __name__ == "__main__":
    q = " ".join(sys.argv[1:]) if len(sys.argv) > 1 else ""
    if not q:
        print("Usage: python lyrics_client.py <query>")
        sys.exit(1)
    results = search(q, limit=3)
    for r in results:
        print(f"{r['artist']} - {r['title']}")
        if r.get("synced_lyrics"):
            print("  [synced lyrics available]")
        if r.get("plain_lyrics"):
            lines = r["plain_lyrics"].split("\n")[:3]
            print(f"  Preview: {' / '.join(lines)[:30]}...")
        print()
