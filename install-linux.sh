#!/bin/bash
# Installs a "CNF Launcher" desktop icon + app-menu entry for this user.
# Run once from the folder you unzipped:  ./install-linux.sh
# (or: bash install-linux.sh)  No sudo, no system changes: everything lands
# in ~/.local/share (app menu) and ~/Desktop (desktop icon).
set -eu

DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 not found. Install it with your package manager first" >&2
  echo "  (Arch/CachyOS: sudo pacman -S python, Debian/Ubuntu: sudo apt install python3)" >&2
  exit 1
fi

APPS="$HOME/.local/share/applications"
DESKTOP_DIR="$HOME/Desktop"
mkdir -p "$APPS" "$DESKTOP_DIR"

ENTRY="$APPS/cnf-launcher.desktop"
cat > "$ENTRY" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=CNF Launcher
Comment=GTA VI through CNF: play and settings
Exec="$DIR/Launch-CNF.sh"
Icon=$DIR/cnf-launcher.png
Terminal=false
Categories=Game;
Keywords=game;launcher;gta;cnf;
EOF

chmod +x "$DIR/Launch-CNF.sh" "$ENTRY"
cp "$ENTRY" "$DESKTOP_DIR/cnf-launcher.desktop"
chmod +x "$DESKTOP_DIR/cnf-launcher.desktop"

# Refresh the app-menu / icon caches where the tools exist (best effort).
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APPS" >/dev/null 2>&1 || true
ICONS="$HOME/.local/share/icons/hicolor"
if [ -d "$ICONS" ] && command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t "$ICONS" >/dev/null 2>&1 || true
fi

echo "Installed: CNF Launcher is now in your app menu (search \"CNF Launcher\")"
echo "and as an icon on your desktop: $DESKTOP_DIR/cnf-launcher.desktop"
echo "On KDE Plasma the desktop icon may ask once whether to allow launching; click Allow."
