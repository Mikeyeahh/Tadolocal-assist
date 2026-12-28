#!/usr/bin/env bash
# Native install on Raspberry Pi OS or Debian. Run from the cloned folder: ./install-pi.sh
# TADOLOCAL_REF picks the TadoLocal version. The default is the one this was written against.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
DEST=/opt/tado-aa-local
REF=${TADOLOCAL_REF:-8411043}

sudo apt-get update
sudo apt-get install -y python3-venv git iputils-ping iproute2

id tado >/dev/null 2>&1 || sudo useradd -r -M -d "$DEST" -s /usr/sbin/nologin tado
sudo mkdir -p "$DEST/data" "$DEST/controller"
sudo cp controller/controller.py "$DEST/controller/"
[ -f "$DEST/config.yaml" ] || sudo cp config.example.yaml "$DEST/config.yaml"
if [ ! -d "$DEST/TadoLocal" ]; then
  sudo git clone -q https://github.com/AmpScm/TadoLocal.git "$DEST/TadoLocal"
  sudo git -C "$DEST/TadoLocal" checkout -q "$REF"
fi
sudo chown -R tado:tado "$DEST"
sudo chmod 755 "$DEST"
sudo chmod 700 "$DEST/data"
sudo chmod 640 "$DEST/config.yaml"

# Raspberry Pi OS points pip at piwheels, so armv7 wheels are prebuilt
sudo -u tado env HOME="$DEST" python3 -m venv "$DEST/venv"
sudo -u tado env HOME="$DEST" "$DEST/venv/bin/pip" install -q --no-cache-dir --upgrade pip
sudo -u tado env HOME="$DEST" "$DEST/venv/bin/pip" install -q --no-cache-dir "$DEST/TadoLocal" requests pyyaml

sudo cp systemd/*.service /etc/systemd/system/
sudo systemctl daemon-reload
echo
echo "Installed in $DEST. Next: pair the bridge once (see README), then:"
echo "  sudo systemctl enable --now tado-local tado-aa-controller"
