#!/bin/bash
# Adds ST2110 Studio to your application menu (KDE, GNOME, ...), pointing at this folder.
# Run from wherever you cloned the repo:  ./install-desktop.sh      Remove: ./install-desktop.sh --remove
set -euo pipefail
DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
FILE="$APPS/st2110-studio.desktop"

if [[ "${1:-}" == "--remove" ]]; then
    rm -f "$FILE"
else
    mkdir -p "$APPS"
    cat > "$FILE" <<EOF
[Desktop Entry]
Type=Application
Name=ST2110 Studio
GenericName=ST 2110 Streamer
Comment=Send and receive ST 2110 video, audio and ancillary streams with NMOS and PTP control
Exec="$DIR/st2110-studio"
Path=$DIR
Icon=audio-card
Terminal=false
Categories=AudioVideo;Audio;
Keywords=ST2110;AES67;NMOS;PTP;RTP;broadcast;
StartupWMClass=ST2110 Studio
EOF
    chmod 644 "$FILE"
    command -v desktop-file-validate >/dev/null && desktop-file-validate "$FILE" || true
fi
command -v kbuildsycoca6 >/dev/null && kbuildsycoca6 --noincremental >/dev/null 2>&1 || true
command -v update-desktop-database >/dev/null && update-desktop-database "$APPS" >/dev/null 2>&1 || true
echo "${1:+Removed}${1:-Installed} $FILE"
