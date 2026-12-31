#!/usr/bin/env python3
"""Spotify playlist batch downloader — lossless-first.

Takes a JSON file with a track list (exported from Spotify via browser),
downloads each track (Kuwo lossless → YouTube MP3 fallback → optional
Soulseek), writes unified tags, and optionally uploads to a Plex server
with a resumable sync.

Usage:
    python scripts/spotify_batch_dl.py TRACKS_JSON [options]

Examples:
    # Lossless-first (default): Kuwo FLAC, YouTube MP3 when unavailable
    python scripts/spotify_batch_dl.py playlist.json

    # Force MP3 320K via YouTube
    python scripts/spotify_batch_dl.py playlist.json --quality mp3

    # Fetch lyrics sidecars and upload to Plex (env vars for credentials)
    python scripts/spotify_batch_dl.py playlist.json --lyrics --upload-plex

JSON format (``duration`` and ``index`` are optional):
    {
        "name": "Playlist Name",
        "tracks": [
            {"artist": "Artist", "title": "Song", "duration": 211},
            ...
        ]
    }

Runs are resumable: tracks whose ``artist - title`` file already exists
are skipped.
"""

import argparse
import json
import shlex
import subprocess
import sys
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

# Add scripts dir to path so we can import melodymine modules
SCRIPT_DIR = Path(__file__).parent
sys.path.insert(0, str(SCRIPT_DIR))

import kuwo_client
import netease_client
from config import (
    PLEX_DIR,
    PLEX_HOST,
    PLEX_KEY,
    PLEX_PORT,
    PLEX_USER,
    fix_msys_path,
)
from melodymine_common import (
    DEFAULT_OUTPUT,
    detect_proxy,
    enable_utf8_stdio,
    ensure_deps,
    find_ffmpeg,
    make_subprocess_env,
    retry_with_backoff,
    run_streaming,
    sanitize_filename,
    set_debug,
    text_sim,
)

try:
    from mutagen import File as MutagenFile
    from mutagen.flac import Picture
    from mutagen.id3 import TALB, TIT2, TPE1, TRCK
    MUTAGEN_AVAILABLE = True
except ImportError:
    MUTAGEN_AVAILABLE = False

AUDIO_EXTS = {".mp3", ".flac", ".m4a", ".opus", ".wav", ".ogg", ".vorbis"}
UPLOAD_EXTS = AUDIO_EXTS | {".lrc"}
KUWO_HEADERS = {"User-Agent": kuwo_client.UA, "Referer": "http://www.kuwo.cn/"}


def _norm_key(s):
    return "".join(ch for ch in s.lower() if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")


def load_tracks_json(json_path):
    """Load track list from JSON file.

    Returns (playlist_name, tracks) or (None, None) on failure.
    """
    try:
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)

        playlist_name = data.get("name", "Unknown Playlist")
        tracks = data.get("tracks", [])

        if not tracks:
            print(f"  [!] No tracks found in {json_path}")
            return None, None

        for i, track in enumerate(tracks):
            if not isinstance(track, dict):
                print(f"  [!] Track {i+1} is not a dict")
                return None, None
            if "artist" not in track or "title" not in track:
                print(f"  [!] Track {i+1} missing 'artist' or 'title'")
                return None, None

        return playlist_name, tracks
    except Exception as e:
        print(f"  [!] Failed to load {json_path}: {e}")
        return None, None


# ─── YouTube ─────────────────────────────────────────────────────────────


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


