# Photobooth Gallery

Photobooth Gallery collects and shares photos from one or more camera-connected booths. Booths keep capturing and queue photos while offline. The Gallery keeps existing event photos available while booths are disconnected.

- **Gallery** runs on Raspberry Pi OS Lite behind an HTTPS reverse proxy. It registers booths, manages shared events and branding, serves public and password-protected photo galleries and slideshows, shows booth status, and provides remote settings and off-device backups. [Gallery setup and administration](gallery/README.md)
- **Photobooth** runs on a camera-connected Raspberry Pi with Raspberry Pi OS Desktop. It provides the Chromium kiosk, local admin, gPhoto2 capture, four-photo collages, and the upload queue. [Booth installation and operation](photobooth/README.md)
- **TV Display** is the planned Raspberry Pi Zero client for an assigned event slideshow. Pairing, voting, reporting, and moderation are planned. [TV Display design](tv-display/README.md)

The [Photobooth Remote](remote/README.md) is a battery-powered Bluetooth keyboard with two capture buttons. Its documentation includes the wiring guide and firmware.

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
