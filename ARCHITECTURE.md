# Kira Architecture

Kira is the connector between the tools a photographer already uses: camera cards, Lightroom and Apple Photos on a phone or tablet, desktop editors, Google Photos, and Google Drive. It is written in Python (stdlib HTTP server + Pillow + SQLite) with a zero-build static browser UI (`web/`). It runs on the desktop, files everything into one folder-per-shoot library on disk, serves a web UI to both the desktop and a paired device over LAN, and syncs to Google Drive and Google Photos.

This document is for contributors and anyone working on the code. For usage and setup, see [`README.md`](README.md).

---

## Running Locally & Tooling

### Requirements

- **Python 3.11+** and `pip install -r requirements.txt`: `pillow` for thumbnails, previews, Quick Edit rendering and visual/pixel-identity matching, `requests` for Google, `websocket-client` for the Photos web sign-in, and `qrcode` for pairing the iPad.
- **`gpwc`** is vendored in `vendor/`, because it is not on PyPI and carries a local change (see `vendor/gpwc-PINNED.txt`).
- `desktop/build.py` pins every package that ships by version and SHA-256.
- **Optional runtime packages:**
  - `pi_heif` (or `pillow_heif`) — opens HEIC photos. Prefer `pi_heif` for anything distributed: it is decode-only, while `pillow_heif` ships the GPL x265 encoder.
  - `av` (PyAV) — extracts video frames for thumbnails and verifies recompressed Google Photos videos. Its wheels bundle GPL encoders and about 80 MB of FFmpeg, so the desktop app goes without: Windows supplies the frame (`kira/winshell.py`) and `is_complete_video` checks the file's structure.
- **Browser sign-in** uses installed Chrome or Edge with a temporary profile (no Playwright or bundled browser).

### Start the server

```powershell
git clone git@github.com:QMjnh/kira.git
cd kira
pip install -r requirements.txt
.\start-kira.ps1
```

`start-kira.ps1` runs `python server.py --port 8787 --data-dir kira-data`. Working data (SQLite state, manifest cache, encrypted tokens, settings) lives in `kira-data/` (override with `-DataDir`); the photo library folder itself is chosen in the UI. A `WriterLease` (`.writer.lock`) prevents two Kira processes from sharing one data directory simultaneously, and Kira refuses to start while another one answers on its port.

| Flag | Effect |
| --- | --- |
| `--installed` | For the desktop app: working data in `%LOCALAPPDATA%\Kira\data` and logs in `%LOCALAPPDATA%\Kira\logs`, since updates replace the program folder. First run can adopt an older copy's `kira-data` in place (`data-folder.json` remembers it); if that folder is later missing, Kira stops with an error rather than starting empty. |
| `--stop-with-stdin` | Stop cleanly when standard input closes, so the backend never outlives the app that started it. |
| `--host` | Listen on exactly this address. Without it, Kira listens on loopback and the Mobile page switches network access on and off (outside Windows it always listens on every address). |
| `--port`, `--data-dir`, `--no-open` | Port, working folder, and whether to open the browser. |

### The Windows app

`desktop/` is a small .NET Framework 4.8 app that runs the backend without a console and shows its page in a WebView2 window. Build it with the .NET SDK:

```powershell
dotnet build desktop -c Release
```

Run from a checkout, it uses that checkout's code and `kira-data` with the `pythonw` on `PATH`. Installed, it expects `python\`, `site-packages\` and `app\` next to `Kira.exe`.

- **Closing the window** quits Kira, unless a task is running or mobile access is on. Then it stays in the notification area.
- **A crashed backend** is started again. One that fails within a minute of starting is explained instead, with a way to the log.
- **Only Kira's own page** loads in the window. Everything else, including Google sign-in, opens in the user's browser.
- **Right-clicking a picture or video** offers **Copy file path** in place of the browser's own item, which copies an address that only works inside Kira. `GET /api/file-path` turns that address into the file's path.
- **Updates** (`Updater.cs`): the page asks the app at start and every 12 hours to compare its version with the latest GitHub release. **Update now** downloads that release's `Kira-Setup.exe`, checks it against the SHA-256 GitHub lists, and runs it with `/SILENT /RELAUNCH`. Only an installed copy looks for updates.
- **`Kira.exe --quit`** closes the running Kira and waits for it. The installer and uninstaller call it before they touch files.

