#!/usr/bin/env python3
"""
MelodyMine - Multi-platform audio downloader.

Bilibili: wbi API search + yt-dlp download (direct access, no proxy needed)
YouTube:  yt-dlp search + download (proxy optional, needed in China)
spotDL:   Spotify URL pipeline (optional, has known bugs)

Usage:
    python scripts/music_helper.py check
    python scripts/music_helper.py search "周杰伦 稻香"
    python scripts/music_helper.py download "周杰伦 稻香"
    python scripts/music_helper.py download "The Weeknd Blinding Lights" --proxy socks5://host:port
    python scripts/music_helper.py download "https://open.spotify.com/track/xxx"
    python scripts/music_helper.py download "周杰伦 稻香" --dry-run --json
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter

import audius_client
import bili_client
import kugou_client
import kuwo_client
import lyrics_client
import metadata as _metadata_mod
import netease_client
import soulseek_client
import ytmusic_client
from melodymine_common import (
    BILI_UA,
    DEFAULT_OUTPUT,
    SPOTDL_RANGE,
    auto_select_platform,
    build_spotdl_proxy_args,
    check_module,
    check_version_compat,
    debug_log,
    derive_query_from_filename,
    enable_utf8_stdio,
    ensure_deps,
    extract_bilibili_bvid,
    extract_netease_song_id,
    find_ffmpeg,
    is_accompaniment,
    is_bandcamp_url,
    is_bilibili_url,
    is_derivative,
    is_direct_download_url,
    is_netease_url,
    is_soundcloud_url,
    is_spotify_url,
    is_youtube_url,
    make_subprocess_env,
    pip_install,
    probe_audio,
    proxy_to_env,
    run_streaming,
    sanitize_filename,
    set_debug,
)

# ─── Dependencies ────────────────────────────────────────────────────────

# pip packages required for full functionality
REQUIRED_PACKAGES = ["yt-dlp", "requests", "pysocks"]
OPTIONAL_PACKAGES = ["imageio-ffmpeg", "spotdl"]


def has_spotdl(python):
    """Return spotdl version string if installed, else None."""
    return check_module(python, "spotdl")


# ─── Command builders (shared by dry-run and real execution) ─────────────

def _build_ytdlp_cmd(
    python, url_or_query, output, fmt, bitrate=None,
    embed_thumbnail=True, proxy=None, bili_ua=False, index=1,
    cookies=None, cookies_from_browser=None, ffmpeg_location=None,
):
    """Build the yt-dlp command list.

    Single source of truth for both dry-run preview and real execution.
    ``python`` is the interpreter path (or literal "python" for dry-run).
    ``ffmpeg_location`` is only added when ffmpeg isn't on the system PATH.
    """
    cmd = [
        python, "-m", "yt_dlp",
        url_or_query,
        "--playlist-items", str(index),
        "-f", "bestaudio/best",
        "-x",
        "--audio-format", fmt,
        "--embed-metadata",
        "-o", os.path.join(output, "%(title)s.%(ext)s"),
        "--no-warnings",
        "--newline",
    ]
    if ffmpeg_location and ffmpeg_location not in ("ffmpeg", "ffmpeg.exe"):
        cmd.extend(["--ffmpeg-location", ffmpeg_location])
    if bitrate:
        cmd.extend(["--audio-quality", str(bitrate)])
    else:
        cmd.extend(["--audio-quality", "0"])
    if embed_thumbnail:
        cmd.append("--embed-thumbnail")
    if bili_ua:
        cmd.extend(["--user-agent", BILI_UA])
    if proxy:
        cmd.extend(["--proxy", proxy])
    if cookies:
        cmd.extend(["--cookies", cookies])
    if cookies_from_browser:
        cmd.extend(["--cookies-from-browser", cookies_from_browser])
    # Concurrent fragment downloads for HLS/DASH streams (YouTube)
    cmd.extend(["--concurrent-fragments", "4"])
    return cmd


def _spotdl_bitrate(bitrate):
    """Lower-case a ``320K``-style bitrate for spotdl.

    spotdl validates ``--bitrate`` against a literal list of lowercase choices,
    so the ``320K`` that ffmpeg happily accepts is rejected outright by its parser.
    """
    text = str(bitrate)
    return text.lower() if re.fullmatch(r"\d+[Kk]", text) else text


def _build_spotdl_cmd(python, url, output, fmt, bitrate=None, proxy=None):
    """Build the spotdl download command list.

    Single source of truth for both dry-run preview and real execution.
    """
    cmd = [
        python, "-m", "spotdl", "download", url,
        "--output", output,
        "--format", fmt,
        "--print-errors",
    ]
    if bitrate:
        cmd.extend(["--bitrate", _spotdl_bitrate(bitrate)])
    # spotdl aborts before doing anything if ffmpeg is not on PATH, even when the
    # project already located one through imageio-ffmpeg.
    ffmpeg = find_ffmpeg(python) or find_ffmpeg()
    if ffmpeg:
        cmd.extend(["--ffmpeg", ffmpeg])
    cmd.extend(build_spotdl_proxy_args(proxy))
    return cmd


# ─── JSON / Plan helpers ─────────────────────────────────────────────────


def _emit_json(payload):
    """Print one machine-readable JSON line for agents."""
    print(json.dumps(payload, ensure_ascii=False))


# Platforms whose plan is fully described by their own name: search → resolve →
# direct HTTP download, with no yt-dlp anywhere in the pipeline.
_DIRECT_API_ENGINES = {
    "kuwo": ("kuwo-api-direct", "get_download_url()", "resolve CDN URL"),
    "kugou": ("kugou-api-direct", "get_download_url()", "resolve CDN URL"),
    "netease": ("netease-jfjt", "get_download_url()", "resolve jfjt URL"),
    "audius": ("audius-api-direct", "get_stream_url()", "resolve stream URL"),
}


def _download_plan(
    query, platform="auto", fmt="flac", output=None, proxy=None, bitrate=None,
    index=1, embed_thumbnail=True, no_metadata=False, cookies=None,
    cookies_from_browser=None,
):
    """Build a side-effect-free execution plan for dry-run and JSON reporting."""
    if not output:
        output = DEFAULT_OUTPUT

    # ``auto`` is resolved at runtime by probing the source codec (network).
    # The dry-run is side-effect-free, so it can't probe — substitute a
    # representative concrete format so the printed command is valid, keep
    # ``format`` as ``auto`` in the JSON to reflect user intent, and note
    # that the real choice happens at runtime.
    auto_note = None
    cmd_fmt, cmd_bitrate = fmt, bitrate
    if fmt == "auto":
        cmd_fmt, cmd_bitrate, _ = _resolve_auto_fmt(None, bitrate)
        auto_note = ("Format 'auto' resolves at runtime by probing the source "
                     "codec: flac if lossless, else mp3 320K. "
                     "Preview command uses mp3 as a representative.")

    if is_spotify_url(query):
        command = _build_spotdl_cmd("python", query, output, cmd_fmt, cmd_bitrate, proxy)
        notes = ["Spotify URLs are handled by spotDL."]
        if auto_note:
            notes.append(auto_note)
        return {
            "ok": True,
            "dry_run": True,
            "engine": "spotdl",
            "platform": "spotify",
            "query": query,
            "format": fmt,
            "output": output,
            "proxy": proxy,
            "cookies": cookies,
            "command": command,
            "notes": notes,
        }

    # NetEase URLs are resolved at runtime (requires network), so dry-run just notes it.
    netease_resolved = is_netease_url(query)

    # Direct download URLs (YouTube/SoundCloud/Bandcamp) skip search entirely.
    if is_direct_download_url(query):
        if is_youtube_url(query):
            src = "YouTube"
        elif is_soundcloud_url(query):
            src = "SoundCloud"
        else:
            src = "Bandcamp"
        command = _build_ytdlp_cmd(
            "python", query, output, cmd_fmt, cmd_bitrate,
            embed_thumbnail=embed_thumbnail, proxy=proxy, cookies=cookies,
            cookies_from_browser=cookies_from_browser, index=index,
        )
        return {
            "ok": True,
            "dry_run": True,
            "engine": "yt-dlp",
            "platform": src.lower(),
            "query": query,
            "format": fmt,
            "output": output,
            "proxy": proxy,
            "cookies": cookies,
            "cookies_from_browser": cookies_from_browser,
            "index": index,
            "embed_thumbnail": embed_thumbnail,
            "metadata": not no_metadata,
            "command": command,
            "notes": [f"{src}: direct URL download via yt-dlp (no search step)."] + ([auto_note] if auto_note else []),
        }

    # A pasted Bilibili link names the video already — no search step.
    if is_bilibili_url(query) and platform in ("auto", "bilibili"):
        bvid = extract_bilibili_bvid(query)
        url = f"https://www.bilibili.com/video/{bvid}" if bvid else query
        command = _build_ytdlp_cmd(
            "python", url, output, cmd_fmt, cmd_bitrate,
            embed_thumbnail=embed_thumbnail, bili_ua=True,
            index=1, proxy=proxy, cookies=cookies,
            cookies_from_browser=cookies_from_browser,
        )
        notes = ["Bilibili URL: direct download of the given video id (no search step)."]
        if not bvid:
            notes.append("Short link carries no bvid; yt-dlp follows the redirect.")
        if auto_note:
            notes.append(auto_note)
        return {
            "ok": True,
            "dry_run": True,
            "engine": "yt-dlp",
            "platform": "bilibili",
            "query": query,
            "format": fmt,
            "output": output,
            "proxy": proxy,
            "cookies": cookies,
            "cookies_from_browser": cookies_from_browser,
            "index": 1,
            "embed_thumbnail": embed_thumbnail,
            "metadata": not no_metadata,
            "command": command,
            "notes": notes,
        }

    selected = auto_select_platform(query) if platform == "auto" else platform
    notes = []

    if selected in _DIRECT_API_ENGINES:
        engine, resolve_fn, resolve_step = _DIRECT_API_ENGINES[selected]
        label = selected.capitalize()
        return {
            "ok": True,
            "dry_run": True,
            "engine": engine,
            "platform": selected,
            "query": query,
            "format": fmt,
            "output": output,
            "proxy": proxy,
            "index": index,
            "embed_thumbnail": embed_thumbnail,
            "metadata": not no_metadata,
            "command": f"{selected}_client.search({query!r}) → {resolve_fn} → urllib download",
            "notes": [f"{label}: search → {resolve_step} → direct download (no yt-dlp)."],
        }

    if selected == "bilibili":
        url_slot = "https://www.bilibili.com/video/<bvid>"
        if platform == "auto":
            notes.append("Chinese query in auto mode: the direct CJK catalogues "
                         f"({' → '.join(c.capitalize() for c in _CJK_CATALOGUES)}) are tried "
                         "first; the chain below only runs if they all fail.")
        notes.append("Bilibili dry-run: bvid is resolved at runtime via wbi search.")
        notes.append("Priority: Soulseek → Bilibili → YouTube.")
    else:
        url_slot = f"ytsearch:{query}"
        notes.append("Priority: Soulseek → YouTube (yt-dlp search + download).")

    if netease_resolved:
        notes.append("NetEase URL: resolved to song name at runtime, then downloaded via Bilibili/YouTube.")

    command = _build_ytdlp_cmd(
        "python", url_slot, output, cmd_fmt, cmd_bitrate,
        embed_thumbnail=embed_thumbnail,
        bili_ua=(selected == "bilibili"),
        index=index, proxy=proxy, cookies=cookies,
        cookies_from_browser=cookies_from_browser,
        # ffmpeg_location omitted on dry-run — it's a runtime-resolved path
    )

    if auto_note:
        notes.append(auto_note)

    return {
        "ok": True,
        "dry_run": True,
        "engine": "yt-dlp",
        "platform": selected,
        "query": query,
        "format": fmt,
        "output": output,
        "proxy": proxy,
        "cookies": cookies,
        "cookies_from_browser": cookies_from_browser,
        "index": index,
        "embed_thumbnail": embed_thumbnail,
        "metadata": not no_metadata,
        "command": command,
        "notes": notes,
    }


def _print_plan(plan):
    print("=== MelodyMine dry run ===")
    print(f"Platform : {plan['platform']}")
    print(f"Engine   : {plan['engine']}")
    print(f"Query    : {plan['query']}")
    print(f"Format   : {plan['format']}")
    print(f"Output   : {plan['output']}")
    if plan.get("proxy"):
        print(f"Proxy    : {plan['proxy']}")
    if plan.get("cookies"):
        print(f"Cookies  : {plan['cookies']}")
    if plan.get("cookies_from_browser"):
        print(f"Cookies (browser): {plan['cookies_from_browser']}")
    # yt-dlp and spotDL plans carry an argv list; the direct-API plans carry a
    # human-readable string, since there is no subprocess to spell out.
    command = plan["command"]
    print("Command  : " + (command if isinstance(command, str)
                          else " ".join(str(part) for part in command)))
    for note in plan.get("notes", []):
        print(f"Note     : {note}")


# ─── Metadata Enhancement (NetEase Music API + Title Parsing) ────────────

# ─── MusicBrainz Metadata Lookup (free, no auth, excellent for English songs) ─────

# Re-export from metadata module
parse_search_query = _metadata_mod.parse_search_query
parse_bili_title = _metadata_mod.parse_bili_title
rank_bili_results = _metadata_mod.rank_bili_results
rank_search_results = _metadata_mod.rank_search_results
_clean_artist = _metadata_mod._clean_artist

def resolve_netease_url(url):
    """Resolve a NetEase song URL to an 'Artist Title' search query.

    Returns a query string (e.g. "周杰伦 稻香") or None on failure.
    """
    song_id = extract_netease_song_id(url)
    if not song_id:
        return None
    data = netease_client.detail(song_id)
    if not data:
        return None
    artist = _clean_artist(data.get("artist", ""))
    title = data.get("title", "").strip()
    if artist and title:
        return f"{artist} {title}"
    if title:
        return title
    return None


# Re-export from metadata module (backward-compatible aliases)
_AUDIO_EXTS = _metadata_mod._AUDIO_EXTS
_list_audio_files = _metadata_mod.list_audio_files
find_downloaded_file = _metadata_mod.find_downloaded_file


_read_audio_tags = _metadata_mod.read_audio_tags
set_metadata = _metadata_mod.set_metadata


# Re-export from metadata module
itunes_search = _metadata_mod.itunes_search
_score_metadata_candidate = _metadata_mod._score_metadata_candidate
_best_metadata_candidate = _metadata_mod._best_metadata_candidate
enhance_metadata = _metadata_mod.enhance_metadata
verify_audio_file = _metadata_mod.verify_audio_file


def _finalize_download_result(result, output):
    """Post-download: verify file integrity and enrich result with audio info.

    Called on every successful download path in ``cmd_download`` so all
    platforms get the same verification treatment.
    """
    if not result.get("ok"):
        return result

    # Find the latest downloaded file
    filepath = _metadata_mod.find_downloaded_file(output)
    if not filepath:
        return result

    verify = verify_audio_file(filepath, python=sys.executable)
    if not verify.get("ok"):
        try:
            os.remove(filepath)
        except OSError:
            pass
        result["ok"] = False
        result["error"] = f"Integrity check failed: {verify.get('error')}"
        print(f"  [!] Integrity check failed: {verify.get('error')} — file removed")
        return result

    result["file"] = verify.get("path", filepath)
    result["size_mb"] = verify.get("size_mb")
    result["duration"] = verify.get("duration_str")
    result["codec"] = verify.get("codec")
    if verify.get("duration_str"):
        print(f"  Verified: {verify['size_mb']} MB, {verify['duration_str']}")

    return result


# ─── yt-dlp Download ─────────────────────────────────────────────────────

def _ytdlp_download(
    python, url_or_query, output, fmt, bitrate=None,
    embed_thumbnail=True, proxy=None, bili_ua=False, index=1,
    cookies=None, cookies_from_browser=None,
):
    """Run yt-dlp to download and convert audio. Returns True on success."""
    # Tell yt-dlp where ffmpeg is (critical when using imageio-ffmpeg).
    # This is the one arg that differs between dry-run (omitted) and real run.
    ffmpeg_exe = find_ffmpeg(python)

    cmd = _build_ytdlp_cmd(
        python, url_or_query, output, fmt, bitrate,
        embed_thumbnail=embed_thumbnail, proxy=proxy, bili_ua=bili_ua,
        index=index, cookies=cookies, cookies_from_browser=cookies_from_browser,
        ffmpeg_location=ffmpeg_exe,
    )

    env = make_subprocess_env()

    before = _list_audio_files(output)
    captured = []
    rc = run_streaming(cmd, env=env, lines_capture=captured)

    if rc != 0:
        return False

    new_file = find_downloaded_file(output, before=before)
    if new_file is not None:
        return True

    if "has already been downloaded" in "\n".join(captured):
        print(f"    [i] File already existed in {output}; no new download performed.")
        return True

    print(
        f"    [!] yt-dlp exited successfully but no new audio file appeared in "
        f"{output} (source may have been skipped, e.g. \"0 items\"). "
        "Treating as failure."
    )
    return False


# ─── Shared ffmpeg conversion ────────────────────────────────────────────

# ffmpeg codec mapping shared by all direct-download converters.
_FMT_CODEC = {
    "mp3": "libmp3lame",
    "flac": "flac",
    "opus": "libopus",
    "vorbis": "libvorbis",
    "wav": "pcm_s16le",
    "m4a": "aac",
}


def _ffmpeg_convert(ffmpeg_exe, raw_path, final_path, fmt, bitrate=None):
    """Convert a raw audio file to the target format via ffmpeg.

    Shared by the Bilibili API direct and NetEase direct download paths.
    Removes ``raw_path`` on success or failure. Returns True on success.
    For lossy formats (mp3/opus/vorbis) ``bitrate`` is applied when given;
    mp3 without a bitrate uses VBR quality 2.
    """
    convert_cmd = [ffmpeg_exe, "-y", "-i", raw_path, "-codec:a", _FMT_CODEC.get(fmt, "libmp3lame")]
    if fmt == "mp3":
        convert_cmd.extend(["-b:a", str(bitrate)] if bitrate else ["-qscale:a", "2"])
    elif bitrate:
        convert_cmd.extend(["-b:a", str(bitrate)])
    convert_cmd.append(final_path)
    try:
        result = subprocess.run(
            convert_cmd, capture_output=True, text=True, timeout=180,
            encoding="utf-8", errors="replace",
        )
        if result.returncode != 0:
            print(f"    [!] FFmpeg failed: {result.stderr[:200]}")
            return False
    except Exception as e:
        print(f"    [!] FFmpeg error: {e}")
        return False
    finally:
        if os.path.isfile(raw_path):
            os.remove(raw_path)

    print(f"    Converted: {os.path.getsize(final_path) / (1024 * 1024):.1f} MB ({fmt.upper()})")
    return True


# ─── Auto format: detect lossless vs lossy source ────────────────────────

# Codec substrings that indicate a genuinely lossless source stream.
_LOSSLESS_CODEC_RE = re.compile(r"flac|alac|pcm_|\bpcm\b|wav|aiff|truehd", re.IGNORECASE)


def _auto_fmt_from_codec(codec):
    """Decide the output format + bitrate for ``--format auto``.

    Real lossless sources (flac/alac/wav/pcm) are kept as flac; everything
    else (AAC/Opus/MP3) is encoded to mp3 320K — no more fake-lossless upcast.

    Returns ``(fmt, bitrate, reason)``.
    """
    c = codec or ""
    if c and _LOSSLESS_CODEC_RE.search(c):
        return "flac", None, f"源音频 {c} 为无损 → 保留无损 (flac)"
    return "mp3", "320K", (f"源音频 {c} 为有损 → mp3 320K" if c else "源音频格式未知 → 按 mp3 320K 处理")


def _bili_resolve_audio(bvid, python=None):
    """Resolve a Bilibili video to (audio_url, codec) of its best audio stream.

    Uses the official playurl API (cheap, no yt-dlp). Returns (None, None) on
    failure. Shared by the auto-format probe and the Bilibili API direct
    download path.
    """
    import urllib.request
    try:
        view_url = f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}"
        view_req = urllib.request.Request(view_url)
        view_req.add_header("User-Agent", BILI_UA)
        with urllib.request.urlopen(view_req, timeout=15) as resp:
            vd = json.loads(resp.read().decode("utf-8"))["data"]
            aid, cid = vd["aid"], vd["cid"]
        playurl = (
            "https://api.bilibili.com/x/player/playurl"
            f"?avid={aid}&cid={cid}&qn=16&fnver=0&fnval=4048&fourk=1"
        )
        play_req = urllib.request.Request(playurl)
        play_req.add_header("User-Agent", BILI_UA)
        play_req.add_header("Referer", "https://www.bilibili.com/")
        with urllib.request.urlopen(play_req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None, None
    audio_streams = data.get("data", {}).get("dash", {}).get("audio", [])
    audio_streams.sort(key=lambda s: s.get("bandwidth", 0), reverse=True)
    if not audio_streams:
        return None, None
    return audio_streams[0].get("baseUrl"), audio_streams[0].get("codecs", "")


def _probe_ytdlp_codec(python, target, index=1, timeout=30, proxy=None, cookies=None, cookies_from_browser=None):
    """Probe the audio codec yt-dlp would download for ``target``.

    Runs ``yt-dlp -J`` (metadata only, no download) and inspects the best
    audio-only format. Returns a codec string (e.g. ``flac``, ``opus``,
    ``mp4a.40.2``) or None on failure.
    """
    cmd = [
        python, "-m", "yt_dlp", "-J", "--no-warnings",
        "--playlist-items", str(index), target,
    ]
    if proxy:
        cmd.extend(["--proxy", proxy])
    if cookies:
        cmd.extend(["--cookies", cookies])
    if cookies_from_browser:
        cmd.extend(["--cookies-from-browser", cookies_from_browser])
    env = make_subprocess_env()
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout,
            env=env, encoding="utf-8", errors="replace",
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except Exception:
        return None
    # Playlist / search result → pick the chosen entry.
    if isinstance(data, dict) and data.get("_type") == "playlist":
        entries = [e for e in (data.get("entries") or []) if e]
        if not entries:
            return None
        data = entries[min(index - 1, len(entries) - 1)]
    if not isinstance(data, dict):
        return None
    # requested_formats = what yt-dlp actually selected (most accurate).
    req = data.get("requested_formats") or []
    audio_req = [f for f in req if f.get("vcodec") == "none"]
    if audio_req:
        return audio_req[0].get("acodec") or audio_req[0].get("ext")
    # Otherwise pick the best audio-only format from the full list.
    formats = data.get("formats") or []
    audio_fmts = [
        f for f in formats
        if f.get("vcodec") == "none" and f.get("acodec") and f.get("acodec") != "none"
    ]
    pool = audio_fmts or formats
    if not pool:
        return data.get("acodec") or data.get("ext")
    best = max(pool, key=lambda f: (f.get("abr") or 0))
    return best.get("acodec") or best.get("ext")


def _resolve_auto_fmt(codec, user_bitrate):
    """Resolve ``auto`` → concrete (fmt, bitrate) honoring a user override.

    ``user_bitrate`` (may be None) always wins over the auto-chosen bitrate.
    """
    fmt, auto_br, reason = _auto_fmt_from_codec(codec)
    bitrate = user_bitrate or auto_br
    return fmt, bitrate, reason


# ─── Bilibili API Direct Download (Tier 2: bypasses yt-dlp 412) ──────────

def _bili_api_download(bvid, output, fmt="flac", bitrate=None, python=None):
    """Download audio directly from Bilibili's playurl API, bypassing yt-dlp entirely."""
    if python is None:
        python, _, _ = ensure_deps()
    if not python:
        return False
    import urllib.request
    print("    -> yt-dlp blocked (412) - trying Bilibili API direct download...")

    # Step 1+2: Resolve audio stream URL + codec (shared with auto-format probe).
    audio_url, codec = _bili_resolve_audio(bvid, python=python)
    if not audio_url:
        print("    [!] Could not resolve Bilibili audio stream (no audio streams)")
        return False
    print(f"    Audio stream found (codec: {codec or '?'})")

    # Resolve auto format from the real codec.
    if fmt == "auto":
        fmt, bitrate, reason = _resolve_auto_fmt(codec, bitrate)
        print(f"    [auto] {reason}")
    aid = bvid  # used for temp filename; aid unknown here without extra call

    # Step 3: Download
    os.makedirs(output, exist_ok=True)
    raw_path = os.path.join(output, f"_bili_raw_{aid}.m4a")
    print("    Downloading audio stream...")
    try:
        dl_req = urllib.request.Request(audio_url)
        dl_req.add_header("User-Agent", BILI_UA)
        dl_req.add_header("Referer", "https://www.bilibili.com/")
        with urllib.request.urlopen(dl_req, timeout=120) as resp:
            with open(raw_path, "wb") as f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
    except Exception as e:
        print(f"    [!] Download failed: {e}")
        if os.path.isfile(raw_path): os.remove(raw_path)
        return False
    file_size_mb = os.path.getsize(raw_path) / (1024 * 1024)
    print(f"    Downloaded: {file_size_mb:.1f} MB")
    if file_size_mb < 0.1:
        os.remove(raw_path)
        return False

    # Step 4: Convert (or keep raw if target is m4a / lossless flac from flac source)
    ffmpeg_exe = find_ffmpeg(python)
    if not ffmpeg_exe or fmt == "m4a":
        final = os.path.join(output, f"bilibili_audio_{aid}.m4a")
        if raw_path != final: os.rename(raw_path, final)
        print(f"    Saved: {final}")
        return True

    print(f"    Converting to {fmt}...")
    final_path = os.path.join(output, f"bilibili_audio_{aid}.{fmt}")
    return _ffmpeg_convert(ffmpeg_exe, raw_path, final_path, fmt, bitrate)


