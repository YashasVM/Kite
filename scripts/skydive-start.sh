#!/usr/bin/env bash
# Start or stop Skydive Linux (resident daemon + native Quickshell floating HUD).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="$ROOT/.venv/bin/python"
RUN_DIR="${XDG_RUNTIME_DIR:-/tmp/skydive-$(id -u)}/skydive"
HUD_PID_FILE="$RUN_DIR/hud.pid"
DAEMON_LOG="$RUN_DIR/daemon.log"
HUD_LOG="$RUN_DIR/hud.log"
mkdir -p "$RUN_DIR"

if [ "${1:-}" = "stop" ] || [ "${1:-}" = "--stop" ]; then
  "$ROOT/scripts/skydive-ctl" stop >/dev/null 2>&1 || true
  if [ -f "$HUD_PID_FILE" ]; then
    kill "$(cat "$HUD_PID_FILE")" 2>/dev/null || true
    rm -f "$HUD_PID_FILE"
  fi
  echo "Skydive stopped."
  exit 0
fi

# Stop any previous instance cleanly
"$ROOT/scripts/skydive-ctl" stop >/dev/null 2>&1 || true
if [ -f "$HUD_PID_FILE" ]; then
  kill "$(cat "$HUD_PID_FILE")" 2>/dev/null || true
  rm -f "$HUD_PID_FILE"
fi
sleep 0.2

# Start daemon
setsid -f "$PY" -m skydive.daemon </dev/null >"$DAEMON_LOG" 2>&1

# Wait for ctl.sock to come up
for _ in $(seq 100); do
  [ -S "$RUN_DIR/ctl.sock" ] && break
  sleep 0.05
done

if [ ! -S "$RUN_DIR/ctl.sock" ]; then
  echo "error: Skydive daemon failed to start. Log:" >&2
  cat "$DAEMON_LOG" >&2
  exit 1
fi

# Start native Quickshell HUD overlay
if command -v quickshell >/dev/null 2>&1; then
  setsid -f quickshell -p "$ROOT/skydive/hud/Hud.qml" </dev/null >"$HUD_LOG" 2>&1
  sleep 0.3
  pgrep -f "quickshell -p $ROOT/skydive/hud/Hud.qml" | head -n 1 >"$HUD_PID_FILE" || true
fi

echo "Skydive Linux started!"
"$ROOT/scripts/skydive-ctl" status