### The installer

```powershell
python desktop/build.py       # writes desktop/build/Kira-Setup.exe
python desktop/smoke_test.py  # installs, uses, updates and removes it; needs a PC without Kira
```

- `build.py` takes nothing that ships from the PC it runs on. Python's embeddable package, Pillow, pi-heif and Inno Setup are downloaded and pinned by SHA-256. To move to newer versions, change them there and in `.github/workflows/build.yml`. Use a Python version that still gets Windows builds, since that is where OpenSSL fixes come from.
- It leaves out the parts of Python and Pillow that Kira does not use, imports every Kira module, and compiles all code ahead of time.
- `setup.iss` installs for the current user, then has Windows compress the files (LZX).
- The installer contains Kira's Google OAuth client, so people only sign in to their own account. It identifies the app and opens no account; anyone can read it out, which Google [expects of desktop apps](https://developers.google.com/identity/protocols/oauth2#installed). It stays out of this public repo: `build.py` takes it from `GOOGLE_OAUTH_CLIENT` (a GitHub Actions secret holding Google's JSON file) or from an ignored `google-oauth-client.json` in the checkout. A release fails without it. A `google-oauth-client.json` in the working folder wins over it, and updates leave that one alone.

### Releasing

1. Set `APP_VERSION` in `kira/__init__.py` and merge that.
2. Push the tag, for example `git tag v1.2.3` and `git push origin v1.2.3`. GitHub Actions tests it, builds the installer and drafts a release.
3. Read the draft and publish it. Installed copies offer it from then on.

### Tests & linting

```powershell
# Python tests (pytest is configured in pyproject.toml with testpaths = ["tests"])
pytest
# or with stdlib unittest:
python -m unittest discover -s tests -v

# Frontend pure-helper tests (Node.js)
node --test tests/*.cjs

# Lint & format (Ruff config in pyproject.toml)
ruff check .
ruff format .
```

---

## Code Map

### Python backend (`kira/`)

