"""
SQLite index for Aquaria.

The index is a *projection cache* of the on-disk library plus the app's own
mutable state (users, playlists, linked iPods, activity). The music files on
disk remain the source of truth for audio; this DB is the source of truth for
identity, relationships, and everything the web app needs to answer instantly
without re-walking /mnt/data on every request.

Design choices:
  * A single canonical `tracks` row per audio file (keyed by rel_path).
  * artists / albums / genres are derived dimensions, deduped by normalized key,
    so the four Library views are pure SQL over one table.
  * Playlist entries store BOTH the raw line (for round-tripping the .m3u/.txt)
    and a resolved track_id when we can match it — this is the "unity" between
    messy legacy playlists and the restructured library.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

-- ── Library (rebuilt by the scanner) ─────────────────────────────────────────
CREATE TABLE IF NOT EXISTS tracks (
    id            INTEGER PRIMARY KEY,
    rel_path      TEXT UNIQUE NOT NULL,     -- relative to MUSIC_ROOT
    genre         TEXT,                     -- '0_' prefix stripped
    genre_order   INTEGER,
    artist        TEXT NOT NULL DEFAULT '',
    artist_key    TEXT NOT NULL DEFAULT '', -- normalized for dedupe/match
    artist_inferred INTEGER NOT NULL DEFAULT 0,
    album         TEXT NOT NULL DEFAULT '',
    album_key     TEXT NOT NULL DEFAULT '',
    year          INTEGER,
    disc_no       INTEGER,
    track_no      INTEGER,
    title         TEXT NOT NULL DEFAULT '',
    ext           TEXT,
    size_bytes    INTEGER,
    mtime         REAL
);
CREATE INDEX IF NOT EXISTS idx_tracks_genre  ON tracks(genre_order, genre);
CREATE INDEX IF NOT EXISTS idx_tracks_artist ON tracks(artist_key);
CREATE INDEX IF NOT EXISTS idx_tracks_album  ON tracks(artist_key, album_key, year);

-- FTS for the smart search / "currently adding" lookup.
-- Standalone (not external-content) FTS5 table, rebuilt on each scan.
CREATE VIRTUAL TABLE IF NOT EXISTS tracks_fts USING fts5(
    title, album, artist, genre, track_id UNINDEXED
);

-- Artist folders (e.g. 0_POP/Charli XCX) and their photo, if any. Convention: the
-- photo sits inside the folder and is named after it — "Charli XCX/Charli XCX.jpg"
-- (legacy artist.* also accepted). The same artist may have a folder per genre.
CREATE TABLE IF NOT EXISTS artist_folders (
    rel_dir    TEXT PRIMARY KEY,            -- relative to MUSIC_ROOT
    artist_key TEXT NOT NULL,
    artist     TEXT NOT NULL,
    image      TEXT                         -- rel_path of the photo, NULL if none
);
CREATE INDEX IF NOT EXISTS idx_artist_folders_key ON artist_folders(artist_key);

-- Genre bucket folders (e.g. 0_POP) and their artwork, same convention: 0_POP/0_POP.jpg
CREATE TABLE IF NOT EXISTS genre_folders (
    rel_dir TEXT PRIMARY KEY,                -- the bucket folder name, e.g. "0_POP"
    genre   TEXT NOT NULL,                   -- label with the numeric prefix stripped
    image   TEXT
);

-- ── App state (persists across scans) ────────────────────────────────────────
CREATE TABLE IF NOT EXISTS users (
    id         INTEGER PRIMARY KEY,
    username   TEXT UNIQUE NOT NULL,        -- no password, per spec
    settings   TEXT NOT NULL DEFAULT '{}',  -- JSON: backdrop, ipod layout pref, etc.
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS ipods (
    id            INTEGER PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name          TEXT NOT NULL,            -- friendly name, e.g. "iPod Video"
    signature     TEXT UNIQUE NOT NULL,     -- stable hardware id (serial/FirewireGuid)
    metadata      TEXT NOT NULL DEFAULT '{}',
    layout        TEXT NOT NULL DEFAULT 'genre',  -- 'genre' | 'flat'
    last_seen     REAL,
    created_at    REAL NOT NULL
);

-- What each iPod held after its last good sync (track ids survive renames), and what the
-- sync in progress is putting there — their difference is "albums added" in Activity.
CREATE TABLE IF NOT EXISTS ipod_tracks (
    ipod_id  INTEGER NOT NULL REFERENCES ipods(id) ON DELETE CASCADE,
    track_id INTEGER NOT NULL,
    PRIMARY KEY (ipod_id, track_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS ipod_pending (
    ipod_id   INTEGER PRIMARY KEY REFERENCES ipods(id) ON DELETE CASCADE,
    track_ids TEXT NOT NULL,                -- JSON list
    planned_at REAL NOT NULL
);

-- "About" blurbs (blurbs.py): Wikipedia / Last.fm text per album or artist. text NULL = none
-- found (retried later); hidden = the owner said it was the wrong one.
CREATE TABLE IF NOT EXISTS blurbs (
    kind       TEXT NOT NULL,            -- 'album' | 'artist'
    key        TEXT NOT NULL,            -- norm(artist)|norm(album), or norm(artist)
    text       TEXT,
    source     TEXT,
    url        TEXT,
    title      TEXT,
    hidden     INTEGER NOT NULL DEFAULT 0,
    fetched_at REAL NOT NULL,
    PRIMARY KEY (kind, key)
);

CREATE TABLE IF NOT EXISTS playlists (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name       TEXT NOT NULL,
    is_global  INTEGER NOT NULL DEFAULT 1,  -- visible to other users (default yes)
    file_path  TEXT,                        -- backing .m3u/.txt if any
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS playlist_items (
    id          INTEGER PRIMARY KEY,
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    raw_line    TEXT NOT NULL,              -- original text line (round-trip)
    track_id    INTEGER REFERENCES tracks(id) ON DELETE SET NULL,  -- resolved match
    resolved    INTEGER NOT NULL DEFAULT 0  -- 0=unresolved, 1=exact, 2=fuzzy
);

CREATE TABLE IF NOT EXISTS activity (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER REFERENCES users(id) ON DELETE CASCADE,
    ipod_id    INTEGER REFERENCES ipods(id) ON DELETE SET NULL,
    ts         REAL NOT NULL,
    kind       TEXT NOT NULL,               -- connect|disconnect|sync|playlist|scrobble
    message    TEXT NOT NULL,
    detail     TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_activity_user ON activity(user_id, ts DESC);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

-- Every listen Aquaria knows about (iPod plays, the web player, a Last.fm backfill).
-- id is stable forever (ipod-<unix start>-<track hash>, web-…, lastfm-…): seeing the same
-- play again changes nothing, so imports are safe to repeat.
CREATE TABLE IF NOT EXISTS plays (
    id         TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    ts         INTEGER NOT NULL,              -- unix start time (UTC)
    at         TEXT NOT NULL,                 -- the same, ISO with the listener's UTC offset
    seconds    INTEGER NOT NULL,              -- time actually listened
    artist     TEXT NOT NULL DEFAULT '',
    title      TEXT NOT NULL DEFAULT '',
    album      TEXT NOT NULL DEFAULT '',
    device     TEXT NOT NULL,                 -- ipod | web | lastfm
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_plays_user_ts ON plays(user_id, ts);

-- Library folders moved/renamed from the web UI: old path → new path, so paths written
-- before the move (a playlist made on the iPod, its playback.log) still resolve.
CREATE TABLE IF NOT EXISTS path_moves (
    old      TEXT PRIMARY KEY,
    new      TEXT NOT NULL,
    moved_at REAL NOT NULL
);

-- nucOS outbox: written in the same transaction as the play; payload NULL = a deletion.
-- nucos.py sends unsent rows oldest first. nucos_sent remembers what each nucOS
-- connection already accepted, so an unchanged item is never sent to it twice.
CREATE TABLE IF NOT EXISTS nucos_outbox (
    seq     INTEGER PRIMARY KEY AUTOINCREMENT,
    item_id TEXT NOT NULL,
    payload TEXT,
    sent_at REAL
);
CREATE INDEX IF NOT EXISTS idx_nucos_outbox_unsent ON nucos_outbox(sent_at, seq);
CREATE TABLE IF NOT EXISTS nucos_sent (
    connection TEXT NOT NULL,
    item_id    TEXT NOT NULL,
    digest     TEXT NOT NULL,
    PRIMARY KEY (connection, item_id)
);

-- Login sessions: only a SHA-256 of the cookie token is stored.
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);

-- iPods the host has seen but nobody has linked yet (signature = USB serial / FS UUID).
CREATE TABLE IF NOT EXISTS ipod_sightings (
    signature  TEXT PRIMARY KEY,
    metadata   TEXT NOT NULL DEFAULT '{}',
    first_seen REAL NOT NULL,
    last_seen  REAL NOT NULL
);
"""

# Columns added after the first release; applied with ALTER TABLE when missing.
MIGRATIONS = {
    "users": {
        "password_hash":  "TEXT",               # scrypt$<salt hex>$<hash hex>; NULL = unclaimed
        "lastfm_user":    "TEXT",
        "lastfm_session": "TEXT",
    },
    "playlists": {
        "cover": "REAL",                        # cover image mtime; NULL = no cover
        "about": "TEXT",                        # the owner's own words about the playlist
    },
    "ipods": {
        "sync":        "TEXT NOT NULL DEFAULT '{}'",   # JSON sync profile, see ipods.py
        "dry_run":     "INTEGER NOT NULL DEFAULT 0",   # next connection: report what a sync would do, change nothing
        "last_sync":   "REAL",
        "last_status": "TEXT",
        "audiobook_tags": "TEXT NOT NULL DEFAULT '[]'",  # [[artist, album]] of the BookLog audiobooks it carries
    },
    "blurbs": {
        "links": "TEXT",                        # JSON [{source, url}]: every page found (Last.fm, Wikipedia); NULL = before links
    },
}


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    for table, cols in MIGRATIONS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    conn.commit()
    return conn
