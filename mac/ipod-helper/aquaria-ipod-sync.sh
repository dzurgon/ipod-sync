#!/bin/bash
# aquaria-ipod-sync.sh — sync an iPod plugged into this Mac the way the server syncs one plugged
# into it: the server builds the iPod's Aquaria plan (server/scripts/remote-sync.sh), and this
# copies it onto the iPod over SSH, through Tailscale, from wherever the Mac is.
#
# launchd runs it whenever a volume mounts (com.ben.aquaria-ipod.plist, StartOnMount). It only
# acts on a Rockbox iPod Aquaria has seen before (.rockbox + .aquaria/id), once per plug-in,
# and ejects the iPod when it's done ("safe to unplug" in a notification and in Aquaria).
#
# By hand:
#   aquaria-ipod-sync.sh [/Volumes/NAME]            sync (also re-syncs an iPod already synced)
#   aquaria-ipod-sync.sh --preview [/Volumes/NAME]  what a sync would change; changes nothing,
#                                                   tells Aquaria nothing
#
# Settings (optional): ~/Library/Application Support/aquaria-ipod/config.env
#   AQUARIA_IPOD_HOST=nuc2go       ssh alias of the server
#   IPOD_MAX_DELETE=200            safety cap on deletions per sync
# Install: mac/ipod-helper/install.sh. Needs Homebrew rsync (brew install rsync).
#
# Written for macOS's bash 3.2.

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE="$HOME/Library/Application Support/aquaria-ipod"
# shellcheck source=/dev/null
[[ -f "$STATE/config.env" ]] && source "$STATE/config.env"
HOST="${AQUARIA_IPOD_HOST:-nuc2go}"
REMOTE="${AQUARIA_IPOD_REMOTE:-/usr/local/lib/ipod-sync/remote-sync.sh}"
PORT="${AQUARIA_IPOD_PORT:-18337}"              # this end of the SSH tunnel to Aquaria
IPOD_MAX_DELETE="${IPOD_MAX_DELETE:-200}"
AQUARIA_SYNC="$HERE/aquaria_sync.py"
PY="${PYTHON:-/usr/bin/python3}"
MAC_NAME="$(scutil --get ComputerName 2>/dev/null || hostname -s)"

LOG_DIR="$HOME/Library/Logs/aquaria-ipod"
EVENTS_LOG="$LOG_DIR/events.jsonl"
mkdir -p "$LOG_DIR" "$STATE/synced"

notify() {   # a macOS notification; never fails the sync
  /usr/bin/osascript - "$1" >/dev/null 2>&1 <<'OSA' || true
on run argv
  display notification (item 1 of argv) with title "Aquaria iPod"
end run
OSA
}

# ── Which iPod? ──────────────────────────────────────────────────────────────────
PREVIEW=""; FORCE=""; MOUNT=""
for arg in "$@"; do
  case "$arg" in
    --preview) PREVIEW=1 ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    *) MOUNT="${arg%/}"; FORCE=1 ;;
  esac
done

sig_of() { tr -d '[:space:]' < "$1/.aquaria/id" 2>/dev/null; }
marker_of() { printf '%s' "$1" | tr -c 'A-Za-z0-9._-' '_'; }