| Path | Responsibility |
| --- | --- |
| `server.py` | Entry-point shim running `kira.main.main()`. |
| `kira/__init__.py` | Prepends `vendor/` (`gpwc`) to `sys.path`; defines `APP_NAME` and `APP_VERSION`. |
| `kira/main.py` | CLI flags, already-running check, `WriterLease` acquisition, server lifecycle, and restart on an adopted working folder. |
| `kira/paths.py` | Program folder, the installed app's working folder, and adopting an older copy's. |
| `kira/logs.py` | `log`, written to the console and a rotating `kira.log` (problems and milestones only). |
| `kira/app.py` | `KiraApp`: settings, pairing secrets, and wiring for all services below. |
| `kira/api.py` | HTTP layer: loopback server plus the switchable network listener, declarative `AUTHED_ROUTES` table, loopback & token auth, scoped Shortcut HMAC tokens, raw-body streaming uploads, range-capable file serving, QR pairing. |
| `kira/errors.py` | `KiraError` HTTP-status exception type. |
| `kira/writer.py` | Cross-platform OS file lock (`WriterLease`) ensuring a single writer per data dir with graceful in-flight request draining. |
| `kira/library.py` | Core library: shoot folders, `_kira.json` manifests, `ingest_file` classification, Review queue, rescans, Finals, `to-edit` tags, move between shoots, rejects, trash, previews. |
| `kira/preview_cache.py` | Previews on the library drive, in `Kira Cache` next to the photo folder: large ones as JPEG files, grid tiles appended to one `.tiles` file per shoot or Google Photos month. The `tiles` table in the SQLite state says where in it each tile is. |
| `kira/quick_edit.py` | Non-destructive Quick Edit normalization, affine geometry/inscribed crop math, Pillow preview/export pipeline (`render_quick_edit_jpeg` with EXIF preservation). |
| `kira/metadata.py` | Header-only capture metadata parsing (JPEG, TIFF-based RAW, HEIC, QuickTime, XMP capture times) without decoding pixels; RAW embedded preview extraction. |
| `kira/visual.py` | Perceptual hashes and distances used to separate edits from copies, resolve burst captures and find a picture that lost its date. |
| `kira/media.py` | Shared helpers: extension tables, SHA-256 hashing, pixel-identity edit digests (including ICC profile), atomic file writes, safe names, folder browsing. |
| `kira/statedb.py` | SQLite store for rebuildable state: import receipts, review items, outbox, iPad replacement tracking, trash log, Drive archives & legacy replicas, Google Photos index & managed albums. |
| `kira/ipad.py` | iPad `Outbox`: queueing with repeat-send guard, Lightroom & chunked Apple Photos delivery, receiving edits, and single-pass `Kira Cleanup` batch replacement (`exact` and `fast` transfer modes). |
| `kira/archives.py` | Portable per-shoot ZIP planner, verified ZIP writer/verifier shared by Google Drive backup and optional SD card export. |
| `kira/drive.py` | Google Drive v3 backup & restore: verified in-place ZIP updates, `drive_sources` unified view over ZIP members and legacy individual backups, parallel restore. |
| `kira/gphotos.py` | Google Photos sync: presence checks (base64 SHA-1), Final uploads via official API, managed private album reconciliation (**★ All Finals** & **Finals · Shoot**), Clean up plan/apply (trash, Archive or **Rejects** album), and optional automatic smaller-iPad-edit archiving. |
| `kira/gpindex.py` | Google Photos metadata index: scans without downloading originals, multi-stage library matching (links → exact hashes → name + capture time), **Skip** state, bounded parallel grid downloader (photos, standalone videos, Live Photos), and desktop-only streaming video proxy. |
| `kira/sources.py` | Finding memory cards; Local drives browser: parallel hashing of external folders/cards, cross-drive duplicate detection, `_trash` duplicate shortcuts on cards, moving library-duplicate files on the library drive into library trash. |
| `kira/sync.py` | `SyncCenter`: **Check everything** (every place in parallel, read-only) and **Sync now** (the chosen steps in order, through the same tasks as the other pages). |
| `kira/google_auth.py` | OAuth for Drive (`drive.file`) and Photos (append-only), consented to one at a time and kept in one DPAPI-encrypted token; retry helpers. |
| `kira/google_photos_web.py` | Unofficial Google Photos web client wrapper (`gpwc`): library listing, item details, hash lookups, album reconciliation, and Archive. |
| `kira/google_signin.py` | Isolated Chrome/Edge DevTools sign-in flow using `websocket-client` to capture verified Google Photos cookies without touching the user's everyday browser profile. |
| `kira/http_pool.py` | Shared HTTP sessions (`requests`) and a bounded-RAM multi-stream `Range` downloader. |
| `kira/winshell.py` | Windows calls through `ctypes`: COM helpers for shortcuts, File Explorer's video frames, listing drives, how busy a drive is, and keeping the PC awake during tasks and iPad transfers. |
| `kira/tiles.py` | `TileMaker`: makes missing grid tiles, then missing perceptual hashes, in the background, one at a time. It pauses while a Kira task runs or any program uses the library drive, and goes on after the drive has rested for 3 seconds. It first moves the previews Kira 1.0.0 kept in the working folder. |
| `kira/tasks.py` | Background task runner with progress, cancellation, and `ordered_parallel` worker helper. |

### Frontend (`web/`) & Scripts (`scripts/`)

Keep text on the page short. Buttons and labels explain themselves. Use at most one short line where photos could be lost, an (i) button (`.info`) for a setting with side effects, and the README for everything else.

