"""
iPods: linking to accounts, saved sync profiles, and the host-side sync API.

The host's udev → ipod-sync.sh pipeline identifies a connected iPod by a stable
*signature* (USB serial, else filesystem UUID) and talks to this API:

    POST /api/host/ipods/<sig>/seen       register the sighting (unlinked iPods stop here)
    POST /api/host/ipods/<sig>/playlists  import a playlist created on the iPod
    POST /api/host/ipods/<sig>/liked      songs added to / removed from Liked on the iPod → the ♥
    GET  /api/host/ipods/<sig>/plan       what this iPod should hold
    POST /api/host/ipods/<sig>/report     sync outcome → status + the owner's activity feed
    POST /api/host/ipods/<sig>/plays      Rockbox's playback.log → the owner's Last.fm

Each linked iPod stores a sync profile (ipods.sync JSON + ipods.layout):

    music          "all" | "selected"   — whole library, or …
    genres         ["0_POP", …]         — … these genre folders + albums in pushed playlists
    own_playlists  bool                 — push all of the owner's playlists (incl. new ones)
    playlists      [id, …]              — extra playlists to push (e.g. others' public ones)
    scrobble       bool                 — submit .scrobbler.log to the owner's Last.fm
    audiobooks     "off" | "reading" | "chosen" | "all" — from BookLog into FLAC/0_AUDIOBOOKS (booklog.py)
    layout         "genre" | "flat"     — 0_GENRE/Artist/Album or Artist/Album on the iPod

The plan is expressed in *album roots* (the Artist/Album folder, or "Artist - Album"),
so whole folders — cover.jpg, disc subfolders, extras — travel together.
"""

from __future__ import annotations

import hmac
import json
import re
import time

from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import booklog, config, folder_art, indexer, moves, playlists, plays, state, tags
from .indexer import IMAGE_EXTS
from .accounts import require_user
from .parser import album_folder_of, parse_genre

router = APIRouter()

IPOD_MUSIC_DIR = "FLAC"
_ROCKBOX_VOLUME = re.compile(r"^/<[A-Za-z]+\d*>(?=/)")          # music folder at the iPod root (matches ipod-sync.sh)
DEFAULT_SYNC = {"music": "all", "genres": [], "own_playlists": True, "playlists": [],
                "scrobble": True, "audiobooks": "off"}


def _profile(row) -> dict:
    sync = DEFAULT_SYNC | json.loads(row["sync"] or "{}")
    return {"id": row["id"], "name": row["name"], "signature": row["signature"],
            "layout": row["layout"], "sync": sync,
            "metadata": json.loads(row["metadata"] or "{}"),
            "last_seen": row["last_seen"], "last_sync": row["last_sync"],
            "last_status": row["last_status"]}


def _activity(user_id: int, ipod_id: int | None, kind: str, message: str, detail: dict | None = None):
    state.conn.execute(
        "INSERT INTO activity(user_id, ipod_id, ts, kind, message, detail) VALUES (?,?,?,?,?,?)",
        (user_id, ipod_id, time.time(), kind, message, json.dumps(detail or {})))


# ── Plan ─────────────────────────────────────────────────────────────────────

def album_root(rel_path: str) -> str:
    """The folder that holds a whole album: [genre/]Artist/Album, [genre/]Artist - Album,
    or the file itself when it sits loose in a genre/root folder."""
    parts = rel_path.split("/")
    dirs = parts[:-1]
    g = 1 if dirs and parse_genre(dirs[0])[0] is not None else 0
    rest = dirs[g:]
    if len(rest) >= 2:
        return "/".join(dirs[:g + 2])
    if len(rest) == 1:
        return "/".join(dirs[:g + 1])
    return rel_path


def _ancestors(rel: str):
    parts = rel.split("/")
    return ("/".join(parts[:i]) for i in range(1, len(parts)))


def project(rel: str, layout: str) -> str:
    """Path on the iPod (under FLAC/) for a library-relative path."""
    if layout == "flat":
        head, _, tail = rel.partition("/")
        if tail and parse_genre(head)[0] is not None:
            return tail
    return rel


def pushed_playlist_ids(ipod: dict, owner_id: int) -> list[int]:
    sync = ipod["sync"]
    ids = []
    if sync["own_playlists"]:
        ids += [r["id"] for r in state.conn.execute(
            "SELECT id FROM playlists WHERE user_id=? ORDER BY LOWER(name)", (owner_id,))]
    liked = playlists.liked_playlist(state.conn, config.PLAYLIST_DIR, owner_id)
    if liked and liked not in ids:                 # the owner's Liked always goes (see host_liked)
        ids.append(liked)
    for pid in sync["playlists"]:
        # others' playlists only while they stay public
        ok = state.conn.execute("SELECT 1 FROM playlists WHERE id=? AND (is_global=1 OR user_id=?)",
                                (pid, owner_id)).fetchone()
        if ok and pid not in ids:
            ids.append(pid)
    return ids


