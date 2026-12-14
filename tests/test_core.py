import os
import sys
import tempfile
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp())

from curator import quality  # noqa: E402
from curator.books import build, identify  # noqa: E402
from curator.music import dedupe  # noqa: E402


def item(path, fmt="MP3", bitrate=320000, bitdepth=0, samplerate=44100, length=200.0, **kw):
    d = dict(path=os.fsencode(path), format=fmt, bitrate=bitrate, bitdepth=bitdepth, samplerate=samplerate,
             length=length, title="Song", artist="A", albumartist="A", album="Al", disc=1, track=5,
             mb_albumid="", mb_trackid="", mb_releasetrackid="", id=len(path))
    d.update(kw)
    return SimpleNamespace(**d)


def test_lossless_beats_lossy_and_hires_beats_cd():
    qs = [quality.from_item(item("a.mp3")),
          quality.from_item(item("b.flac", "FLAC", 900000, 16, 44100)),
          quality.from_item(item("c.flac", "FLAC", 2500000, 24, 96000))]
    assert quality.rank(qs)[0] == 2
    assert quality.rank(qs[:2])[0] == 1


def test_truncated_copy_loses_even_if_better_format():
    qs = [quality.from_item(item("a.mp3", length=200)), quality.from_item(item("b.flac", "FLAC", 900000, 16, length=120))]
    assert quality.rank(qs)[0] == 0


def test_clean_name_wins_tie():
    qs = [quality.from_item(item("x/05 Song (1).mp3")), quality.from_item(item("x/05 Song.mp3"))]
    assert quality.rank(qs)[0] == 1
    assert quality.clean_name("x/05 Song (2).mp3") == os.path.join("x", "05 Song.mp3")
    assert quality.clean_name("x/05 Song.1.flac") == os.path.join("x", "05 Song.flac")


def test_groups_same_track_mixed_tagging():
    tagged = item("al/08 S.flac", "FLAC", 900000, 16, mb_albumid="rel", mb_trackid="rec", mb_releasetrackid="rt")
    copy = item("al/08 S (1).flac", "FLAC", 900000, 16, mb_albumid="rel", mb_trackid="rec", mb_releasetrackid="rt")
    untagged_mp3 = item("al/08 S.mp3")
    other_track = item("al/09 T.mp3", title="Other", track=9)
    groups = dedupe.find_groups([tagged, copy, untagged_mp3, other_track])
    assert len(groups) == 1
    assert groups[0][0] is tagged and len(groups[0]) == 3


def test_different_releases_are_not_duplicates():
    a = item("a/01 S.mp3", mb_albumid="rel1", mb_trackid="rec")
    b = item("b/01 S.mp3", mb_albumid="rel2", mb_trackid="rec")  # same recording, other album
    assert dedupe.find_groups([a, b]) == []


def test_different_lengths_not_grouped_without_ids():
    a = item("a/01 S.mp3", length=200)
    b = item("a/01 S (1).mp3", length=260)  # e.g. extended mix with the same tags
    assert dedupe.find_groups([a, b]) == []


def test_unicode_dashes_normalise():
    assert dedupe.norm("Voulez‐Vous") == dedupe.norm("Voulez-vous")
    assert dedupe.norm("#1’s") == dedupe.norm("#1's")


def test_title_similarity_rejects_contained_one_word():
    assert identify.title_sim("METAtropolis", "Utere Nihil Non Extra Quiritationem Suis") < 0.5
    assert identify.title_sim("Dune", "Dune") == 1.0
    assert identify.clean_title("Harry Potter and the Goblet of Fire (Narrated by Stephen Fry)", "", "x") == \
        "Harry Potter and the Goblet of Fire"
    assert identify.clean_title("Dark Tower II", "The Drawing of the Three", "The Drawing of the Three") == \
        "The Drawing of the Three"


def test_author_mismatch_blocks_auto():
    cands = [{"title": "Rage", "authors": [{"name": "Steven F. Freeman"}], "score": 0.83, "title_sim": 1.0,
              "author_sim": 0.6, "length_ratio": 0.88}]
    best, why = identify.decide(cands, 0.8, "Stephen King")
    assert best is None and "Author" in why


def test_flip_name():
    assert identify.flip_name("Herbert, Frank") == "Frank Herbert"
    assert identify.flip_name("Jean M. Auel") == "Jean M. Auel"


def test_chapters_prefer_audible_over_numbered():
    fi = SimpleNamespace(duration=3600.0, chapters=[(0, "001"), (1800, "002")], tags={})
    aud = {"runtime": 3610.0, "chapters": [{"start": 0, "title": "Opening Credits"}, {"start": 60, "title": "Chapter 1"}]}
    ch = build.choose_chapters([fi], aud)
    assert [t for _, t in ch] == ["Opening Credits", "Chapter 1"]
    named = SimpleNamespace(duration=3600.0, chapters=[(0, "Prologue"), (1800, "The Storm")], tags={})
    assert [t for _, t in build.choose_chapters([named], aud)] == ["Prologue", "The Storm"]


