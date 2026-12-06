# Photobooth Gallery

## Purpose

Photobooth Gallery is a separately hosted web app for browsing photos uploaded by photobooth installations. Guests can browse existing photos while a booth is offline. The Gallery supports individually registered booths, shared events, event branding, private-by-default photo browsing and slideshows, remote booth administration, and configurable off-device backups. The Gallery also supports capture previews, upvotes, and report review. TV pairing is planned.

## Planned capabilities

- Provide a full-screen slideshow web experience for paired TV display devices.
- Let a paired TV upvote the photo currently on screen, once for each automatic slideshow appearance. A later automatic appearance makes that TV eligible to vote for the photo again.
- Use vote totals to increase a photo's relative chance of appearing in the slideshow, while keeping new or unvoted photos in rotation and avoiding immediate repeats.

## Architecture and planned extensions

- **Backend:** Flask accepts the existing booth multipart upload protocol.
- **Production serving:** Gunicorn runs under systemd behind Caddy. The edge reverse proxy terminates HTTPS.
- **Database:** PostgreSQL stores event and photo records, booth credentials and status, short-lived settings requests, backup settings, upvotes, and reports.
- **Image storage:** A persistent media directory outside the web root stores original JPEGs and generated display images under server-generated identifiers.
- **Browser UI:** Server-rendered pages handle administration and photo browsing.
- **Slideshow updates:** The browser refreshes the slideshow's photo list as captures arrive or are moved to Deleted.
- **TV display API:** Provide registration, pairing, session assignment, slideshow data, and vote endpoints for the separately deployed TV client. After its local phone-based Wi-Fi setup connects it to the internet, each Pi opens the same stable gallery URL. On first boot after the install image is cloned, the Pi derives and persists a device code from a namespaced hash of its hardware serial number. It includes this code in registration and later identification calls so the gallery recognizes the same display after reboot. An unpaired TV shows this code; an administrator enters it in the gallery admin interface and assigns a session. Treat the visible code as an identifier, not as an authorization secret. Enforce uniqueness in the database and flag duplicate registration for review. After pairing, issue a separate revocable device credential for authorized API calls.

Deploy the Gallery independently of the booth and the planned [TV Display](../tv-display/). The booth handles capture and upload retries, and the Gallery keeps browsing available when a booth is offline.

## Raspberry Pi setup

Use 64-bit Raspberry Pi OS Lite, Ethernet, and a DHCP reservation. Install the system and Gallery media on an SSD. These instructions use a dedicated Pi with local PostgreSQL and an HTTP origin behind an HTTPS edge reverse proxy. If using a separate SSD for media, mount it at `/var/lib/photobooth-gallery/media` and add it to `/etc/fstab` before setting permissions or starting the service.

### Install the runtime

Run these commands on the Gallery Pi from the repository root or from an unpacked copy of the Gallery source.

```sh
sudo apt update
sudo apt install postgresql libpq5 python3-venv openssl caddy avahi-daemon rsync openssh-client
sudo useradd --system --user-group --home-dir /var/lib/photobooth-gallery \
  --shell /usr/sbin/nologin photobooth_gallery
sudo install -d -m 0755 /opt/photobooth-gallery
sudo install -d -o photobooth_gallery -g photobooth_gallery -m 0700 /var/lib/photobooth-gallery/media
sudo install -m 0644 gallery/app.py gallery/backup.py gallery/booth_admin.py gallery/capture_media.py gallery/localization.py gallery/schema.sql gallery/requirements.txt /opt/photobooth-gallery/
sudo cp -R gallery/templates gallery/static gallery/locales /opt/photobooth-gallery/
sudo install -m 0755 gallery/deploy/galleryctl /usr/local/bin/galleryctl

sudo systemctl enable --now postgresql avahi-daemon
sudo -u postgres createuser photobooth_gallery
sudo -u postgres createdb --owner=photobooth_gallery photobooth_gallery
sudo python3 -m venv /opt/photobooth-gallery/.venv
sudo /opt/photobooth-gallery/.venv/bin/pip install -r /opt/photobooth-gallery/requirements.txt
```

The PostgreSQL URL uses the local Unix socket with peer authentication. Keep the database local to the Pi.

### Configure and start the services

Create the environment file once. Keep its credentials on the Pi and in a password manager. Running the following commands again would replace those credentials.

