#!/usr/bin/env python3
"""Find playlist tracks that already exist elsewhere in a music library.

Dry-run by default: matches the playlist JSON against every audio file under
``--music-root`` on the Plex server and reports what it would delete.

Files living in an album-like directory (numbered track files) are treated as
album context and kept — a live album or compilation is not a duplicate of a
studio single, and deleting its tracks would break the album.

Usage:
    python scripts/plex_dups.py playlist.json              # report only
    python scripts/plex_dups.py playlist.json --delete     # delete loose dupes
    python scripts/plex_dups.py playlist.json --listing files.txt  # offline

SSH settings come from MELODYMINE_PLEX_* env vars / config defaults.
"""

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from config import PLEX_HOST, PLEX_KEY, PLEX_PORT, PLEX_USER, fix_msys_path

AUDIO_EXTS = (".mp3", ".flac", ".m4a", ".opus", ".wav", ".ogg", ".vorbis")
NUMERIC_PREFIX = re.compile(r"^\d{1,3}[\.\-\s_]")


def norm_key(s):
    """Lowercase alphanumerics + CJK only, for fuzzy matching."""
    return "".join(ch for ch in s.lower() if ch.isalnum() or "\u4e00" <= ch <= "\u9fff")


def find_audio_files(host=PLEX_HOST, port=PLEX_PORT, user=PLEX_USER,
                     key=PLEX_KEY, music_root="/home/media/music"):
    """Return audio file paths (bytes) under music_root via SSH."""
    expr = " -o ".join(f"-iname '*{ext}'" for ext in AUDIO_EXTS)
    remote = f"find {shlex.quote(music_root)} -type f \\( {expr} \\) | sort"
    res = subprocess.run(
        ["ssh", "-i", str(Path(key).expanduser()), "-p", str(port),
         f"{user}@{host}", remote],
        capture_output=True, timeout=180,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.decode("utf-8", "replace")[:300])
    return [line for line in res.stdout.splitlines() if line.strip()]


def load_listing(path):
    """Load a saved listing file (raw bytes lines)."""
    with open(path, "rb") as f:
        return [line for line in f.read().splitlines() if line.strip()]


def match_tracks(paths, tracks):
    """Match playlist tracks to library paths. Returns [(idx, artist, title, text, raw)]."""
    keys = []
    for i, t in enumerate(tracks, 1):
        artist = t["artist"].split(",")[0].strip()
        keys.append((i, artist, t["title"], norm_key(artist), norm_key(t["title"])))

    matches = []
    for raw in paths:
        text = raw.decode("utf-8", "replace")
        np = norm_key(text)
        for i, artist, title, na, nt in keys:
            if nt and na and nt in np and na in np:
                matches.append((i, artist, title, text, raw))
                break
    return matches


def build_dir_index(paths):
    """dir path (text) -> list of basenames (text)."""
    index = {}
    for raw in paths:
        text = raw.decode("utf-8", "replace")
        d, _, name = text.rpartition("/")
        index.setdefault(d, []).append(name)
    return index


def is_album_context(text_path, dir_index, min_ratio=0.5, min_files=3):
    """True when most sibling files carry numbered track prefixes."""
    d, _, _ = text_path.rpartition("/")
    siblings = dir_index.get(d, [])
    if len(siblings) < min_files:
        return False
    numbered = sum(1 for name in siblings if NUMERIC_PREFIX.match(name))
    return numbered / len(siblings) >= min_ratio


def classify(matches, paths, include_album_context=False):
    """Split matches into (to_delete, kept_album_context)."""
    dir_index = build_dir_index(paths)
    delete, keep = [], []
    for m in matches:
        if include_album_context or not is_album_context(m[3], dir_index):
            delete.append(m)
        else:
            keep.append(m)
    return delete, keep


def delete_files(entries, host=PLEX_HOST, port=PLEX_PORT, user=PLEX_USER, key=PLEX_KEY):
    """Delete matched files (and sidecars) on the server, byte-exact paths."""
    with tempfile.NamedTemporaryFile("wb", delete=False, suffix=".txt") as f:
        f.write(b"\n".join(e[4] for e in entries) + b"\n")
        local = f.name
    remote = "/tmp/melodymine_dups.txt"
    ssh_base = ["ssh", "-i", str(Path(key).expanduser()), "-p", str(port), f"{user}@{host}"]
    subprocess.run(["scp", "-i", str(Path(key).expanduser()), "-P", str(port),
                    local, f"{user}@{host}:{remote}"], capture_output=True)
    script = (
        'while IFS= read -r f; do [ -n "$f" ] || continue; rm -f -- "$f"; '
        'stem="${f%.*}"; for ext in lrc jpg jpeg png webp; do rm -f -- "$stem.$ext"; done; '
        'echo "deleted: $f"; done < "$REMOTE"; rm -f "$REMOTE"'
    ).replace("$REMOTE", shlex.quote(remote))
    res = subprocess.run(ssh_base + [script], capture_output=True, text=True,
                         encoding="utf-8", errors="replace")
    os.unlink(local)
    return res.stdout


def main():
    parser = argparse.ArgumentParser(description="Find playlist duplicates in the Plex library")
    parser.add_argument("json_file")
    parser.add_argument("--music-root", default="/home/media/music")
    parser.add_argument("--listing", help="Offline listing file instead of live SSH")
    parser.add_argument("--delete", action="store_true", help="Actually delete (default: dry-run)")
    parser.add_argument("--include-album-context", action="store_true",
                        help="Also delete matches inside album-like folders")
    parser.add_argument("--plex-host", default=PLEX_HOST)
    parser.add_argument("--plex-port", type=int, default=PLEX_PORT)
    args = parser.parse_args()
    args.music_root = fix_msys_path(args.music_root)

    with open(args.json_file, encoding="utf-8") as f:
        tracks = json.load(f).get("tracks", [])
    if not tracks:
        print("ERROR: no tracks in JSON")
        sys.exit(1)

    if args.listing:
        paths = load_listing(args.listing)
    else:
        paths = find_audio_files(music_root=args.music_root)
    print(f"[LIBRARY] {len(paths)} audio files, playlist {len(tracks)} tracks")

    matches = match_tracks(paths, tracks)
    delete, keep = classify(matches, paths, args.include_album_context)
    print(f"[MATCH] {len(matches)} duplicate(s): {len(delete)} to delete, "
          f"{len(keep)} kept as album context\n")
    for i, artist, title, text, _ in delete:
        print(f"  DELETE  #{i:3d} {artist} - {title}\n          {text}")
    for i, artist, title, text, _ in keep:
        print(f"  KEEP    #{i:3d} {artist} - {title} (album context)\n          {text}")

    if args.delete:
        if args.listing:
            print("\nERROR: --delete needs a live SSH connection (drop --listing)")
            sys.exit(1)
        if not delete:
            print("\nNothing to delete.")
            return
        print("\n[DELETE] executing...")
        print(delete_files(delete))


if __name__ == "__main__":
    main()