# ─── Commands ────────────────────────────────────────────────────────────

def cmd_setup():
    """One-shot bootstrap: find Python, install all deps, get ffmpeg."""
    print("=" * 60)
    print("  MelodyMine — First-Time Setup")
    print("=" * 60)
    print()

    # Step 1: Find Python via the shared discovery (auto-installs deps)
    print("[1/4] Finding Python interpreter + installing dependencies...")
    py, _, ff = ensure_deps()
    if not py:
        print("  [FAIL] No Python found on this system.")
        print("         Install Python 3.10+ from https://python.org")
        return False
    print(f"  Found: {py}")
    ytdlp_ver = check_module(py, "yt_dlp")
    if ytdlp_ver:
        print(f"  yt-dlp: v{ytdlp_ver}")
    print()

    # Step 2: Verify packages
    print("[2/4] Verifying Python packages...")
    for pkg, mod in [("yt-dlp", "yt_dlp"), ("requests", "requests"),
                      ("pysocks", "socks"), ("imageio-ffmpeg", "imageio_ffmpeg")]:
        ver = check_module(py, mod)
        if ver:
            print(f"  [OK]   {pkg:20s} {ver}")
        else:
            print(f"  [FAIL] {pkg:20s} not installed")
    print()

    # Step 3: Find ffmpeg
    print("[3/4] Locating ffmpeg...")
    # Force re-detection (clear cache)
    import melodymine_common as _mc
    _mc._CACHED_FFMPEG = None
    ff = find_ffmpeg(py)
    if ff:
        # Get version
        try:
            r = subprocess.run([ff, "-version"], capture_output=True, text=True, timeout=5,
                               encoding="utf-8", errors="replace")
            ver_line = r.stdout.split("\n")[0] if r.returncode == 0 else ff
        except Exception:
            ver_line = ff
        print(f"  [OK] {ver_line}")
    else:
        print("  [FAIL] ffmpeg not found (system PATH + imageio-ffmpeg both failed)")
        return False
    print()

    # Step 4: Summary
    print("[4/4] Setup complete!")
    print()
    print("  You can now download music:")
    print('    python scripts/music_helper.py download "周杰伦 稻香"')
    print()
    print("  Platform availability:")
    has_yt = check_module(py, "yt_dlp")
    has_req = check_module(py, "requests")
    has_socks = check_module(py, "socks")
    if has_yt and ff:
        print("    [OK] Bilibili  (Chinese songs, no proxy needed)")
    if has_yt and has_socks and ff:
        print("    [OK] YouTube   (English songs, needs --proxy socks5://...)")
    if has_req:
        print("    [OK] NetEase   (metadata lookup for album/cover)")
    sp = has_spotdl(py)
    if sp:
        print(f"    [OK] Spotify   (via spotDL v{sp})")
    else:
        print(f"    [--] Spotify   (optional: pip install 'spotdl{SPOTDL_RANGE}')")
    print()
    return True


