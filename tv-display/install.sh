#!/usr/bin/env bash
set -euo pipefail

usage() {
  echo "Usage: sudo $0 [https://gallery.example.com/tv]"
  echo "Install the TV kiosk on a dedicated Raspberry Pi OS Lite device. Set the Gallery address at first boot."
}

if [[ "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi
if [[ $# -gt 1 || ( $# == 1 && -z "$1" ) ]]; then
  usage >&2
  exit 2
fi
if [[ $EUID != 0 ]]; then
  echo "Run the TV installer with sudo." >&2
  exit 1
fi

SOURCE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
CONFIG_DIR=/etc/photobooth-tv
PROGRAM_DIR=/usr/local/lib/photobooth-tv
KIOSK_USER=photobooth-tv
KIOSK_HOME=/var/lib/photobooth-tv
GETTY_DROP_IN=/etc/systemd/system/getty@tty1.service.d/zz-photobooth-tv.conf

if [[ ! -r /proc/device-tree/model ]] || ! grep -aq "Raspberry Pi" /proc/device-tree/model; then
  echo "Run the installer on the Raspberry Pi that will drive the TV." >&2
  exit 1
fi
if systemctl is-active --quiet display-manager.service || systemctl is-enabled --quiet display-manager.service; then
  echo "Use a dedicated Raspberry Pi OS Lite image without a display manager." >&2
  exit 1
fi

if entry="$(getent passwd "$KIOSK_USER")"; then
  IFS=: read -r _ _ kiosk_uid _ _ kiosk_home kiosk_shell <<< "$entry"
  if [[ "$kiosk_uid" == 0 || "$kiosk_home" != "$KIOSK_HOME" || "$kiosk_shell" != /bin/sh || ! -d "$KIOSK_HOME" || -L "$KIOSK_HOME" ]]; then
    echo "The existing $KIOSK_USER account belongs to a different setup." >&2
    exit 1
  fi
fi

GALLERY_URL="${1:-}"
if [[ -n "$GALLERY_URL" ]] && command -v python3 >/dev/null; then
  GALLERY_URL="$(python3 "$SOURCE_DIR/kiosk.py" --check-url "$1")"
fi
apt-get update
apt-get install -y --no-install-recommends ca-certificates chromium dbus-user-session dnsmasq-base fonts-dejavu-core labwc libpam-systemd network-manager python3

if ! getent passwd "$KIOSK_USER" >/dev/null; then
  useradd --create-home --home-dir "$KIOSK_HOME" --user-group --shell /bin/sh "$KIOSK_USER"
fi
if getent group render >/dev/null; then
  usermod --append --groups render "$KIOSK_USER"
fi

install -d -m 0755 "$PROGRAM_DIR" "$CONFIG_DIR/labwc" "$(dirname "$GETTY_DROP_IN")"
install -m 0755 "$SOURCE_DIR/session.sh" "$SOURCE_DIR/kiosk.py" "$PROGRAM_DIR/"
install -m 0644 "$SOURCE_DIR/network.py" "$SOURCE_DIR/portal.py" "$SOURCE_DIR/settings.py" "$PROGRAM_DIR/"
install -m 0644 "$SOURCE_DIR/systemd/photobooth-tv-network.service" "$SOURCE_DIR/systemd/photobooth-tv-portal.service" /etc/systemd/system/
install -m 0644 "$SOURCE_DIR/labwc/autostart" "$CONFIG_DIR/labwc/autostart"
install -m 0644 "$SOURCE_DIR/labwc/rc.xml" "$CONFIG_DIR/labwc/rc.xml"
install -m 0644 "$SOURCE_DIR/systemd/getty.conf" "$GETTY_DROP_IN"

PROFILE="$(mktemp "$CONFIG_DIR/.profile.XXXXXXXX")"
trap 'rm -f -- "$PROFILE"' EXIT
install -o root -g root -m 0644 "$SOURCE_DIR/profile" "$PROFILE"
mv -fT -- "$PROFILE" "$KIOSK_HOME/.profile"
if [[ -n "$GALLERY_URL" ]]; then
  install -d -o "$KIOSK_USER" -g "$KIOSK_USER" -m 0700 /var/lib/photobooth-tv-portal
  runuser -u "$KIOSK_USER" -- python3 "$PROGRAM_DIR/settings.py" "$GALLERY_URL"
fi

systemctl daemon-reload
systemctl enable getty@tty1.service photobooth-tv-network.service photobooth-tv-portal.service
echo "TV kiosk installed. Reboot the Pi and follow the on-screen setup instructions."
