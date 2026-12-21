# Kira

<p align="center">
  <img src="assets/kira-banner.svg" alt="Kira — Every photo. Every version. One library." width="100%">
</p>
Editing photos should not feel like moving house.

Right now, the workflow often looks like this:

```text
SD card → desktop → external drive → Google Drive → iPad → Lightroom
      → Google Drive → desktop → another folder → who knows
```

Every arrow makes another copy. Soon there are originals, selects, exports, "final" exports, and `final-final-2` exports spread across several devices, and nobody is quite sure which version is the real one — or whether it is safe to delete anything.

Kira replaces that with **one library** and lets files arrive by any route:

```text
camera card ──┐                                        ┌─ Google Drive: shoot ZIPs with Finals and matching JPEGs
phone (sync) ─┼─> Kira library (one folder per shoot) ─┤
iPad edits ───┘     originals + edits side by side     └─ Google Photos: phone photos + your Finals
```

You never tell Kira what a file is. It works out whether each file is new, already known, another original (RAW + JPEG), an edit, or a lower-quality copy, and files it next to the photo it belongs to. Anything it isn't sure about waits in **Review**; nothing is thrown away.

## What a shoot folder looks like

```text
G:\Kira Library\2026\2026-07 NYC\
  DSC01234.ARW            original (read-only)
  DSC01234.JPG            original (read-only)
  DSC01234_edit1.jpg      first edit that came back
  DSC01234_edit2.jpg      second edit
  DSC01234.ARW.xmp        sidecar, exact name kept
  _rejects\               culled photos, never deleted
  _copies\                recompressed duplicates (WhatsApp, Instagram, ...)
  _kira.json              which version is the Final, readable without Kira
```

Versions are never overwritten or renamed. One version per photo is the **Final**: the newest edit unless you pin another.

You can select all your Lightroom edits and send them again. Kira skips repeat uploads of the same edit, even if the filename or export metadata changed. It compares the full image and color profile within each photo. A crop, a color change or a different resolution still gets its own version. Existing identical edits appear once in the shoot and in **Recently received from iPad**. Kira keeps those files on disk and shows the Final when it belongs to the group.

## A shoot, end to end

1. **Import.** Plug in the card, open **Import** and choose **Folder or card**, pick the card folder and name the shoot. Kira copies only new files and verifies every byte. For photos and videos already in Google Photos, choose **Google Photos** under **Import**.
2. **Cull.** Select misses and click **Reject**.
3. **Send to iPad.** Select keepers and click **Send to iPad**. On the paired iPad, open Kira’s **iPad** page and choose **Start in**. Kira remembers this choice. Add the import shortcut for that editor and **Send to Kira** once from Safari’s Downloads list. Pick a batch size, start the import and confirm your PC. Shortcuts remembers the upload address in `Kira-Return.txt`. If the PC changes address, import again or tap **Connect for uploads**.
   - **Lightroom** is the default for new devices. **Kira Import** puts the queued originals, including RAWs, straight into Lightroom. To keep one item in Apple Photos, select the finished images in Lightroom and use **Share → Save copy to device** once. For full size, use **Export as → JPG → Largest Available Dimensions → Save Image** instead. Include capture metadata. Continue editing in Photos if you like. This handoff works without the PC.
   - **Apple Photos** uses **Kira Photos** to save the camera JPEG for a paired RAW and JPEG. RAW-only files stay queued. To continue in Lightroom, tap **Done → Share → Lightroom** and check that the Photos changes are visible. Lightroom exports create a new item when saved to Photos.