def cmd_check():
    print("=== MelodyMine — Dependency Check ===\n")

    # This will auto-install if needed
    py, ytdlp_ver, ff = ensure_deps()

    if py:
        print(f"  [OK]   Python:        {py}")
        print(f"  [OK]   yt-dlp:        v{ytdlp_ver}")
    else:
        print("  [FAIL] No Python with yt-dlp found")
        print("         Run: python scripts/music_helper.py setup")
        return False

    if ff:
        print(f"  [OK]   FFmpeg:        {ff}")
    else:
        print("  [FAIL] FFmpeg not found")
        return False

    # requests (for Bilibili wbi search)
    req_ver = check_module(py, "requests")
    if req_ver:
        print(f"  [OK]   requests:      v{req_ver} (for Bilibili API)")
    else:
        print("  [--]   requests:      not installed (auto-installs on first use)")

    # PySocks (for SOCKS5 proxy)
    socks_ver = check_module(py, "socks")
    if socks_ver:
        print("  [OK]   PySocks:       available (for SOCKS5 proxy)")
    else:
        print("  [--]   PySocks:       not installed (auto-installs on first use)")

    sp_ver = has_spotdl(py)
    if sp_ver:
        print(f"  [OK]   spotDL:        v{sp_ver}  (optional, for Spotify URLs)")
    else:
        print("  [--]   spotDL:        not installed (optional)")

    # ── Version compatibility checks ──
    print("\n  Version compatibility:")
    checks = []
    if ytdlp_ver:
        checks.append(("yt_dlp", "yt-dlp", ytdlp_ver))
    if sp_ver:
        checks.append(("spotdl", "spotdl", sp_ver))
    for mod, display, ver in checks:
        status, msg = check_version_compat(mod, ver)
        if status == "ok":
            print(f"  [OK]   {display:13s} v{ver}")
        elif status == "warn":
            print(f"  [WARN] {display:13s} {msg}")
        else:
            print(f"  [FAIL] {display:13s} {msg}")

    print("\n  Platforms:")
    print("    - Bilibili  (Chinese songs, no proxy needed)")
    print("    - YouTube   (English songs, proxy optional — needed in China)")
    print("    - Spotify URL  (optional, via spotDL)")

    # ── Soulseek credentials check ──
    slsk_user = os.environ.get("SLSK_USERNAME", "")
    slsk_pass = os.environ.get("SLSK_PASSWORD", "")
    if slsk_user and slsk_pass:
        print(f"\n  Soulseek P2P: [OK] configured (user: {slsk_user})")
        print("    Downloads prefer Soulseek first for best quality, then fall back to Bilibili/YouTube.")
    else:
        if not slsk_user and not slsk_pass:
            tip = "Set SLSK_USERNAME and SLSK_PASSWORD env vars"
        elif not slsk_user:
            tip = "Set SLSK_USERNAME env var (SLSK_PASSWORD is set)"
        else:
            tip = "Set SLSK_PASSWORD env var (SLSK_USERNAME is set)"
        print("\n  Soulseek P2P: [--] not configured")
        print(f"    {tip} to enable P2P downloads.")
        print("    Without credentials, downloads skip Soulseek automatically.")

    # ── External API health probe ──
    print("\n  External API reachability:")
    _check_api_health(py)

    print("\n=== Ready! ===")
    return True


def _check_api_health(python):
    """Concurrently probe the external APIs MelodyMine depends on.

    Reports each as [OK]/[FAIL] with latency, so users can self-diagnose
    whether a download failure is caused by a blocked/dead API rather than
    a local issue. Read-only, never installs anything, never blocks long.
    """
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor, as_completed

    probes = {
        "Bilibili": "https://api.bilibili.com/x/web-interface/nav",
        "NetEase":  "https://music.163.com",
        "iTunes":   "https://itunes.apple.com/search?term=test&limit=1",
        "MusicBrainz": "https://musicbrainz.org/ws/2/recording/?query=test&limit=1&fmt=json",
    }

    def _probe(name, url):
        try:
            req = urllib.request.Request(url)
            req.add_header("User-Agent", "MelodyMine/1.0 (health check)")
            t0 = time.time()
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp.read(1)  # read one byte to confirm response
            ms = (time.time() - t0) * 1000
            return name, True, f"{ms:.0f}ms"
        except Exception as e:
            return name, False, str(e)[:60]

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [pool.submit(_probe, n, u) for n, u in probes.items()]
        results = {}
        for fut in as_completed(futures, timeout=12):
            try:
                name, ok, info = fut.result()
                results[name] = (ok, info)
            except Exception:
                pass  # timeout on a single probe

    for name in probes:  # print in stable order
        if name in results:
            ok, info = results[name]
            status = "[OK]  " if ok else "[FAIL]"
            print(f"    {status} {name:12s} {info}")
        else:
            print(f"    [FAIL] {name:12s} timed out (>12s)")


def _search_youtube(py, query, limit, proxy=None):
    """Flat-playlist YouTube search via yt-dlp. Returns (results, error)."""
    cmd = [
        py, "-m", "yt_dlp",
        f"ytsearch:{query}",
        "--flat-playlist",
        "--print", "%(id)s\t%(title)s\t%(duration_string)s",
        "--playlist-end", str(limit),
        "--no-warnings",
    ]
    if proxy:
        cmd.extend(["--proxy", proxy])

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=make_subprocess_env(), encoding="utf-8", errors="replace",
    )
    results = []
    for line in proc.stdout:
        parts = line.strip().split("\t")
        if len(parts) >= 2:
            vid, title = parts[0], parts[1]
            results.append({
                "id": vid,
                "title": title,
                "duration": parts[2] if len(parts) > 2 else "?",
                "url": f"https://www.youtube.com/watch?v={vid}",
            })
    proc.wait()
    if results:
        return results, None
    err = (proc.stderr.read() if proc.stderr else "") or ""
    return [], err.strip() or None


def _version_tag(title):
    """Human-readable flag for a result that is not the studio original."""
    if is_accompaniment(title):
        return " [伴奏/纯音乐]"
    if is_derivative(title):
        return " [翻唱/现场]"
    return ""


# Direct-API catalogues share one result shape (artist/title/duration) and one
# ranking pass; only the field holding their per-track identifier differs.
_CATALOG_ID_KEY = {"kuwo": "music_id", "kugou": "hash", "netease": "id", "audius": "track_id"}


def _print_search_results(platform, results, error=None):
    if not results:
        if platform == "bilibili":
            print("No results or search failed.")
            print("Tip: Try --platform youtube --proxy socks5://host:port")
        elif platform == "ytmusic":
            print("No results (ytmusicapi returned empty).")
            print("Tip: Try --platform youtube or --proxy socks5://host:port")
        elif platform == "soulseek":
            print("No Soulseek results.")
            print("Make sure SLSK_USERNAME and SLSK_PASSWORD are set.")
        elif platform in _CATALOG_ID_KEY:
            print(f"No {platform.capitalize()} results.")
        else:
            if error:
                print(f"Search error: {error}")
            print("No results. Add --proxy if YouTube is blocked in your region.")
        return

    if platform == "bilibili":
        for i, r in enumerate(results, 1):
            print(f"  {i}. [{r['duration']}] {r['title']}{_version_tag(r.get('title', ''))}")
            print(f"     Uploader: {r['uploader']} | Plays: {r['play']} | bvid: {r['bvid']}")
            print()
        print(f"Top {len(results)} results. Use --index N to download a specific result.")
        print("Tip: 伴奏/纯音乐结果已排到列表后方，默认下载带人声版本。")
    elif platform == "ytmusic":
        for i, r in enumerate(results, 1):
            dur = r.get("duration") or "?"
            dur_str = f"{dur//60}:{dur%60:02d}" if isinstance(dur, int) else str(dur)
            print(f"  {i}. [{dur_str}] {r['title']}")
            print(f"     Artist: {r['artist']}" + (f" | Album: {r['album']}" if r['album'] else ""))
            print(f"     {r['url']}")
            print()
        print(f"Top {len(results)} results. Use --index N to download a specific result.")
    elif platform == "soulseek":
        user_count = Counter(r["username"] for r in results)
        print(f"Found {len(results)} files from {len(user_count)} users:\n")
        for r in results:
            name = r["filename"].rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
            size_mb = r["filesize"] / 1024 / 1024
            slot_flag = "[FREE]" if r["has_free_slots"] else "[QUEUE]"
            print(f"  {name}")
            print(f"     User: {r['username']:20s} | {size_mb:.1f}MB | {r['extension']} {slot_flag}")
            print()
    elif platform in _CATALOG_ID_KEY:
        id_key = _CATALOG_ID_KEY[platform]
        for i, r in enumerate(results, 1):
            dur = r.get("duration", 0)
            dur_str = f"{dur // 60}:{dur % 60:02d}" if dur else "?"
            print(f"  {i}. [{dur_str}] {r['artist']} - {r['title']}{_version_tag(r.get('title', ''))}")
            if r.get("album"):
                print(f"     Album: {r['album']} | {id_key}: {r.get(id_key)}")
            else:
                print(f"     {id_key}: {r.get(id_key)}")
            print()
        print(f"Top {len(results)} results. Use --index N to download a specific result.")
        print("Tip: 伴奏/翻唱/现场版本已排到列表后方，默认下载原版。")
    else:
        for i, r in enumerate(results, 1):
            print(f"  {i}. [{r['duration']}] {r['title']}")
            print(f"     {r['url']}")
            print()


