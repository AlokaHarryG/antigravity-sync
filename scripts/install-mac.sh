#!/usr/bin/env bash
# macOS one-click installer for Antigravity Sync (agy-sync v4.0)
# Works both when run from a cloned repository (`./scripts/install-mac.sh`)
# and when run directly inside `~/.antigravity-sync/`.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SYNC_DIR="$HOME/.antigravity-sync"
mkdir -p "$SYNC_DIR"

# Locate source files (repo layout vs flat ~/.antigravity-sync layout)
if [ -f "$SCRIPT_DIR/../agy_sync.py" ]; then
  ROOT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
  SCRIPTS_SRC="$ROOT_DIR/scripts"
  ASSETS_SRC="$ROOT_DIR/assets"
elif [ -f "$SCRIPT_DIR/agy_sync.py" ]; then
  ROOT_DIR="$SCRIPT_DIR"
  SCRIPTS_SRC="$SCRIPT_DIR"
  ASSETS_SRC="$SCRIPT_DIR"
else
  echo "[Error] Cannot locate agy_sync.py relative to $SCRIPT_DIR" >&2
  exit 1
fi

copy_if_diff() {
  local src="$1"
  local dst="$2"
  [ -f "$src" ] || return 0
  if [ "$src" != "$dst" ] && ! [ "$src" -ef "$dst" ] 2>/dev/null; then
    cp "$src" "$dst"
  fi
}

# Install runtime files (never overwrite user's config.json or local_projects.json!)
copy_if_diff "$ROOT_DIR/agy_sync.py" "$SYNC_DIR/agy_sync.py"
copy_if_diff "$ROOT_DIR/agy_sync_ui.py" "$SYNC_DIR/agy_sync_ui.py"
copy_if_diff "$ROOT_DIR/README.md" "$SYNC_DIR/README.md"
copy_if_diff "$SCRIPTS_SRC/install-mac.sh" "$SYNC_DIR/install-mac.sh"
copy_if_diff "$SCRIPTS_SRC/install-windows.ps1" "$SYNC_DIR/install-windows.ps1"
copy_if_diff "$SCRIPTS_SRC/agy-sync.bat" "$SYNC_DIR/agy-sync.bat"
copy_if_diff "$SCRIPTS_SRC/Antigravity-Sync-Mac.command" "$SYNC_DIR/Antigravity-Sync-Mac.command"
copy_if_diff "$SCRIPTS_SRC/Antigravity-Sync-Win.vbs" "$SYNC_DIR/Antigravity-Sync-Win.vbs"
copy_if_diff "$ASSETS_SRC/AppIcon.icns" "$SYNC_DIR/AppIcon.icns"
copy_if_diff "$ASSETS_SRC/agy-sync.ico" "$SYNC_DIR/agy-sync.ico"

chmod +x "$SYNC_DIR/agy_sync.py" "$SYNC_DIR/agy_sync_ui.py" \
  "$SYNC_DIR/install-mac.sh" "$SYNC_DIR/Antigravity-Sync-Mac.command" 2>/dev/null || true

# Install CLI wrapper (`agy-sync`)
BIN_DIR=""
if [ -d "/opt/homebrew/bin" ] && [ -w "/opt/homebrew/bin" ]; then
  BIN_DIR="/opt/homebrew/bin"
elif [ -d "/usr/local/bin" ] && [ -w "/usr/local/bin" ]; then
  BIN_DIR="/usr/local/bin"
else
  BIN_DIR="$HOME/.local/bin"
  mkdir -p "$BIN_DIR"
fi

cat > "$BIN_DIR/agy-sync" <<'CLI'
#!/usr/bin/env bash
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/anaconda3/bin:$PATH"
exec python3 "$HOME/.antigravity-sync/agy_sync.py" "$@"
CLI
chmod +x "$BIN_DIR/agy-sync"
echo "[OK] Installed CLI command: $BIN_DIR/agy-sync"

# Build silent native macOS .app bundle (no terminal window, single-instance reuse)
if [ -w "/Applications" ]; then
  APP_DIR="/Applications/Antigravity Sync.app"
else
  mkdir -p "$HOME/Applications"
  APP_DIR="$HOME/Applications/Antigravity Sync.app"
fi

rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/Contents/MacOS" "$APP_DIR/Contents/Resources"

cat > "$APP_DIR/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>Antigravity Sync</string>
  <key>CFBundleDisplayName</key>
  <string>Antigravity Sync</string>
  <key>CFBundleIdentifier</key>
  <string>local.antigravity.sync.launcher</string>
  <key>CFBundleVersion</key>
  <string>4.0</string>
  <key>CFBundleShortVersionString</key>
  <string>4.0</string>
  <key>CFBundleExecutable</key>
  <string>AntigravitySync</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>LSUIElement</key>
  <true/>
</dict>
</plist>
PLIST

cat > "$APP_DIR/Contents/MacOS/AntigravitySync" <<'LAUNCHER'
#!/usr/bin/env bash
export PATH="/opt/homebrew/bin:/usr/local/bin:$HOME/anaconda3/bin:/usr/bin:/bin"
SYNC_DIR="$HOME/.antigravity-sync"
PY_BIN="$(command -v python3 || echo /usr/bin/python3)"

# Single-instance reuse: if already listening on 18765, open the browser directly
if curl -fsS --max-time 1 "http://127.0.0.1:18765/api/ping" >/dev/null 2>&1; then
  open "http://127.0.0.1:18765/"
  exit 0
fi

# Launch silently in background without opening Terminal
nohup "$PY_BIN" "$SYNC_DIR/agy_sync.py" ui --no-browser >"$SYNC_DIR/ui.log" 2>&1 </dev/null &
for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15; do
  if curl -fsS --max-time 1 "http://127.0.0.1:18765/api/ping" >/dev/null 2>&1; then
    open "http://127.0.0.1:18765/"
    exit 0
  fi
  sleep 0.2
done
open "http://127.0.0.1:18765/"
LAUNCHER

chmod +x "$APP_DIR/Contents/MacOS/AntigravitySync"

if [ -f "$SYNC_DIR/AppIcon.icns" ]; then
  cp "$SYNC_DIR/AppIcon.icns" "$APP_DIR/Contents/Resources/AppIcon.icns"
fi

touch "$APP_DIR"

if [ -d "$HOME/Desktop" ]; then
  ln -sfn "$APP_DIR" "$HOME/Desktop/Antigravity Sync.app"
fi

echo "[OK] Installed macOS app: $APP_DIR"
echo "[OK] Created Desktop shortcut: $HOME/Desktop/Antigravity Sync.app"
echo "     You can also launch via Spotlight (Cmd+Space -> Antigravity Sync) or CLI: agy-sync ui"
