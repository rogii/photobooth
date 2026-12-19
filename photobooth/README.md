<!-- Copyright (C) 2026 Jonas Brehmer -->

# Raspberry Pi Photobooth

The photobooth is the camera-connected client in the Photobooth Gallery system. It is designed to run on Raspberry Pi with Raspberry Pi OS Desktop and has been successfully tested on a Raspberry Pi 5. The app uses Flask, Chromium in kiosk mode, gPhoto2 for the camera, and GPIO for the flash. The web interface can also be tried in demo mode on a regular computer.

## Try the interface locally

From the project directory:

```sh
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python app.py --demo
```

Open the kiosk at `localhost:8080` and the regular admin panel at `localhost:8081`. Demo mode creates sample photos without a camera or GPIO.

## Interface languages

Set **Interface language** under **Persistent settings** in either admin panel. The setting applies to the kiosk, both admin panels, the layout picker, and Wi-Fi setup.

English source messages serve as the message IDs and fallback. Flask templates and browser scripts use `t("Message")` with the same catalogs. Use named placeholders such as `{name}` for dynamic values and `boothPlural()` for counted messages. Application messages received as formatted strings from an existing API use the catalog's `patterns` section. Keep user-entered names and filenames as supplied.

To add a language, register its language tag in `localization.py` and add a matching JSON catalog under `locales/`. Run `python3 check-localization.py` to check coverage of marked UI strings and validate placeholders.

## Install on Raspberry Pi