def download_track(artist, title, output_dir, fmt="mp3", bitrate="320K",
                   proxy=None, cookies_from_browser=None, python_exe=None, ffmpeg_exe=None,
                   search_query=None):
    """Download a single track via yt-dlp.

    ``search_query`` overrides the default ``ytsearch1:artist - title`` (used
    when the caller already resolved a specific video). Returns the path to
    the downloaded file, or None on failure.
    """
    if not python_exe:
        python_exe, _, _ = ensure_deps()
    if not python_exe:
        print("  [!] No Python with yt-dlp found. Run 'setup' first.")
        return None

    if not ffmpeg_exe:
        ffmpeg_exe = find_ffmpeg(python_exe)
    if not ffmpeg_exe:
        print("  [!] ffmpeg not found.")
        return None

    query = search_query or f"ytsearch1:{artist} - {title}"

    cmd = [
        python_exe, "-m", "yt_dlp",
        "-f", "bestaudio/best",
        "-x",
        "--audio-format", fmt,
        "--audio-quality", bitrate if fmt == "mp3" else "0",
        "--embed-metadata",
        "--embed-thumbnail",
        "-o", str(output_dir / "%(title)s.%(ext)s"),
        "--no-warnings",
        "--newline",
        "--print", "after_move:filepath",
    ]

    if proxy:
        cmd.extend(["--proxy", proxy])
    if cookies_from_browser:
        cmd.extend(["--cookies-from-browser", cookies_from_browser])
    if ffmpeg_exe:
        cmd.extend(["--ffmpeg-location", ffmpeg_exe])

    cmd.append(query)

    env = make_subprocess_env()

    # Identify our own output via yt-dlp's printed final path: a directory
    # diff would pick up files created by other concurrent workers.
    captured = []
    rc = run_streaming(cmd, env=env, lines_capture=captured)
    if rc != 0:
        return None

    for line in reversed(captured):
        p = Path(line.strip())
        if p.suffix.lower() in AUDIO_EXTS and p.exists():
            return p
    return None


# ─── Kuwo lossless ───────────────────────────────────────────────────────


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


@retry_with_backoff(max_retries=2, base_delay=1.5, exceptions=(Exception,))
def _fetch_url(url, headers=None, timeout=120):
    req = urllib.request.Request(url)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def download_flac(item, dest, timeout=180):
    """Fetch the lossless URL and verify it is真 FLAC of sane duration.

    Returns (ok, reason). Rejects Kuwo's MP3 previews: lossless was requested,
    and a wrapped/upcast MP3 is worse than the honest YouTube fallback.
    """
    url = kuwo_client.get_download_url(item["music_id"], quality="lossless")
    if not url:
        return False, "no-lossless-url"

    part = dest.with_suffix(".part")
    try:
        data = _fetch_url(url, headers=KUWO_HEADERS, timeout=timeout)
    except Exception as e:
        part.unlink(missing_ok=True)
        return False, f"fetch-failed: {e}"
    part.write_bytes(data)

    if data[:4] != b"fLaC":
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


# ─── NetEase lossless fallback (jfjt resolver) ──────────────────────────


def try_netease_flac(artist, title, dest, duration=None, timeout=180):
    """Fetch the NetEase FLAC tier via the jfjt resolver; (ok, reason).

    The resolver downgrades by itself on tracks without a lossless master,
    so a non-FLAC body is rejected rather than saved under a .flac name.
    """
    item = netease_client.find_song(artist, title, duration=duration or 0)
    if not item:
        return False, "not-on-netease"
    resolved = netease_client.get_download_url(item["id"], level="jymaster")
    if not resolved:
        return False, "netease-no-url"

    part = dest.with_suffix(".part")
    try:
        data = _fetch_url(resolved["url"], headers={
            "User-Agent": netease_client.UA, "Referer": "https://music.163.com/"}, timeout=timeout)
    except Exception as e:
        part.unlink(missing_ok=True)
        return False, f"net-fetch-failed: {e}"
    part.write_bytes(data)

    if data[:4] != b"fLaC":
        part.unlink(missing_ok=True)
        return False, f"netease-not-flac (level={resolved.get('level') or '?'})"

    expected = duration or item.get("duration") or 0
    if expected and MUTAGEN_AVAILABLE:
        try:
            actual = MutagenFile(part).info.length
            if abs(actual - expected) > 15:
                part.unlink(missing_ok=True)
                return False, f"net-duration-mismatch: {actual:.0f}s vs {expected}s"
        except Exception:
            pass

    part.replace(dest)
    embed_cover(dest, item.get("pic_url"))
    return True, "flac"


# ─── Soulseek fallback ───────────────────────────────────────────────────


