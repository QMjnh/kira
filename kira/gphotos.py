"""Google Photos: where you look at photos, and the cloud home of phone photos.

* **Check** asks Google Photos which exact files it already holds (phone photos
  and edits synced from phones). Drive ZIP selection is independent of this check.
* **Sync Finals** uploads new files through the official API. The web session
  reconciles both new and existing Finals in private albums without archiving.
* **Clean up** hides (Archives) copies that duplicate a Final: non-Final edits
  and phone originals that were edited. It only runs on an explicit click,
  never deletes anything, and uses the unofficial web client.
* **Google Photos import** combines picker and grid selections in GooglePhotosIndex.
  Only an explicit request adds filed items to an album and archives them.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote, urlencode

from . import http_pool
from .errors import KiraError
from .google_auth import (
    PHOTOS_APPEND_SCOPE,
    PICKER_SCOPE,
    GoogleAuth,
    GoogleError,
    error_message,
    request_json,
    send_file,
    upload_with_retries,
)
from .google_photos_web import GooglePhotosWebService
from .library import Library, format_group
from .media import CHUNK_COPY_SIZE, RAW_EXTENSIONS, VIDEO_EXTENSIONS, utc_now
from .tasks import ordered_parallel

LIBRARY_API = "https://photoslibrary.googleapis.com/v1"
PICKER_API = "https://photospicker.googleapis.com/v1"
PHOTOS_UPLOAD_WORKERS = 10
BATCH_CREATE_SIZE = 50
UPLOADABLE = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".webp", ".tif", ".tiff", ".gif", ".avif"}
CLEANUP_REASONS = {
    "edit": "Edit that is not the Final",
    "original": "Unedited original with a newer Final",
    "rejected": "Rejected in Kira",
    "phone_original": "Phone original; its edit is the Final",
    "copy": "Lower-quality copy of a library photo",
    "old_final": "Earlier Final uploaded by Kira",
}


def google_hash_of(path: Path) -> str:
    """The content hash Google Photos uses to recognise exact files: base64 SHA-1."""
    digest = hashlib.sha1()
    with path.open("rb") as source:
        while chunk := source.read(CHUNK_COPY_SIZE):
            digest.update(chunk)
    return base64.b64encode(digest.digest()).decode("ascii")


class PhotosSync:
    def __init__(self, library: Library, auth: GoogleAuth, web: GooglePhotosWebService) -> None:
        self.library = library
        self.auth = auth
        self.web = web
        self.state = library.state

    # -- Hash lookups ------------------------------------------------------------------

    def _google_hash(self, path: Path, digest: str) -> str:
        rows = self.state.execute("SELECT google_hash FROM ghash WHERE sha256=?", (digest,))
        if rows:
            return rows[0]["google_hash"]
        value = google_hash_of(path)
        self.state.execute("INSERT OR REPLACE INTO ghash VALUES (?,?)", (digest, value))
        return value

    def _lookup(self, entries: list[tuple[Path, str]], task=None, label: str = "") -> dict[str, dict]:
        """sha256 -> Google media item, for those of ``entries`` that Google Photos holds."""
        hashes: dict[str, str] = {}
        cancelled = task.cancelled if task else None
        for index, ((path, digest), google_hash, error) in enumerate(
            ordered_parallel(entries, lambda pair: self._google_hash(*pair), workers=4, cancelled=cancelled), start=1
        ):
            if cancelled and cancelled.is_set():
                return {}
            if error:
                if isinstance(error, OSError):
                    raise KiraError(HTTPStatus.CONFLICT, f"Could not check {path.name}: {error}") from error
                raise error
            hashes[google_hash] = digest
            if task:
                task.progress(index, len(entries), f"{label}{path.name}")
        if task and task.cancelled.is_set():
            return {}
        found = self.web.lookup_hashes(list(hashes))
        return {hashes[value]: item for value, item in found.items()}

    def _present(self, digest: str) -> dict | None:
        rows = self.state.execute("SELECT * FROM gphotos WHERE sha256=?", (digest,))
        return dict(rows[0]) if rows and rows[0]["state"] == "present" else None

    # -- Check ------------------------------------------------------------------------

    def _checkable(self) -> list[tuple[Path, str]]:
        entries: dict[str, Path] = {}
        with self.library.lock:
            for shoot, photo, record in self.library.all_files():
                if record["role"] not in {"original", "edit", "copy", "live"}:
                    continue
                phone = photo.get("origin") == "phone" or record.get("source") in {"gphotos", "phone"}
                if phone or record["role"] == "edit":
                    entries.setdefault(record["sha256"], self.library.file_path(shoot, photo, record))
        return [(path, digest) for digest, path in entries.items()]

    def check(self, task=None) -> dict:
        """Record which library files Google Photos holds byte for byte."""
        self.library._require_online()
        entries = self._checkable()
        found = self._lookup(entries, task, "Checking ")
        if task and task.cancelled.is_set():
            return {"cancelled": True}
        now = utc_now()
        rows = []
        for _, digest in entries:
            item = found.get(digest)
            previous = self._present(digest)
            archived = int(bool(previous and previous["archived"]))
            if item:
                rows.append((digest, "present", item["media_key"], item["dedup_key"], archived, "lookup", now))
            else:
                rows.append((digest, "absent", None, None, 0, "lookup", now))
        self.state.executemany("INSERT OR REPLACE INTO gphotos VALUES (?,?,?,?,?,?,?)", rows)
        self.state.set("gphotos_last_check", now)
        missing_phone = self.phone_not_backed_up()
        return {"checked": len(entries), "present": len(found), "phone_not_in_photos": len(missing_phone)}

    def phone_not_backed_up(self) -> list[dict]:
        """Phone originals Google Photos does not hold exactly."""
        items = []
        with self.library.lock:
            for shoot, photo, record in self.library.all_files():
                if photo.get("origin") == "phone" and record["role"] == "original":
                    rows = self.state.execute("SELECT state FROM gphotos WHERE sha256=?", (record["sha256"],))
                    if rows and rows[0]["state"] == "absent":
                        items.append({"shoot_id": shoot["id"], "photo_id": photo["id"], "name": record["name"]})
        return items

    # -- Upload Finals ------------------------------------------------------------------

    def _eligible_finals(self, shoot_id: str | None = None) -> tuple[list[tuple[dict, dict, dict]], list[dict]]:
        todo, skipped = [], []
        with self.library.lock:
            shoots = [self.library.shoot(shoot_id)] if shoot_id else list(self.library.shoots.values())
            for shoot in shoots:
                for photo in shoot["photos"].values():
                    if photo.get("rejected"):
                        continue
                    final = self.library.effective_final(photo)
                    if not final:
                        continue
                    record = self.library.file_record(photo, final)
                    if record.get("missing"):
                        continue
                    if photo.get("origin") == "phone" and record["role"] == "original":
                        continue
                    suffix = Path(final).suffix.casefold()
                    if suffix not in UPLOADABLE:
                        reason = "RAW Finals need a JPEG export" if suffix in RAW_EXTENSIONS else "unsupported type"
                        if suffix in VIDEO_EXTENSIONS:
                            reason = "videos are not uploaded"
                        skipped.append({"shoot": shoot["name"], "file": final, "reason": reason})
                        continue
                    todo.append((shoot, photo, record))
        return todo, skipped

    def _upload_plan(self, entries: list) -> list:
        present = {r["sha256"] for r in self.state.execute("SELECT sha256 FROM gphotos WHERE state='present'")}
        known = {r["sha256"] for r in self.state.execute("SELECT sha256 FROM gphotos_uploads")} | present
        return [entry for entry in entries if entry[2]["sha256"] not in known]

    def pending_finals(self, shoot_id: str | None = None) -> tuple[list, list[dict]]:
        entries, skipped = self._eligible_finals(shoot_id)
        return self._upload_plan(entries), skipped

    def _match_finals(self, entries, task) -> dict[str, dict]:
        paths = [(self.library.file_path(s, p, r), r["sha256"]) for s, p, r in entries]
        matches = self._lookup(paths, task, "Checking Final ")
        if matches:
            now = utc_now()
            self.state.executemany(
                """INSERT INTO gphotos VALUES (?,'present',?,?,0,'lookup',?)
                   ON CONFLICT(sha256) DO UPDATE SET state='present',media_key=excluded.media_key,
                   dedup_key=excluded.dedup_key,checked_at=excluded.checked_at""",
                [(digest, item["media_key"], item["dedup_key"], now) for digest, item in matches.items()],
            )
        return matches

    def upload_finals(self, task=None, shoot_id: str | None = None) -> dict:
        root = self.library._require_online()
        entries, skipped = self._eligible_finals(shoot_id)
        report = {"uploaded": 0, "skipped": skipped, "failed": [], "albums": 0, "added": 0, "removed": 0}
        connected = self.web.status().get("connected")
        matches = self._match_finals(entries, task) if connected else {}
        if task and task.cancelled.is_set():
            return report
        with self.library.lock:
            if self.library.root != root:
                raise KiraError(HTTPStatus.CONFLICT, "Library changed. Sync Finals again.")
            todo = self._upload_plan(entries)
        if todo:
            self._upload_new(todo, report, task)
        if not connected:
            report["album_warning"] = "Sign in to Photos web and sync again to organize albums."
            return report

        # Allow time for new uploads to appear in the web index. Don't prune until replacements are confirmed.
        unresolved = [e for e in entries if e[2]["sha256"] not in matches]
        for delay in (0, 1, 3) if report["uploaded"] else ():
            if not unresolved or (task and task.cancelled.is_set()):
                break
            time.sleep(delay)
            matches.update(self._match_finals(unresolved, task))
            unresolved = [e for e in unresolved if e[2]["sha256"] not in matches]
        if unresolved:
            report["album_warning"] = (
                f"Could not confirm {len(unresolved)} Finals. Previous album entries were kept. Sync again."
            )
        if task and task.cancelled.is_set():
            return report
        current, _ = self._eligible_finals(shoot_id)
        if [(s["id"], r["sha256"]) for s, _, r in entries] != [(s["id"], r["sha256"]) for s, _, r in current]:
            report["album_warning"] = "The selection changed during upload. Sync again to update albums."
            return report
        self._sync_albums(current, matches, report, task, shoot_id, prune=not unresolved and not report["failed"])
        return report

    def _sync_albums(self, entries, matches, report, task, shoot_id, *, prune: bool) -> None:
        with self.library.lock:
            shoots = list(self.library.shoots.values())
            names = Counter(s["name"].casefold() for s in shoots)
            targets = {"all": ("★ All Finals", {})}
            incomplete = set()
            for shoot in shoots:
                if shoot_id and shoot["id"] != shoot_id:
                    continue
                title = "Finals · " + shoot["name"]
                if names[shoot["name"].casefold()] > 1:
                    title += f" ({shoot['year']})"
                targets[shoot["id"]] = (title, {})
                if any(
                    r.get("missing")
                    for p in shoot["photos"].values()
                    if not p.get("rejected")
                    for r in p["files"]
                    if r["role"] == "edit" or r["name"] == p.get("final")
                ):
                    incomplete.update(("all", shoot["id"]))
            if not shoots:
                return
        for shoot, _, record in entries:
            hit = matches.get(record["sha256"])
            if hit:
                for key in ("all", shoot["id"]):
                    targets[key][1][hit["dedup_key"]] = hit["media_key"]
        for i, (key, (title, desired)) in enumerate(targets.items()):
            if task and task.cancelled.is_set():
                break
            state_key = f"final_album:{self.library.root}:{key}"
            previous = json.loads(self.state.get(state_key) or "{}")
            remove = prune and key not in incomplete and not (shoot_id and key == "all")
            if not desired and (not previous.get("keys") or not remove):
                continue
            if task:
                task.progress(i, len(targets), title)
            try:
                result = self.web.sync_final_album(title, desired, previous, prune=remove)
            except GoogleError as exc:
                report["failed"].append({"file": title, "error": str(exc)})
                continue
            self.state.set(state_key, json.dumps({"album": result["album"], "keys": result["keys"]}))
            report["albums"] += 1
            report["added"] += result["added"]
            report["removed"] += result["removed"]
        if task:
            task.progress(len(targets), len(targets), "")

    def _upload_new(self, todo, report, task) -> None:
        fatal = threading.Event()
        progress_lock = threading.Lock()
        completed = 0

        def stopped() -> bool:
            return bool(task and task.cancelled.is_set()) or fatal.is_set()

        def fail(records: list[dict], exc: Exception) -> None:
            report["failed"].extend({"file": record["name"], "error": str(exc)} for record in records)
            if _stops_uploads(exc):
                fatal.set()

        def advance(count: int, name: str) -> None:
            nonlocal completed
            with progress_lock:
                completed += count
                if task:
                    task.progress(completed, len(todo), name)

        def upload(entry: tuple[dict, dict, dict]) -> _Uploaded | None:
            """Send one file's bytes on a worker thread; returns its upload token."""
            shoot, photo, record = entry
            if stopped():
                return None
            path = self.library.file_path(shoot, photo, record)
            upload_token = self._upload_bytes(path, self.auth.access_token(PHOTOS_APPEND_SCOPE))
            return _Uploaded(shoot, photo, record, path.name, upload_token)

        def commit(batch: list[_Uploaded]) -> None:
            """Create up to ``BATCH_CREATE_SIZE`` media items with a single request."""
            try:
                created = request_json(
                    f"{LIBRARY_API}/mediaItems:batchCreate",
                    method="POST",
                    token=self.auth.access_token(PHOTOS_APPEND_SCOPE),
                    payload={
                        "newMediaItems": [
                            {
                                "description": f"{item.shoot['name']} / {item.photo['stem']}"[:1000],
                                "simpleMediaItem": {"uploadToken": item.upload_token, "fileName": item.file_name},
                            }
                            for item in batch
                        ]
                    },
                )
            except GoogleError as exc:
                fail([item.record for item in batch], exc)
                advance(len(batch), batch[-1].record["name"])
                return
            results = {result.get("uploadToken"): result for result in created.get("newMediaItemResults") or []}
            now = utc_now()
            uploads, presence = [], []
            for item in batch:
                result = results.get(item.upload_token, {})
                media = result.get("mediaItem") or {}
                if media.get("id"):
                    uploads.append((item.record["sha256"], str(media["id"]), None, now))
                    presence.append((item.record["sha256"], "present", None, None, 0, "upload", now))
                else:
                    message = result.get("status", {}).get("message") or "Google Photos did not accept the upload"
                    report["failed"].append({"file": item.record["name"], "error": message})
            report["uploaded"] += len(uploads)
            if uploads:
                with self.state.lock, self.state.connection as db:
                    db.executemany("INSERT OR REPLACE INTO gphotos_uploads VALUES (?,?,?,?)", uploads)
                    db.executemany("INSERT OR REPLACE INTO gphotos VALUES (?,?,?,?,?,?,?)", presence)
            advance(len(batch), batch[-1].record["name"])

        # Album membership is reconciled separately, including items already in Photos.
        batch = []
        commits: list[Future] = []
        with (
            ThreadPoolExecutor(min(PHOTOS_UPLOAD_WORKERS, len(todo)), thread_name_prefix="kira-photos-ul") as uploader,
            ThreadPoolExecutor(1, thread_name_prefix="kira-photos-commit") as committer,
        ):
            futures = {uploader.submit(upload, entry): entry[2] for entry in todo}
            for future in as_completed(futures):
                try:
                    uploaded = future.result()
                except (GoogleError, OSError) as exc:
                    fail([futures[future]], exc)
                    advance(1, futures[future]["name"])
                    continue
                if uploaded is None:
                    continue
                batch.append(uploaded)
                if len(batch) == BATCH_CREATE_SIZE:
                    commits.append(committer.submit(commit, batch))
                    batch = []
            if not stopped() and batch:
                commits.append(committer.submit(commit, batch))
            for future in commits:
                future.result()

        if task:
            task.progress(len(todo), len(todo), "")

    @staticmethod
    def _upload_bytes(path: Path, token: str) -> str:
        """Send a file's bytes to Google Photos and return the upload token for ``batchCreate``."""
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/octet-stream",
            "X-Goog-Upload-Content-Type": _mime(path),
            "X-Goog-Upload-File-Name": quote(path.name),
            "X-Goog-Upload-Protocol": "raw",
        }
        _, _, body = upload_with_retries(lambda: send_file(f"{LIBRARY_API}/uploads", path, headers), frozenset({200}))
        if not body:
            raise GoogleError("Google Photos did not return an upload token")
        return body.decode("utf-8")

    # -- Clean up -----------------------------------------------------------------------

    def cleanup_plan(self, task=None) -> dict:
        """List what clean-up would hide. Nothing changes until :meth:`cleanup_apply`."""
        self.library._require_online()
        uploads = {row["sha256"] for row in self.state.execute("SELECT sha256 FROM gphotos_uploads")}
        candidates: list[dict] = []
        with self.library.lock:
            for shoot in self.library.shoots.values():
                for photo in shoot["photos"].values():
                    final = self.library.effective_final(photo)
                    rejected = photo.get("rejected")
                    if not final and not rejected:
                        continue
                    final_record = self.library.file_record(photo, final) if final and not rejected else None
                    if final_record and final_record.get("missing"):
                        continue
                    for record in photo["files"]:
                        if record.get("missing") or format_group(record["name"]) != "still":
                            continue
                        if final_record and record["sha256"] == final_record["sha256"]:
                            continue
                        reason = None
                        if rejected and record["role"] in {"original", "edit", "copy"}:
                            reason = "rejected"
                        elif record["role"] == "edit":
                            reason = "old_final" if record["sha256"] in uploads else "edit"
                        elif record["role"] == "original" and final_record and final_record["role"] == "edit":
                            reason = "phone_original" if photo.get("origin") == "phone" else "original"
                        elif record["role"] == "copy":
                            reason = "copy"
                        if reason:
                            candidates.append(
                                {
                                    "shoot_id": shoot["id"],
                                    "shoot_name": shoot["name"],
                                    "photo_id": photo["id"],
                                    "stem": photo["stem"],
                                    "name": record["name"],
                                    "sha256": record["sha256"],
                                    "reason": reason,
                                    "reason_text": CLEANUP_REASONS[reason],
                                    "path": self.library.file_path(shoot, photo, record),
                                }
                            )
        protected = {r["sha256"] for _, _, r in self._eligible_finals()[0]}
        candidates = [item for item in candidates if item["sha256"] not in protected]
        found = self._lookup([(item["path"], item["sha256"]) for item in candidates], task, "Looking up ")
        if task and task.cancelled.is_set():
            return {"cancelled": True}
        items = []
        for item in candidates:
            match = found.get(item["sha256"])
            if not match:
                continue
            previous = self._present(item["sha256"])
            if previous and previous["archived"]:
                continue
            item.pop("path")
            items.append({**item, **match})
        self.state.set("gphotos_cleanup_plan", json.dumps({"created_at": utc_now(), "items": items}))
        return {"items": items, "created_at": utc_now()}

    def cleanup_apply(self, media_keys: list[str], task=None) -> dict:
        """Archive the chosen items from the last plan. Archived items stay in your account."""
        plan = json.loads(self.state.get("gphotos_cleanup_plan") or '{"items": []}')
        chosen = [item for item in plan["items"] if item["media_key"] in set(media_keys)]
        if not chosen:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Nothing selected; review the clean-up list again")
        with self.library.lock:
            for item in chosen:
                _, photo = self.library.photo(item["shoot_id"], item["photo_id"])
                record = self.library.file_record(photo, item["name"])
                final = self.library.effective_final(photo)
                if (
                    record["sha256"] != item["sha256"]
                    or record.get("missing")
                    or bool(photo.get("rejected")) != (item["reason"] == "rejected")
                    or (not photo.get("rejected") and (not final or final == record["name"]))
                ):
                    raise KiraError(HTTPStatus.CONFLICT, "Photo selection changed. Find copies again before archiving.")
        archived: list[str] = []
        for start in range(0, len(chosen), GooglePhotosWebService.MAX_MEDIA_ITEMS):
            if task and task.cancelled.is_set():
                break
            batch = chosen[start : start + GooglePhotosWebService.MAX_MEDIA_ITEMS]
            if task:
                task.progress(start, len(chosen), f"Archiving {len(batch)} items")
            archived += self.web.archive(batch)
        done = set(archived)
        now = utc_now()
        self.state.executemany(
            "INSERT OR REPLACE INTO gphotos VALUES (?,?,?,?,1,?,?)",
            [
                (item["sha256"], "present", item["media_key"], item["dedup_key"], "lookup", now)
                for item in chosen
                if item["media_key"] in done
            ],
        )
        plan["items"] = [item for item in plan["items"] if item["media_key"] not in done]
        self.state.set("gphotos_cleanup_plan", json.dumps(plan))
        return {"archived": len(done)}

    # -- Pick from Google Photos -------------------------------------------------------------

    def picker_start(self) -> dict:
        token = self.auth.access_token(PICKER_SCOPE)
        session = request_json(f"{PICKER_API}/sessions", method="POST", token=token, payload={})
        return {
            "id": session["id"],
            "picker_uri": session["pickerUri"],
            "ready": False,
            "polling": session.get("pollingConfig", {}),
        }

    def picker_status(self, session_id: str) -> dict:
        token = self.auth.access_token(PICKER_SCOPE)
        session = request_json(f"{PICKER_API}/sessions/{quote(session_id, safe='')}", token=token)
        ready = bool(session.get("mediaItemsSet"))
        result = {
            "id": session_id,
            "picker_uri": session.get("pickerUri", ""),
            "ready": ready,
            "polling": session.get("pollingConfig", {}),
        }
        if ready:
            # Keep the authenticated media URLs server-side. Refresh them at import time.
            result["items"] = [
                {k: item[k] for k in ("picker_id", "file_name", "video", "time_ms")}
                for item in self.picker_items(session_id)
            ]
        return result

    def picker_items(self, session_id: str, ids: list[str] | None = None) -> list[dict]:
        token = self.auth.access_token(PICKER_SCOPE)
        items, page, seen = {}, "", set()
        while True:
            query = urlencode({"sessionId": session_id, "pageSize": 100, **({"pageToken": page} if page else {})})
            response = request_json(f"{PICKER_API}/mediaItems?{query}", token=token)
            for raw in response.get("mediaItems", []):
                key = raw["id"]
                items[key] = {
                    "picker_id": key,
                    "file_name": _picked_name(raw),
                    "video": raw.get("type") == "VIDEO",
                    "time_ms": _rfc3339_ms(raw.get("createTime")),
                    "base_url": raw["mediaFile"].get("baseUrl", ""),
                    "video_status": raw["mediaFile"]
                    .get("mediaFileMetadata", {})
                    .get("videoMetadata", {})
                    .get("processingStatus"),
                }
            page = response.get("nextPageToken", "")
            if not page:
                break
            if page in seen:
                raise GoogleError("Google repeated a picker page. Please select again.")
            seen.add(page)
        if ids is None:
            return list(items.values())
        if any(key not in items for key in ids):
            raise KiraError(HTTPStatus.CONFLICT, "The picker selection has changed. Please choose again.")
        return [items[key] for key in dict.fromkeys(ids)]

    def finish_picker(self, session_id: str) -> None:
        try:
            request_json(
                f"{PICKER_API}/sessions/{quote(session_id, safe='')}",
                method="DELETE",
                token=self.auth.access_token(PICKER_SCOPE),
            )
        except GoogleError:
            pass

    def download_picked(self, item: dict, staged: Path, cancelled) -> tuple[str, str]:
        if item["video"] and item.get("video_status") not in (None, "READY"):
            raise GoogleError("Google has not finished processing this video. Retry later.")
        if not item["base_url"]:
            raise GoogleError("Google did not provide a download link. Retry this item.")
        suffix = "=dv" if item["video"] else "=d"
        return _download(item["base_url"] + suffix, self.auth.access_token(PICKER_SCOPE), staged, cancelled)

    def organize_import(self, keys: list[str], picked: list[dict], album_title: str, cancelled) -> dict:
        """Grid items already have web IDs. Resolve picker IDs only for opt-in album filing."""
        outcome = {"album": album_title, "archived": 0, "not_found": [], "error": None}
        try:
            if picked:
                by_hash = self.web.lookup_hashes([entry["hash"] for entry in picked])
                remaining = []
                for entry in picked:
                    hit = by_hash.get(entry["hash"])
                    if hit:
                        keys.append(hit["media_key"])
                    elif entry["time_ms"] is not None:
                        remaining.append(entry)
                    else:
                        outcome["not_found"].append(entry["name"])
                if remaining and not cancelled.is_set():
                    by_name = self.web.find_by_name_and_time(remaining)
                    for index, entry in enumerate(remaining):
                        if index in by_name:
                            keys.append(by_name[index]["media_key"])
                        else:
                            outcome["not_found"].append(entry["name"])
            keys = list(dict.fromkeys(keys))
            for start in range(0, len(keys), GooglePhotosWebService.MAX_MEDIA_ITEMS):
                if cancelled.is_set():
                    break
                batch = keys[start : start + GooglePhotosWebService.MAX_MEDIA_ITEMS]
                self.web.organize(batch, album_title, archive=True)
                outcome["archived"] += len(batch)
                self.state.executemany("UPDATE gp_items SET archived=1 WHERE media_key=?", [(key,) for key in batch])
                self.state.executemany("UPDATE gphotos SET archived=1 WHERE media_key=?", [(key,) for key in batch])
        except GoogleError as exc:
            outcome["error"] = str(exc)
        return outcome

    # -- Status -----------------------------------------------------------------------

    def status(self) -> dict:
        auth = self.auth.status()
        web = self.web.status()
        pending, skipped = self.pending_finals() if self.library.root else ([], [])
        plan = json.loads(self.state.get("gphotos_cleanup_plan") or '{"items": []}')
        return {
            "upload_connected": auth["photos_upload"],
            "picker_connected": auth["photos_picker"],
            "web_signed_in": bool(web.get("connected") or web.get("signed_in")),
            "web": web,
            "pending_finals": len(pending),
            "skipped_finals": len(skipped),
            "cleanup_waiting": len(plan.get("items", [])),
            "last_check": self.state.get("gphotos_last_check"),
            "phone_not_in_photos": len(self.phone_not_backed_up()) if self.library.root else 0,
        }


