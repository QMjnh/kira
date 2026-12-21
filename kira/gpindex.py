"""What Google Photos holds that the library does not, found without downloading anything.

A scan reads the Google Photos library's metadata through the web client: each item's key,
dedup key, capture time, size and file name. Each item is then matched to the library:

* ``library``: the library holds the same bytes. Kira already linked the item while checking,
  or a library file of the same byte size hashes to it (Google confirms hashes it can't be
  told from the dedup key alone).
* ``similar``: the library has the same capture under the same name within two seconds, but
  other bytes: a picker download Google stripped of location, a JPEG made from a HEIC, an edit.
* ``missing``: nothing in the library corresponds.

Items the user skips (screenshots, receipts, anything that will never belong in a shoot) show
as ``skipped`` instead of ``missing`` or ``similar``, and the mark survives rescans.

Only library files whose size equals some Google item's size are ever read, so a scan
costs a few hashes rather than a pass over the whole library. Thumbnails are Google's own
small previews, fetched with the signed-in session only when the page shows them and cached in
Kira's working folder. Only an explicit selection downloads originals.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from http import HTTPStatus
from pathlib import Path

from .errors import KiraError
from .google_photos_web import GooglePhotosWebError, GooglePhotosWebService
from .gphotos import PhotosSync
from .library import Library, _capture_seconds
from .media import MEDIA_EXTENSIONS, PHOTO_EXTENSIONS, VIDEO_EXTENSIONS, match_key, safe_filename, utc_now
from .metadata import read_metadata
from .tasks import Task, ordered_parallel

PHOTO_DOWNLOAD_WORKERS = 16
SAME_SHOT_SECONDS = 2
STATUSES = ("library", "similar", "missing")
VIEW_STATUSES = (*STATUSES, "skipped")
LINKABLE_ROLES = {"original", "edit", "copy", "live"}


def dedup_key_of(google_hash: str) -> str:
    """Google's dedup key for a file whose standard base64 SHA-1 is ``google_hash``."""
    return base64.urlsafe_b64encode(base64.b64decode(google_hash)).decode("ascii").rstrip("=")


def _subsec_ms(value: object) -> int | None:
    """Convert an EXIF sub-second string (e.g. '874' or '5') into non-zero milliseconds."""
    text = str(value or "").strip()
    if not text.isdigit():
        return None
    ms = int(text.ljust(3, "0")[:3])
    return ms if ms else None


