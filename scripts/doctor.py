#!/usr/bin/env python3
"""MelodyMine doctor — one command that explains why downloads fail.

Checks dependencies, ffmpeg, proxy, catalogue reachability, Plex access and
Soulseek credentials. Exit code 0 when the core checks pass, 1 otherwise.

Usage:  python scripts/doctor.py
"""

import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import melodymine_common as mc
from config import PLEX_DIR, PLEX_HOST, PLEX_KEY, PLEX_PORT, PLEX_USER

OK, WARN, FAIL = "OK", "WARN", "FAIL"

DEPS = [("yt-dlp", "yt_dlp"), ("requests", "requests"), ("pysocks", "socks"),
        ("imageio-ffmpeg", "imageio_ffmpeg"), ("mutagen", "mutagen"),
        ("spotdl", "spotdl")]

CORE_LABELS = {"Dependencies", "ffmpeg", "Kuwo", "Kugou"}


def check_python():
    v = sys.version_info
    status = OK if v >= (3, 10) else FAIL
    return ("Python", status, f"{v.major}.{v.minor}.{v.micro}")


def check_deps():
    if not mc:
        return ("Dependencies", FAIL, "melodymine_common failed to import")
    missing = []
    versions = []
    for pkg, mod in DEPS:
        ver = mc.check_module(sys.executable, mod)
        if ver:
            versions.append(f"{pkg}={ver}")
        else:
            missing.append(pkg)
    if missing:
        return ("Dependencies", FAIL,
                f"missing: {', '.join(missing)} — run: python scripts/music_helper.py setup")
    return ("Dependencies", OK, ", ".join(versions))


def check_ffmpeg():
    ff = mc.find_ffmpeg(sys.executable)
    if not ff:
        return ("ffmpeg", FAIL, "not found — python scripts/music_helper.py setup")
    try:
        out = subprocess.run([ff, "-version"], capture_output=True, text=True, timeout=15)
        first = (out.stdout or out.stderr).splitlines()[0] if out.returncode == 0 else "unknown"
    except Exception:
        first = "version probe failed"
    return ("ffmpeg", OK, first[:80])


def check_proxy():
    p = mc.detect_proxy()
    if p:
        return ("Proxy", OK, redact_proxy(p))
    return ("Proxy", WARN, "none detected — YouTube/SoundCloud will fail from CN")


def redact_proxy(url):
    """Hide credentials when a proxy URL embeds user:pass@."""
    return re.sub(r"//[^/@]+@", "//***@", url)


def _probe(url, proxy=None, timeout=5):
    handlers = []
    if proxy and proxy.startswith(("http://", "https://")):
        from urllib.parse import urlparse
        u = urlparse(proxy)
        bare = f"{u.scheme}://{u.hostname}:{u.port}"
        handlers.append(urllib.request.ProxyHandler({"http": bare, "https": bare}))
        if u.username:
            # Handle the 407 retry challenge (needed for CONNECT tunnels).
            mgr = urllib.request.HTTPPasswordMgrWithDefaultRealm()
            mgr.add_password(None, bare, u.username, u.password or "")
            handlers.append(urllib.request.ProxyBasicAuthHandler(mgr))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with opener.open(req, timeout=timeout) as r:
        return r.status


def check_kuwo():
    try:
        import kuwo_client
        results = kuwo_client.search("稻香", limit=1)
        status = OK if results else WARN
        return ("Kuwo", status, f"{len(results)} result(s)")
    except Exception as e:
        return ("Kuwo", FAIL, str(e)[:100])


def check_kugou():
    try:
        import kugou_client
        results = kugou_client.search("稻香", limit=1)
        status = OK if results else WARN
        return ("Kugou", status, f"{len(results)} result(s)")
    except Exception as e:
        return ("Kugou", FAIL, str(e)[:100])


def check_youtube(proxy):
    try:
        status_code = _probe("https://www.youtube.com/generate_204",
                             proxy if (proxy or "").startswith("http") else None, timeout=6)
        return ("YouTube", OK, f"reachable (HTTP {status_code})")
    except Exception as e:
        return ("YouTube", WARN, f"unreachable: {str(e)[:80]} (set/probe a proxy)")


def check_plex():
    if not PLEX_HOST or not PLEX_DIR:
        return ("Plex", WARN, "not configured (MELODYMINE_PLEX_HOST/DIR)")
    try:
        remote = (f"test -w {_q(PLEX_DIR)} && echo writable || echo not-writable")
        res = subprocess.run(
            ["ssh", "-i", str(Path(PLEX_KEY).expanduser()), "-p", str(PLEX_PORT),
             f"{PLEX_USER}@{PLEX_HOST}", remote],
            capture_output=True, text=True, timeout=20)
        if res.returncode != 0:
            return ("Plex", FAIL, (res.stderr or "ssh failed").strip()[:120])
        if "writable" in res.stdout:
            return ("Plex", OK, f"{PLEX_USER}@{PLEX_HOST}:{PLEX_DIR} writable")
        return ("Plex", FAIL, f"{PLEX_DIR} not writable by {PLEX_USER}")
    except Exception as e:
        return ("Plex", FAIL, str(e)[:120])


def _q(p):
    return "'" + str(p).replace("'", "'\\''") + "'"


def check_soulseek():
    if os.environ.get("SLSK_USERNAME") and os.environ.get("SLSK_PASSWORD"):
        return ("Soulseek", OK, "credentials present")
    return ("Soulseek", WARN, "SLSK_USERNAME/SLSK_PASSWORD unset — P2P fallback disabled")


def run_checks():
    rows = [check_python(), check_deps(), check_ffmpeg(), check_proxy()]
    rows += [check_kuwo(), check_kugou()]
    rows.append(check_youtube(rows[3][2] if rows[3][1] == OK else mc.detect_proxy()))
    rows += [check_plex(), check_soulseek()]
    return rows


def print_report(rows):
    width = max(len(r[0]) for r in rows)
    for label, status, detail in rows:
        print(f"  {label:<{width}}  {status:<4}  {detail}")


def main():
    mc.enable_utf8_stdio()
    print("MelodyMine doctor\n")
    rows = run_checks()
    print_report(rows)
    core_failures = [r for r in rows if r[0] in CORE_LABELS and r[1] == FAIL]
    print()
    if core_failures:
        print(f"RESULT: {len(core_failures)} core check(s) failed")
        sys.exit(1)
    print("RESULT: core checks passed")


if __name__ == "__main__":
    main()