| Path | Responsibility |
| --- | --- |
| `web/index.html`, `web/styles.css` | Single-page desktop + mobile UI layout and styling. |
| `web/app.js` | Application state, routing, views (Library, Sync, Shoot, Import, Local drives, Review, Recently received, Mobile, Cloud), viewers, and keyboard handling. |
| `web/shoot.js` | Shoot filtering, sorting and navigation, the large previews held around the photo on screen, and formatting of counts and sizes. |
| `web/sync.js` | Pure wording of the Sync page: turns the facts of a check into rows, steps, and a headline. |
| `web/compare.js` | Pure side-by-side comparison layout, zoom/pan clamping, and 2-up slot helpers. |
| `web/quick_edit.js` | Pure Quick Edit canvas geometry, aspect-ratio crop, and tone math mirrored from `kira/quick_edit.py`. |
| `web/sha256.js` | Browser-side SHA-256 helper for uploads. |
| `web/shortcuts/*.shortcut` | Signed Apple Shortcuts served directly to paired devices (`Kira Installer`, `Kira Import`, `Kira Photos`, `Send to Kira`, `Kira + Photos`, `Kira Cleanup`). Their signing certificates expire in January 2028; iPadOS may refuse to add a file after that, so sign them again before then. |
| `desktop/Program.cs`, `desktop/MainWindow.cs` | Windows app: single instance, WebView2 window, notification area, closing rules, crash recovery. |
| `desktop/Backend.cs` | Starts and stops the backend, waits until it answers, and turns its errors into messages. |
| `desktop/Updater.cs` | Finds, checks and starts updates. |
| `desktop/build.py`, `desktop/setup.iss`, `desktop/smoke_test.py` | Building the Windows installer and trying it out. |
| `.github/workflows/build.yml` | Tests and builds every change; drafts a release for a version tag. |
| `desktop/StatusView.cs`, `desktop/FolderPicker.cs` | Starting and problem screens; the Windows folder picker behind the page's **Browse…** buttons. |
| `scripts/build_ipad_shortcuts.py` | Generates the six `.shortcut` binary plists. `--sign web/shortcuts` has them signed for "anyone" by sign.shortcuty.app, because Apple only signs on a Mac. The files hold no address or token. Raise a changed shortcut's number in `SHORTCUT_VERSIONS` (`kira/ipad.py`) first. |
| `scripts/migrate_old_folders.py` | One-off migration CLI converting pre-Kira photo folders into `<year>/<shoot>/` shoots with manifests. |

---

## File Classification & Manifests

### Fast scan caching

Card imports and Local Drives scans reuse full SHA-256 hashes when a file's path, byte size, and mtime match a previous receipt (reusing a scan still requires a matching hash in the current library before skipping a file; legacy byte-sample receipts are ignored). On a cache miss, a matching filename and size trigger a full hash comparison against the manifest. New files are staged and verified in parallel, then filed in deterministic order so RAW+JPEG pairs and sidecars stay together.

### `Library.ingest_file` pipeline

Every ingest path (card/folder import, browser drag-and-drop, iPad upload, Google Photos, rescan) funnels through `Library.ingest_file`:

1. **Exact bytes (SHA-256):** Already in the library → recorded as duplicate, no second copy written.
2. **Same capture (time, camera model, sub-seconds / XMP when present):**
   - Editor output → next `_editN` version.
   - Unedited same-name file → paired original (RAW + JPEG), higher-resolution original (demoting the older one), or recompressed duplicate in `_copies/`.
3. **Burst disambiguation (multiple shots in the same second):** Compared visually (`kira/visual.py`) against only those candidate shots; ambiguous matches go to **Review**.
4. **No photo from the same time:** Matched by file name within the shoot (or the 60-day iPad sent window for iPad uploads), unless the two look clearly different. Names Kira made up for unnamed uploads do not count.
5. **Same picture anywhere in the library:** Undated files, edits and iPad uploads are compared with every photo by perceptual hash. Matches wait in **Review**: looks alone never file anything. Without one, an iPad upload waits in **Review** too, and any other file becomes a new photo.

**Review** searches for the same picture each time it is opened, so photos imported or hashed later are found as well. `TileMaker` computes missing hashes in the background, from the grid tiles where there are any.

### Storage invariants & Quick Edit

