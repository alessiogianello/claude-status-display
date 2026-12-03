#!/usr/bin/env bash
#
# Installs (or removes, with --uninstall) the Mac side of the Claude Code
# status display:
#   - copies the hook and the daemon to ~/.claude/status-display/ (outside
#     ~/Desktop and ~/Documents: a LaunchAgent cannot read files there without
#     TCC permissions)
#   - registers the daemon as a LaunchAgent (starts at login, restarts if it dies)
#   - adds global hooks to ~/.claude/settings.json (they apply to every Claude
#     Code session, from any terminal)
#   - copies the OpenCode TUI plugin to ~/.config/opencode/plugins/, where
#     OpenCode discovers it (it writes the same session files as the hook)
#
# Run it again after changing the hook or the daemon: the installed copy is
# what actually runs.

set -euo pipefail

SRC="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/.claude/status-display"
LABEL="local.claude-status-display"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/claude-status-display.log"
DOMAIN="gui/$(id -u)"
OPENCODE_PLUGIN="${XDG_CONFIG_HOME:-$HOME/.config}/opencode/plugins/claude-status-display"

# python.org Python if available: starts in ~50 ms, which matters because the
# hook runs on every event. /usr/bin/python3 works too but goes through xcrun
# and takes ~200 ms. Override with PYTHON=/path/to/python3 ./install.sh
PY="${PYTHON:-/Library/Frameworks/Python.framework/Versions/Current/bin/python3}"
[ -x "$PY" ] || PY="/usr/bin/python3"

if [ "${1:-}" = "--uninstall" ]; then
  "$PY" "$SRC/settings_hooks.py" remove
  launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
  rm -f "$PLIST"
  rm -rf "$DEST" "$OPENCODE_PLUGIN"
  echo "Uninstalled."
  exit 0
fi

mkdir -p "$DEST/sessions" "$(dirname "$PLIST")" "$(dirname "$LOG")"
cp "$SRC/claude_status_hook.py" "$SRC/claude_status_daemon.py" "$DEST/"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PY</string>
    <string>$DEST/claude_status_daemon.py</string>
  </array>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>StandardOutPath</key>
  <string>$LOG</string>
  <key>StandardErrorPath</key>
  <string>$LOG</string>
</dict>
</plist>
EOF

launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$PLIST"

"$PY" "$SRC/settings_hooks.py" add "'$PY' '$DEST/claude_status_hook.py'"

mkdir -p "$OPENCODE_PLUGIN"
cp "$SRC/../opencode/tui.ts" "$OPENCODE_PLUGIN/tui.ts"

echo ""
echo "Installed. Daemon log: $LOG"
echo "Claude Code sessions that are already open pick up the new hooks after a"
echo "restart (or after opening /hooks once). OpenCode loads the plugin by itself;"
echo "an open TUI picks it up with /reload."
