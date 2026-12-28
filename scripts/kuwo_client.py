#!/usr/bin/env python3
"""Kuwo Music (酷我音乐) API client — search + download URL, stdlib only.

Download URLs resolve through Kuwo's own signed web endpoint first; third-party
aggregators remain only as a fallback for whatever the official endpoint
refuses.
"""

import json
import sys
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"

_SEARCH_URL = "http://www.kuwo.cn/search/searchMusicBykeyWord"

# Public web-player endpoint: returns time-stamped lines for a music id.
_LYRIC_URL = "https://kuwo.cn/openapi/v1/www/lyric/getlyric"

_FALLBACK_APIS = [
    {
        "name": "haitang",
        "url": "https://musicapi.haitangw.net/music/kw.php",
        "params": lambda sid, level: {"id": sid, "level": level, "type": "json"},
        "parse": lambda body: (body.get("data") or {}).get("url"),
    },
    {
        "name": "nxinxz",
        "url": "http://music.nxinxz.com/kw.php",
        "params": lambda sid, level: {"id": sid, "level": level, "type": "json"},
        "parse": lambda body: (body.get("data") or {}).get("url"),
    },
]

_QUALITY_LEVELS = ["lossless", "exhigh", "standard"]

# Kuwo's own web player resolver. No token or signing, and it does not depend
# on a third-party aggregator staying alive — but it only ever serves MP3, and
# for licensed/VIP tracks it returns an ~11s preview instead of the song.
# Callers must check the duration of what they actually got.
_ANTISERVER_URL = "http://antiserver.kuwo.cn/anti.s"

# Official signed web resolver — no third-party aggregator in the path. The
# client "source" matters: most clients only serve a 6-second preview for VIP
# tracks, while the HD tablet client returns the full song.
_SIGNED_URL = "http://nmobi.kuwo.cn/mobi.s?f=web&type=convert_url_with_sign"
_SIGNED_SOURCES = (
    "kwplayerhd_ar_4.3.0.8_tianbao_T1A_qirui.apk",
    "kwplayercar_ar_6.0.0.9_B_jiakong_vh.apk",
    "kwplayercar_ar_6.0.1.0_apk_keluze.apk",
    "kwplayer_ar_4.4.2.7_B_nuoweida_vh.apk",
)
# Chrome's UA makes mobi.s answer 200 with an empty body.
_SIGNED_UA = "okhttp/3.10.0"
_SIGNED_BR = {"lossless": "2000kflac", "exhigh": "320kmp3", "standard": "128kmp3"}
# mflac/mgg are encrypted containers the player cannot open — reject them.
_PLAYABLE_FORMATS = {"mp3", "flac", "m4a", "ogg", "wav", "ape"}


def _signed_url(music_id, quality="lossless", timeout=10):
    """Resolve through Kuwo's own signed endpoint; None when nothing usable.

    Only plain playable formats pass: a lossless request rejects downgrades
    (mp3/aac) and encrypted tiers (mflac), and preview clips (bitrate=1) are
    dropped so the caller falls back instead of saving a 6-second prompt tone.
    """
    want_flac = quality == "lossless"
    br = _SIGNED_BR.get(quality, "320kmp3")
    for source in _SIGNED_SOURCES:
        url = (f"{_SIGNED_URL}&br={br}&rid={music_id}"
               f"&source={source}&user=0")
        req = urllib.request.Request(url)
        req.add_header("User-Agent", _SIGNED_UA)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception:
            continue
        if not isinstance(body, dict) or body.get("code") != 200:
            continue
        data = body.get("data") or {}
        link = str(data.get("url") or "")
        fmt = str(data.get("format") or "").lower()
        if not link.startswith("http") or fmt not in _PLAYABLE_FORMATS:
            continue
        if want_flac and fmt != "flac":
            continue
        try:
            if int(data.get("bitrate") or 0) <= 1:
                continue
        except (TypeError, ValueError):
            continue
        if want_flac and not urllib.parse.urlparse(link).path.lower().endswith(".flac"):
            continue
        return link
    return None


