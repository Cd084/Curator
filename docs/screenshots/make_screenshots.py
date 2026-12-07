"""Regenerate the README screenshots from made-up data.

    python docs/screenshots/make_screenshots.py

Starts Curator on a throwaway database (no workers, no Plex, no real
library), fills it with fictional books, artists and jobs, and captures
pages with headless Chrome/Edge. Set CHROME=path if it isn't found.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, ROOT)
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="curator-shots-")
os.environ["ADMIN_PASSWORD"] = ""
os.environ["PLEX_URL"] = ""
os.environ["CURATOR_COMMIT"] = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"],
                                              capture_output=True, text=True).stdout.strip()
for k, v in {"MUSIC_LIBRARY": "/music", "MUSIC_INBOX": "/inbox/music", "BOOKS_LIBRARY": "/audiobooks",
             "BOOKS_INBOX": "/inbox/audiobooks", "BOOKS_LEGACY": "/old/AudioBooks"}.items():
    os.environ[k] = v

from curator import db, web  # noqa: E402

PORT = 18585
NOW = time.time()
MIN = 60
HOUR = 3600


def cover(title: str, author: str, hue: int) -> str:
    """A plain generated cover (no real artwork)."""
    svg = (f"<svg xmlns='http://www.w3.org/2000/svg' width='300' height='300'>"
           f"<defs><linearGradient id='g' x1='0' y1='0' x2='0' y2='1'>"
           f"<stop offset='0' stop-color='hsl({hue},45%,38%)'/><stop offset='1' stop-color='hsl({hue + 30},50%,18%)'/>"
           f"</linearGradient></defs><rect width='300' height='300' fill='url(#g)'/>"
           f"<text x='150' y='130' font-family='Georgia,serif' font-size='30' fill='white' text-anchor='middle'>{title}</text>"
           f"<text x='150' y='250' font-family='Helvetica,Arial' font-size='18' fill='#f2e6d8' text-anchor='middle'"
           f" letter-spacing='3'>{author.upper()}</text></svg>")
    import urllib.parse
    return "data:image/svg+xml," + urllib.parse.quote(svg)


def seed() -> int:
    db.init()
    j = lambda kind, lane, title, status, **kw: db.run(  # noqa: E731
        "INSERT INTO jobs(kind,lane,title,params,status,progress,message,result,created,started,finished,beat,priority) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", kind, lane, title, "{}", status, kw.get("progress", 0),
        kw.get("message", ""), kw.get("result"), NOW - kw.get("ago", 0) - 5, kw.get("started"),
        kw.get("finished"), NOW - 2 if status == "running" else None, 0)

    # jobs: two running, a queue, some history
    j("book_one", "books", "Migrate Marlowe, Ada/The Lantern Road", "running", progress=0.62, started=NOW - 9 * MIN,
      message="Encoding to AAC 64 kb/s: 4 h 12 min of 6 h 48 min")
    j("music_drop", "music", "Import /inbox/music/Harbor Lights - Tidewater (2019)", "running", progress=0.35,
      started=NOW - 2 * MIN, message="Fingerprinting track 4 of 11")
    for t in ("Migrate Okafor, Bea/Salt and Signal", "Migrate Lindqvist, Tove/The Winter Ledger",
              "Migrate Ashdown, Rory/Glass Orchard (Glass Orchard 1)"):
        j("book_one", "books", t, "queued")
    finished = [
        ("Migrate Marlowe, Ada/Brass Meridian", "done", '{"path": "/audiobooks/Ada Marlowe/Brass Meridian/Brass Meridian.m4b", "chapters": 38}', 14),
        ("Plex metadata for new audiobooks", "done", '{"pending": 6, "updated": 6}', 22),
        ("Genres for every audiobook in the library", "done", '{"files": 412, "updated": 397, "unchanged": 9, "no_asin": 6}', 40),
        ("Import /inbox/music/Velvet Static - Night Shift EP", "done", '{"imported": 5}', 55),
        ("Migrate Pell, Simon/Untitled Tapes", "failed", '"no playable audio files"', 70),
        ("Scan library for duplicates", "done", '{"tracks": 48213, "groups": 214}', 180),
    ]
    for t, st, res, ago in finished:
        took = {14: 431, 22: 38, 40: 1290, 55: 214, 70: 3, 180: 2475}[ago]
        j("book_one", "books", t, st, result=res, started=NOW - ago * MIN - took, finished=NOW - ago * MIN, ago=ago * MIN)

    # built audiobooks
    books = [
        ("Ada Marlowe", "Brass Meridian", "Kit Delacroix", "The Meridian Cycle", ["Science Fiction & Fantasy"], 41000),
        ("Ada Marlowe", "The Lantern Road", "Kit Delacroix", "The Meridian Cycle", ["Science Fiction & Fantasy"], 24500),
        ("Bea Okafor", "A Quiet Arithmetic", "Nia Brandt", "", ["Literature & Fiction"], 31000),
        ("Hollis Grey", "The Cartographer's Daughter", "Owen Faraday", "", ["Mystery, Thriller & Suspense"], 38800),
        ("Hollis Grey", "Low Tide at Kestrel Point", "Owen Faraday", "Kestrel Point", ["Mystery, Thriller & Suspense"], 35100),
        ("Rory Ashdown", "Glass Orchard", "Mae Sutton", "Glass Orchard", ["Science Fiction & Fantasy", "Teen & Young Adult"], 46300),
        ("Tove Lindqvist", "Northern Weather", "Elin Hart", "", ["History"], 52200),
        ("Tove Lindqvist", "Small Fires", "Elin Hart", "", ["Biographies & Memoirs"], 27900),
    ]
    for i, (a, t, n, s, g, dur) in enumerate(books):
        db.run("INSERT INTO books(asin,title,author,narrator,series,path,bitrate,duration,plex_done,genres,created) "
               "VALUES(?,?,?,?,?,?,?,?,?,?,?)", f"B0FAKE{i:04d}", t, a, n, s, f"/audiobooks/{a}/{t}/{t}.m4b",
               64000 if i % 3 else 128000, dur, 0 if i == 1 else 1, db.jdump(g), NOW - i * HOUR)

    # reviews: one detailed audiobook review plus a list
    cands = [
        dict(asin="B0FAKE1001", title="The Winter Ledger", subtitle="A Novel", authors=[{"name": "Tove Lindqvist"}],
             narrators=["Elin Hart"], runtime_min=611, release="2021-03-02", format="unabridged",
             series=[{"name": "The Ledger Books", "position": "1"}], score=0.74, length_ratio=0.88,
             cover=cover("The Winter Ledger", "Tove Lindqvist", 205),
             summary="In a harbour town where the ice comes early, a bookkeeper finds an account that should not exist."),
        dict(asin="B0FAKE1002", title="The Winter Ledger", subtitle="(Dramatised)", authors=[{"name": "Tove Lindqvist"}],
             narrators=["Full Cast"], runtime_min=284, release="2022-11-15", format="dramatised", series=[],
             score=0.52, length_ratio=0.41, cover=cover("The Winter Ledger", "Full Cast Drama", 340), summary=""),
        dict(asin="B0FAKE1003", title="Summer Accounts", subtitle="", authors=[{"name": "Tove Lindqvist"}],
             narrators=["Elin Hart"], runtime_min=702, release="2023-06-20", format="unabridged",
             series=[{"name": "The Ledger Books", "position": "2"}], score=0.31, length_ratio=0.77,
             cover=cover("Summer Accounts", "Tove Lindqvist", 35), summary=""),
    ]
    data = {"unit": {"path": "/old/AudioBooks/Lindqvist, Tove/Winter Ledger (2021) - read by E Hart", "files": []},
            "mode": "legacy",
            "hints": {"folders": ["Lindqvist, Tove", "Winter Ledger (2021) - read by E Hart"],
                      "file_names": [f"Winter Ledger - Part {n:02d}.mp3" for n in range(1, 4)] + ["… 9 more"],
                      "file_count": 12, "minutes": 538,
                      "tags": {"album": "Winter Ledger", "artist": "Tove Lindqvist", "genre": "Audio Book", "date": "2021"}},
            "guess": {"title": "The Winter Ledger", "author": "Tove Lindqvist", "narrator": "Elin Hart",
                      "source": "local AI"},
            "candidates": cands}
    rid = db.run("INSERT INTO reviews(kind,drop_path,title,reason,data,created,updated) VALUES('book',?,?,?,?,?,?)",
                 "/old/AudioBooks", "Tove Lindqvist - The Winter Ledger",
                 "Best Audible match is only 74% likely", db.jdump(data), NOW - 3 * HOUR, NOW - 3 * HOUR)
    more = [("book", "Simon Pell - Untitled Tapes", "Nothing found on Audible", 26),
            ("music", "Harbor Lights - Tidewater", "Best MusicBrainz match is 81% (track count differs: 11 vs 12)", 5),
            ("music", "Various Artists - Late Night Radio Vol. 2", "Mixed artists, no album match", 30),
            ("book", "Rory Ashdown - Glass Orchard 2", "Author on Audible doesn't match the files", 50),
            ("music", "Velvet Static - B-Sides", "Best MusicBrainz match is only 62% likely", 75)]
    for kind, title, reason, ago in more:
        db.run("INSERT INTO reviews(kind,drop_path,title,reason,data,created,updated) VALUES(?,?,?,?,?,?,?)",
               kind, "/inbox", title, reason, db.jdump({"unit": {"path": "/inbox", "files": []}, "mode": "inbox",
                                                         "hints": {}, "guess": {}, "candidates": []}),
               NOW - ago * HOUR, NOW - ago * HOUR)

    # duplicates
    dupes = [
        ("Harbor Lights", "Tidewater", "Salt in the Wires", [("FLAC 24/96", "Harbor Lights/Tidewater/03 Harbor Lights - Salt in the Wires.flac"),
                                                             ("MP3 320", "Harbor Lights/Tidewater/03 Harbor Lights - Salt in the Wires (1).mp3")]),
        ("Harbor Lights", "Tidewater", "Breakwater", [("FLAC 16/44", "Harbor Lights/Tidewater/05 Harbor Lights - Breakwater.flac"),
                                                      ("MP3 V0", "Harbor Lights/Tidewater/05 Breakwater.mp3")]),
        ("June Ferro", "Paper Satellites", "Orbit, Slowly", [("FLAC 16/44", "June Ferro/Paper Satellites/01 June Ferro - Orbit, Slowly.flac"),
                                                             ("AAC 256", "June Ferro/Paper Satellites/01 June Ferro - Orbit, Slowly.m4a"),
                                                             ("MP3 128 (truncated 2:10 of 4:02)", "June Ferro/Paper Satellites/Orbit Slowly.mp3")]),
        ("The Lowland Choir", "Field Recordings", "Morning Hymn", [("MP3 320", "The Lowland Choir/Field Recordings/02 The Lowland Choir - Morning Hymn.mp3"),
                                                                    ("MP3 192", "The Lowland Choir/Field Recordings/02 The Lowland Choir - Morning Hymn (1).mp3")]),
    ]
    for artist, album, title, items in dupes:
        db.run("INSERT INTO dupes(album,artist,key,data,created) VALUES(?,?,?,?,?)", album, artist, title,
               db.jdump({"title": title, "artist": artist, "album": album,
                         "items": [{"quality": q, "path": "/music/" + p} for q, p in items]}), NOW)
    db.put("scan_summary", {"at": NOW - 3 * HOUR, "tracks": 48213, "groups": 214, "extra": 231, "splits": 3,
                            "untagged": 1870})
    db.put("library_synced", {"files": 48213})

    # quarantine + events
    for i in range(37):
        db.run("INSERT INTO quarantine(kind,original_path,quarantine_path,reason,created,status) VALUES(?,?,?,?,?,?)",
               "music", f"/music/x{i}.mp3", f"/quarantine/x{i}.mp3", "duplicate", NOW - i * HOUR, "held")
    events = [("books", "Added Ada Marlowe - Brass Meridian", "info", 14), ("books", "Genres: 397 updated, 9 already right, 6 without ASIN, 0 with no Audible genres", "info", 40),
              ("music", "Imported Velvet Static - Night Shift EP (5 tracks, ReplayGain, lyrics)", "info", 55),
              ("books", "Untitled Tapes: no playable audio files", "error", 70),
              ("music", "Quarantined 12 duplicate copies (kept the better one each time)", "info", 95),
              ("books", "Skipped duplicate: Hollis Grey - Low Tide at Kestrel Point", "info", 130),
              ("music", "Artist photos & bios: 18 artists updated in Plex", "info", 150)]
    for area, msg, lvl, ago in reversed(events):
        db.run("INSERT INTO events(ts,level,area,message) VALUES(?,?,?,?)", NOW - ago * MIN, lvl, area, msg)
    for i in range(312):
        db.run("INSERT INTO drops(path,kind,sig,status,note,updated) VALUES(?,?,?,?,?,?)",
               f"/old/AudioBooks/book{i}", "legacy", "", "done", "", NOW)
    db.run("INSERT INTO drops(path,kind,sig,status,note,updated) VALUES(?,?,?,?,?,?)",
           "/inbox/audiobooks/Untitled Tapes", "book", "", "stuck", "3 file(s) left over", NOW - 70 * MIN)
    return rid


def serve() -> None:
    from waitress import serve as w
    web._disk = lambda p: {"free": 1.9e12 if "music" in p else 3.4e12, "total": 8e12, "pct": 76 if "music" in p else 58}
    web.init_app()
    w(web.app, host="127.0.0.1", port=PORT, threads=4, _quiet=True)


def chrome() -> str:
    for p in (os.environ.get("CHROME", ""), r"C:\Program Files\Google\Chrome\Application\chrome.exe",
              r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              shutil.which("google-chrome") or "", shutil.which("chromium") or "", shutil.which("chromium-browser") or ""):
        if p and os.path.exists(p):
            return p
    sys.exit("No Chrome/Edge found; set CHROME=/path/to/chrome")


def shoot(browser: str, path: str, out: str, height: int) -> None:
    prof = tempfile.mkdtemp(prefix="curator-chrome-")
    subprocess.run([browser, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--force-device-scale-factor=1",
                    f"--user-data-dir={prof}", "--virtual-time-budget=3000", f"--window-size=1280,{height}",
                    f"--screenshot={os.path.join(HERE, out)}", f"http://127.0.0.1:{PORT}{path}"],
                   check=True, capture_output=True, timeout=120)
    shutil.rmtree(prof, ignore_errors=True)
    print("wrote", out)


def main() -> None:
    rid = seed()
    threading.Thread(target=serve, daemon=True).start()
    time.sleep(1.5)
    b = chrome()
    shoot(b, "/", "dashboard.png", 1180)
    shoot(b, f"/review/{rid}", "review-audiobook.png", 1060)
    shoot(b, "/books", "audiobooks.png", 760)
    shoot(b, "/duplicates", "duplicates.png", 820)


if __name__ == "__main__":
    main()