def soulseek_available():
    import os
    return bool(os.environ.get("SLSK_USERNAME"))


def try_soulseek(artist, title, output_dir, proxy=None):
    """Last-resort lossless: Soulseek P2P. Returns a downloaded path or None."""
    if not soulseek_available():
        return None
    try:
        import soulseek_client
        candidates = soulseek_client.search(f"{artist} {title}", wait=20)
    except Exception:
        return None
    if not candidates:
        return None

    target = title.lower()
    filtered = []
    for c in candidates:
        name = c["filename"].rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
        base = Path(name).stem.lower()
        if target in base or text_sim(target, base) >= 0.55:
            filtered.append(c)
    if not filtered:
        return None
    filtered.sort(key=lambda c: not c["filename"].lower().endswith(".flac"))

    try:
        ok, path = soulseek_client.download_best(filtered[:5], output_dir, proxy=proxy or "")
    except Exception:
        return None
    return Path(path) if ok and path else None


# ─── Tagging / cover / lyrics ────────────────────────────────────────────


def write_tags(filepath, artist, title, album, track_num):
    """Write tags for MP3 (ID3) and FLAC/Vorbis containers."""
    if not MUTAGEN_AVAILABLE:
        print(f"  [!] mutagen not available, skipping tags for {filepath.name}")
        return False

    try:
        audio = MutagenFile(filepath)
        if audio is None:
            print(f"  [!] Could not open {filepath.name} for tagging")
            return False

        if audio.tags is None:
            audio.add_tags()

        if filepath.suffix.lower() == ".mp3":
            audio.tags.add(TIT2(encoding=3, text=[title]))
            audio.tags.add(TPE1(encoding=3, text=[artist]))
            audio.tags.add(TALB(encoding=3, text=[album]))
            audio.tags.add(TRCK(encoding=3, text=[str(track_num)]))
        else:
            audio["title"] = title
            audio["artist"] = artist
            audio["album"] = album
            audio["tracknumber"] = str(track_num)

        audio.save()
        return True
    except Exception as e:
        print(f"  [!] Failed to write tags to {filepath.name}: {e}")
        return False


def embed_cover(filepath, pic_url):
    """Embed a Kuwo cover image; silent no-op on any failure."""
    if not pic_url or not MUTAGEN_AVAILABLE or filepath.suffix.lower() != ".flac":
        return False
    try:
        data = _fetch_url(pic_url, headers=KUWO_HEADERS, timeout=20)
        if data[:2] == b"\xff\xd8":
            mime = "image/jpeg"
        elif data[:8].startswith(b"\x89PNG"):
            mime = "image/png"
        else:
            return False
        audio = MutagenFile(filepath)
        audio.add_picture(Picture(data=data, mime=mime, type=3))
        audio.save()
        return True
    except Exception:
        return False


def fetch_lyrics(filepath, artist, title, album):
    """Save a synced .lrc sidecar when available; silent no-op otherwise."""
    try:
        import lyrics_client
        duration = None
        if MUTAGEN_AVAILABLE:
            try:
                duration = MutagenFile(filepath).info.length
            except Exception:
                duration = None
        found = lyrics_client.get_lyrics(artist, title, album, duration=duration)
        if found:
            lyrics_client.save_lrc(str(filepath),
                                   found.get("synced_lyrics"),
                                   found.get("plain_lyrics"))
            return True
    except Exception:
        pass
    return False


def _duration_ok(path, expected, tol=12):
    if not expected or not MUTAGEN_AVAILABLE:
        return True
    try:
        actual = MutagenFile(path).info.length
        return abs(actual - expected) <= tol
    except Exception:
        return True


# ─── Plex upload (resumable sync) ────────────────────────────────────────


def _ssh_cmd(host, port, user, key):
    return ["ssh", "-i", str(Path(key).expanduser()), "-p", str(port), f"{user}@{host}"]


def _scp_cmd(host, port, user, key):
    return ["scp", "-i", str(Path(key).expanduser()), "-P", str(port)]


