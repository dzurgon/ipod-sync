#!/bin/bash
# install.sh — install (or update) the Mac iPod helper: plug the iPod into this Mac, and it
# syncs from the server over SSH/Tailscale, just as it would plugged into the server.
#
#   bash mac/ipod-helper/install.sh             install / update, and start watching for the iPod
#   bash mac/ipod-helper/install.sh --remove    stop and remove it
#
# Needs: the Command Line Tools (xcode-select --install; builds the small app launchd runs),
# Homebrew rsync (brew install rsync), an SSH alias for the server that works without a
# password prompt (default nuc2go; set AQUARIA_IPOD_HOST in the config.env below to change it),
# and the server's remote-sync.sh (server/scripts/install-host.sh, run there with sudo).
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
DEST="$HOME/Library/Application Support/aquaria-ipod"
LABEL=com.ben.aquaria-ipod
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
if [[ "${1:-}" == "--remove" ]]; then
  rm -f "$PLIST"
  rm -rf "$DEST/lib" "$DEST/aquaria-ipod-sync.sh" "$DEST/aquaria_sync.py" "$DEST/synced" "$DEST/Aquaria iPod.app"
  echo "Removed. (Logs stay in ~/Library/Logs/aquaria-ipod; settings in $DEST/config.env.)"
  exit 0
fi

mkdir -p "$DEST/lib" "$HOME/Library/Logs/aquaria-ipod" "$HOME/Library/LaunchAgents"
install -m 755 "$REPO/mac/ipod-helper/aquaria-ipod-sync.sh" "$DEST/"
install -m 755 "$REPO/server/scripts/aquaria_sync.py" "$DEST/"
install -m 644 "$REPO/server/scripts/lib/common.sh" "$DEST/lib/"
# The app launchd runs: macOS lets it reach the iPod once you allow it (see launcher.c).
APP="$DEST/Aquaria iPod.app"
mkdir -p "$APP/Contents/MacOS"
cc -O2 -o "$APP/Contents/MacOS/aquaria-ipod" "$REPO/mac/ipod-helper/launcher.c"
cat > "$APP/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleIdentifier</key><string>com.ben.aquaria-ipod</string>
    <key>CFBundleName</key><string>Aquaria iPod</string>
    <key>CFBundleDisplayName</key><string>Aquaria iPod</string>
    <key>CFBundleExecutable</key><string>aquaria-ipod</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleVersion</key><string>1</string>
    <key>LSUIElement</key><true/>
</dict>
</plist>
PLIST
codesign --force --sign - "$APP" >/dev/null 2>&1 || echo "  (couldn't sign the app; macOS may not remember your answer)"
sed "s|__HOME__|$HOME|g" "$REPO/mac/ipod-helper/$LABEL.plist" > "$PLIST"
launchctl bootstrap "$DOMAIN" "$PLIST"
echo "Installed → $DEST; watching for the iPod ($LABEL)."

# ── Checks ───────────────────────────────────────────────────────────────────────
HOST="nuc2go"
[[ -f "$DEST/config.env" ]] && HOST="$(sed -n 's/^AQUARIA_IPOD_HOST=//p' "$DEST/config.env" | tr -d '"'\''' | tail -n1)"
HOST="${HOST:-nuc2go}"
ok=1
if ! { [[ -x /opt/homebrew/bin/rsync ]] || [[ -x /usr/local/bin/rsync ]]; }; then
  echo "  ✗ Homebrew rsync is missing: brew install rsync"; ok=""
fi
if ssh -o BatchMode=yes -o ConnectTimeout=15 "$HOST" "test -x /usr/local/lib/ipod-sync/remote-sync.sh" 2>/dev/null; then
  echo "  ✓ $HOST is reachable and has remote-sync.sh"
else
  echo "  ✗ $HOST unreachable, or it has no remote-sync.sh yet: on it, run"
  echo "      sudo bash ~/code/ipod-sync/server/scripts/install-host.sh"
  ok=""
fi
[[ -n "$ok" ]] && echo "Ready: plug the iPod into this Mac."
