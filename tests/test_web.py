import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["ADMIN_PASSWORD"] = "pw"
os.environ["PLEX_URL"] = ""

from curator import db  # noqa: E402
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


def test_bad_password():
    c = app.test_client()
    r = c.post("/login", data={"password": "nope"})
    assert b"Wrong password" in r.data
