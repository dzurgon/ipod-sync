"""
Aquaria Music Manager — FastAPI backend.

Engine: scan → index → the Library projections + smart search + playlist resolution.
Browse/stream/download the library, per-user public/private playlists mirrored to
.m3u files, folder artwork, accounts (accounts.py) and iPod sync profiles + the host
sync API (ipods.py). Guests can read; writes need a logged-in user.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import threading
import time
import urllib.parse
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import accounts, blurbs, config, files, folder_art, indexer, ipods, library, moves, nucos, playlists, plays, state
from .accounts import current_user, require_user
from .indexer import IMAGE_EXTS

conn = state.conn
write_lock = state.write_lock

STATIC = Path(__file__).parent / "static"


def _scan_and_sync() -> dict:
    with write_lock:
        summary = indexer.scan(conn, config.MUSIC_ROOT)
        owner = playlists.ensure_user(conn, config.DEFAULT_USER)
        summary["playlists"] = playlists.sync_dir(conn, config.PLAYLIST_DIR, owner)
        files.reresolve(conn)
    return summary


def _autoscan(stop: threading.Event) -> None:
    """Rescan when the music folder changed on disk — whoever changed it (Files, Syncthing,
    Finder, a torrent client) — so Library always matches what Files shows."""
    while not stop.wait(config.AUTOSCAN_SECS):
        try:
            if indexer.LAST_FP is not None and indexer.fingerprint(config.MUSIC_ROOT) != indexer.LAST_FP:
                _scan_and_sync()
        except Exception as e:                          # never let the loop die
            print(f"autoscan: {e}", flush=True)


# Sends recorded plays to nucOS in the background (idle without NUCOS_URL / NUCOS_TOKEN).
NUCOS: nucos.Worker | None = None


@asynccontextmanager
async def lifespan(_app):
    global NUCOS
    # Index in the background so the server is reachable immediately on boot.
    threading.Thread(target=_scan_and_sync, daemon=True).start()
    worker = NUCOS = nucos.Worker(conn, write_lock)
    worker.start()
    stop = threading.Event()
    if config.AUTOSCAN_SECS > 0:
        threading.Thread(target=_autoscan, args=(stop,), daemon=True).start()
    yield
    stop.set()
    worker.stop()


app = FastAPI(title="Aquaria Music Manager", version="0.4.0", lifespan=lifespan)
app.include_router(accounts.router)
app.include_router(ipods.router)
app.include_router(files.router)


# ── Library ──────────────────────────────────────────────────────────────────

@app.get("/api/library")
def get_library(view: str = Query("artist", pattern="^(genre|artist|all_albums)$")):
    if view == "genre":
        data = library.view_genre(conn)
    elif view == "all_albums":
        data = library.view_all_albums(conn)
    else:
        data = library.view_artist(conn)
    return {"view": view, "items": data}


@app.get("/api/album")
def get_album(folder: str):
    folder = library.album_folder(conn, folder)      # renamed / moved since that link was made?
    tracks = library.album_tracks(conn, folder)
    if not tracks:
        raise HTTPException(404, "album not found")
    first = tracks[0]
    return {
        "folder": folder,
        "album": first["album"], "artist": first["artist"],
        "year": first["year"], "genre": first["genre"],
        "tracks": tracks,
    }


@app.get("/api/search")
def get_search(q: str, limit: int = 50):
    return library.search(conn, q, limit)


@app.get("/api/stats")
def get_stats():
    row = conn.execute(
        "SELECT COUNT(*) n, COUNT(DISTINCT artist_key) a, "
        "COUNT(DISTINCT artist_key||album_key) al, COUNT(DISTINCT genre) g FROM tracks"
    ).fetchone()
    return {"tracks": row["n"], "artists": row["a"], "albums": row["al"], "genres": row["g"],
            "version": indexer.VERSION}       # changes whenever the library is rescanned


# ── Media (audio + art) ──────────────────────────────────────────────────────

def _music_file(rel_path: str) -> Path:
    """A library file — by its current path, or one it had before a rename / move."""
    for rel in (rel_path, moves.current_path(conn, rel_path)):
        f = (config.MUSIC_ROOT / rel).resolve()
        if config.MUSIC_ROOT.resolve() in f.parents and f.is_file():
            return f
    raise HTTPException(404)


def _attachment(filename: str) -> dict:
    ascii_name = filename.encode("ascii", "replace").decode().replace('"', "'")
    return {"Content-Disposition": f'attachment; filename="{ascii_name}"; '
                                   f"filename*=UTF-8''{urllib.parse.quote(filename)}"}


def _image(request: Request, f: Path) -> Response:
    """Artwork can be replaced in place under the same name, so make browsers revalidate
    it every time (a cheap 304 while unchanged) instead of guessing freshness from age."""
    st = f.stat()
    etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if etag in request.headers.get("if-none-match", ""):
        return Response(status_code=304, headers=headers)
    return FileResponse(f, headers=headers)


# Real audio types: browsers decide what <audio> can play from these, and some refuse
# application/octet-stream outright.
AUDIO_TYPES = {".flac": "audio/flac", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".mp4": "audio/mp4",
               ".aac": "audio/aac", ".ogg": "audio/ogg", ".opus": "audio/ogg", ".wav": "audio/wav",
               ".aiff": "audio/aiff", ".aif": "audio/aiff", ".wma": "audio/x-ms-wma"}


@app.get("/media/{rel_path:path}")
def media(rel_path: str, request: Request):
    f = _music_file(rel_path)
    if f.suffix.lower() in IMAGE_EXTS:
        return _image(request, f)
    return FileResponse(f, media_type=AUDIO_TYPES.get(f.suffix.lower()))


_convert_locks: dict[str, threading.Lock] = {}
_convert_guard = threading.Lock()


def _evict_cache(keep: Path) -> None:
    files = sorted(config.CACHE_DIR.glob("*.flac"), key=lambda p: p.stat().st_mtime)
    total = sum(p.stat().st_size for p in files)
    for p in files:
        if total <= config.CACHE_MAX_BYTES:
            break
        if p != keep:
            total -= p.stat().st_size
            p.unlink(missing_ok=True)


@app.get("/stream/{rel_path:path}")
def stream(rel_path: str):
    """The track converted to FLAC, for formats the browser can't decode (AIFF in
    Chrome/Firefox, Apple Lossless .m4a). Converted whole (~0.2 s a track) and cached, so
    the browser sees the real length and can seek — a live pipe has neither."""
    f = _music_file(rel_path)
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise HTTPException(501, "ffmpeg isn't installed on the server")
    st = f.stat()
    key = hashlib.sha1(f"{rel_path}\0{st.st_mtime_ns}\0{st.st_size}".encode()).hexdigest()
    out = config.CACHE_DIR / f"{key}.flac"
    with _convert_guard:
        lock = _convert_locks.setdefault(key, threading.Lock())
    with lock:                                     # one conversion per track at a time
        if not out.exists():
            config.CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = out.with_suffix(".part")
            r = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(f), "-map", "0:a:0",
                                "-c:a", "flac", "-compression_level", "0", "-f", "flac", str(tmp)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=300)
            if r.returncode:
                tmp.unlink(missing_ok=True)
                raise HTTPException(500, "couldn't convert: " + r.stderr.decode(errors="replace")[-200:])
            tmp.replace(out)
            _evict_cache(keep=out)
        else:
            out.touch()                            # recently played stays cached
    return FileResponse(out, media_type="audio/flac")


@app.get("/art/{folder:path}")
def art(folder: str, request: Request):
    root = config.MUSIC_ROOT.resolve()
    d = (root / folder).resolve()
    if not d.is_dir():                               # renamed / moved since that link was made
        d = (root / moves.current_path(conn, folder)).resolve()
    p = folder_art.album_cover(d) if root in d.parents else None
    if not p:
        raise HTTPException(404, "no art")
    return _image(request, p)


# ── Downloads ────────────────────────────────────────────────────────────────

class _Sink:
    """Write-only buffer that zipfile streams into; drained after every chunk."""
    def __init__(self):
        self.buf = bytearray()

    def write(self, b):
        self.buf += b
        return len(b)

    def flush(self):
        pass

    def drain(self) -> bytes:
        out = bytes(self.buf)
        self.buf.clear()
        return out


def _zip_stream(entries: list[tuple[Path, str]], extra: dict[str, str] | None = None):
    """Stream a STORED (uncompressed — FLAC doesn't compress) zip without temp files."""
    sink = _Sink()
    with zipfile.ZipFile(sink, "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
        for src, arcname in entries:
            zi = zipfile.ZipInfo.from_file(src, arcname)
            with open(src, "rb") as f, zf.open(zi, "w", force_zip64=True) as w:
                while chunk := f.read(1 << 20):
                    w.write(chunk)
                    yield sink.drain()
        for arcname, text in (extra or {}).items():
            zf.writestr(arcname, text)
    yield sink.drain()


def _zip_response(name: str, entries, extra=None) -> StreamingResponse:
    return StreamingResponse(_zip_stream(entries, extra), media_type="application/zip",
                             headers=_attachment(f"{name}.zip"))


@app.get("/download/track/{rel_path:path}")
def download_track(rel_path: str):
    f = _music_file(rel_path)
    return FileResponse(f, headers=_attachment(f.name))


@app.get("/download/album")
def download_album(folder: str):
    tracks = library.album_tracks(conn, library.album_folder(conn, folder))
    if not tracks:
        raise HTTPException(404, "album not found")
    album_dir = _music_file(tracks[0]["rel_path"]).parent
    # Every file in the folder (tracks + cover art etc.), flat under one top dir.
    t = tracks[0]
    top = f'{t["artist"] or "Unknown Artist"} - {t["album"]}' + (f' ({t["year"]})' if t["year"] else "")
    entries = [(p, f"{top}/{p.name}") for p in sorted(album_dir.iterdir()) if p.is_file()]
    return _zip_response(top, entries)


@app.get("/download/folder", dependencies=[Depends(files.require_owner)])
def download_folder(path: str):
    """Any library folder as a zip, its tree kept under the folder's name (Files view)."""
    d = files._path(path)
    if not d.is_dir() or d == config.MUSIC_ROOT.resolve():
        raise HTTPException(400, "pick a folder inside the library")
    entries = [(p, f"{d.name}/{p.relative_to(d).as_posix()}") for p in sorted(d.rglob("*"))
               if p.is_file() and not any(part.startswith(".") for part in p.relative_to(d).parts)]
    return _zip_response(d.name, entries)


@app.get("/download/playlist/{playlist_id}")
def download_playlist(playlist_id: int, user: dict | None = Depends(current_user)):
    pl = playlists.get_playlist(conn, playlist_id, user and user["id"])
    if not pl:
        raise HTTPException(404, "playlist not found")
    entries, m3u = [], ["#EXTM3U"]
    found = [i for i in pl["items"] if i["rel_path"]]
    width = max(2, len(str(len(found))))
    for n, it in enumerate(found, 1):
        try:
            src = _music_file(it["rel_path"])
        except HTTPException:
            continue
        name = f'{n:0{width}d} - {it["artist"]} - {it["title"]}{src.suffix}'.replace("/", "_")
        entries.append((src, f'{pl["name"]}/{name}'))
        m3u.append(name)
    return _zip_response(pl["name"], entries,
                         {f'{pl["name"]}/{pl["name"]}.m3u': "\n".join(m3u) + "\n"})


# ── Playlists ────────────────────────────────────────────────────────────────

class NewPlaylist(BaseModel):
    name: str
    is_public: bool = True


class PlaylistPatch(BaseModel):
    is_public: bool | None = None
    about: str | None = None          # the owner's own "About" text; "" clears it


class AddTracks(BaseModel):
    rel_paths: list[str] = []
    folder: str | None = None        # add a whole album


class MoveItem(BaseModel):
    delta: int


def _viewer_id(user: dict | None) -> int | None:
    return user["id"] if user else None


def _own_playlist(playlist_id: int, user: dict) -> dict:
    pl = playlists.get_playlist(conn, playlist_id, user["id"])
    if not pl:
        raise HTTPException(404, "playlist not found")
    if not pl["is_mine"]:
        raise HTTPException(403, "only the playlist's owner can change it")
    return pl


@app.get("/api/playlists")
def list_playlists(user: dict | None = Depends(current_user)):
    return {"playlists": playlists.list_playlists(conn, _viewer_id(user))}


@app.post("/api/playlists")
def create_playlist(body: NewPlaylist, user: dict = Depends(require_user)):
    with write_lock:
        try:
            pid = playlists.create_playlist(conn, config.PLAYLIST_DIR, user["id"], body.name,
                                            is_public=body.is_public)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except FileExistsError as e:
            raise HTTPException(409, str(e))
    return playlists.get_playlist(conn, pid, user["id"])


class Like(BaseModel):
    rel_path: str
    liked: bool


@app.get("/api/liked")
def get_liked(user: dict | None = Depends(current_user)):
    """The viewer's liked tracks (the ♥ in the player): their "Liked" playlist."""
    if not user:
        return {"rel_paths": [], "playlist_id": None}
    return {"rel_paths": playlists.liked_paths(conn, user["id"]),
            "playlist_id": playlists.liked_playlist(conn, config.PLAYLIST_DIR, user["id"])}


@app.put("/api/liked")
def put_liked(body: Like, user: dict = Depends(require_user)):
    with write_lock:
        try:
            pid = playlists.set_liked(conn, config.PLAYLIST_DIR, user["id"], body.rel_path, body.liked)
        except KeyError:
            raise HTTPException(404, "track not found")
    return {"liked": body.liked, "playlist_id": pid}


@app.get("/api/playlists/{playlist_id}")
def get_playlist(playlist_id: int, user: dict | None = Depends(current_user)):
    pl = playlists.get_playlist(conn, playlist_id, _viewer_id(user))
    if not pl:
        raise HTTPException(404, "playlist not found")
    return pl


@app.patch("/api/playlists/{playlist_id}")
def patch_playlist(playlist_id: int, body: PlaylistPatch, user: dict = Depends(require_user)):
    _own_playlist(playlist_id, user)
    with write_lock:
        if body.is_public is not None:
            playlists.set_public(conn, playlist_id, body.is_public)
        if body.about is not None:
            playlists.set_about(conn, playlist_id, body.about)
    return playlists.get_playlist(conn, playlist_id, user["id"])


@app.post("/api/playlists/{playlist_id}/tracks")
def add_tracks(playlist_id: int, body: AddTracks, user: dict = Depends(require_user)):
    _own_playlist(playlist_id, user)
    rels = list(body.rel_paths)
    if body.folder:
        rels += [t["rel_path"] for t in library.album_tracks(conn, library.album_folder(conn, body.folder))]
    with write_lock:
        added = playlists.add_tracks(conn, playlist_id, rels)
    return {"added": added}


@app.delete("/api/playlists/{playlist_id}/items/{item_id}")
def remove_item(playlist_id: int, item_id: int, user: dict = Depends(require_user)):
    _own_playlist(playlist_id, user)
    with write_lock:
        playlists.remove_item(conn, playlist_id, item_id)
    return {"ok": True}


@app.post("/api/playlists/{playlist_id}/items/{item_id}/move")
def move_item(playlist_id: int, item_id: int, body: MoveItem, user: dict = Depends(require_user)):
    _own_playlist(playlist_id, user)
    with write_lock:
        playlists.move_item(conn, playlist_id, item_id, body.delta)
    return {"ok": True}


@app.delete("/api/playlists/{playlist_id}")
def delete_playlist(playlist_id: int, user: dict = Depends(require_user)):
    _own_playlist(playlist_id, user)
    with write_lock:
        playlists.delete_playlist(conn, playlist_id)
        (config.COVERS_DIR / f"{playlist_id}.jpg").unlink(missing_ok=True)
    return {"ok": True}


# ── Playlist covers (<COVERS_DIR>/<id>.jpg; synced to iPods next to the .m3u) ──

@app.post("/api/playlists/{playlist_id}/cover")
async def set_playlist_cover(playlist_id: int, file: UploadFile = File(...),
                             user: dict = Depends(require_user)):
    _own_playlist(playlist_id, user)
    try:
        jpeg = folder_art.to_jpeg(await file.read(folder_art.MAX_BYTES + 1))
    except ValueError as e:
        raise HTTPException(400, str(e))
    config.COVERS_DIR.mkdir(parents=True, exist_ok=True)
    f = config.COVERS_DIR / f"{playlist_id}.jpg"
    with write_lock:
        tmp = f.with_suffix(".tmp")
        tmp.write_bytes(jpeg)
        tmp.replace(f)
        conn.execute("UPDATE playlists SET cover=? WHERE id=?", (f.stat().st_mtime, playlist_id))
        conn.commit()
    return playlists.get_playlist(conn, playlist_id, user["id"])


@app.delete("/api/playlists/{playlist_id}/cover")
def remove_playlist_cover(playlist_id: int, user: dict = Depends(require_user)):
    _own_playlist(playlist_id, user)
    with write_lock:
        (config.COVERS_DIR / f"{playlist_id}.jpg").unlink(missing_ok=True)
        conn.execute("UPDATE playlists SET cover=NULL WHERE id=?", (playlist_id,))
        conn.commit()
    return playlists.get_playlist(conn, playlist_id, user["id"])


@app.get("/playlist-cover/{playlist_id}")
def playlist_cover(playlist_id: int, request: Request, user: dict | None = Depends(current_user)):
    f = config.COVERS_DIR / f"{playlist_id}.jpg"
    if not playlists.get_playlist(conn, playlist_id, _viewer_id(user)) or not f.is_file():
        raise HTTPException(404, "no cover")
    return _image(request, f)


# ── Folder artwork (genre buckets + artist folders) ──────────────────────────
# Stored in the tree as <folder>/<folder name>.<jpg|png|webp>.

class FolderRef(BaseModel):
    rel_dir: str


@app.get("/api/folder-art")
def folder_art_list():
    # Pick up artwork added on disk since the last scan; skip if a scan holds the lock.
    if write_lock.acquire(blocking=False):
        try:
            indexer.refresh_folder_images(conn, config.MUSIC_ROOT)
        finally:
            write_lock.release()
    return {
        "genres": [dict(r) for r in conn.execute(
            "SELECT rel_dir, genre, image FROM genre_folders ORDER BY rel_dir")],
        "artists": [dict(r) for r in conn.execute(
            "SELECT rel_dir, artist_key, artist, image FROM artist_folders ORDER BY artist_key")],
        "albums_missing": folder_art.missing_album_covers(conn, config.MUSIC_ROOT),
    }


@app.post("/api/folder-art/fetch", dependencies=[Depends(require_user)])
def folder_art_fetch(body: FolderRef):
    body.rel_dir = moves.resolve(conn, body.rel_dir.strip("/")) or body.rel_dir   # renamed since?
    if (folder_art.kind_of(conn, body.rel_dir) or ("",))[0] == "album":
        try:
            got = folder_art.fetch_album(conn, config.MUSIC_ROOT, body.rel_dir)
        except FileNotFoundError:
            raise HTTPException(404, "not an album folder")
        except OSError as e:
            raise HTTPException(502, f"lookup failed: {e}")
        if not got:
            raise HTTPException(404, "no embedded artwork and no exact match online — upload one instead")
        return {"image": got[0], "source": got[1]}
    try:
        with write_lock:
            img = folder_art.fetch_one(conn, config.MUSIC_ROOT, body.rel_dir)
    except FileNotFoundError:
        raise HTTPException(404, "not a genre or artist folder")
    except OSError as e:
        raise HTTPException(502, f"lookup failed: {e}")
    if not img:
        raise HTTPException(404, "no exact match with artwork online — upload one instead")
    return {"image": img}


@app.post("/api/folder-art/fetch-missing", dependencies=[Depends(require_user)])
def folder_art_fetch_missing():
    return folder_art.start_fetch_missing(conn, config.MUSIC_ROOT, write_lock)


@app.get("/api/folder-art/fetch-missing")
def folder_art_fetch_status():
    return folder_art.JOB


@app.post("/api/folder-art/upload", dependencies=[Depends(require_user)])
async def folder_art_upload(rel_dir: str = Form(...), file: UploadFile = File(...)):
    """Genre/artist folders -> <Folder>/<Folder>.<ext>; album folders -> cover.jpg."""
    data = await file.read(folder_art.MAX_BYTES + 1)
    found = folder_art.kind_of(conn, rel_dir)
    if not found:
        raise HTTPException(404, "not a genre, artist or album folder")
    try:
        with write_lock:
            if found[0] == "album":
                img = folder_art.save_cover(config.MUSIC_ROOT, rel_dir, data)
            else:
                folder_art.save_image(config.MUSIC_ROOT, rel_dir, data)
                img = folder_art.record(conn, config.MUSIC_ROOT, rel_dir)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except FileNotFoundError:
        raise HTTPException(404, "not a genre, artist or album folder")
    return {"image": img}


# ── nucOS (the Listening habit) and the plays it's fed from ───────────────────

def _nucos_user(user: dict) -> dict:
    if user["username"].casefold() != config.NUCOS_USER.casefold():
        raise HTTPException(403, f"nucOS is connected for {config.NUCOS_USER}")
    return user


@app.get("/api/nucos")
def nucos_status(user: dict = Depends(require_user)):
    if user["username"].casefold() != config.NUCOS_USER.casefold():
        return {"mine": False, "user": config.NUCOS_USER}
    n = conn.execute("SELECT COUNT(*), MIN(ts) FROM plays WHERE user_id=?", (user["id"],)).fetchone()
    return nucos.status(conn) | {"mine": True, "backfill": plays.BACKFILL, "plays": n[0],
                                 "plays_since": n[1], "lastfm_user": user["lastfm_user"]}


@app.post("/api/nucos/test")
def nucos_test(user: dict = Depends(require_user)):
    """Ask nucOS which habit the token feeds (GET /me)."""
    _nucos_user(user)
    client = nucos.make_client()
    if not client:
        return {"ok": False, "message": nucos.MSG_NOT_CONNECTED}
    try:
        me = client.me()
    except nucos.NucosError as e:
        return {"ok": False, "message": str(e)}
    if NUCOS:
        NUCOS.wake(force=True)                   # a fixed token: resume sending now
    return {"ok": True, "message": nucos.describe_me(me), "me": me}


@app.post("/api/nucos/send")
def nucos_send(user: dict = Depends(require_user)):
    _nucos_user(user)
    if NUCOS:
        NUCOS.wake(force=True)
    return {"ok": True}


class Backfill(BaseModel):
    days: int = 30


@app.post("/api/nucos/backfill")
def nucos_backfill(body: Backfill, user: dict = Depends(require_user)):
    """Import the last `days` of this user's Last.fm scrobbles as plays (safe to repeat)."""
    _nucos_user(user)
    if not user["lastfm_user"] or not config.LASTFM_API_KEY:
        raise HTTPException(409, "connect Last.fm on your profile first")
    days = max(1, min(body.days, 365))
    with write_lock:
        if plays.BACKFILL["running"]:
            return plays.BACKFILL
        plays.BACKFILL.update(running=True, days=days, pages=0, seen=0, recorded=0, duplicates=0,
                              error=None, finished=None)

    def run():
        try:
            plays.backfill_lastfm(conn, write_lock, user["id"], user["lastfm_user"], days,
                                  on_page=plays.BACKFILL.update)
        except Exception as e:
            plays.BACKFILL["error"] = str(e)[:300]
        finally:
            plays.BACKFILL.update(running=False, finished=time.time())
            if NUCOS:
                NUCOS.wake()
    threading.Thread(target=run, daemon=True).start()
    return plays.BACKFILL


@app.get("/api/plays")
def my_plays(limit: int = 50, before: int | None = None, user: dict = Depends(require_user)):
    """History: the viewer's plays (web player, iPod, Last.fm backfill), newest first; `before`
    (a play's ts) pages back."""
    return {"plays": plays.recent(conn, user["id"], max(1, min(limit, 500)), before)}


# ── Moving / renaming library folders ─────────────────────────────────────────

class MoveFolder(BaseModel):
    src: str
    dst: str


@app.post("/api/library/move", dependencies=[Depends(files.require_owner)])
def move_folder(body: MoveFolder):
    """Rename or move an album / artist / genre folder. Playlists that point into it are
    rewritten (lines and .m3u files); old paths keep resolving (moves.current_path)."""
    with write_lock:
        try:
            r = moves.move(conn, config.MUSIC_ROOT, body.src, body.dst)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except OSError as e:
            raise HTTPException(500, f"couldn't move it: {e}")
        indexer.scan(conn, config.MUSIC_ROOT)      # artist / album names follow the new folder names
    return r | {"message": moves.describe(r)}


# ── "About" blurbs ───────────────────────────────────────────────────────────

def _blurb_subject(kind: str, folder: str, name: str) -> tuple[str, str, str]:
    """(cache key, album, artist) for an album folder or an artist name."""
    if kind == "album":
        tracks = library.album_tracks(conn, library.album_folder(conn, folder))
        if not tracks:
            raise HTTPException(404, "album not found")
        t = tracks[0]
        album, artist = blurbs.clean_title(t["album"] or ""), t["artist"] or ""
        return f"{indexer.norm_key(artist)}|{indexer.norm_key(album)}", album, artist
    if not name.strip():
        raise HTTPException(400, "which artist?")
    return indexer.norm_key(name), "", name.strip()


@app.get("/api/blurb")
def get_blurb(kind: str = Query(..., pattern="^(album|artist)$"), folder: str = "", name: str = "",
              refresh: bool = False, user: dict | None = Depends(current_user)):
    """About text for an album (folder=…) or artist (name=…): cached, else looked up now."""
    key, album, artist = _blurb_subject(kind, folder, name)
    row = blurbs.cached(conn, kind, key)
    may_refresh = refresh and user and user["username"].casefold() == config.DEFAULT_USER.casefold()
    if may_refresh or not blurbs.fresh(row):
        try:
            hit = blurbs.lookup(kind, album, artist)             # network, outside the lock
        except blurbs.Unavailable:
            return blurbs.as_json(row) | {"kind": kind, "key": key, "unavailable": True} | _artist_photo(kind, key)
        with write_lock:
            blurbs.store(conn, kind, key, hit)
        row = blurbs.cached(conn, kind, key)
    return blurbs.as_json(row) | {"kind": kind, "key": key} | _artist_photo(kind, key)


def _artist_photo(kind: str, key: str) -> dict:
    """The artist folder's photo (library path), for the card's picture."""
    if kind != "artist":
        return {}
    r = conn.execute("SELECT image FROM artist_folders WHERE artist_key=? AND image IS NOT NULL "
                     "ORDER BY rel_dir LIMIT 1", (key,)).fetchone()
    return {"image": r["image"] if r else None}


class HideBlurb(BaseModel):
    kind: str
    key: str


@app.post("/api/blurb/hide", dependencies=[Depends(files.require_owner)])
def hide_blurb(body: HideBlurb):
    """That's the wrong album / artist: hide it for good (Refresh fetches again)."""
    with write_lock:
        conn.execute("UPDATE blurbs SET hidden=1 WHERE kind=? AND key=?", (body.kind, body.key))
        conn.commit()
    return {"ok": True}


@app.get("/api/moved")
def where_now(path: str):
    """Where a library path is now (it may have been renamed or moved), or 404."""
    now = moves.resolve(conn, path.strip("/"))
    if now is None:
        raise HTTPException(404, "not in the library")
    return {"path": now, "moved": now != path.strip("/")}


# ── Scan ─────────────────────────────────────────────────────────────────────

@app.post("/api/scan", dependencies=[Depends(require_user)])
def rescan():
    return _scan_and_sync()


# ── Frontend (single-file UI) ────────────────────────────────────────────────

app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(STATIC / "favicon.ico", media_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=86400"})


# iOS asks the site root for these when the page it's saving lacks <link rel="apple-touch-icon">
# (e.g. a tab opened before the tag existed) and otherwise draws a letter tile.
@app.get("/apple-touch-icon.png", include_in_schema=False)
@app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
def apple_touch_icon():
    return FileResponse(STATIC / "apple-touch-icon.png", media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC / "index.html").read_text()


# Page URLs (/album/<folder>, /artist/<name>, /user/<name>, /playlist/<id>, …) are
# routed client-side; the server answers each with the same single-page app.
PAGES = ("library", "artists", "albums", "artist", "album", "playlists", "playlist",
         "activity", "ipod", "user", "users", "login", "signup", "search", "files", "history")
for _page in PAGES:
    app.add_api_route(f"/{_page}", index, response_class=HTMLResponse, include_in_schema=False)
    app.add_api_route(f"/{_page}/{{rest:path}}", index, response_class=HTMLResponse,
                      include_in_schema=False)


@app.get("/healthz")
def healthz():
    return {"ok": True, "music_root": str(config.MUSIC_ROOT),
            "exists": config.MUSIC_ROOT.exists()}
