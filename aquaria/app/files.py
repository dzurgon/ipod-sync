"""
Files: the music folder as files, for the library owner — browse, rename, move, make
folders, upload, and delete to a trash that can be restored. A Finder for the server.

Renames and moves go through moves.move, so playlists follow and an iPod's next sync renames
its copy instead of recopying. Deleting moves things to TRASH_DIR (outside the music folder,
so nothing in it is indexed or synced); restoring puts them back and playlists that pointed
at them find them again. Trash older than TRASH_DAYS is emptied when the trash is listed.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import time
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import accounts, config, indexer, moves, playlists, state
from .indexer import IMAGE_EXTS
from .parser import album_folder_of, is_audio

router = APIRouter()


def require_owner(user: dict = Depends(accounts.require_user)) -> dict:
    """Only the library's owner (AQUARIA_DEFAULT_USER) may touch its files."""
    if user["username"].casefold() != config.DEFAULT_USER.casefold():
        raise HTTPException(403, "only the library's owner can manage its files")
    return user


OWNER = [Depends(require_owner)]


def _clean(rel: str) -> str:
    return (rel or "").strip().strip("/")


def _path(rel: str, must_exist: bool = True) -> Path:
    """Absolute path for library-relative `rel`, refusing anything outside the music folder."""
    root = config.MUSIC_ROOT.resolve()
    rel = _clean(rel)
    if any(p in (".", "..") for p in rel.split("/")):
        raise HTTPException(400, "bad path")
    p = (root / rel).resolve() if rel else root
    if p != root and root not in p.parents:
        raise HTTPException(400, "that's outside the music folder")
    if must_exist and not p.exists():
        raise HTTPException(404, f"“{rel}” isn't there any more")
    return p


def _kind(name: str) -> str:
    low = name.lower()
    if is_audio(name):
        return "audio"
    if low.endswith(IMAGE_EXTS):
        return "image"
    if low.endswith((".m3u", ".m3u8", ".cue", ".log", ".txt", ".nfo", ".md")):
        return "text"
    return "other"


def _visible(p: Path) -> bool:
    return not p.name.startswith(".")


def _refresh() -> None:
    """Re-index after a change and let playlist lines find tracks that came back."""
    indexer.scan(state.conn, config.MUSIC_ROOT)
    reresolve(state.conn)


def reresolve(conn) -> int:
    """Point unresolved playlist lines at tracks that exist again (e.g. restored from trash)."""
    n = 0
    for it in conn.execute("SELECT id, raw_line FROM playlist_items WHERE track_id IS NULL").fetchall():
        tid, flag = playlists.resolve_line(conn, moves.current_path(conn, it["raw_line"]))
        if tid:
            conn.execute("UPDATE playlist_items SET track_id=?, resolved=? WHERE id=?", (tid, flag, it["id"]))
            n += 1
    conn.commit()
    return n


# ── Browse ───────────────────────────────────────────────────────────────────

@router.get("/api/files", dependencies=OWNER)
def list_dir(path: str = ""):
    if _clean(path) and not _path(path, must_exist=False).exists():
        path = moves.current_path(state.conn, _clean(path))      # renamed / moved since
    d = _path(path)
    if not d.is_dir():
        raise HTTPException(400, "that's a file, not a folder")
    rel = _clean(path)
    dirs, files = [], []
    for p in d.iterdir():
        if not _visible(p):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        if p.is_dir():
            try:
                items = sum(1 for c in p.iterdir() if _visible(c))
            except OSError:
                items = None
            dirs.append({"name": p.name, "items": items, "mtime": st.st_mtime})
        else:
            files.append({"name": p.name, "size": st.st_size, "mtime": st.st_mtime, "kind": _kind(p.name)})
    prefix = rel + "/" if rel else ""
    known = {r["rel_path"]: dict(r) for r in state.conn.execute(
        "SELECT rel_path, title, artist, album FROM tracks WHERE substr(rel_path, 1, length(:p)) = :p "
        "AND instr(substr(rel_path, length(:p) + 1), '/') = 0", {"p": prefix})}
    for f in files:
        f["track"] = known.get(prefix + f["name"])         # indexed → playable from here
    key = lambda e: e["name"].casefold()
    dirs.sort(key=key)
    files.sort(key=key)
    # The album this folder is (or is a disc of) — for "Open album"; None for artist/genre folders.
    one = state.conn.execute("SELECT rel_path FROM tracks WHERE substr(rel_path, 1, length(:a) + 1) = :a || '/' "
                             "LIMIT 1", {"a": rel}).fetchone() if rel else None
    af = album_folder_of(one["rel_path"]) if one else None
    album = af if af and (af == rel or rel.startswith(af + "/")) else None
    du = shutil.disk_usage(d)
    return {"path": rel, "dirs": dirs, "files": files, "album": album,
            "disk": {"free": du.free, "total": du.total}}


