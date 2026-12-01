"""
Moving and renaming library folders (albums, artist folders, genre buckets) from the web UI.

A move renames the folder on disk (os.rename: same files, same mtimes — so an iPod's next
sync renames them there too instead of copying them again), keeps every track's id (what
playlists point at), rewrites playlist lines and their .m3u files, and remembers the old
path in `path_moves`. Paths written before the move — a playlist made on the iPod, the iPod's
playback.log, an .m3u edited elsewhere — still resolve through current_path().

Callers hold state.write_lock.
"""

from __future__ import annotations

import os
import re
import time
from pathlib import Path, PurePosixPath

from . import config, playlists

# Characters the iPod's FAT32 can't store in a name, plus a trailing dot / space.
_BAD = re.compile(r'[\\:*?"<>|\x00-\x1f]')


def check_path(rel: str) -> str | None:
    """Why `rel` can't be a library folder path, or None if it's fine."""
    parts = rel.split("/")
    if not rel or rel.startswith("/") or any(p in ("", ".", "..") for p in parts):
        return "use a path like 0_ROCK/Artist/Album"
    for p in parts:
        if _BAD.search(p):
            return f"“{p}” has a character the iPod can't store (\\ : * ? \" < > |)"
        if p != p.rstrip(". "):
            return f"“{p}” can't end with a dot or space (the iPod can't store that)"
        if len(p.encode()) > 240:
            return f"“{p[:40]}…” is too long"
    return None


def _under(col: str) -> str:
    """SQL: col is :a or inside folder :a (no LIKE, so _ and % in names are literal)."""
    return f"({col} = :a OR substr({col}, 1, length(:a) + 1) = :a || '/')"


def current_path(conn, rel: str) -> str:
    """Where `rel` lives now, following recorded moves (longest matching old folder first)."""
    for _ in range(20):                                   # chains are collapsed on record; belt and braces
        row = conn.execute(
            "SELECT old, new FROM path_moves WHERE :p = old OR substr(:p, 1, length(old) + 1) = old || '/' "
            "ORDER BY length(old) DESC LIMIT 1", {"p": rel}).fetchone()
        if not row:
            return rel
        rel = row["new"] + rel[len(row["old"]):]
    return rel


def _record(conn, src: str, dst: str) -> None:
    """Remember src → dst. dst is a live path again, so forget moves *from* there (no loops),
    and re-point earlier moves that led into src at dst (no chains)."""
    conn.execute(f"DELETE FROM path_moves WHERE {_under('old')}", {"a": dst})
    conn.execute(f"UPDATE path_moves SET new = :b || substr(new, length(:a) + 1) WHERE {_under('new')}",
                 {"a": src, "b": dst})
    conn.execute("INSERT OR REPLACE INTO path_moves(old, new, moved_at) VALUES (?, ?, ?)", (src, dst, time.time()))


def _rename_folder_image(folder: Path, old_name: str) -> None:
    """An artist / genre folder's photo is <Folder>/<Folder name>.<ext>: renaming the folder
    renames that file too, or the photo would stop being found."""
    from .indexer import IMAGE_EXTS
    for p in folder.iterdir():
        if p.is_file() and p.stem.casefold() == old_name.casefold() and p.suffix.lower() in IMAGE_EXTS:
            target = p.with_name(folder.name + p.suffix)
            if not target.exists():
                os.rename(p, target)


def resolve(conn, rel: str) -> str | None:
    """`rel` if it's in the library, else where it moved to (if it's there), else None."""
    root = config.MUSIC_ROOT
    for cand in (rel, current_path(conn, rel)):
        if cand and (root / cand).exists():
            return cand
    return None


def move(conn, music_root: Path, src: str, dst: str, tidy: bool = True) -> dict:
    """Move/rename library folder (or single file) `src` to `dst`, both relative to the music
    root. Returns counts for the "N references in M playlists" toast. Raises ValueError.
    `tidy` removes the old parent folder if the move left it empty."""
    src, dst = src.strip().strip("/"), dst.strip().strip("/")
    err = check_path(dst)
    if err:
        raise ValueError(err)
    root = music_root.resolve()
    a, b = (root / src).resolve(), (root / dst).resolve()
    if root not in a.parents or not a.exists():
        raise ValueError("that isn't in the library")
    if src == dst:
        raise ValueError("that's already its name")
    if root not in b.parents:
        raise ValueError("the new place has to be inside the library")
    if b == a or a in b.parents:
        raise ValueError("a folder can't move inside itself")
    if b.exists() and not (b.samefile(a)):               # same file = a case-only rename
        raise ValueError(f"“{dst}” already exists")
    b.parent.mkdir(parents=True, exist_ok=True)
    os.rename(a, b)
    if b.is_dir() and a.name != b.name:
        _rename_folder_image(b, a.name)
    try:                                                  # tidy a now-empty old parent
        if tidy and a.parent != root:
            a.parent.rmdir()
    except OSError:
        pass

    n = len(src)
    p = {"a": src, "b": dst, "n": n}
    moved = conn.execute(f"SELECT COUNT(*) FROM tracks WHERE {_under('rel_path')}", p).fetchone()[0]
    conn.execute(f"UPDATE tracks SET rel_path = :b || substr(rel_path, :n + 1) WHERE {_under('rel_path')}", p)
    items = conn.execute(f"SELECT id, playlist_id FROM playlist_items WHERE {_under('raw_line')}", p).fetchall()
    conn.execute(f"UPDATE playlist_items SET raw_line = :b || substr(raw_line, :n + 1) "
                 f"WHERE {_under('raw_line')}", p)
    _record(conn, src, dst)
    touched = sorted({r["playlist_id"] for r in items})
    files = 0
    for pid in touched:
        if conn.execute("SELECT file_path FROM playlists WHERE id=?", (pid,)).fetchone()["file_path"]:
            playlists.write_file(conn, pid)
            files += 1
    conn.commit()
    return {"from": src, "to": dst, "tracks": moved, "references": len(items),
            "playlists": len(touched), "files": files, "playlist_ids": touched}


def describe(r: dict) -> str:
    name = PurePosixPath(r["to"]).name
    refs = (f"updated {r['references']} playlist reference{'s' * (r['references'] != 1)} in "
            f"{r['playlists']} playlist{'s' * (r['playlists'] != 1)} ({r['files']} file{'s' * (r['files'] != 1)})"
            if r["references"] else "no playlists referenced it")
    what = f"“{name}”" if "count" not in r else f"{r['count']} items"
    return f"Moved {'to ' * ('count' not in r)}{what} ({r['tracks']} track{'s' * (r['tracks'] != 1)}) — {refs}"