def cmd_search(query, platform="auto", limit=5, proxy=None, json_output=False):
    """Search for songs. Returns the result list; prints it unless --json."""
    py, _, _ = ensure_deps()
    if not py:
        print("ERROR: No Python with yt-dlp found. Run 'setup' first:")
        print("  python scripts/music_helper.py setup")
        sys.exit(1)

    if platform == "auto":
        platform = auto_select_platform(query)
        # Mirror cmd_download: auto mode downloads a Chinese query from the
        # direct CJK catalogues first, so that is what --index N selects from.
        if platform == "bilibili":
            platform = _CJK_CATALOGUES[0]

    if not json_output:
        print(f"Searching on {platform} for: {query}")
        print("=" * 60)

    error = None
    if platform == "bilibili":
        # wbi API search is more reliable than yt-dlp's bilisearch
        results = rank_bili_results(bili_client.search(query, limit=limit))
    elif platform == "ytmusic":
        results = ytmusic_client.search(query, limit=limit)
    elif platform == "soulseek":
        results = soulseek_client.search(query, wait=15, max_results=limit * 10)[:limit]
    elif platform == "kuwo":
        results = rank_search_results(kuwo_client.search(query, limit=limit), query)
    elif platform == "kugou":
        results = rank_search_results(kugou_client.search(query, limit=limit), query)
    elif platform == "netease":
        results = rank_search_results(netease_client.search(query, limit=limit), query)
    elif platform == "audius":
        results = rank_search_results(audius_client.search(query, limit=limit), query)
    else:
        results, error = _search_youtube(py, query, limit, proxy)

    if json_output:
        payload = {
            "ok": not error,
            "platform": platform,
            "query": query,
            "count": len(results),
            "results": results,
        }
        if error:
            payload["error"] = error
        _emit_json(payload)
    else:
        _print_search_results(platform, results, error)

    return results


def cmd_meta(filepath, query=None, embed_thumbnail=True, json_output=False,
             fetch_lyrics=True):
    """Update metadata for an existing audio file.

    Uses the same multi-source lookup (MusicBrainz + NetEase + iTunes) as the
    download path. If ``query`` is omitted, the function tries to derive an
    artist/title query from the filename (e.g. "Artist - Title.mp3").
    """
    py, _, _ = ensure_deps()
    if not py:
        print("ERROR: No Python with yt-dlp found. Run 'setup' first:")
        print("  python scripts/music_helper.py setup")
        sys.exit(1)

    if not os.path.isfile(filepath):
        print(f"ERROR: File not found: {filepath}")
        sys.exit(1)

    if not query:
        query = derive_query_from_filename(filepath)

    output_dir = os.path.dirname(filepath) or "."
    print("=" * 60)
    print("  MelodyMine — Update metadata for existing file")
    print("=" * 60)
    print(f"  File     : {filepath}")
    print(f"  Query    : {query}")
    print(f"  Thumbnail: {'embed' if embed_thumbnail else 'skip'}")
    print()

    enhance_metadata(query, "", output_dir, embed_thumbnail=embed_thumbnail,
                     filepath=filepath, fetch_lyrics=fetch_lyrics)

    print("\n[OK] Metadata update complete!")
    result = {
        "ok": True,
        "operation": "meta",
        "file": filepath,
        "query": query,
    }
    if json_output:
        _emit_json(result)
    return result


# ── Library lyrics sync ──────────────────────────────────────────────────

def _iter_audio_files(root):
    """Yield every audio file under ``root``, recursively, in stable order."""
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in sorted(filenames):
            if os.path.splitext(name)[1].lower() in _AUDIO_EXTS:
                yield os.path.join(dirpath, name)


def _lyrics_target(artist, title, filepath):
    """Resolve the artist/title to search for, from tags or the filename.

    Tags win because a file named ``01 Track.flac`` says nothing, while a
    filename wins over missing tags. Returns ``(artist, title)``; title is
    None when neither source produced one.
    """
    if not title:
        derived = derive_query_from_filename(filepath)
        if derived:
            artist, title = parse_search_query(derived)
    # "01.mp3" derives to the title "01"; searching for that returns some
    # unrelated song, and wrong lyrics are worse than none.
    if title and title.strip().isdigit():
        title = None
    return artist, title


def cmd_lyrics_sync(directory, overwrite=False, dry_run=False, json_output=False,
                    limit=None):
    """Write a sibling ``.lrc`` for every audio file under ``directory``.

    The audio files are only ever read (ffmpeg tag lookup) — the sole file
    this creates is ``<same basename>.lrc`` next to each track, which is what
    Plex and most players pick up. Existing lyrics are left alone unless
    ``overwrite`` is set.
    """
    if not os.path.isdir(directory):
        print(f"ERROR: Not a directory: {directory}")
        return {"ok": False, "operation": "lyrics-sync", "directory": directory,
                "error": "Not a directory"}

    if not find_ffmpeg(sys.executable):
        print("ERROR: ffmpeg not found — cannot read audio tags.")
        print("  Run 'python scripts/music_helper.py setup' first.")
        return {"ok": False, "operation": "lyrics-sync", "directory": directory,
                "error": "ffmpeg not found"}

    files = list(_iter_audio_files(directory))
    if limit:
        files = files[:limit]

    print("=" * 60)
    print("  MelodyMine — lyrics sync")
    print("=" * 60)
    print(f"  Directory: {directory}")
    print(f"  Audio    : {len(files)} file(s)")
    print(f"  Mode     : {'dry-run' if dry_run else 'write'}"
          f"{' (overwrite existing)' if overwrite else ''}")
    print()

    stats = {"scanned": len(files), "written": 0, "existing": 0,
             "not_found": 0, "no_title": 0, "failed": 0}
    written = []

    for i, path in enumerate(files, 1):
        lrc_path = os.path.splitext(path)[0] + ".lrc"
        name = os.path.basename(path)

        if os.path.isfile(lrc_path) and not overwrite:
            stats["existing"] += 1
            continue

        artist, title = _read_audio_tags(path, python=sys.executable)
        artist, title = _lyrics_target(artist, title, path)
        if not title:
            stats["no_title"] += 1
            print(f"  [{i}/{len(files)}] {name} — no title in tags or filename, skipped")
            continue

        try:
            duration, _codec = probe_audio(path, sys.executable)
            data = lyrics_client.get_lyrics(artist, title, duration=duration) or {}
        except Exception as e:
            stats["failed"] += 1
            print(f"  [{i}/{len(files)}] {name} — lookup failed: {e}")
            continue

        synced = data.get("synced_lyrics") or ""
        plain = data.get("plain_lyrics") or ""
        if not (synced or plain):
            stats["not_found"] += 1
            print(f"  [{i}/{len(files)}] {artist or '?'} - {title} — no lyrics found")
            continue

        if dry_run:
            stats["written"] += 1
            written.append(lrc_path)
            print(f"  [{i}/{len(files)}] {name} — would write .lrc"
                  f"{' (synced)' if synced else ' (plain)'}")
            continue

        saved = lyrics_client.save_lrc(path, synced, plain)
        if saved:
            stats["written"] += 1
            written.append(saved)
            print(f"  [{i}/{len(files)}] {name} — .lrc written"
                  f"{' (synced)' if synced else ' (plain)'}")
        else:
            stats["failed"] += 1
            print(f"  [{i}/{len(files)}] {name} — could not write .lrc")

    print()
    print(f"  Lyrics written : {stats['written']}")
    print(f"  Already present: {stats['existing']}")
    print(f"  Not found      : {stats['not_found']}")
    if stats["no_title"]:
        print(f"  No title       : {stats['no_title']}")
    if stats["failed"]:
        print(f"  Failed         : {stats['failed']}")

    result = {"ok": stats["failed"] == 0, "operation": "lyrics-sync",
              "directory": os.path.abspath(directory), **stats}
    if json_output:
        result["files"] = written
        _emit_json(result)
    return result


def _try_soulseek_once(query, output, fmt, bitrate, embed_thumbnail, no_metadata,
                      slsk_user=None, slsk_pass=None, proxy=None,
                      fetch_lyrics=True):
    """Try a Soulseek P2P download once.  Returns result dict (ok=True on success)."""
    return _do_soulseek_download(
        query, output, fmt, bitrate, embed_thumbnail, no_metadata,
        slsk_user=slsk_user, slsk_pass=slsk_pass, proxy=proxy or "",
        fetch_lyrics=fetch_lyrics,
    )


def _soulseek_with_fallback(py, query, output, fmt, proxy, bitrate, index,
                            embed_thumbnail, no_metadata, cookies, before,
                            slsk_user, slsk_pass, quick, fallback_platform,
                            fetch_lyrics=True):
    """Try Soulseek first; if it fails or --quick, fall back to the named platform."""
    if not quick:
        print("=" * 60)
        print("  Platform : Soulseek (P2P) — primary")
        print(f"  Query    : {query}")
        print(f"  Format   : {fmt}")
        print(f"  Output   : {output}")
        print("=" * 60)
        print()
        result = _try_soulseek_once(
            query, output, fmt, bitrate, embed_thumbnail, no_metadata,
            slsk_user=slsk_user, slsk_pass=slsk_pass, proxy=proxy,
            fetch_lyrics=fetch_lyrics,
        )
        if result.get("ok"):
            return result
        print(f"\n  Soulseek failed. Falling back to {fallback_platform}...")
    else:
        print(f"  [--quick] Soulseek skipped, going straight to {fallback_platform}...")
    return None  # signal that fallback is needed


# ── Per-platform download pipelines ──────────────────────────────────────