def _get_text(url, params, timeout=10):
    qs = urllib.parse.urlencode(params)
    req = urllib.request.Request(f"{url}?{qs}")
    req.add_header("User-Agent", UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace").strip()
    except Exception:
        return None


def _antiserver_url(music_id, timeout=10):
    """First-party MP3 URL, or None. Answers 'refuse request!' for FLAC."""
    body = _get_text(_ANTISERVER_URL, {
        "type": "convert_url", "rid": f"MUSIC_{music_id}",
        "format": "mp3", "response": "url", "br": "128kmp3",
    }, timeout)
    if not body or not body.startswith("http"):
        return None
    return body


def _get_json(url, params, timeout=10):
    qs = urllib.parse.urlencode(params)
    full = f"{url}?{qs}"
    req = urllib.request.Request(full)
    req.add_header("User-Agent", UA)
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def search(query, limit=10, timeout=10):
    """Search Kuwo for songs.

    Returns list of dicts: {title, artist, album, music_id, duration, pic_url}
    or empty list on failure.
    """
    if not query:
        return []

    params = {
        "vipver": "1",
        "client": "kt",
        "ft": "music",
        "cluster": "0",
        "strategy": "2012",
        "encoding": "utf8",
        "mobi": "1",
        "issubtitle": "1",
        "show_copyright_off": "1",
        "pn": "0",
        "rn": str(limit),
        "all": query,
    }

    body = _get_json(_SEARCH_URL, params, timeout)
    if not body:
        return []

    songs = body.get("abslist") or []
    results = []
    for song in songs:
        rid = song.get("MUSICRID") or song.get("musicrid") or ""
        if isinstance(rid, str) and rid.startswith("MUSIC_"):
            rid = rid[6:]
        if not rid:
            continue

        title = song.get("SONGNAME") or song.get("name") or song.get("songName") or ""
        artist = song.get("ARTIST") or song.get("artist") or ""
        album = song.get("ALBUM") or song.get("album") or ""
        duration = song.get("DURATION") or song.get("duration") or "0"
        pic = song.get("hts_MVPIC") or song.get("albumpic") or song.get("pic") or ""

        try:
            duration = int(duration)
        except (ValueError, TypeError):
            duration = 0

        results.append({
            "title": title,
            "artist": artist,
            "album": album,
            "music_id": str(rid),
            "duration": duration,
            "pic_url": pic,
        })
    return results


def get_download_url(music_id, quality="lossless", timeout=10):
    """Resolve a downloadable audio URL for a Kuwo song.

    Tries Kuwo's official signed endpoint first, then third-party fallback
    APIs, then Kuwo's antiserver endpoint.
    *quality*: one of 'lossless' (FLAC), 'exhigh' (high-bitrate MP3), 'standard' (MP3).
    Returns the URL string, or None on failure.
    """
    if not music_id:
        return None

    url = _signed_url(music_id, quality, timeout)
    if url:
        return url

    levels = [quality] if quality in _QUALITY_LEVELS else _QUALITY_LEVELS

    for api in _FALLBACK_APIS:
        for level in levels:
            params = api["params"](music_id, level)
            body = _get_json(api["url"], params, timeout)
            if body:
                url = api["parse"](body)
                if url:
                    return url

    # Last resort: first-party, so it survives the aggregators going away,
    # but MP3-only and it may hand back a preview clip.
    return _antiserver_url(music_id, timeout)


def get_lyrics(music_id, timeout=10):
    """Fetch time-stamped lyrics for a Kuwo song id as LRC text.

    Kuwo's catalogue covers CJK tracks that community sources miss, and this
    endpoint returns timestamps rather than plain text. Returns ``None`` when
    the song has no lyrics (the API answers 200 with an empty ``data``).
    """
    if not music_id:
        return None

    body = _get_json(_LYRIC_URL, {"musicId": music_id}, timeout)
    if not body or body.get("code") != 200:
        return None

    lines = (body.get("data") or {}).get("lrclist") or []
    out = []
    for line in lines:
        text = (line.get("lineLyric") or "").strip()
        if not text:
            continue
        try:
            secs = float(line.get("time") or 0)
        except (TypeError, ValueError):
            secs = 0.0
        # Round before splitting so 59.999 doesn't render as "[00:60.00]".
        mins, sec = divmod(round(max(secs, 0.0), 2), 60)
        out.append(f"[{int(mins):02d}:{sec:05.2f}]{text}")
    return "\n".join(out) if out else None


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "search" and len(sys.argv) >= 3:
        q = sys.argv[2]
        n = int(sys.argv[3]) if len(sys.argv) > 3 else 10
        results = search(q, limit=n)
        for r in results:
            print(f"{r['artist']} - {r['title']}  [{r['music_id']}]")
    elif cmd == "url" and len(sys.argv) >= 3:
        mid = sys.argv[2]
        q = sys.argv[3] if len(sys.argv) > 3 else "lossless"
        url = get_download_url(mid, quality=q)
        print(url or "(no URL)")
    elif cmd == "lyrics" and len(sys.argv) >= 3:
        print(get_lyrics(sys.argv[2]) or "(no lyrics)")
    else:
        print("Usage: python kuwo_client.py search <query> [limit]")
        print("       python kuwo_client.py url <musicId> [quality]")
        print("       python kuwo_client.py lyrics <musicId>")
        sys.exit(1)