def upload_to_plex(local_dir, plex_host=PLEX_HOST, plex_port=PLEX_PORT,
                   plex_user=PLEX_USER, plex_key=PLEX_KEY, plex_dir=PLEX_DIR):
    """Sync a local directory to the Plex server.

    Per-file size comparison makes reruns resumable after an interrupted scp;
    files already present with matching size are skipped.
    """
    local_dir = Path(local_dir)
    remote_dir = f"{plex_dir}/{local_dir.name}"
    print(f"\n[UPLOAD] Syncing {local_dir} -> {plex_host}:{remote_dir}")

    ssh = _ssh_cmd(plex_host, plex_port, plex_user, plex_key)
    subprocess.run(ssh + [f"mkdir -p {shlex.quote(remote_dir)}"],
                   capture_output=True, text=True)

    listing = subprocess.run(
        ssh + [f"cd {shlex.quote(remote_dir)} && find . -maxdepth 1 -type f -printf '%s|%f\\n'"],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
    )
    existing = {}
    for line in listing.stdout.splitlines():
        size, _, name = line.partition("|")
        if size.isdigit():
            existing[name] = int(size)

    files = sorted(p for p in local_dir.iterdir()
                   if p.is_file() and p.suffix.lower() in UPLOAD_EXTS)
    uploaded = skipped = failed = 0
    for n, f in enumerate(files, 1):
        if existing.get(f.name) == f.stat().st_size:
            skipped += 1
            continue
        res = subprocess.run(_scp_cmd(plex_host, plex_port, plex_user, plex_key)
                             + [str(f), f"{plex_user}@{plex_host}:{remote_dir}/"],
                             capture_output=True, text=True)
        if res.returncode == 0:
            uploaded += 1
            if uploaded % 10 == 0:
                print(f"  [{n}/{len(files)}] uploaded {f.name}")
        else:
            failed += 1
            print(f"  [!] failed: {f.name}: {res.stderr.strip()[:150]}")

    print(f"  [OK] uploaded={uploaded} skipped(already-present)={skipped} failed={failed}")
    return failed == 0


# ─── Track pipeline ──────────────────────────────────────────────────────


def find_existing(output_dir, stem):
    for ext in AUDIO_EXTS:
        p = output_dir / f"{stem}{ext}"
        if p.exists() and p.stat().st_size > 100_000:
            return p
    return None


def process_track(idx, track, output_dir, album, opts, io):
    artist, title = track["artist"], track["title"]
    stem = sanitize_filename(f"{artist} - {title}")
    reasons = []

    existing = find_existing(output_dir, stem)
    if existing:
        return idx, "skipped", existing, ""

    def finish(path, status):
        write_tags(path, artist, title, album, idx)
        if opts.lyrics:
            fetch_lyrics(path, artist, title, album)
        return idx, status, path, "; ".join(reasons)

    if opts.quality == "lossless":
        results = kuwo_client.search(f"{artist} - {title}", limit=8)
        item = pick_kuwo_result(results, artist, title)
        if item:
            dest = output_dir / f"{stem}.flac"
            ok, reason = download_flac(item, dest)
            if ok:
                embed_cover(dest, item.get("pic_url"))
                return finish(dest, "flac")
            reasons.append(reason)
        else:
            reasons.append("not-on-kuwo")

        dest = output_dir / f"{stem}.flac"
        ok, reason = try_netease_flac(artist, title, dest, track.get("duration"))
        if ok:
            return finish(dest, "flac")
        reasons.append(reason)

    candidates = search_youtube_candidates(artist, title, opts.python_exe, opts.proxy)
    best = pick_youtube_candidate(candidates, artist, title)
    if best:
        path = download_track(
            artist, title, output_dir, fmt=opts.fmt, bitrate=opts.bitrate,
            proxy=opts.proxy, cookies_from_browser=opts.cookies_from_browser,
            python_exe=opts.python_exe, ffmpeg_exe=opts.ffmpeg_exe,
            search_query=f"https://www.youtube.com/watch?v={best['id']}",
        )
        if path:
            if not _duration_ok(path, track.get("duration")):
                path.unlink(missing_ok=True)
                reasons.append("duration-mismatch")
            else:
                target = output_dir / f"{stem}{path.suffix}"
                if path != target and not target.exists():
                    path.rename(target)
                    path = target
                return finish(path, "mp3")
        else:
            reasons.append("yt-download-failed")
    else:
        reasons.append("no-confident-youtube-hit")

    if opts.soulseek:
        path = try_soulseek(artist, title, output_dir, opts.proxy)
        if path:
            target = output_dir / f"{stem}{path.suffix}"
            if path != target and not target.exists():
                path.rename(target)
                path = target
            return finish(path, "soulseek")
        reasons.append("soulseek-miss")

    return idx, "failed", None, "; ".join(reasons)