def _download_bilibili(
    py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
    no_metadata, cookies, before, slsk_user, slsk_pass, quick,
    fetch_lyrics=True, bili_url=None,
):
    """Bilibili pipeline: Soulseek → wbi search + yt-dlp → API direct → YouTube.

    ``bili_url`` is set when the user pasted a Bilibili link. The Soulseek and
    search tiers are then skipped: searching a URL used to match whatever
    Bilibili's relevance ranking returned, which was often an unrelated video.
    """
    direct = bili_url is not None
    bvid = extract_bilibili_bvid(bili_url) if direct else None

    if not direct:
        # Tier 1: Soulseek P2P
        slsk_result = _soulseek_with_fallback(
            py, query, output, fmt, proxy, bitrate, index,
            embed_thumbnail, no_metadata, cookies, before,
            slsk_user, slsk_pass, quick, fallback_platform="Bilibili",
            fetch_lyrics=fetch_lyrics,
        )
        if slsk_result:
            return slsk_result

    # Tier 2: Bilibili wbi search + yt-dlp download
    print("=" * 60)
    print("  Platform : Bilibili (direct, no proxy)")
    print(f"  Query    : {query}")
    print(f"  Format   : {fmt}")
    print(f"  Output   : {output}")
    print("=" * 60)
    print()

    if direct:
        # b23.tv short links carry no id — let yt-dlp follow the redirect.
        url = f"https://www.bilibili.com/video/{bvid}" if bvid else bili_url
        info = bili_client.get_info(bvid) if bvid else None
        item = info or {"bvid": bvid or "", "title": "", "duration": ""}
        print(f"[1/3] Using the video id from the URL ({bvid or 'short link'})...")
        if info:
            print(f"  Found: [{info['duration']}] {info['title']}")
            if info.get("uploader"):
                print(f"  UP主  : {info['uploader']}")
        print()
        print("[2/3] Downloading via yt-dlp...")
    else:
        print("[1/3] Searching Bilibili...")
        results = bili_client.search(query, limit=max(index, 5))
        if not results:
            print("\n  Bilibili search failed (rate-limited or network issue).")
            print("  Falling back to YouTube...")
            return _do_youtube_download(
                py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
                no_metadata=no_metadata, cookies=cookies, before_snapshot=before,
                fetch_lyrics=fetch_lyrics,
            )

        results = rank_bili_results(results)
        skipped_accomp = sum(1 for r in results if is_accompaniment(r.get("title", "")))
        if skipped_accomp:
            print(f"  (优先选择带人声版本，已将 {skipped_accomp} 个伴奏/纯音乐结果排后)")

        item = results[min(index - 1, len(results) - 1)]
        bvid = item["bvid"]
        url = f"https://www.bilibili.com/video/{bvid}"
        print(f"  Found: [{item['duration']}] {item['title']}")
        print(f"  bvid: {bvid}")
        print()
        print("[2/3] Downloading via yt-dlp...")

    meta_query = query if not direct else (item.get("title") or "")

    actual_fmt, actual_bitrate = fmt, bitrate
    if fmt == "auto":
        _, codec = (_bili_resolve_audio(bvid, python=py) if bvid else (None, None))
        actual_fmt, actual_bitrate, reason = _resolve_auto_fmt(codec, bitrate)
        print(f"  [auto] {reason}")

    if _ytdlp_download(py, url, output, actual_fmt, actual_bitrate, embed_thumbnail,
                       bili_ua=True, index=1, cookies=cookies):
        if not no_metadata:
            enhance_metadata(meta_query, item.get("title", ""), output,
                             embed_thumbnail=embed_thumbnail,
                             before_snapshot=before, fetch_lyrics=fetch_lyrics)
        print("\n[OK] Download complete!")
        print(f"     Files saved to: {output}")
        return {"ok": True, "platform": "bilibili", "engine": "yt-dlp",
                "query": meta_query or query, "source_url": url, "format": actual_fmt,
                "output": output, "proxy": proxy, "cookies": cookies,
                "metadata": not no_metadata,
                "fallback": "none" if direct else "bilibili-after-soulseek"}

    # Tier 3: Bilibili API direct download
    print("\n  yt-dlp download failed (likely 412 Precondition Failed).")
    if bvid and _bili_api_download(bvid, output, actual_fmt, actual_bitrate, python=py):
        if not no_metadata:
            enhance_metadata(meta_query, item.get("title", ""), output,
                             embed_thumbnail=embed_thumbnail,
                             before_snapshot=before, fetch_lyrics=fetch_lyrics)
        print("\n[OK] Download complete (via Bilibili API direct)!")
        print(f"     Files saved to: {output}")
        return {"ok": True, "platform": "bilibili", "engine": "bili-api-direct",
                "query": meta_query or query, "source_url": url, "format": actual_fmt,
                "output": output, "metadata": not no_metadata,
                "fallback": "bili-api-direct"}

    if direct and not meta_query:
        # A pasted URL is not a usable search string — retrying on YouTube
        # would only return a different song.
        print("\n  Bilibili download failed and no title could be resolved "
              "for a YouTube fallback.")
        return {"ok": False, "platform": "bilibili", "query": query,
                "source_url": url,
                "error": "Bilibili download failed (yt-dlp and API direct)"}

    # Tier 4: YouTube fallback
    print("\n  Bilibili all tiers failed. Falling back to YouTube...")
    result = _do_youtube_download(
        py, meta_query or query, output, fmt, proxy, bitrate, index, embed_thumbnail,
        no_metadata=no_metadata, cookies=cookies, before_snapshot=before,
        fetch_lyrics=fetch_lyrics,
    )
    if result.get("ok"):
        return result

    print("\n  All platforms exhausted. Download failed.")
    return {"ok": False, "platform": "bilibili", "query": query,
            "error": "All download tiers exhausted (Soulseek, Bilibili, YouTube)"}


def _download_youtube(
    py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
    no_metadata, cookies, before, slsk_user, slsk_pass, quick,
    fetch_lyrics=True,
):
    """YouTube pipeline: Soulseek first → YouTube via yt-dlp search + download."""
    # Tier 1: Soulseek P2P
    slsk_result = _soulseek_with_fallback(
        py, query, output, fmt, proxy, bitrate, index,
        embed_thumbnail, no_metadata, cookies, before,
        slsk_user, slsk_pass, quick, fallback_platform="YouTube",
        fetch_lyrics=fetch_lyrics,
    )
    if slsk_result:
        return slsk_result

    # Tier 2: YouTube
    result = _do_youtube_download(
        py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
        no_metadata=no_metadata, cookies=cookies, before_snapshot=before,
        fetch_lyrics=fetch_lyrics,
    )
    if result.get("ok"):
        return result

    print("\n  All platforms exhausted. Download failed.")
    return {"ok": False, "platform": "youtube", "query": query,
            "error": "All download tiers exhausted (Soulseek, YouTube)"}


# Kugou's CDN answers on hosts its TLS certificate does not cover
# (fs.youthandroid2.kugou.com → CERTIFICATE_VERIFY_FAILED), so the audio is
# fetched over plain HTTP. The URL itself is signed and single-use.
def _plain_http(url):
    return url.replace("https://", "http://", 1) if url else url


_AUDIO_MAGIC = (
    (b"fLaC", "flac"),
    (b"ID3", "mp3"),
    (b"OggS", "ogg"),
    (b"FORM", "wav"),
)


def _sniff_audio_ext(path):
    """Guess a container from its first bytes.

    The CJK resolvers hand back whatever they have rather than what was asked
    for, so the extension cannot be derived from the request.
    """
    try:
        with open(path, "rb") as f:
            head = f.read(12)
    except OSError:
        return None
    for magic, ext in _AUDIO_MAGIC:
        if head.startswith(magic):
            return ext
    # MP4/M4A lead with a 4-byte box size, so the marker sits at offset 4.
    if head[4:8] == b"ftyp":
        return "m4a"
    if head[:1] == b"\xff" and head[1:2] in (b"\xf2", b"\xf3", b"\xfb"):
        return "mp3"
    return None


def _preview_clip_error(py, path, expected_secs):
    """Reject a download that is a licensed-track preview rather than the song.

    CJK catalogues answer VIP tracks with an ~11s clip that is still large
    enough to pass a byte-size check, so the only reliable signal is comparing
    the real duration against what search advertised. Returns an error message,
    or None when the file looks complete (or the duration cannot be read).
    """
    if not expected_secs:
        return None
    actual, _codec = probe_audio(path, py)
    if actual is None:
        return None
    if actual < expected_secs * 0.5:
        print(f"  [!] Source returned a {actual:.0f}s clip, not the full "
              f"{int(expected_secs) // 60}:{int(expected_secs) % 60:02d} track (VIP/preview-only).")
        return f"Source returned a preview clip ({actual:.0f}s of {int(expected_secs)}s)"
    if actual > expected_secs * 2.5:
        print(f"  [!] Source returned a {actual:.0f}s file for a "
              f"{int(expected_secs) // 60}:{int(expected_secs) % 60:02d} track (wrong match).")
        return f"Source returned a wrong-length file ({actual:.0f}s for {int(expected_secs)}s)"
    return None


def _kuwo_quality_for_fmt(fmt):
    """Map output format to the best Kuwo quality level."""
    if fmt in ("flac", "wav"):
        return "lossless"
    if fmt in ("mp3", "m4a", "opus", "vorbis"):
        return "exhigh"
    return "lossless"


def _netease_quality_for_fmt(fmt):
    """Map output format to the best NetEase (jfjt) quality level."""
    if fmt in ("mp3", "m4a", "opus", "vorbis"):
        return "exhigh"
    return "jymaster"


def _catalogue_failure(platform, query, error):
    """Uniform failure result for the direct-API catalogues."""
    return {"ok": False, "platform": platform, "query": query, "error": error}


def _search_catalogue(platform, label, search_fn, id_key, query, index, fmt, output):
    """Banner, search a direct-API catalogue, rank it and pick one entry.

    Returns ``(item, failure)``; exactly one is None. Ranking happens before the
    pick so accompaniments, covers and live recordings sink below the studio
    original and ``index`` 1 is the best match the catalogue actually has.
    """
    name = platform.capitalize()
    print("=" * 60)
    print(f"  Platform : {label}")
    print(f"  Query    : {query}")
    print(f"  Format   : {fmt}")
    print(f"  Output   : {output}")
    print("=" * 60)
    print()

    print(f"[1/3] Searching {name}...")
    results = search_fn(query, limit=max(index, 5))
    if not results:
        print(f"\n  {name} search returned no results.")
        return None, _catalogue_failure(
            platform, query, f"{name} search returned no results")

    results = rank_search_results(results, query)
    demoted = sum(1 for r in results
                  if is_accompaniment(r.get("title", "")) or is_derivative(r.get("title", "")))
    if demoted:
        print(f"  (优先原版，已将 {demoted} 个伴奏/翻唱/现场版本排后)")

    item = results[min(index - 1, len(results) - 1)]
    dur = item.get("duration", 0)
    dur_str = f"{dur // 60}:{dur % 60:02d}" if dur else "?"
    print(f"  Found: {item.get('artist') or '?'} - {item['title']}  [{dur_str}]")
    print(f"  {id_key}: {item[id_key]}")
    print()
    return item, None


def _download_kuwo(
    py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
    no_metadata, cookies, before, slsk_user, slsk_pass, quick,
    fetch_lyrics=True,
):
    """Kuwo pipeline: search → direct CDN download → metadata."""
    item, failure = _search_catalogue("kuwo", "Kuwo (酷我音乐)", kuwo_client.search,
                                      "music_id", query, index, fmt, output)
    if failure:
        return failure

    music_id = item["music_id"]
    quality = _kuwo_quality_for_fmt(fmt)
    print(f"[2/3] Resolving download URL (quality={quality})...")
    audio_url = kuwo_client.get_download_url(music_id, quality=quality)
    if not audio_url:
        print("  Failed to resolve download URL.")
        return _catalogue_failure("kuwo", query, "Kuwo download URL resolution failed")
    debug_log(f"kuwo url resolved: {audio_url[:80]}...")

    return _download_and_tag(
        "kuwo", "kuwo-api-direct", query, output, fmt, bitrate, py,
        audio_url, f"_kuwo_raw_{music_id}", item.get("artist"), item["title"],
        item.get("duration", 0), embed_thumbnail, no_metadata, fetch_lyrics,
        headers={"User-Agent": kuwo_client.UA, "Referer": "http://www.kuwo.cn/"},
    )


def _download_kugou(
    py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
    no_metadata, cookies, before, slsk_user, slsk_pass, quick,
    fetch_lyrics=True,
):
    """Kugou pipeline: search → direct CDN download → metadata."""
    item, failure = _search_catalogue("kugou", "Kugou (酷狗音乐)", kugou_client.search,
                                      "hash", query, index, fmt, output)
    if failure:
        return failure

    song_hash = item.get("sq_hash") or item.get("hq_hash") or item["hash"]
    print("[2/3] Resolving download URL...")
    audio_url = kugou_client.get_download_url(song_hash)
    if not audio_url:
        print("  Failed to resolve download URL.")
        return _catalogue_failure("kugou", query, "Kugou download URL resolution failed")
    debug_log(f"kugou url resolved: {audio_url[:80]}...")

    return _download_and_tag(
        "kugou", "kugou-api-direct", query, output, fmt, bitrate, py,
        _plain_http(audio_url), f"_kugou_raw_{song_hash}", item.get("artist"),
        item["title"], item.get("duration", 0),
        embed_thumbnail, no_metadata, fetch_lyrics,
        headers={"User-Agent": kugou_client.UA, "Referer": "https://www.kugou.com/"},
    )


def _download_netease(
    py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
    no_metadata, cookies, before, slsk_user, slsk_pass, quick,
    fetch_lyrics=True,
):
    """NetEase pipeline: search → jfjt resolver → direct download → metadata."""
    item, failure = _search_catalogue("netease", "NetEase (网易云音乐)", netease_client.search,
                                      "id", query, index, fmt, output)
    if failure:
        return failure

    song_id = item["id"]
    level = _netease_quality_for_fmt(fmt)
    print(f"[2/3] Resolving download URL (level={level})...")
    resolved = netease_client.get_download_url(song_id, level=level)
    if not resolved:
        print("  Failed to resolve download URL.")
        return _catalogue_failure("netease", query, "NetEase download URL resolution failed")
    audio_url = resolved["url"]
    debug_log(f"netease url resolved (level={resolved.get('level')}): {audio_url[:80]}...")

    return _download_and_tag(
        "netease", "netease-jfjt", query, output, fmt, bitrate, py,
        audio_url, f"_netease_raw_{song_id}", item.get("artist"),
        item["title"], item.get("duration", 0),
        embed_thumbnail, no_metadata, fetch_lyrics,
        headers={"User-Agent": netease_client.UA, "Referer": "https://music.163.com/"},
    )