```sh
sudo install -o root -g photobooth_gallery -m 0640 gallery/deploy/gallery.env.example /etc/photobooth-gallery.env
sudo sed -i "s/^GALLERY_SECRET_KEY=$/GALLERY_SECRET_KEY=$(openssl rand -hex 32)/; s/^GALLERY_ADMIN_PASSWORD=$/GALLERY_ADMIN_PASSWORD=$(openssl rand -hex 24)/" /etc/photobooth-gallery.env
sudo install -m 0644 gallery/deploy/photobooth-gallery.service \
  gallery/deploy/photobooth-gallery-backup.service gallery/deploy/photobooth-gallery-backup.timer \
  /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now photobooth-gallery photobooth-gallery-backup.timer
curl --fail http://127.0.0.1:8000/healthz
```

Gunicorn listens on loopback. The systemd service initializes the schema before launching Gunicorn and restarts it if it fails. Check startup errors with `sudo journalctl -u photobooth-gallery -n 50 --no-pager`.

### Connect the edge reverse proxy

Caddy serves the Gallery over HTTP on port 80. Gunicorn listens only on loopback. On a dedicated Gallery Pi, install the supplied Caddyfile. If Caddy already serves another app, integrate the Gallery route into its existing configuration.

```sh
sudo install -m 0644 gallery/deploy/Caddyfile /etc/caddy/Caddyfile
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl enable --now caddy
sudo systemctl reload caddy
curl --fail http://127.0.0.1/healthz
```

At the edge proxy, point the Gallery's HTTPS hostname at `http://<gallery-pi-address>:80`. Forward the original `Host` header and use the edge HTTPS hostname for admin access, booth uploads, and guest links. Keep port 80 on a private network between the edge and the Pi, and leave the Gallery's secure session cookies enabled.

For per-client login limits, have the edge set `X-Forwarded-For` to the verified client IP and `X-Forwarded-Proto` to `https`. Run `sudo systemctl edit caddy` and add a drop-in with the edge address as seen by the Pi:

```ini
[Service]
Environment="GALLERY_EDGE_PROXY_IP=192.0.2.14"
Environment="GALLERY_PUBLIC_HOST=gallery.example.com"
```

Replace the example address and hostname, then reload Caddy. Direct browser requests to the Pi redirect to the HTTPS hostname so the browser can use the secure session cookie. The origin health endpoint remains available over HTTP. Test `/healthz` and an admin sign-in through the edge HTTPS hostname.

### Register booths and share an event

1. Open `https://gallery.example.com/admin` using the Gallery's real hostname. Retrieve the administrator password on the Pi with `sudo sed -n 's/^GALLERY_ADMIN_PASSWORD=//p' /etc/photobooth-gallery.env`.
2. In **Booths**, register each installation with a distinct name and copy its one-time credential. Configure that booth's **Persistent settings** with the Gallery upload endpoint (for example `https://gallery.example.com/api/uploads`) and its own **Gallery booth credential**. Check any existing upload queue before enabling delivery. It will try to send queued photos as well as future captures.
3. Start a new session on one booth. Its event appears in Gallery **Manage events** once the booth syncs, even before its first capture. On another registered booth, choose the same event from the kiosk session picker or from **Sessions → Join a Gallery event** in remote admin. Both booths then upload to that event. Identical session names remain separate when the booths start them independently.
4. Choose how to share the event under **Manage events**. Keep it unlisted and set a guest password before sharing its link, or make it public to list it on the Gallery home page. The Gallery shows the booths linked to each event.
5. Rotate or revoke credentials through **Booths**. Rotation keeps a booth's identity and event memberships. The CLI equivalents are `galleryctl add-booth`, `rotate-booth-token`, and `revoke-booth` run as `photobooth_gallery`.

The **Booths** page updates its status cards automatically while open. It shows the last check-in, uptime, captures since boot, photo disk usage, Wi-Fi network and address, active session, upload queue, and hardware status. Offline booths retain their last reported values.

Event sync runs in the background. Booths check the Gallery for shared events at startup and list them above saved sessions. If the check fails, the booth offers its saved sessions, including events it has already joined. A booth can start a session offline and publish it when it reconnects. Each booth stores its own photos and capture settings. Stopping or hiding a session affects that booth's capture workflow. Existing Gallery links and uploads remain valid, and a registered booth can join an existing Gallery event.