# Forget iPods marked as synced that have since been unplugged (or ejected).
for f in "$STATE/synced"/*; do
  [[ -f "$f" ]] || continue
  vol="$(cat "$f")"
  [[ -d "$vol/.aquaria" && "$(marker_of "$(sig_of "$vol")")" == "$(basename "$f")" ]] || rm -f "$f"
done

if [[ -z "$MOUNT" ]]; then
  for v in /Volumes/*; do
    [[ -d "$v/.rockbox" && -s "$v/.aquaria/id" ]] || continue
    [[ -f "$STATE/synced/$(marker_of "$(sig_of "$v")")" ]] && continue     # this plug-in: done
    MOUNT="$v"; break
  done
  [[ -n "$MOUNT" ]] || exit 0             # some other disk mounted: nothing to do
fi
[[ -d "$MOUNT/.rockbox" ]] || { echo "$MOUNT isn't a Rockbox iPod (no .rockbox folder)." >&2; exit 1; }
[[ -s "$MOUNT/.aquaria/id" ]] || {
  echo "$MOUNT hasn't been seen by Aquaria yet: sync it on the server once (plug it in there)." >&2; exit 1; }

# One sync at a time.
LOCK="$STATE/lock"
if ! mkdir "$LOCK" 2>/dev/null; then
  if kill -0 "$(cat "$LOCK/pid" 2>/dev/null || echo 0)" 2>/dev/null; then
    [[ -n "$FORCE" ]] && echo "Another sync is running." >&2
    exit 0
  fi
  rm -rf "$LOCK"; mkdir "$LOCK"           # left by a sync that was killed
fi
echo $$ > "$LOCK/pid"

LOGFILE="$LOG_DIR/ipod-sync-$(date '+%Y%m%d-%H%M%S').log"
{ ls -1t "$LOG_DIR"/ipod-sync-*.log 2>/dev/null || true; } | tail -n +31 | while IFS= read -r old; do rm -f "$old"; done
# shellcheck source=/dev/null
source "$HERE/lib/common.sh"              # log / warn / die / section

WORK="$(mktemp -d "${TMPDIR:-/tmp}/aquaria-ipod.XXXXXX")"
CTL="$WORK/ssh"                           # SSH connection everything else goes through
SIG=""; STAGE=""; SYNCING=""; MODE_DONE=""

R() { ssh -S "$CTL" -o BatchMode=yes "$HOST" "$@"; }
RQ() { R "$(printf '%q ' "$@")"; }        # run a command on the server, arguments quoted
# An iPod left mounted after its sync (dry run, or it wouldn't eject): don't sync it again for
# every other disk that mounts — until it's unplugged (launchd keeps the watcher running).
mark_synced() {
  local m
  m="$STATE/synced/$(marker_of "$SIG")"
  printf '%s' "$MOUNT" > "$m"
  ( while [[ -d "$MOUNT/.aquaria" ]]; do sleep 10; done; rm -f "$m" ) </dev/null >/dev/null 2>&1 &
}
report() { "$PY" "$AQUARIA_SYNC" report --sig "$SIG" "$@" 2>&1 | tee -a "$LOGFILE" || true; }

on_exit() {
  local rc=$?
  if [[ $rc -ne 0 && -n "$SYNCING" ]]; then
    report --status error --message "Sync on $MAC_NAME failed (exit $rc) — see $(basename "$LOGFILE") in ~/Library/Logs/aquaria-ipod"
    RQ "$REMOTE" event error "iPod sync on $MAC_NAME failed (exit $rc)" >/dev/null 2>&1 || true
  fi
  if [[ $rc -ne 0 && -z "$MODE_DONE" ]]; then
    notify "iPod sync failed — see $(basename "$LOGFILE") in ~/Library/Logs/aquaria-ipod"
  fi
  [[ -n "$STAGE" && -S "$CTL" ]] && { RQ "$REMOTE" clean "$STAGE" >/dev/null 2>&1 || true; }
  [[ -S "$CTL" ]] && ssh -S "$CTL" -O exit "$HOST" >/dev/null 2>&1 || true
  rm -rf "$WORK" "$LOCK"
}
trap on_exit EXIT
trap 'exit 143' TERM INT HUP          # stopped: still clean up (on_exit)

RSYNC=""
for r in /opt/homebrew/bin/rsync /usr/local/bin/rsync; do
  [[ -x "$r" && "$("$r" --version 2>/dev/null)" == *"version 3"* ]] && { RSYNC="$r"; break; }
done
[[ -n "$RSYNC" ]] || die "Homebrew rsync is needed (macOS's own can't do this sync): brew install rsync"

section "iPod at $MOUNT"
log "Log: $LOGFILE"
/usr/bin/caffeinate -i -w $$ &            # don't let the Mac sleep mid-copy

# ── Connect to the server (also tunnels Aquaria to 127.0.0.1:$PORT) ──────────────
log "Connecting to $HOST…"
ssh -o BatchMode=yes -o ConnectTimeout=20 -o ExitOnForwardFailure=yes \
    -o ServerAliveInterval=15 -o ServerAliveCountMax=4 \
    -M -S "$CTL" -fN -L "127.0.0.1:$PORT:127.0.0.1:8337" "$HOST" \
  || die "Can't reach the server ($HOST). Is Tailscale on?"
R "test -x $REMOTE" || die "The server has no $REMOTE yet: run install-host.sh there (sudo)."

AQUARIA_HOST_TOKEN=""; IPOD_TIMEZONE=""
while IFS='=' read -r k v; do
  case "$k" in
    AQUARIA_HOST_TOKEN) AQUARIA_HOST_TOKEN="$v" ;;
    IPOD_TIMEZONE) IPOD_TIMEZONE="$v" ;;
  esac
done < <(R "$REMOTE env")
[[ -n "$AQUARIA_HOST_TOKEN" ]] || die "The server has no Aquaria host token (/etc/ipod-sync/aquaria.env)."
AQUARIA_URL="http://127.0.0.1:$PORT"
export AQUARIA_URL AQUARIA_HOST_TOKEN IPOD_TIMEZONE

IPOD_MUSIC_DIR="$MOUNT/FLAC"
IPOD_PLAYLIST_DIR="$MOUNT/Playlists"

# ── Which iPod, and is it linked? ─────────────────────────────────────────────────
section "Identifying iPod"
DRY_RUN="$PREVIEW"
if [[ -n "$PREVIEW" ]]; then
  SIG="$(sig_of "$MOUNT")"
  log "iPod signature: $SIG (preview: Aquaria isn't told anything)"
else
  SIG="$("$PY" "$AQUARIA_SYNC" identify --mount "$MOUNT")"
  log "iPod signature: $SIG"
  set +e
  WHO="$("$PY" "$AQUARIA_SYNC" seen --mount "$MOUNT" --sig "$SIG" 2>>"$LOGFILE")"
  rc=$?
  set -e
  case $rc in
    0)  log "Linked in Aquaria: $WHO — syncing its saved plan."
        SYNCING=1
        report --status syncing ;;
    11) log "Linked in Aquaria: $WHO — DRY RUN: reporting what a sync would do, changing nothing."
        DRY_RUN=1 ;;
    10) log "This iPod isn't linked to an Aquaria account yet: My iPod → \"Link to my account\", then plug it in again."
        notify "This iPod isn't linked yet — link it in Aquaria (My iPod), then plug it in again."
        MODE_DONE=1; exit 0 ;;
    *)  die "Aquaria didn't answer (exit $rc)." ;;
  esac
  mkdir -p "$IPOD_MUSIC_DIR" "$IPOD_PLAYLIST_DIR"
  touch "$MOUNT/.metadata_never_index" 2>/dev/null || true   # keep Spotlight off the iPod
  notify "Syncing your iPod — leave it plugged in."
  RQ "$REMOTE" event info "iPod sync started on $MAC_NAME" "$(basename "$LOGFILE")" >/dev/null 2>&1 || true
fi

# ── The plan, built on the server ─────────────────────────────────────────────────
section "Syncing music: server → iPod"
[[ -z "$DRY_RUN" ]] && "$PY" "$AQUARIA_SYNC" pull --mount "$MOUNT" --sig "$SIG" 2>&1 | tee -a "$LOGFILE"
log "Building the plan on the server (converting files Rockbox can't play, if any)…"
RQ "$REMOTE" stage "$SIG" 2>&1 | tee -a "$LOGFILE"
STAGE="$(sed -n 's/^STAGE=//p' "$LOGFILE" | tail -n1)"
[[ -n "$STAGE" ]] || die "The server didn't build a plan."
SSH_E="ssh -S $CTL -o BatchMode=yes"
"$RSYNC" -e "$SSH_E" --recursive --exclude='/music/' "$HOST:$STAGE/" "$WORK/plan/" \
  || die "Couldn't fetch the plan from the server."

# macOS reads the iPod's names decomposed and its times in local time (the server: UTC), so
# rsync can't tell what changed here: `mirror` decides (renames, deletions, the copy list).
MIRROR=(--manifest "$WORK/plan/manifest.json" --dest "$IPOD_MUSIC_DIR" --max-delete "$IPOD_MAX_DELETE")
[[ -f "$WORK/plan/keep-audiobooks" ]] && MIRROR+=(--keep-audiobooks)

if [[ -n "$DRY_RUN" ]]; then
  section "DRY RUN — what a sync would do (nothing changed)"
  "$PY" "$AQUARIA_SYNC" mirror "${MIRROR[@]}" --dry-run 2>&1 | tee -a "$LOGFILE" || true
  if [[ -z "$PREVIEW" ]]; then
    SUMMARY="$(sed -n 's/^SUMMARY //p' "$LOGFILE" | tail -n1)"
    report --status dryrun --message "Dry run on $MAC_NAME: ${SUMMARY:-see $(basename "$LOGFILE")} — nothing changed"
    mark_synced
  fi
  log "Dry run finished — nothing on the iPod was changed."
  MODE_DONE=1
  exit 0
fi

log "Source:      $HOST:$STAGE/music"
log "Destination: $IPOD_MUSIC_DIR"
mrc=0
"$PY" "$AQUARIA_SYNC" mirror "${MIRROR[@]}" --out "$WORK/mirror" 2>&1 | tee -a "$LOGFILE" || mrc=$?
if (( mrc == 25 )); then
  die "Stopped: the sync would delete more than $IPOD_MAX_DELETE files from the iPod. If you just shrank what this iPod syncs, set IPOD_MAX_DELETE higher in $STATE/config.env for one sync."
elif (( mrc != 0 )); then
  die "Working out what to copy failed (exit $mrc)."
fi

SKIPPED=0
if [[ -s "$WORK/mirror/copy.lst" ]]; then
  # The list is read where the files are (the server), in the server's own names.
  R "cat > $STAGE/copy.lst" < "$WORK/mirror/copy.lst" || die "Couldn't send the copy list to the server."
  PROGRESS=()
  [[ -t 1 ]] && PROGRESS=(--info=progress2)
  rrc=0
  "$RSYNC" -e "$SSH_E" --iconv=UTF-8-MAC,UTF-8 \
    --from0 --files-from=":$STAGE/copy.lst" --copy-links --whole-file --ignore-times \
    --human-readable --stats ${PROGRESS[@]+"${PROGRESS[@]}"} \
    --log-file="$LOGFILE" --log-file-format='%t [rsync] %o %f (%b bytes)' \
    "$HOST:$STAGE/music/" "$IPOD_MUSIC_DIR/" \
    2> >(tee -a "$LOGFILE" >&2) || rrc=$?
  if [[ $rrc -eq 23 || $rrc -eq 24 ]]; then
    SKIPPED="$(grep -c '^rsync: .*failed' "$LOGFILE" || true)"; SKIPPED="${SKIPPED:-1}"
    warn "rsync finished with ${SKIPPED} file(s) not copied (code $rrc) — see the 'rsync:' lines above."
  elif [[ $rrc -ne 0 ]]; then
    die "rsync failed with code $rrc (connection dropped?) — plug the iPod in again to carry on."
  fi
fi
"$PY" "$AQUARIA_SYNC" settimes --dest "$IPOD_MUSIC_DIR" --times "$WORK/mirror/times.json" 2>&1 | tee -a "$LOGFILE"
log "Music sync complete."

section "Syncing playlists"
"$RSYNC" --recursive --checksum --human-readable \
  --log-file="$LOGFILE" --log-file-format='%t [playlists] %o %f' \
  "$WORK/plan/playlists/" "$IPOD_PLAYLIST_DIR/" | tee -a "$LOGFILE"
"$PY" "$AQUARIA_SYNC" prune --mount "$MOUNT" --pushed "$WORK/plan/pushed.json" 2>&1 | tee -a "$LOGFILE"
cp "$WORK/plan/pushed.json" "$MOUNT/.aquaria/pushed.json"
log "Playlist sync complete."

section "Rockbox database"
RB_NOTE=""
rb_rc=0
"$PY" "$AQUARIA_SYNC" rockbox-db --mount "$MOUNT" 2>&1 | tee -a "$LOGFILE" || rb_rc=$?
if (( rb_rc == 3 )); then
  RB_NOTE=" · Rockbox has no music database yet: on the iPod, Settings → General Settings → Database → Initialize Now (once)"
elif (( rb_rc != 0 )); then
  warn "couldn't check Rockbox's database settings (exit $rb_rc)"
fi

section "Scrobbling plays → Last.fm"
"$PY" "$AQUARIA_SYNC" plays --mount "$MOUNT" --sig "$SIG" 2>&1 | tee -a "$LOGFILE"

"$PY" "$AQUARIA_SYNC" dotclean --mount "$MOUNT" 2>&1 | tee -a "$LOGFILE"   # macOS's ._ files

section "Sync complete"
if (( SKIPPED )); then
  report --status warning --stats "$(cat "$WORK/plan/plan.json")" \
    --message "Synced on $MAC_NAME, but $SKIPPED file(s) couldn't be copied (names the iPod can't store) — see $(basename "$LOGFILE")$RB_NOTE"
else
  report --status ok --stats "$(cat "$WORK/plan/plan.json")" --message "Synced on $MAC_NAME$RB_NOTE"
fi
SYNCING=""
RQ "$REMOTE" event success "iPod sync on $MAC_NAME complete" "$(basename "$LOGFILE")" >/dev/null 2>&1 || true

log "Ejecting the iPod…"
report --status unmounting
sync
ejected=""
for _ in 1 2 3; do
  if /usr/sbin/diskutil eject "$MOUNT" >>"$LOGFILE" 2>&1; then ejected=1; break; fi
  sleep 5
done
MODE_DONE=1
if [[ -n "$ejected" ]]; then
  report --status safe
  log "iPod is safe to unplug."
  notify "iPod synced — safe to unplug."
else
  mark_synced
  warn "Couldn't eject it (something has a file open). Eject it in Finder before unplugging."
  notify "iPod synced — eject it in Finder before unplugging."
fi