- **Read-only media:** Originals, edits, copies, and Live Photo clips are marked read-only on disk. If an external editor overwrites a tracked file in place, **Rescan folder** preserves it as a new edit.
- **Sidecars & projects:** `.xmp` and project files retain their exact names; replaced versions move to the library trash.
- **Manifest as source of truth:** Each shoot's `_kira.json` stores photo records, Finals, `to-edit` tags, and non-destructive `quick_edit` parameters. A copy under `kira-data/` keeps the shoots listed when the library drive is disconnected.
- **Repeat-edit deduplication:** Before allocating a new `_editN` for an iPad or browser upload, single-frame JPEG, 8-bit PNG, and WebP edits are checked by full-resolution, orientation-corrected pixel + ICC profile digest (cached in SQLite by file SHA-256). Existing identical edits group once in shoot and **Recently received** views (preferring the Final, then latest edit) while manifests and backups still track each physical file.

---

## Mobile Round Trip

All Shortcut endpoints use path-scoped HMAC tokens derived from the paired device token (`_shortcut_token`), so a saved Share Sheet shortcut can only call its own endpoint.

| Stage | Endpoint(s) | Behavior |
| --- | --- | --- |
| **Queue originals** | `POST /api/ipad/send` | Queues originals (RAW when available unless `format: "jpeg"`). Tracks previously delivered photos per shoot (`on_ipad`) and skips resending unless `resend: true`. |
| **Import to Lightroom / Apple Photos** | `GET /api/ipad/import`, `GET/POST /api/ipad/import/{id}/{name}`, `GET/POST /api/ipad/import/photos/chunk/{batch_id}/{chunk}` | Returns the return-upload URL (`format=return`) for `Kira-Return.txt`, or a JSON list of item/chunk URLs for Shortcuts' *Repeat with Each*. Lightroom downloads one file at a time; Apple Photos downloads chunked ZIPs of camera JPEGs (`destination=photos&mode=chunks`). Each item/chunk is confirmed via `POST` after the Shortcut finishes saving it. (`GET /api/ipad/outbox.zip` also streams a ZIP64 archive on demand.) |
| **Upload edits back** | `POST /api/ipad/receive` | Accepts raw file body (optional `X-Kira-Sha256`), sniffs file type if extensionless, matches against the 60-day sent hints, deduplicates repeat exports by pixel digest, and returns a plain-text receipt (`Saved ...` lets `Kira + Photos` know when to also save to Apple Photos). |
| **Add and update shortcuts** | `GET /api/ipad/shortcut/{name}.shortcut` | `Kira Installer` downloads the file, sets its exact name (Shortcuts names an import after its file, and Safari numbers repeat downloads), deletes every copy of the shortcut, checks that they are gone, and opens the file in Shortcuts. It does not rely on **Replace** in Shortcuts, which can leave two shortcuts with the same name. iPadOS accepts `shortcuts://import-shortcut` only for iCloud links. Shortcuts add their version to the requests they make anyway: iPadOS asks for permission per action that sends something, so a separate update check would cost another question. It remembers **Always Allow** by the action's `UUID`, and since macOS 26 it no longer saves one for actions that lack it, so the build script gives every action a fixed one. The Mobile page lists versions older than `SHORTCUT_VERSIONS`, and upload receipts mention them once a day. The last version seen is kept in the state store; requests without one come from the first shortcuts and count as version 1. |
| **Batch replace in Apple Photos (`Kira Cleanup`)** | `GET /api/ipad/replace` → `POST /api/ipad/replace/match` → `GET /api/ipad/replace/batch/{batch_id}/{chunk}` → `POST /api/ipad/replace/done/{batch_id}` | Computes a tight `Date Taken` window for up to 200 pending replacements, matches Apple Photos metadata in one server pass, streams missing edits as chunked ZIPs (`exact` lossless bytes, or `fast` Q88 re-encode preserving dimensions/EXIF/ICC when >3 MB and iPad auto-backup is off), and records `saved` / `verified` stages separately so retries never double-save. |

---