### Publish an event to the Gallery home page

Set **Visibility** to **Public** when preparing an event or under **Manage events → Edit event and branding**. Visitors can open public events and their slideshows from the home page without a password. Each listing shows up to three randomly selected active captures when photos are available. Deleted captures are hidden.

Open **Share via QR code** on a public or password-protected session to display or download a PNG linking to that gallery. Password-protected sessions still require the guest password after scanning. Session titles show the event logo when configured, or the logos reported by the booths for that session.

Existing and newly created events default to **Unlisted**. Unlisted events with a guest password require their direct link and password. Switching a public event back to unlisted removes it from the home page and restores any previously configured guest password. If no guest password is configured, only administrators can open the event. Changing or disabling an unlisted event's password revokes its existing guest sessions.

### Manage a registered booth

In **Gallery Admin → Booths**, select a booth to see its connection state, last check-in, uptime, available photo storage, captures since boot, active session, upload queue, camera, flash, Wi-Fi, and Bluetooth remote. A completed single photo or collage counts as one capture. On Raspberry Pi, the count survives a booth service restart and resets at the next system boot. Counting starts when the updated client first runs.

Update each booth to a release with Gallery administration support before using its dashboard. The booth checks in over its existing Gallery HTTPS connection every five seconds. The Gallery shows **Offline** after 30 seconds without a check-in and keeps the last reported settings visible. When the booth reconnects, its current local settings replace the previous snapshot, including changes made offline. The Gallery checks the settings revision when applying an edit so a queued request cannot overwrite a newer local change. The Gallery displays whether the booth applied a request, reported a failure, or let it expire.

Use the dashboard to edit capture and appearance settings, change the local admin PIN, scan or join Wi-Fi networks, and discover, pair, or forget Bluetooth remotes. A Wi-Fi change may temporarily take the booth offline. The booth's Gallery endpoint and credential are provisioned on the booth, and its camera executable is configured on the device. Wi-Fi passwords and PINs entered for booth commands are encrypted while queued. Queued commands and last-seen status are excluded from backups.

### Prepare a branded event from the Gallery

In **Manage events**, choose **Prepare an event**. Enter the event name, choose a standard emoji or a logo from the shared library, or upload a new logo. Saving with an uploaded logo adds it to the shared library and applies it to the event. An optional photo overlay accepts PNG or WebP up to 8 MB. Logo uploads accept PNG, JPEG, or WebP up to 2 MB. Assets may be up to 4096 pixels per side. Use a transparent overlay designed for the booth's capture aspect ratio.

Uploads from registered booths also appear in the shared library. Choose **Manage logos** to remove an uploaded logo from the library and from connected booth selectors. Existing events keep their saved branding. To clear an event's logo, choose **No logo** in **Edit event and branding**.

Registered booths can join the prepared event immediately. The booth downloads the branding when first joining and keeps its copy for offline use. The logo appears in the booth's footer and on the event's Gallery page. The shared overlay applies to newly captured booth previews and newly uploaded Gallery photos. Both systems retain original captures. **Edit event and branding** updates the name or assets for the event. Connected booths refresh their local copy when idle. Removing a Gallery asset restores the booth's local artwork if configured. Existing photo previews keep the artwork applied when they were created.

### Play an event slideshow

Select a capture in the event's photo grid to open the player. **Back**, **Forward**, and the arrow keys browse the event. **Play** starts automatic playback from the current capture and loops at the end. **Pause** stops playback, and **Shuffle** changes the order. The player also has **Upvote** and **Report** for the capture on screen.

**Follow** switches to the latest available capture and stays on it until a newer one arrives. It checks every second and uses the booth's capture time when available, falling back to Gallery arrival time for older uploads. Turn off **Follow** or browse to another capture to leave this mode.

Turn on **Live** to check for uploads every second. New captures appear in front of the current slide, which blurs behind them. Each stays on screen for the event's **Live capture duration**, then playback resumes where it left off. When several captures arrive together, the slideshow shows each in turn. **Live** can also show new captures while playback is paused.

Choose **Full screen** to use the whole display. The controls fade out after three seconds of inactivity. Move the pointer, tap the photo, or press a key to show them again. Choose **Exit full screen** or press Escape to leave full screen.