4. **Send the final once.** In Apple Photos, tap **Done → Share → Send to Kira**. If you finish in Lightroom, choose **Share → Export as → JPG → Largest Available Dimensions**, include capture metadata and select **Send to Kira**. Check **Recently received from iPad**. Keep the Lightroom photo if you need its editable adjustments.
   - **Send to both at once.** The optional **Kira + Photos** shortcut uploads new exports to Kira and saves a separate Photos item, including for files sent to Review. It skips repeats detected by Kira.
   - **Existing Photos originals with edits already in Kira.** Install the updated **Kira Cleanup** and choose **Replace** if prompted. Tap **Update Photos** on Kira’s iPad page once to connect. After that you can also launch it from Shortcuts. Each run checks up to five camera JPEGs saved through Kira Photos in the last 60 days with a newer iPad JPEG marked Final. It looks up the filename in Photos, checks the original bytes, verifies both PC files and downloads missing edits. Favorites, hidden photos, known Live Photos and ambiguous matches are skipped.
   - **Before removal**, the shortcut verifies both Photos items and previews only the originals. Confirm only if you are happy with the edits, which can be lower resolution. Removal affects synced iCloud Photos devices. Both files stay in Kira. Lightroom is unchanged. The iPad page counts verified pairs even if you cancel removal. Renaming or re-encoding may prevent verification. After the queue finishes, use **Recheck previous batch results** to retry. A reported save prevents a second download into Photos on retry.
   - **Desktop editors.** Edits saved into a shoot folder are picked up with **Rescan folder**. Files dropped onto a shoot are sorted the same way.
5. **Back up and share.** On **Cloud**, use **Back up to Drive** for shoot ZIPs. **Sync Finals** separately publishes and organizes eligible Finals in Google Photos.
6. **Check before erasing the card.** Use **Is it safe to wipe?** to check individual source files. RAW files, videos and shots without Finals may have only one copy. Formatting also erases any backup ZIPs on the card.

## Import from Google Photos

On the desktop, open **Import**. The source defaults to **Google Photos**. Scan if the grid is empty. Open a month or **Every item**, then use **Not in library** for new shots or **Same shot, other file** for alternate versions. Tick the top-left boxes, Shift-click a range, or use **Select all** for every eligible photo and video in the filtered view, including those below **Show more**. Selections carry across months until you clear them or reload.

For items that will never belong in a shoot, such as screenshots and receipts, select them and press **Skip**, or use **Skip** in an item's preview. Skipped items leave the default view and the missing count, and stay skipped after a rescan. The **Skipped** filter lists them; open one and choose **Don't skip** to bring it back.

Use **Videos only** to find clips or **Photos & videos** to select both together. Click a video thumbnail and press Play to stream it before importing. Playback depends on your browser’s codec support. You can still download videos that the browser cannot play. Google may convert Storage saver videos, so the final file size can differ from the estimate. Live Photos keep their still and motion clip together.

Select **Review import** to check the combined list and choose a new or existing shoot. The download starts when you press **Download to Kira**. Kira downloads up to ten files at once. It skips identical files and may file edits with their originals. Failed or stopped downloads stay selected for retry while the page stays open.

By default, importing leaves Google Photos unchanged. To file imported items in a private Google Photos album named after the shoot and hide them from the main timeline, check the album and Archive option. This needs a Photos web sign-in. Items waiting in Review, uncertain matches and shared or ambiguous album names are skipped.

## Google Drive and Google Photos

