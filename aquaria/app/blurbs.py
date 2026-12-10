"""
"About" blurbs for albums and artists, like Apple Music's. Albums: the intro of the album's
English Wikipedia article, else its Last.fm wiki. Artists: the Last.fm bio, else Wikipedia —
and the card links to every page found, so both are a click away. Looked up the first time a
page is opened, cached in `blurbs` (misses too, retried after MISS_DAYS), and Wikipedia is
only accepted when the article is clearly about *this* album by *this* artist — a wrong blurb
is worse than none. The owner can hide a wrong one; it then stays hidden.

RYM has no API and forbids scraping, so it isn't a source.
"""

from __future__ import annotations

import html
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from . import config
from .indexer import norm_key

WIKI_API = "https://en.wikipedia.org/w/api.php"
LASTFM_API = "https://ws.audioscrobbler.com/2.0/"
USER_AGENT = "Aquaria/0.4 (self-hosted music manager)"
MISS_DAYS = 30
MAX_CHARS = 1600                     # about Apple Music's length; the page clamps it further

_ALBUM_WORDS = re.compile(r"\b(album|ep|extended play|mixtape|soundtrack|record|compilation|live album|lp)\b", re.I)
_ARTIST_WORDS = re.compile(
    r"\b(singer|musician|band|rapper|group|duo|trio|quartet|producer|composer|dj|songwriter|"
    r"project|ensemble|orchestra|guitarist|pianist|saxophonist|trumpeter|drummer|bassist|"
    r"vocalist|artist|collective|choir|performer|conductor|record producer|hip hop)\b", re.I)
# Folder-name noise that isn't part of the real title: "(Deluxe)", "[FLAC]", "(2019 Remaster)"…
_NOISE = re.compile(r"\s*[\(\[][^\)\]]*(deluxe|remaster|edition|flac|mp3|bonus|expanded|anniversary|"
                    r"version|\d{2,4}\s*bit|khz|web|cd|vinyl)[^\)\]]*[\)\]]", re.I)


def _get_json(url: str, timeout: int = 8) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(2_000_000))


def clean_title(name: str) -> str:
    return _NOISE.sub("", name or "").strip()


