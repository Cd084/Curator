import os
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["ADMIN_PASSWORD"] = "pw"
os.environ["PLEX_URL"] = ""

from curator import db, service  # noqa: E402,F401  (service registers the job handlers)
from curator.config import cfg  # noqa: E402
from curator.web import app  # noqa: E402

cfg.admin_password = "pw"
cfg.plex_url = ""
db.init()


def client():
    c = app.test_client()
    assert c.get("/").status_code == 302  # login required
    r = c.post("/login", data={"password": "pw"})
    assert r.status_code == 302
    return c


def test_pages_render():
    c = client()
    rid = db.run("INSERT INTO reviews(kind,drop_path,title,reason,data,created,updated) VALUES('music','/i/x','A - B','r',?,1,1)",
                 db.jdump({"paths": ["/i/x/1.mp3"], "current": {"artist": "A", "album": "B", "files": 1},
                           "candidates": [{"id": "abc", "album": "B", "artist": "A", "year": 2000, "country": "US",
                                           "label": "L", "media": "CD", "mediums": 1, "albumtype": "album",
                                           "catalognum": "", "disambig": "", "tracks": 10, "missing": 9,
                                           "unmatched": 0, "distance": 0.2, "score": 80, "url": "u",
                                           "mapping": [{"file": "1.mp3", "track": 1, "title": "T", "artist": "A"}],
                                           "missing_titles": [], "unmatched_files": []}]}))
    bid = db.run("INSERT INTO reviews(kind,drop_path,title,reason,data,created,updated) VALUES('book','/b/x','X - Y','r',?,1,1)",
                 db.jdump({"unit": {"path": "/b/x", "files": []}, "mode": "inbox",
                           "hints": {"folders": ["x"], "file_names": ["a.mp3"], "file_count": 1, "tags": {"album": "Y"},
                                     "minutes": 125},
                           "guess": {"title": "Y", "author": "X", "source": "llm"},
                           "candidates": [{"asin": "B0", "title": "Y", "subtitle": "", "authors": [{"name": "X"}],
                                           "narrators": ["N"], "runtime_min": 130, "series": [{"name": "S", "position": "1"}],
                                           "release": "2020-01-01", "cover": "", "summary": "s", "format": "unabridged",
                                           "score": 0.7, "length_ratio": 0.96}]}))
    db.run("INSERT INTO dupes(album,artist,key,data,created) VALUES('Al','Ar','k',?,1)",
           db.jdump({"album": "Al", "artist": "Ar", "title": "T",
                     "items": [{"id": 1, "path": "/m/a.flac", "quality": "FLAC", "length": 1}]}))
    db.run("INSERT INTO splits(album_id,album,artist,folders,created) VALUES('r','Al','Ar',?,1)", db.jdump(["/a", "/b"]))
    db.run("INSERT INTO quarantine(kind,original_path,quarantine_path,reason,meta,created) VALUES('music','/m/x','/q/x','dup','{}',1)")
    db.run("INSERT INTO jobs(kind,lane,title,params,status,created) VALUES('purge','music','Purge','{}','done',1)")
    for path in ["/", "/review", f"/review/{rid}", f"/review/{bid}", "/duplicates", "/quarantine", "/books",
                 "/jobs", "/jobs/1", "/settings", "/api/status", "/healthz"]:
        r = c.get(path)
        assert r.status_code == 200, (path, r.status_code)


def test_first_request_can_be_login():
    import importlib
    import curator.web as w
    w.app.secret_key = None
    w.init_app()
    c = w.app.test_client()
    assert c.post("/login", data={"password": "pw"}).status_code == 302


def test_bad_password():
    c = app.test_client()
    r = c.post("/login", data={"password": "nope"})
    assert b"Wrong password" in r.data