def test_encode_plan():
    mp3 = SimpleNamespace(duration=100.0, bitrate=64000, channels=1, codec="mp3", sample_rate=22050)
    plan = build.encode_plan([mp3, mp3])
    assert plan == {"copy": False, "kbps": 64, "mono": True, "src_kbps": 64}
    aac = SimpleNamespace(duration=100.0, bitrate=125000, channels=2, codec="aac", sample_rate=44100)
    assert build.encode_plan([aac])["copy"] is True


def _rel(title, date, primary="Album", secondary=(), status="Official", country="US"):
    return {"id": title + date, "title": title, "date": date, "status": status, "country": country,
            "release_group": {"primary_type": primary, "secondary_types": list(secondary)}}


def test_track_release_choice():
    from curator.music import tracks
    rels = [_rel("Now 12", "1985-01-01", secondary=["Compilation"]),
            _rel("Hunting High and Low", "1985-06-01"),
            _rel("Take On Me", "1984-10-01", primary="Single"),
            _rel("Live in Rio", "1983-01-01", secondary=["Live"]),
            _rel("Hunting High and Low (Deluxe Edition)", "2010-07-01")]
    pick = lambda hint: min(rels, key=lambda r: tracks._rank(r, hint))["title"]
    assert pick("") == "Hunting High and Low"            # earliest studio album, not single/live/compilation
    assert pick("Hunting High and Low (Deluxe Edition)") == "Hunting High and Low"  # same title once normalised
    assert pick("Now 12") == "Hunting High and Low"      # a compilation in the tags doesn't pull it to VA
    assert pick("Take On Me") == "Take On Me"            # the single the tags name


def test_loose_groups():
    from curator.music import tracks
    assert tracks.group_is_loose(1, 90)
    assert tracks.group_is_loose(12, None) and tracks.group_is_loose(12, 60)
    assert not tracks.group_is_loose(12, 86)


def _tiny_m4b(path):
    """Smallest MP4 mutagen will tag: ftyp + moov(mvhd)."""
    import struct

    def box(kind, payload):
        return struct.pack(">I", 8 + len(payload)) + kind + payload
    mvhd = bytes(4) + struct.pack(">IIII", 0, 0, 1000, 0) + bytes(80)
    with open(path, "wb") as f:
        f.write(box(b"ftyp", b"M4B " + bytes(4) + b"M4B isom") + box(b"moov", box(b"mvhd", mvhd)))


def test_genre_list_keeps_audiobook_first_and_dedupes():
    assert build.genre_list(None) == ["Audiobook"]
    assert build.genre_list(["Science Fiction & Fantasy", "audiobook", " ", "Science Fiction & Fantasy"]) == \
        ["Audiobook", "Science Fiction & Fantasy"]


def test_set_genres_only_writes_when_different():
    from mutagen.mp4 import MP4
    p = os.path.join(tempfile.mkdtemp(), "b.m4b")
    _tiny_m4b(p)
    build.tag(p, {"title": "T", "author": "A", "asin": "B0TESTTEST", "genres": ["Mystery"]})
    assert MP4(p).tags["©gen"] == ["Audiobook", "Mystery"]
    assert build.read_asin(p) == "B0TESTTEST"
    assert build.set_genres(p, ["Mystery"]) is False
    assert build.set_genres(p, ["History"]) is True
    assert MP4(p).tags["©gen"] == ["Audiobook", "History"]


def test_update_genres_scans_whole_library(monkeypatch):
    from mutagen.mp4 import MP4
    from curator import db
    from curator.books import audible, pipeline
    from curator.config import cfg
    db.init()
    lib = tempfile.mkdtemp()
    monkeypatch.setattr(cfg, "books_library", lib)
    monkeypatch.setattr(cfg, "plex_url", "")
    paths = {}
    for name, asin in (("known", "B0KNOWN000"), ("loose", "B0LOOSE000"), ("manual", "")):
        os.makedirs(os.path.join(lib, "Author", name))
        paths[name] = os.path.join(lib, "Author", name, f"{name}.m4b")
        _tiny_m4b(paths[name])
        build.tag(paths[name], {"title": name, "author": "Author", "asin": asin})
    rid = db.run("INSERT INTO books(asin,title,author,path,plex_done,created) VALUES(?,?,?,?,1,1)",
                 "B0KNOWN000", "known", "Author", paths["known"])
    monkeypatch.setattr(audible, "book", lambda asin: {"genres": ["Thriller & Suspense"]})
    res = pipeline.update_genres()
    assert res["updated"] == 2 and res["no_asin"] == 1
    assert MP4(paths["known"]).tags["©gen"] == ["Audiobook", "Thriller & Suspense"]
    assert MP4(paths["manual"]).tags["©gen"] == ["Audiobook"]
    row = db.one("SELECT genres, plex_done FROM books WHERE id=?", rid)
    assert db.jload(row["genres"]) == ["Thriller & Suspense"] and row["plex_done"] == 0
    assert pipeline.update_genres()["unchanged"] == 2