In **Manage events → Edit event and branding → Slideshow**, choose **Instant**, **Fade**, **Slide**, or **Zoom**. Instant is the default. Set the regular interval and the Live capture duration independently, from 1–120 seconds. Their defaults are five seconds and ten seconds, respectively. Viewers can adjust the regular interval in the player. The slideshow shows active captures only and preserves their aspect ratio.

### Download or delete captures

The admin event grid opens in **All captures**, showing active finished photos and collages as they appear on the booths' photo walls. Use the filters above the grid to see **Deleted** captures, **Originals** without the overlay, **Framed** versions with an overlay, or **Sequence individuals** as separate photos.

Gallery administrators can download the original unoverlaid photo or collage, the available overlay version, and each sequence frame from the event's photo grid. **Download event ZIP** collects those files by originating booth. The ZIP also includes captures marked Deleted in a separate folder. Original downloads and the ZIP require a Gallery administrator session.

Photos moved to **Deleted** at the booth still upload as a complete capture group. Guests see active captures only. Admins see deleted captures with a label that identifies where the deletion started. **Move to Deleted** in the Gallery hides the capture immediately and asks the booth that took it to move its local files into **Deleted** at its next check-in. The Gallery shows when the booth has acknowledged the request. Each booth's photo wall shows its own captures from the shared event.

To erase a capture, open **Deleted**, expand **Delete permanently…** on the capture, and confirm. This removes the Gallery's files, including the original, overlay and sequence shots. The originating booth erases its copies when it next connects. A permanent deletion initiated on a booth also syncs to the Gallery. Permanently deleted captures are excluded from future ZIP downloads. Copies already in backups, downloaded ZIPs, or on a camera card are outside this action.

### Configure off-device backups

Backups start unconfigured. When a NAS or another Linux host is available, create a dedicated account with SSH access and write permission to a private backup directory. Install rsync on the destination. On the Gallery Pi, create a dedicated key:

```sh
sudo install -d -o root -g photobooth_gallery -m 0750 /etc/photobooth-gallery/backup-ssh
sudo ssh-keygen -t ed25519 -N '' \
  -f /etc/photobooth-gallery/backup-ssh/id_ed25519
sudo chown photobooth_gallery:photobooth_gallery /etc/photobooth-gallery/backup-ssh/id_ed25519
sudo cat /etc/photobooth-gallery/backup-ssh/id_ed25519.pub
```

Add the public key to the backup account on the destination. Verify the destination's SSH host key with the host administrator and put its trusted `known_hosts` entry in `/etc/photobooth-gallery/backup-ssh/known_hosts` on the Gallery Pi.

In **Admin → Backups**, save a destination such as `backup@nas.example:/backups/gallery`. The destination uses SSH port 22, a hostname or IPv4 address, and an absolute path without spaces. Use **Back up now** for the first run and check the result on the same page. **Run daily** schedules the first run at the next timer check, then makes another run due every 24 hours. The timer checks for queued or due jobs every five minutes. Inspect errors with `sudo journalctl -u photobooth-gallery-backup -n 50 --no-pager`.

Each run takes a PostgreSQL dump, syncs originals and derived images into `media/`, and publishes the timestamped dump in `database/` after the media copy succeeds. A newer upload can leave extra media in the backup. Each complete dump references photos already copied. The backup has no automatic retention, so monitor free space and keep the dumps you need. Preserve the environment file separately in protected storage. Keep the backup destination credentials under separate control.

Test restoration into an empty PostgreSQL database owned by `photobooth_gallery` and a separate media directory. Use `pg_restore --exit-on-error --dbname=photobooth_gallery_restore gallery-backup.dump` as the database owner and copy the matching `media/` tree with ownership and permissions that allow the Gallery user to read it. The next initialization recreates backup settings in their unconfigured state.

### Operations

- To update the Gallery, copy the new application files, install any updated requirements in its virtual environment, then run `sudo systemctl restart photobooth-gallery`. Check the health endpoint again through Caddy.
- Keep SSH and PostgreSQL private. Test guest password protection and booth uploads through the edge HTTPS hostname after proxy changes.

## Capture previews and report review

Select a photo to open its preview. Use **Previous**, **Next**, or the left and right arrow keys to browse captures, including across gallery pages. Press **Escape** or select **Close** to return to the grid.