def _picked_name(item: dict) -> str:
    fallback = "mp4" if item.get("type") == "VIDEO" else "jpg"
    return item.get("mediaFile", {}).get("filename") or f"{item.get('id', 'photo')}.{fallback}"


def _rfc3339_ms(value: object) -> int | None:
    try:
        return int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000)
    except (TypeError, ValueError):
        return None


class _Uploaded(NamedTuple):
    shoot: dict
    photo: dict
    record: dict
    file_name: str
    upload_token: str


def _stops_uploads(exc: Exception) -> bool:
    """Quota and connection failures will fail every remaining upload too."""
    message = str(exc).casefold()
    return "quota" in message or "connect" in message


def _mime(path: Path) -> str:
    suffix = path.suffix.casefold()
    return {
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".heic": "image/heic",
        ".heif": "image/heif",
        ".png": "image/png",
        ".webp": "image/webp",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
        ".gif": "image/gif",
        ".avif": "image/avif",
    }.get(suffix, "application/octet-stream")


def _download(url: str, token: str, destination: Path, cancelled, attempts: int = 3) -> tuple[str, str]:
    def validate(response) -> None:
        if response.status_code >= 400:
            raise GoogleError(error_message(response.content, response.status_code), response.status_code)
        mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if not (mime.startswith(("image/", "video/")) or mime == "application/octet-stream"):
            raise GoogleError("Google did not return a media file.")

    for attempt in range(attempts):
        last = attempt == attempts - 1
        try:
            download = http_pool.download_file(
                url,
                destination,
                headers={"Authorization": f"Bearer {token}"},
                timeout=(15, 90),
                cancelled=cancelled,
                validate_response=validate,
                compute_sha1=True,
                mode="wb",
            )
            length = download.headers.get("content-length", "")
            if not download.size or (length.isdigit() and download.size != int(length)):
                raise GoogleError("Incomplete picker download. Retry this item.")
            return download.sha256, base64.b64encode(download.sha1 or b"").decode("ascii")
        except InterruptedError as exc:
            raise GoogleError("Download cancelled") from exc
        except GoogleError as exc:
            transient = exc.status is not None and (exc.status >= 500 or exc.status == 429)
            if not transient or last:
                raise
        except Exception as exc:
            if last:
                raise GoogleError(f"Could not download from Google Photos: {exc}") from exc
        if cancelled.wait(1 + attempt):
            raise GoogleError("Download cancelled")
    raise GoogleError("Download failed")
