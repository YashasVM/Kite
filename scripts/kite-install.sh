#!/bin/sh
# One-line Linux installer & onboarding launcher for Kite (YashasVM/Kite).
#
# Remote usage:
#   curl -fsSL https://raw.githubusercontent.com/YashasVM/Kite/main/scripts/kite-install.sh | sh
#
# Local checkout usage:
#   sh scripts/kite-install.sh
set -eu

[ "$(uname -s)" = "Linux" ] || {
  echo 'Kite runs on Linux (Hyprland / Wayland) only.' >&2
  exit 1
}

command -v python3 >/dev/null 2>&1 || {
  echo 'Install Python 3.12 or 3.13, then run this command again.' >&2
  exit 1
}

REPO_URL="${KITE_REPO_URL:-https://github.com/YashasVM/Kite.git}"
INSTALL_DIR="${KITE_INSTALL_DIR:-${HOME}/.local/share/kite}"
BIN_DIR="${KITE_BIN_DIR:-${HOME}/.local/bin}"

pretty=0
if [ -t 1 ] && [ "${TERM:-}" != dumb ]; then pretty=1; fi

if [ "$pretty" = 1 ]; then
  printf '\n  Installing kite…'
else
  printf '\nkite · Linux installer\n1/2 Installing CLI…\n'
fi

LOCAL_ROOT=""
if [ -f "./scripts/kite" ] && [ -f "./scripts/kite-start.sh" ]; then
  LOCAL_ROOT="$(pwd)"
elif [ -n "${0:-}" ] && [ -f "$0" ]; then
  SCRIPT_DIR="$(cd "$(dirname "$0")" 2>/dev/null && pwd || true)"
  if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/kite" ] && [ -f "$SCRIPT_DIR/kite-start.sh" ]; then
    LOCAL_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
  fi
fi

if [ -n "$LOCAL_ROOT" ]; then
  TARGET_REPO="$LOCAL_ROOT"
else
  command -v git >/dev/null 2>&1 || {
    printf '\nInstall git first (e.g. sudo pacman -S git), then re-run.\n' >&2
    exit 1
  }
  mkdir -p "$(dirname "$INSTALL_DIR")"
  if [ -d "$INSTALL_DIR/.git" ]; then
    git -C "$INSTALL_DIR" pull --ff-only >/dev/null 2>&1 || true
  else
    git clone --depth 1 "$REPO_URL" "$INSTALL_DIR" >/dev/null 2>&1
  fi
  TARGET_REPO="$INSTALL_DIR"
fi

chmod +x "$TARGET_REPO/scripts/kite" "$TARGET_REPO/scripts/kite-start.sh" "$TARGET_REPO/scripts/kite-ctl"
mkdir -p "$BIN_DIR"
ln -sf "$TARGET_REPO/scripts/kite" "$BIN_DIR/kite"
ln -sf "$TARGET_REPO/scripts/kite-ctl" "$BIN_DIR/kite-ctl"

# Install desktop launcher icon + .desktop entry so Kite appears in the app launcher
APPS_DIR="${HOME}/.local/share/applications"
ICONS_DIR="${HOME}/.local/share/icons/hicolor/scalable/apps"
mkdir -p "$APPS_DIR" "$ICONS_DIR"
cat > "$ICONS_DIR/kite.svg" <<'EOF'
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
  <rect width="64" height="64" rx="16" fill="#05070B"/>
  <rect x="10" y="20" width="44" height="24" rx="12" fill="#0D1320" stroke="#38BDF8" stroke-opacity="0.45" stroke-width="2"/>
  <circle cx="22" cy="32" r="5" fill="#38BDF8"/>
  <rect x="32" y="29" width="14" height="6" rx="3" fill="#F8FAFC"/>
</svg>
EOF
cat > "$APPS_DIR/kite.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=Kite
Comment=Ultra-low-latency voice & vision assistant for Hyprland Linux
Exec=$BIN_DIR/kite
Icon=kite
Terminal=false
Categories=Utility;Accessibility;
EOF

if [ "$pretty" = 1 ]; then
  printf '\r\033[2K'
else
  printf '2/2 Installed %s/kite\n' "$BIN_DIR"
fi

if [ "${KITE_NO_ONBOARD:-0}" != 1 ]; then
  if [ "$pretty" = 1 ] && (exec </dev/tty) 2>/dev/null; then
    KITE_INSTALLER=1 KITE_REPO="$TARGET_REPO" "$BIN_DIR/kite" onboard "$@" </dev/tty
  else
    KITE_INSTALLER=1 KITE_REPO="$TARGET_REPO" "$BIN_DIR/kite" onboard "$@"
  fi
fi

case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo "Add $BIN_DIR to your shell PATH to run \`kite\` directly." ;;
esac
