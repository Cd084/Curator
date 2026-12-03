"""Audible catalogue search and Audnexus (book details, chapters, authors)."""

from __future__ import annotations

import html
import re
import time

import requests

from ..config import cfg

TLD = {"us": "com", "ca": "ca", "uk": "co.uk", "au": "com.au", "de": "de", "fr": "fr", "it": "it",
       "es": "es", "jp": "co.jp", "in": "in"}
_s = requests.Session()


def _get(url: str, **params):
    _s.headers["User-Agent"] = cfg.user_agent
    for attempt in range(3):
        r = _s.get(url, params=params, timeout=30)
        if r.status_code in (429, 500, 502, 503):
            time.sleep(2 + 3 * attempt)
            continue
        if r.status_code == 404:
            return None
        r.raise_for_status()
        return r.json()
    r.raise_for_status()


def search(title: str = "", author: str = "", keywords: str = "", narrator: str = "", publisher: str = "",
           n: int = 10) -> list[dict]:
    params = {"num_results": n, "products_sort_by": "Relevance",
              "response_groups": "contributors,product_attrs,product_desc,series,media,product_extended_attrs"}
    for k, v in (("title", title), ("author", author), ("keywords", keywords), ("narrator", narrator),
                 ("publisher", publisher)):
        if v:
            params[k] = v
    d = _get(f"https://api.audible.{TLD.get(cfg.audible_region, 'com')}/1.0/catalog/products", **params) or {}
    return [_product(p) for p in d.get("products", []) if p.get("title")]


def _product(p: dict) -> dict:
    series = p.get("series") or []
    img = (p.get("product_images") or {})
    cover = img.get("500") or next(iter(img.values()), "")
    return {
        "asin": p["asin"], "title": p.get("title", ""), "subtitle": p.get("subtitle") or "",
        "authors": [{"name": a.get("name", ""), "asin": a.get("asin")} for a in p.get("authors") or []],
        "narrators": [n.get("name", "") for n in p.get("narrators") or []],
        "runtime_min": p.get("runtime_length_min") or 0,
        "series": [{"name": s.get("title", ""), "position": s.get("sequence", "")} for s in series],
        "release": p.get("release_date") or p.get("issue_date") or "",
        "publisher": p.get("publisher_name") or "", "cover": cover,
        "summary": strip_html(p.get("publisher_summary") or p.get("merchandising_summary") or ""),
        "format": p.get("format_type") or "",
        "language": p.get("language") or "",
    }


def book(asin: str) -> dict | None:
    d = _get(f"https://api.audnex.us/books/{asin}", region=cfg.audible_region)
    if not d or not d.get("title"):
        return None
    sp = d.get("seriesPrimary") or {}
    return {
        "asin": d["asin"], "title": d.get("title", ""), "subtitle": d.get("subtitle") or "",
        "authors": [{"name": a.get("name", ""), "asin": a.get("asin")} for a in d.get("authors", [])],
        "narrators": [n.get("name", "") for n in d.get("narrators", [])],
        "runtime_min": d.get("runtimeLengthMin") or 0,
        "series": [{"name": sp.get("name", ""), "position": sp.get("position", "")}] if sp else [],
        "release": (d.get("releaseDate") or "")[:10], "publisher": d.get("publisherName") or "",
        "cover": d.get("image") or "", "summary": strip_html(d.get("summary") or d.get("description") or ""),
        "genres": [g["name"] for g in d.get("genres", []) if g.get("type") == "genre"],
        "format": d.get("formatType") or "", "language": d.get("language") or "",
    }


def chapters(asin: str) -> dict:
    """{"runtime": seconds, "chapters": [{"start": s, "title": t}]} (empty if unknown)."""
    d = _get(f"https://api.audnex.us/books/{asin}/chapters", region=cfg.audible_region) or {}
    chs = [{"start": c["startOffsetMs"] / 1000, "title": c.get("title") or f"Chapter {i + 1}"}
           for i, c in enumerate(d.get("chapters", []))]
    return {"runtime": (d.get("runtimeLengthMs") or 0) / 1000, "chapters": chs}


def author(asin: str) -> dict | None:
    d = _get(f"https://api.audnex.us/authors/{asin}", region=cfg.audible_region)
    if not d or not d.get("name"):
        return None
    return {"asin": asin, "name": d["name"], "bio": strip_html(d.get("description") or ""),
            "image": d.get("image") or ""}


def strip_html(s: str) -> str:
    s = re.sub(r"<\s*(br|/p|/li)\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()
