// MelodyMine — Spotify playlist export snippet.
//
// Usage:
//   1. Open the playlist page in a logged-out/in browser tab:
//      https://open.spotify.com/playlist/<id>
//   2. Open DevTools → Console, paste this whole file, press Enter.
//   3. The console prints the JSON and copies it to the clipboard:
//      {"name": "...", "tracks": [{"artist": "...", "title": "...", "duration": 211}, ...]}
//   4. Save it as playlist.json and run:
//      python scripts/spotify_batch_dl.py playlist.json
//
// Notes (verified 2026-11):
// - The page initially renders ~30 rows; this snippet scrolls until the row
//   count stabilises, so the full list loads.
// - The embed page (open.spotify.com/embed/playlist/...) caps track data at
//   100 entries — this DOM scrape has no such limit.
// - Rows below the "推荐 / Recommended" heading are NOT playlist members and
//   are excluded.
// - duration (seconds) is included when the row exposes a mm:ss time, which
//   feeds the batch downloader's wrong-length guard.

(async () => {
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const rowFor = (a) =>
    a.closest('[data-testid="tracklist-row"]') || a.parentElement?.parentElement;

  // 1. Scroll to the bottom until the track-link count stops growing.
  let prev = 0;
  let stable = 0;
  for (let i = 0; i < 100 && stable < 6; i++) {
    window.scrollTo(0, document.body.scrollHeight);
    await sleep(300);
    const n = document.querySelectorAll('a[href*="/track/"]').length;
    if (n === prev) stable += 1;
    else { stable = 0; prev = n; }
  }

  // 2. Locate the "Recommended" section boundary (if any).
  let cutoff = Infinity;
  document.querySelectorAll('h2,h3').forEach((h) => {
    const t = (h.innerText || '').trim();
    if (t === '推荐' || /^recommended/i.test(t)) {
      const top = h.getBoundingClientRect().top + window.scrollY;
      if (top < cutoff) cutoff = top;
    }
  });

  // 3. Collect rows above the cutoff, de-duplicated by track href.
  const seen = new Set();
  const tracks = [];
  document.querySelectorAll('a[href*="/track/"]').forEach((a) => {
    const row = rowFor(a);
    if (!row) return;
    const top = row.getBoundingClientRect().top + window.scrollY;
    if (top >= cutoff) return;
    const href = a.getAttribute('href');
    if (!href || seen.has(href)) return;
    seen.add(href);

    const lines = (row.innerText || '')
      .split('\n').map((s) => s.trim()).filter(Boolean);
    const title = lines[0] || '';
    const artist = lines[1] || '';
    const time = [...lines].reverse().find((s) => /^\d{1,2}:\d{2}$/.test(s));
    let duration;
    if (time) {
      const [m, s] = time.split(':').map(Number);
      duration = m * 60 + s;
    }
    const entry = { artist, title };
    if (duration) entry.duration = duration;
    tracks.push(entry);
  });

  const nameEl = document.querySelector('h1');
  const data = { name: (nameEl ? nameEl.innerText.trim() : 'Playlist'), tracks };
  const json = JSON.stringify(data, null, 2);
  console.log(json);
  try {
    await navigator.clipboard.writeText(json);
    console.log('%cJSON copied to clipboard (' + tracks.length + ' tracks)', 'color:#1db954;font-weight:bold');
  } catch (e) {
    console.log('Clipboard unavailable — copy the JSON above manually.');
  }
})();