## Cloud Sync & Transport Rules

### Google Drive & SD card ZIPs

- **Drive backup** writes one `ZIP_STORED` archive per shoot under `Kira Library/<year>/<shoot>.zip` containing `Finals/` and the matching `Unedited/` originals, RAW and JPEG.
- Member relative paths and SHA-256 hashes form an archive fingerprint; unchanged ZIPs are verified remotely, and changed ZIPs are updated in place by Drive file ID.
- After verifying Drive's `sha256Checksum`, Kira records the archive and its member hashes in one SQLite transaction.
- The `drive_sources` SQL view unifies ZIP members and legacy individual Drive backups for restore, card wipe checks, and iPad backup badges. Restore downloads each needed ZIP once and verifies both archive and extracted member hashes.
- **Card export** shares `kira/archives.py`'s planner (JPEG originals only, with optional `all_jpegs=True`), writes a verified temporary ZIP before replacing any prior Kira ZIP on the card, reserves 25% free space, and never enters the Drive index.

### Google Photos sync & clean-up

- **Sync Finals** uploads missing eligible Finals via the official Photos Library API, then uses the web client to match exact hashes and reconcile private **★ All Finals** and **Finals · Shoot** albums — even when zero new uploads are needed.
- SQLite tracks managed album IDs and content keys separately from legacy upload receipts. Additions are verified before stale entries are removed by album-specific ID; shared or ambiguous albums are skipped. If Photos web is signed out, upload-only mode still works.
- **Clean up** looks up candidate files by base64 SHA-1 via the web client. That search never returns photos Google compressed (Storage saver), so those are found by dedup key in the last scan (`gp_items`).
- `_cleanup_items` decides per item, from Google's live answer: `trash` only for an edit with an upload receipt that Google lists as an app upload, that is not in a shared album or saved on the iPad, and whose Final is visible at original quality; `reject` for rejected photos; `archive` for the rest. `cleanup_apply` runs it again for the chosen photos and refuses if any answer changed.
- `GetItemInfo` does not say reliably that an item is in the trash, so the trash is listed instead. Google also leaves items out of large answers at random, so `_all_details` asks again. An item without a basic answer is skipped, and one without a detailed answer is treated as coming from a phone.
- **iPad auto-backup (`ipad_auto_backup`)** is a per-library setting enforced even when Photos web is disconnected. It excludes iPad edits from PC uploads while keeping them eligible for exact-hash matching and private album sync, preserves earlier album entries while an edit is pending, forces `exact` mode for `Kira Cleanup`, and holds unpinned ≤ 2048 px exports of > 2048 px originals.
- **Automatic smaller-iPad-edit archiving** is a separate opt-in per library and web account. Triggered during the 10-minute session check, it archives an earlier ≤ 2048 px Kira upload only after re-verifying the account, timestamps, visibility, non-favorite status, upload description, local preview match, and presence of both exact Google matches. It never uploads, deletes, or edits albums.

### Check everything & Sync now (`kira/sync.py`)