Each gallery browser session can upvote and report each capture once. Select **Report** in the capture preview and enter a reason. **Manage events → Reported captures → Pending** shows the reasons and capture previews. **Keep visible** clears the pending reports. **Confirm hide** removes the capture from guest galleries, public event previews, and slideshows.

A capture is automatically hidden when a new report reaches the threshold of pending reports from distinct browser sessions. Set it in **Settings → Moderation**. The initial default is three, or the value of `GALLERY_REPORT_HIDE_THRESHOLD` in the service environment if configured. A saved value takes effect without a restart.

The **Archive** tab retains resolved reports and their reasons. Use **Hide capture** or **Unhide capture** there to change the capture's visibility. Archived reports do not count toward the threshold again. Admins can also find hidden captures in **All captures**.

## Gallery language

Under **Settings → General**, select the Gallery language for all visitors or use each visitor's browser preference. English is the fallback language.

To add a translation, copy `gallery/locales/en.json` to `gallery/locales/<language-code>.json`. Set `language` to its name in that language, keep the message keys unchanged, and translate their values while preserving format fields such as `{count}`. Run `python3 gallery/check-localization.py` in an environment with the Gallery requirements installed. Deploy the locale file and restart Gallery to load it.

## Data model and planned extensions

- **Session:** Name, creation time, visibility/active state, and associated photos.
- **Photo:** Session, generated storage key, upload time, visibility/moderation state, and vote/report counts (or derived counts).
- **Vote:** Photo and gallery browser session, unique together.
- **TV display:** A stable code derived from the Pi hardware serial and persisted on the device, plus its session assignment and a separate revocable authorization credential after pairing.
- **TV appearance:** A server-issued identifier for one automatic display of one photo on one paired TV. A TV vote references this identifier, with uniqueness enforced per appearance. This allows another vote on a later automatic appearance while preventing duplicate requests for the same appearance.
- **Report:** Photo, gallery browser session, reason, time, and review outcome. Reports are deduplicated per session and photo.
- **Booth credential:** A revocable credential associated with an installation, used to authorize uploads.

The signed Gallery session cookie identifies a browser session. Starting a new session allows the browser to vote again.

### TV vote eligibility

The server creates a new TV appearance identifier when the slideshow advances automatically to a photo. The TV can submit at most one vote for that photo during that appearance. When the slideshow later returns to the same photo automatically, it receives a new appearance identifier and can be upvoted again.

Manual previous/next controls must not create a new vote opportunity. When manual navigation begins, the TV should invalidate its current appearance identifier; manually selected slides have no vote eligibility. When automatic playback resumes, a new appearance identifier is issued only as playback advances automatically, not just because automatic mode was resumed. This prevents repeatedly stepping around the slideshow to vote for the same photo again. The TV UI should show when a vote was accepted and when the current slide cannot be voted on.

### TV setup and pairing

After the Pi has internet access through its own phone-based Wi-Fi setup flow, it opens the stable gallery TV URL. On first boot after cloning, it derives and saves a device code from a namespaced hash of its hardware serial number, then registers that code with the gallery. The code remains stable across reboots and is shown on screen until an administrator enters it in the gallery admin interface and selects the session for that display. The gallery stores the assignment against that device identity and enforces uniqueness. After pairing, the gallery issues a separate revocable credential for API authorization; the visible device code is not used as a secret. Changing the session or revoking the display is an admin action. Wi-Fi onboarding itself belongs to the separately deployed [`tv-display/`](../tv-display/) client, not the hosted gallery.

## Upload and moderation safeguards

The upload API authenticates each booth, enforces request and image size limits, and decodes each new JPEG before accepting it. The Gallery checks event access before serving preview images, and keeps originals in private storage.

## Implementation milestones

The current release covers booth registration and administration, shared events, booth uploads, event browsing and slideshows, event branding, backups, capture upvotes, and report review.

1. Add TV setup codes, admin pairing, session assignment, and the TV slideshow with automatic refresh.
2. Add per-automatic-appearance TV voting and weighted slideshow rotation.
3. Add retention controls and document TV setup.

## Decisions to settle before implementation

- Should upcoming releases support additional ways to create and group events across booths?
- How long should sessions and original image files be retained?
- Should upcoming releases support access policies beyond event passwords?
- What defaults should control vote weighting?
