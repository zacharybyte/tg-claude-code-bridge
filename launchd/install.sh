#!/usr/bin/env bash
# Install the launchd agent for the Claude Code Telegram bridge.
# Usage: bash launchd/install.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
LABEL="ai.zacharybyte.tg-claude-code-bridge"
PLIST_SRC="$SCRIPT_DIR/${LABEL}.plist"
PLIST_DST="$HOME/Library/LaunchAgents/${LABEL}.plist"

# Pre-flight checks — fail loudly before touching launchd.
if [[ ! -f "$PROJECT_DIR/config.json" ]]; then
    echo "missing $PROJECT_DIR/config.json — copy config.example.json and edit first" >&2
    exit 1
fi
if [[ ! -f "$PROJECT_DIR/tg_claude_code_bridge.py" ]]; then
    echo "missing $PROJECT_DIR/tg_claude_code_bridge.py" >&2
    exit 1
fi

# Resolve an absolute python3 path. launchd doesn't inherit $PATH the way
# an interactive shell does, so ProgramArguments[0] must be absolute.
PYTHON_BIN="$(command -v python3 || true)"
if [[ -z "$PYTHON_BIN" ]]; then
    echo "python3 not found on PATH" >&2
    exit 1
fi

mkdir -p "$HOME/Library/LaunchAgents"
mkdir -p "$PROJECT_DIR/logs"

# Render the plist template.
sed \
    -e "s|__PYTHON__|$PYTHON_BIN|g" \
    -e "s|__PROJECT_DIR__|$PROJECT_DIR|g" \
    -e "s|__HOME__|$HOME|g" \
    "$PLIST_SRC" > "$PLIST_DST"

# Reload — unload first (ignore error if not loaded), then load.
launchctl unload -w "$PLIST_DST" 2>/dev/null || true
launchctl load -w "$PLIST_DST"

echo "installed: $PLIST_DST"
echo "python:    $PYTHON_BIN"
echo "project:   $PROJECT_DIR"
echo
echo "status:"
launchctl list | grep "$LABEL" || echo "  (not listed yet, check $PROJECT_DIR/logs/launchd.err)"
echo
echo "tail logs with:"
echo "  tail -f $PROJECT_DIR/logs/bridge.log"
echo "  tail -f $PROJECT_DIR/logs/launchd.out $PROJECT_DIR/logs/launchd.err"
echo
echo "hot-restart after code edit:"
echo "  launchctl kickstart -k gui/\$(id -u)/$LABEL"
echo
echo "uninstall:"
echo "  launchctl unload -w $PLIST_DST && rm $PLIST_DST"
