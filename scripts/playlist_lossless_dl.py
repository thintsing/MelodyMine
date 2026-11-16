#!/usr/bin/env python3
"""Playlist downloader with lossless-first sourcing.

For each track: search Kuwo → resolve a lossless URL → verify the payload is
真 FLAC (magic bytes + duration) → tag and save. When Kuwo has no lossless
copy, fall back to the YouTube MP3 pipeline from spotify_batch_dl.

Usage:
    python scripts/playlist_lossless_dl.py TRACKS_JSON [options]

Resumable: tracks whose expected filename already exists are skipped.
"""

import argparse
import json
import subprocess
import sys
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import kuwo_client
from melodymine_common import (
    detect_proxy,
    enable_utf8_stdio,
    ensure_deps,
    sanitize_filename,
    text_sim,
)
from spotify_batch_dl import download_track, load_tracks_json, write_id3_tags

try:
    from mutagen import File as MutagenFile
    MUTAGEN_AVAILABLE = True
except ImportError:
    MUTAGEN_AVAILABLE = False

AUDIO_EXTS = (".flac", ".mp3", ".m4a", ".opus")


def find_existing(output_dir, stem, exts=AUDIO_EXTS):
    for ext in exts:
        p = output_dir / f"{stem}{ext}"
        if p.exists() and p.stat().st_size > 100_000:
            return p
    return None