- `POST /api/sync/check` starts a `sync-check` task that looks at the library folder, plugged-in drives, Drive, and Google Photos on separate threads. Each area stores plain facts, or an `error` that leaves the others alone. `GET /api/sync` returns the facts so far, what each area is busy with, and the outcome of the last run. Nothing is kept across restarts.
- A check changes no photo, album, or queue. It does update Kira's own index: `DriveBackup.check` forgets ZIPs that Drive no longer holds, and the lookup of Finals and the scan refresh the Google Photos tables.
- A check must stay quick on a large library, so it never reads photos to find something out. Phone photos without a copy in Google Photos come from the scan's matches (`GooglePhotosIndex.phone_without_copy`). Proving it byte for byte is left to **Check for exact copies**, which has to read every phone photo once.
- `Library.folder_changes` compares directory listings with the manifests, and `rescan` does the filing. Both share `_shoot_files` and `_untracked`, so they agree on what a change is.
- `PhotosSync.check_finals` and `upload_finals` share `_upload_plan` and `_album_plan`, for the same reason.
- `POST /api/sync/run` takes the chosen steps and runs them in the order of `STEPS`: arrivals (`card`, `folders`, `restore`), then `ipad`, then backups and uploads. Steps start the ordinary tasks (`KiraApp.start_*`) and wait with `TaskRunner.follow`, so their conflicts still apply. `drive-check`, `drive-backup` and `drive-restore` exclude each other: a check would take a ZIP that is being replaced for one changed outside Kira, and it forgets ZIPs that a restore may be about to read.
- After a run Kira looks again, except at what the run just verified (Drive's checksums) and at the slow timeline scan. A stopped check or run discards its facts rather than showing half a result.
- The iPad's facts come from the outbox and are recomputed for every request. `ipad_seen_at` records, to the minute, when a paired device last made a request.

### HTTP transport (`kira/http_pool.py`)

- Each thread keeps one `requests` session, so its HTTP/1.1 connections stay open between requests.
- Large downloads (> 6 MB) use a bounded-RAM, sequential-write 6-stream HTTP `Range` downloader.

---

## Security & Authentication

### Desktop & mobile pairing

- On Windows, `KiraHTTPServer` listens on `127.0.0.1` and, while mobile access is on, a second listener on `0.0.0.0` shares its app and port (`POST /api/network`, saved as `network` in `config.json`). Switching never interrupts the desktop UI, and requests on connections left open by the device are refused once it is off. New installs start off; a `config.json` without the key keeps it on.
- Desktop-only routes (`requires_local=True` in `AUTHED_ROUTES`) reject non-loopback clients.
- Pairing presents a one-time QR secret or 6-digit code and returns a persistent device token supplied via `X-Kira-Token` (or `token` query parameter).
- Shortcuts receive path-scoped HMAC tokens (`_shortcut_token`) rather than the master device token.
- This provides access control, **not transport encryption** — Kira serves plain HTTP on trusted private networks only.

### Google Photos web sign-in

Everything that needs the web session is an experimental extra: `photos_web` in `config.json`, switched with `POST /api/photos/web`. New installs start with it off, which hides those controls (`.web-on` in the page); a `config.json` without the key keeps it on. Turning it off deletes the saved session.

`POST /api/google/web-signin` starts a background sign-in (`GET` polls status, `DELETE` cancels); all three require desktop loopback auth. Kira launches installed Chrome or Edge with a fresh temporary profile. The user completes Google's login/MFA directly and closes the window, which has no DevTools port. Kira then opens the profile headless on an ephemeral loopback DevTools port, extracts only Google-domain cookies via CDP, verifies them with `gpwc`, encrypts and saves the session, and closes/deletes the temporary browser profile. Failed or cancelled sign-ins never overwrite an existing session; sign-in expires after 15 minutes.

*Why this approach:* Google's [Library API changes](https://developers.google.com/photos/support/updates) restrict official API access to app-created items, Windows Chrome [App-Bound Encryption](https://security.googleblog.com/2024/07/improving-security-of-chrome-cookies-on.html) prevents reading the default profile's cookie DB, and Chrome [requires a separate profile for remote debugging](https://developer.chrome.com/blog/remote-debugging-port). Following the browser-login pattern from [gphotohandler](https://github.com/hensenx/gphotohandler) with `websocket-client` avoids bundling Playwright/Chromium while keeping the everyday profile untouched.

---

## API Guarantees Worth Preserving

- **HTTP Range support:** Large file downloads and desktop video streaming honor `Range` requests.
- **Atomic staging:** Uploads stream to `.kira-staging` on the library drive, verify hashes, and move into place — never overwriting existing files.
- **Non-blocking long work:** Imports, Drive backups, card exports, Google Photos scans/syncs, and Local Drive checks run as background tasks (`GET /api/tasks/{id}`, `POST /api/tasks/{id}/cancel`).
- **Explicit trash confirmation:** Emptying the library trash requires `confirm: true`.
- **Single-writer safety:** `WriterLease` blocks concurrent Kira instances on the same data directory and drains in-flight requests cleanly on shutdown.
