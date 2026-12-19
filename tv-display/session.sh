#!/bin/sh
# Copyright (C) 2026 Jonas Brehmer

set -eu

if [ -z "${XDG_RUNTIME_DIR:-}" ]; then
    echo "The TV display needs a local systemd login session." >&2
    exit 1
fi

export XDG_SESSION_TYPE=wayland
export XDG_CURRENT_DESKTOP=labwc
export XCURSOR_PATH=/etc/photobooth-tv/icons
export XCURSOR_THEME=photobooth-tv
if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "$XDG_RUNTIME_DIR/bus" ]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
fi

PROGRAM_DIR="$(cd -- "$(dirname -- "$0")" && pwd -P)"
exec labwc --config-dir /etc/photobooth-tv/labwc --session "systemd-cat -t photobooth-tv $PROGRAM_DIR/kiosk.py"
