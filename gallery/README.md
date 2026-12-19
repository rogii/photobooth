<!-- Copyright (C) 2026 Jonas Brehmer -->

# Photobooth Gallery

## Purpose

Photobooth Gallery is a separately hosted web app for browsing photos uploaded by photobooth installations. Guests can browse existing photos while a booth is offline. The Gallery supports individually registered booths, shared events, event branding, private-by-default photo browsing and slideshows, remote booth administration, and configurable off-device backups. The Gallery also supports capture previews, upvotes, and report review. A paired browser TV can rotate through assigned events and show new uploads from one optional Live source.

## Planned capabilities

- Set up a named Owner at installation. The Owner can invite Admins, Event coordinators and Users. [Account setup and permissions](#gallery-accounts-and-roles)
- Allow one TV upvote per regular automatic appearance. Live views in Gallery and on TVs are read-only, with no upvotes or reports.

## Architecture and planned extensions

- **Backend:** Flask accepts the existing booth multipart upload protocol.
- **Production serving:** Gunicorn runs under systemd behind Caddy. The edge reverse proxy terminates HTTPS.
- **Database:** PostgreSQL stores event and photo records, booth credentials and status, short-lived settings requests, backup settings, upvotes, and reports.
- **Image storage:** A persistent media directory outside the web root stores original JPEGs and generated display images under server-generated identifiers.
- **Browser UI:** Server-rendered pages handle administration and photo browsing.
- **Slideshow updates:** The browser refreshes the slideshow's photo list as captures arrive or are moved to Deleted.
- **TV display API:** Provide registration, pairing, session assignment, slideshow data, and vote endpoints. Use a revocable device credential to authorize playback and media access for the display's assigned sessions. See [TV setup and pairing](#tv-setup-and-pairing).

Deploy the Gallery independently of the booth and the planned [TV Display](../tv-display/). The booth handles capture and upload retries, and the Gallery keeps browsing available when a booth is offline.

## Gallery accounts and roles

### Create the Owner during installation

During installation, run `sudo -u photobooth_gallery galleryctl setup-owner` on the Gallery host after initializing the schema. Choose a username and enter a password of 8 to 256 characters twice at the hidden prompt. Usernames are case-insensitive and use 3 to 64 ASCII letters, digits, dots, underscores or hyphens, starting with a letter or digit.

Run `sudo -u photobooth_gallery galleryctl verify-owner` to check the credentials before starting the web service. PostgreSQL allows only one Owner. You can resume cancelled setup locally, and repeating setup preserves the existing account.

For an existing Gallery, stage the new release separately from the running app. Use its Flask CLI with the existing service environment and database credentials to run `init-db`, `setup-owner` and `verify-owner` as `photobooth_gallery`. After verifying the account, install the new release, remove the `GALLERY_ADMIN_PASSWORD` entry from `/etc/photobooth-gallery.env`, and restart the Gallery service. Keep the existing application signing key. Shared-password credentials and administrator cookies lose access at cutover. Guest access and booth credentials still work.

To recover access, run `sudo -u photobooth_gallery galleryctl reset-owner-password` on the Gallery host. This resets the existing account and signs it out of all browsers.

### Account management and event access

1. Sign in as Owner and open **Gallery Admin → Users**. Choose **Add user**, enter a unique username and select **Admin**, **Event coordinator** or **User**. Default to **User** with no private events selected.
2. For a coordinator or user, select events by name and date. Review the effective access before saving. Only the Owner can change these assignments. New events start with no coordinator or user assignments.
3. Give the account holder the single-use setup link privately. It expires in one hour. The Owner can cancel it or issue a replacement. Signed-in users can change their password by confirming the current one.
4. Open an account to change its role, edit event access, issue a password reset link, or disable it. Enter the Owner password to confirm. A role change clears the old event assignments. Save the new role and then select the events it should have. Permissions, password, and status changes revoke the account's existing browser sessions.

The Owner cannot be disabled, demoted, deleted or created through **Users**.

### Permission matrix

Only the Owner can assign roles and grant event access to named accounts. A historical session is available for regular TV playback and remains permanently closed to booth uploads.

| Gallery action | Owner | Admin | Event coordinator | User |
|---|:---:|:---:|:---:|:---:|
| Create or disable accounts, reset another person's password, assign roles or grant event access | Yes | — | — | — |
| Configure backup destinations, run backups and review the account audit log | Yes | — | — | — |
| Enroll, rename or revoke booths and TVs, rotate credentials and approve pairing | Yes | Yes | — | — |
| Manage booth settings, remote commands, TV assignments, Live sources and rotation | Yes | Yes | — | — |
| Manage Gallery settings, moderation thresholds and the shared logo library | Yes | Yes | — | — |
| Create events, import or append historical batches and reassign queued uploads | Yes | Yes | — | — |
| Publish events or change guest passwords | Yes | Yes | — | — |
| Download originals or event ZIPs, move captures to Deleted or purge them | Yes | Yes | — | — |
| Permanently delete a session and its Gallery captures | Yes | Yes | — | — |
| Edit event details, branding and slideshow settings | All | All | Assigned | — |
| Close or reopen ordinary events | All | All | Assigned | — |
| Review reports and hide or unhide captures | All | All | Assigned | — |
| View active photos and slideshows in private events | All | All | Assigned | Assigned |
| Upvote or report an accessible capture in a regular Gallery view | Yes | Yes | Yes | Yes |

**Assigned** means only the events the Owner selected for that account. A coordinator can use existing logos and event-specific artwork without publishing assets to the shared library. Closing an event can hold uploads. In Gallery, only the Owner or an Admin can route them to a new event. Local booth recovery remains limited to that booth's queue and requires its local admin PIN. The permanent upload lock on historical events applies to every role.

**Users** land on **My events** with their assigned galleries and no administration controls. Visitors can open public events and shared event links without accounts. A shared event can have a guest password. A guest link grants viewing access only, even to a coordinator assigned elsewhere. Removing an assignment removes account-based access. Guest access follows the event's sharing settings. Live views remain read-only for everyone.

### Authentication and enforcement

- Store a stable account ID, unique case-insensitive username, salted password hash, role and enabled state in PostgreSQL. Store event assignments as unique account and event pairs. Keep passwords out of command arguments, environment files, logs and cookies. Store only hashes of setup and reset tokens.
- Use a shared sign-in form with generic failure messages, rate limits by username and client address, CSRF protection and secure session cookies. Invalidate existing sessions and outstanding setup or reset links when passwords, roles, assignments or account status change. Exclude active sessions and temporary tokens from backups.
- Gallery checks access on the server for each action. Event access scopes apply to every event page, list, report, and media request. Coordinators can edit event details but cannot change guest sharing.
- Gallery accounts are separate from booth credentials, local booth PINs and guest passwords. The Owner's account activity view records successful account changes, web-based booth enrollment and credential changes, guest access changes, and capture moderation and deletion.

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
sudo install -d -o photobooth_gallery -g photobooth_gallery -m 0750 /var/lib/photobooth-gallery/import-inbox
sudo install -m 0644 gallery/account_admin.py gallery/app.py gallery/backup.py gallery/booth_admin.py gallery/capture_media.py gallery/historical_import.py gallery/historical_media.py gallery/localization.py gallery/owner_auth.py gallery/recovery.py gallery/tv_display.py gallery/tv_power.py gallery/tv_rotation.py gallery/tv_schedule.py gallery/tv_sync.py gallery/schema.sql gallery/requirements.txt /opt/photobooth-gallery/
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
sudo sed -i "s/^GALLERY_SECRET_KEY=$/GALLERY_SECRET_KEY=$(openssl rand -hex 32)/" /etc/photobooth-gallery.env
sudo -u photobooth_gallery galleryctl init-db
sudo -u photobooth_gallery galleryctl setup-owner
sudo -u photobooth_gallery galleryctl verify-owner
sudo install -m 0644 gallery/deploy/photobooth-gallery.service gallery/deploy/photobooth-gallery-import.service \
  gallery/deploy/photobooth-gallery-overlay.service \
  gallery/deploy/photobooth-gallery-backup.service gallery/deploy/photobooth-gallery-backup.timer \
  /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now photobooth-gallery photobooth-gallery-import.service \
  photobooth-gallery-overlay.service photobooth-gallery-backup.timer
curl --fail http://127.0.0.1:8000/healthz
```

Gunicorn listens on loopback. The systemd service initializes the schema before launching Gunicorn and restarts it if it fails. Check startup errors with `sudo journalctl -u photobooth-gallery -n 50 --no-pager`.

To import signed booth and TV releases from GitHub automatically, configure the
[device release sync timer](../device-updates/README.md#enable-automatic-import-in-gallery).

The capture-origin upgrade backfills existing photos and purge records from their booth session bindings. If startup reports a missing binding, inspect the existing event and booth mapping before retrying. The migration runs in a transaction, and a failed migration leaves the previous schema intact.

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

1. Open `https://gallery.example.com/admin` using the Gallery's real hostname. Sign in with the [Owner account](#create-the-owner-during-installation).
2. In **Booths**, register each installation with a distinct name and copy its one-time credential. Configure that booth's **Persistent settings** with the Gallery upload endpoint (for example `https://gallery.example.com/api/uploads`) and its own **Gallery booth credential**. Check any existing upload queue before enabling delivery. It will try to send queued photos as well as future captures.
3. Start a new session on one booth. Its event appears in Gallery **Manage events** once the booth syncs, even before its first capture. On another registered booth, choose the same event from the kiosk session picker or from **Sessions → Join a Gallery event** in remote admin. Both booths then upload to that event. Identical session names remain separate when the booths start them independently.
4. Choose how to share the event under **Manage events → Edit event and branding → Visibility**. Select **Anyone with the link** for an event guests can open without an account. Select **Public** to also list it on the Gallery home page. The Gallery shows the booths linked to each event.
5. Rotate or revoke credentials through **Booths**. Rotation keeps a booth's identity and event memberships. The CLI equivalents are `galleryctl add-booth`, `rotate-booth-token`, and `revoke-booth` run as `photobooth_gallery`.

The **Booths** page updates its status cards automatically while open. It shows the last check-in, uptime, captures since boot, photo disk usage, Wi-Fi network and address, active session, upload queue, and hardware status. Offline booths retain their last reported values.

Event sync runs in the background. Booths check the Gallery for shared events at startup and list them above saved sessions. If the check fails, the booth offers its saved sessions, including events it has already joined. A booth can start a session offline and publish it when it reconnects. Each booth stores its own photos and capture settings. Stopping or hiding a session affects that booth's capture workflow. Existing Gallery links and uploads remain valid, and a registered booth can join an existing Gallery event.

### Share an event link or publish an event

Choose a **Visibility** when preparing an event or under **Manage events → Edit event and branding**:

- **Private** allows Owners, Admins, and assigned accounts to view the event. New events use this setting by default.
- **Anyone with the link** keeps the event off the home page and lets guests open its link without an account. Use **Share with a password** to require a guest password.
- **Public** makes the event and its slideshow available from the home page without a password. Each listing shows up to three randomly selected active captures.

Under **Manage events**, choose **Create share QR code** for a private event. Open **Share event link or QR code** to copy the passwordless link or download the QR code. Choose **Revoke share QR code** to invalidate the link and end guest access granted by that code on the next request. You can create a new code afterwards.

For an existing link or password share, choose **Switch to a revocable QR code** to replace that access with a new passwordless link. **Disable guest access** ends sharing for an existing link or guest password. Public events can use their regular event QR code. Set the event to **Private** to share it with a revocable code.

### Set the event date

The Owner or an Admin can set or correct **Event date** when preparing or editing an event. Gallery orders event lists newest first by this date, independent of when captures arrive. Existing events and booth-created events start with the UTC calendar date on which Gallery created the event. Updating the event date does not change individual capture timestamps.

### Manage a registered booth

In **Gallery Admin → Booths**, select a booth to see its connection state, last check-in, uptime, available photo storage, captures since boot, active session, upload queue, camera, flash, Wi-Fi, and Bluetooth remote. A completed single photo or collage counts as one capture. On Raspberry Pi, the count survives a booth service restart and resets at the next system boot. Counting starts when the updated client first runs.

Update each booth to a release with Gallery administration support before using its dashboard. The booth checks in over its existing Gallery HTTPS connection every five seconds. The Gallery shows **Offline** after 30 seconds without a check-in and keeps the last reported settings visible. When the booth reconnects, its current local settings replace the previous snapshot, including changes made offline. The Gallery checks the settings revision when applying an edit so a queued request cannot overwrite a newer local change. The Gallery displays whether the booth applied a request, reported a failure, or let it expire.

Use the dashboard to edit capture and appearance settings, change the local admin PIN, scan or join Wi-Fi networks, and discover, pair, or forget Bluetooth remotes. A Wi-Fi change may temporarily take the booth offline. The booth's Gallery endpoint and credential are provisioned on the booth, and its camera executable is configured on the device. Wi-Fi passwords and PINs entered for booth commands are encrypted while queued. Queued commands and last-seen status are excluded from backups.

### Prepare a branded event from the Gallery

In **Manage events**, choose **Prepare an event**. Enter the event name, choose a standard emoji or a logo from the shared library, or upload a new logo. Saving with an uploaded logo adds it to the shared library and applies it to the event. An optional photo overlay accepts PNG or WebP up to 8 MB. Logo uploads accept PNG, JPEG, or WebP up to 2 MB. Assets may be up to 4096 pixels per side. Use a transparent overlay designed for the booth's capture aspect ratio.

Uploads from registered booths also appear in the shared library. Choose **Manage logos** to remove an uploaded logo from the library and from connected booth selectors. Existing events keep their saved branding. To clear an event's logo, choose **No logo** in **Edit event and branding**.

Registered booths can join the prepared event immediately. The booth downloads the branding when first joining and keeps its copy for offline use. The logo appears in the booth's footer and on the event's Gallery page. Upload a new overlay through **Edit event and branding** to apply it to existing and future captures. Gallery rebuilds finished photos and collages from their stored originals in the background. Paired TVs pick up the refreshed previews, and connected booths rebuild the captures they still have when idle. Gallery and booths retain the originals and archive previous overlays with numbered suffixes such as `_old1` and `_old2`. Gallery includes those versions in the event ZIP. Removing a Gallery asset restores the booth's local artwork if configured.

### Import a historical session

In **Gallery Admin → Historical imports**, choose **Import historical session**. Enter the event details and choose a ZIP from your browser or the SCP inbox. Select **Review import** to preview up to three JPEGs with the selected crop and overlay, then select **Start import**. Return to **Historical imports** to check progress and batch history.

| Field | What to enter |
|---|---|
| **Event name** | The name shown in Gallery session lists and the TV session picker. |
| **Date of event** | The original event date. Gallery sorts session lists by event date, newest first, and uses the same date for TV rotation weighting. Upload time is stored separately. |
| **Aspect ratio** | Choose **Original** to preserve each image's framing, or choose 16:9, 3:2, 4:3, 1:1, or 9:16 for the entire import. Preview the crop and overlay on sample captures before confirming. |
| **Visibility** | **Private** by default. The Owner and Admins can access private imports, along with accounts and TVs explicitly assigned to them. **Anyone with the link** shares the event without listing it on the home page. **Public** lists it on the home page when the first batch completes. |
| **Photo ZIP file** | An unencrypted ZIP with at least one JPEG capture. A ZIP can contain folders. Include one JPEG per displayable capture, such as a finished collage. Each JPEG imports as a separate capture. |
| **Logo** (optional) | Event branding. Use the same image formats and size limits as **Prepare an event**. |
| **Overlay** (optional) | Transparent artwork designed for the selected aspect ratio. Use the same formats and limits as **Prepare an event**. |

Gallery corrects orientation, applies the selected center crop without stretching, then composites the optional overlay. With **Original**, preserve the full image and fit the artwork inside it without stretching. Use a valid EXIF capture date when available. Gallery treats EXIF times without an offset as UTC and falls back to the event date when the EXIF date is missing or invalid. Gallery and TVs show processed images stripped of private metadata. Admins can download the unchanged JPEGs individually or in an event ZIP under an **Imported** folder.

Browser uploads accept one ZIP up to 20 MiB, leaving room for the optional artwork within Gallery’s 32 MiB request limit. The SCP inbox accepts up to 8 GiB per ZIP. Gallery accepts stored or deflated JPEG entries, limits expanded data to 32 GiB and enforces a 10,000-entry limit. It ignores common desktop metadata and rejects unsafe paths, links, encrypted entries, unsupported files and corrupt JPEGs.

The background worker publishes each batch only after all of its media is ready. Interrupted jobs resume on restart. A failed batch leaves earlier batches available. Choose **Retry import** to rerun a failed job against the same staged archive. Pending browser archives are temporary and excluded from off-device backups. To resume after a restore, submit the ZIP again if its staged copy is missing.

The completed session has no booth association and is permanently **Closed** to booth uploads. It never appears in booth discovery or session pickers, and cannot be reopened or selected as a destination for rerouted uploads. Gallery admins can still edit its metadata, moderate its captures, and assign it to TVs. An imported session participates in regular weighted rotation using its event date and is unavailable as a Live source. Its visibility does not affect assigned TV playback.

#### Use a ZIP copied over SCP

Gallery lists regular `.zip` files in its import inbox. The default inbox is `/var/lib/photobooth-gallery/import-inbox`. Set `GALLERY_IMPORT_INBOX` to use another directory readable by the service. To let a trusted SSH operator write to the default inbox, give that account ownership and keep `photobooth_gallery` as its read-only group.

```sh
sudo install -d -o your-ssh-user -g photobooth_gallery -m 2750 /var/lib/photobooth-gallery/import-inbox
scp archive.zip your-ssh-user@gallery-pi:/var/lib/photobooth-gallery/import-inbox/archive.zip.part
ssh your-ssh-user@gallery-pi 'cd /var/lib/photobooth-gallery/import-inbox && chmod g+r archive.zip.part && mv -- archive.zip.part archive.zip'
```

Upload under a temporary suffix so Gallery cannot select a partial transfer. Once the copy is complete, choose the finished file under **ZIP already in the SCP inbox**. Keep it in place until the batch finishes. Gallery reads the file without removing it, so you can keep or reuse the original archive.

#### Add captures to an existing import

1. From the historical event in **Manage events**, choose **Add captures**, then pick one browser ZIP or a ZIP from the SCP inbox.
2. Review and start the batch. It uses the original crop ratio and the session's current overlay.
3. Each batch skips byte-identical originals already in the event or repeated in its ZIP, including photos in Deleted. A purged photo stays excluded unless an Admin selects **Allow reimporting permanently deleted photos** for the new batch.
4. Published captures join regular TV rotation using the historical event date for event weighting.

### Play an event slideshow

Scroll through the event's photo grid to load more captures, or select **Load more photos**. Select a capture to open its preview. Hover over the photo or use the arrow keys to browse captures. On touchscreens, tap the arrows shown on the photo. The preview offers **Report**, **Upvote**, and **Download** for the image on screen.

Choose **Slideshow** on the event page to open the playback controls. **Play** starts automatic playback and loops at the end. **Pause** stops playback, and **Shuffle** changes the order.

Turn on **Live** to check for uploads every second. New captures appear in front of the current slide, which blurs behind them. Each stays on screen for the event's **Live capture duration**, then playback resumes where it left off. When several captures arrive together, the slideshow shows each in turn. **Live** can also show new captures while playback is paused.

Choose **Full screen** to use the whole display. The controls fade out after three seconds of inactivity. Move the pointer, tap the photo, or press a key to show them again. Choose **Exit full screen** or press Escape to leave full screen.

In **Manage events → Edit event and branding → Slideshow**, choose **Instant**, **Fade**, **Slide**, or **Zoom**. Instant is the default. Set the regular interval and the Live capture duration independently, from 1–120 seconds. Their defaults are five seconds and ten seconds, respectively. Viewers can adjust the regular interval in the player. The slideshow shows active captures only and preserves their aspect ratio.

### Download or delete captures

Under **Administration → Manage events**, choose **Manage captures** to open the admin grid in **All captures**, showing active finished photos and collages as they appear on the booths' photo walls. Use the filters above the grid to see **Deleted** captures, **Originals** without the overlay, **Framed** versions with an overlay, or **Sequence individuals** as separate photos.

Gallery administrators can download the original unoverlaid photo or collage, the available overlay version, and each sequence frame from the event's photo grid. **Download event ZIP** groups files by originating booth, with historical captures under **Imported** and captures marked Deleted in a separate folder. Each filename contains the capture name and ID followed by `-original.jpg`, `-framed.jpg`, or `-frame-1.jpg` through `-frame-4.jpg`. Original downloads and the ZIP require a Gallery administrator session.

Photos moved to **Deleted** at the booth still upload as a complete capture group. Guests see active captures only. Admins see deleted captures with a label that identifies where the deletion started. **Move to Deleted** in the Gallery hides the capture immediately and asks the booth that took it to move its local files into **Deleted** at its next check-in. The Gallery shows when the booth has acknowledged the request. Each booth's photo wall shows its own captures from the shared event.

To erase a capture, open **Deleted**, expand **Delete permanently…** on the capture, and confirm. This removes the Gallery's files, including the original, overlay and sequence shots. The originating booth erases its copies when it next connects. A permanent deletion initiated on a booth also syncs to the Gallery. Permanently deleted captures are excluded from future ZIP downloads. Copies already in backups, downloaded ZIPs, or on a camera card are outside this action.

### Delete a session from Gallery

The Owner and Admins can choose **Delete session…** from Gallery Admin or the session page. The confirmation names any online TVs currently showing a capture from that session. Gallery checks again when you confirm and asks you to review the warning again if the list changed.

Deletion immediately closes booth uploads, invalidates the session link, and removes all TV assignments for the session. A background worker permanently removes its Gallery media. Gallery preserves a record of the deleted session and its capture origins so a booth cannot restore it by retrying an upload.

Select **Also permanently delete this session from its booths** to remove the local sessions from their linked booths. The option starts unchecked. Gallery keeps the request queued while a booth is offline. An updated booth removes the entire local session, including captures that never uploaded and their queued transfers, then acknowledges the request. Captures already recovered into another Gallery session remain available there. Existing backups and downloaded ZIPs are kept.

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

Each browser session can upvote each capture once. Any number of different browser sessions can upvote the same capture. Each browser session can also report a capture once. Select **Report** in the capture preview and enter a reason. **Administration → Reported captures → Pending** shows the reasons and capture previews. **Keep visible** clears the pending reports. **Confirm hide** removes the capture from guest galleries, public event previews, and slideshows.

A capture is automatically hidden when a new report reaches the threshold of pending reports from distinct browser sessions. Set it in **Settings → Moderation**. The initial default is three, or the value of `GALLERY_REPORT_HIDE_THRESHOLD` in the service environment if configured. A saved value takes effect without a restart.

The **Archive** tab retains resolved reports and their reasons. Use **Hide capture** or **Unhide capture** there to change the capture's visibility. Archived reports do not count toward the threshold again. Admins can also find hidden captures in **All captures**.

## Gallery language

Under **Settings → General**, select the Gallery language for all visitors or use each visitor's browser preference. English is the fallback language.

To add a translation, copy `gallery/locales/en.json` to `gallery/locales/<language-code>.json`. Set `language` to its name in that language, keep the message keys unchanged, and translate their values while preserving format fields such as `{count}`. Run `python3 gallery/check-localization.py` in an environment with the Gallery requirements installed. Deploy the locale file and restart Gallery to load it.

## Data model and planned extensions

- **Session:** A Gallery event shared by one or more booths, with an event date and an upload lock independent of guest visibility. A lock blocks new booth captures and new joins. Accepted captures can still complete, and existing photos remain available under the event's sharing settings.
- **Photo:** Store the destination event, generated storage key, capture and upload times, moderation state and `source_type`. For `booth`, retain the original Gallery event, authenticated booth, local session and upload key independently of the destination. Enforce uniqueness on (booth, local session, upload key) across destinations. For `historical_import`, require an import batch and original digest and leave booth identity empty.
- **Vote:** Photo and gallery browser session, unique together.
- **TV display:** A name, stable identifier, revocable credential, configuration revision, slide interval, cycle duration and recency mode. Store playback history independently per TV.
- **TV session assignment:** One record per display and Gallery event, with a manual weight. Each display has at most one Live source among its assignments. Enforce both constraints when saving or copying settings.
- **Recovery operation:** A durable ID, origin, confirmed list of capture keys, destination and per-capture progress. Keep this record separate from expiring remote settings commands.
- **Historical import:** An admin-created Gallery event with no booth binding and a permanent upload lock. Store the import's crop ratio and overlay for subsequent batches. Track each batch separately and deduplicate its original captures within the session. Downloads, moderation, and deletion operate on Gallery storage for these captures.
- **TV appearance:** A server-issued identifier for one regular automatic slide on one paired TV. Enforce uniqueness of a TV vote per appearance.
- **Report:** Photo, gallery browser session, reason, time, and review outcome. Reports are deduplicated per session and photo.
- **Booth credential:** A revocable credential associated with an installation, used to authorize uploads.

The signed Gallery session cookie identifies a browser session. Starting a new session allows the browser to vote again.

Gallery stores each booth capture's original event and local session from its first binding. Existing captures and purge records are backfilled during `init-db`. Retries, legacy digest matching, and booth deletion and purge requests identify captures by their original session even if their destination event changes. The migration preserves those origins on subsequent runs.

Historical imports use Gallery-owned captures with source-specific constraints. They participate in exports and moderation. Gallery blocks booth bindings, uploads and asset requests for imported events.

## TV displays and session recovery

### Planned TV vote eligibility

Issue an appearance ID only when a regular automatic slide is actually shown. Accept at most one upvote for that display, capture and current appearance. Verify the credential, assignment and capture eligibility on submission. A later automatic appearance can earn another vote.

**Live views are read-only in both Gallery and TV playback.** During a Live interruption, hide Upvote and Report, ignore shortcuts and physical feedback buttons, and prevent actions against the slide behind it. Never issue a Live vote or report token. Reject TV feedback while Live is active, including stale requests for the background slide. Returning to that slide grants no extra vote. The same capture remains eligible for normal feedback when opened separately in Gallery or shown later as a regular slide under the applicable rules.

Manual previous/next controls must not create a new vote opportunity. When manual navigation begins, the TV should invalidate its current appearance identifier; manually selected slides have no vote eligibility. When automatic playback resumes, a new appearance identifier is issued only as playback advances automatically, not just because automatic mode was resumed. This prevents repeatedly stepping around the slideshow to vote for the same photo again. The TV UI should show when a vote was accepted and when the current slide cannot be voted on.

### TV setup and pairing

1. Open `https://gallery.example.com/tv` in the display's browser. Gallery issues an eight-character code valid for five minutes and sets a separate private registration cookie.
2. Sign in as Owner or Admin on a separate device or browser profile. Open **TV Displays**, enter the on-screen code, name the display, choose an event, and select **Approve pairing**. The TV can also wait for an assignment.
3. The registering browser redeems the approval once. Its device credential stays in a Secure, HttpOnly, SameSite cookie scoped to `/tv`. Keep cookies for the browser profile to reconnect using the same display. Revocation or loss of the cookie requires fresh pairing.

Each TV API and media request checks the device's current assignment independently of Gallery accounts and guest passwords. The player keeps at most one upcoming regular slide in browser memory. Gallery rechecks the draw and photo eligibility at the transition, and records the slide after the browser confirms it appeared. Processed display images use private, no-store caching. Gallery denies new media requests as soon as an assignment is removed or a display is revoked. The player clears its screen and pending loads on the next refresh. It also clears the screen after 30 seconds without authorization and resumes only after revalidating. See [TV Display setup](../tv-display/README.md#install-the-pi-zero-2-w-kiosk) for the Raspberry Pi kiosk.

### Manage TV displays

Under **Gallery Admin → TV Displays**, select an event by name, date, and guest visibility. Each TV can play multiple events. Several TVs can play the same event, including private events. Set a slide interval of 1–120 seconds. Weighted playback draws from eligible captures across all assigned events. Hidden, deleted, and purged photos are excluded. Displays with no event or eligible photos wait.

Set **Daily slideshow hours** on each TV to blank its player outside a daily window. Enter two different times and an IANA time zone such as `Europe/Stockholm`. The start time is inclusive and the end time is exclusive. A window such as 20:00–02:00 crosses midnight. Leave both times blank for all-day playback. Times follow the configured zone's local clock, including daylight saving changes. The schedule works in the browser and on updated Raspberry Pi kiosks. For optional TV power control, see [HDMI-CEC standby](../tv-display/README.md#hdmi-cec-standby).

**TV layout** offers **Single photo**, **Photo grid**, and **Contact sheet**. Grids arrange distinct eligible captures from one assigned event at their original proportions. Set **Max photos per frame** to 1–16, or leave it blank to use four for Photo grid and nine for Contact sheet. A single event whose captures fit on one page stays on screen. Larger collections cycle through pages at the slide interval. Grids show the event name and configured logo. The Live popup still uses a single capture.

Use **Event QR corner** to show the current event’s guest link as a QR overlay. An event must already be public or have guest sharing enabled.

For a standing TV, choose **Screen rotation** for that display and select **Save display**. The player applies the rotation on its next check-in. Choose the 90° direction that makes the picture upright. Use **0° (standard)** if the TV or its operating system already rotates the display.

Use **Restart TV** or **Shut down TV** for an online Raspberry Pi kiosk. After you confirm, the TV shows a five-second countdown. Turn the Pi's power back on locally after a shutdown.

The page shows the current event, connection status, last contact, and the reported capture filename when available. Change an assignment without pairing again, clear all event selections to end playback, or select **Revoke display** to invalidate the TV credential.

#### Multi-event settings

Select events and set their weights (default 1×), recency mode, and **Cycle duration** (default 12 hours). Optionally choose one selected event as the **Live source**. **Preview rotation** estimates the event shares without consuming history. **Copy session settings** replaces assignments, weights, recency mode and Live selection after you review the changes for each target. Each target keeps its name, pairing, slide interval, cycle duration and playback history. Existing single-event assignments carry forward with weight 1×. Reload an already open TV page to enable Live.

#### Rotation cycles

Start a separate cycle on each TV's first regular slide. At the first regular advance after `cycle_hours` of elapsed time (default **12 hours**), start a new cycle with empty history and draw from all currently eligible captures. Unseen captures have no guaranteed place in the next cycle. Persist the start time and seen IDs across reloads, reconnects and restarts. Live interruptions leave the clock running. Manual navigation, preloading and Live appearances do not consume regular slots.

**Favorites can repeat early.** A favorite is a capture with at least one upvote. Within a cycle, draw favorites without replacement until the TV has shown all eligible favorites. Then start another pass through just the favorites, even if thousands of unvoted captures are still unseen. Keep unvoted history until the cycle resets. If there are no favorites, rotate through unvoted captures and start another pass when exhausted.

Avoid repeating the last slide across pass and cycle boundaries when the selected group offers an alternative. If the same lone favorite wins consecutive slots, keep it on screen without restarting the transition or issuing another vote. Continue drawing at the regular interval so other captures can still appear.

#### Weighted rotation

1. For each regular slot, target **90% favorites and 10% unvoted captures** when both groups have candidates. Use the available group alone if the other is empty. This split keeps unvoted captures rare even in a large archive. Reevaluate votes and eligibility at each draw. A newly upvoted capture joins the favorites on the next draw.
2. Within that group, choose a session by weight, then a capture. A session's photo count gives it no extra weight. In **Favor recent sessions** mode, measure age relative to the newest eligible assigned event. Multiply the manual weight by `max(0.10, 2^(-age_in_days / 30))`. **Equal by age** uses the manual weight alone. Normalize over sessions with remaining candidates in the group. Admins can correct an event date. Uploads never change it.
3. Within a session, weight favorites by `1 + 2 × votes / highest_votes` using the session's highest eligible vote count. Count Gallery upvotes. A future TV feedback feature can add TV votes. Draw unvoted captures uniformly within the selected session. Record a capture only once it appears. These weights affect selection order, especially when the cycle ends before a pass finishes.

With candidates in all three sessions and equal manual weights, sessions dated today, 30 days ago and 60 days ago have selection probabilities of 57%, 29% and 14%. Setting the oldest to 2× gives 50%, 25% and 25%. Combine the two groups' probabilities for the admin estimate. Actual shares change as candidates run out.

For example, at five seconds per slide, 12 uninterrupted hours provide 8,640 slots. With enough candidates in both groups, expect roughly 7,776 favorite appearances and 864 unvoted appearances. Many older unvoted captures may never appear before the cycle resets.

#### Live playback

A display can enable Live for zero or one assigned session. Several displays can follow the same session, and each display can choose its own source. Selecting a different source switches Live to that session. Other assignments remain in regular rotation.

Use a server-issued cursor over newly committed uploads in both the Gallery popup and TV player. Enabling Live, changing source, reopening or reconnecting starts at the current cursor and clears stale entries. Unhiding a capture, retrying an upload or adding an image variant never generates a new Live appearance. Closing the source stops Live and clears the queue. Removing its assignment also clears the selection.

Interrupt the regular slide for the session's configured Live duration. Show eligible uploads in arrival order, rechecking access and moderation before each one. After a burst, resume the interrupted slide where it paused. On TVs, give regular playback at least one full interval after five consecutive Live captures if regular slides are available. Live never permits upvotes or reports, including during transitions.

### Close a session and recover queued captures

1. In **Manage events**, open **Upload recovery** for the event and select **Close session**. Review connected booths and known pending uploads. Enter an optional reason. Connected booths pause captures on that session. Offline booths keep taking photos, and Gallery rejects new uploads, including queued photos taken before closure. Preserve guest visibility, regular TV playback and completion of accepted uploads, including missing variants.
2. Group warnings by booth and local session. Show the distinct blocked count and mark partial counts until the booth reports its pending capture IDs. The booth holds blocked jobs locally, continues capturing and processes other open sessions normally.
3. Choose **Reassign queued captures**. Review one booth queue at a time, select the captures, and name a new private Gallery event. Confirm exactly those IDs. Later captures and previously unknown IDs stay outside this operation. If a booth has never reported its queue, Gallery shows **Waiting for booth**. The report time shows when Gallery last received the snapshot. Reopening the original resumes unrouted uploads.
4. Track the destination and completed, waiting and failed counts until every capture is accounted for. Offer a separate, explicit switch for future captures through the booth session picker. Existing local files and the photo wall stay in their source session. The new event can be assigned to TVs independently.

Gallery Admin and both booth admin surfaces share the same durable operation. [Local admin](../photobooth/README.md#recover-uploads-to-a-closed-gallery-session) can save a snapshot offline. Remote admin waits for check-in. Atomically validate the snapshot, create the event and claim the IDs. The first accepted route wins. For overlapping or stale requests, show existing destinations and require confirmation of any remaining IDs before creating another event. Retry the same operation ID safely. Record the actor or originating admin surface, time and reason for closure, reopening and routing.

Serialize closure with new capture acceptance. Resolve existing captures, purges and saved routes by immutable origin before checking the destination lock. Commit the warning and return a distinct retryable `session_closed` result for held uploads. If the destination closes, hold outstanding new uploads until it reopens. Preserve completed transfers and their routes. Never silently fall back to the original event.

Preserve timestamps and upload keys. A retry returns the same photo ID. Retire a job only after Gallery acknowledges the original and all available variants, or confirms permanent deletion. Resolve deletes and purges in both directions by the original booth session and capture key, even if the booth later joins the destination under another local session. Keep purge records so delayed retries cannot restore erased content.

## Upload and moderation safeguards

The upload API authenticates each booth, enforces request and image size limits, and decodes each new JPEG before accepting it. The Gallery checks event access before serving preview images, and keeps originals in private storage.

The booth event catalog includes the ISO calendar `event_date` and an `uploads_closed` flag. Booths also check the authenticated capture status before starting a capture and before firing each shutter. Closed events are listed only for booths already bound to them. On the upload and session endpoints, Gallery returns HTTP 409 with `error: session_closed` and the event ID when a lock blocks a new capture or join. Retries and variants of accepted captures, and purge requests from existing booth sessions, still work. The booth reports a queue snapshot to the recovery API and keeps its most recent hold state locally so it can continue to respect the closure offline.

## Implementation milestones

The current release covers booth registration and administration, shared events, booth uploads, event browsing and slideshows, event branding, backups, capture upvotes, and report review.

1. Implemented Owner setup and recovery, named accounts, event assignments, and permissions for existing Gallery features.
2. Implemented event dates, upload-lock enforcement, and capture origins.
3. Implemented browser pairing, revocation, TV administration, and basic playback.
4. Implemented multiple assignments, copy and preview, weighted cycles using Gallery upvotes, and read-only Live in the TV and Gallery players.
5. Implemented closing and reopening, persistent booth holds, and recovery across Gallery and both booth admin surfaces.
6. Implemented historical ZIP imports, preview, background batch processing, and the SCP inbox.
7. Add Pi setup, GPIO controls and regular automatic TV voting.
8. Implemented manual session deletion with a warning for displays currently showing it.

### Acceptance checks for the planned features

- Test fresh, cancelled, concurrent and repeated installs, local Owner recovery and upgrade from a shared password. Verify exactly one Owner, rejection of legacy logins and cookies, and uninterrupted access to existing data after migration.
- Exercise each permission as all four roles through the UI and direct requests. Verify that an Admin can enroll devices but cannot create another Admin, assign an event to a user or promote themselves.
- Give a coordinator access to event A and a guest password for event B. Verify they can moderate only A and cannot publish it through a crafted edit. Check direct media, report and export URLs as a User. Remove access during an active session and verify the next request is denied.
- Expire and replay pairing codes, try redemption from another browser, then revoke a TV showing a private event. Verify that current, prefetched and queued images lose access.
- With a controlled clock, verify the 12-hour default, a shorter per-TV setting, independent histories, a restart mid-cycle, early favorite repeats and a cycle ending with unshown captures. Exercise empty, single-photo and zero-vote pools. Check selection shares over many draws with a fixed random seed.
- During Live, try pointer, keyboard, GPIO and stale feedback requests. Verify that neither the foreground nor the interrupted slide receives feedback. Test bursts, reconnects, moderation, source changes and resuming without another vote.
- Race closure against upload, submit overlapping offline and online routes and restart during variant transfer. Verify one destination per capture, continued uploads to open events and no accidental inclusion of later captures.
- Route a capture, join its destination under a different local session containing the same filename, then test deletion and purge from each side. Only the original bundle should be affected.
- Test unsafe, oversized and corrupt archives, duplicate files, interrupted publication, an appended batch after a purge, repeated schema initialization and ZIP downloads. Verify that earlier batches remain available and imported events stay inaccessible to booths.

## Decisions to settle before implementation

- Should upcoming releases support additional ways to create and group events across booths?
- How long should sessions and original image files be retained?