def _norm_key(s):
    return "".join(ch for ch in s.lower() if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")


def pick_kuwo_result(results, artist, title):
    """Choose the best Kuwo match; None when nothing is close enough.

    Requires the artist to match: a title-only match on a generic word
    ("Gossip", "Hello") happily returns a different artist's song.
    """
    target_title = title.lower()
    primary_artist = _norm_key(artist.split(",")[0])
    if not primary_artist:
        return None
    best, best_score = None, 0.0
    for item in results:
        result_artist = _norm_key(item.get("artist") or "")
        if primary_artist not in result_artist:
            continue
        sim = text_sim(target_title, (item.get("title") or "").lower())
        if sim < 0.70:
            continue
        if sim > best_score:
            best, best_score = item, sim
    return best


def download_flac(item, dest, timeout=180):
    """Fetch the lossless URL and verify it is真 FLAC of sane duration.

    Returns (ok, reason). Rejects Kuwo's MP3 previews: lossless was requested,
    and a wrapped/upcast MP3 is worse than the honest YouTube fallback.
    """
    url = kuwo_client.get_download_url(item["music_id"], quality="lossless")
    if not url:
        return False, "no-lossless-url"

    part = dest.with_suffix(".part")
    req = urllib.request.Request(url)
    req.add_header("User-Agent", kuwo_client.UA)
    req.add_header("Referer", "http://www.kuwo.cn/")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r, open(part, "wb") as f:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                f.write(chunk)
    except Exception as e:
        part.unlink(missing_ok=True)
        return False, f"fetch-failed: {e}"

    with open(part, "rb") as f:
        magic = f.read(4)
    if magic != b"fLaC":
        part.unlink(missing_ok=True)
        return False, "not-flac"

    if item.get("duration"):
        try:
            actual = MutagenFile(part).info.length
            if abs(actual - item["duration"]) > 15:
                part.unlink(missing_ok=True)
                return False, f"duration-mismatch: {actual:.0f}s vs {item['duration']}s"
        except Exception:
            pass

    part.replace(dest)
    return True, "flac"


def tag_audio(path, artist, title, album, track_num):
    if not MUTAGEN_AVAILABLE:
        return False
    try:
        audio = MutagenFile(path)
        if audio is None:
            return False
        if audio.tags is None:
            audio.add_tags()
        audio["album"] = album
        audio["artist"] = artist
        audio["title"] = title
        audio["tracknumber"] = str(track_num)
        audio.save()
        return True
    except Exception as e:
        print(f"  [!] tag failed {path.name}: {e}")
        return False


def search_youtube_candidates(artist, title, python_exe, proxy=None, limit=6):
    """Return yt-dlp search candidates: [{id, title, channel}]."""
    cmd = [python_exe, "-m", "yt_dlp", "--flat-playlist", "-j",
           "--no-warnings", f"ytsearch{limit}:{artist} {title}"]
    if proxy:
        cmd.extend(["--proxy", proxy])
    try:
        res = subprocess.run(cmd, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=90)
    except Exception:
        return []
    out = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        if d.get("id"):
            out.append({"id": d["id"], "title": d.get("title") or "",
                        "channel": d.get("channel") or ""})
    return out


def pick_youtube_candidate(candidates, artist, title):
    """Best candidate, requiring the video title itself to be close.

    An artist-name hit only adds a bonus — it must never rescue an unrelated
    video (a channel called "Naya Care" matched "Naya" and slipped a talk
    show in). No match is better than a wrong match.
    """
    na = _norm_key(artist.split(",")[0])
    best, best_score = None, 0.0
    for c in candidates:
        sim = text_sim(title.lower(), c["title"].lower())
        if sim < 0.55:
            continue
        artist_hit = bool(na) and na in _norm_key(f"{c['title']} {c['channel']}")
        score = sim + (0.25 if artist_hit else 0)
        if score > best_score:
            best, best_score = c, score
    return best


def process_track(idx, track, output_dir, album, python_exe, ffmpeg_exe, lock, proxy=None):
    artist, title = track["artist"], track["title"]
    stem = sanitize_filename(f"{artist} - {title}")

    existing = find_existing(output_dir, stem)
    if existing:
        return idx, "skipped", existing, ""

    results = kuwo_client.search(f"{artist} - {title}", limit=8)
    item = pick_kuwo_result(results, artist, title)
    if item:
        dest = output_dir / f"{stem}.flac"
        ok, reason = download_flac(item, dest)
        if ok:
            tag_audio(dest, artist, title, album, idx)
            return idx, "flac", dest, ""
        src_reason = reason
    else:
        src_reason = "not-found-on-kuwo"

    candidates = search_youtube_candidates(artist, title, python_exe, proxy)
    best = pick_youtube_candidate(candidates, artist, title)
    if not best:
        return idx, "failed", None, src_reason + "; no-confident-youtube-hit"

    path = download_track(artist, title, output_dir, proxy=proxy,
                          python_exe=python_exe, ffmpeg_exe=ffmpeg_exe,
                          search_query=f"https://www.youtube.com/watch?v={best['id']}")
    if path:
        # yt-dlp names files after the YouTube title; normalize so resume
        # and playlist ordering see a predictable name.
        target = output_dir / f"{stem}{path.suffix}"
        if path != target and not target.exists():
            path.rename(target)
            path = target
        write_id3_tags(path, artist, title, album, idx)
        return idx, "mp3", path, src_reason

    return idx, "failed", None, src_reason


def main():
    enable_utf8_stdio()
    parser = argparse.ArgumentParser(description="Lossless-first playlist downloader")
    parser.add_argument("json_file")
    parser.add_argument("--output", "-o", help="Output directory (default: alongside JSON)")
    parser.add_argument("--concurrent", "-j", type=int, default=4)
    args = parser.parse_args()

    playlist_name, tracks = load_tracks_json(args.json_file)
    if not tracks:
        sys.exit(1)

    output_dir = Path(args.output) if args.output else \
        Path.home() / "Music" / "MelodyMine" / sanitize_filename(playlist_name)
    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"[OUTPUT] {output_dir}")
    print(f"[TRACKS] {len(tracks)}\n")

    python_exe, _, ffmpeg_exe = ensure_deps()
    proxy = detect_proxy()
    if proxy:
        print(f"[PROXY] Auto-detected: {proxy}")
    lock = threading.Lock()
    stats = {"flac": 0, "mp3": 0, "skipped": 0, "failed": 0}
    fallbacks = []

    def safe_print(*a, **k):
        with lock:
            print(*a, **k)

    with ThreadPoolExecutor(max_workers=args.concurrent) as ex:
        futures = {
            ex.submit(process_track, i, t, output_dir, playlist_name,
                      python_exe, ffmpeg_exe, lock, proxy): i
            for i, t in enumerate(tracks, 1)
        }
        for fut in as_completed(futures):
            idx, status, path, reason = fut.result()
            t = tracks[idx - 1]
            stats[status] += 1
            if status in ("mp3", "failed"):
                fallbacks.append((idx, t["artist"], t["title"], status, reason))
            note = f" ({reason})" if reason else ""
            name = path.name if path else "-"
            safe_print(f"[{idx}/{len(tracks)}] {status.upper():7s} {t['artist']} - {t['title']}{note}\n            {name}")

    print("\n" + "=" * 60)
    print(f"[DONE] flac={stats['flac']} mp3={stats['mp3']} "
          f"skipped={stats['skipped']} failed={stats['failed']}")
    for idx, artist, title, status, reason in sorted(fallbacks):
        print(f"  #{idx:3d} {status}: {artist} - {title} [{reason}]")

    with open(output_dir / "_download_report.json", "w", encoding="utf-8") as f:
        json.dump({"stats": stats, "fallbacks": fallbacks}, f, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()