def build_plan(ipod: dict, owner_id: int, books: dict | None = None) -> dict:
    """books: BookLog's answer for this iPod's audiobooks (fetched before taking the write lock); None =
    fetch it here (cached for a minute)."""
    layout, sync = ipod["layout"], ipod["sync"]
    if books is None:
        books = booklog.audiobooks(sync.get("audiobooks", "off"))
    pids = pushed_playlist_ids(ipod, owner_id)
    pl_data = [playlists.get_playlist(state.conn, pid, owner_id) for pid in pids]
    pl_data = [p for p in pl_data if p]

    tracks = state.conn.execute("SELECT id, rel_path, size_bytes, mtime FROM tracks").fetchall()
    if sync["music"] == "all":
        wanted = {album_root(t["rel_path"]) for t in tracks}
    else:
        genres = set(sync["genres"])
        wanted = {album_root(t["rel_path"]) for t in tracks
                  if t["rel_path"].split("/", 1)[0] in genres}
        wanted |= {album_root(i["rel_path"]) for p in pl_data for i in p["items"] if i["rel_path"]}

    # Drop roots nested inside another chosen root (they ride along with the parent).
    roots = sorted(wanted)
    kept: list[str] = []
    for r in roots:
        if not any(r.startswith(k + "/") for k in kept):
            kept.append(r)
    music = [{"src": r, "dst": project(r, layout)} for r in kept]

    # Folder artwork travelling with the music: artist photos, and genre art in genre layout.
    top_dirs = {r.split("/", 1)[0] for r in kept}
    artist_dirs = {r.rsplit("/", 1)[0] for r in kept if "/" in r}
    for a in state.conn.execute("SELECT rel_dir, image FROM artist_folders WHERE image IS NOT NULL"):
        if a["rel_dir"] in artist_dirs:
            music.append({"src": a["image"], "dst": project(a["image"], layout)})
    if layout == "genre":
        for g in state.conn.execute("SELECT rel_dir, image FROM genre_folders WHERE image IS NOT NULL"):
            if g["rel_dir"] in top_dirs:
                music.append({"src": g["image"], "dst": g["image"]})

    kept_set = set(kept)
    included = [t for t in tracks if t["rel_path"] in kept_set
                or any(p in kept_set for p in _ancestors(t["rel_path"]))]
    size = sum(t["size_bytes"] or 0 for t in included)
    n_tracks = len(included)

    # Playlists as Rockbox-friendly absolute paths; duplicate names get the owner appended.
    out_pls, seen = [], set()
    liked = playlists.liked_playlist(state.conn, config.PLAYLIST_DIR, owner_id)
    for p in pl_data:
        name = p["name"] if p["name"].lower() not in seen else f'{p["name"]} - {p["owner"]}'
        seen.add(name.lower())
        lines = [f"/{IPOD_MUSIC_DIR}/{project(i['rel_path'], layout)}"
                 for i in p["items"] if i["rel_path"]]
        out_pls.append({"id": p["id"], "name": name, "owner": p["owner"], "cover": bool(p["cover"]),
                        "liked": p["id"] == liked,
                        "m3u": "#EXTM3U\n" + "".join(l + "\n" for l in lines),
                        "n_tracks": len(lines)})

    owner = state.conn.execute("SELECT username, lastfm_user, lastfm_session FROM users WHERE id=?",
                               (owner_id,)).fetchone()
    scrobble_on = bool(sync["scrobble"] and owner["lastfm_session"])
    return {
        "ipod": {"id": ipod["id"], "name": ipod["name"], "layout": layout},
        "owner": owner["username"],
        "music_dir": IPOD_MUSIC_DIR,
        "music": music,
        "playlists": out_pls,
        "scrobble": {"enabled": scrobble_on,
                     "lastfm_user": owner["lastfm_user"] if scrobble_on else None,
                     "session_key": owner["lastfm_session"] if scrobble_on else None},
        "audiobooks": {"ok": books["ok"], "folder": booklog.FOLDER, "mode": books["mode"],
                       "items": [{"src": i["src"], "dst": i["dst"]} for i in books["items"]],
                       "error": books.get("error")},
        "summary": {"albums": len(kept), "tracks": n_tracks, "bytes": size,
                    "playlists": len(out_pls), "audiobooks": len(books["books"]),
                    "audiobook_bytes": books["bytes"], "audiobooks_error": books.get("error")},
        "_included": included,                  # for host_plan's "albums added" bookkeeping
    }


# ── Owner-facing API ─────────────────────────────────────────────────────────

class LinkIpod(BaseModel):
    signature: str
    name: str


class SyncProfile(BaseModel):
    music: str | None = None
    genres: list[str] | None = None
    own_playlists: bool | None = None
    playlists: list[int] | None = None
    scrobble: bool | None = None
    audiobooks: str | None = None


class UpdateIpod(BaseModel):
    name: str | None = None
    layout: str | None = None
    sync: SyncProfile | None = None


def _my_ipod(ipod_id: int, user: dict) -> dict:
    row = state.conn.execute("SELECT * FROM ipods WHERE id=? AND user_id=?",
                             (ipod_id, user["id"])).fetchone()
    if not row:
        raise HTTPException(404, "no such iPod on your account")
    return _profile(row)