class GooglePhotosIndex:
    def __init__(self, library: Library, photos: PhotosSync) -> None:
        self.library = library
        self.photos = photos
        self.web = photos.web
        self.state = library.state
        self.thumbnails_root = library.data_root / "gphotos-thumbnails"
        self.thumbnail_slots = threading.Semaphore(6)
        self._repair_cached_times()

    def _repair_cached_times(self) -> None:
        """Recover the original millisecond offset from legacy wall times, without a network scan."""
        rows = self.state.execute(
            """SELECT media_key, file_name, status, match, taken_ms, video,
                      CAST(strftime('%s', replace(substr(local_time,1,10), ':', '-') || substr(local_time,11))
                           AS INTEGER) - taken_ms / 1000 AS delta
               FROM gp_items WHERE abs(delta) > 86400 AND abs(delta) <= 50400000 AND delta % 60000 = 0"""
        )
        if not rows:
            return
        by_name = self._by_name()
        by_time_subsec = self._by_time_subsec()
        updates = []
        for row in rows:
            # The old code added offset milliseconds as seconds and dropped sub-seconds.
            local_time = GooglePhotosWebService._remote_capture_time(row["taken_ms"], row["delta"])
            if not local_time:
                continue
            status, match = row["status"], row["match"]
            if status in ("missing", "similar"):
                where = self._same_shot(
                    by_name,
                    row["file_name"],
                    local_time,
                    by_time_subsec=by_time_subsec,
                    taken_ms=row["taken_ms"],
                    video=bool(row["video"]),
                )
                status, match = ("similar", json.dumps(where)) if where else ("missing", None)
            updates.append((local_time, status, match, row["media_key"]))
        self.state.executemany("UPDATE gp_items SET local_time=?, status=?, match=? WHERE media_key=?", updates)

    # -- Scan ---------------------------------------------------------------------------

    def scan(self, task=None) -> dict:
        cancelled = task.cancelled if task else None
        say = (lambda done, total, text: task.progress(done, total, text)) if task else (lambda *_: None)

        say(0, 0, "Reading the Google Photos library")
        with ThreadPoolExecutor(max_workers=1) as pool:
            timeline = pool.submit(self.web.library_items, lambda count: say(0, 0, f"Read {count} items"), cancelled)
            cached = {
                row["media_key"]: dict(row)
                for row in self.state.execute(
                    "SELECT media_key, dedup_key, file_name, size, original_quality FROM gp_items WHERE file_name <> '' AND size > 0"
                )
            }
            items = timeline.result()
        if cancelled and cancelled.is_set():
            return {"cancelled": True}
        unnamed = []
        for item in items:
            previous = cached.get(item["media_key"])
            if previous and previous["dedup_key"] == item["dedup_key"]:
                item.update(previous)
            else:
                unnamed.append(item["media_key"])
        if unnamed:
            details = self.web.media_details(
                unnamed, lambda done, total: say(done, total, "Reading file names and sizes"), cancelled
            )
            for item in items:
                item.update(details.get(item["media_key"], {}))
        if cancelled and cancelled.is_set():
            return {"cancelled": True}

        counts = self._match(items, task)
        if cancelled and cancelled.is_set():
            return {"cancelled": True}
        self._store(items)
        counts["skipped"] = 0
        skipped = self._skipped()
        for item in items:
            if item["status"] != "library" and item["media_key"] in skipped:
                counts[item["status"]] -= 1
                counts["skipped"] += 1
        return {"items": len(items), **counts}

    def _store(self, items: list[dict]) -> None:
        """Publish a complete snapshot and its scan time together, after all network work succeeds."""
        now = utc_now()
        rows = [
            (
                item["media_key"],
                item["dedup_key"],
                item["taken_ms"],
                item["local_time"],
                item["thumbnail_url"],
                item["width"],
                item["height"],
                item["video"],
                item["archived"],
                item["owned"],
                item.get("file_name"),
                item.get("size"),
                item.get("original_quality"),
                item["status"],
                item["match"],
                now,
            )
            for item in items
        ]
        with self.state.lock, self.state.connection as db:
            db.execute("DELETE FROM gp_items")
            db.executemany(
                """INSERT INTO gp_items (media_key, dedup_key, taken_ms, local_time, thumbnail_url, width, height,
                                        video, archived, owned, file_name, size, original_quality, status, match, seen_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                rows,
            )
            db.execute("INSERT OR REPLACE INTO kv VALUES ('gp_index_scanned_at', ?)", (now,))

    # -- Matching -----------------------------------------------------------------------

    def _where(self, shoot: dict, photo: dict, record: dict, how: str) -> dict:
        return {
            "shoot_id": shoot["id"],
            "shoot_name": shoot["name"],
            "photo_id": photo["id"],
            "file": record["name"],
            "how": how,
        }

    def _by_name(self) -> dict[str, list[tuple]]:
        by_name: dict[str, list[tuple]] = {}
        with self.library.lock:
            for shoot, photo, record in self.library.all_files():
                if record["role"] in LINKABLE_ROLES:
                    for name in {record["name"], record.get("original_name") or record["name"]}:
                        by_name.setdefault(match_key(name), []).append((shoot, photo, record))
        return by_name

    def _by_time_subsec(self) -> dict[tuple[str, int], list[tuple]]:
        by_time_subsec: dict[tuple[str, int], list[tuple]] = {}
        with self.library.lock:
            for shoot in self.library.shoots.values():
                for photo in shoot["photos"].values():
                    if photo.get("kind", "photo") != "photo":
                        continue
                    capture = photo.get("capture") or {}
                    captured = capture.get("time") or ""
                    ms = _subsec_ms(capture.get("subsec"))
                    if not captured or ms is None:
                        continue
                    records = [
                        record
                        for record in photo["files"]
                        if not record.get("missing") and record["role"] in LINKABLE_ROLES
                    ]
                    if not records:
                        continue
                    final = self.library.effective_final(photo)
                    chosen = next((r for r in records if r["name"] == final), None) or next(
                        (r for r in records if r["role"] == "original"), records[0]
                    )
                    by_time_subsec.setdefault((captured, ms), []).append((shoot, photo, chosen))
        return by_time_subsec

    def _same_shot(
        self,
        by_name: dict,
        name: str | None,
        local_time: str | None,
        *,
        by_time_subsec: dict | None = None,
        taken_ms: int | None = None,
        video: bool = False,
    ) -> dict | None:
        if not local_time:
            return None
        if name:
            key = match_key(name)
            # An _Original suffix is a same-shot hint only, never proof of identical bytes.
            # Prefer the actual stem, then the closest capture and matching file type.
            for stem in dict.fromkeys((key, key.removesuffix("_original"))):
                if not stem or stem not in by_name:
                    continue
                taken = _capture_seconds(local_time)
                if taken is None:
                    return None
                matches = {}
                for shoot, photo, record in by_name[stem]:
                    captured = _capture_seconds(photo["capture"].get("time") or "")
                    if captured is None or abs(taken - captured) > SAME_SHOT_SECONDS:
                        continue
                    rank = (abs(taken - captured), Path(name).suffix.lower() != Path(record["name"]).suffix.lower())
                    matches.setdefault(rank, {})[(shoot["id"], photo["id"])] = (shoot, photo, record)
                if matches:
                    best = matches[min(matches)]
                    return self._where(*next(iter(best.values())), "same_shot") if len(best) == 1 else None
        if not video and by_time_subsec and taken_ms is not None:
            ms = int(taken_ms) % 1000
            if ms:
                candidates = by_time_subsec.get((local_time, ms))
                if candidates and len(candidates) == 1:
                    return self._where(*candidates[0], "same_shot")
        return None

    def _match(self, items: list[dict], task=None) -> dict:
        """Match every scanned item against the library as it is now. Reads only same-size files."""
        by_sha: dict[str, tuple] = {}
        by_size: dict[int, list[tuple]] = {}
        with self.library.lock:
            for shoot, photo, record in self.library.all_files():
                if record["role"] not in LINKABLE_ROLES:
                    continue
                entry = (shoot, photo, record)
                by_sha.setdefault(record["sha256"], entry)
                by_size.setdefault(int(record.get("size") or 0), []).append(entry)

        found: dict[str, dict] = {}

        # 1. Items Kira already linked to a library file while checking what Google Photos holds.
        dedup = {item["media_key"]: item["dedup_key"] for item in items}
        for row in self.state.execute("SELECT sha256, media_key, dedup_key FROM gphotos WHERE state='present'"):
            if row["media_key"] in dedup and row["dedup_key"] == dedup[row["media_key"]] and row["sha256"] in by_sha:
                found[row["media_key"]] = self._where(*by_sha[row["sha256"]], "exact")

        # Google can keep the pre-compression hash for a Storage saver item.
        # A local download receipt links its actual bytes without claiming a verified cloud backup.
        for row in self.state.execute("SELECT * FROM gp_downloads"):
            if dedup.get(row["media_key"]) == row["dedup_key"] and row["sha256"] in by_sha:
                found[row["media_key"]] = self._where(*by_sha[row["sha256"]], "download")

        # 2. Exact bytes: hash only library files whose size equals an unmatched item's size.
        open_items = [item for item in items if item["media_key"] not in found and item.get("size")]
        by_remote_size = {}
        for item in open_items:
            by_remote_size.setdefault(item["size"], []).append(item)
        candidates = [entry for size in by_remote_size for entry in by_size.get(size, [])]
        unconfirmed: dict[str, list[tuple]] = {}

        def compare(entry):
            shoot, photo, record = entry
            return self.photos._google_hash(self.library.file_path(shoot, photo, record), record["sha256"])

        cancelled = task.cancelled if task else None
        for index, (entry, google_hash, error) in enumerate(
            ordered_parallel(candidates, compare, workers=4, cancelled=cancelled), start=1
        ):
            if error:
                if isinstance(error, OSError):
                    continue
                raise error
            record = entry[2]
            if task:
                task.progress(index, len(candidates), f"Comparing {record['name']}")
            dedup_key = dedup_key_of(google_hash)
            for item in by_remote_size[int(record["size"])]:
                if item["media_key"] in found:
                    continue
                if dedup_key == item["dedup_key"]:
                    found[item["media_key"]] = self._where(*entry, "exact")
                else:
                    unconfirmed.setdefault(google_hash, []).append((item, entry))
        # The dedup key may not be a plain SHA-1 for every item; let Google say which hashes it holds.
        if task and task.cancelled.is_set():
            return {}
        if unconfirmed:
            for google_hash, hit in self.web.lookup_hashes(list(unconfirmed)).items():
                for item, entry in unconfirmed[google_hash]:
                    if hit["media_key"] == item["media_key"] and item["media_key"] not in found:
                        found[item["media_key"]] = self._where(*entry, "exact")

        # 3. Same capture under the same name (or unique capture time + sub-second), other bytes.
        by_name = self._by_name()
        by_time_subsec = self._by_time_subsec()
        counts = dict.fromkeys(STATUSES, 0)
        for item in items:
            key = item["media_key"]
            where = found.get(key) or self._same_shot(
                by_name,
                item.get("file_name"),
                item.get("local_time"),
                by_time_subsec=by_time_subsec,
                taken_ms=item.get("taken_ms"),
                video=bool(item.get("video")),
            )
            status = "library" if key in found else "similar" if where else "missing"
            counts[status] += 1
            item["status"] = status
            item["match"] = json.dumps(where) if where else None
        return counts

    # -- Skipped items ------------------------------------------------------------------

    def _skipped(self) -> set[str]:
        return {row["media_key"] for row in self.state.execute("SELECT media_key FROM gp_skipped")}

    def skip(self, keys: list[str], skipped: bool) -> dict:
        """Set scanned items aside as never meant for the library, or bring them back."""
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k for k in keys):
            raise KiraError(HTTPStatus.BAD_REQUEST, "Select items to skip")
        keys = list(dict.fromkeys(keys))
        if skipped:
            known = set()
            for start in range(0, len(keys), 500):
                batch = keys[start : start + 500]
                marks = ",".join("?" for _ in batch)
                known.update(
                    row["media_key"]
                    for row in self.state.execute(
                        f"SELECT media_key FROM gp_items WHERE status <> 'library' AND media_key IN ({marks})",
                        tuple(batch),
                    )
                )
            now = utc_now()
            self.state.executemany(
                "INSERT OR IGNORE INTO gp_skipped VALUES (?,?)", [(key, now) for key in keys if key in known]
            )
            return {"changed": len(known)}
        self.state.executemany("DELETE FROM gp_skipped WHERE media_key=?", [(key,) for key in keys])
        return {"changed": len(keys)}

    # -- Selected downloads -------------------------------------------------------------

    def _pending_reviews(self) -> set[str]:
        # An ambiguous download already has a file in Review. Don't queue another copy.
        return {
            row["media_key"]
            for row in self.state.execute(
                """SELECT d.media_key FROM gp_downloads d JOIN gp_items i USING(media_key, dedup_key)
               JOIN review r ON json_extract(r.payload, '$.sha256') = d.sha256 WHERE r.status='open'"""
            )
        }

    @staticmethod
    def _selectable(row: dict) -> bool:
        return bool(
            row["status"] not in ("library", "skipped")
            and not row.get("pending_review")
            and (row["size"] or 0) > 0
            and row["dedup_key"]
            and Path(row["file_name"] or "").suffix.casefold()
            in (VIDEO_EXTENSIONS if row["video"] else PHOTO_EXTENSIONS)
        )

    def selection(self, keys: list[str]) -> list[dict]:
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) and k for k in keys):
            raise KiraError(HTTPStatus.BAD_REQUEST, "Select photos or videos to download")
        keys = list(dict.fromkeys(keys))
        rows = {}
        for start in range(0, len(keys), 500):
            batch = keys[start : start + 500]
            marks = ",".join("?" for _ in batch)
            for row in self.state.execute(f"SELECT * FROM gp_items WHERE media_key IN ({marks})", tuple(batch)):
                rows[row["media_key"]] = dict(row)
        if len(rows) != len(keys):
            raise KiraError(HTTPStatus.CONFLICT, "Selection changed. Refresh Google Photos and select again.")
        items = [rows[key] for key in keys if rows[key]["status"] != "library"]
        if not items:
            raise KiraError(HTTPStatus.CONFLICT, "These items are already in the library")
        if self._skipped().intersection(row["media_key"] for row in items):
            raise KiraError(HTTPStatus.CONFLICT, "Some items are skipped. Refresh and select again.")
        if self._pending_reviews().intersection(keys):
            raise KiraError(HTTPStatus.CONFLICT, "Some items are already waiting in Review. Refresh and select again.")
        if not all(self._selectable(item) for item in items):
            raise KiraError(HTTPStatus.BAD_REQUEST, "Select supported photos or videos with complete file details")
        root = self.library._require_online()
        if sum(item["size"] for item in items) > shutil.disk_usage(root).free:
            raise KiraError(HTTPStatus.CONFLICT, "Not enough space on the library drive. Select fewer items.")
        if not self.web.status()["connected"]:
            raise KiraError(HTTPStatus.CONFLICT, "Sign in to Photos web before downloading")
        return items

    def _download_sources(self, grid, picked, cancelled, report):
        """Fetch links a page ahead, interleaving picker downloads while links are in flight."""
        picker = iter(picked)
        if grid:
            pages = iter(self.web.original_batches(grid, cancelled))
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="kira-links") as links:
                page = links.submit(next, pages, None)
                while not cancelled.is_set():
                    while not page.done() and (pick := next(picker, None)) is not None:
                        yield pick, None
                    try:
                        batch = page.result()
                    except GooglePhotosWebError as exc:
                        # Drain already scheduled files and finish any remaining picker items.
                        report["error"] = str(exc)
                        break
                    if batch is None:
                        break
                    page = links.submit(next, pages, None)
                    for item, url in batch:
                        if not item.get("motion") and (pick := next(picker, None)) is not None:
                            yield pick, None
                        yield item, url
        for pick in picker:
            yield pick, None

    def import_selected(
        self,
        items: list[dict],
        shoot_id: str,
        name: str,
        year: str,
        task: Task,
        *,
        picked: list[dict] | None = None,
        session_id: str = "",
        organize: bool = False,
    ) -> dict:
        """One ordered import for both sources. Only server-resolved URLs enter the download pool."""
        picked = picked or []
        total = len(items) + len(picked)
        report = {
            "total": total,
            "counts": {},
            "failed": [],
            "completed": [],
            "picked_completed": [],
            "shoot_id": shoot_id,
            "shoots": {},
        }
        cancelled = task.cancelled
        task.progress(0, total, "Getting original files")
        grid_keys, picker_files = [], []
        picker_names = {item["file_name"].casefold() for item in picked}
        independent, overlaps = [], []
        for item in items:
            (overlaps if item["file_name"].casefold() in picker_names else independent).append(item)

        def fetch(source):
            item, url = source
            staged = self.library.staging_path("motion.MOV" if item.get("motion") else safe_filename(item["file_name"]))
            try:
                if "picker_id" in item:
                    if staged.suffix.casefold() not in MEDIA_EXTENSIONS:
                        raise GooglePhotosWebError("Unsupported picker file format")
                    digest, google_hash = self.photos.download_picked(item, staged, cancelled)
                    # Picker IDs and grid keys are unrelated. Only bridge a unique byte match.
                    matches = self.state.execute(
                        "SELECT media_key, dedup_key, archived, local_time FROM gp_items WHERE dedup_key=? AND size=? LIMIT 2",
                        (dedup_key_of(google_hash), staged.stat().st_size),
                    )
                    exact = len(matches) == 1
                    if exact:
                        item.update(matches[0])
                    if not item.get("local_time") and item.get("time_ms") is not None:
                        # Picker supplies an instant, without the camera's timezone. EXIF still takes priority.
                        item["local_time"] = datetime.fromtimestamp(item["time_ms"] / 1000).strftime(
                            "%Y:%m:%d %H:%M:%S"
                        )
                    item["hash"] = google_hash
                else:
                    digest, exact = self.web.download_original(
                        item, url, staged, cancelled, write_lock=self.library._stage_write_lock
                    )
                metadata = read_metadata(staged)
                if item.get("video") and item.get("local_time") and not metadata.get("offset"):
                    # A QuickTime UTC timestamp alone cannot recover the camera's local date.
                    metadata["capture_time"] = item["local_time"]
                return staged, digest, exact, metadata
            except BaseException:
                staged.unlink(missing_ok=True)
                raise

        def discard(fetched):
            fetched[0].unlink(missing_ok=True)

        receipts, matches = [], []
        linked = set()
        selected_keys = {item["media_key"] for item in items}

        def save_batch():
            # Only publish links after the corresponding shoot manifests are on disk.
            self.library.flush()
            with self.state.lock, self.state.connection as db:
                db.executemany("INSERT OR REPLACE INTO gp_downloads VALUES (?,?,?)", receipts)
                db.executemany(
                    "UPDATE gp_items SET status='library', match=? WHERE media_key=? AND dedup_key=?", matches
                )
            receipts.clear()
            matches.clear()

        def file_one(item, fetched, motion):
            nonlocal shoot_id
            staged, digest, exact, metadata = fetched
            if not shoot_id:
                shoot_id = self.library.create_shoot(name, year or None)["id"]
                report["shoot_id"] = shoot_id
            try:
                result, where = self._file_download(item, shoot_id, staged, digest, exact, metadata, motion)
            except (OSError, KiraError) as exc:
                report["failed"].append({"name": item["file_name"], "error": str(exc)})
                return
            key = item.get("media_key")
            if key:
                receipts.append((key, item["dedup_key"], digest))
                if key in selected_keys and key not in linked:
                    report["completed"].append(key)
                    linked.add(key)
                if where:
                    matches.append((json.dumps(where), key, item["dedup_key"]))
            if "picker_id" in item:
                report["picked_completed"].append(item["picker_id"])
            if where:
                report["shoots"][where["shoot_id"]] = where["shoot_name"]
                if organize:
                    if not key:
                        picker_files.append(
                            {"name": item["file_name"], "time_ms": item["time_ms"], "hash": item["hash"]}
                        )
                    else:
                        grid_keys.append(key)
            counts = report["counts"]
            counts[result] = counts.get(result, 0) + 1

        def advance(name: str) -> None:
            done = len(report["completed"]) + len(report["picked_completed"]) + len(report["failed"])
            task.progress(done, total, name)
            if done % 25 == 0:
                save_batch()

        def consume(grid, picks):
            with (
                closing(self._download_sources(grid, picks, cancelled, report)) as stream,
                closing(
                    ordered_parallel(
                        stream, fetch, workers=PHOTO_DOWNLOAD_WORKERS, cancelled=cancelled, discard=discard
                    )
                ) as downloads,
            ):
                for (item, _), fetched, error in downloads:
                    motion = None
                    try:
                        if item.get("live"):
                            # Both transfers use the same bounded pool. They are consecutive in input order.
                            pair = next(downloads, None)
                            if pair is None and cancelled.is_set():
                                return
                            if pair is None:
                                raise GooglePhotosWebError("Missing Live Photo video")
                            (clip, _), motion, clip_error = pair
                            if not clip.get("motion") or clip["media_key"] != item["media_key"]:
                                raise GooglePhotosWebError("Unexpected Live Photo pairing")
                            error = error or clip_error
                            if not error and fetched[0].stat().st_size + motion[0].stat().st_size != item["size"]:
                                error = GooglePhotosWebError("Incomplete Live Photo. Retry this photo.")
                        if cancelled.is_set():
                            return
                        if "picker_id" not in item and item["media_key"] in linked:
                            continue
                        if error:
                            report["failed"].append({"name": item["file_name"], "error": str(error)})
                        else:
                            file_one(item, fetched, motion)
                    finally:
                        if motion:
                            discard(motion)
                        if fetched:
                            discard(fetched)
                    advance(item["file_name"])

        def file_zipped(zipped: list[dict], matched: dict[str, tuple[Path, str]]) -> None:
            """File the photos the ZIP export delivered, reading their metadata in parallel."""

            def prepare(item: dict):
                staged, digest = matched[item["media_key"]]
                return item, (staged, digest, True, read_metadata(staged))

            ready = [item for item in zipped if item["media_key"] in matched]
            if not ready:
                return
            with ThreadPoolExecutor(max_workers=min(8, len(ready)), thread_name_prefix="kira-meta") as pool:
                for item, fetched in pool.map(prepare, ready):
                    if cancelled.is_set():
                        return
                    if item["media_key"] not in linked:
                        file_one(item, fetched, None)
                        advance(item["file_name"])

        try:
            # Original-quality photos go through Google's bulk ZIP export on its own thread while
            # videos, other grid items and Picker downloads stream concurrently.
            zipped = [
                item
                for item in independent
                if not item.get("video") and item.get("original_quality") and (item.get("size") or 0) > 0
            ]
            if len(zipped) < GooglePhotosWebService.ZIP_MIN_ITEMS:
                zipped = []
            zipped_keys = {item["media_key"] for item in zipped}
            # Photos before videos, so one large video never holds up the ordered download window.
            direct = sorted(
                (item for item in independent if item["media_key"] not in zipped_keys),
                key=lambda item: bool(item.get("video")),
            )
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="kira-gp-zip") as zip_pool:
                zip_job = (
                    zip_pool.submit(
                        self.web.download_zip_batch,
                        zipped,
                        lambda item: self.library.staging_path(safe_filename(item["file_name"])),
                        cancelled,
                        write_lock=self.library._stage_write_lock,
                    )
                    if zipped
                    else None
                )
                try:
                    if direct or picked:
                        consume(direct, picked)
                    matched, fallback = zip_job.result() if zip_job else ({}, [])
                    if not cancelled.is_set():
                        file_zipped(zipped, matched)
                finally:
                    if zip_job:
                        # Whatever the ZIP staged and was not filed, even if streaming failed.
                        for staged, _ in zip_job.result()[0].values():
                            staged.unlink(missing_ok=True)
            if fallback and not cancelled.is_set():
                consume(fallback, [])

            # Only potential duplicates depend on the picker's computed hashes.
            pending = [item for item in overlaps if item["media_key"] not in linked]
            if pending and not cancelled.is_set():
                consume(pending, [])
        except GooglePhotosWebError as exc:
            report["error"] = str(exc)
        finally:
            save_batch()
        # Closing the picker session is independent of filing verified photos via the web account.
        with ThreadPoolExecutor(max_workers=1) as pool:
            finish = None
            if session_id and len(report["picked_completed"]) == len(picked):
                finish = pool.submit(self.photos.finish_picker, session_id)
            if organize and not cancelled.is_set() and (grid_keys or picker_files):
                task.progress(total, total, "Adding filed items to the Google Photos album and Archive")
                report["google"] = self.photos.organize_import(
                    grid_keys, picker_files, self.library.shoot(shoot_id)["name"], cancelled
                )
            if finish:
                finish.result()
        return report

    def _file_download(
        self, item: dict, shoot_id: str, staged: Path, digest: str, exact: bool, metadata: dict, motion
    ) -> tuple[str, dict | None]:
        provenance = {"capture_time": item.get("local_time"), "standalone_video": bool(item.get("video"))}
        if exact:
            provenance.update(
                gphotos_media_key=item["media_key"],
                gphotos_dedup_key=item["dedup_key"],
                gphotos_archived=item["archived"],
            )
        with self.library.lock:
            result = self.library.ingest_file(
                staged,
                shoot_id,
                source_kind="gphotos",
                original_name=item["file_name"],
                consume=True,
                digest=digest,
                provenance={"capture_time": provenance["capture_time"]} if motion else provenance,
                prepared_metadata=metadata,
            )
            if result["status"] == "ignored":
                raise KiraError(HTTPStatus.BAD_REQUEST, "Unsupported media format")
            if motion:
                path, video_digest, _, video_metadata = motion
                self.library.file_live_video(result, path, video_digest, video_metadata)
                if exact:
                    self.library._record_provenance(digest, provenance)
            if not result.get("photo_id"):
                return result["status"], None
            owner, photo = self.library.photo(result["shoot_id"], result["photo_id"])
            where = self._where(owner, photo, self.library.file_record(photo, result["file"]), "download")
            return result["status"], where

    # -- Listing ------------------------------------------------------------------------

    @staticmethod
    def _month(row: dict) -> str:
        time = row.get("local_time") or ""
        return f"{time[:4]}-{time[5:7]}" if len(time) >= 7 else "undated"

    def listing(self, month: str = "", status: str = "", kind: str = "") -> dict:
        """Month summaries, plus the items of one month (or of every month) with an optional status."""
        with self.state.lock:
            scanned_at = self.state.get("gp_index_scanned_at") or None
            # Filter before sorting and loading the full metadata for a large timeline.
            sql = "SELECT * FROM gp_items"
            parameters = ()
            if kind in {"photo", "video"}:
                sql += " WHERE video=?"
                parameters = (int(kind == "video"),)
            rows = [
                dict(row)
                for row in self.state.execute(sql + " ORDER BY local_time DESC, taken_ms DESC, media_key", parameters)
            ]
            skipped = self._skipped()
            for row in rows:
                if row["status"] != "library" and row["media_key"] in skipped:
                    row["status"] = "skipped"
            total_missing = (
                self.state.execute(
                    """SELECT count(*) FROM gp_items
                       WHERE status='missing' AND media_key NOT IN (SELECT media_key FROM gp_skipped)"""
                )[0][0]
                if parameters
                else sum(row["status"] == "missing" for row in rows)
            )
        months: dict[str, dict] = {}
        skipped_covers: set[str] = set()
        for row in rows:
            key = self._month(row)
            summary = months.setdefault(
                key, {"month": key, "items": 0, "cover": None, **dict.fromkeys(VIEW_STATUSES, 0)}
            )
            summary["items"] += 1
            summary[row["status"]] += 1
            # A skipped screenshot stands for the month only until a kept item turns up.
            if row["thumbnail_url"] and (
                summary["cover"] is None or (key in skipped_covers and row["status"] != "skipped")
            ):
                summary["cover"] = row["media_key"]
                if row["status"] == "skipped":
                    skipped_covers.add(key)
                else:
                    skipped_covers.discard(key)
        # Skipped items stay out of view unless asked for.
        wanted = [
            row
            for row in rows
            if (month in ("", "all") or self._month(row) == month)
            and (row["status"] == status if status else row["status"] != "skipped")
        ]
        if month:
            pending = self._pending_reviews()
            for row in wanted:
                row["pending_review"] = row["media_key"] in pending
        return {
            "scanned_at": scanned_at,
            "total_missing": total_missing,
            "web": self.web.status(),
            "totals": {"items": len(rows), **{key: sum(m[key] for m in months.values()) for key in VIEW_STATUSES}},
            "months": list(months.values()),
            "items": [self._view(row) for row in wanted] if month else [],
        }

    def video_preview(self, media_key: str):
        rows = self.state.execute("SELECT thumbnail_url FROM gp_items WHERE media_key=? AND video=1", (media_key,))
        if not rows or not rows[0]["thumbnail_url"]:
            raise KiraError(HTTPStatus.NOT_FOUND, "No video preview available")
        return self.web.video_preview(rows[0]["thumbnail_url"])

    def thumbnail(self, media_key: str, requested_size: int) -> Path:
        """A cached copy of Google's thumbnail for one scanned item, fetched on first view."""
        size = 1600 if requested_size > 480 else 400
        # Only keys of scanned items reach the file name.
        rows = self.state.execute("SELECT thumbnail_url FROM gp_items WHERE media_key=?", (media_key,))
        if not rows or not rows[0]["thumbnail_url"]:
            raise KiraError(HTTPStatus.NOT_FOUND, "No thumbnail for this item")
        destination = self.thumbnails_root / f"{media_key}-{size}.jpg"
        if destination.exists():
            return destination
        with self.thumbnail_slots:
            if destination.exists():
                return destination
            data = self.web.thumbnail(rows[0]["thumbnail_url"], size)
            self.thumbnails_root.mkdir(parents=True, exist_ok=True)
            temporary = destination.with_name(f"{destination.stem}-{threading.get_ident()}.tmp")
            temporary.write_bytes(data)
            os.replace(temporary, destination)
        return destination

    @staticmethod
    def _view(row: dict) -> dict:
        return {
            "media_key": row["media_key"],
            "file_name": row["file_name"] or "",
            "local_time": row["local_time"] or "",
            "size": row["size"] or 0,
            "width": row["width"],
            "height": row["height"],
            "video": bool(row["video"]),
            "archived": bool(row["archived"]),
            "owned": bool(row["owned"]),
            "original_quality": bool(row["original_quality"]),
            "thumbnail": bool(row["thumbnail_url"]),
            "selectable": GooglePhotosIndex._selectable(row),
            "pending_review": row.get("pending_review", False),
            "status": row["status"],
            "match": json.loads(row["match"]) if row["match"] else None,
        }