Use Raspberry Pi OS Desktop. Enable automatic desktop login if the kiosk should
start after reboot. Download and run the [shared release installer](../device-updates/README.md#install-from-a-github-release):

```sh
curl -fLO https://raw.githubusercontent.com/rogii/photobooth/main/install.py
python3 install.py --device booth
```

Run the installer as the desktop user, not as root. The script installs dependencies, creates the Python virtual environment, installs a `systemd --user` service, and adds Chromium to the desktop autostart. Chromium is launched with its basic password store so kiosk startup does not ask to create a desktop keyring. It uses `sudo` for system packages and restricted permission to run the shutdown command. The installation user is added to the `gpio` group, and GPIO devices are given read and write access for that group. If the user was recently added to the group, restart the Pi so the service receives the new group access. Also add any other accounts that need to use the flash to the `gpio` group.

The installer stops and masks the desktop user's `gvfs-gphoto2-volume-monitor.service` so automatic camera mounting does not compete with Photobooth for the USB camera.

The installer sets a machine-wide Chromium policy to disable password-saving prompts and password autofill on websites. Existing saved passwords stay in their profiles.

On labwc, the installer sets a transparent cursor theme for the desktop user. The pointer stays hidden during kiosk startup, inside Chromium, and on the desktop. Restart the desktop session to activate the theme. To restore the previous cursor, remove the `# Photobooth touchscreen cursor` comment and the following `XCURSOR_THEME=PhotoboothHidden` line from `~/.config/labwc/environment` and restart the session.

On other Wayland desktops, the kiosk page hides the pointer within its own window. On X11, the kiosk launcher uses `unclutter` to hide the pointer at startup and after one second of inactivity.

The kiosk is available locally on port 8080. The regular admin panel uses port 8081.

Restart the service and view its status or logs with:

```sh
systemctl --user restart photobooth.service
systemctl --user status photobooth.service
journalctl --user -u photobooth.service -f
```

Chromium reconnects after the service restarts. Connect the camera via USB. Check the camera with:

```sh
gphoto2 --auto-detect
gphoto2 --capture-preview --filename /tmp/preview.jpg
```

## Boot splash and kiosk startup

On Raspberry Pi OS, the release installer installs the Photo Booth Plymouth theme and enables the boot splash. Reboot to see the change. On Raspberry Pi OS Desktop with labwc and automatic desktop login, the same image stays behind Chromium as it starts. The wallpaper and panel start when you choose **Exit to desktop** or if the kiosk fails to start.

If the system labwc autostart uses different commands to start the wallpaper and panel, the installer keeps that configuration and uses the regular desktop autostart.

To restore the previous Plymouth theme, use the theme name recorded in `/etc/plymouth/photobooth-previous-theme`:

```sh
sudo plymouth-set-default-theme --rebuild-initrd "$(cat /etc/plymouth/photobooth-previous-theme)"
```

If no previous theme was recorded, choose one from `sudo plymouth-set-default-theme --list`. If the boot splash was previously disabled, you can turn it off again in Raspberry Pi Control Centre.

To restore the regular desktop startup, restore `/etc/xdg/labwc/autostart.before-photobooth` to `/etc/xdg/labwc/autostart`, remove the `labwc/photobooth-kiosk` symlink from your user configuration directory, and reboot.

## Features

- All captures are stored directly in the session photo folder with timestamped filenames (`YYYYMMDD-HHMMSS-microseconds.jpg`). Four-photo mode stores its original frames and collage there; each saved capture appears on the local Photo Wall, and the Gallery receives the original collage and its individual frames. When a session overlay is active, composited copies are stored in that session’s `overlay/` folder with `_overlay` added before the file extension. The overlay image and pause state are configured per session.
- The default Side gallery layout shows the latest capture in full on the left with recent captures stacked on the right. Triggering a capture moves the previous photo to the top of the right column and starts the countdown in the large frame. Four-photo sequences start at photo 1 of 4 with at least three seconds to get ready. On the SD-card path, the next pose countdown starts while the camera finishes saving the previous shot. If the camera is still busy at the next trigger, the booth waits before taking that shot. The countdown switches directly to preparation feedback at zero. A countdown of 0 starts capture immediately.
- On cameras that report a writable memory card as capture target 1, four-photo mode keeps one camera connection open for all four shutter triggers and saves the JPEGs on the card first. The extra pause between countdowns defaults to zero. After the fourth shot, the booth downloads those frames in order and builds the collage. It keeps the card copies when **Save on camera** is enabled. Other cameras use per-shot downloads.
- When a camera reports a supported JPEG-only format, the booth waits for the first new frame and proceeds as soon as it arrives. Other formats use gPhoto2's standard capture path.
- During photo preparation, the kiosk estimates progress from the average of up to three recent captures of the same type in the active session. The estimate measures from the end of the final countdown to the finished image. Demo captures keep separate timing samples.
- The new photo stays in the large frame until the next capture starts. Press `A` for another photo or `B` for a four-photo sequence.
- On startup, the kiosk on port 8080 shows a list of saved, visible sessions, newest first, or lets you create a new session using the on-screen keyboard. The regular admin panel on port 8081 retains its existing session, capture, settings, and ZIP download features. A separate local admin page can be opened from the kiosk by holding the internet or hotspot status in the footer and entering the PIN (default `1234`). From there, photos can be previewed and moved to a `deleted/` folder without being permanently removed, and the Raspberry Pi can be shut down. The session ZIP includes moved photos and the session’s `capture-timings.json` file when available. A session can be pinned on the display so it is restored after reboot and the kiosk skips the selection dialog. Unpinning or stopping the session returns the kiosk directly to session selection. The hotspot name replaces internet status while the hotspot is active.
- The admin page on port 8081 shows booth and host status above a menu that opens each group of controls. Select **Remove captures** in the menu to preview photos, filter by session, and move selected captures to the `deleted/` folder.
- Use **Footer logos** on port 8081 to choose a standard emoji or upload a PNG, JPEG, or WebP up to 2 MB. Select a logo to show it beside the session name in the Photo Wall footer. Select it again to deactivate it. This booth's selection applies across sessions and survives a restart. A linked event's logo takes priority. Uploads sync with the configured Gallery when connected, and downloaded logos remain available offline. Use **Hide** to remove an upload from this booth's selector.
- In **Persistent settings** on port 8081, selections save immediately, and text or number edits save when you leave the field or press Enter. A green checkmark appears next to each saved setting. Changes persist across restarts.
- In **Persistent settings** on either admin interface, choose a **Capture aspect ratio** of 16:9 (default), 3:2, 4:3, 1:1, or 9:16. The booth center-crops new photos and uses the selected ratio for four-photo collages. The kiosk and admin photo grids display existing captures at the selected ratio without rewriting the saved files.
- The kiosk checks the PIN as soon as the last digit is entered. Set a new four-digit PIN in **Persistent settings** on port 8081, or select **Change admin PIN** in local admin and enter it twice. Existing longer PINs can still be used until changed.
- Select **Exit to desktop** in local admin to close Chromium and return to the Raspberry Pi desktop. The photobooth service continues running. Open **Photobooth Kiosk** from the desktop or the **Graphics** menu to return to the kiosk.
- Set **GPIO flash** in the booth admin to match the installed hardware. Turn it off when the camera fires a hot-shoe flash. Do not drive LED strips directly from the Pi; use a suitable transistor/MOSFET or LED controller and a separate power supply.
## Connect to the Gallery

1. Register the booth in **Gallery Admin → Booths**. Open **Persistent settings** in the booth's admin panel on port 8081, then enter the Gallery's HTTPS upload endpoint and the booth's own credential. The matching `config.json` settings are `upload_url` and `upload_token`.
2. Start a session or select a prepared event from **Join a Gallery event** in the kiosk session picker or the port 8081 **Sessions** panel. Other registered booths can join the same event. Gallery-prepared overlays and event logos are available offline after download.
3. Select the booth in **Gallery Admin → Booths** to monitor connection status, uptime, disk space, captures since boot, and the upload queue. You can also edit its capture and appearance settings, change its local admin PIN, and manage its Wi-Fi and Bluetooth remote.

On startup, a configured booth checks the Gallery for events before showing its saved sessions. Gallery events available to join appear first. If the Gallery is unreachable, use a saved session, including any event already joined on that booth, or start a new one. The list refreshes when the Gallery becomes reachable.

Photos queue while the Gallery is unreachable, including captures moved to Deleted. The booth sends the unoverlaid capture, its saved overlay version when present, and individual sequence frames. Gallery admins can download those files or an event ZIP. When an administrator moves a capture to Deleted in the Gallery, its originating booth moves the local capture bundle to Deleted on its next check-in. Booth photo walls show captures made on that booth. The kiosk footer shows the upload status. Each booth keeps its local photos and settings, and reports any settings changed offline the next time it checks in. Gallery administration uses the booth's outbound HTTPS connection. [Gallery setup and administration](../gallery/README.md)

To erase captures from a session, open the photo grid in local admin or **Remove captures** in the booth's remote admin. Move the captures to **Deleted**, switch to the **Deleted** view, select the captures, and confirm **Delete permanently**. Remote admin requires the booth PIN for this action. The booth removes the original, overlay and sequence shots from its storage and future session ZIPs. Its Gallery copy is erased on reconnect. Camera cards, existing backups and downloaded ZIPs are outside this action.

### Switch a booth to Gallery dev

1. Register the booth separately at [fotodev.partition.se](https://fotodev.partition.se/) in **Gallery Admin → Booths**. Keep the dev credential separate from the production Gallery credential.
2. Open **Persistent settings → Gallery environment** in either booth admin. Select **Gallery dev · fotodev.partition.se**, enter the dev booth credential, and select **Apply Gallery settings**. On port 8081, enter the booth admin PIN to authorize the change. The booth app restarts and shows **GALLERY DEV** in its session picker and capture footer.
3. Join or create a session in dev and capture as usual. The booth checks in to dev, and production shows it as offline after the normal check-in timeout. To resume production, select **Production** in the same settings.

Each environment keeps its own session catalog, local photos, overlays, Gallery event links, upload queue, and recovery records. Dev data lives beside the production data directory with a `-dev` suffix, normally `~/Photobooth-dev`. A pending capture stays in the queue where it was created and resumes uploading when that environment is selected again. Camera settings, the admin PIN, Wi-Fi, and Bluetooth pairing apply to the booth in either environment.

### Recover uploads to a closed Gallery session

Once the booth learns that Gallery closed a session, the kiosk shows an amber **Gallery session closed** warning beside the footer upload indicator, with a waiting capture count when available. Connected booths block the shutter for that session. Switch to an open session or reopen it to resume. If the booth cannot reach Gallery, captures continue locally, and a sequence interrupted by closure keeps its earlier frames as individual photos. The queue and warning survive a reboot or loss of connectivity. The warning clears once the booth has a valid active destination and no uploads held by the closure.

1. On `session_closed`, hold affected jobs without repeatedly sending image files. Report their capture IDs on check-in and continue uploading other sessions. Resume on reopening or a confirmed route.
2. Open **Upload recovery** from local or remote booth admin. Review the source and pending captures, select the captures to move, name a new Gallery session, and confirm. Enter the booth PIN when using remote admin. Save this exact list of IDs and a stable operation ID, even offline. Later captures stay outside the request.
3. Submit the saved request on reconnect. Booth admin shows **Waiting for Gallery** until it can submit its saved snapshot. Show the accepted destination and completed, waiting and failed counts. If another route overlaps, show its destination and ask for confirmation of the remaining captures.
4. Keep queue files until Gallery acknowledges the capture and its variants or confirms a purge. Preserve the original booth session and upload key in receipts and deletion requests. A destination closure holds new transfers until it reopens. The originals and photo wall stay in their local session. Use the session picker to switch future captures separately.

If a Gallery Owner or Admin also requests deletion on the booths, each linked booth processes that request when it next syncs. The booth waits for any capture in progress to finish, then permanently removes the local session and its queued captures. It acknowledges the request only after the local cleanup completes.

Gallery Admin can also route the affected queue or reopen the original session. All three admin surfaces use the same routing decision. If another operator already routed the same uploads, the booth displays that destination and continues the existing transfer. [Gallery recovery workflow](../gallery/README.md#close-a-session-and-recover-queued-captures)

## Settings

Open **Capture layout** in the remote admin on port 8081 or the PIN-protected local admin to preview and choose Side gallery, Filmstrip, Event sidebar, Spotlight, Contact sheet, or Print table. The same page previews the event name in eight fonts. The installer provides the font files so the kiosk and admin previews also work offline. Selecting a layout or font applies it to the kiosk and saves it across sessions and restarts. Side gallery is the default. In every layout, the countdown and photo preparation take the place of the latest capture until the new result is ready.

Use the admin panel to change the single-photo countdown, the countdown before the first shot of a four-photo sequence, the camera lead, the time between shots, and the number of thumbnails in the side gallery. During a countdown, the camera lead sets how far before zero the booth triggers the camera. The first sequence shot always gets at least three seconds. Later shots show the shot number with the same capture message and use the **Between shots seconds** setting for the pause. Changes are saved persistently to `config.json`. Other hardware and upload settings remain in the same file.

In **Persistent settings** on port 8081, set **Save captures on camera** to **On** to keep a copy of each captured photo on the camera’s memory card. This includes each individual frame of a four-photo sequence. The booth downloads photos in both modes. The setting defaults to **Off**.

The installer must be run as the desktop user because it installs a user service and an autostart file in that user's home directory.

## Wi-Fi setup and fallback hotspot

The installer disables Wi-Fi power saving by default for NetworkManager-managed adapters. The default takes effect on the next Wi-Fi connection and applies to saved profiles that use the system default.

The Pi needs a NetworkManager-managed Wi-Fi adapter with access-point support. After a Wi-Fi drop, the service gives NetworkManager at least 20 seconds to reconnect. It also checks for internet access over HTTPS and starts recovery after two failed checks about 12 seconds apart. The service tries up to two saved connections with autoconnect enabled before opening the WPA2-protected setup hotspot. The Photo Wall footer and session picker show when the hotspot is active.

While the hotspot is active, the service checks for saved networks about once a minute and keeps trying until a connection restores internet access. With a single Wi-Fi adapter, a join attempt can briefly interrupt the hotspot. If the attempt fails or the network still has no internet access, the service restores the hotspot. A manual scan from Wi-Fi setup postpones the next automatic attempt for a minute.

On the booth touchscreen, tap **Hotspot active** in the footer, sidebar or session picker to open Wi-Fi setup without the admin PIN. Scan for a network or enter its name manually, enter the Wi-Fi password if required, and choose **Join network**. Use **Back to booth** to return to the session picker or Photo Wall, including when you want to keep using the booth offline. Hold the footer or sidebar status to open the PIN-protected local admin panel. Remote Wi-Fi setup still uses the admin interface.

| Hotspot setting | Value |
| --- | --- |
| Network name (SSID) | `Photobooth Setup` |
| Password (PSK) | `photobooth-setup` |
| Raspberry Pi address | `10.42.0.1` |
| Admin page | [http://10.42.0.1:8081](http://10.42.0.1:8081) |

1. Connect your device to **Photobooth Setup**, or open port 8081 on the Pi's current address if it is already on Wi-Fi. Stay connected if your device reports that the hotspot has no internet access.
2. Under **Wi-Fi setup**, select **Scan for networks** and choose one. You can also enter the network name and security manually. Use **Hidden network** for a network that does not broadcast its name. The guide supports open, WPA/WPA2 Personal, and WPA3 Personal networks. Some adapters can only show recent scan results while hosting the hotspot.
3. Enter the Wi-Fi password if required and the booth's admin PIN, then select **Join network**. The Pi saves a successful connection for future boots. If it cannot join, it tries to restore the previous Wi-Fi connection or the setup hotspot.
4. Join the new network on your device and reopen the admin page using the Pi's new address or the `.local` hostname shown during the switch. If the switch failed, reconnect to the previous network and reopen the page to see the result.

The hotspot credentials are shared across installations. Use a distinct admin PIN for each booth. Changing the PIN from **Persistent settings** requires the current PIN.

## Command-line capture

With a session active, run these commands from the repository root. Each command uses the booth’s configured countdown and returns when the booth accepts the request.

```sh
./photobooth/capture
./photobooth/capture --sequence
```

The default target is the local kiosk on port 8080. From a development computer, pass the Pi’s kiosk URL, for example `./photobooth/capture --url http://photobooth.local:8080`. The command uses Python 3’s standard library and also works with a booth running in demo mode.

## Capture modes

**Single photo** takes one picture. **Four-shot sequence** takes four pictures and combines them into a collage. Each capture starts in the mode selected by the button or gesture.

| Control | Single photo | Four-shot sequence |
| --- | --- | --- |
| Bluetooth selfie shutter | Tap and release the shutter button. | Hold the shutter button for at least 1 second, then release it. |
| [nRF52840 Photobooth Remote](../remote/README.md) | Press the single-photo button (SW1, sends `A`). | Press the sequence button (SW2, sends `B`). |

Change the selfie shutter threshold under **Bluetooth remote → Long press time (seconds)** in local admin or remote admin on port 8081. The default is 1 second.

## Bluetooth capture remote

1. Run the release installer on the Pi to install BlueZ and Linux input support. Reboot after the installer adds the user to the Bluetooth input group.
2. On the booth screen, unlock local admin with the admin PIN. Put the remote in pairing mode, then use **Bluetooth remote → Scan for remotes**. The same controls are available on port 8081 and in Gallery Admin when the booth is online.
3. Choose the remote by name or Bluetooth address and select **Pair or reconnect**. Wait for **Bluetooth remote connected**, then test it with a photo session active.

Photobooth listens for volume-up and volume-down from selfie shutters and for `A` and `B` from Bluetooth HID keyboards, including devices paired through Raspberry Pi OS. Capture works regardless of browser focus, and monitoring resumes automatically when a device reconnects with a different input ID. Photobooth takes exclusive keyboard access only for the remote saved in Admin. Other Bluetooth keyboards continue to send their keystrokes to desktop applications as well.

On Raspberry Pi OS desktops using `wf-panel-pi`, the installer removes the Bluetooth widget from the kiosk user's panel so it cannot open a connection dialog over the kiosk. Pairing is available in Photobooth Admin. Restart the desktop session if it was already running during installation.

The selected remote is saved across restarts. While it is disconnected, the booth periodically tries to reconnect using the saved pairing. If BlueZ leaves a connection attempt pending or connects without providing a capture input device, the booth resets the connection for that remote and retries with the same pairing. Bring a sleeping remote back within range and press its button to wake it. If it goes back to sleep before reconnecting, press it again while in range. You can also use **Pair or reconnect** in admin.

The Photo Wall footer tracks the remote saved in Admin. When there is no saved remote, it tracks any Bluetooth HID device with supported capture keys. The footer begins showing connection status after the first connection of the active photo session.

When a saved remote is disconnected, the idle kiosk prompts guests to wake it. The prompt clears when the remote's input is available again.

Select **Forget button** in the admin panel to remove the pairing from the Pi and clear Photobooth's saved selection. Scan and pair again to use the remote.
