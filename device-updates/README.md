<!-- Copyright (C) 2026 Jonas Brehmer -->

# Remote device updates

Gallery admins queue a release in each booth or TV's settings. The device polls
over outbound HTTPS. Gallery serves the signed bundle to the device assigned
to the update. **Device updates** lists published releases and how many enrolled
devices last reported running each version.

## Install from a GitHub Release

Download the shared installer on the target Raspberry Pi. The booth uses
Raspberry Pi OS Desktop and the TV uses Raspberry Pi OS Lite.

```sh
curl -fLO https://raw.githubusercontent.com/rogii/photobooth/main/install.py

# Booth, as the desktop user. The default is the latest production release.
python3 install.py --device booth

# TV, as root. Select a channel and a semantic version if needed.
sudo python3 install.py --device tv --channel dev --version 1.0.1-rc.1
```

The installer pins the production and dev public keys and verifies the signed
application and setup archives before running the device setup. For an older
application release, it can use setup files from another signed release for
the same device type and channel. At least one release in that channel must
include a signed setup archive.

Register the booth and enter its Gallery credential as usual, or pair the TV in
**Gallery Admin → TV Displays**. Once the device updater checks in with that
registration, its settings page shows the installed version and lets an admin
queue a release. TV updates require a paired Raspberry Pi reporter.

Running the installer on an already managed device uses its existing Gallery,
public key and settings. It can activate a newer release through the same
local health check and rollback used by the Gallery updater.

## Install from a source checkout

Use the source installers when developing locally or provisioning a different
Gallery installation. Obtain the release-signing public key directly from the
release operator. Use the key for the device's Gallery environment. Keep the
signing private key off the Gallery and the Pis.

```sh
./photobooth/install.sh --updates https://gallery.example.com /path/to/release-public.pem
sudo ./tv-display/install.sh https://gallery.example.com/tv --release-key /path/to/release-public.pem
```

For an existing installation, use the same local setup without reinstalling its
dependencies. Keep its configuration and pairing in place.

```sh
python3 device-updates/setup.py booth https://gallery.example.com /path/to/release-public.pem \
    --booth-app "$HOME/photobooth/photobooth"

sudo python3 device-updates/setup.py tv https://gallery.example.com /path/to/release-public.pem
```

Setup restarts the local app and adds a systemd timer. The updater uses
`openssl` and the standard installer layouts. The booth updater runs as the
booth service user. The TV updater runs as root to replace the application
used by its system services and reads the existing reporter credential as the
kiosk user. Both activate bundles signed with the installed public key.
The updater checks in while the device uses the configured Gallery origin.

## Build and publish

### GitHub Actions

Run **Actions → Device releases → Run workflow** on `main`. Choose `dev` or
`production`, select one or both device types, and enter the semantic version
for each selected device. Use a prerelease such as `1.1.0-rc.1` for dev, and a
stable version such as `1.1.0` for production. The booth and TV have independent
semantic versions. The internal sequence must increase for each device type
in its channel. Select one device per run if the sequence differs. Supply the
same full commit SHA for dev and production if `main` has advanced since the
dev run. Production signing waits for environment approval.

The workflow publishes each application bundle, the setup archive and their
detached signatures to a GitHub Release named
`device-<environment>-<device>-<sequence>-v<semver>`. The signed manifest
includes the sequence in `version` and the display label in `semver`.
GitHub generates the changelog from pull requests merged since the previous
release for the same device type and environment. The workflow also keeps a
copy in its run artifacts. Gallery imports matching releases when release sync
is enabled. Queue a release from the target booth or TV's settings when it is
ready to install.

Repository administrators configure the `device-release-dev` and
`device-release-production` GitHub environments. Each uses a distinct
`PHOTOBOOTH_RELEASE_PRIVATE_KEY` environment secret containing a PEM key and a
`PHOTOBOOTH_RELEASE_PUBLIC_KEY_SHA256` environment variable containing the
SHA-256 of that key's DER-encoded public key. Restrict signing environments
to trusted branches and require review for production signing. The production
workflow also requires `main`. Pull requests test packaging with a temporary key.

### Enable automatic import in Gallery

Install the publisher's trusted public key on the Gallery server. Use the same
public key as the devices in that environment. Configure these values in
`/etc/photobooth-gallery-release-sync.env` for the standard production layout.

```sh
GALLERY_DEVICE_RELEASE_REPO=rogii/photobooth
GALLERY_DEVICE_RELEASE_CHANNEL=production
GALLERY_DEVICE_RELEASE_PUBLIC_KEY=/etc/photobooth-gallery-release-public.pem
```

Install and enable the import timer from the repository root.

```sh
sudo install -m 0644 gallery/deploy/photobooth-gallery-release-sync.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now photobooth-gallery-release-sync.timer
```

For dev, use the dev Gallery service user, app directory and environment file,
the `dev` channel, and the trusted dev public key. The timer checks the public
repository about every five minutes. It imports releases only after validating
the signature and matching the signed device type, sequence and semantic version to the GitHub
tag. Repeated checks preserve the existing release. You can trigger a check
with `sudo systemctl start photobooth-gallery-release-sync.service` in the
standard production layout.

### Local signing

Generate an RSA release key on the release-signing workstation and protect the
private key. Use a distinct key for dev.

```sh
umask 077
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -aes-256-cbc -out release-private.pem
openssl pkey -in release-private.pem -pubout -out release-public.pem
```

Use a new increasing sequence for each device type. A device remembers the
highest sequence it attempted, including updates that rolled back. Publish a
fixed build with a new semantic version and a higher sequence. Legacy releases
keep their signed sequence and the installer accepts it in `--version`.

```sh
python3 device-updates/build-release.py booth 4 HEAD /path/to/release-private.pem booth-4.zip --semver 1.1.0
python3 device-updates/build-release.py tv 3 HEAD /path/to/release-private.pem tv-3.zip --semver 1.0.1
```

Transfer the bundle, its detached signature and the public key to the Gallery
server. Use the Gallery deployment's CLI environment to publish the bundle.

```sh
galleryctl publish-device-release booth-4.zip booth-4.zip.sig --public-key /path/to/release-public.pem
```

In Gallery Admin, open the target booth or TV and queue a release under
**Software updates**. Check the installed version and outcome before
advancing the rollout.

## Remove old releases

**Gallery Admin → Device updates** shows the GitHub publication time and links
the commit to its GitHub Release when the signed assets match. Gallery-only
bundles may have no recorded release time. Use **Delete** next to a release
to remove its stored bundle and signature from Gallery. Releases
installed on enrolled devices or queued for install remain available. Gallery
retains update history and remembers deleted versions so later GitHub syncs
skip them.

## Activation and recovery

The updater verifies the whole bundle before unpacking it. Booth activation
waits until its capture lock is free. The updater records the previous
application before it switches the running path and restarts the services.
It checks the selected version and service health locally. The TV additionally
checks its local portal, Wi-Fi control service and kiosk supervisor, including
the supported wait for HDMI on a headless ARMv6 unit. A failed check restores the
previous application and restarts it. If the updater is interrupted during
activation, its next run restores the recorded previous application first.

The packages cover application files. OS, browser and virtualenv dependency
changes, the updater itself and base system configuration are maintained via the
local installers. Existing local settings, media, upload queues and TV pairing
live outside releases. Automatic rollback restores the application files
and services. Ensure releases can share persistent data with the previous
version before publishing them.

Use `journalctl --user -u photobooth-device-update` on a booth or
`sudo journalctl -u photobooth-device-update` on a TV for the update log.