def main():
    enable_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="Download Spotify playlist tracks from a JSON file",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("json_file", help="JSON file with track list")
    parser.add_argument("--output", "-o", help="Output directory (default: auto)")
    parser.add_argument("--quality", "-q", default="lossless",
                        choices=["lossless", "mp3"],
                        help="lossless: Kuwo FLAC → YouTube MP3 fallback (default); "
                             "mp3: YouTube MP3 only")
    parser.add_argument("--format", "-f", default="mp3", choices=["mp3", "flac", "m4a", "opus"],
                        help="MP3-fallback container (default: mp3)")
    parser.add_argument("--bitrate", default="320K", help="Audio bitrate (default: 320K)")
    parser.add_argument("--proxy", help="Proxy URL (e.g. socks5://host:port)")
    parser.add_argument("--cookies-from-browser", choices=["chrome", "edge", "firefox", "opera", "brave"],
                        help="Extract cookies from browser for yt-dlp")
    parser.add_argument("--lyrics", action="store_true",
                        help="Fetch synced .lrc sidecars for downloaded tracks")
    parser.add_argument("--no-soulseek", action="store_true",
                        help="Skip the Soulseek fallback (needs SLSK_USERNAME/PASSWORD)")
    parser.add_argument("--upload-plex", action="store_true",
                        help="Upload to Plex server after download")
    parser.add_argument("--skip-in-plex", action="store_true",
                        help="Skip tracks already present in the Plex library "
                             "(lossless mode only skips when a FLAC exists)")
    parser.add_argument("--plex-host", default=PLEX_HOST, help="Plex server host")
    parser.add_argument("--plex-port", type=int, default=PLEX_PORT, help="Plex server SSH port")
    parser.add_argument("--plex-dir", default=PLEX_DIR,
                        help="Plex target directory")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would be downloaded without downloading")
    parser.add_argument("--concurrent", "-j", type=int, default=4,
                        help="Number of parallel downloads (default: 4)")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")

    args = parser.parse_args()
    args.plex_dir = fix_msys_path(args.plex_dir)

    if args.debug:
        set_debug(True)

    proxy = args.proxy
    if not proxy:
        detected = detect_proxy()
        if detected:
            print(f"[PROXY] Auto-detected: {detected}")
            proxy = detected

    print(f"[LOAD] Reading {args.json_file}...")
    playlist_name, tracks = load_tracks_json(args.json_file)
    if not tracks:
        print("ERROR: Failed to load track list")
        sys.exit(1)

    print(f"  Playlist: {playlist_name}")
    print(f"  Tracks: {len(tracks)}")

    if args.output:
        output_dir = Path(args.output)
    else:
        output_dir = Path(DEFAULT_OUTPUT) / sanitize_filename(playlist_name)

    output_dir.mkdir(parents=True, exist_ok=True)
    print(f"[OUTPUT] {output_dir}\n")

    if args.dry_run:
        print("[DRY RUN] Would download:")
        for i, track in enumerate(tracks, 1):
            print(f"  {i:2d}. {track['artist']} - {track['title']}")
        print(f"\nTotal: {len(tracks)} tracks")
        sys.exit(0)

    python_exe, _, ffmpeg_exe = ensure_deps()
    opts = argparse.Namespace(
        quality=args.quality, fmt=args.format, bitrate=args.bitrate,
        proxy=proxy, cookies_from_browser=args.cookies_from_browser,
        lyrics=args.lyrics,
        soulseek=not args.no_soulseek,
        python_exe=python_exe, ffmpeg_exe=ffmpeg_exe,
    )
    if opts.soulseek and not soulseek_available():
        opts.soulseek = False
        print("[SOULSEEK] Disabled (SLSK_USERNAME/SLSK_PASSWORD not set)")

    lock = threading.Lock()
    stats = {"flac": 0, "mp3": 0, "soulseek": 0, "skipped": 0, "in_plex": 0, "failed": 0}
    issues = []

    skip_map = {}
    if args.skip_in_plex:
        if not args.plex_host or not args.plex_dir:
            print("[PLEX] --skip-in-plex needs Plex config (env vars or CLI args)")
        else:
            try:
                from plex_dups import find_audio_files, match_tracks
                print("[PLEX] Checking library for tracks already present...")
                library = find_audio_files(host=args.plex_host, port=args.plex_port,
                                           user=PLEX_USER, key=PLEX_KEY,
                                           music_root=args.plex_dir)
                for idx, _artist, _title, text, _raw in match_tracks(library, tracks):
                    ext = Path(text).suffix.lower()
                    if args.quality != "lossless" or ext == ".flac":
                        skip_map[idx] = text
                note = " (FLAC only)" if args.quality == "lossless" else ""
                print(f"  {len(skip_map)}/{len(tracks)} already present{note}")
            except Exception as e:
                print(f"  [!] Plex pre-check unavailable: {e}")

    def safe_print(*a, **k):
        with lock:
            print(*a, **k)

    for idx, path_text in sorted(skip_map.items()):
        stats["in_plex"] += 1
        t = tracks[idx - 1]
        safe_print(f"[{idx}/{len(tracks)}] IN-PLEX {t['artist']} - {t['title']}\n            {path_text}")

    print(f"[DOWNLOAD] quality={args.quality}, {args.concurrent} parallel\n")
    with ThreadPoolExecutor(max_workers=args.concurrent) as executor:
        future_to_idx = {
            executor.submit(process_track, i, t, output_dir, playlist_name, opts, lock): i
            for i, t in enumerate(tracks, 1) if i not in skip_map
        }
        for future in as_completed(future_to_idx):
            idx, status, path, reason = future.result()
            track = tracks[idx - 1]
            stats[status] += 1
            if status in ("failed", "mp3", "soulseek"):
                issues.append((idx, track["artist"], track["title"], status, reason))
            note = f" ({reason})" if reason else ""
            name = path.name if path else "-"
            safe_print(f"[{idx}/{len(tracks)}] {status.upper():7s} "
                       f"{track['artist']} - {track['title']}{note}\n            {name}")

    print("\n" + "=" * 60)
    print(f"[DONE] flac={stats['flac']} mp3={stats['mp3']} soulseek={stats['soulseek']} "
          f"skipped={stats['skipped']} in_plex={stats['in_plex']} failed={stats['failed']}")
    for idx, artist, title, status, reason in sorted(issues):
        print(f"  #{idx:3d} {status}: {artist} - {title} [{reason}]")

    report = output_dir.parent / f"{output_dir.name} report.json"
    with open(report, "w", encoding="utf-8") as f:
        json.dump({"stats": stats, "issues": issues}, f, ensure_ascii=False, indent=2)
    print(f"[REPORT] {report}")

    if args.upload_plex and (stats["flac"] + stats["mp3"] + stats["soulseek"] + stats["skipped"]) > 0:
        if not args.plex_host or not args.plex_dir:
            print("\n[ERROR] Plex upload requires configuration:")
            print("  Set environment variables: MELODYMINE_PLEX_HOST and MELODYMINE_PLEX_DIR")
            print("  Or use CLI arguments: --plex-host and --plex-dir")
            sys.exit(1)
        upload_to_plex(output_dir, plex_host=args.plex_host,
                       plex_port=args.plex_port, plex_dir=args.plex_dir)


if __name__ == "__main__":
    main()