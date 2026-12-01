"""Runtime configuration (env-driven, Docker-friendly)."""

from __future__ import annotations

import json
import os
from pathlib import Path

MUSIC_ROOT = Path(os.environ.get("AQUARIA_MUSIC_ROOT", "/mnt/data/media/music/FLAC"))
PLAYLIST_DIR = Path(os.environ.get("AQUARIA_PLAYLIST_DIR", "/mnt/data/media/music/Playlists"))
DB_PATH = Path(os.environ.get("AQUARIA_DB", "/data/aquaria.db"))
PORT = int(os.environ.get("AQUARIA_PORT", "8337"))
# Tracks converted for the browser (ALAC, AIFF) are cached here, oldest evicted past the cap.
CACHE_DIR = Path(os.environ.get("AQUARIA_CACHE", DB_PATH.parent / "cache"))
CACHE_MAX_BYTES = int(float(os.environ.get("AQUARIA_CACHE_GB", "2")) * 1e9)
# Artwork as the iPod gets it: baseline JPEG, at most IPOD_ART_PX (its screen is 320 wide).
# Rockbox can't decode progressive JPEGs and crawls through multi-megapixel ones.
IPOD_ART_DIR = Path(os.environ.get("AQUARIA_IPOD_ART", DB_PATH.parent / "ipod-art"))
IPOD_ART_PX = int(os.environ.get("AQUARIA_IPOD_ART_PX", "320"))
# "Sync now" requests: Aquaria writes <iPod signature> here; the host's
# aquaria-sync-request.path unit (install-host.sh) watches this folder and starts the sync.
SYNC_REQUEST_DIR = Path(os.environ.get("AQUARIA_SYNC_REQUESTS", DB_PATH.parent / "sync-requests"))
# Playlist cover images, <playlist id>.jpg.
COVERS_DIR = Path(os.environ.get("AQUARIA_COVERS", DB_PATH.parent / "playlist-covers"))

# How often (seconds) to check the music folder for changes made outside Aquaria and rescan.
# 0 turns it off. Checking is a walk of the folders only (milliseconds).
AUTOSCAN_SECS = float(os.environ.get("AQUARIA_AUTOSCAN_SECS", "10"))

# Files deleted from the Files view wait here (outside the music folder: not indexed, not
# synced) for TRASH_DAYS before they're removed for good.
TRASH_DIR = Path(os.environ.get("AQUARIA_TRASH", DB_PATH.parent / "trash"))
TRASH_DAYS = int(os.environ.get("AQUARIA_TRASH_DAYS", "30"))

# Where genre-folder artwork is looked up, by genre label ("0_POP" -> "POP").
# Default for any genre is Deezer's genre of the same name ("deezer:POP" matches "Pop").
# "wikipedia:<page>" uses that article's lead image. Extend/override with JSON in
# AQUARIA_GENRE_ART, e.g. {"WORLD": "deezer:African Music"}.
GENRE_ART_SOURCES = {
    "HIPHOP-SOUL": "deezer:Rap/Hip Hop",
    "ELECTRONIC": "deezer:Electro",
    "KWUR": "wikipedia:KWUR",              # WashU college radio — its station logo
    **json.loads(os.environ.get("AQUARIA_GENRE_ART", "{}")),
}

# ── Accounts / integrations (secrets come from the environment, never the repo) ──
SESSION_DAYS = int(os.environ.get("AQUARIA_SESSION_DAYS", "30"))
# Shared secret the host-side ipod-sync script sends as X-Aquaria-Token. Unset = host API off.
HOST_TOKEN = os.environ.get("AQUARIA_HOST_TOKEN", "")
# Last.fm API account (https://www.last.fm/api/account/create) — enables "Connect Last.fm".
LASTFM_API_KEY = os.environ.get("LASTFM_API_KEY", "")
LASTFM_API_SECRET = os.environ.get("LASTFM_API_SECRET", "")

# nucOS (homelab habit tracker): plays of NUCOS_USER are pushed as `listen` items to the
# habit its token was made for (Marketplace → Listening pack → Connect). Read at call time
# so a restart isn't the only way to pick them up; the token is never logged.
def nucos_url() -> str:
    return os.environ.get("NUCOS_URL", "").strip().rstrip("/")


def nucos_token() -> str:
    return os.environ.get("NUCOS_TOKEN", "").strip()


def nucos_configured() -> bool:
    return bool(nucos_url() and nucos_token())


NUCOS_TIMEOUT = 5.0
NUCOS_USER = os.environ.get("NUCOS_USER", "") or os.environ.get("AQUARIA_DEFAULT_USER", "jimin")
# Zone for plays whose source has no zone of its own (a Last.fm backfill).
LOCAL_TZ = os.environ.get("TZ", "") or "UTC"

# Owner for playlists imported from PLAYLIST_DIR / created before per-user login exists.
DEFAULT_USER = os.environ.get("AQUARIA_DEFAULT_USER", "jimin")

# Default aquamarine backdrop used when a user has not chosen one.
DEFAULT_BACKDROP = os.environ.get(
    "AQUARIA_DEFAULT_BACKDROP",
    "linear-gradient(160deg,#012a36 0%,#034e5c 38%,#0a7c86 72%,#3fd0c9 100%)",
)
