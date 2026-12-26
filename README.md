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
  <a href="#check-everything-at-once">Sync</a> ·
  <a href="#mobile-editing">Mobile</a> ·
  <a href="#google-drive--google-photos">Cloud</a> ·
  <a href="ARCHITECTURE.md">Architecture</a> ·
  <a href="#license">License</a>
</p>

---

## Why Kira?

Your photos already pass through a camera, a phone, an editor, a tablet, and a couple of clouds. Every hop is a manual copy, and you end up with `final-final-2.jpg` scattered across five folders and two drives.

**Keep shooting, editing, and backing up where you do now.** Kira carries files between those tools, sorts everything that arrives into **one folder per shoot on your PC**, and keeps the clouds in step:

```text
Camera card / local folder ─┐                                         ┌─ Google Drive (verified per-shoot ZIPs)
Google Photos (import) ─────┼─► Kira Library (one folder per shoot) ──┼─ Google Photos (Finals albums & clean-up)
Mobile / desktop edits ─────┘      originals + edits side by side     └─ Optional SD card backup ZIPs
```

Kira matches exact bytes, capture metadata, and visual identity to file RAW+JPEG pairs, edits, and recompressed copies next to the shot they belong to. Anything uncertain waits in **Review** — nothing is silently overwritten or deleted.

Full map: [`docs/photo-workflow-diagram.html`](docs/photo-workflow-diagram.html).

---

## Quick Start

### Windows app

