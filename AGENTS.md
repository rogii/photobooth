<!-- Copyright (C) 2026 Jonas Brehmer -->

# Photobooth repository instructions

Write source text, documentation, and comments in English. Keep translated text in the language catalogs.

Route all user-facing text through the component's existing translation helpers, including dynamic statuses, errors, and accessibility labels. Update the supported language catalogs with the change and run the localization checks for the affected components.

## Session startup

At the start of every new session, before parsing the user's task or doing any analysis, check for open pull requests. Update from `origin/main` only when the local workset is clean (there are no uncommitted tracked or untracked changes); if it is not clean, skip the update and report that it was skipped. Skip either step only when the user or higher-priority instructions explicitly say not to do it. If a step cannot be completed, report that and proceed only as appropriate; do not claim it was completed.

If fetching is blocked because the session cannot write Git metadata such as `.git/FETCH_HEAD`, request the required elevated filesystem access for the fetch and retry it if approved. This instruction records the required workflow but cannot itself change the session's sandbox permissions.

## Deployment and verification

Apply the dev-first workflow to every change, even when the user has not explicitly requested deployment. Consult `LAB_SETUP.local.md` if present. Deploy the changed components to their dev or test installations without waiting for approval. Use `https://fotodev.partition.se` for Gallery changes. Verify service health and exercise the changed behavior in the dev environment. For changes with no deployable component, verify the changed files directly.

After dev verification succeeds, report the results and ask for explicit permission before deploying the same verified revision or build to production. Keep each environment's own configuration, data, and credentials. If the candidate changes after verification, deploy and verify the updated candidate in dev and request production approval for that candidate.

If dev deployment or verification is blocked, report the blocker and keep production deployment pending. After an approved production deployment, verify production service health and the changed behavior.

## Chromium on Raspberry Pi

Include `--password-store=basic` whenever launching Chromium on a Raspberry Pi, including for headless tests and screenshots. This prevents Chromium from opening a desktop keyring prompt.
