#!/usr/bin/env python3
"""NetEase Cloud Music API client — search, song detail, download URL.

The official API caps anonymous access at 320k; the lossless tier comes from
the jfjt resolver, which needs only the numeric song id.
"""

import json
import sys
import urllib.error
import urllib.parse
import urllib.request

from melodymine_common import BILI_UA as UA
from melodymine_common import (
    is_accompaniment,
    is_derivative,
    strip_version_tag,
    text_sim,
)

_JFJT_URL = "https://dm.jfjt.cc/Song_V1"
_JFJT_REFERER = "https://dm.jfjt.cc/"


def search(query, limit=3, timeout=10):
    """Search NetEase for songs by query string.

    Returns list of dicts: {id, title, artist, album, duration, pic_url}
    (duration in seconds) or empty list on failure.
    """
    data = urllib.parse.urlencode({"s": query, "type": 1, "limit": limit, "offset": 0}).encode()
    req = urllib.request.Request(
        "https://music.163.com/api/search/get",
        data=data,
    )
    req.add_header("User-Agent", UA)
    req.add_header("Referer", "https://music.163.com")

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return []

    if body.get("code") != 200:
        return []

    results = []
    for song in body.get("result", {}).get("songs", []):
        artists = ", ".join(a["name"] for a in song.get("artists", []))
        album = song.get("album", {})
        duration_ms = int(song.get("duration") or 0)
        results.append({
            "id": song.get("id", ""),
            "title": song.get("name", ""),
            "artist": artists,
            "album": album.get("name", ""),
            # the API reports milliseconds; every other client uses seconds
            "duration": duration_ms // 1000 if duration_ms >= 1000 else duration_ms,
            "pic_url": album.get("picUrl", ""),
        })
    return results


def get_download_url(song_id, level="jymaster", timeout=15):
    """Resolve a NetEase song to a direct audio URL via the jfjt resolver.

    The endpoint answers with the best tier the track actually has (it
    downgrades by itself), so callers must still check what the URL serves.
    Returns {"url", "level", "size"} or None.
    """
    if not song_id:
        return None
    data = urllib.parse.urlencode(
        {"url": str(song_id), "level": level, "type": "json"}).encode()
    req = urllib.request.Request(_JFJT_URL, data=data)
    req.add_header("User-Agent", UA)
    req.add_header("Referer", _JFJT_REFERER)
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:
        return None
    if not isinstance(body, dict) or body.get("status") != 200:
        return None
    data = body.get("data") or {}
    url = str(data.get("url") or "").strip()
    if not url.startswith("http"):
        return None
    return {"url": url, "level": str(data.get("level") or ""),
            "size": str(data.get("size") or "")}


def _norm_key(text):
    return "".join(ch for ch in (text or "").lower()
                   if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")


def find_song(artist, title, duration=0, timeout=10):
    """Return the closest NetEase search match (dict with id), or None.

    Requires the primary artist to appear and the title to be close; when
    ``duration`` (seconds) is given, a match from another recording is
    rejected.
    """
    if not title:
        return None
    query = f"{artist} {title}".strip() if artist else title
    primary = _norm_key(artist.split(",")[0]) if artist else ""
    want_title = strip_version_tag(title).lower()
    best, best_score = None, 0.0
    for item in search(query, limit=10, timeout=timeout):
        if not item.get("id"):
            continue
        if primary and primary not in _norm_key(item.get("artist")):
            continue
        raw_title = item.get("title") or ""
        sim = text_sim(want_title, strip_version_tag(raw_title).lower())
        if sim < 0.70:
            continue
        if duration and abs(int(item.get("duration") or 0) - duration) > 15:
            continue
        score = sim
        if is_accompaniment(raw_title):
            score -= 0.5
        if is_derivative(raw_title):
            score -= 0.2
        if score > best_score:
            best, best_score = item, score
    return best


def detail(song_id, timeout=10):
    """Get song detail by NetEase song ID.

    Returns dict: {title, artist, album} or None on failure.
    """
    data = urllib.parse.urlencode({"ids": f"[{song_id}]", "limit": 1, "offset": 0}).encode()
    req = urllib.request.Request(
        "https://music.163.com/api/song/detail/",
        data=data,
    )
    req.add_header("User-Agent", UA)
    req.add_header("Referer", "https://music.163.com")

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None

    if body.get("code") != 200 or not body.get("songs"):
        return None

    song = body["songs"][0]
    artists = ", ".join(a["name"] for a in song.get("artists", []))
    return {
        "title": song.get("name", ""),
        "artist": artists,
        "album": song.get("album", {}).get("name", ""),
    }


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "search" and len(sys.argv) >= 3:
        q = sys.argv[2]
        n = int(sys.argv[3]) if len(sys.argv) > 3 else 3
        print(json.dumps(search(q, limit=n), ensure_ascii=False))
    elif cmd == "detail" and len(sys.argv) >= 3:
        sid = sys.argv[2]
        print(json.dumps(detail(sid), ensure_ascii=False))
    elif cmd == "url" and len(sys.argv) >= 3:
        sid = sys.argv[2]
        level = sys.argv[3] if len(sys.argv) > 3 else "jymaster"
        print(get_download_url(sid, level=level) or "(no URL)")
    else:
        print("Usage: python netease_client.py search <query> [limit]")
        print("       python netease_client.py detail <song_id>")
        print("       python netease_client.py url <song_id> [level]")
        sys.exit(1)