@router.get("/api/ipods")
def my_ipods(user: dict = Depends(require_user)):
    mine = [_profile(r) for r in state.conn.execute(
        "SELECT * FROM ipods WHERE user_id=? ORDER BY name", (user["id"],))]
    for ip in mine:
        # Live state comes from this iPod's latest sighting, under whichever signature.
        ip["host"] = _latest_sighting(ip)[1]
        ip["live"] = ip["host"].get("state") in LIVE_STATES
        ip["summary"] = build_plan(ip, user["id"])["summary"]
    month = time.time() - 30 * 86400
    unclaimed = [dict(r) | {"metadata": json.loads(r["metadata"])} for r in state.conn.execute(
        "SELECT signature, metadata, first_seen, last_seen FROM ipod_sightings s "
        "WHERE last_seen > ? AND NOT EXISTS (SELECT 1 FROM ipods i WHERE i.signature=s.signature) "
        "ORDER BY last_seen DESC", (month,))]
    unclaimed = [u for u in unclaimed if not _twin(u["signature"], u["metadata"])]
    genres = [dict(r) for r in state.conn.execute("SELECT rel_dir, genre FROM genre_folders ORDER BY rel_dir")]
    return {"ipods": mine, "unclaimed": unclaimed, "genres": genres, "booklog": booklog.configured()}


# Sighting states that mean "plugged into the server right now". After a sync the iPod is
# unmounted ("safe") but still attached; unplugging reports "removed".
LIVE_STATES = {"connected", "requested", "syncing", "unmounting", "safe", "ok", "warning", "error"}


def _latest_sighting(ip: dict) -> tuple[str | None, dict]:
    for r in state.conn.execute("SELECT signature, metadata FROM ipod_sightings ORDER BY last_seen DESC"):
        m = json.loads(r["metadata"])
        if r["signature"] == ip["signature"] or same_device(m, ip["metadata"]):
            return r["signature"], m
    return None, {}


@router.post("/api/ipods/{ipod_id}/sync")
def sync_now(ipod_id: int, user: dict = Depends(require_user)):
    """Ask the server to sync this iPod now (it must be plugged in)."""
    ip = _my_ipod(ipod_id, user)
    sig, host = _latest_sighting(ip)
    st = host.get("state")
    if st not in LIVE_STATES:
        raise HTTPException(409, f"{ip['name']} isn't plugged into the server")
    if st in ("syncing", "unmounting"):
        raise HTTPException(409, "a sync is already running")
    config.SYNC_REQUEST_DIR.mkdir(parents=True, exist_ok=True)
    (config.SYNC_REQUEST_DIR / re.sub(r"[^A-Za-z0-9._-]", "_", sig)).write_text(f"{time.time()}\n")
    with state.write_lock:
        state.conn.execute("UPDATE ipod_sightings SET metadata=? WHERE signature=?",
                           (json.dumps(host | {"state": "requested", "requested_at": time.time()}), sig))
        _activity(user["id"], ip["id"], "sync", f"Sync of {ip['name']} requested from Aquaria")
        state.conn.commit()
    return {"ok": True}


@router.post("/api/ipods")
def link_ipod(body: LinkIpod, user: dict = Depends(require_user)):
    name = body.name.strip()[:60] or "iPod"
    if not state.conn.execute("SELECT 1 FROM ipod_sightings WHERE signature=?",
                              (body.signature,)).fetchone():
        raise HTTPException(404, "connect the iPod to the server first so it can be detected")
    meta = state.conn.execute("SELECT metadata FROM ipod_sightings WHERE signature=?",
                              (body.signature,)).fetchone()["metadata"]
    if state.conn.execute("SELECT 1 FROM ipods WHERE signature=?", (body.signature,)).fetchone() \
            or _twin(body.signature, json.loads(meta)):
        raise HTTPException(409, "that iPod is already linked to an account")
    with state.write_lock:
        iid = state.conn.execute(
            "INSERT INTO ipods(user_id, name, signature, metadata, layout, last_seen, created_at, sync) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (user["id"], name, body.signature, meta, "genre", time.time(), time.time(),
             json.dumps(DEFAULT_SYNC))).lastrowid
        _activity(user["id"], iid, "link", f"Linked {name} to your account")
        state.conn.commit()
    return _my_ipod(iid, user)


@router.patch("/api/ipods/{ipod_id}")
def update_ipod(ipod_id: int, body: UpdateIpod, user: dict = Depends(require_user)):
    ip = _my_ipod(ipod_id, user)
    name = (body.name or ip["name"]).strip()[:60] or ip["name"]
    layout = body.layout or ip["layout"]
    if layout not in ("genre", "flat"):
        raise HTTPException(400, "layout must be 'genre' or 'flat'")
    sync = ip["sync"] | {k: v for k, v in (body.sync.model_dump() if body.sync else {}).items()
                         if v is not None}
    if sync["music"] not in ("all", "selected"):
        raise HTTPException(400, "music must be 'all' or 'selected'")
    if sync.get("audiobooks", "off") not in booklog.MODES:
        raise HTTPException(400, "audiobooks must be one of " + ", ".join(booklog.MODES))
    with state.write_lock:
        state.conn.execute("UPDATE ipods SET name=?, layout=?, sync=? WHERE id=?",
                           (name, layout, json.dumps(sync), ipod_id))
        state.conn.commit()
    out = _my_ipod(ipod_id, user)
    out["summary"] = build_plan(out, user["id"])["summary"]
    return out


@router.delete("/api/ipods/{ipod_id}")
def unlink_ipod(ipod_id: int, user: dict = Depends(require_user)):
    ip = _my_ipod(ipod_id, user)
    with state.write_lock:
        state.conn.execute("DELETE FROM ipods WHERE id=?", (ipod_id,))
        _activity(user["id"], None, "link", f"Unlinked {ip['name']}")
        state.conn.commit()
    return {"ok": True}