@router.get("/api/files/raw", dependencies=OWNER)
def raw(path: str, download: bool = False):
    """A file as-is: inline for previews, or as an attachment."""
    p = _path(path)
    if not p.is_file():
        raise HTTPException(400, "that's a folder")
    return FileResponse(p, filename=p.name, content_disposition_type="attachment" if download else "inline")


# ── Rename / move / new folder ───────────────────────────────────────────────

class Move(BaseModel):
    src: str
    dst: str


class Moves(BaseModel):
    moves: list[Move]


@router.post("/api/files/move", dependencies=OWNER)
def move_items(body: Moves):
    """Rename or move files and folders (each src → dst, library-relative). Playlists follow.
    Returns totals for the toast; items that couldn't move are listed under `failed`."""
    if not body.moves:
        raise HTTPException(400, "nothing to move")
    done, failed, tracks, refs, pids = [], [], 0, 0, set()
    with state.write_lock:
        for m in body.moves:
            if not _clean(m.src):
                failed.append({"src": m.src, "error": "the music folder itself can't move"})
                continue
            try:
                r = moves.move(state.conn, config.MUSIC_ROOT, m.src, m.dst, tidy=False)
            except (ValueError, OSError) as e:
                failed.append({"src": m.src, "error": str(e)})
                continue
            done.append({"from": r["from"], "to": r["to"]})
            tracks += r["tracks"]
            refs += r["references"]
            pids.update(r["playlist_ids"])
        if done:
            _refresh()
        files = sum(1 for pid in pids if state.conn.execute(
            "SELECT file_path FROM playlists WHERE id=?", (pid,)).fetchone()["file_path"])
    summary = {"to": done[0]["to"] if done else "", "tracks": tracks, "references": refs,
               "playlists": len(pids), "files": files}
    if len(done) > 1:
        summary["count"] = len(done)
    message = moves.describe(summary) if done else ""
    if failed:
        message = (message + " · " if message else "") + "; ".join(
            f"couldn't move “{Path(f['src']).name}”: {f['error']}" for f in failed)
    if not done:
        raise HTTPException(400, message)
    return summary | {"moved": done, "failed": failed, "message": message}


class NewFolder(BaseModel):
    path: str


@router.post("/api/files/mkdir", dependencies=OWNER)
def make_folder(body: NewFolder):
    rel = _clean(body.path)
    err = moves.check_path(rel)
    if err:
        raise HTTPException(400, err)
    p = _path(rel, must_exist=False)
    if p.exists():
        raise HTTPException(400, f"“{p.name}” already exists")
    if not p.parent.is_dir():
        raise HTTPException(400, "its parent folder isn't there")
    p.mkdir()
    return {"path": rel, "message": f"Made folder “{p.name}”"}


# ── Upload ───────────────────────────────────────────────────────────────────