1. Download **[Kira-Setup.exe](https://github.com/QMjnh/kira/releases/latest/download/Kira-Setup.exe)**.
2. If Windows says it protected your PC, choose **More info → Run anyway**.
3. Choose where your photos should live. Kira suggests a folder on the drive with the most free space.
4. Import from a memory card or folder.

Kira checks GitHub for updates when it starts. Uninstall from **Settings → Apps**; it asks whether to keep your settings.

<details>
<summary>Run it from the source code instead</summary>

- **[Python 3.11+](https://www.python.org/downloads/windows/)** (check **Add Python to PATH** on Windows)
- **Pillow:** `pip install pillow`

*Optional:* `pi-heif` (iPhone HEIC), `av` (video thumbnails, e.g. iPhone HEVC), `curl_cffi` (faster Google transfers).

```powershell
.\start-kira.ps1
```

Kira opens at `http://127.0.0.1:8787`. Use `-DataDir "E:\Kira"` for a custom working folder. Logs are `logs\kira.log` there.

If PowerShell blocks local scripts:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
```

</details>

---

## What Kira Does

| Area | What you get |
| --- | --- |
| **One check for everything** | **Check everything** looks at shoot folders, cards and backup drives, the mobile queue, Google Drive, and Google Photos. **Sync now** does whatever is behind, in order. |
| **Smart ingest & dedup** | Imports from SD cards, folders, drag-and-drop, or Google Photos. Deduplicates exact copies, pairs RAW + JPEG originals, groups edits with their capture, and skips visually identical re-exports. |
| **Version control for edits** | Every returning edit is saved next to its original as the next `_editN` version. Nothing is overwritten. One version is the **Final** (newest by default, or pin any), and re-exports of the same image are recognized and skipped. |
| **Cull & organize** | Filter by **Keepers**, **To edit**, **Edited**, **Not edited**, or **Rejected**. Move photos between shoots with versions and Live Photo clips intact. Rejects go to `_rejects/` and are never deleted. |
| **Side-by-side compare** | Compare 2 or more photos — or versions of the same photo — in grid or 2-up view with synced zoom and pan. |
| **Non-destructive Quick Edit** | Test brightness, contrast, 90° rotation, straighten, shear, **Trim corners**, and aspect-ratio crop without modifying originals. **Save as edit** writes a full-resolution JPEG with capture EXIF. |
| **Mobile editing over Wi-Fi** | Pair a phone or tablet via QR or 6-digit code. Send keepers to **Lightroom** or **Apple Photos** with Shortcuts, upload finished edits back, and use **Kira Cleanup** to swap Photos originals for finished edits. |
| **Local drives browser** | Inspect SD cards or folders without importing. Find duplicates, write `_trash` shortcuts on cards, or move already-imported copies on the library drive into library trash. |
| **Google Drive backup** | Verified per-shoot ZIPs of each **Final** and its original RAW and JPEG, updated in place, with **Restore missing files** and optional SD card ZIP backup. |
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
- **One Final per photo.** The newest edit is the **Final** unless you pin another. A small Lightroom export (2048 px) never replaces a full-size edit on its own; Kira marks it **Small**.
- **Repeat exports don't clutter the shoot.** The same export again is skipped, even with a different filename. Crops, color, and resolution changes still create a new version.
- **Disconnected drives.** Kira keeps a local copy of the shoot list and photo records. Reconnect the library drive to load saved previews.

### Preview storage

Kira keeps generated previews on the photo library drive. For example, a library at `G:\photos` uses a library-specific folder under `G:\Kira Cache`. Your settings, Google sign-in and catalog stay in the working folder. Older preview files in the working folder are left alone.

- When the drive is idle, Kira fills missing grid tiles for the library. An imported RAW and JPEG pair shares one tile. An import can finish before its thumbnails are ready. The remaining work reads from the library, so the card can be removed after the import finishes.
- Opening a photo uses a suitable embedded camera preview when available. Kira makes other large previews on demand. Browsing ahead keeps nearby photos in memory. Google Photos previews load as you browse.
- On the desktop, open **Library → Saved previews** to manage the library grid, large library previews, Google grid and large Google previews independently. Turning off saving keeps existing files. **Clear** also removes those cached images and leaves saving off. **Rebuild** clears the selected cache and enables saving again. Only the library grid fills in the background. These controls leave originals, edits and shoot records alone.
- Emptying the trash also frees space used by previews of the deleted files. Kira keeps previews for files still in the library or awaiting review, including photos you reimported. Google Photos previews are unaffected.

---

## A Shoot, End to End

1. **Import** — From a **folder or card** (Kira finds a connected SD card and suggests a shoot name from the dates) or **Google Photos** for phone photos, videos, and Live Photos.
2. **Cull, Compare & Quick Edit** — Reject misses (`X`), compare close shots (`C`), test crops/tone/straightening with **Quick edit** (`Q`), flag keepers with **To edit** (`E`).
3. **Edit on mobile or desktop**
   - **Mobile:** Select keepers and click **Send to mobile** (RAW when available, or JPEG). Import with Shortcuts, edit in Lightroom or Apple Photos, and share finished exports back with **Send to Kira**.
   - **Desktop:** Open the shoot folder, save edits alongside the originals, and click **Rescan folder** — or drag and drop exports onto the shoot page.
4. **Back up to Drive** — On **Cloud**, **Back up to Drive** builds or updates per-shoot ZIPs (optional ZIPs on an SD card too).
5. **Sync Finals to Google Photos** — On **Cloud**, **Sync Finals** puts eligible Finals in **★ All Finals** and private **Finals · Shoot** albums.
6. **Before erasing a card** — On **Import**, **Is it safe to wipe?** checks every file on the card against the library and Drive backups. Videos and photos without a Final may still have only one local copy; formatting also erases backup ZIPs on the card.

---

## Check Everything at Once

Plug in what you have, then click **Check everything** on **Library** or **Sync**. Checking changes nothing. **Sync now** runs the steps you leave ticked and checks again.

| Place | What Kira checks | What **Sync now** can do | What it leaves to you |
| --- | --- | --- | --- |
| **Library folder** | Files an editor saved, changed, or that disappeared; Review | File the changes (like **Rescan folder**) | Review; restoring missing files from Drive is offered but not ticked |
| **Cards & backup drives** | New photos on a memory card; `Kira Backups` ZIPs on any connected drive | Import into a shoot you can rename first; update the ZIPs | Erasing the card (use **Is it safe to wipe?**) |
| **Mobile** | Photos marked **To edit** that never went there, photos waiting to be fetched, edits not back yet | Queue the **To edit** photos | Tapping import or **Update Photos** on the device |
| **Google Drive** | Whether every shoot ZIP is still there and current | Back up changed shoots | Signing in |
| **Google Photos** | Finals not uploaded, albums out of date, phone photos without a copy, new items not in Kira *(all but the first need Photos web)* | Upload Finals and update albums | Choosing what to import, cleaning up, signing in |

Edits found in shoot folders are filed first, so the same run backs them up and uploads them. Kira remembers steps you untick. If one place cannot be reached, the others are still checked. Kira cannot look inside the paired device — only what it sent and what came back.

---

<details id="mobile-editing">
<summary><strong>Mobile editing</strong></summary>

On the **Mobile** page, click **Turn on mobile access**, then pair once by scanning the QR code or entering the 6-digit code. Pairing uses Apple Shortcuts, so this is an iPhone or iPad. If Windows asks about Python, that is Kira: choose **Allow** (both network kinds if it lists two). **Send to mobile** skips photos already sent unless you confirm a resend.

On the **Mobile** page in Safari, get **Kira Installer** once (Downloads → **Add Shortcut**), then tap the shortcuts you need. The installer replaces older copies.

| Shortcut | When | What it does |
| --- | --- | --- |
| **Kira Installer** | Adding and updating the others | Puts the shortcut you tapped in place of every older copy. |
| **Kira Import** | Starting in **Lightroom** | Imports queued originals (including RAWs) into Lightroom and saves `Kira-Return.txt`. |
| **Kira Photos** | Starting in **Apple Photos** | Saves queued camera JPEGs into Apple Photos (RAW-only items stay queued for Lightroom). |
| **Send to Kira** | Sending finished edits back | Uploads exports from Lightroom or Apple Photos into the right shoot. Check **Recently received**. |
| **Kira + Photos** | Kira **and** Apple Photos | Uploads new Lightroom exports to Kira, then saves a copy to Apple Photos. |
| **Kira Cleanup** | Replacing Photos originals | Matches pending camera JPEGs in Apple Photos, downloads missing Finals, previews originals, and moves confirmed originals to Recently Deleted. |

**Start in Lightroom:** Pick **Start in → Lightroom** and run **Kira Import**. Share to **Send to Kira**, or **Kira + Photos** to also save to Photos. For full size into Photos: **Export as → JPG → Largest Available Dimensions → Save Image**, then **Share → Send to Kira**.

**Start in Apple Photos:** Pick **Start in → Apple Photos** and run **Kira Photos**. Edit, then **Done → Share → Send to Kira** — or hand off via **Done → Share → Lightroom**.

If the PC's Wi-Fi IP changes, run an import again or tap **Connect for uploads** to refresh `Kira-Return.txt`.

<details>
<summary>How <strong>Kira Cleanup</strong> (Update Photos) works</summary>

1. Install **Kira Cleanup** from the Mobile page (choose **Replace** if updating) and tap **Update Photos** once (`Kira-Cleanup.txt`).
2. Each run scans up to **200 pending camera JPEGs** saved via **Kira Photos** in the last 60 days that now have a newer JPEG marked **Final**.
3. **Edit transfer:** **Exact file** (required when the device's Google Photos auto-backup is on) or **Fast full-res** (re-encodes large JPEGs, keeps resolution/EXIF/ICC).
4. Favorites, hidden photos, known Live Photos, and ambiguous matches are skipped.
5. The shortcut previews **only the originals** before moving them to **Recently Deleted**.
6. **Retry skipped** retries skipped or cancelled items.

</details>

</details>

---

<details>
<summary><strong>Import from Google Photos</strong></summary>

Google's API cannot read your existing library, so this uses the Photos website (**More with Google Photos** on **Cloud**, then **Sign in to Photos web**). That path can break if Google changes the site. Then **Import → Google Photos → Scan Google Photos**.

- Group **By month** or **Every item**; filter by type and by **Not in library**, **Same shot, other file**, **In library**, or **Skipped**.
- Tick thumbnails, Shift-click ranges, or **Select all**. Selections persist across months.
- **Skip clutter:** screenshots and receipts leave the default view even after rescans; restore them from the **Skipped** filter.
- Click a video thumbnail to stream it. Live Photos download still + motion clip together.
- **Review import**, pick a shoot, **Download to Kira**. Failed or stopped items stay selected.
- Optional: **Add filed items to the shoot's Google Photos album and archive them**. Uncertain matches, Review items, and shared/ambiguous album names are skipped.

</details>

---

## Google Drive & Google Photos

Both live on the **Cloud** page and run independently.

**Drive** writes one ZIP per shoot at `Kira Library/<year>/<shoot>.zip`: `Finals/` (pinned Final or newest still edit) and `Unedited/` (its original RAW and JPEG, or whichever exists). Rejects, videos, earlier edits, and photos without a Final stay out. **Smart updates** change only ZIPs that differ, then verify Drive's checksum. **Rescan folder** then **Restore missing files** recovers from those ZIPs. Optional **Save backup ZIPs to an SD card** writes to `Kira Backups` (or `Kira Backups - All JPEGs`) without RAWs, leaves 25% free for the camera, and does not count as proof a card is safe to wipe.

**Google Photos:** Without **More with Google Photos**, Kira only **Upload Finals** to the timeline. Turn it on and **Sign in to Photos web** for albums, exact-copy checks, and clean-up.

- **Sync Finals** adds each eligible Final to **★ All Finals** and a private **Finals · Shoot** album. Reuses exact copies already in Photos; removes superseded or rejected entries from those albums. Other albums and the timeline are left alone.
- **Check for exact copies** matches local files against Photos by hash.
- **Clean up** leaves the Final as the only version in your timeline. **Find copies** lists the rest and where each goes; **Tidy up** checks again and moves them. Favorites, and photos whose Final isn't visible in Google Photos, are skipped.
  - **Trash:** older edits that Kira uploaded from this PC. You can restore them in Google Photos for 30 days.
  - **Archive:** originals, recompressed copies, and anything a mobile device saved or backed up. Google also deletes a trashed photo from the phone it came from, so Kira never trashes these.
  - **Rejects album:** photos you rejected, archived as well.
- **Let mobile devices upload their own edits:** Save finished exports to Apple Photos with Google Photos backup on. Kira skips uploading those edits and adds them to Finals albums once exact matches appear. **Update Photos** then transfers exact JPEGs and holds unpinned exports ≤ 2048 px when the original is larger (pin a smaller crop to use it).
- **Hide smaller copies of mobile edits:** While Kira is running and signed in to Photos web, every 10 minutes it Archives an earlier ≤ 2048 px Kira upload once the larger Final from **Update Photos** is in Google Photos.

<details>
<summary>Google setup</summary>

On **Cloud**, click **Connect Google Drive** and/or **Connect Google Photos** and sign in to your own Google account. The sign-in is encrypted and stays on your PC. If Google says it hasn't verified Kira, choose **Advanced → Go to Kira**.

For import, albums, and clean-up, also turn on **More with Google Photos** and **Sign in to Photos web** (Chrome or Edge).

**Running from source** needs an OAuth client of your own. The Windows app can use one instead of Kira's too:

1. Create a **Desktop app** OAuth client in the [Google Cloud Console](https://console.cloud.google.com/) with the **Google Drive API** and **Photos Library API** enabled.
2. Save it as `google-oauth-client.json` in `kira-data` (from source) or `%LOCALAPPDATA%\Kira\data` (Windows app).

Kira only sees Drive backups made through the same Google project, so switching later starts a new backup.

</details>

---

<details>
<summary><strong>Local drives &amp; folder migration</strong></summary>

On **Local drives**, browse a card or folder outside the library. **Check files** shows what is already in the library or duplicated on the drive. On cards, **Make shortcuts to duplicates** writes links into `_trash` (with `DUPLICATES.txt`). On the library drive, **Move library copies to trash** moves already-imported outside copies into library trash.

To convert existing folders into `<year>/<shoot>/` shoots, stop Kira and run:

```powershell
python scripts/migrate_old_folders.py          # dry run
python scripts/migrate_old_folders.py --apply  # move and classify
```

</details>

<details>
<summary><strong>Keyboard shortcuts</strong></summary>

| Context | Keys |
| --- | --- |
| **Photo viewer** | `←` `→` Next / previous · `Q` Quick edit · `E` Toggle **To edit** · `X` Reject · `U` Restore · `F` Toggle **Final** |
| **Compare** | `C` Compare selected · `←` `→` Focus or step pane · `1` / `2` Switch 2-up pane · `Z` Zoom · `+` / `-` Step zoom · `0` Fit · `S` Sync zoom · `Q` `E` `X` `U` `F` as in the viewer |
| **Quick edit** | `←` `→` Next / previous · `\` Hold original · `P` Preview crop · `[` `]` Rotate 90° · `E` To edit · `X` Reject · Double-click a slider label to reset |

</details>

<details>
<summary><strong>Privacy &amp; network</strong></summary>

Originals and edits live in plain folders on your drive. Desktop-only endpoints reject non-loopback clients. A new Kira answers only your PC; **Turn on mobile access** opens it to the LAN, **Turn off mobile access** closes it. Pairing is a one-time QR/6-digit code plus a device token; Shortcuts get narrower tokens. Traffic is plain HTTP — use a trusted home network or private hotspot. Kira keeps the PC awake during transfers; closing a laptop lid still stops them.

`Kira-Return.txt` grants upload access and `Kira-Cleanup.txt` grants retrieval of eligible edits; both live in iCloud Shortcuts.

</details>

See [`ARCHITECTURE.md`](ARCHITECTURE.md) for the code map, tests, and internals.

---

## License

Kira is free for personal, noncommercial use, including modifying it and running it yourself. Business use needs a separate license: [open an issue](https://github.com/QMjnh/kira/issues) to get one.

Kira is source-available under the [Business Source License 1.1](LICENSE). Each release becomes open source (GPL-2.0-or-later) four years after it ships.
