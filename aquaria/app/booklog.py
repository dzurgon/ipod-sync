"""BookLog (the reading log, ~/code/booklog): which audiobooks each iPod carries, and what it played of them.

BookLog owns the books and the reading; Aquaria only moves files and plays:

    GET  <BOOKLOG_URL>/api/ipod/audiobooks?mode=reading|chosen|all   files → FLAC/0_AUDIOBOOKS/<Author>/<Title>/
    POST <BOOKLOG_URL>/api/ipod/listening                            plays + bookmarks from 0_AUDIOBOOKS

Auth: HTTP Basic with a BookLog username and an app password (BookLog → Account → App passwords). Settings come
from the environment at call time (BOOKLOG_URL, BOOKLOG_USER, BOOKLOG_APP_PASSWORD); the password is never logged.
On the `proxy` network BookLog is http://booklog:8338.
"""

from __future__ import annotations

import base64
import json
import os
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

FOLDER = "0_AUDIOBOOKS"
MODES = ("off", "reading", "chosen", "all")
TIMEOUT = 8


class BookLogError(Exception):
    pass


def settings() -> dict:
    return {"url": os.environ.get("BOOKLOG_URL", "").strip().rstrip("/"),
            "user": os.environ.get("BOOKLOG_USER", "").strip(),
            "password": os.environ.get("BOOKLOG_APP_PASSWORD", "")}


def configured() -> bool:
    return bool(settings()["url"])


def _call(method: str, path: str, body: dict | None = None) -> dict:
    cfg = settings()
    if not cfg["url"]:
        raise BookLogError("BookLog isn't connected (BOOKLOG_URL is unset)")
    headers = {"Accept": "application/json", "User-Agent": "Aquaria"}
    if cfg["user"]:
        tok = base64.b64encode(f"{cfg['user']}:{cfg['password']}".encode()).decode()
        headers["Authorization"] = f"Basic {tok}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(cfg["url"] + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise BookLogError("BookLog refused the app password (BOOKLOG_USER / BOOKLOG_APP_PASSWORD)") from None
        raise BookLogError(f"BookLog answered {e.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise BookLogError(f"can't reach BookLog ({type(e).__name__})") from None


_cache: dict[str, tuple[float, dict]] = {}
_lock = threading.Lock()


def audiobooks(mode: str, fresh: bool = False) -> dict:
    """{ok, items: [{src, dst, size}], books: [{dir, title, author, tags}], bytes, error}. mode "off" → nothing
    (the iPod's 0_AUDIOBOOKS empties). ok False = BookLog couldn't say: the iPod keeps what it has."""
    if mode not in MODES:
        mode = "off"
    if mode == "off":
        return {"ok": True, "mode": mode, "items": [], "books": [], "bytes": 0}
    with _lock:
        hit = _cache.get(mode)
        if hit and not fresh and time.monotonic() - hit[0] < 60:
            return hit[1]
    try:
        r = _call("GET", "/api/ipod/audiobooks?" + urlencode({"mode": mode}))
        out = {"ok": True, "mode": mode, "books": [{k: b.get(k) for k in ("dir", "title", "author", "tags")}
                                                   for b in r.get("books", [])],
               "items": [f for b in r.get("books", []) for f in b.get("files", [])
                         if str(f.get("dst", "")).startswith(FOLDER + "/") and ".." not in str(f.get("dst", ""))
                         and ".." not in str(f.get("src", ""))],
               "bytes": int(r.get("bytes") or 0)}
    except BookLogError as e:
        out = {"ok": False, "mode": mode, "items": [], "books": [], "bytes": 0, "error": str(e)}
    with _lock:
        _cache[mode] = (time.monotonic(), out)
    return out


def send_listening(plays: list[dict], bookmarks: list[dict]) -> dict:
    return _call("POST", "/api/ipod/listening", {"plays": plays, "bookmarks": bookmarks})


def is_audiobook_path(path: str) -> bool:
    return f"/{FOLDER}/" in path.replace("\\", "/") or path.startswith(FOLDER + "/")
