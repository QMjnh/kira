<p align="center">
  <img src="media/kira_banner.png" alt="Kira sits between capture, editing, cloud sync, and archive, connecting the tools you already use" width="100%">
</p>

<h1 align="center">Kira</h1>

<p align="center">
  <strong>Connect your camera, phone, PC, and cloud.</strong><br>
  Import, dedupe, and organize photos, edit in any app, keep every version, and verify every backup, using the apps and storage you already have.
</p>

<p align="center">
  <a href="#quick-start">Quick Start</a> ·
  <a href="#what-kira-does">Features</a> ·
  <a href="#how-a-shoot-folder-looks">Folder Layout</a> ·
  <a href="#a-shoot-end-to-end">Workflow</a> ·
  <a href="#ipad-editing--shortcuts">iPad &amp; Shortcuts</a> ·
  <a href="#google-drive--google-photos">Cloud Sync</a> ·
  <a href="#keyboard-shortcuts">Shortcuts</a> ·
  <a href="ARCHITECTURE.md">Architecture</a> ·
  <a href="#license">License</a>
</p>

---

## Why Kira?

Your photos already pass through a camera, a phone, an editor, an iPad, and a couple of clouds. Every hop is a manual copy, and you end up with `final-final-2.jpg` scattered across five folders and two drives.

Kira doesn't ask you to move into a new app. **Keep shooting, editing, and backing up where you do now.** Kira is the helper in the middle: it carries files between those tools, sorts everything that arrives into **one plain folder per shoot on your PC**, and keeps the clouds in step:

```text
Camera card / local folder ─┐                                         ┌─ Google Drive (verified per-shoot ZIPs)
Google Photos (import) ─────┼─► Kira Library (one folder per shoot) ──┼─ Google Photos (Finals albums & clean-up)
iPad / desktop edits ───────┘      originals + edits side by side     └─ Optional SD card backup ZIPs
```

You keep your editor (Lightroom, Apple Photos, anything that reads files), your clouds, and your folders. Kira just removes the copying between them.

You never have to tell Kira what a file is. It matches exact bytes, capture metadata, and visual identity to file RAW+JPEG pairs, edits, and recompressed copies next to the shot they belong to. Anything uncertain waits safely in **Review** — nothing is silently overwritten or deleted.

> Want the full visual map of how files move across devices and cloud services? Open [`docs/photo-workflow-diagram.html`](docs/photo-workflow-diagram.html) in your browser.

---

## Quick Start

### Windows app