def test_book_search_and_manual_actions_queue_jobs():
    c = client()
    rid = db.run("INSERT INTO reviews(kind,drop_path,title,reason,data,created,updated) VALUES('book','/b/y','X - Y','r',?,1,1)",
                 db.jdump({"unit": {"path": "/b/y", "files": []}, "mode": "legacy",
                           "hints": {"folders": [], "file_names": [], "file_count": 1, "tags": {}, "minutes": 60},
                           "guess": {"title": "Y", "author": "X"}, "candidates": []}))
    c.post(f"/review/{rid}/book", data={"action": "search", "narrator": "Wil Wheaton", "publisher": "Audible Studios"})
    j = db.one("SELECT * FROM jobs WHERE kind='book_research' ORDER BY id DESC")
    p = db.jload(j["params"])
    assert p["narrator"] == "Wil Wheaton" and p["publisher"] == "Audible Studios" and p["review_id"] == rid
    # missing title -> error shown, no job
    c.post(f"/review/{rid}/book", data={"action": "manual", "title": "", "author": "X"})
    assert db.one("SELECT COUNT(*) n FROM jobs WHERE kind='book_one'")["n"] == 0
    assert "required" in db.jload(db.one("SELECT data FROM reviews WHERE id=?", rid)["data"])["manual_error"]
    assert c.get(f"/review/{rid}").status_code == 200
    c.post(f"/review/{rid}/book", data={"action": "manual", "title": "Y", "author": "Last, First", "narrator": "N"})
    j = db.one("SELECT * FROM jobs WHERE kind='book_one' ORDER BY id DESC")
    p = db.jload(j["params"])
    assert p["manual"]["title"] == "Y" and p["mode"] == "legacy"


def test_clicked_jobs_jump_the_queue():
    from curator import jobs
    db.run("DELETE FROM jobs")
    for i in range(3):
        jobs.submit("book_one", f"bg {i}", {"bg": i})
    mine = jobs.submit("book_one", "from review", {"review_id": 1}, priority=jobs.PRIORITY_USER)
    assert jobs._claim("books")["id"] == mine
    assert jobs.HANDLERS["book_research"][0] == "quick"


def test_starting_point_data_round_trips():
    import html as h
    import json
    import re
    c = client()
    cand = {"asin": "B0036IPPB2", "title": "Dirk Gently's \"Holistic\" Detective Agency", "subtitle": "",
            "authors": [{"name": "Adams, Douglas"}], "narrators": ["Douglas Adams", "X - introduction"],
            "runtime_min": 181, "series": [{"name": "Dirk Gently (abridged)", "position": "1"}],
            "release": "2010-05-06", "cover": "https://m.media-amazon.com/images/I/x._SL500_.jpg",
            "summary": "It's <b>odd</b> & quirky", "publisher": "BBC", "format": "abridged", "score": 0.76,
            "length_ratio": 0.45}
    rid = db.run("INSERT INTO reviews(kind,drop_path,title,reason,data,created,updated) VALUES('book','/b/z','t','r',?,1,1)",
                 db.jdump({"unit": {"path": "/b/z", "files": []}, "mode": "legacy",
                           "hints": {"folders": [], "file_names": [], "file_count": 8, "tags": {}, "minutes": 399},
                           "guess": {"title": "Dirk Gently's Holistic Detective Agency", "author": "Douglas Adams"},
                           "candidates": [cand]}))
    page = c.get(f"/review/{rid}").get_data(as_text=True)
    raw = re.search(r'data-seed="([^"]*)"', page).group(1)
    seed = json.loads(h.unescape(raw))
    assert seed["title"] == cand["title"] and seed["author"] == "Douglas Adams"
    assert seed["narrator"] == "Douglas Adams" and seed["series"] == "Dirk Gently (abridged)"
    assert seed["year"] == "2010" and seed["asin"] == "B0036IPPB2" and seed["summary"] == cand["summary"]
    assert 'id="manual-form"' in page