def _download_and_tag(platform, engine, query, output, fmt, bitrate, py,
                      audio_url, raw_stem, artist, title, expected_dur,
                      embed_thumbnail, no_metadata, fetch_lyrics, headers=None):
    """Fetch a resolved audio URL, validate it, convert, tag and save.

    Shared by the direct-API pipelines (Kuwo, Kugou, Audius), which differ
    only in how they search and how they resolve the URL. Returns the result
    dict; ``ok`` is False when the source handed back something unusable.
    """
    import urllib.request

    print("[3/3] Downloading audio...")
    raw_path = os.path.join(output, f"{raw_stem}.part")

    req = urllib.request.Request(audio_url)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            with open(raw_path, "wb") as f:
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
    except Exception as e:
        print(f"  [!] {platform} download failed: {e}")
        if os.path.isfile(raw_path):
            os.remove(raw_path)
        return {"ok": False, "platform": platform, "query": query,
                "error": f"{platform} download failed: {e}"}

    def _reject(error):
        if os.path.isfile(raw_path):
            os.remove(raw_path)
        return {"ok": False, "platform": platform, "query": query, "error": error}

    size_mb = os.path.getsize(raw_path) / (1024 * 1024)
    if size_mb < 0.1:
        print("  [!] Downloaded file too small (<100KB)")
        return _reject("Downloaded file too small")
    print(f"  Downloaded: {size_mb:.1f} MB")

    ffmpeg_exe = find_ffmpeg(py)

    clip_error = _preview_clip_error(py, raw_path, expected_dur)
    if clip_error:
        return _reject(clip_error)

    raw_ext = _sniff_audio_ext(raw_path)
    if not raw_ext:
        # The CDN answered with something that is not a recognisable audio
        # container — typically a DRM/encrypted stream. Saving it under a
        # .mp3 name would poison the library; fail over instead.
        return _reject("Unrecognized audio container (likely encrypted/DRM stream)")
    debug_log(f"{platform} container sniffed as {raw_ext}")

    actual_fmt = raw_ext if fmt == "auto" else fmt
    song_name = sanitize_filename(f"{artist} - {title}" if artist else title)

    if ffmpeg_exe and actual_fmt != raw_ext:
        print(f"  Converting to {actual_fmt}...")
        final_path = os.path.join(output, f"{song_name}.{actual_fmt}")
        if not _ffmpeg_convert(ffmpeg_exe, raw_path, final_path, actual_fmt, bitrate):
            return {"ok": False, "platform": platform, "query": query,
                    "error": "ffmpeg conversion failed"}
    else:
        final_path = os.path.join(output, f"{song_name}.{raw_ext}")
        if raw_path != final_path:
            if os.path.isfile(final_path):
                os.remove(final_path)
            os.rename(raw_path, final_path)

    print(f"  Saved: {os.path.basename(final_path)}")

    if not no_metadata:
        enhance_metadata(
            query, f"{artist} - {title}", output,
            embed_thumbnail=embed_thumbnail, filepath=final_path,
            fetch_lyrics=fetch_lyrics,
        )

    print("\n[OK] Download complete!")
    print(f"     Files saved to: {output}")
    return {
        "ok": True, "platform": platform, "engine": engine,
        "query": query, "format": actual_fmt, "output": output,
        "metadata": not no_metadata,
    }


def _download_audius(
    py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
    no_metadata, cookies, before, slsk_user, slsk_pass, quick,
    fetch_lyrics=True,
):
    """Audius pipeline: search → stream URL → metadata."""
    item, failure = _search_catalogue("audius", "Audius (去中心化音乐)", audius_client.search,
                                      "track_id", query, index, fmt, output)
    if failure:
        return failure

    track_id = item["track_id"]
    print("[2/3] Resolving stream URL...")
    audio_url = audius_client.get_stream_url(track_id)
    if not audio_url:
        print("  Failed to resolve stream URL.")
        return _catalogue_failure("audius", query, "Audius stream URL resolution failed")
    debug_log(f"audius url resolved: {audio_url[:80]}...")

    return _download_and_tag(
        "audius", "audius-api-direct", query, output, fmt, bitrate, py,
        audio_url, f"_audius_raw_{track_id}", item.get("artist"), item["title"],
        item.get("duration", 0), embed_thumbnail, no_metadata, fetch_lyrics,
        headers={"User-Agent": audius_client.UA},
    )


# ── Platform dispatch table ──────────────────────────────────────────────

_PLATFORM_HANDLERS = {
    "bilibili": _download_bilibili,
    "youtube": _download_youtube,
    "kuwo": _download_kuwo,
    "kugou": _download_kugou,
    "netease": _download_netease,
    "audius": _download_audius,
    "ytmusic": "ytmusic",   # handled inline (has its own before_snapshot)
    "soulseek": "soulseek",  # handled inline (no fallback)
}

# Chinese queries in auto mode try these before the video-platform chain.
# Kugou first: it carries native FLAC, then Kuwo (official signed resolver),
# then NetEase via the jfjt resolver, which reaches its FLAC tier as well.
_CJK_CATALOGUES = ("kugou", "kuwo", "netease")


def _download_via_cjk_catalogue(
    py, query, output, fmt, bitrate, index, embed_thumbnail, no_metadata,
    fetch_lyrics, catalogues=_CJK_CATALOGUES,
):
    """Try the direct CJK catalogues in order. Returns None if all failed.

    These answer from their own CDN with the ranked studio original, so they
    beat searching a video platform for someone's upload — faster, lossless,
    and no proxy. Every failure falls through, including a licensed track that
    only yields a preview clip, so the caller's normal chain still runs.
    """
    for name in catalogues:
        result = _PLATFORM_HANDLERS[name](
            py, query, output, fmt, None, bitrate, index, embed_thumbnail,
            no_metadata, None, [], None, None, False,
            fetch_lyrics=fetch_lyrics,
        )
        if result.get("ok"):
            return result
        debug_log(f"cjk catalogue {name} failed: {result.get('error')}")
        print(f"\n  [!] {name.capitalize()} 未能提供完整音频"
              f"（{result.get('error')}），改用其他来源…\n")
    return None


def cmd_download(
    query, platform="auto", fmt="flac", output=None,
    proxy=None, bitrate=None, index=1, embed_thumbnail=True,
    no_metadata=False, cookies=None, cookies_from_browser=None,
    dry_run=False, json_output=False,
    debug=False, slsk_user=None, slsk_pass=None, quick=False,
    fetch_lyrics=True,
):
    """Download a song with automatic platform selection and fallback.

    When ``quick`` is True, Soulseek P2P is skipped entirely — the
    downloader goes straight to Bilibili/YouTube.  Useful for faster
    downloads when Soulseek is known to be slow or unavailable.
    """
    if debug:
        set_debug(True)
        debug_log(f"cmd_download: query={query!r} platform={platform} fmt={fmt} proxy={proxy}")

    if dry_run:
        plan = _download_plan(
            query, platform, fmt, output, proxy, bitrate, index,
            embed_thumbnail, no_metadata, cookies, cookies_from_browser,
        )
        if json_output:
            _emit_json(plan)
        else:
            _print_plan(plan)
        return plan

    py, _, _ = ensure_deps()
    if not py:
        print("ERROR: No Python with yt-dlp found. Run 'setup' first:")
        print("  python scripts/music_helper.py setup")
        sys.exit(1)
    debug_log(f"python={py}")

    # ── Special routes (no platform selection needed) ──
    if is_spotify_url(query):
        debug_log("route: spotify → spotdl")
        if fmt == "auto":
            fmt, bitrate, reason = _resolve_auto_fmt("opus", bitrate)
            debug_log(f"[auto] spotify: {reason}")
        return _download_via_spotdl(py, query, fmt, output, proxy, bitrate)

    if is_netease_url(query):
        return _download_netease_url(py, query, fmt, output, proxy, bitrate,
                                     index, embed_thumbnail, no_metadata, cookies,
                                     fetch_lyrics=fetch_lyrics)

    if is_direct_download_url(query):
        debug_log("route: direct url → yt-dlp")
        return _download_direct(py, query, fmt, output, proxy, bitrate,
                                index, embed_thumbnail, no_metadata, cookies,
                                cookies_from_browser=cookies_from_browser,
                                fetch_lyrics=fetch_lyrics)

    # A pasted Bilibili link already names the video — download that exact one
    # instead of searching for it.
    if is_bilibili_url(query) and platform in ("auto", "bilibili"):
        debug_log(f"route: bilibili url → direct (bvid={extract_bilibili_bvid(query)})")
        if not output:
            output = DEFAULT_OUTPUT
        os.makedirs(output, exist_ok=True)
        before = _list_audio_files(output)
        return _download_bilibili(
            py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
            no_metadata, cookies, before, slsk_user, slsk_pass, quick,
            fetch_lyrics=fetch_lyrics, bili_url=query,
        )

    # ── Search-based platforms ──
    auto = platform == "auto"
    if auto:
        platform = auto_select_platform(query)
        debug_log(f"auto-selected platform: {platform}")

    if not output:
        output = DEFAULT_OUTPUT
    os.makedirs(output, exist_ok=True)
    before = _list_audio_files(output)

    # Auto mode only — an explicit --platform is a request for that source.
    if auto and platform == "bilibili":
        result = _download_via_cjk_catalogue(
            py, query, output, fmt, bitrate, index, embed_thumbnail,
            no_metadata, fetch_lyrics,
        )
        if result:
            return result

    handler = _PLATFORM_HANDLERS.get(platform)
    if handler == "soulseek":
        return _try_soulseek_once(
            query, output, fmt, bitrate, embed_thumbnail, no_metadata,
            slsk_user=slsk_user, slsk_pass=slsk_pass, proxy=proxy,
            fetch_lyrics=fetch_lyrics,
        )
    if handler == "ytmusic":
        return _do_ytmusic_download(
            py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
            no_metadata=no_metadata, cookies=cookies, before_snapshot=before,
            fetch_lyrics=fetch_lyrics,
        )
    if callable(handler):
        return handler(
            py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
            no_metadata, cookies, before, slsk_user, slsk_pass, quick,
            fetch_lyrics=fetch_lyrics,
        )

    # Unknown platform — fall back to youtube
    return _download_youtube(
        py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
        no_metadata, cookies, before, slsk_user, slsk_pass, quick,
        fetch_lyrics=fetch_lyrics,
    )


def _download_netease_url(py, query, fmt, output, proxy, bitrate,
                          index, embed_thumbnail, no_metadata, cookies,
                          fetch_lyrics=True):
    """Handle NetEase URL: resolve → direct audio → fallback to Bilibili/YouTube."""
    debug_log("route: netease url → resolve → direct/bilibili/youtube")
    print("[NetEase] Resolving song info from URL...")
    song_id = extract_netease_song_id(query)
    resolved = resolve_netease_url(query)
    if resolved:
        print(f"  Resolved: {resolved}")
    else:
        print("  [!] Could not resolve NetEase URL, using raw URL as query")

    if not output:
        output = DEFAULT_OUTPUT

    # Tier 1: try NetEase direct audio (works for free/non-copyrighted songs)
    if song_id and resolved:
        before = _list_audio_files(output)
        if _netease_direct_download(song_id, resolved, output, fmt, bitrate, py):
            if not no_metadata:
                enhance_metadata(resolved, "", output, embed_thumbnail=embed_thumbnail,
                                 before_snapshot=before, fetch_lyrics=fetch_lyrics)
            print("\n[OK] Download complete (via NetEase direct)!")
            print(f"     Files saved to: {output}")
            return {"ok": True, "platform": "netease", "engine": "netease-outer-url",
                    "query": resolved, "source_url": query, "format": fmt,
                    "output": output, "metadata": not no_metadata, "fallback": False}
        print("    Falling back to Bilibili/YouTube search...")

    # Tier 2: fall through to normal Bilibili/YouTube pipeline via cmd_download
    new_query = resolved or query
    return _download_bilibili(
        py, new_query, output, fmt, proxy, bitrate, index, embed_thumbnail,
        no_metadata, cookies, _list_audio_files(output), None, None, False,
        fetch_lyrics=fetch_lyrics,
    )


