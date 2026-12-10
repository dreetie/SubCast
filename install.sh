#!/usr/bin/env bash
# SubCast installer for Linux.  Usage:  bash install.sh   (or: bash install.sh --uninstall)
set -e
APP="$(cd "$(dirname "$0")" && pwd)"
VENV="$APP/.venv"
DESK="$HOME/.local/share/applications/subcast.desktop"
BIN="$HOME/.local/bin/subcast"

if [ "$1" = "--uninstall" ]; then
  rm -rf "$VENV" "$DESK" "$BIN"; command -v update-desktop-database >/dev/null && update-desktop-database "$HOME/.local/share/applications" || true
  echo "SubCast removed. You can now delete the folder $APP."; exit 0
fi

echo "== SubCast installation =="
if   command -v apt-get >/dev/null; then PM=(sudo apt-get install -y); PK_VENV="python3-venv"; PK_TK="python3-tk"
elif command -v dnf     >/dev/null; then PM=(sudo dnf install -y);     PK_VENV="python3";      PK_TK="python3-tkinter"
elif command -v pacman  >/dev/null; then PM=(sudo pacman -S --needed);  PK_VENV="python";       PK_TK="tk"
elif command -v zypper  >/dev/null; then PM=(sudo zypper install -y);   PK_VENV="python3";      PK_TK="python3-tk"
else PM=(); fi

need=()
add_need() { [ -n "$1" ] || return 0; local p; for p in "${need[@]}"; do [ "$p" = "$1" ] && return; done; need+=("$1"); }
command -v python3 >/dev/null || add_need "$PK_VENV"
command -v ffmpeg  >/dev/null || add_need ffmpeg
python3 -c "import venv, ensurepip" 2>/dev/null || add_need "$PK_VENV"
python3 -c "import tkinter" 2>/dev/null || add_need "$PK_TK"   # optional: native file picker
if [ "${#need[@]}" -gt 0 ]; then
  echo "Needed: ${need[*]}"
  if [ "${#PM[@]}" -gt 0 ]; then echo "> ${PM[*]} ${need[*]}"; "${PM[@]}" "${need[@]}" || echo "(installing failed - do it by hand and start again)"; fi
fi
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,9) else 1)' || { echo "Python 3.9 or newer is needed."; exit 1; }
command -v ffmpeg >/dev/null || { echo "ffmpeg is still missing - install it and start again."; exit 1; }

echo "[1/2] Installing requirements..."
[ -x "$VENV/bin/python" ] || python3 -m venv "$VENV"
"$VENV/bin/python" -m pip install --disable-pip-version-check -q --upgrade -r "$APP/requirements.txt"

echo "[2/2] Creating shortcuts..."
mkdir -p "$(dirname "$DESK")" "$(dirname "$BIN")"
cat > "$BIN" <<EOS
#!/bin/sh
exec "$VENV/bin/python" "$APP/subcast.py" "\$@"
EOS
chmod +x "$BIN"
cat > "$DESK" <<EOS
[Desktop Entry]
Type=Application
Name=SubCast
GenericName=Cast with subtitles
Comment=Cast video with subtitles to your Chromecast
Exec="$BIN" %f
Icon=$APP/subcast.png
Terminal=false
Categories=AudioVideo;Video;Player;
MimeType=video/x-matroska;video/mp4;video/x-msvideo;video/quicktime;video/webm;video/mp2t;video/x-m4v;video/mpeg;video/x-flv;video/x-ms-wmv;
EOS
command -v update-desktop-database >/dev/null && update-desktop-database "$HOME/.local/share/applications" || true
# Firewall: the Chromecast must be able to fetch videos from this PC (TCP 8642-8651) and we find
# Chromecasts via mDNS (UDP 5353). We ask first; sudo asks for your password itself.
if command -v ufw >/dev/null; then
  echo
  echo "Firewall (ufw) found. To give the Chromecast access these rules are needed:"
  echo "   sudo ufw allow 8642:8651/tcp   and   sudo ufw allow 5353/udp"
  read -r -p "Add them now? (sudo asks for your password) [Y/n] " ans
  if [ "${ans:-y}" != "n" ] && [ "${ans:-y}" != "N" ]; then
    sudo ufw allow 8642:8651/tcp && sudo ufw allow 5353/udp && echo "ufw: ports opened." \
      || echo "Did not work - run the two commands above yourself later."
  else
    echo "Skipped. If ufw is enabled, run the commands above later."
  fi
elif command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then
  echo
  echo "firewalld is active. Run this yourself to give the Chromecast access:"
  echo "   sudo firewall-cmd --permanent --add-port=8642-8651/tcp --add-service=mdns && sudo firewall-cmd --reload"
fi
echo
echo "Done! Start SubCast from your app menu, with 'subcast' in a terminal,"
echo "or right-click a video > Open with > SubCast."