def test_current_tags():
    import wave
    d = tempfile.mkdtemp()
    wav = os.path.join(d, "01 Song.wav")
    with wave.open(wav, "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(b"\0\0" * 8000)
    rid = db.run("INSERT INTO reviews(kind,drop_path,title,reason,data,created,updated) VALUES('music',?,'A - B','r',?,1,1)",
                 d, db.jdump({"paths": [wav, os.path.join(d, "gone.mp3")], "current": {"files": 2}, "candidates": []}))
    c = client()
    page = c.get(f"/review/{rid}").get_data(as_text=True)
    assert "Show current tags" in page and f"/review/{rid}/tags" in page
    html = c.get(f"/review/{rid}/tags").get_data(as_text=True)
    assert "01 Song.wav" in html and "0:01" in html and "no longer in the inbox" in html


def test_books_genres_button_queues_job():
    c = client()
    assert c.post("/books/genres").status_code == 302
    assert db.one("SELECT 1 FROM jobs WHERE kind='books_genres' AND status='queued'")
    assert b"/books/genres" in c.get("/books").data


def test_version_shown_and_served():
    from curator import __version__
    c = client()
    assert f"v{__version__} (dev)".encode() in c.get("/books").data
    assert b'id="about"' in c.get("/settings").data
    assert c.get("/api/version").get_json()["version"] == __version__


def test_books_recheck_requeues_only_wrong_lengths(monkeypatch, tmp_path):
    from curator import jobs
    from curator.books import probe
    f = tmp_path / "1.mp3"
    f.write_bytes(b"x")
    ids = {}
    for name, minutes in (("wrong", 20), ("right", 440)):
        ids[name] = db.run("INSERT INTO reviews(kind,drop_path,title,reason,data,created,updated) "
                           "VALUES('book','/legacy',?,'r',?,1,1)", name,
                           db.jdump({"unit": {"path": f"/legacy/{name}", "files": [str(f)]}, "mode": "legacy",
                                     "hints": {"minutes": minutes}, "guess": {}, "candidates": []}))
    monkeypatch.setattr(probe, "file_info", lambda p: probe.FileInfo(p, duration=440 * 60))
    ctx = SimpleNamespace(progress=lambda *a, **k: None)
    before = db.one("SELECT COUNT(*) n FROM jobs WHERE kind='book_one'")["n"]
    assert jobs.HANDLERS["books_recheck"][1](ctx, {})["requeued"] == 1
    j = db.q("SELECT params FROM jobs WHERE kind='book_one'")[before:]
    assert len(j) == 1 and db.jload(j[0]["params"])["review_id"] == ids["wrong"]


def test_book_review_offers_and_performs_split(monkeypatch, tmp_path):
    from curator.books import probe
    files = [str(tmp_path / "07. Hunters of Dune.m4b"), str(tmp_path / "08. Sandworms of Dune.m4b")]
    for f in files:
        open(f, "wb").close()
    rid = db.run("INSERT INTO reviews(kind,drop_path,title,reason,data,created,updated) VALUES('book','/legacy','F - H','r',?,1,1)",
                 db.jdump({"unit": {"path": str(tmp_path), "files": files}, "mode": "legacy",
                           "hints": {"folders": [], "file_names": [], "file_count": 2, "tags": {}, "minutes": 2400},
                           "guess": {"title": "Hunters of Dune", "author": "Frank Herbert"}, "candidates": []}))
    monkeypatch.setattr(probe, "_tag", lambda p, k: "")
    c = client()
    page = c.get(f"/review/{rid}").data
    assert b"This looks like 2 books" in page and b"Sandworms of Dune" in page
    before = db.one("SELECT COUNT(*) n FROM jobs WHERE kind='book_one'")["n"]
    c.post(f"/review/{rid}/book", data={"action": "split", "how": "detected"})
    units = [db.jload(j["params"])["unit"] for j in db.q("SELECT params FROM jobs WHERE kind='book_one'")[before:]]
    assert [u["files"] for u in units] == [[files[0]], [files[1]]]
    assert db.one("SELECT status FROM reviews WHERE id=?", rid)["status"] == "resolved"
    assert db.one("SELECT status FROM drops WHERE path=?", str(tmp_path))["status"] == "done"


def test_book_worker_pool_resizes_live(monkeypatch):
    import time as _t
    from curator import jobs
    monkeypatch.setattr(jobs, "_claim", lambda lane: None)  # don't run real jobs from the test db
    c = client()
    r = c.post("/settings", data={"action": "book_workers", "book_workers": "4"})
    assert b"Audiobook workers: 4" in r.data
    assert jobs.book_workers() == 4 and len(jobs._book_threads) == 4 and db.get("book_workers") == 4
    c.post("/settings", data={"action": "book_workers", "book_workers": "1"})
    deadline = _t.time() + 8
    while len(jobs._book_threads) > 1 and _t.time() < deadline:
        _t.sleep(0.2)
    assert len(jobs._book_threads) == 1 and all(t.is_alive() for t in jobs._book_threads.values())
    assert jobs.set_book_workers(99) == jobs.MAX_BOOK_WORKERS
    jobs.set_book_workers(1)
    assert b'id="workers"' in c.get("/settings").data


def test_book_drop_folder_leaves_inbox_when_done_or_dismissed(monkeypatch, tmp_path):
    from curator.books import pipeline
    monkeypatch.setattr(cfg, "books_inbox", str(tmp_path / "inbox"))
    monkeypatch.setattr(cfg, "books_quarantine", str(tmp_path / "q"))
    drop = tmp_path / "inbox" / "Series"
    for book in ("A", "B", "C"):
        (drop / book).mkdir(parents=True)
        (drop / book / "01.mp3").write_bytes(b"x")
    (drop / "cover.jpg").write_bytes(b"x")
    d = str(drop)
    db.run("INSERT INTO drops(path,kind,sig,status,updated) VALUES(?,?,?,?,?)", d, "book", "s", "queued", 1)
    # A: built (its folder already moved); B: waiting for review; C: a split job still queued
    import shutil
    shutil.rmtree(drop / "A")
    rid = db.run("INSERT INTO reviews(kind,drop_path,title,reason,data,created,updated) VALUES('book',?,'X - B','r',?,1,1)",
                 d, db.jdump({"unit": {"path": str(drop / "B"), "files": [str(drop / "B" / "01.mp3")]}, "mode": "inbox"}))
    jid = db.run("INSERT INTO jobs(kind,lane,title,params,status,created) VALUES('book_one','books','C',?,'queued',1)",
                 db.jdump({"unit": {"path": str(drop / "C"), "files": [str(drop / "C" / "01.mp3")]},
                           "mode": "inbox", "drop": d}))
    pipeline.finish_drop(d)
    assert db.one("SELECT status FROM drops WHERE path=?", d)["status"] == "queued"  # C's job will finish it
    db.run("UPDATE jobs SET status='done' WHERE id=?", jid)
    pipeline.finish_drop(d)
    assert db.one("SELECT status FROM drops WHERE path=?", d)["status"] == "review" and drop.exists()
    # dismissing B moves it to quarantine; C failed earlier, so the folder stays for Retry
    pipeline.mark_failed(d, str(drop / "C"))
    client().post(f"/review/{rid}/book", data={"action": "dismiss"})
    assert not (drop / "B").exists()
    assert db.one("SELECT status, note FROM drops WHERE path=?", d)["status"] == "stuck"
    # Retry / a clean re-run: nothing failed now, so everything left goes to quarantine
    pipeline.clear_failed(d)
    shutil.rmtree(drop / "C")
    pipeline.finish_drop(d)
    assert db.one("SELECT status FROM drops WHERE path=?", d)["status"] == "done"
    assert not drop.exists() and os.listdir(tmp_path / "inbox") == []
    held = [r["original_path"] for r in db.q("SELECT original_path FROM quarantine WHERE original_path LIKE ?", d + "%")]
    assert str(drop / "B") in held and d in held
