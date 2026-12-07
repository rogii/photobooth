# TV Display

## Purpose

The TV Display is a fullscreen browser player for Photobooth Gallery. Each paired browser plays events assigned in [Gallery Admin → TV Displays](../gallery/README.md#manage-tv-displays). A later Raspberry Pi Zero client will open the same Gallery TV URL and add local Wi-Fi setup and physical controls.

## Use a browser display

1. On the TV or its connected computer, open `/tv` at the Gallery's HTTPS address. Switch the browser to fullscreen if desired.
2. On another device or browser profile, sign in to Gallery as Owner or Admin and open **TV Displays**. Enter the code, give the TV a name and choose its event.
3. Playback starts after the TV connects. Keep its browser cookies to reconnect after a restart. Add more events, set their weights, choose one optional Live source, or change the slide interval in Gallery Admin without re-pairing.

If the TV shows a new code, approve it again. The TV waits if it has no assigned event or the event has no eligible photos. [Gallery pairing and media access](../gallery/README.md#tv-setup-and-pairing)

## Browser playback and planned Pi controls

- If no saved Wi-Fi connection reaches the internet, automatically start a temporary, password-protected Wi-Fi hotspot and local setup page.
- Show the hotspot name, password, and setup address on the TV screen, with a QR code where practical, so the installer can connect a phone without attaching a keyboard or using GPIO buttons for setup.
- Let the phone list nearby Wi-Fi networks by scanning from the Pi when supported, and allow manual SSID entry for hidden networks or when scanning is unavailable.
- Save the selected network credentials on the Pi, try the connection immediately, and use the saved network automatically on later boots.
- Open the same stable TV URL on the gallery server on every boot.
- Pair a browser or Pi using a five-minute, single-use code and a separate private registration secret. Save the revocable credential for later visits. [Gallery pairing protocol](../gallery/README.md#tv-setup-and-pairing)
- Fetch current settings and authorization on reconnect or reboot. Clear unauthorized images on revocation or assignment removal. Blank the screen after 30 seconds without authorization refresh.
- Each TV has its own **Cycle duration** (`cycle_hours`, default **12 hours**). Persist the cycle through restarts. At the boundary, start fresh even if some captures never appeared. [Gallery rotation rules](../gallery/README.md#rotation-cycles)
- Target 90% upvoted favorites and 10% unvoted captures when both are available. Favorites can repeat as soon as their own pool runs out. Within each group, use the assigned session weights and favor newer sessions by default.
- Show eligible new uploads from the optional Live source for its configured duration. Queue bursts in arrival order and give regular playback a turn after five consecutive Live captures. Reconnect at the current upload cursor. Live leaves regular rotation history untouched.
- **Live is read-only.** Disable upvotes and reports during Live, including physical button presses and shortcuts. Never apply feedback to the interrupted slide. Returning to it grants no additional vote.
- Refresh the assignment list without re-pairing. Show a waiting state if there are no eligible captures. A closed session can stay in regular rotation, with Live paused until it reopens.
- Play assigned historical imports in regular rotation using their event date for weighting. These sessions are permanently closed to booth uploads. [Historical session import](../gallery/README.md#import-a-historical-session)
- Use GPIO buttons for upvote and previous/next slide controls; a fourth button can provide a playback control such as pause/resume. Wi-Fi and pairing setup should be completed from a phone, not through the buttons. Button presses should have debouncing and visible on-screen feedback.
- Allow one upvote per regular automatic appearance. Manual navigation makes slides ineligible, and resuming autoplay alone does not create a new vote opportunity.

## Proposed implementation

- A lightweight Python service handles GPIO input, local configuration, hotspot fallback, the phone-based Wi-Fi setup page, pairing state, and communication with the gallery API.
- Use Raspberry Pi OS networking tools, preferably NetworkManager where available, to create the temporary access point, scan for networks, save credentials, and switch to the selected venue network. Scanning while the hotspot is active depends on the Wi-Fi adapter and driver; always offer manual SSID entry as a fallback.
- A kiosk browser renders the slideshow from the gallery's stable TV URL. Keep the page and delivered image sizes lightweight for Raspberry Pi Zero hardware.
- Store Wi-Fi credentials, the persistent device identifier and the paired device credential locally with restrictive permissions. Keep generated identity and credentials out of the cloned image. Provide a documented way to reset pairing and Wi-Fi configuration. Resetting the identity requires fresh pairing.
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
5. On first boot after cloning, the Pi derives and saves its device identifier from a namespaced hash of its hardware serial number. It opens the same TV URL as a regular browser and registers. Gallery flags duplicate identities for review.
6. The TV displays a temporary pairing code. Sign in as [Owner or Admin](../gallery/README.md#permission-matrix) and open **Gallery Admin → TV Displays**. Approve the code, name the display and choose its sessions. To match another TV, copy that display's session settings. Each target retains its own cycle duration, slide interval and history.
7. The registering client redeems the approval with its private secret. It stores the returned credential and uses it to load the latest assignments after reboot. Playback access comes from the admin's assignments regardless of guest visibility.

If the saved Wi-Fi connection is unavailable, the Pi returns to hotspot setup and shows the instructions on screen. An unpaired or revoked TV requests a fresh pairing code. Wi-Fi and pairing setup require no GPIO buttons.