def _trim(text: str) -> str:
    text = re.sub(r"\n{2,}", "\n\n", text.strip())
    if len(text) <= MAX_CHARS:
        return text
    cut = text[:MAX_CHARS]
    end = max(cut.rfind(". "), cut.rfind(".\n"))
    return (cut[:end + 1] if end > MAX_CHARS // 2 else cut.rstrip() + "…").strip()


def _k(s: str) -> str:
    """Matching key: like norm_key, but "Life's" = "Lifes" and "R.E.M." = "REM"."""
    return norm_key(re.sub(r"['’.]", "", s or ""))


def _strip_disambig(title: str) -> str:
    return re.sub(r"\s*\([^)]*\)$", "", title)


def _wiki_search(query: str) -> list[dict]:
    q = urllib.parse.urlencode({
        "action": "query", "format": "json", "formatversion": "2", "redirects": "1",
        "generator": "search", "gsrsearch": query, "gsrlimit": "6",
        "prop": "extracts|description|info", "exintro": "1", "explaintext": "1", "inprop": "url"})
    pages = _get_json(f"{WIKI_API}?{q}").get("query", {}).get("pages", [])
    return sorted(pages, key=lambda p: p.get("index", 99))


def _album_match(page: dict, album: str, artist: str) -> bool:
    title, desc, text = page.get("title", ""), page.get("description", "") or "", page.get("extract", "") or ""
    head = _k(desc + " " + text[:400])
    return (_k(_strip_disambig(title)) == _k(album)
            and bool(_ALBUM_WORDS.search(desc + " " + text[:300]))
            and (not artist or _k(artist) in head))


def _artist_match(page: dict, artist: str) -> bool:
    title, desc, text = page.get("title", ""), page.get("description", "") or "", page.get("extract", "") or ""
    return (_k(_strip_disambig(title)) == _k(artist)
            and bool(_ARTIST_WORDS.search(desc + " " + text[:300])))


def _from_wiki(page: dict) -> dict:
    return {"text": _trim(page["extract"]), "source": "Wikipedia", "url": page.get("fullurl"),
            "title": page.get("title")}


def wikipedia_album(album: str, artist: str) -> dict | None:
    for q in (f'"{album}" {artist} album', f"{album} {artist}"):
        for page in _wiki_search(q):
            if page.get("extract") and _album_match(page, album, artist):
                return _from_wiki(page)
    return None


def wikipedia_artist(artist: str) -> dict | None:
    for q in (f'"{artist}" musician OR band OR singer', artist):
        for page in _wiki_search(q):
            if page.get("extract") and _artist_match(page, artist):
                return _from_wiki(page)
    return None


def _lastfm_text(wiki: dict | None) -> str | None:
    raw = (wiki or {}).get("content") or (wiki or {}).get("summary") or ""
    raw = re.sub(r"<a [^>]*>Read more on Last\.fm</a>\.?", "", raw)
    raw = re.sub(r"User-contributed text is available under.*$", "", raw, flags=re.S)
    text = html.unescape(re.sub(r"<[^>]+>", "", raw)).strip()
    return _trim(text) if len(text) > 80 else None


# A Last.fm bio for a name several acts share starts like this — it's about all of them.
_AMBIGUOUS = re.compile(r"^\W*(there (are|is|were|have been) (at least )?(multiple|several|many|more than one|"
                        r"two|three|four|five|\d+)\b|this (is a|page is a) disambiguation)", re.I)


def _lastfm_guess(kind: str, album: str, artist: str) -> dict:
    """Last.fm's page address, built from the name (its pages live at /music/<artist>[/<album>])."""
    url = "https://www.last.fm/music/" + urllib.parse.quote_plus(artist)
    if kind == "album":
        url += "/" + urllib.parse.quote_plus(album)
    return {"text": None, "source": "Last.fm", "url": url, "title": album if kind == "album" else artist}


def lastfm_page(kind: str, album: str, artist: str) -> dict | None:
    """The Last.fm page for this album / artist: {text (None if no usable wiki), url, title},
    or None when Last.fm doesn't know it (or no API key is set)."""
    if not config.LASTFM_API_KEY or not artist:
        return None
    params = {"method": f"{kind}.getinfo", "artist": artist, "autocorrect": "1",
              "api_key": config.LASTFM_API_KEY, "format": "json"}
    if kind == "album":
        params["album"] = album
    try:
        got = _get_json(f"{LASTFM_API}?{urllib.parse.urlencode(params)}")
    except urllib.error.HTTPError as e:              # "not found" comes back as an HTTP error too
        if e.code in (400, 404):
            return None
        if e.code == 403:                            # the key can't read (Last.fm now wants Pro, error 33):
            return _lastfm_guess(kind, album, artist)  # no text, but the page is still worth a link
        raise
    if got.get("error") in (11, 16, 29):              # offline / temporarily unavailable / rate limited
        raise OSError(f"Last.fm error {got['error']}")
    data = got.get(kind) or {}
    if not data.get("url"):
        return None
    text = _lastfm_text(data.get("wiki") if kind == "album" else data.get("bio"))
    if text and _AMBIGUOUS.search(text):
        text = None
    return {"text": text, "source": "Last.fm", "url": data["url"], "title": data.get("name")}


def lastfm(kind: str, album: str, artist: str) -> dict | None:
    page = lastfm_page(kind, album, artist)
    return page if page and page["text"] else None


class Unavailable(Exception):
    """No blurb found, but a source failed (rate limit, offline) — don't remember it as a miss."""


def _artist(artist: str) -> dict | None:
    """Last.fm's bio first, else Wikipedia's intro — with links to both pages when both exist."""
    pages, failed = [], False
    for find in (lambda: lastfm_page("artist", "", artist), lambda: wikipedia_artist(artist)):
        try:
            if (p := find()):
                pages.append(p)
        except Exception:
            failed = True                # a source being down shouldn't hide the other one
    best = next((p for p in pages if p.get("text")), None)
    if not best:
        if failed:
            raise Unavailable
        return None
    return best | {"links": [{"source": p["source"], "url": p["url"]} for p in pages if p.get("url")]}


def lookup(kind: str, album: str, artist: str) -> dict | None:
    """Network lookup, no cache. kind: 'album' | 'artist'. Raises Unavailable when nothing was
    found and a source errored, so the caller can try again later instead of caching the miss."""
    if kind == "artist":
        return _artist(artist)
    album = clean_title(album)
    failed = False
    for t in (lambda: wikipedia_album(album, artist), lambda: lastfm("album", album, artist)):
        try:
            hit = t()
        except Exception:
            failed = True
            continue
        if hit:
            return hit | {"links": [{"source": hit["source"], "url": hit["url"]}] if hit.get("url") else []}
    if failed:
        raise Unavailable
    return None


# ── Cache ────────────────────────────────────────────────────────────────────

def cached(conn, kind: str, key: str):
    return conn.execute("SELECT * FROM blurbs WHERE kind=? AND key=?", (kind, key)).fetchone()


def fresh(row) -> bool:
    if row is None:
        return False
    if row["hidden"]:
        return True
    if row["kind"] == "artist" and row["links"] is None:
        return False                     # looked up before artists went Last.fm-first with links
    return row["text"] is not None or time.time() - row["fetched_at"] < MISS_DAYS * 86400


def store(conn, kind: str, key: str, hit: dict | None) -> None:
    conn.execute("INSERT OR REPLACE INTO blurbs(kind, key, text, source, url, title, links, hidden, fetched_at) "
                 "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
                 (kind, key, hit and hit["text"], hit and hit["source"], hit and hit["url"],
                  hit and hit["title"], json.dumps((hit or {}).get("links") or []), time.time()))
    conn.commit()


def as_json(row) -> dict:
    if row is None or row["hidden"] or row["text"] is None:
        return {"text": None, "hidden": bool(row and row["hidden"])}
    links = json.loads(row["links"]) if row["links"] else (
        [{"source": row["source"], "url": row["url"]}] if row["url"] else [])
    return {"text": row["text"], "source": row["source"], "url": row["url"], "title": row["title"], "links": links}
