"""Work out which Audible book a folder of files is.

1. Gather hints: folder names, tags, total length, any ASIN.
2. Read title/author/series from the hints (local LLM if configured,
   otherwise simple rules).
3. Search Audible and score each result on title, author and running time.
   The running time separates editions (abridged vs unabridged, a full-cast
   remake...) that text alone can't.
"""

from __future__ import annotations

import os
import re
import unicodedata
from difflib import SequenceMatcher

from .. import llm
from . import audible

ASIN_RE = re.compile(r"\b(B0[0-9A-Z]{8}|\d{9}[\dX])\b")
NOISE = re.compile(r"\((un)?abridged\)|\[(un)?abridged\]|\bunabridged\b|\babridged\b|\baudiobook\b|"
                   r"\b\d{2,3}\s?kbps?\b|\b(mp3|m4b|aac|flac)\b|\[[^\]]*\]|\{[^}]*\}", re.I)


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch)).casefold()
    s = re.sub(r"[’']", "", s)
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def sim(a: str, b: str) -> float:
    a, b = norm(a), norm(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    r = SequenceMatcher(None, a, b).ratio()
    ta, tb = set(a.split()), set(b.split())
    contain = len(ta & tb) / max(1, min(len(ta), len(tb)))
    # "Dune" vs "Dune: Book One..." -> containment matters more than ratio
    return max(r, 0.92 * contain if min(len(ta), len(tb)) >= 1 else 0)


STOP = {"a", "an", "the", "of", "and", "in", "on", "to", "book", "novel", "series"}


def title_sim(guess: str, title: str) -> float:
    """Token F-score (guess words found AND candidate words explained), or
    the character ratio if that's higher. A one-word guess no longer matches
    a long title that merely contains it."""
    a, b = norm(guess), norm(title)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ta, tb = set(a.split()), set(b.split())
    common = len(ta & tb)
    recall = common / len(ta)
    precision = common / max(1, len(tb - STOP) or len(tb))
    f = 0 if not common else 2 * recall * min(1.0, precision) / (recall + min(1.0, precision))
    return max(SequenceMatcher(None, a, b).ratio(), f)


QUALIFIER = re.compile(r"\s*[\(\[](?:narrated by|read by|unabridged|abridged|full[- ]cast|dramati[sz]ed|"
                       r"an? [^)]*(?:edition|production|recording))[^)\]]*[\)\]]", re.I)


def clean_title(title: str, subtitle: str, guess: str) -> str:
    """Audible title without "(Narrated by ...)" etc. When Audible puts the
    real book name in the subtitle ("Dark Tower II" / "The Drawing of the
    Three"), use the subtitle."""
    t = QUALIFIER.sub("", title).strip()
    if subtitle and guess and title_sim(guess, subtitle) > title_sim(guess, t) + 0.3:
        return QUALIFIER.sub("", subtitle).strip()
    return t


def flip_name(n: str) -> str:
    """'Herbert, Frank' -> 'Frank Herbert'."""
    if n.count(",") == 1:
        last, first = [p.strip() for p in n.split(",")]
        if first and last and len(first.split()) <= 3:
            return f"{first} {last}"
    return n.strip()


def hints(unit: dict, infos: list, base: str) -> dict:
    path = unit["path"]
    folder = path if os.path.isdir(path) else os.path.dirname(path)
    rel = os.path.relpath(folder, base) if base and folder.startswith(base) else os.path.basename(folder)
    parts = [] if rel in (".", "") else rel.replace("\\", "/").split("/")
    tags = {}
    for i in infos[:3] + infos[-1:]:
        for k, v in i.tags.items():
            tags.setdefault(k, v)
    total = sum(i.duration for i in infos)
    h = {
        "folders": parts[-3:], "file_names": [os.path.basename(i.path) for i in infos[:3]],
        "file_count": len(infos), "tags": tags, "minutes": round(total / 60),
    }
    if not os.path.isdir(path):
        h["file_names"] = [os.path.basename(path)]
    blob = " ".join(parts + h["file_names"] + [tags.get("comment", ""), tags.get("asin", "")])
    m = ASIN_RE.search(blob)
    if m and m.group(1).startswith("B0"):
        h["asin"] = m.group(1)
    return h


SYSTEM = """You identify audiobooks from messy folder names, file names and tags.
Reply with JSON only: {"title": "...", "author": "...", "series": "...", "series_index": "...", "narrator": "..."}
Rules:
- author is the person who WROTE the book, never the narrator/reader. Write it as "First Last".
- A folder like "Herbert, Frank" is an author folder.
- Tags often put the narrator in artist or composer; use folder names to tell them apart.
- For licensed franchise books ("Tom Clancy - Threat Vector - Mark Greaney") the author is the actual writer as credited first on the cover (Tom Clancy) and the title is the book title (Threat Vector).
- title must not contain the author, series number, "Unabridged", bitrates or part numbers.
- Use "" for anything unknown."""


def parse(h: dict) -> dict:
    """title/author/series guess from hints."""
    import json
    guess = llm.ask_json(SYSTEM, json.dumps({k: h[k] for k in ("folders", "file_names", "tags", "file_count")},
                                            ensure_ascii=False)) or {}
    guess = {k: str(v or "").strip() for k, v in guess.items() if k in
             ("title", "author", "series", "series_index", "narrator")}
    if guess.get("title"):
        guess["source"] = "llm"
        return guess
    # Rules: author folder ("Last, First") / book folder / tags
    folders = h["folders"]
    tags = h["tags"]
    author = ""
    if len(folders) >= 2:
        author = flip_name(folders[-2])
    title = folders[-1] if folders else os.path.splitext(h["file_names"][0])[0]
    if tags.get("album") and (not folders or sim(tags["album"], title) > 0.5 or len(folders) < 1):
        title = tags["album"]
    if not author:
        author = tags.get("albumartist") or tags.get("artist") or ""
    if " - " in title and not folders[-2:-1]:
        a, t = title.split(" - ", 1)
        author, title = author or a, t
    title = NOISE.sub(" ", title)
    title = re.sub(r"\s+", " ", title).strip(" -_.")
    return {"title": title, "author": flip_name(author), "source": "rules"}


def score(c: dict, guess: dict, minutes: float) -> dict:
    g = guess.get("title", "")
    t = max(title_sim(g, QUALIFIER.sub("", c["title"])), 0.97 * title_sim(g, c.get("subtitle", "")),
            title_sim(g, f"{c['title']} {c.get('subtitle', '')}"))
    a = max([sim(guess.get("author", ""), x["name"]) for x in c["authors"]] or [0])
    parts = [(t, 0.5), (a, 0.3) if guess.get("author") else (0, 0)]
    d = None
    if minutes and c.get("runtime_min"):
        d = min(minutes, c["runtime_min"]) / max(minutes, c["runtime_min"])
        parts.append((d, 0.2))
    if guess.get("publisher") and c.get("publisher"):
        if sim(guess["publisher"], c["publisher"]) > 0.8:
            parts.append((1, 0.05))
    if guess.get("narrator") and c.get("narrators"):
        nmatch = max(sim(guess["narrator"], n) for n in c["narrators"])
        if nmatch > 0.8:
            parts.append((1, 0.05))
    total_w = sum(w for _, w in parts) or 1
    s = sum(v * w for v, w in parts) / total_w
    if d is not None and d < 0.75:  # very different length: abridged or a different book
        s *= 0.85
    if d is None and minutes:
        s *= 0.97  # an edition whose length we can check is a safer pick
    return {"score": round(s, 3), "title_sim": round(t, 2), "author_sim": round(a, 2),
            "length_ratio": round(d, 2) if d is not None else None}


def candidates(guess: dict, minutes: float, asin: str = "") -> list[dict]:
    found: dict[str, dict] = {}
    if asin:
        b = audible.book(asin)
        if b:
            found[b["asin"]] = b
    queries = []
    if guess.get("title"):
        queries.append({"title": guess["title"], "author": guess.get("author", "")})
        queries.append({"keywords": f"{guess['title']} {guess.get('author', '')}".strip()})
        if guess.get("author"):
            queries.append({"title": guess["title"]})
    short = re.split(r"[:(]| - ", guess.get("title", ""))[0].strip()
    if short and short != guess.get("title"):
        queries.append({"title": short, "author": guess.get("author", "")})
    if guess.get("series") and guess.get("author"):
        queries.append({"keywords": f"{guess['series']} {guess.get('series_index', '')} {guess['author']}".strip()})
    for q in queries:
        for c in audible.search(**q):
            found.setdefault(c["asin"], c)
        if len(found) >= 15:
            break
    out = []
    for c in found.values():
        c = dict(c)
        c.update(score(c, guess, minutes))
        if asin and c["asin"] == asin:
            c["score"] = max(c["score"], 0.99)
        out.append(c)
    out.sort(key=lambda c: c["score"], reverse=True)
    return out[:10]


def decide(cands: list[dict], threshold: float, guess_author: str = "") -> tuple[dict | None, str]:
    """(auto-chosen candidate or None, reason)."""
    if not cands:
        return None, "Nothing found on Audible"
    best = cands[0]
    if best["score"] < threshold:
        return None, f"Best Audible match is only {round(best['score'] * 100)}% likely"
    if best.get("title_sim", 1) < 0.8:
        return None, "Title doesn't match well"
    if guess_author and best.get("author_sim", 1) < 0.85:
        return None, "Author doesn't match"
    if best.get("length_ratio") is not None and best["length_ratio"] < 0.8:
        return None, "Running time is very different (abridged or another edition?)"
    if len(cands) > 1:
        second = cands[1]
        same_book = norm(second["title"]) == norm(best["title"]) and second["authors"][:1] == best["authors"][:1]
        if second["score"] > best["score"] - 0.03 and same_book and best.get("length_ratio") is None:
            return None, "Several editions fit equally well"
    return best, ""


SEARCH_FIELDS = ("title", "author", "narrator", "publisher", "series", "keywords")


def manual_search(fields: dict, minutes: float) -> list[dict]:
    """Audible search with whatever the user typed (any of SEARCH_FIELDS).

    Tries all fields together first, then looser combinations, so a typo in
    one field doesn't hide everything."""
    f = {k: (fields.get(k) or "").strip() for k in SEARCH_FIELDS}
    kw = " ".join(x for x in (f["series"], f["keywords"]) if x)
    full = {"title": f["title"], "author": f["author"], "narrator": f["narrator"], "publisher": f["publisher"],
            "keywords": kw}
    queries = [full]
    if f["title"]:
        queries += [{"title": f["title"], "author": f["author"]}, {"title": f["title"], "narrator": f["narrator"]},
                    {"keywords": " ".join(x for x in (f["title"], f["author"], f["narrator"]) if x)}]
    if f["narrator"]:
        queries.append({"narrator": f["narrator"], "author": f["author"], "keywords": kw})
    if f["publisher"]:
        queries.append({"publisher": f["publisher"], "author": f["author"], "keywords": kw or f["title"]})
    if kw:
        queries.append({"keywords": " ".join(x for x in (kw, f["author"]) if x)})
    found: dict[str, dict] = {}
    seen = set()
    for q in queries:
        q = {k: v for k, v in q.items() if v}
        key = tuple(sorted(q.items()))
        if not q or key in seen:
            continue
        seen.add(key)
        for c in audible.search(n=20, **q):
            found.setdefault(c["asin"], c)
        if len(found) >= 25:
            break
    guess = {"title": f["title"] or f["series"] or f["keywords"], "author": f["author"],
             "narrator": f["narrator"], "publisher": f["publisher"]}
    out = []
    for c in found.values():
        c = dict(c)
        c.update(score(c, guess, minutes))
        out.append(c)
    out.sort(key=lambda c: c["score"], reverse=True)
    return out[:15]
