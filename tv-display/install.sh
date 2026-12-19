#!/usr/bin/env bash
# Copyright (C) 2026 Jonas Brehmer

set -euo pipefail

usage() {
  echo "Usage: sudo $0 [https://gallery.example.com/tv [--release-key /path/to/release-public.pem]]"
  echo "Install the TV kiosk on a dedicated Raspberry Pi OS Lite device. Set the Gallery address at first boot."
}

if [[ "${1:-}" == "--help" ]]; then
  usage
  exit 0
fi
RELEASE_KEY=""
if [[ $# -eq 3 && -n "$1" && "$2" == "--release-key" && -r "$3" ]]; then
  RELEASE_KEY="$3"
elif [[ $# -gt 1 || ( $# == 1 && -z "$1" ) ]]; then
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
  GALLERY_URL="$(
    cd -- "$SOURCE_DIR"
    python3 -B -c 'import sys; from settings import gallery_urls; print(gallery_urls(sys.argv[1])[0])' "$1"
  )"
fi

BROWSER=chromium
case "$(uname -m)" in
  armv6*) BROWSER=cog ;;
esac
apt-get update
apt-get install -y --no-install-recommends ca-certificates "$BROWSER" curl dbus-user-session dnsmasq-base fonts-dejavu-core labwc libpam-systemd network-manager python3 python3-qrcode sudo openssl v4l-utils

if ! getent passwd "$KIOSK_USER" >/dev/null; then
  useradd --create-home --home-dir "$KIOSK_HOME" --user-group --shell /bin/sh "$KIOSK_USER"
fi
if getent group render >/dev/null; then
  usermod --append --groups render "$KIOSK_USER"
fi
usermod --append --groups video "$KIOSK_USER"

install -d -m 0755 "$PROGRAM_DIR" "$CONFIG_DIR/labwc" "$(dirname "$GETTY_DROP_IN")"
printf '%s\n' "$BROWSER" > "$CONFIG_DIR/browser"
install -m 0755 "$SOURCE_DIR/session.sh" "$SOURCE_DIR/kiosk.py" "$PROGRAM_DIR/"
if [[ -f "$SOURCE_DIR/release.json" ]]; then
  install -m 0644 "$SOURCE_DIR/release.json" "$PROGRAM_DIR/"
else
  rm -f -- "$PROGRAM_DIR/release.json"
fi
install -m 0644 "$SOURCE_DIR/network.py" "$SOURCE_DIR/portal.py" "$SOURCE_DIR/settings.py" "$SOURCE_DIR/telemetry.py" \
  "$SOURCE_DIR/local_player.py" "$SOURCE_DIR/local_rotation.py" "$PROGRAM_DIR/"
# The signed TV bundle puts the shared schedule module next to local_player.py.
if [[ -f "$SOURCE_DIR/tv_schedule.py" ]]; then
  install -m 0644 "$SOURCE_DIR/tv_schedule.py" "$PROGRAM_DIR/"
elif [[ -f "$SOURCE_DIR/../gallery/tv_schedule.py" ]]; then
  install -m 0644 "$SOURCE_DIR/../gallery/tv_schedule.py" "$PROGRAM_DIR/"
fi
install -d -m 0755 "$PROGRAM_DIR/player-static"
install -m 0644 "$SOURCE_DIR/../gallery/static/tv-display.css" "$SOURCE_DIR/../gallery/static/tv-display.js" \
  "$SOURCE_DIR/../gallery/static/tv-grid.js" "$PROGRAM_DIR/player-static/"
install -m 0644 "$SOURCE_DIR/systemd/photobooth-tv-network.service" "$SOURCE_DIR/systemd/photobooth-tv-portal.service" /etc/systemd/system/
install -d -m 0755 /etc/systemd/journald.conf.d
install -m 0644 "$SOURCE_DIR/systemd/90-photobooth-persistent.conf" /etc/systemd/journald.conf.d/
install -m 0644 "$SOURCE_DIR/labwc/autostart" "$CONFIG_DIR/labwc/autostart"
install -m 0644 "$SOURCE_DIR/labwc/rc.xml" "$CONFIG_DIR/labwc/rc.xml"
install -m 0644 "$SOURCE_DIR/systemd/getty.conf" "$GETTY_DROP_IN"
visudo -c -f "$SOURCE_DIR/photobooth-tv-power.sudoers"
install -o root -g root -m 0440 "$SOURCE_DIR/photobooth-tv-power.sudoers" /etc/sudoers.d/photobooth-tv-power

# Give the kiosk an invisible cursor without changing the system theme.
CURSOR_DIR="$CONFIG_DIR/icons/photobooth-tv/cursors"
install -d -m 0755 "$CURSOR_DIR"
python3 - "$CURSOR_DIR/default" <<'PY'
from pathlib import Path
from struct import pack
import sys

image_type = 0xfffd0002
header = pack("<4s6I", b"Xcur", 16, 1 << 16, 1, image_type, 1, 28)
# One 1×1 image with a transparent ARGB pixel.
image = pack("<10I", 36, image_type, 1, 1, 1, 1, 0, 0, 0, 0)
Path(sys.argv[1]).write_bytes(header + image)
PY
chmod 0644 "$CURSOR_DIR/default"
for shape in left_ptr right_ptr arrow hand1 hand2 pointer text xterm vertical-text \
  cross crosshair tcross cell help question_arrow wait watch progress left_ptr_watch \
  context-menu copy alias no-drop not-allowed forbidden dnd-none dnd-move dnd-copy \
  dnd-link dnd-ask grab grabbing openhand closedhand all-scroll move fleur \
  e-resize n-resize ne-resize nw-resize s-resize se-resize sw-resize w-resize \
  ew-resize ns-resize nesw-resize nwse-resize col-resize row-resize \
  sb_h_double_arrow sb_v_double_arrow top_left_corner top_right_corner \
  bottom_left_corner bottom_right_corner top_side bottom_side left_side right_side \
  zoom-in zoom-out; do
  ln -sfn default "$CURSOR_DIR/$shape"
done

# Refresh package metadata daily so the Gallery can report pending updates.
install -m 0644 "$SOURCE_DIR/apt-periodic.conf" /etc/apt/apt.conf.d/20photobooth-tv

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
if [[ -n "$RELEASE_KEY" ]]; then
  origin="$(cd "$SOURCE_DIR" && python3 -B -c 'import sys; from settings import gallery_urls; print(gallery_urls(sys.argv[1])[0].removesuffix("/tv"))' "$GALLERY_URL")"
  python3 "$SOURCE_DIR/../device-updates/setup.py" tv "$origin" "$RELEASE_KEY" --defer-start
fi
echo "TV kiosk installed. Reboot the Pi and follow the on-screen setup instructions."
