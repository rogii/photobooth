# TV Display

## Purpose

The TV Display is a planned fullscreen player for Photobooth Gallery. The first playable version runs in a regular browser. A later Raspberry Pi Zero client will open the same Gallery TV URL and add local Wi-Fi setup and physical controls. Each display plays the sessions assigned to it in [Gallery Admin → TV Displays](../gallery/README.md#manage-tv-displays).

## Planned behavior

- If no saved Wi-Fi connection reaches the internet, automatically start a temporary, password-protected Wi-Fi hotspot and local setup page.
- Show the hotspot name, password, and setup address on the TV screen, with a QR code where practical, so the installer can connect a phone without attaching a keyboard or using GPIO buttons for setup.
- Let the phone list nearby Wi-Fi networks by scanning from the Pi when supported, and allow manual SSID entry for hidden networks or when scanning is unavailable.
- Save the selected network credentials on the Pi, try the connection immediately, and use the saved network automatically on later boots.
- Open the same stable TV URL on the gallery server on every boot.
- Generate a stable device code on the Pi's first boot from a namespaced hash of the Pi's hardware serial number, and save it locally. Generate it on each physical Pi after the install image has been cloned, so displays made from the same image get different codes. Include the code in registration and subsequent identification calls to the gallery.
- Until paired, show the device code on the TV. An administrator enters it in Gallery Admin, names the TV, and assigns sessions to it.
- Treat the displayed device code as an identifier, not as a secret. The gallery must enforce a unique constraint on device codes and reject a duplicate registration for review. After pairing, store and use a separate revocable device credential to authorize gallery API calls.
- Reconnect after a network interruption or reboot, fetch the current assignments and settings, and resume playback.
- Rotate among assigned sessions using the display's configured weights and favor newer sessions by default. Within each session, give more-upvoted captures a higher chance of appearing. The selection rules and copying workflow are documented in [Gallery TV administration](../gallery/README.md#manage-tv-displays).
- Show an eligible new upload immediately when it arrives from the display's optional Live session. Use that session's Live duration, queue uploads that arrive together, then resume regular rotation. Start Live from the current state after reconnecting instead of replaying older uploads.
- Refresh the assignment list without re-pairing. Show a waiting state if there are no eligible captures. A closed session can stay in regular rotation, with Live paused until it reopens.
- Play assigned historical imports in regular rotation using their event date for weighting. These sessions are permanently closed to booth uploads. [Historical session import](../gallery/README.md#import-a-historical-session)
- Use GPIO buttons for upvote and previous/next slide controls; a fourth button can provide a playback control such as pause/resume. Wi-Fi and pairing setup should be completed from a phone, not through the buttons. Button presses should have debouncing and visible on-screen feedback.
- Allow the TV to upvote only the currently eligible automatic slideshow appearance. Manual navigation makes slides ineligible, and resuming autoplay alone does not create a new vote opportunity.

## Proposed implementation

- A lightweight Python service handles GPIO input, local configuration, hotspot fallback, the phone-based Wi-Fi setup page, pairing state, and communication with the gallery API.
- Use Raspberry Pi OS networking tools, preferably NetworkManager where available, to create the temporary access point, scan for networks, save credentials, and switch to the selected venue network. Scanning while the hotspot is active depends on the Wi-Fi adapter and driver; always offer manual SSID entry as a fallback.
- A kiosk browser renders the slideshow from the gallery's stable TV URL. Keep the page and delivered image sizes lightweight for Raspberry Pi Zero hardware.
- Store Wi-Fi credentials, the persistent device code, and the paired device credential locally with restrictive permissions. Do not include generated identity or credentials in the image used for cloning. Provide a documented way to reset pairing and Wi-Fi configuration. Resetting or rotating the device code should require a new pairing.
- Install and manage the controller and kiosk startup as systemd user services, running as the normal Pi user rather than root. Use elevated privileges only where the installer needs them to configure system packages, GPIO access, or a network access point.
- Keep the gallery server authoritative for device pairing, session assignment, vote eligibility, and vote counts.

## Proposed folder structure

```text
tv-display/
├── README.md
├── install.sh              # Installs dependencies and configures the Pi client
├── requirements.txt        # Python dependencies for the local controller
├── config.example.json     # Non-secret defaults and gallery server URL
├── display/
│   ├── controller.py       # GPIO input and device state
│   ├── setup.py            # Local Wi-Fi and pairing setup flow
│   └── gallery_client.py   # Registration, pairing, and vote API requests
└── systemd/
    ├── tv-display.service  # Local controller service
    └── tv-kiosk.desktop    # Browser kiosk autostart
```

The Wi-Fi setup mechanism is a temporary access point with a phone-accessible local page. A scan list is preferred where supported; manual network name entry remains the fallback.

## Planned setup and pairing flow

1. Install the TV Display software on the Pi Zero using its installation script.
2. If Wi-Fi is not connected, the Pi starts its hotspot and displays the network name, password, and setup address (optionally as a QR code) on the TV.
3. Connect a phone to the hotspot and open the local setup page. Select a scanned venue network or enter its SSID manually, provide its password, and submit.
4. The Pi saves the credentials, attempts to connect, and turns off the setup hotspot after successful connection. It reuses the saved network on later boots.
5. On first boot after cloning, the Pi derives and persists its device code from its hardware serial number, opens the stable gallery TV URL, and registers with the gallery using that code.
6. Until paired, the Pi displays its persistent device code. In **Gallery Admin → TV Displays**, enter the code, name the display, and choose its sessions. To match another TV, copy that display's session settings.
7. Gallery pairs the display and provides a revocable device credential. The Pi stores that credential and uses it for authorized API calls. After a reboot, it uses the saved identity and credential to load the latest settings. Playback access comes from the admin's assignments regardless of the sessions' guest visibility.

If the saved Wi-Fi connection is unavailable, the Pi should return to hotspot setup and show the instructions on screen. If the TV is unpaired or its credential is revoked, it should show its persistent device code for pairing or re-pairing. GPIO buttons remain available for slideshow controls but are not needed to configure Wi-Fi or pairing.