def _do_soulseek_download(
    query, output, fmt, bitrate, embed_thumbnail, no_metadata,
    slsk_user=None, slsk_pass=None,
    proxy="",
    fetch_lyrics=True,
):
    """Download from Soulseek P2P network.

    Uses a single persistent session (search_and_download) to avoid
    re-login overhead. Falls back to multi-candidate retry if the
    combined call fails.
    """
    if not output:
        output = DEFAULT_OUTPUT
    os.makedirs(output, exist_ok=True)

    print("=" * 60)
    print("  Platform : Soulseek (P2P)")
    print(f"  Query    : {query}")
    print(f"  Format   : {fmt}")
    print(f"  Output   : {output}")
    print("=" * 60)
    print()

    print("[1/2] Searching + downloading from Soulseek network...")
    if proxy:
        print(f"  Proxy: {proxy}")

    # Tier 1: search_and_download in one session (efficient)
    debug_log("soulseek: tier 1 — search_and_download")
    ok, path = soulseek_client.search_and_download(
        query, output,
        username=slsk_user, password=slsk_pass,
        wait=20, timeout=600,
        proxy=proxy)

    if ok and path:
        print(f"\n[OK] Download complete! -> {path}")
        if not no_metadata:
            enhance_metadata(
                query, "", output,
                embed_thumbnail=embed_thumbnail, filepath=path,
                fetch_lyrics=fetch_lyrics)
        return {
            "ok": True, "platform": "soulseek", "engine": "p2p",
            "query": query, "format": fmt, "output": output,
            "metadata": not no_metadata,
        }

    # Tier 2: Multi-candidate retry with timeout scaling
    print("  search_and_download did not succeed. Trying multi-candidate mode...")
    debug_log("soulseek: tier 2 — search + download_best")

    results = soulseek_client.search(
        query, username=slsk_user, password=slsk_pass, wait=20,
        proxy=proxy)

    if not results:
        print("  No Soulseek results.")
        return {"ok": False, "platform": "soulseek", "error": "no results"}

    # Divide candidates by format and free-slot status
    flac_free = [r for r in results if r["extension"] == "flac" and r["has_free_slots"]]
    flac_all  = [r for r in results if r["extension"] == "flac"]
    mp3_free  = [r for r in results if r["extension"] in ("mp3",) and r["has_free_slots"]]
    mp3_all   = [r for r in results if r["extension"] in ("mp3",)]
    other     = [r for r in results if r["extension"] not in ("flac", "mp3")]

    candidates = (flac_free or flac_all or mp3_free or mp3_all or other)

    print(f"  Found {len(results)} files, trying download...")
    if candidates:
        ok, path = soulseek_client.download_best(
            candidates, output,
            username=slsk_user, password=slsk_pass, max_retries=2,
            proxy=proxy)

        if ok and path:
            print(f"\n[OK] Download complete! -> {path}")
            if not no_metadata:
                enhance_metadata(query, "", output,
                                 embed_thumbnail=embed_thumbnail, filepath=path,
                                 fetch_lyrics=fetch_lyrics)
            return {
                "ok": True, "platform": "soulseek", "engine": "p2p",
                "query": query, "format": fmt, "output": output,
                "metadata": not no_metadata,
            }

    print("\n[FAIL] Soulseek download failed.")
    return {"ok": False, "platform": "soulseek", "error": "download failed"}

def _do_ytmusic_download(
    py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
    no_metadata=False, cookies=None, before_snapshot=None,
    fetch_lyrics=True,
):
    """Download via YouTube Music API search + yt-dlp direct URL.

    Uses ``ytmusicapi`` for search (no cookies needed), then hands the
    ``music.youtube.com/watch?v=ID`` URL to yt-dlp.  Falls back to the
    standard YouTube yt-dlp search path if ytmusic search fails.
    """
    print("=" * 60)
    print("  Platform : YouTube Music (ytmusicapi search)")
    print(f"  Query    : {query}")
    print(f"  Format   : {fmt}")
    print(f"  Output   : {output}")
    print("  Proxy    : none (direct connection)")
    print("=" * 60)
    print()

    # Step 1: ytmusicapi search
    print("[1/2] Searching YouTube Music...")
    results = ytmusic_client.search(query, limit=max(index, 5))

    if not results:
        print("  YouTube Music search returned no results.")
        print("  Falling back to standard YouTube search...")
        return _do_youtube_download(
            py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
            no_metadata=no_metadata, cookies=cookies, before_snapshot=before_snapshot,
        )

    # Show results and let user pick
    for i, r in enumerate(results, 1):
        dur = r.get("duration")
        dur_str = f"{dur//60}:{dur%60:02d}" if isinstance(dur, int) else str(dur or "?")
        tag = " [selected]" if i == index else ""
        print(f"  {i}. [{dur_str}] {r['title']}{tag}")
        print(f"     Artist: {r['artist']}" + (f" | Album: {r['album']}" if r['album'] else ""))
        print()

    # Step 2: download
    item = results[min(index - 1, len(results) - 1)]
    video_id = item["videoId"]
    music_url = f"https://music.youtube.com/watch?v={video_id}"
    print("[2/2] Downloading via yt-dlp...")
    print(f"  Source: {item['title']}")
    print(f"  URL:    {music_url}")
    print()

    ok = _download_direct(
        py, music_url, fmt, output, proxy, bitrate,
        index=1, embed_thumbnail=embed_thumbnail, no_metadata=no_metadata,
        cookies=cookies, before_snapshot=before_snapshot,
    )
    if ok:
        return {
            "ok": True,
            "platform": "ytmusic",
            "engine": "yt-dlp",
            "query": query,
            "source_url": music_url,
            "format": fmt,
            "output": output,
            "proxy": proxy,
            "cookies": cookies,
            "metadata": not no_metadata,
        }

    # yt-dlp failed on music.youtube.com — fall back to standard YouTube
    print("  yt-dlp failed on music.youtube.com URL.")
    print("  Falling back to standard YouTube search...")
    return _do_youtube_download(
        py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
        no_metadata=no_metadata, cookies=cookies, before_snapshot=before_snapshot,
        fetch_lyrics=fetch_lyrics,
    )


def _do_youtube_download(
    py, query, output, fmt, proxy, bitrate, index, embed_thumbnail,
    no_metadata=False, cookies=None, cookies_from_browser=None,
    before_snapshot=None, fetch_lyrics=True,
):
    """Download from YouTube via yt-dlp search + download.
    Proxy is optional — users outside China don't need it.
    """
    search_query = f"ytsearch:{query}"
    print("=" * 60)
    print("  Platform : YouTube")
    print(f"  Query    : {query}")
    print(f"  Format   : {fmt}")
    print(f"  Output   : {output}")
    if proxy:
        print(f"  Proxy    : {proxy}")
    else:
        print("  Proxy    : none (direct connection)")
    if cookies:
        print(f"  Cookies  : {cookies}")
    if cookies_from_browser:
        print(f"  Cookies (browser): {cookies_from_browser}")
    print("=" * 60)
    print()

    # Snapshot existing audio if the caller didn't, so enhance_metadata targets
    # only the new file (yt-dlp mtime = upload date, not download time).
    if before_snapshot is None:
        before_snapshot = _list_audio_files(output)

    # Resolve auto format by probing the source codec (metadata only, no download).
    if fmt == "auto":
        codec = _probe_ytdlp_codec(py, search_query, index=index, proxy=proxy,
                                   cookies=cookies, cookies_from_browser=cookies_from_browser)
        fmt, bitrate, reason = _resolve_auto_fmt(codec, bitrate)
        print(f"  [auto] {reason}")

    ok = _ytdlp_download(
        py, search_query, output, fmt, bitrate, embed_thumbnail,
        proxy=proxy, index=index, cookies=cookies,
        cookies_from_browser=cookies_from_browser,
    )
    if ok:
        if not no_metadata:
            enhance_metadata(query, "", output, embed_thumbnail=embed_thumbnail,
                             before_snapshot=before_snapshot, fetch_lyrics=fetch_lyrics)
        print("\n[OK] Download complete!")
        print(f"     Files saved to: {output}")
        return {
            "ok": True,
            "platform": "youtube",
            "engine": "yt-dlp",
            "query": query,
            "source_url": search_query,
            "format": fmt,
            "output": output,
            "proxy": proxy,
            "cookies": cookies,
            "metadata": not no_metadata,
        }

    print("\n[FAIL] YouTube download failed.")
    print("\n--- Common YouTube Issues ---")
    if not proxy:
        print("  1. Network unreachable / timeout")
        print("     → If you're in China, YouTube is blocked.")
        print("       Add a proxy: --proxy socks5://HOST:PORT")
        print("       or: --proxy http://HOST:PORT")
    print("  2. 'Sign in to confirm you are not a bot'")
    print("     → YouTube detected automated access. Export cookies from browser:")
    print("       Install 'Get cookies.txt' extension, export YouTube cookies")
    print("       Then pass: --cookies cookies.txt")
    if proxy:
        print("  3. Proxy connection failed")
        print("     → Check proxy is working: curl --proxy socks5://host:port https://youtube.com")
    print("  4. Try different search terms (English names for Chinese songs)")
    return {"ok": False, "platform": "youtube", "query": query,
            "error": "YouTube download failed (all attempts)"}


def _download_direct(
    py, url, fmt, output, proxy, bitrate,
    index, embed_thumbnail, no_metadata, cookies, cookies_from_browser=None,
    before_snapshot=None, fetch_lyrics=True,
):
    """Download a direct URL (YouTube/SoundCloud/Bandcamp) via yt-dlp.

    No search step — yt-dlp downloads the URL directly.
    """
    if is_youtube_url(url):
        source = "YouTube"
    elif is_soundcloud_url(url):
        source = "SoundCloud"
    elif is_bandcamp_url(url):
        source = "Bandcamp"
    else:
        source = "Direct URL"

    if not output:
        output = DEFAULT_OUTPUT
    os.makedirs(output, exist_ok=True)
    # Snapshot existing audio so enhance_metadata targets only the new file.
    if before_snapshot is None:
        before_snapshot = _list_audio_files(output)

    print("=" * 60)
    print(f"  Source   : {source} (direct URL)")
    print(f"  URL      : {url}")
    print(f"  Format   : {fmt}")
    print(f"  Output   : {output}")
    if proxy:
        print(f"  Proxy    : {proxy}")
    if cookies:
        print(f"  Cookies  : {cookies}")
    if cookies_from_browser:
        print(f"  Cookies (browser): {cookies_from_browser}")
    print("=" * 60)
    print()

    # Resolve auto format by probing the source codec (metadata only, no download).
    if fmt == "auto":
        codec = _probe_ytdlp_codec(py, url, index=index, proxy=proxy,
                                   cookies=cookies, cookies_from_browser=cookies_from_browser)
        fmt, bitrate, reason = _resolve_auto_fmt(codec, bitrate)
        print(f"  [auto] {reason}")

    ok = _ytdlp_download(
        py, url, output, fmt, bitrate, embed_thumbnail,
        proxy=proxy, index=index, cookies=cookies,
        cookies_from_browser=cookies_from_browser,
    )
    if ok:
        if not no_metadata:
            enhance_metadata(url, "", output, embed_thumbnail=embed_thumbnail,
                             before_snapshot=before_snapshot, fetch_lyrics=fetch_lyrics)
        print("\n[OK] Download complete!")
        print(f"     Files saved to: {output}")
        return {
            "ok": True,
            "platform": source.lower(),
            "engine": "yt-dlp",
            "query": url,
            "source_url": url,
            "format": fmt,
            "output": output,
            "proxy": proxy,
            "cookies": cookies,
            "metadata": not no_metadata,
        }

    print(f"\n[FAIL] {source} download failed.")
    if is_youtube_url(url) and not proxy:
        print("  → If you're in China, YouTube is blocked. Add: --proxy socks5://HOST:PORT")
    elif is_youtube_url(url):
        print("  → Check proxy is working, or try: --cookies cookies.txt")
    else:
        print("  → Check the URL is valid and publicly accessible.")
    return {"ok": False, "platform": source.lower(), "query": url,
            "error": f"{source} download failed (all attempts)"}


