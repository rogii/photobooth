<!-- Copyright (C) 2026 Jonas Brehmer -->

# Photobooth Gallery

Photobooth Gallery collects and shares photos from one or more camera-connected booths. Booths keep capturing and queue photos while offline. The Gallery keeps existing event photos available while booths are disconnected.

- **Gallery** runs on Raspberry Pi OS Lite behind an HTTPS reverse proxy. It registers booths, manages shared events and branding, serves public and password-protected photo galleries and slideshows, shows booth status, and provides remote settings and off-device backups. [Gallery setup and administration](gallery/README.md)
- **Photobooth** runs on a camera-connected Raspberry Pi with Raspberry Pi OS Desktop. It provides the Chromium kiosk, local admin, gPhoto2 capture, four-photo collages, and the upload queue. [Booth installation and operation](photobooth/README.md)
- **TV Display** is the planned fullscreen player for one or more Gallery sessions per display. Each TV favors upvoted captures, has a configurable 12-hour default cycle and can show read-only Live uploads from one session. [TV Display design](tv-display/README.md) · [Gallery TV administration design](gallery/README.md#manage-tv-displays)

The booth offers single-photo and four-shot collage modes. Tap a Bluetooth selfie shutter for one photo or hold and release it for a sequence. The battery-powered nRF52840 Photobooth Remote has a dedicated button for each mode. [Capture modes and controls](photobooth/README.md#capture-modes) · [Remote wiring and firmware](remote/README.md)

## Quick Start

On the target Raspberry Pi, connect to the internet and download the shared
installer. The commands below default to the latest production release. If
needed, install the prerequisites with
`sudo apt update && sudo apt install -y curl python3 openssl`.

```sh
curl -fLO https://raw.githubusercontent.com/rogii/photobooth/main/install.py
```

### Provision a booth

Use Raspberry Pi OS Desktop and run the installer as the desktop user.

```sh
python3 install.py --device booth
```

Register the booth under **Gallery Admin → Booths** in the selected environment.
Enter the booth credential in **Persistent settings** in the booth admin
interface on port 8081. For dev, enter the dev credential under **Gallery
environment**. [Booth setup](photobooth/README.md#connect-to-the-gallery)

### Provision a TV

Use Raspberry Pi OS Lite (32-bit) with the display connected. Reboot after the
installer succeeds.

```sh
sudo python3 install.py --device tv && sudo reboot
```

Approve the pairing code shown on the TV under **Gallery Admin → TV Displays**
in the selected environment. [TV setup](tv-display/README.md#install-the-raspberry-pi-kiosk)

### Choose dev or a specific release

Use `--channel dev` for the latest dev release. Add `--version` with a
semantic version or a legacy release number to select a specific release.

```sh
# Latest dev booth
python3 install.py --device booth --channel dev

# Production booth release 2
python3 install.py --device booth --channel production --version 2

# Dev TV prerelease
sudo python3 install.py --device tv --channel dev --version 1.0.1-rc.1 && sudo reboot
```

Register and pair devices in the Gallery for their channel.
[Production Gallery](https://foto.partition.se) · [Dev Gallery](https://fotodev.partition.se) · [Installer guide](device-updates/README.md#install-from-a-github-release)

## Information flow

```mermaid
flowchart LR
    Booth["Camera booth and local photo queue"]
    Gallery["Gallery server"]
    Store[("PostgreSQL and photo storage")]
    Guest["Guest browser"]
    Admin["Gallery administrator"]

    Booth -->|Event sync, photo uploads, and status| Gallery
    Gallery -->|Shared event branding and settings replies| Booth
    Gallery <--> Store
    Guest -->|Password-protected event browsing| Gallery
    Admin -->|Prepare events and manage booths| Gallery
```

Register each physical booth with its own Gallery credential. Start an event on a booth or prepare it in the Gallery, then select that event from each participating booth's session picker. Each booth stores its own originals and contributes its uploads to the shared event. The Gallery keeps new events private until an administrator enables guest access.

Gallery Admin shows each booth's last check-in and current system status. Settings changed locally while a booth is offline update the Gallery when it reconnects. A queued Gallery edit based on older settings is rejected if the booth has since changed them locally.

Gallery setup prompts for an **Owner** username and password. The Owner manages accounts and grants access. **Admins** can enroll booths and TVs, **Event coordinators** manage assigned events, and **Users** can view events shared with them. [Gallery Owner setup and permissions](gallery/README.md#gallery-accounts-and-roles)

Open `/tv` on a browser display and approve its pairing code in Gallery Admin. Each TV can play multiple assigned events, with weighted rotation and an optional Live source. [Browser TV setup](tv-display/README.md#use-a-browser-display)

Closing a Gallery session pauses captures on connected booths. Offline booths keep taking photos, and operators can route selected queued uploads to a new Gallery session. [Session closing and recovery](gallery/README.md#close-a-session-and-recover-queued-captures)

Gallery admins can import ZIPs of older photos as Gallery-only sessions, using browser uploads or archives copied over SCP. [Historical session imports](gallery/README.md#import-a-historical-session)

## Remote device updates

Deploy signed booth and TV application releases through Gallery Admin. See [Remote device updates](device-updates/README.md) for enrollment, signing and rollback.