- **Back up to Drive** saves one ZIP per eligible shoot under `Kira Library/<year>/<shoot>.zip`. **Finals** holds the pinned still or newest edit. **Unedited** holds its matching original JPEG if available. An original pinned as the Final appears once. A RAW-only shot with a JPEG edit contributes just the edit. Photos without a usable Final, rejects, RAW files, videos (including Live Photo clips), earlier edits, sidecars and projects stay out.
- The next backup updates changed ZIPs in place. A previous Final can disappear from the ZIP when you change your selection. Kira leaves existing individual Drive backups and ZIPs for shoots with no eligible files alone. **Rescan folder**, then **Restore missing files** recovers tracked files from verified ZIPs or earlier individual backups. You can also unzip an archive manually.
- **Save backup ZIPs to an SD card** is optional. Choose the card root and click **Save ZIPs to card**. Kira writes under `Kira Backups`. Selecting **Include JPEGs without Finals too** uses a separate `Kira Backups - All JPEGs` folder. Both modes exclude rejected shots and reserve 25% of the card for the camera. Kira never counts a ZIP on the card as proof that the card can be erased.
- **Sync Finals** adds your pinned version or latest edit to **★ All Finals** and a private **Finals · Shoot** album. Kira skips rejects, RAW files, videos and phone originals. Sync works with zero new uploads and reuses exact copies already in Photos. If you change a Final or reject a photo, sync again to remove its old entry from the managed albums. Ordinary albums and the main timeline stay unchanged for existing photos.
- **Let the iPad handle Google Photos backup for iPad edits** gives your current library one uploader for edits received from the iPad. With this on, save the finished export once to Apple Photos with Google Photos backup enabled. **Send to Kira** alone saves to the PC. **Sync Finals** and **Upload only** skip uploading all iPad edits, including pinned ones. Sync lists unconfirmed edits and uses exact matches for private albums. If an edit is still waiting after backup finishes, check that the same file is in Google Photos. Desktop uploads and Drive ZIPs work as before.
- In this mode **Update Photos** transfers exact JPEGs. For originals larger than 2048 pixels on the long edge, it waits for an export over 2048 pixels or a pinned Final. To use a smaller crop, pin that version in the shoot. Exports you save yourself to Apple Photos can still be backed up separately.
- **Sign in to Photos web** with the same Google account to organize albums. Without that session, **Upload only** publishes new files. Sign in and sync again to file them. If a managed album is shared, renamed or ambiguous, Kira skips it and reports the problem.
- **Check for exact copies** compares phone photos, edits and Google Photos imports with Google Photos. These matches do not change what goes into a backup ZIP.
- **Clean up** lists matched originals with a Final, older edits, copies and rejected stills. Review and select the items to hide, then confirm **Hide** to archive them. Sync never archives or deletes library items.
- **Automatically archive smaller iPad edits** is an optional setting in **Cloud** for the current library and Photos web account. While Kira is running and signed in, it checks every ten minutes for a larger matching Final saved through **Update Photos**. Once both versions are visible in Google Photos, it archives the earlier Kira upload if its long edge is at most 2048 pixels. Originals, favorites and different edits stay put. The archived file still uses storage and can appear in albums. Use **Sync Finals** to refresh private albums.

Setup: create a Desktop-app OAuth client in the [Google Cloud Console](https://console.cloud.google.com/) with the Drive, Photos Library and Photos Picker APIs enabled, and save its JSON as `google-oauth-client.json` beside `server.py`. Scanning, grid downloads, checking, clean-up and optional album filing also need **Sign in to Photos web**, which uses Google Photos' unofficial web interface; if that ever breaks, uploads and backup keep working.

## Start Kira

1. Install [Python 3](https://www.python.org/downloads/windows/) if needed (select **Add Python to PATH**), and Pillow with `pip install pillow`.
2. Download Kira from [GitHub](https://github.com/QMjnh/kira) (**Code → Download ZIP**), extract it somewhere convenient, and open that folder.
3. Right-click inside the folder, choose **Open in Terminal**, and run:

```powershell
.\start-kira.ps1
```

To keep Kira's working data (catalog cache, thumbnails, settings) somewhere else:

```powershell
.\start-kira.ps1 -DataDir "E:\Kira"
```

On first start Kira asks where the photo library should live, for example `G:\Kira Library`. The iPad page shows a QR code and a six-digit code for pairing the iPad.

If PowerShell says scripts are disabled, run this once in the same window, then start Kira again:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
```

## Keeping your photos private

Pairing is required. Traffic between the desktop and iPad is unencrypted, so use Kira on a trusted home network or a private hotspot. Keep the desktop awake until transfers finish. Keep the Shortcuts files private. `Kira-Return.txt` allows uploads and `Kira-Cleanup.txt` allows retrieval of eligible edits. These files may sync through iCloud Drive.

---

For installation details, folder layouts, how matching works, API behavior guarantees, and the code layout, see [ARCHITECTURE.md](ARCHITECTURE.md).