@router.put("/api/files/upload", dependencies=OWNER)
async def upload(request: Request, path: str, replace: bool = False, parents: bool = False):
    """Stream the request body into library path `path`: a new name in a folder that exists,
    or with `parents`, folders made as needed (dropping a whole album folder in).
    Written beside the target and renamed into place, so nobody sees half a file."""
    rel = _clean(path)
    err = moves.check_path(rel)
    if err:
        raise HTTPException(400, err)
    p = _path(rel, must_exist=False)
    if parents and not p.parent.exists():
        p.parent.mkdir(parents=True)
    if not p.parent.is_dir():
        raise HTTPException(400, "upload into a folder that exists")
    if p.is_dir() or (p.exists() and not replace):
        raise HTTPException(409, f"“{p.name}” already exists")
    part = p.with_name(f".{p.name}.{secrets.token_hex(3)}.part")
    size = 0
    try:
        with open(part, "wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
                size += len(chunk)
        os.replace(part, p)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return {"path": rel, "size": size}


@router.post("/api/files/refresh", dependencies=OWNER)
def refresh():
    """Re-index after a batch of uploads."""
    with state.write_lock:
        before = state.conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
        _refresh()
        after = state.conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
    return {"tracks": after, "added": max(0, after - before)}


# ── Trash ────────────────────────────────────────────────────────────────────

def _trash_dir() -> Path:
    config.TRASH_DIR.mkdir(parents=True, exist_ok=True)
    return config.TRASH_DIR


def _size(p: Path) -> int:
    if p.is_file():
        return p.stat().st_size
    return sum(f.stat().st_size for f in p.rglob("*") if f.is_file())


class Paths(BaseModel):
    paths: list[str]


@router.post("/api/files/trash", dependencies=OWNER)
def trash(body: Paths):
    """Move files/folders to the trash. Playlists keep their lines (shown as missing) and
    pick the tracks up again if they're restored."""
    conn = state.conn
    under = "(rel_path = :a OR substr(rel_path, 1, length(:a) + 1) = :a || '/')"
    names, ids, tracks, refs, pids = [], [], 0, 0, set()
    with state.write_lock:
        for rel in body.paths:
            rel = _clean(rel)
            if not rel:
                raise HTTPException(400, "the music folder itself can't be deleted")
            src = _path(rel)
            n = conn.execute(f"SELECT COUNT(*) FROM tracks WHERE {under}", {"a": rel}).fetchone()[0]
            hits = conn.execute(f"SELECT i.playlist_id FROM playlist_items i JOIN tracks t ON t.id = i.track_id "
                                f"WHERE {under.replace('rel_path', 't.rel_path')}", {"a": rel}).fetchall()
            tid = f"{int(time.time())}-{secrets.token_hex(3)}"
            box = _trash_dir() / tid
            box.mkdir()
            meta = {"id": tid, "path": rel, "name": src.name, "dir": src.is_dir(), "size": _size(src),
                    "tracks": n, "deleted_at": time.time()}
            (box / "meta.json").write_text(json.dumps(meta))
            try:
                shutil.move(str(src), str(box / src.name))
            except OSError as e:
                shutil.rmtree(box, ignore_errors=True)
                raise HTTPException(500, f"couldn't delete “{src.name}”: {e}")
            names.append(src.name)
            ids.append(tid)
            tracks += n
            refs += len(hits)
            pids.update(h[0] for h in hits)
        _refresh()
    what = f"“{names[0]}”" if len(names) == 1 else f"{len(names)} items"
    msg = f"Moved {what} to the trash" + (f" ({tracks} track{'s' * (tracks != 1)})" if tracks else "")
    if refs:
        msg += (f" — {refs} playlist reference{'s' * (refs != 1)} in {len(pids)} playlist"
                f"{'s' * (len(pids) != 1)} now show as missing; restore to bring them back")
    return {"trashed": len(names), "ids": ids, "tracks": tracks, "references": refs, "playlists": len(pids), "message": msg}


def _trash_items() -> list[dict]:
    out, cutoff = [], time.time() - config.TRASH_DAYS * 86400
    for box in _trash_dir().iterdir():
        try:
            meta = json.loads((box / "meta.json").read_text())
        except (OSError, ValueError):
            continue
        if meta["deleted_at"] < cutoff:
            shutil.rmtree(box, ignore_errors=True)
            continue
        out.append(meta)
    return sorted(out, key=lambda m: -m["deleted_at"])


@router.get("/api/files/trash", dependencies=OWNER)
def list_trash():
    items = _trash_items()
    return {"items": items, "size": sum(m["size"] for m in items), "days": config.TRASH_DAYS}


def _box(tid: str) -> Path:
    if not tid or "/" in tid or tid.startswith("."):
        raise HTTPException(400, "bad id")
    box = _trash_dir() / tid
    if not (box / "meta.json").is_file():
        raise HTTPException(404, "that's not in the trash any more")
    return box


@router.post("/api/files/trash/{tid}/restore", dependencies=OWNER)
def restore(tid: str):
    box = _box(tid)
    meta = json.loads((box / "meta.json").read_text())
    with state.write_lock:
        dst = _path(meta["path"], must_exist=False)
        if dst.exists():
            raise HTTPException(409, f"something is already at “{meta['path']}” — move it first")
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(box / meta["name"]), str(dst))
        shutil.rmtree(box, ignore_errors=True)
        before = state.conn.execute("SELECT COUNT(*) FROM playlist_items WHERE track_id IS NULL").fetchone()[0]
        _refresh()
        after = state.conn.execute("SELECT COUNT(*) FROM playlist_items WHERE track_id IS NULL").fetchone()[0]
    back = before - after
    parent = Path(meta["path"]).parent.as_posix()
    msg = f"Restored “{meta['name']}” to {'FLAC' if parent == '.' else parent}"
    if back:
        msg += f" — {back} playlist reference{'s' * (back != 1)} found {'it' if back == 1 else 'their tracks'} again"
    return {"path": meta["path"], "references": back, "message": msg}


@router.delete("/api/files/trash/{tid}", dependencies=OWNER)
def delete_forever(tid: str):
    box = _box(tid)
    shutil.rmtree(box)
    return {"ok": True}


@router.delete("/api/files/trash", dependencies=OWNER)
def empty_trash():
    items = _trash_items()
    for m in items:
        shutil.rmtree(_trash_dir() / m["id"], ignore_errors=True)
    return {"deleted": len(items), "message": f"Emptied the trash ({len(items)} item{'s' * (len(items) != 1)})"}
