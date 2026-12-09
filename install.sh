#!/usr/bin/env bash
# Install Verity on Fedora (KDE Plasma or any desktop).
set -euo pipefail
cd "$(dirname "$0")"

echo "==> Installing system packages (needs sudo)"
sudo dnf install -y cdparanoia cdrdao flac libdiscid python3-pyqt6 python3-mutagen \
    python3-numpy python3-pip
sudo dnf install -y python3-discid 2>/dev/null || pip install --user discid

echo "==> Installing Verity for $USER"
pip install --user --no-deps .

install -Dm644 packaging/io.github.verity.Verity.desktop \
    "$HOME/.local/share/applications/io.github.verity.Verity.desktop"
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true

if ! id -nG | grep -qw cdrom && [ -e /dev/sr0 ] && [ ! -r /dev/sr0 ]; then
    echo "Note: you may need read access to /dev/sr0 (sudo usermod -aG cdrom $USER, then log out/in)"
fi
echo "Done. Launch 'Verity' from the application menu, or run: verity"
