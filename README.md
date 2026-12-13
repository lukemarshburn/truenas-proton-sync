<p align="center">
  <img src="app/static/icon.svg" alt="ProtonSync" width="96" height="96">
</p>

<h1 align="center">ProtonSync for TrueNAS</h1>

<p align="center">Automatic, scheduled backups from TrueNAS SCALE to <b>Proton Drive</b>, with a web UI for setup and monitoring.</p>

![ProtonSync dashboard during a first backup of 113,852 files (731.6 GB)](docs/dashboard.png)

It's built on Proton's **official Proton Drive CLI** (the same SDK as Proton's own apps). It does not use rclone: rclone's Proton Drive backend is unmaintained, and its uploads have been broken since late 2025 (`422 Could not verify the nodeKey…`).

## What it does

| | TrueNAS Cloud Sync (Google Drive) | ProtonSync |
|---|---|---|
| End-to-end encrypted destination | ✗ | ✓ Proton Drive |
| Change detection | rclone lists the remote every run | Local state DB: an unchanged NAS costs **zero** API calls |
| Interrupted run | starts over | resumes; every uploaded file is recorded right away |
| Changed files | overwritten | uploaded as a **new Proton revision** (history kept) |
| Deleted on NAS | deleted remotely in SYNC mode | kept on Proton by default; optional per-task **Mirror deletions** moves them to Proton trash, with a safety limit |
| Near-real-time | ✗ | optional **live sync** (inotify, debounced) |
| Integrity re-check | ✗ | periodic **full verify** (SHA-1 vs Proton), catches files deleted remotely |
| Dry run | basic | **Preview** lists every file that would upload |
| Restore | separate PULL task | one-click **Restore** into a writable `/restore` mount |
| Alerts | TrueNAS alerts | ntfy / Discord / Gotify / any webhook, plus "session expired" alerts |
| Source data access | read-write | mounted **read-only** |

## How a backup run works

1. Walk the local folder (stat only) and compare size + mtime with the state DB.
2. Create missing Proton folders in one call by uploading an empty "skeleton" tree (`--folder-conflict-strategy merge`).
3. For folders that already existed on Proton, list them first and skip files that are already there. A file counts as already there if the size and modification date match, or, when the dates differ, if Proton's stored SHA-1 matches (compared case-insensitively). This lets the app pick up a Proton Drive you've already filled from another app without re-uploading it.
4. Upload new and changed files in batches (`create-new-revision`), so a changed file becomes a new Proton version.
5. Retry failures once after 30 s. A file whose thumbnail fails is retried without a thumbnail.

Sign-in uses Proton's device-login page. The UI shows a link and a QR code, and you sign in on proton.me with your password and 2FA. The CLI keeps the session in a `pass`/GPG store in `/config` and refreshes it automatically. If the session ever expires, runs stop with **Sign-in needed** and you get a notification.

## Install on TrueNAS SCALE (24.10+)

1. **Datasets.** Create `storage/apps/protonsync` for config. Optionally create `storage/restore`.
2. **Install.** Go to **Apps → Discover Apps → ⋮ → Install via YAML**, name it `protonsync`, and paste [`truenas/docker-compose.yaml`](truenas/docker-compose.yaml). Adjust the `/mnt/storage…` paths and `TZ` to match your system.
3. Open `http://<truenas-ip>:8099`, set a web UI password, and click **Sign in to Proton**.
4. Click **+ New task**, pick a folder under `/mnt/…`, pick a Proton folder, and set a schedule. Run **Preview** first, then **Sync now**.

**App icon on the TrueNAS Apps page.** Custom apps are created without an icon. To add ProtonSync's, run this in the TrueNAS shell (replace `protonsync` if you named the app differently), then hard-refresh the Apps page. Updating the app resets it, so run it again after each update.

```bash
sudo python3 - <<'EOF'
import yaml
p = "/mnt/.ix-apps/app_configs/protonsync/metadata.yaml"
d = yaml.safe_load(open(p))
d.setdefault("metadata", {})["icon"] = "https://raw.githubusercontent.com/lukemarshburn/truenas-proton-sync/main/app/static/icon.svg"
yaml.safe_dump(d, open(p, "w"), default_flow_style=False, sort_keys=False)
EOF
sudo midclt call -j app.metadata_generate >/dev/null 2>&1 || sudo midclt call -j app.metadata.generate >/dev/null
```

The container runs as root, but your data is mounted `:ro`. To run as the `apps` user instead, add `user: "568:568"` and make sure that user can read the datasets and write `/config`.

## Mirror deletions (optional)

Off by default. Turn it on per task in the task editor. When it's on, files and folders deleted on the NAS are moved to **Proton Drive's trash**, not deleted outright:

- Only paths this task uploaded or recognised are touched. Anything else on Proton is left alone.
- A path counts as deleted only if it's really gone from disk. Newly excluded or unreadable files don't count, and a run with unreadable folders skips deletions entirely.
- **Safety limit** (default 10%): if more than that share of the backed-up files disappears at once, for example because a dataset isn't mounted, the deletions are held back, the run is marked partial, and you get a notification. A **Sync and allow deletions** button on the task applies them once.
- Deletions run after uploads. If any upload failed, they wait for the next run, so a moved file is never trashed before its new copy is up.
- **Preview** lists what would be trashed.

## Tips

- **Large first upload.** Proton throttles accounts that push heavy traffic. The first seed of several TB can take days, and that's normal. Progress is saved per file, so restarts are safe.
- **Excludes** use gitignore-style patterns. A pattern like `*.iso` matches at any depth, `cache/**` matches from the task root, and `**/node_modules/**` matches anywhere. Sensible defaults are included (`.zfs`, `@eaDir`, `.DS_Store`, `Thumbs.db`, …).
- **Live sync** uses one inotify watch per directory. For trees with hundreds of thousands of folders, use a schedule instead.
- **Reset state** (in the task editor) makes the next run re-check everything without uploading duplicates.
- **CPU without AVX2.** Proton's prebuilt Linux binary needs AVX2 (some Atom/Celeron NAS CPUs lack it). If the logs say `Illegal instruction`, the CLI has to be built from source with Bun's `bun-linux-x64-baseline` target (`cli/` in [ProtonDriveApps/sdk](https://github.com/ProtonDriveApps/sdk)).

## Development

```bash
pip install -r requirements.txt
python tests/e2e.py                 # full end-to-end suite against a fake proton-drive CLI
sh tests/container_smoke.sh IMAGE   # container checks (CI)
```

Environment variables: `CONFIG_DIR` (`/config`), `SOURCE_ROOTS` (`/mnt`, comma separated), `RESTORE_ROOT` (`/restore`), `PORT` (`8080`), `WEB_PASSWORD` (optional), `CHUNK_MAX_FILES` (100), `CHUNK_MAX_BYTES` (4 GiB), `PROTON_DRIVE_BIN`.

The image is public on GHCR, so no registry login is needed. CI rebuilds it weekly, picking up the newest Proton Drive CLI from proton.me with its SHA-512 checked. Tags: `latest`, `sha-<commit>`, `cli-<version>`.
