#!/bin/bash
# Builds cnf-launcher-<version>-x86_64.AppImage from this repo.
# Needs: bash, python3 (for the version lookup), and appimagetool
# ($APPIMAGETOOL env, a copy on PATH, or it downloads the official
# continuous build into ~/.cache/cnf-launcher/). Uses --appimage-extract-and-run,
# so no FUSE is needed to *build* it.
set -euo pipefail

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
VERSION=${VERSION:-$(python3 -c "import sys; sys.path.insert(0, '$ROOT'); import cnf_core; print(cnf_core.LAUNCHER_VERSION)")}
OUT=${OUT:-"$ROOT/cnf-launcher-$VERSION-x86_64.AppImage"}
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

APPDIR="$WORK/AppDir"
SHARE="$APPDIR/usr/share/cnf-launcher"
mkdir -p "$SHARE" "$APPDIR/usr/share/icons/hicolor/256x256/apps"

for f in serve.py cnf_core.py index.html logo.svg tile.jpg cnf-launcher.png; do
  cp "$ROOT/$f" "$SHARE/"
done
cp -r "$ROOT/avatars" "$SHARE/avatars"
cp "$ROOT/cnf-launcher.png" "$APPDIR/cnf-launcher.png"
cp "$ROOT/cnf-launcher.png" "$APPDIR/usr/share/icons/hicolor/256x256/apps/cnf-launcher.png"

cat > "$APPDIR/AppRun" <<'EOF'
#!/bin/sh
DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec python3 "$DIR/usr/share/cnf-launcher/serve.py" "$@"
EOF
chmod +x "$APPDIR/AppRun"

cat > "$APPDIR/cnf-launcher.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Version=1.0
Name=CNF Launcher
Comment=GTA VI through CNF: play and settings
Exec=AppRun
Icon=cnf-launcher
Terminal=false
Categories=Game;
Keywords=game;launcher;gta;cnf;
EOF

TOOL=${APPIMAGETOOL:-}
if [ -z "$TOOL" ] && command -v appimagetool >/dev/null 2>&1; then
  TOOL=$(command -v appimagetool)
fi
if [ -z "$TOOL" ]; then
  CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/cnf-launcher"
  mkdir -p "$CACHE"
  TOOL="$CACHE/appimagetool-x86_64.AppImage"
  if [ ! -x "$TOOL" ]; then
    echo "Downloading appimagetool..."
    curl -fL -o "$TOOL" "https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage"
    chmod +x "$TOOL"
  fi
fi

ARCH=x86_64 "$TOOL" --appimage-extract-and-run "$APPDIR" "$OUT"
chmod +x "$OUT"
echo "Built: $OUT"