def _netease_direct_download(song_id, song_name, output, fmt, bitrate, python):
    """Try to download audio directly from NetEase's outer URL.

    NetEase exposes a 302 redirect endpoint:
      https://music.163.com/song/media/outer/url?id=<id>.mp3
    Free songs redirect to a CDN audio file; copyrighted songs redirect to
    a 404 page. This function returns True on success, False if the song is
    restricted or unavailable.
    """
    import urllib.error
    import urllib.request

    outer_url = f"https://music.163.com/song/media/outer/url?id={song_id}.mp3"
    print("    ↳ Trying NetEase direct audio...")

    # The outer URL always serves 128k mp3 — auto resolves to mp3 (no upcast).
    if fmt == "auto":
        fmt, bitrate, reason = _resolve_auto_fmt("mp3", bitrate)
        print(f"    [auto] {reason}")

    # Follow the redirect to check if we get audio or a 404 page
    req = urllib.request.Request(outer_url)
    req.add_header("User-Agent", BILI_UA)
    req.add_header("Referer", "https://music.163.com/")
    try:
        resp = urllib.request.urlopen(req, timeout=15)
        final_url = resp.url
        if "404" in final_url:
            print("    [!] NetEase direct: song is restricted (404 redirect)")
            return False
        content_type = resp.headers.get("Content-Type", "")
        if "audio" not in content_type and "octet-stream" not in content_type:
            print(f"    [!] NetEase direct: not audio (content-type: {content_type})")
            return False
    except Exception as e:
        print(f"    [!] NetEase direct: {e}")
        return False

    # We have a real audio stream — download it
    os.makedirs(output, exist_ok=True)
    raw_path = os.path.join(output, f"_netease_raw_{song_id}.mp3")
    print("    Downloading from NetEase CDN...")
    try:
        req2 = urllib.request.Request(final_url)
        req2.add_header("User-Agent", BILI_UA)
        req2.add_header("Referer", "https://music.163.com/")
        with urllib.request.urlopen(req2, timeout=120) as r:
            with open(raw_path, "wb") as f:
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
    except Exception as e:
        print(f"    [!] NetEase download failed: {e}")
        if os.path.isfile(raw_path):
            os.remove(raw_path)
        return False

    size_mb = os.path.getsize(raw_path) / (1024 * 1024)
    if size_mb < 0.1:
        os.remove(raw_path)
        print("    [!] NetEase direct: file too small (<100KB)")
        return False
    print(f"    Downloaded: {size_mb:.1f} MB")

    # Convert if needed
    ffmpeg_exe = find_ffmpeg(python)
    if not ffmpeg_exe or fmt == "mp3":
        final_path = os.path.join(output, f"{sanitize_filename(song_name)}.mp3")
        if raw_path != final_path:
            os.rename(raw_path, final_path)
        print(f"    Saved: {os.path.basename(final_path)}")
        return True

    print(f"    Converting to {fmt}...")
    final_path = os.path.join(output, f"{sanitize_filename(song_name)}.{fmt}")
    return _ffmpeg_convert(ffmpeg_exe, raw_path, final_path, fmt, bitrate)


def _download_via_spotdl(python, url, fmt, output, proxy, bitrate):
    """Delegate Spotify URL downloads to spotDL."""
    sp_ver = has_spotdl(python)
    if not sp_ver:
        print("  spotDL not installed, auto-installing...")
        pip_install(python, [f"spotdl{SPOTDL_RANGE}"])
        sp_ver = has_spotdl(python)
    if not sp_ver:
        print("ERROR: spotDL installation failed.")
        print("       Try manually: pip install spotdl")
        print("       Or search by song name instead of Spotify URL.")
        return {"ok": False, "platform": "spotify", "query": url,
                "error": "spotDL installation failed"}

    if not output:
        output = DEFAULT_OUTPUT
    os.makedirs(output, exist_ok=True)

    cmd = _build_spotdl_cmd(python, url, output, fmt, bitrate, proxy)

    env = make_subprocess_env()
    if proxy:
        # --proxy only reaches yt-dlp. spotdl's own Spotify lookup goes through a
        # plain HTTP client that reads the process environment, so without these it
        # connects directly and hangs even when a working proxy was supplied.
        env.update(proxy_to_env(proxy))

    print("=" * 60)
    print("  Engine   : spotDL (Spotify URL)")
    print(f"  URL      : {url}")
    print(f"  Format   : {fmt}")
    print(f"  Output   : {output}")
    if proxy:
        print(f"  Proxy    : {proxy}")
    print("=" * 60)
    print()

    exit_code = run_streaming(cmd, env=env)

    if exit_code != 0:
        print(f"\n[FAIL] spotDL exited with code {exit_code}")
        print("\n--- Common spotDL Issues ---")
        print("  1. KeyError 'uri'   -> SpotipyFree API bug")
        print("  2. YouTube blocked  -> Ensure proxy is working")
        print("  3. Fallback         -> Search by song name instead of Spotify URL")
        return {"ok": False, "platform": "spotify", "query": url,
                "error": f"spotDL exited with code {exit_code}"}

    print("\n[OK] Download complete!")
    print(f"     Files saved to: {output}")
    return {
        "ok": True,
        "platform": "spotify",
        "engine": "spotdl",
        "query": url,
        "source_url": url,
        "format": fmt,
        "output": output,
        "proxy": proxy,
        "cookies": None,
        "metadata": True,
    }


# ─── CLI ─────────────────────────────────────────────────────────────────

def main():
    enable_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="MelodyMine - Multi-platform audio downloader",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  setup                                    First-time setup (install all deps)
  check                                    Verify dependencies
  search "周杰伦 稻香"                      Search Bilibili (auto)
  search "The Weeknd" --proxy socks5://...  Search YouTube
  download "周杰伦 稻香"                     Download (Bilibili, no proxy)
  download "The Weeknd" --proxy socks5://HOST:PORT
  download "https://open.spotify.com/track/xxx"   Via spotDL
  download "周杰伦 稻香" --format flac        FLAC format
  download "周杰伦 稻香" --index 2           Download 2nd search result
  download "周杰伦 稻香" --dry-run           Preview the command without executing
  download "周杰伦 稻香" --dry-run --json    Machine-readable plan for agents
  meta "D:\\Music\\song.mp3"               Update metadata for an existing file
  meta "D:\\Music\\song.mp3" --query "Artist Song"  Specify lookup query
        """,
    )
    sub = parser.add_subparsers(dest="operation")

    sub.add_parser("setup", help="First-time setup: install all dependencies automatically")
    sub.add_parser("check", help="Verify dependencies (auto-installs if missing)")

    p_search = sub.add_parser("search", help="Search for songs (no download)")
    p_search.add_argument("query", help="Search query")
    p_search.add_argument("--platform", default="auto", choices=["auto", "bilibili", "youtube", "ytmusic", "soulseek", "kuwo", "kugou", "netease", "audius"])
    p_search.add_argument("--limit", type=int, default=5)
    p_search.add_argument("--proxy", default=None)
    p_search.add_argument("--json", action="store_true",
                          help="Output machine-readable JSON instead of the ranked list")

    p_meta = sub.add_parser("meta", help="Update metadata for an existing audio file")
    p_meta.add_argument("filepath", help="Path to the audio file")
    p_meta.add_argument("--query", default=None,
                        help="Search query for metadata lookup (default: derive from filename)")
    p_meta.add_argument("--no-thumbnail", action="store_true",
                        help="Skip cover art embedding")
    p_meta.add_argument("--no-lyrics", action="store_true",
                        help="Skip lyrics fetching")
    p_meta.add_argument("--json", action="store_true",
                        help="Output machine-readable JSON after update")

    p_ls = sub.add_parser(
        "lyrics-sync",
        help="Write a matching .lrc next to every audio file in a directory",
    )
    p_ls.add_argument("directory", help="Library directory to scan (recursive)")
    p_ls.add_argument("--overwrite", action="store_true",
                      help="Re-fetch lyrics even when a .lrc already exists")
    p_ls.add_argument("--dry-run", action="store_true",
                      help="Report what would be written without touching the disk")
    p_ls.add_argument("--limit", type=int, default=None,
                      help="Stop after N audio files (useful for a test pass)")
    p_ls.add_argument("--json", action="store_true",
                      help="Output machine-readable JSON instead of the progress log")

    p_dl = sub.add_parser("download", help="Download a song")
    p_dl.add_argument("query", help="Song name, artist, Spotify URL, or search query")
    p_dl.add_argument("--platform", default="auto", choices=["auto", "bilibili", "youtube", "ytmusic", "soulseek", "kuwo", "kugou", "netease", "audius"])
    p_dl.add_argument("--format", default="auto",
                      choices=["auto", "mp3", "flac", "m4a", "opus", "wav", "vorbis"],
                      help="Output format. 'auto' probes the source: flac if lossless, else mp3 320K")
    p_dl.add_argument("--output", default=None, help="Output dir (default: ~/Music/MelodyMine)")
    p_dl.add_argument("--proxy", default=None, help="Proxy for YouTube/Soulseek (e.g. socks5://127.0.0.1:7897)")
    p_dl.add_argument("--cookies", default=None, help="cookies.txt path for YouTube sign-in/bot checks")
    p_dl.add_argument("--cookies-from-browser", default=None, choices=["chrome", "edge", "firefox", "opera", "brave"],
                      help="Auto-read cookies from browser (yt-dlp native support)")
    p_dl.add_argument("--bitrate", default=None, help="Audio bitrate (e.g. 320K)")
    p_dl.add_argument("--index", type=int, default=1, help="Search result index (1-based)")
    p_dl.add_argument("--no-thumbnail", action="store_true")
    p_dl.add_argument("--no-lyrics", action="store_true",
                      help="Skip lyrics fetching")
    p_dl.add_argument("--no-metadata", action="store_true",
                      help="Skip metadata enhancement (multi-source lookup + ID3 tags + rename)")
    p_dl.add_argument("--dry-run", action="store_true",
                      help="Print the command that would run without executing")
    p_dl.add_argument("--json", action="store_true",
                      help="Output machine-readable JSON (use with --dry-run or after download)")
    p_dl.add_argument("--debug", action="store_true",
                      help="Write a session log to ~/.melodymine/last_run.log for troubleshooting")
    p_dl.add_argument("--slsk-user", default=None, help="Soulseek username (or set SLSK_USERNAME env)")
    p_dl.add_argument("--slsk-pass", default=None, help="Soulseek password (or set SLSK_PASSWORD env)")
    p_dl.add_argument("--quick", action="store_true",
                      help="Skip Soulseek P2P tier — go straight to Bilibili/YouTube for faster downloads")

    args = parser.parse_args()

    if args.operation == "setup":
        ok = cmd_setup()
        sys.exit(0 if ok else 1)
    elif args.operation == "check":
        ok = cmd_check()
        sys.exit(0 if ok else 1)
    elif args.operation == "search":
        cmd_search(args.query, args.platform, args.limit, args.proxy,
                   json_output=args.json)
    elif args.operation == "meta":
        cmd_meta(
            args.filepath,
            query=args.query,
            embed_thumbnail=not args.no_thumbnail,
            json_output=args.json,
            fetch_lyrics=not args.no_lyrics,
        )
    elif args.operation == "lyrics-sync":
        result = cmd_lyrics_sync(
            args.directory,
            overwrite=args.overwrite,
            dry_run=args.dry_run,
            json_output=args.json,
            limit=args.limit,
        )
        sys.exit(0 if result.get("ok") else 1)
    elif args.operation == "download":
        result = cmd_download(
            args.query,
            platform=args.platform,
            fmt=args.format,
            output=args.output,
            proxy=args.proxy,
            cookies=args.cookies,
            cookies_from_browser=args.cookies_from_browser,
            bitrate=args.bitrate,
            index=args.index,
            embed_thumbnail=not args.no_thumbnail,
            no_metadata=args.no_metadata,
            dry_run=args.dry_run,
            json_output=args.json,
            debug=args.debug,
            slsk_user=args.slsk_user,
            slsk_pass=args.slsk_pass,
            quick=args.quick,
            fetch_lyrics=not args.no_lyrics,
        )
        # Post-download: verify file integrity for successful downloads
        if not args.dry_run and isinstance(result, dict) and result.get("ok"):
            output_dir = args.output or DEFAULT_OUTPUT
            result = _finalize_download_result(result, output_dir)
        # Emit JSON for non-dry-run successful downloads (dry-run already emitted).
        if args.json and not args.dry_run and isinstance(result, dict):
            _emit_json(result)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
