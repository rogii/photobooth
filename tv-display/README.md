<!-- Copyright (C) 2026 Jonas Brehmer -->

# TV Display

## Purpose

The TV Display is a fullscreen browser player for Photobooth Gallery. Each paired browser plays events assigned in [Gallery Admin → TV Displays](../gallery/README.md#manage-tv-displays). A Raspberry Pi Zero 2 W can open the same URL automatically at boot.

## Use a browser display

1. On the TV or its connected computer, open `/tv` at the Gallery's HTTPS address. Switch the browser to fullscreen if desired.
2. On another device or browser profile, sign in to Gallery as Owner or Admin and open **TV Displays**. Enter the code, give the TV a name and choose its event.
3. Playback starts after the TV connects. Keep its browser cookies to reconnect after a restart. Add more events, set their weights, choose one optional Live source, or change the slide interval in Gallery Admin without re-pairing.

If the TV shows a new code, approve it again. The TV waits if it has no assigned event or the event has no eligible photos. [Gallery pairing and media access](../gallery/README.md#tv-setup-and-pairing)

## Install the Raspberry Pi kiosk

1. In Raspberry Pi Imager, choose **Raspberry Pi OS Lite (32-bit)** based on Debian Trixie. Set up an administration account and SSH. Give the Pi internet access for the initial package installation, for example by preconfiguring Wi-Fi in Imager. Boot the Pi with its HDMI display connected.
2. Log in over SSH or on the local console. Download and run the [shared release installer](../device-updates/README.md#install-from-a-github-release), then reboot.

   ```sh
   curl -fLO https://raw.githubusercontent.com/rogii/photobooth/main/install.py
   sudo python3 install.py --device tv
   sudo reboot
   ```

3. If the TV starts a setup hotspot, [use your phone to enter the Gallery address and join Wi-Fi](#connect-the-tv-to-venue-wi-fi). If the Pi already has a network connection, use a keyboard and select **Open Local Admin** on the TV. Enter the Gallery's HTTPS address, such as `https://gallery.example.com`, and select **Save Gallery**.
4. When Gallery is reachable, the TV opens its player and shows a pairing code. Approve it in **Gallery Admin → TV Displays**. Once a session is assigned, reboot again and confirm that the slideshow resumes using the existing pairing.

To prepare a reusable image, install over Ethernet and capture the image before the first kiosk boot. Keep venue Wi-Fi profiles and device-specific administrator credentials out of the image. Each Pi saves its own Gallery address, Wi-Fi settings and pairing during setup.

The installer configures the first local console to sign in as the dedicated `photobooth-tv` user and run Labwc. It uses Cog with WPE WebKit on ARMv6 Raspberry Pi models such as the original Pi Zero W, and Chromium on newer models such as the Pi Zero 2 W. The browser shows the local connection status until Gallery is reachable. During a brief Gallery outage, the player reconnects in place. The kiosk reopens the online player using its saved browser data after a browser exit or when Gallery recovers after two or more missed health checks. Upgrading an existing kiosk with the installer preserves its Gallery address and pairing when it keeps the same browser.

On ARMv6 devices, the kiosk waits for an HDMI display before starting Cog. A paired Pi can still report its status and receive confirmed restart and shutdown requests in Gallery Admin while HDMI is disconnected.

## Playback from the Pi

After pairing, the Pi downloads display previews for the sessions assigned in Gallery Admin and runs the slideshow locally. Existing pairings carry over. The Pi checks Gallery for updates about every 30 seconds, and new captures join the library as they download. The Pi uses the synchronized display settings for rotation, event weights, grids, and the optional Live source.

The kiosk can start and continue playing its saved library without internet access after the first sync. A connection popup shows when it is retrying, and local playback continues underneath. Changes to assignments, visibility, and pairing take effect when the Pi next reaches Gallery. Until then, it uses the last synchronized library.

The cache holds up to 2 GiB of previews per Gallery pairing, keeps at least 256 MiB available on the disk, and prioritizes newer captures when space is limited. Gallery browser displays still use the online player.

Gallery Admin updates the player status and the Pi's last report automatically. A paired Pi reports its hostname, uptime, Wi-Fi network, IP addresses, operating system, free storage and pending package updates. The installer configures APT to refresh its package lists daily. Pending updates are shown for information.

Run `journalctl -b -t photobooth-tv` for player messages and `journalctl -b -u getty@tty1.service` for console startup. Use **Open Local Admin** from the connection status screen to correct the Gallery address. You can also pass a Gallery URL to the installer and reboot. To disable kiosk startup, remove `/etc/systemd/system/getty@tty1.service.d/zz-photobooth-tv.conf` and reboot.

### HDMI-CEC standby

Set **Daily slideshow hours** in Gallery Admin, then enable **Put the TV in HDMI-CEC standby outside slideshow hours**. Enable HDMI-CEC on the TV and connect it to the Pi's primary HDMI output, which uses `/dev/cec0`. The Pi keeps the last synchronized schedule during outages and stays on to resume playback and send a wake command at the start time. A TV that ignores HDMI-CEC commands still gets a blank slideshow outside its hours.

The kiosk installer installs `cec-ctl` and grants the kiosk account access to the adapter. If an existing installation was updated through the application updater, install the OS dependency with `sudo apt-get install v4l-utils`, add the account to the adapter's group with `sudo usermod -aG video photobooth-tv`, and reboot before enabling standby.

## Connect the TV to venue Wi-Fi

If no saved network connects after about 40 seconds, the TV starts a password-protected setup hotspot. Scan the **Connect to Wi-Fi** code with your phone camera, or join manually using the displayed network name and password. Open the setup address shown on the TV, enter the Gallery's HTTPS address and select **Save Gallery**. Then enter the exact network name and a WPA/WPA2-Personal password, or select **Retry saved Wi-Fi**. Use a 2.4 GHz network.

While its hotspot is active, the TV checks for saved Wi-Fi networks every 60 seconds. A retry can briefly disconnect your phone from the hotspot. If the hotspot returns, reconnect your phone to it and reopen the setup page. After a successful connection, the TV saves the network for future boots and opens Gallery when reachable.

When using Wi-Fi, the TV checks Gallery every 30 seconds and tries an independent HTTPS endpoint if Gallery fails. If both checks fail twice in a row, the TV reconnects to the saved network. It waits at least five minutes between reconnect attempts. The player shows a connection popup with a retry countdown after 10 uninterrupted minutes without Gallery. A successful connection clears the warning and resets the timer.

The installer keeps the system journal across reboots with a 64 MB storage limit. Check the current boot with `sudo journalctl -b -u photobooth-tv-network.service -u NetworkManager.service -u wpa_supplicant.service`. Use `-b -1` for the previous boot. To stop automatic Wi-Fi recovery, run `sudo systemctl disable --now photobooth-tv-portal.service photobooth-tv-network.service` and reboot so the Wi-Fi adapter returns to its normal startup behavior.

## Browser playback and planned Pi controls

- Open the same stable TV URL on the gallery server on every boot.
- Pair a browser or Pi using a five-minute, single-use code and a separate private registration secret. Save the revocable credential for later visits. [Gallery pairing protocol](../gallery/README.md#tv-setup-and-pairing)
- Fetch current settings and authorization on reconnect or reboot. Clear unauthorized images on revocation or assignment removal. Blank the screen after 30 seconds without authorization refresh.
- Each TV has its own **Cycle duration** (`cycle_hours`, default **12 hours**). Persist the cycle through restarts. At the boundary, start fresh even if some captures never appeared. [Gallery rotation rules](../gallery/README.md#rotation-cycles)
- Target 90% upvoted favorites and 10% unvoted captures when both are available. Favorites can repeat as soon as their own pool runs out. Within each group, use the assigned session weights and favor newer sessions by default.
- Show eligible new uploads from the optional Live source in a centered overlay against the blurred regular slide. Queue bursts in arrival order and give regular playback a turn after five consecutive Live captures. When Live ends, resume the regular slideshow with a full interval. Live photos stay out of regular rotation until the other eligible photos have had a turn. A single eligible capture follows the normal rotation. Reconnect at the current upload cursor.
- **Live is read-only.** Disable upvotes and reports during Live, including physical button presses and shortcuts. Never apply feedback to the interrupted slide. Returning to it grants no additional vote.
- Refresh the assignment list without re-pairing. Show a waiting state if there are no eligible captures. A closed session can stay in regular rotation, with Live paused until it reopens.
- Play assigned historical imports in regular rotation using their event date for weighting. These sessions are permanently closed to booth uploads. [Historical session import](../gallery/README.md#import-a-historical-session)
- Use GPIO buttons for upvote and previous/next slide controls; a fourth button can provide a playback control such as pause/resume. Use a phone for hotspot setup and Gallery Admin for pairing. Button presses should have debouncing and visible on-screen feedback.
- Allow one upvote per regular automatic appearance. Manual navigation makes slides ineligible, and resuming autoplay alone does not create a new vote opportunity.