1. Download **[Kira-Setup.exe](https://github.com/QMjnh/kira/releases/latest/download/Kira-Setup.exe)** (14 MB) and open it. It needs neither Python nor administrator rights.
2. If Windows says it protected your PC, choose **More info → Run anyway**. Kira is not signed yet, so Windows does not know it.
3. Choose where your photos should live. Kira suggests a folder on the drive with the most free space. It's an ordinary folder you can browse even without Kira.
4. Import from a memory card or folder. The iPad and Google are optional and can wait.

Kira looks for a newer version on GitHub when it starts and offers to install it. That request says nothing about you or your photos. To remove Kira, use **Settings → Apps** in Windows. It asks whether to keep your settings, and never touches your photo library.

<details>
<summary>Run it from the source code instead</summary>

#### 1. Install prerequisites

- **[Python 3.11+](https://www.python.org/downloads/windows/)** (check **Add Python to PATH** on Windows)
- **Pillow** (required for thumbnails, previews, Quick Edit, and visual/pixel matching):

```powershell
pip install pillow
```

*Optional extras:*
- `pip install pi-heif` — previews and matching for iPhone HEIC photos
- `pip install av` — thumbnails for videos Windows cannot show itself, such as iPhone HEVC clips on a PC without the HEVC extension (PyAV)

#### 2. Run Kira

Clone or download this repository, open a terminal in the folder, and run:

```powershell
.\start-kira.ps1
```

Kira opens at `http://127.0.0.1:8787` in your browser.

To store Kira's working data (catalog cache, thumbnails, SQLite state, settings) in a custom folder:

```powershell
.\start-kira.ps1 -DataDir "E:\Kira"
```

If something goes wrong, look in `logs\kira.log` in that folder. It records startup, problems, and failed requests, without access tokens.

If PowerShell blocks local scripts, allow them for the current terminal session and re-run:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
```

</details>

---

## What Kira Does

| Area | What you get |
| --- | --- |
| **Smart ingest & dedup** | Imports from SD cards, folders, drag-and-drop, or Google Photos. Deduplicates by SHA-256, pairs RAW + JPEG originals, groups edits with their capture, and skips repeat uploads of visually identical edits (including color profile). |
| **Version control for edits** | Every edit that comes back, from the iPad or a desktop editor, is saved next to its original as the next `_editN` version. Nothing is overwritten. One version is the **Final** (newest by default, or pin any), and re-exports of the same image are recognized and skipped. |
| **Cull & organize** | Filter shoots by **Keepers**, **To edit**, **Edited**, **Not edited**, or **Rejected**. Move photos between shoots while keeping versions and Live Photo clips intact. Rejects move to `_rejects/` and are never deleted. |
| **Side-by-side compare** | Compare 2 or more photos — or multiple versions of the same photo — in grid or 2-up view with synced zoom (up to 6×) and pan. |
| **Non-destructive Quick Edit** | Test brightness, contrast, 90° rotation, straighten, horizontal/vertical shear, **Trim corners**, and aspect-ratio crop without modifying originals. Optionally **Save as edit** to render a full-resolution JPEG with capture EXIF preserved. |
| **iPad editing over Wi-Fi** | Pair via QR code or 6-digit code. Send keepers to **Lightroom** or **Apple Photos** with ready-made Shortcuts, upload finished edits straight back, and use **Kira Cleanup** to swap Photos originals for finished edits in one batch. |
| **Local drives browser** | Inspect SD cards or folders without importing. Hash files to find duplicates across a drive, write `_trash` duplicate shortcuts on cards, or move library-duplicate files on the library drive into library trash. |
| **Google Drive backup** | Verified per-shoot ZIPs containing each **Final** and its matching unedited JPEG, updated in place, with one-click **Restore missing files** and optional **SD card ZIP backup**. |
| **Google Photos sync & clean-up** | Publish Finals to **★ All Finals** and private **Finals · Shoot** albums, reuse exact copies already in Photos, and tidy away old edits, superseded originals, and rejects. |

---

## How a Shoot Folder Looks

```text
G:\Kira Library\2026\2026-07 NYC\
  DSC01234.ARW            Original RAW (read-only)
  DSC01234.JPG            Original JPEG (read-only)
  DSC01234_edit1.jpg      First edit that came back (read-only)
  DSC01234_edit2.jpg      Second edit (read-only)
  DSC01234.ARW.xmp        Sidecar (exact filename kept)
  _rejects\               Culled photos (never deleted)
  _copies\                Recompressed duplicates (WhatsApp, Instagram, …)
  _kira.json              Shoot manifest (which version is Final, Quick Edits, tags)
```

- **Versions are never overwritten.** Each distinct edit becomes the next `_editN` file.
- **One Final per photo.** By default, the newest edit is the **Final**; you can pin any version (or unpin it) in the viewer. A small Lightroom export (2048 px) never replaces a full-size edit on its own. Kira marks it **Small**, and **Send to Kira** says so.
- **Repeat exports don't clutter the shoot.** Sending the same Lightroom export again — even with a different filename or export metadata — is recognized by full-image pixel + ICC color profile comparison and skipped. Crops, color changes, and resolution changes still create a new version.
- **Works offline.** A local cache lets you browse thumbnails even while your external library drive is unplugged.

---

## A Shoot, End to End

1. **Import** — Open **Import** and import from a **folder or card** (Kira finds a connected SD card and suggests a shoot name from the dates; it copies only new files and verifies every byte) or **Google Photos** *(experimental, off until you turn it on)* to pull phone photos, videos, and Live Photos directly into a shoot.
2. **Cull, Compare & Quick Edit** — Reject misses (`X`), compare close shots side by side (`C`), test crops/tone/straightening with **Quick edit** (`Q`), and flag keepers for full editing with **To edit** (`E`).
3. **Edit on iPad or Desktop**
   - **iPad:** Select keepers and click **Send to mobile** (choose **RAW when available** or **JPEG**). Import with Shortcuts, edit in Lightroom or Apple Photos, and share finished exports back with **Send to Kira**.
   - **Desktop editors:** Open files right from the shoot folder (**Open folder**), save edits alongside them, and click **Rescan folder** — or drag and drop exports onto the shoot page.
4. **Back up to Drive** — On **Cloud**, click **Back up to Drive** to build or update verified per-shoot ZIPs (and optionally save backup ZIPs to an SD card).
5. **Sync Finals to Google Photos** — On **Cloud**, click **Sync Finals** to publish and organize eligible Finals in **★ All Finals** and private **Finals · Shoot** albums.
6. **Verify before erasing a card** — On **Import**, with the card chosen, click **Is it safe to wipe?** to check every file on the card against your library and Drive backups. *(RAW files, videos, and photos without a Final may still have only one local copy; formatting also erases any backup ZIPs on the card.)*

---

## Import from Google Photos

*Experimental.* Google doesn't let apps read your whole Google Photos library, so this uses the Google Photos website with your sign-in, and can stop working when Google changes the site. On **Cloud**, turn on **More with Google Photos** and click **Sign in to Photos web**. Then open **Import**, choose **Google Photos**, and click **Scan Google Photos** to index metadata without downloading originals.

- **Browse & filter:** Group **By month** or **Every item**, filter by media type (**Photos & videos**, **Photos only**, **Videos only**), and slice by **Not in library**, **Same shot, other file**, **In library**, or **Skipped**.
- **Select across months:** Tick thumbnails, Shift-click ranges, or click **Select all** to include items below **Show more**. Selections persist across months until cleared or reloaded.
- **Skip clutter permanently:** Select screenshots, receipts, or memos and click **Skip**. Skipped items leave the default view and missing count even after rescans; restore them anytime from the **Skipped** filter (**Don't skip**).
- **Preview videos & Live Photos:** Click a video thumbnail to stream it before downloading (playback depends on browser codecs; all videos can still be downloaded). Live Photos download their still and motion clip together.
- **Fast parallel downloads:** Click **Review import**, pick a new or existing shoot, and click **Download to Kira** (up to 10 concurrent downloads; failed or stopped items stay selected for retry).
- **Optional album & Archive:** By default, Google Photos is left untouched. Check **Also move them to an album in Google Photos and out of the timeline** (requires Photos web sign-in) to file imported items into a private album named after the shoot and hide them from the main timeline. Uncertain matches, Review items, and shared/ambiguous album names are skipped.

---

## iPad Editing & Shortcuts

On the **Mobile** page, click **Turn on mobile access** (until then only your PC can open Kira), then pair your iPad once by scanning the QR code or entering the 6-digit pairing code. If Windows asks about Python, that is Kira: choose **Allow**, for both kinds of network if it lists two. Kira remembers which photos have already been sent so clicking **Send to mobile** again won't duplicate them unless you confirm a resend.

### Ready-made Shortcuts

1. On Kira's **Mobile** page in Safari, tap **Get Kira Installer**, open it from Safari's Downloads list and tap **Add Shortcut**. You do this once.
2. Tap the shortcuts you need. Kira Installer deletes the copies you have, numbered ones like **Kira Cleanup 2** included, and hands the new one to the Shortcuts app for you to add.

| Shortcut | When to use it | What it does |
| --- | --- | --- |
| **Kira Installer** | Adding and updating the others | Puts the shortcut you tapped on the Mobile page in place of every older copy. |
| **Kira Import** | Starting in **Lightroom** *(default)* | Imports queued originals — including RAWs — straight into Lightroom and saves your PC's return address (`Kira-Return.txt`). |
| **Kira Photos** | Starting in **Apple Photos** | Saves queued camera JPEGs into Apple Photos in chunked ZIPs (RAW-only items stay queued for Lightroom). |
| **Send to Kira** | Sending finished edits back | Uploads exported edits from Lightroom or Apple Photos over Wi-Fi straight into the right shoot. Check **Recently received from mobile** to verify. |
| **Kira + Photos** | Sending to Kira **and** Apple Photos *(optional)* | Uploads new Lightroom exports to Kira and saves a copy to Apple Photos once Kira accepts them (skips repeat exports already in Kira). |
| **Kira Cleanup** | Replacing Photos originals with Kira edits *(optional)* | Matches pending camera JPEGs in Apple Photos in one fast pass, downloads missing Finals in batches, previews only the originals, and moves confirmed originals to Recently Deleted. |

**Updates:** Each shortcut tells Kira its version when it runs. The Mobile page lists the ones that are out of date, and Send to Kira and Kira + Photos mention it after sending, once a day.

**Permissions:** The first time you use a new or updated shortcut, iPadOS asks whether it may send your photos and Kira's address to your PC. Tap **Always Allow**, not Allow Once, and it stops asking. Sharing from another app asks once more.

### Recommended iPad workflows

- **Start in Lightroom *(recommended to keep one image in Apple Photos)*:** Pick **Start in → Lightroom** on the Mobile page and run **Kira Import**. When done editing, either share to **Send to Kira** (or **Kira + Photos** to also save to Photos), or save one copy to Photos via **Share → Save copy to device** *(for full size: **Export as → JPG → Largest Available Dimensions → Save Image** with capture metadata)* and finish in Apple Photos before using **Share → Send to Kira**.
- **Start in Apple Photos:** Pick **Start in → Apple Photos** and run **Kira Photos**. Edit in Photos and tap **Done → Share → Send to Kira** — or hand off to Lightroom via **Done → Share → Lightroom**.
- **If your PC's Wi-Fi IP changes:** Run an import again or tap **Connect for uploads** on the Mobile page to refresh `Kira-Return.txt`.

<details>
<summary>How <strong>Kira Cleanup</strong> (Update Photos) works</summary>

1. Get **Kira Cleanup** on the Mobile page and tap **Update Photos** once to connect (`Kira-Cleanup.txt`). After that, you can also run it directly from the Shortcuts app.
2. Each run scans up to **200 pending camera JPEGs** saved via **Kira Photos** in the last 60 days that now have a newer iPad JPEG marked **Final** in Kira.
3. Choose an **Edit transfer** mode on the Mobile page:
   - **Exact file** — transfers the exact bytes *(the only choice while **Let mobile devices upload their own edits** is on)*.
   - **Fast (~4× smaller)** — keeps full resolution, EXIF, and ICC profile while re-encoding large JPEGs for faster Wi-Fi transfer.
4. Favorites, hidden photos, known Live Photos, and ambiguous matches are automatically skipped.
5. Before deleting anything, the shortcut previews **only the originals** and asks for confirmation. Removal moves them to Apple Photos' **Recently Deleted** (which syncs via iCloud Photos). Both files always remain safe in Kira, and Lightroom is untouched.
6. Use **Retry skipped** on the Mobile page to retry skipped or cancelled items without duplicating already-saved edits.

</details>

---

## Google Drive & Google Photos

Both cloud workflows live on the **Cloud** page and run independently.

### Google Drive Backup (Per-Shoot ZIPs)

- **What's backed up:** One verified ZIP per eligible shoot at `Kira Library/<year>/<shoot>.zip`:
  - `Finals/` — each photo's pinned Final or newest still edit.
  - `Unedited/` — the matching original camera JPEG, when available *(an original pinned as Final appears once; a RAW-only shot with a JPEG edit contributes just the edit)*.
- **What stays out:** Rejects, RAW files, videos (including Live Photo clips), earlier edits, sidecars, project files, and photos without a usable Final.
- **Smart updates & restore:** Subsequent backups update only changed ZIPs in place and verify Drive's SHA-256 checksum. If files go missing locally, run **Rescan folder** and **Restore missing files** to recover them from verified ZIPs (or legacy individual Drive backups).
- **Optional SD card backup ZIPs:** Expand **Save backup ZIPs to an SD card** on the Cloud page to write verified shoot ZIPs to `Kira Backups` on a card (or enable **Include photos without edits** to write to `Kira Backups - All JPEGs`). Both exclude rejects, reserve at least 25% free space for the camera, and are never counted as proof that a card is safe to wipe.

### Google Photos Finals & Clean-Up

Without **More with Google Photos**, Kira only uploads your Finals to your timeline (**Upload Finals**). Albums, exact-copy checks and clean-up need it turned on and a Photos web sign-in.

- **Sync Finals:** Adds each eligible photo's Final to **★ All Finals** and a private **Finals · Shoot** album. Skips rejects, RAWs, videos, and phone originals. Reuses exact copies already in Google Photos (zero duplicate uploads) and removes superseded or rejected entries from managed Finals albums on the next sync. Ordinary albums and your main timeline are never modified by sync.
- **Check for exact copies:** Matches phone photos, edits, and Google Photos imports against Google Photos by hash (independent of Drive ZIP selection).
- **Clean up:** Leaves the Final as the only version in your timeline. **Find copies** lists what else is there and where it goes; untick what you want to keep, then click **Tidy up**. Kira checks everything again first and skips favorites and photos whose Final isn't visible in Google Photos.
  - **Trash:** older edits that Kira uploaded from this PC. You can restore them in Google Photos for 30 days, and Kira keeps its own copy.
  - **Archive:** originals, recompressed copies, anything saved to your iPad with **Update Photos**, and anything a phone backed up. Google also deletes a trashed photo from the phone it came from, so Kira never trashes these.
  - **Rejects album:** photos you rejected, archived as well.
- **Let mobile devices upload their own edits *(optional)*:** Keeps a single uploader for iPad edits in the current library. Save finished exports to Apple Photos with Google Photos backup enabled; Kira skips uploading iPad edits itself (including pinned ones) and adds them to private Finals albums once exact matches appear in Google Photos. In this mode, **Update Photos** transfers exact JPEGs and holds unpinned exports ≤ 2048 px when the original is larger than 2048 px (pin a smaller crop if you want to use it).
- **Hide smaller copies of mobile edits *(optional)*:** While Kira is running and signed in to Photos web, checks every 10 minutes for larger matching Finals saved via **Update Photos**. Once both versions appear in Google Photos, Kira archives the earlier ≤ 2048 px Kira upload while leaving originals, favorites, and different edits untouched.

### Google Setup

Kira comes without a Google client, so Google features need one of your own. Everything else works without it.

1. Create a **Desktop app** OAuth client in the [Google Cloud Console](https://console.cloud.google.com/) with the **Google Drive API** and **Photos Library API** enabled.
2. Save the downloaded credentials JSON as `google-oauth-client.json` in Kira's data folder: `%LOCALAPPDATA%\Kira\data` for the Windows app, or `kira-data` when you run it from the source code. Keep that file to yourself.
3. On the **Cloud** page, click **Connect Google Drive**, **Connect Google Photos**, or both. Each asks Google only for its own permission: on Drive, Kira sees only the files it puts there; in Google Photos, it can add photos but not see or change the ones already there. For Google Photos imports, albums, exact-copy checks, and clean-up, also turn on **More with Google Photos** and click **Sign in to Photos web** (uses an isolated temporary Chrome or Edge profile). *Note: Photos web uses Google Photos' unofficial web interface; if Google changes it, OAuth uploads and Drive ZIP backups keep working.*

---

## Local Drives & Folder Migration

- **Local drives (`Local drives` tab):** Browse any card or folder outside your library without changing it. Click **Check files** to hash files in parallel and see what is already in your library or duplicated elsewhere on the drive. On removable cards, **Make shortcuts to duplicates** writes links into a `_trash` folder (with `DUPLICATES.txt`) without moving files. On the library drive itself, **Move library copies to trash** moves already-imported outside copies into the library trash.
- **Migrating pre-Kira folders:** Have existing folders of photos you want to convert into `<year>/<shoot>/` shoots? Stop Kira and run:

```powershell
python scripts/migrate_old_folders.py          # dry run: see what would move
python scripts/migrate_old_folders.py --apply  # move and classify files
```

---

## Keyboard Shortcuts

| Context | Keys |
| --- | --- |
| **Photo viewer** | `←` `→` Next / previous photo · `Q` Quick edit · `E` Toggle **To edit** · `X` Reject · `U` Restore · `F` Toggle **Final** |
| **Side-by-side compare** | `C` Compare selected *(from shoot)* · `←` `→` Focus or step pane · `1` / `2` Switch 2-up pane · `Z` Zoom · `+` / `-` Step zoom · `0` Fit · `S` Sync zoom · `Q` Quick edit · `E` To edit · `X` Reject · `U` Restore · `F` Toggle Final *(when comparing versions)* |
| **Quick edit** | `←` `→` Next / previous photo · `\` Hold original · `P` Preview crop · `[` `]` Rotate 90° · `E` To edit · `X` Reject · Double-click any slider label to reset |

---

## Privacy & Network Security

- **Local-first by design:** Your originals and edits live in plain folders on your own drive.
- **Loopback-only desktop UI:** Administrative and desktop-only endpoints reject non-loopback clients.
- **Closed to your network until you say so:** A new Kira answers only your PC. **Turn on mobile access** on the Mobile page opens it to your network, and **Turn off mobile access** closes it again. If you used Kira before this switch existed, access stays on.
- **Trusted networks only:** iPad pairing requires a one-time QR/6-digit code and issues a persistent device token, with narrowly scoped tokens for Shortcuts. Traffic between your PC and iPad uses plain HTTP, so run Kira on a trusted home network or private hotspot. Kira keeps your PC from falling asleep during transfers, but closing a laptop's lid still stops them.
- **Keep Shortcut connection files private:** `Kira-Return.txt` grants upload access and `Kira-Cleanup.txt` grants retrieval of eligible edits; both live in your iCloud Shortcuts folder.

---

## Architecture & Development

For module layout, classification rules, sync guarantees, API behavior, and how to run the Python and JavaScript test suites, see [`ARCHITECTURE.md`](ARCHITECTURE.md).

---

## License

Kira is free for personal, noncommercial use, including modifying it and running it yourself. Business use needs a separate license: [open an issue](https://github.com/QMjnh/kira/issues) to get one.

Kira is source-available under the [Business Source License 1.1](LICENSE). Each release becomes open source (GPL-2.0-or-later) four years after it ships.