@router.get("/api/activity")
def my_activity(user: dict = Depends(require_user), limit: int = 200):
    rows = state.conn.execute(
        "SELECT a.ts, a.kind, a.message, a.detail, i.name AS ipod FROM activity a "
        "LEFT JOIN ipods i ON i.id = a.ipod_id WHERE a.user_id=? ORDER BY a.ts DESC LIMIT ?",
        (user["id"], limit)).fetchall()
    out = [dict(r) | {"detail": json.loads(r["detail"] or "{}")} for r in rows]
    for a in out:
        albums = a["detail"].get("albums")
        if not isinstance(albums, list) or not albums:      # (a plan's summary has an album *count*)
            continue
        merged: dict[str, dict] = {}       # discs listed separately before Disc N folding → one album
        for al in albums:
            _current_album(al)
            if al["folder"] in merged and not al.get("gone"):
                merged[al["folder"]]["tracks"] += al.get("tracks", 0)
            else:
                merged.setdefault(al["folder"], al)
        a["detail"]["albums"] = list(merged.values())
        a["detail"]["added_albums"] = max(0, a["detail"].get("added_albums", 0) - (len(albums) - len(merged)))
    return {"activity": out}


def _current_album(al: dict) -> None:
    """An album an old Activity row names, as it is now: renamed / moved folders followed,
    names re-read from the library; `gone` if it has left the library."""
    conn = state.conn
    folder = al["folder"]
    t = _album_track(folder)
    if not t:
        folder = moves.current_path(conn, folder)
        t = _album_track(folder)
    if t:                                  # rows from before Disc N folding named a disc folder
        al.update(folder=album_folder_of(t["rel_path"]), artist=t["artist"], album=t["album"], year=t["year"])
    else:
        al["gone"] = True


def _album_track(folder: str):
    return state.conn.execute(
        "SELECT rel_path, artist, album, year FROM tracks WHERE substr(rel_path, 1, length(:f) + 1) = :f || '/' "
        "LIMIT 1", {"f": folder}).fetchone()


# ── Host API (ipod-sync.sh on the server; shared-token auth) ─────────────────

def require_host(x_aquaria_token: str = Header(default="")) -> None:
    if not config.HOST_TOKEN:
        raise HTTPException(503, "host API disabled: set AQUARIA_HOST_TOKEN")
    if not hmac.compare_digest(x_aquaria_token, config.HOST_TOKEN):
        raise HTTPException(401, "bad host token")


def same_device(a: dict, b: dict) -> bool:
    """Do two sightings' metadata describe one iPod? The FAT volume ID survives a firmware
    switch; the USB serial doesn't quite (Apple firmware reports the bare FireWire GUID,
    Rockbox the same GUID with a prefix), so a serial ending with the other also matches."""
    if a.get("fs_uuid") and a.get("fs_uuid") == b.get("fs_uuid"):
        return True
    x, y = sorted((a.get("usb_serial") or "", b.get("usb_serial") or ""), key=len)
    return len(x) >= 12 and y.endswith(x)


def _twin(sig: str, meta: dict):
    """The linked iPod that is this same device under another signature, if any."""
    for row in state.conn.execute("SELECT * FROM ipods WHERE signature<>?", (sig,)):
        if same_device(meta, json.loads(row["metadata"] or "{}")):
            return row
    return None


def _linked(sig: str):
    row = state.conn.execute("SELECT * FROM ipods WHERE signature=?", (sig,)).fetchone()
    if not row:
        s = state.conn.execute("SELECT metadata FROM ipod_sightings WHERE signature=?", (sig,)).fetchone()
        row = s and _twin(sig, json.loads(s["metadata"]))
    return _profile(row) | {"user_id": row["user_id"]} if row else None


class Seen(BaseModel):
    metadata: dict = {}


class PulledPlaylist(BaseModel):
    name: str
    lines: list[str]


class Report(BaseModel):
    # ok | warning | error = a sync's result. syncing → unmounting → safe = live state only;
    # removed = unplugged (no longer live).
    status: Literal["syncing", "ok", "warning", "error", "unmounting", "safe", "removed", "dryrun"]
    message: str = ""
    stats: dict = {}


@router.post("/api/host/ipods/{sig}/seen", dependencies=[Depends(require_host)])
def host_seen(sig: str, body: Seen):
    now = time.time()
    with state.write_lock:
        state.conn.execute(
            "INSERT INTO ipod_sightings(signature, metadata, first_seen, last_seen) VALUES (?,?,?,?) "
            "ON CONFLICT(signature) DO UPDATE SET metadata=excluded.metadata, last_seen=excluded.last_seen",
            (sig, json.dumps(body.metadata | {"state": "connected"}), now, now))
        ip = _linked(sig)
        if ip:
            state.conn.execute("UPDATE ipods SET last_seen=?, metadata=? WHERE id=?",
                               (now, json.dumps(body.metadata), ip["id"]))
            _activity(ip["user_id"], ip["id"], "connect", f"{ip['name']} connected to the server")
        state.conn.commit()
    if not ip:
        return {"linked": False}
    owner = state.conn.execute("SELECT username FROM users WHERE id=?", (ip["user_id"],)).fetchone()
    dry = state.conn.execute("SELECT dry_run FROM ipods WHERE id=?", (ip["id"],)).fetchone()["dry_run"]
    return {"linked": True, "name": ip["name"], "owner": owner["username"], "dry_run": bool(dry)}