def test_mp3_with_lying_header_uses_ffprobe(monkeypatch):
    from curator.books import probe
    p = os.path.join(tempfile.mkdtemp(), "a.mp3")
    with open(p, "wb") as fh:
        fh.write(bytes(35_538_944))  # 74 min at 64 kb/s
    calls = []
    monkeypatch.setattr(probe, "ffprobe_duration", lambda path: calls.append(path) or 4438.4)
    liar = SimpleNamespace(info=SimpleNamespace(length=174.0, bitrate=64000), tags=None)
    assert probe._mp3_length(liar, p) == 4438.4
    honest = SimpleNamespace(info=SimpleNamespace(length=4440.0, bitrate=64000), tags=SimpleNamespace(size=2000))
    assert probe._mp3_length(honest, p) == 4440.0
    assert calls == [p]  # ffprobe only for the liar


def test_split_groups_by_album_tag_and_whole_book_names():
    from curator.books import probe
    d = tempfile.mkdtemp()
    paths = []
    for name, album in (("07. Hunters of Dune.m4b", "Hunters of Dune"), ("08. Sandworms of Dune.m4b", "Sandworms of Dune")):
        p = os.path.join(d, name)
        _tiny_m4b(p)
        build.tag(p, {"title": album, "author": "A"})
        paths.append(p)
    groups = probe.split_groups(paths)
    assert [g["label"] for g in groups] == ["Hunters of Dune", "Sandworms of Dune"]
    # discs of one book are one book
    discs = []
    for n in (1, 2):
        p = os.path.join(d, f"disc{n}.m4b")
        _tiny_m4b(p)
        build.tag(p, {"title": f"The Hobbit (Disc {n})", "author": "A"})
        discs.append(p)
    assert probe.split_groups(discs) == []
    # untagged: whole-book files split by name, chapter-named MP3s don't
    assert len(probe.split_groups(["/x/01 Hunters of Dune.m4b", "/x/02 Sandworms of Dune.m4b"])) == 2
    assert probe.split_groups(["/x/01 The Arrival.mp3", "/x/02 Into the Woods.mp3", "/x/03 Home.mp3"]) == []
    assert probe.split_groups(["/x/Book - Part 01.mp3", "/x/Book - Part 02.mp3"]) == []
    two = probe.split_groups(["/x/Alpha - 1 of 2.mp3", "/x/Alpha - 2 of 2.mp3", "/x/Beta - 1 of 2.mp3", "/x/Beta - 2 of 2.mp3"])
    assert [len(g["files"]) for g in two] == [2, 2]


def test_drop_folder_of_m4b_parts_is_one_book():
    from curator.books import probe
    d = tempfile.mkdtemp()
    for n in (1, 2, 3):
        p = os.path.join(d, f"Sherlock Holmes The Definitive Collection (Unabridged) - {n}.m4b")
        _tiny_m4b(p)
        build.tag(p, {"title": "Sherlock Holmes: The Definitive Collection (Unabridged)", "author": "A"})
    units = probe.find_books(d, drop=True)
    assert len(units) == 1 and units[0]["path"] == d and len(units[0]["files"]) == 3
    # a library root still treats loose .m4b files as separate books
    assert len(probe.find_books(d)) == 3
    # a drop holding two different books is split
    e = tempfile.mkdtemp()
    for name, album in (("07. Hunters of Dune.m4b", "Hunters of Dune"), ("08. Sandworms of Dune.m4b", "Sandworms of Dune")):
        p = os.path.join(e, name)
        _tiny_m4b(p)
        build.tag(p, {"title": album, "author": "A"})
    assert [len(u["files"]) for u in probe.find_books(e, drop=True)] == [1, 1]


def test_split_long_m4bs_sharing_a_series_album_by_title(monkeypatch):
    from mutagen.mp4 import MP4
    from curator.books import probe
    d = tempfile.mkdtemp()
    paths = []
    for n, title in enumerate(("Dune: House Atreides", "Dune: House Harkonnen", "Dune: House Corrino"), 1):
        p = os.path.join(d, f"0{n}. {title.split(': ')[1]}.m4b")
        _tiny_m4b(p)
        m = MP4(p)
        if m.tags is None:
            m.add_tags()
        m.tags["©nam"] = [title]
        m.tags["©alb"] = ["The New Dune Chronicles"]
        m.save()
        paths.append(p)
    assert probe.split_groups(paths) == []  # short files: could be chapters, keep together
    monkeypatch.setattr(probe, "WHOLE_BOOK_MIN", 0)
    assert [g["label"] for g in probe.split_groups(paths)] == [
        "Dune: House Atreides", "Dune: House Harkonnen", "Dune: House Corrino"]
    # parts of one m4b set share their title too: still one book
    for p in paths:
        m = MP4(p)
        m.tags["©nam"] = ["Sherlock Holmes: The Definitive Collection (Unabridged)"]
        m.save()
    assert probe.split_groups(paths) == []
