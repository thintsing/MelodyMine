#!/usr/bin/env python3
"""MelodyMine MCP server (stdio) — expose the CLI as agent tools.

Requires the optional ``mcp`` package:  pip install mcp
Run:  python scripts/mcp_server.py

Tools mirror the CLIs and return {ok, returncode, stdout, stderr_tail}.
"""

import subprocess
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent

try:
    from mcp.server.fastmcp import FastMCP  # mcp v1
except ImportError:
    try:
        from mcp.server.mcpserver import MCPServer as FastMCP  # mcp v2 renamed FastMCP
    except ImportError:
        FastMCP = None

_HAS_MCP = FastMCP is not None

STDERR_TAIL = 2000


def _run(argv, timeout=1800):
    """Run a MelodyMine CLI and wrap the result."""
    try:
        res = subprocess.run(argv, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=timeout)
        return {"ok": res.returncode == 0, "returncode": res.returncode,
                "stdout": res.stdout.strip(),
                "stderr_tail": res.stderr.strip()[-STDERR_TAIL:]}
    except subprocess.TimeoutExpired:
        return {"ok": False, "returncode": None, "stdout": "",
                "stderr_tail": f"timed out after {timeout}s"}
    except Exception as e:
        return {"ok": False, "returncode": None, "stdout": "", "stderr_tail": str(e)}


def build_search_argv(query, platform="auto", limit=None):
    argv = [sys.executable, str(SCRIPT_DIR / "music_helper.py"), "search", query, "--json"]
    if platform and platform != "auto":
        argv += ["--platform", platform]
    if limit:
        argv += ["--limit", str(limit)]
    return argv


def build_download_argv(query, platform="auto", fmt="auto", output=None, index=None,
                        no_lyrics=False):
    argv = [sys.executable, str(SCRIPT_DIR / "music_helper.py"), "download", query,
            "--json", "--format", fmt]
    if platform and platform != "auto":
        argv += ["--platform", platform]
    if output:
        argv += ["--output", output]
    if index:
        argv += ["--index", str(index)]
    if no_lyrics:
        argv += ["--no-lyrics"]
    return argv


def build_playlist_argv(json_path, quality="lossless", concurrent=4, upload_plex=False):
    argv = [sys.executable, str(SCRIPT_DIR / "spotify_batch_dl.py"), json_path,
            "--quality", quality, "--concurrent", str(concurrent)]
    if upload_plex:
        argv.append("--upload-plex")
    return argv


def build_dups_argv(json_path, delete=False):
    argv = [sys.executable, str(SCRIPT_DIR / "plex_dups.py"), json_path]
    if delete:
        argv.append("--delete")
    return argv


def build_lyrics_sync_argv(path, dry_run=True):
    argv = [sys.executable, str(SCRIPT_DIR / "music_helper.py"), "lyrics-sync", path]
    if dry_run:
        argv.append("--dry-run")
    return argv


def main():
    if not _HAS_MCP:
        print("ERROR: the 'mcp' package is required. Install it with: pip install mcp")
        sys.exit(1)

    mcp = FastMCP("MelodyMine")

    @mcp.tool()
    def search(query: str, platform: str = "auto", limit: int | None = None) -> dict:
        """Search tracks and return JSON results (platform: auto/kugou/kuwo/...)."""
        return _run(build_search_argv(query, platform, limit))

    @mcp.tool()
    def download(query: str, platform: str = "auto", fmt: str = "auto",
                 output: str | None = None, index: int | None = None) -> dict:
        """Download one track (URL or search query) with metadata, lyrics and tags."""
        return _run(build_download_argv(query, platform, fmt, output, index))

    @mcp.tool()
    def playlist_download(json_path: str, quality: str = "lossless",
                          concurrent: int = 4, upload_plex: bool = False) -> dict:
        """Download a playlist JSON (lossless-first: Kuwo FLAC -> YouTube MP3 -> Soulseek)."""
        return _run(build_playlist_argv(json_path, quality, concurrent, upload_plex))

    @mcp.tool()
    def plex_duplicates(json_path: str, delete: bool = False) -> dict:
        """Find playlist tracks duplicated elsewhere in the Plex library (dry-run unless delete)."""
        return _run(build_dups_argv(json_path, delete))

    @mcp.tool()
    def lyrics_sync(path: str, dry_run: bool = True) -> dict:
        """Backfill synced .lrc sidecars for a music directory."""
        return _run(build_lyrics_sync_argv(path, dry_run))

    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()