@router.post("/api/host/ipods/{sig}/playlists", dependencies=[Depends(require_host)])
def host_import_playlist(sig: str, body: PulledPlaylist):
    """A playlist made on the iPod itself → a private playlist of the iPod's owner."""
    ip = _linked(sig)
    if not ip:
        raise HTTPException(404, "iPod not linked")
    prefix = f"/{IPOD_MUSIC_DIR}/"
    # Rockbox may write paths with a volume prefix: /<HDD0>/FLAC/… (or <MMC1>, <SD0>…)
    lines = [_ROCKBOX_VOLUME.sub("", l) for l in body.lines]
    lines = [l[len(prefix):] if l.startswith(prefix) else l.lstrip("/") for l in lines]
    base = playlists.safe_name(body.name) or "iPod playlist"
    with state.write_lock:
        for n in range(1, 50):
            name = base if n == 1 else f"{base} ({n})"
            try:
                pid = playlists.create_playlist(state.conn, config.PLAYLIST_DIR, ip["user_id"], name,
                                                is_public=False, lines=lines)
                break
            except FileExistsError:
                continue
        else:
            raise HTTPException(409, "too many playlists with that name")
        if not ip["sync"]["own_playlists"]:
            sync = ip["sync"] | {"playlists": ip["sync"]["playlists"] + [pid]}
            state.conn.execute("UPDATE ipods SET sync=? WHERE id=?", (json.dumps(sync), ip["id"]))
        _activity(ip["user_id"], ip["id"], "playlist", f"Imported “{name}” from {ip['name']}",
                  {"playlist_id": pid, "playlist": name})
        state.conn.commit()
    return {"id": pid, "name": name}


class LikedChanges(BaseModel):
    added: list[str] = []
    removed: list[str] = []


