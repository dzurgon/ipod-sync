#!/usr/bin/env bash
# remote-sync.sh — the server's half of syncing an iPod that's plugged into another computer
# (mac/ipod-helper). That computer runs it over SSH, as the sync user:
#
#   remote-sync.sh env            AQUARIA_HOST_TOKEN=… and IPOD_TIMEZONE=… for its own aquaria_sync.py
#                                 (it reaches Aquaria through the same SSH connection)
#   remote-sync.sh stage SIG      build the iPod's plan in a new stage dir, exactly as ipod-sync.sh does
#                                 (AIFF converted, covers, playlists, audiobooks), plus manifest.json:
#                                 the music tree's sizes + mtimes. Last line: STAGE=<dir>
#   remote-sync.sh clean DIR      remove a stage dir made by `stage`
#   remote-sync.sh event KIND MSG add a line to the activity feed (KIND: info|success|warning|error)
#
# Deploy to: /usr/local/lib/ipod-sync/remote-sync.sh   (install-host.sh)

set -euo pipefail

CONFIG_FILE="${CONFIG_FILE:-/etc/ipod-sync/config.env}"
AQUARIA_ENV="${AQUARIA_ENV:-/etc/ipod-sync/aquaria.env}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AQUARIA_SYNC="$HERE/aquaria_sync.py"

# shellcheck source=/dev/null
source "$CONFIG_FILE"
# shellcheck source=/dev/null
source "$AQUARIA_ENV"
export AQUARIA_URL AQUARIA_HOST_TOKEN

LOG_DIR="${LOG_DIR:-/var/log/ipod-sync}"
LOGFILE="$LOG_DIR/remote-sync.log"
EVENT_SOURCE="sync"
LIB_DIR="$HERE/lib"
# shellcheck source=/dev/null
source "$LIB_DIR/common.sh"

stage_dir_ok() { [[ "$1" =~ ^/tmp/ipod-sync-stage\.[A-Za-z0-9]+$ && -d "$1" ]]; }

case "${1:-}" in
  env)
    printf 'AQUARIA_HOST_TOKEN=%s\nIPOD_TIMEZONE=%s\n' "${AQUARIA_HOST_TOKEN:-}" "${IPOD_TIMEZONE:-}"
    ;;
  stage)
    SIG="${2:?usage: remote-sync.sh stage SIG}"
    # A dropped music drive must never look like an empty library to the other end's --delete.
    require_healthy_mount "${DATA_MOUNT:-/mnt/data}"
    STAGE="$(mktemp -d /tmp/ipod-sync-stage.XXXXXX)"
    if ! python3 "$AQUARIA_SYNC" stage --sig "$SIG" --music-root "$MUSIC_DIR" --out "$STAGE" 2>&1; then
      rm -rf "$STAGE"
      echo "ERROR: building the plan failed" >&2
      exit 1
    fi
    rm -f "$STAGE/scrobble.env"            # Last.fm session: Aquaria scrobbles; never send it over
    python3 "$AQUARIA_SYNC" manifest --stage "$STAGE/music" > "$STAGE/manifest.json"
    echo "STAGE=$STAGE"
    ;;
  clean)
    stage_dir_ok "${2:-}" || { echo "not a stage dir: ${2:-}" >&2; exit 2; }
    rm -rf "$2"
    ;;
  event)
    emit_event sync "${2:-info}" "${3:-}" "${4:-}"
    ;;
  *)
    echo "usage: remote-sync.sh env | stage SIG | clean DIR | event KIND MESSAGE" >&2
    exit 2
    ;;
esac
