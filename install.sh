#!/usr/bin/env bash
# Install Verity for the current user on Fedora, Debian/Ubuntu or Arch.
set -euo pipefail
cd "$(dirname "$0")"

PREFIX="$HOME/.local"
APPDIR="$PREFIX/share/verity"
VENV="$APPDIR/venv"

# Install the system packages with whichever package manager this distro uses.
# (Anything a distro doesn't have is installed from PyPI into Verity's own
# environment below instead.)
install_system_packages() {
  if command -v dnf >/dev/null; then
    sudo dnf install -y cdparanoia cdrdao flac libdiscid python3-pyqt6 python3-mutagen \
        python3-numpy python3-pip
    sudo dnf install -y python3-discid 2>/dev/null || true
    sudo dnf install -y ffmpeg-free mkvtoolnix 2>/dev/null || true      # DVD / Blu-ray
  elif command -v apt-get >/dev/null; then
    sudo apt-get update -q
    sudo apt-get install -y cdparanoia cdrdao flac python3-venv python3-pip
    for p in python3-pyqt6 python3-mutagen python3-numpy libdiscid0 ffmpeg mkvtoolnix; do
      sudo apt-get install -y "$p" 2>/dev/null || true
    done
  elif command -v pacman >/dev/null; then
    sudo pacman -S --needed --noconfirm cdparanoia cdrdao flac libdiscid python python-pip \
        python-pyqt6 python-mutagen python-numpy ffmpeg mkvtoolnix-cli
  else
    echo "Couldn't find dnf, apt or pacman. Install cdparanoia, cdrdao, flac and Python 3 yourself."
  fi
}

echo "==> Installing system packages (needs sudo)"
install_system_packages

echo "==> Installing Verity for $USER in $VENV"
mkdir -p "$APPDIR" "$PREFIX/bin"
python3 -m venv --system-site-packages "$VENV"
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet .
"$VENV/bin/pip" install --quiet discid 2>/dev/null || true   # optional: faster disc lookup
ln -sf "$VENV/bin/verity" "$PREFIX/bin/verity"

install -Dm644 packaging/io.github.verity.Verity.desktop \
    "$PREFIX/share/applications/io.github.verity.Verity.desktop"
sed -i "s|^Exec=verity|Exec=$PREFIX/bin/verity|" "$PREFIX/share/applications/io.github.verity.Verity.desktop"
update-desktop-database "$PREFIX/share/applications" 2>/dev/null || true

if ! id -nG | grep -qw cdrom && [ -e /dev/sr0 ] && [ ! -r /dev/sr0 ]; then
    echo "Note: you may need read access to /dev/sr0 (sudo usermod -aG cdrom $USER, then log out/in)"
fi
if ! command -v makemkvcon >/dev/null; then
    echo "Note: for Blu-ray and UHD, install MakeMKV from https://www.makemkv.com (Verity uses it"
    echo "      when it's there). DVDs also work through FFmpeg with libdvdcss."
fi
echo "Done. Launch 'Verity' from the application menu, or run: verity"