def _ipod_track(ip: dict, line: str) -> str | None:
    """The library track an iPod playlist line points at (Rockbox's /<HDD0>/FLAC/… or our /FLAC/…)."""
    line = _ROCKBOX_VOLUME.sub("", line.strip())
    prefix = f"/{IPOD_MUSIC_DIR}/"
    line = line[len(prefix):] if line.startswith(prefix) else line.lstrip("/")
    if not line:
        return None
    if ip["layout"] == "flat":                 # the genre folder isn't on the iPod: find it
        for r in state.conn.execute("SELECT rel_path FROM tracks WHERE rel_path LIKE ? ESCAPE '\\'",
                                    ("%/" + line.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_"),)):
            if project(r["rel_path"], "flat") == line:
                return r["rel_path"]
    # Exact only (as moved/renamed since, or in another case): a fuzzy guess could ♥ the wrong song.
    row = state.conn.execute("SELECT rel_path FROM tracks WHERE rel_path=? COLLATE NOCASE",
                             (playlists._current(state.conn, line),)).fetchone()
    return row["rel_path"] if row else None


@router.post("/api/host/ipods/{sig}/liked", dependencies=[Depends(require_host)])
def host_liked(sig: str, body: LikedChanges):
    """Songs added to / removed from the Liked playlist on the iPod since the last sync (the host
    compares the iPod's copy with the one it last pushed): ♥ / un-♥ them for the iPod's owner,
    before the plan is built, so the push carries both sides' changes."""
    ip = _linked(sig)
    if not ip:
        raise HTTPException(404, "iPod not linked")
    with state.write_lock:
        liked = set(playlists.liked_paths(state.conn, ip["user_id"]))
        added = [r for r in dict.fromkeys(_ipod_track(ip, l) for l in body.added) if r and r not in liked]
        removed = [r for r in dict.fromkeys(_ipod_track(ip, l) for l in body.removed)
                   if r and r in liked and r not in added]
        for rel in added:
            playlists.set_liked(state.conn, config.PLAYLIST_DIR, ip["user_id"], rel, True)
        for rel in removed:
            playlists.set_liked(state.conn, config.PLAYLIST_DIR, ip["user_id"], rel, False)
        if added or removed:
            pid = playlists.liked_playlist(state.conn, config.PLAYLIST_DIR, ip["user_id"])
            what = " and ".join(x for x in (f"{len(added)} song{'s' * (len(added) != 1)} added" if added else "",
                                            f"{len(removed)} removed" if removed else "") if x)
            _activity(ip["user_id"], ip["id"], "playlist", f"Liked on {ip['name']}: {what}",
                      {"playlist_id": pid, "playlist": "Liked"})
            state.conn.commit()
    return {"added": len(added), "removed": len(removed)}


@router.get("/api/host/ipods/{sig}/plan", dependencies=[Depends(require_host)])
def host_plan(sig: str):
    ip = _linked(sig)
    if not ip:
        raise HTTPException(404, "iPod not linked")
    # Rescan first: the plan is built from the index, and anything added to the library
    # since the last scan would be left off the iPod — or deleted from it.
    books = booklog.audiobooks(ip["sync"].get("audiobooks", "off"), fresh=True)    # outside the lock: network
    with state.write_lock:
        indexer.scan(state.conn, config.MUSIC_ROOT)
        # Always a Liked on the iPod, even empty: songs added to it there come back as ♥ (host_liked).
        playlists.liked_playlist(state.conn, config.PLAYLIST_DIR, ip["user_id"], create=True)
        plan = build_plan(ip, ip["user_id"], books)
        _remember_plan(ip, plan.pop("_included"))
        _remember_audiobooks(ip, books)
    return plan


def _remember_audiobooks(ip, books) -> None:
    """The audiobooks' tags, so .scrobbler.log lines of them are never sent to Last.fm."""
    if not books["ok"]:
        return
    tags_ = sorted({(b["tags"]["artist"].casefold(), b["tags"]["album"].casefold()) for b in books["books"]
                    if b.get("tags") and b["tags"].get("album")})
    state.conn.execute("UPDATE ipods SET audiobook_tags=? WHERE id=?", (json.dumps(tags_), ip["id"]))
    state.conn.commit()


def _remember_plan(ip, included) -> None:
    """Note what this sync is about to put on the iPod. The first time (no record of what's
    on it yet), assume it already has what was in the library at its last sync."""
    conn = state.conn
    if not conn.execute("SELECT 1 FROM ipod_tracks WHERE ipod_id=? LIMIT 1", (ip["id"],)).fetchone():
        since = ip["last_sync"] or float("inf")
        conn.executemany("INSERT OR IGNORE INTO ipod_tracks(ipod_id, track_id) VALUES (?, ?)",
                         ((ip["id"], t["id"]) for t in included if (t["mtime"] or 0) < since))
    conn.execute("INSERT OR REPLACE INTO ipod_pending(ipod_id, track_ids, planned_at) VALUES (?, ?, ?)",
                 (ip["id"], json.dumps([t["id"] for t in included]), time.time()))
    conn.commit()


# How many added albums an Activity row lists (the count covers the rest).
ADDED_ALBUMS_SHOWN = 60


def _settle_sync(ip) -> dict:
    """The sync finished: work out the albums it added, and record what the iPod now holds."""
    conn = state.conn
    row = conn.execute("SELECT track_ids FROM ipod_pending WHERE ipod_id=?", (ip["id"],)).fetchone()
    if not row:
        return {}
    now_on = set(json.loads(row["track_ids"]))
    before = {r[0] for r in conn.execute("SELECT track_id FROM ipod_tracks WHERE ipod_id=?", (ip["id"],))}
    added = now_on - before
    albums: dict[str, dict] = {}
    for chunk in (sorted(added)[i:i + 500] for i in range(0, len(added), 500)):
        marks = ",".join("?" * len(chunk))
        for t in conn.execute(f"SELECT rel_path, artist, album, year FROM tracks WHERE id IN ({marks})", chunk):
            folder = album_folder_of(t["rel_path"])
            a = albums.setdefault(folder, {"folder": folder, "artist": t["artist"], "album": t["album"],
                                           "year": t["year"], "tracks": 0})
            a["tracks"] += 1
    conn.execute("DELETE FROM ipod_tracks WHERE ipod_id=?", (ip["id"],))
    conn.executemany("INSERT INTO ipod_tracks(ipod_id, track_id) VALUES (?, ?)", ((ip["id"], t) for t in now_on))
    conn.execute("DELETE FROM ipod_pending WHERE ipod_id=?", (ip["id"],))
    listed = sorted(albums.values(), key=lambda a: ((a["artist"] or "").casefold(), a["year"] or 0, a["folder"]))
    return {"added_albums": len(listed), "added_tracks": sum(a["tracks"] for a in listed),
            "albums": listed[:ADDED_ALBUMS_SHOWN]}


@router.get("/api/host/ipods/{sig}/art/{rel_path:path}", dependencies=[Depends(require_host)])
def host_art(sig: str, rel_path: str):
    """An artwork file from the library, shrunk to what an iPod can show quickly."""
    root = config.MUSIC_ROOT.resolve()
    f = (root / rel_path).resolve()
    if not _linked(sig) or root not in f.parents or not f.is_file() or f.suffix.lower() not in IMAGE_EXTS:
        raise HTTPException(404, "no such image")
    try:
        out = folder_art.ipod_art(f, config.IPOD_ART_DIR, config.IPOD_ART_PX)
    except Exception as e:
        raise HTTPException(422, f"unreadable image: {e}")
    return FileResponse(out, media_type="image/jpeg")


@router.get("/api/host/ipods/{sig}/playlists/{playlist_id}/cover", dependencies=[Depends(require_host)])
def host_playlist_cover(sig: str, playlist_id: int):
    ip = _linked(sig)
    f = config.COVERS_DIR / f"{playlist_id}.jpg"
    if not ip or playlist_id not in pushed_playlist_ids(ip, ip["user_id"]) or not f.is_file():
        raise HTTPException(404, "no cover")
    return FileResponse(f, media_type="image/jpeg")


class Plays(BaseModel):
    lines: list[str] = []     # playback.log: "<time>:<elapsed ms>:<length ms>:<path on the iPod>"
    scrobbler: list[str] = [] # .scrobbler.log (the Rockbox plugin's export): TSV, L/S rated
    history: list[str] = []   # playback.log lines already scrobbled: recorded, not scrobbled again
    history_collected_at: float | None = None   # when the host last appended to that history (UTC)
    tz: str = "UTC"           # the iPod clock's zone (Rockbox logs local time without one)
    bookmarks: list[dict] = []  # Rockbox bookmarks in 0_AUDIOBOOKS: {path, elapsed_ms, clock (iPod local epoch)}


def _track_for_ipod_path(path: str):
    """The library track an iPod path points at: the same path, or (flat layout, other
    roots) the same Artist/Album/file at the end of a library path. No fuzzy guessing."""
    rel = _ROCKBOX_VOLUME.sub("", path)
    prefix = f"/{IPOD_MUSIC_DIR}/"
    rel = rel[len(prefix):] if rel.startswith(prefix) else rel.lstrip("/")
    rel = moves.current_path(state.conn, rel)            # renamed on the server since the iPod synced
    q = "SELECT rel_path, artist, album, title, track_no FROM tracks WHERE "
    row = state.conn.execute(q + "rel_path=?", (rel,)).fetchone()
    tail = "/" + "/".join(rel.split("/")[-3:])
    return row or state.conn.execute(q + "substr(rel_path, -length(:t)) = :t LIMIT 1", {"t": tail}).fetchone()


# A history line that would land within this long of a play Aquaria already has (same artist +
# title) is that play seen through a differently corrected clock, not a new one.
HISTORY_SAME_PLAY = 2 * 3600


def _parse_playback(line: str):
    """(local start, listened s, length s, path) of a playback.log line, or None."""
    parts = line.strip().split(":", 3)
    if len(parts) != 4 or not all(x.isdigit() for x in parts[:3]):
        return None                                     # comments, partial lines
    return int(parts[0]), int(parts[1]) / 1000, int(parts[2]) / 1000, parts[3]


def _parse_scrobbler(line: str):
    """(local start, listened s, length s, artist, album, title, track no) of an L line, or None.
    .scrobbler.log: artist, album, title, track, length s, L|S, start, mbid (tab separated)."""
    f = line.rstrip("\n").split("\t")
    if line.startswith("#") or len(f) < 7 or f[5] != "L" or not f[6].isdigit():
        return None
    length = int(f[4]) if f[4].lstrip("-").isdigit() and int(f[4]) > 0 else 0
    return int(f[6]), length, length, f[0], f[1], f[2], int(f[3]) if f[3].isdigit() else None


def _counts(listened: float, length: float) -> bool:
    """Last.fm's rule: the track is over 30 s and was heard for half of it or 4 minutes."""
    return length >= 30 and listened >= min(length / 2, 240)


@router.post("/api/host/ipods/{sig}/plays", dependencies=[Depends(require_host)])
def host_plays(sig: str, body: Plays):
    """Record the plays Rockbox logged (for nucOS too), and scrobble the new ones to the
    owner's Last.fm. Ids are stable, so sending the same lines again changes nothing.
    502 = Last.fm failed: nothing was lost, send them again later."""
    ip = _linked(sig)
    if not ip:
        raise HTTPException(404, "iPod not linked")
    tz = plays.zone(body.tz)
    counts = {"skipped": 0, "unknown": 0}

    # Resolve every line to (utc start, listened s, length s, metadata, scrobble it?).
    # Audiobooks (FLAC/0_AUDIOBOOKS, from BookLog) are reading, not music: they go back to BookLog, never to
    # Last.fm or the Listening habit.
    entries, book_lines = [], []
    row = state.conn.execute("SELECT audiobook_tags FROM ipods WHERE id=?", (ip["id"],)).fetchone()
    book_tags = {tuple(x) for x in json.loads((row and row["audiobook_tags"]) or "[]")}
    for line, fresh in [(l, True) for l in body.lines] + [(l, False) for l in body.history]:
        p = _parse_playback(line)
        if not p:
            continue
        local, listened, length, path = p
        if booklog.is_audiobook_path(path):
            book_lines.append((local, listened, fresh, path))
            continue
        entries.append((local, listened, length, fresh, path, None))
    for line in body.scrobbler:
        p = _parse_scrobbler(line)
        if p:
            local, listened, length, artist, album, title, num = p
            if (artist.casefold(), album.casefold()) in book_tags:
                continue
            entries.append((local, listened, length, True, None,
                            {"artist": artist, "track": title, "album": album, "trackNumber": num}))

    # A fast iPod clock shows as plays ending after they were collected: new plays after now,
    # history after the host last wrote it. Shift each back by its own excess.
    ends = lambda fresh: [plays.local_clock_to_utc(e[0], tz) + int(e[1]) for e in entries
                          if e[3] == fresh and e[0] > 1e9]
    skew = plays.clock_skew(ends(True))
    hskew = plays.clock_skew(ends(False), body.history_collected_at) if body.history_collected_at else 0

    to_scrobble, recorded = [], 0
    with state.write_lock:
        for local, listened, length, fresh, path, meta in entries:
            if local < 1_000_000_000 or not _counts(listened, length):
                counts["skipped"] += 1                  # clock unset / skipped / too short
                continue
            if meta is None:
                t = _track_for_ipod_path(path)
                meta = t and tags.scrobble_meta(config.MUSIC_ROOT / t["rel_path"], dict(t))
            if not meta or not meta["artist"]:
                counts["unknown"] += 1
                continue
            utc = plays.local_clock_to_utc(local, tz) - (skew if fresh else hskew)
            pid = plays.play_id("ipod", utc, meta["artist"], meta["track"], meta["album"] or "")
            if (not fresh and not state.conn.execute("SELECT 1 FROM plays WHERE id=?", (pid,)).fetchone()
                    and plays.known_near(state.conn, ip["user_id"], meta["artist"], meta["track"], utc,
                                         HISTORY_SAME_PLAY)):
                continue                                # history re-read at other times: same play
            if plays.record(state.conn, ip["user_id"], device="ipod", ts=utc, seconds=int(listened),
                            artist=meta["artist"], title=meta["track"], album=meta["album"] or "", tz=tz):
                recorded += 1
            if fresh:
                to_scrobble.append(meta | {"duration": int(length), "timestamp": utc})
        state.conn.commit()
    _nucos_wake()

    owner = state.conn.execute("SELECT lastfm_user, lastfm_session FROM users WHERE id=?",
                               (ip["user_id"],)).fetchone()
    out = {"recorded": recorded, "sent": len(to_scrobble), "clock_skew": skew, "history_skew": hskew, **counts}
    out |= _audiobook_listening(book_lines, body.bookmarks, tz, skew, hskew)
    if not ip["sync"]["scrobble"] or not owner["lastfm_session"]:
        return out | {"scrobbled": 0, "off": True}
    accepted = 0
    from .accounts import lastfm_post
    for i in range(0, len(to_scrobble), 50):            # Last.fm takes 50 per call
        batch = {f"{k}[{n}]": v for n, p in enumerate(to_scrobble[i:i + 50]) for k, v in p.items()}
        try:
            r = lastfm_post("track.scrobble", batch, owner["lastfm_session"])
        except Exception as e:
            raise HTTPException(502, f"Last.fm: {e}")
        accepted += int(r.get("scrobbles", {}).get("@attr", {}).get("accepted", len(to_scrobble[i:i + 50])))
    if to_scrobble:
        with state.write_lock:
            _activity(ip["user_id"], ip["id"], "scrobble",
                      f"Scrobbled {accepted} play{'s' * (accepted != 1)} from {ip['name']} "
                      f"to last.fm/user/{owner['lastfm_user']}")
            state.conn.commit()
    return out | {"scrobbled": accepted}


def _local_iso(clock: int, tz, shift: int) -> str:
    """An iPod clock reading (its wall time as if UTC), corrected, as local ISO time in its zone."""
    from datetime import datetime, timezone
    utc = plays.local_clock_to_utc(clock, tz) - shift
    return datetime.fromtimestamp(utc, timezone.utc).astimezone(tz).replace(tzinfo=None).isoformat(timespec="seconds")


def _audiobook_listening(lines, bookmarks, tz, skew: int, hskew: int) -> dict:
    """Audiobook plays and bookmarks → BookLog (which works out time listened and where you got to).
    History lines are re-sent each sync; BookLog ignores the ones it has, so a failure here heals itself."""
    plays_ = [{"end": _local_iso(local, tz, skew if fresh else hskew), "elapsed": elapsed, "path": path}
              for local, elapsed, fresh, path in lines if local > 1_000_000_000]
    marks = []
    for b in bookmarks:
        try:
            clock, ms = int(b.get("clock") or 0), int(b.get("elapsed_ms") or 0)
        except (TypeError, ValueError):
            continue
        if clock > 1_000_000_000 and booklog.is_audiobook_path(str(b.get("path") or "")):
            marks.append({"path": str(b["path"]), "elapsed": ms / 1000, "at": _local_iso(clock, tz, skew)})
    if not plays_ and not marks:
        return {}
    if not booklog.configured():
        return {"audiobooks_error": "BookLog isn't connected: audiobook plays stay in the iPod's history"}
    try:
        return {"audiobooks": booklog.send_listening(plays_, marks)}
    except booklog.BookLogError as e:
        return {"audiobooks_error": f"{e} (sent again next sync)"}


def _nucos_wake() -> None:
    from . import main                                  # the running app's sender, if started
    w = getattr(main, "NUCOS", None)
    if w:
        w.wake()


@router.post("/api/host/ipods/{sig}/report", dependencies=[Depends(require_host)])
def host_report(sig: str, body: Report):
    ip = _linked(sig)
    now = time.time()
    with state.write_lock:
        s = state.conn.execute("SELECT metadata FROM ipod_sightings WHERE signature=?", (sig,)).fetchone()
        if s:
            meta = json.loads(s["metadata"]) | {"state": body.status}
            meta["sync_started"] = now if body.status == "syncing" else None
            state.conn.execute("UPDATE ipod_sightings SET metadata=?, last_seen=? WHERE signature=?",
                               (json.dumps(meta), now, sig))
        if ip and body.status == "syncing":
            _activity(ip["user_id"], ip["id"], "sync", f"Sync of {ip['name']} started")
        elif ip and body.status in ("unmounting", "safe", "removed"):
            pass                                  # live state only; the result is already in
        elif ip and body.status == "dryrun":      # a look, not a sync: nothing on the iPod changed
            _activity(ip["user_id"], ip["id"], "sync", body.message, {"status": "dryrun"})
        elif ip:
            state.conn.execute("UPDATE ipods SET last_sync=?, last_status=? WHERE id=?",
                               (now, f"{body.status}: {body.message}"[:300], ip["id"]))
            added = _settle_sync(ip) if body.status in ("ok", "warning") else {}
            _activity(ip["user_id"], ip["id"], "sync", body.message, body.stats | added | {"status": body.status})
        state.conn.commit()
    return {"ok": True}
