"""Google Photos: where you look at photos, and the cloud home of phone photos.

* **Check** asks Google Photos which exact files it already holds (phone photos
  and edits synced from phones). Drive ZIP selection is independent of this check.
* **Sync Finals** uploads new files through the official API. The web session
  reconciles both new and existing Finals in private albums without archiving.
* **Clean up** leaves the Final as the only visible version. Old edits Kira uploaded
  go to the trash. Copies from a phone are only archived, since trashing one deletes
  it on the phone too, and rejects also go to an album. It only runs on an explicit
  click and uses the unofficial web client.
* Optional iPad cleanup archives a smaller Kira upload only after the larger
  matching edit from Update Photos is visible in the same Google account.
* **Google Photos import** lives in GooglePhotosIndex. Only an explicit request adds
  filed items to an album and archives them.
"""

from __future__ import annotations

import base64
import hashlib
import json
import threading
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from io import BytesIO
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

from PIL import Image, ImageChops, ImageOps, ImageStat

from .errors import KiraError
from .google_auth import PHOTOS_APPEND_SCOPE, GoogleAuth, GoogleError, request_json, send_file, upload_with_retries
from .google_photos_web import GooglePhotosWebService
from .library import Library, format_group
from .media import CHUNK_COPY_SIZE, RAW_EXTENSIONS, VIDEO_EXTENSIONS, utc_now
from .tasks import ordered_parallel

LIBRARY_API = "https://photoslibrary.googleapis.com/v1"
PHOTOS_UPLOAD_WORKERS = 10
BATCH_CREATE_SIZE = 50
INDEXING_HOURS = 1  # how long a new upload may take to show up in the web client
UPLOADABLE = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".webp", ".tif", ".tiff", ".gif", ".avif"}
CLEANUP_REASONS = {
    "edit": "Edit that is not the Final",
    "original": "Unedited original with a newer Final",
    "rejected": "Rejected in Kira",
    "phone_original": "Phone original; its edit is the Final",
    "copy": "Lower-quality copy of a library photo",
}
CLEANUP_PLAN = "gphotos_tidy_plan"
CLEANUP_BATCH = 100
REJECTS_ALBUM = "Rejects"


def google_hash_of(path: Path) -> str:
    """The content hash Google Photos uses to recognise exact files: base64 SHA-1."""
    digest = hashlib.sha1()
    with path.open("rb") as source:
        while chunk := source.read(CHUNK_COPY_SIZE):
            digest.update(chunk)
    return base64.b64encode(digest.digest()).decode("ascii")


def dedup_key_of(google_hash: str) -> str:
    """Google's dedup key for a file whose standard base64 SHA-1 is ``google_hash``."""
    return base64.urlsafe_b64encode(base64.b64decode(google_hash)).decode("ascii").rstrip("=")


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

    def _upload_plan(self, entries: list, matches: dict | None = None) -> tuple[list, list]:
        """Keep iPad-owned edits eligible for album matching, never for a second upload."""
        ipad_backup = self.library.ipad_auto_backup
        present = {r["sha256"] for r in self.state.execute("SELECT sha256 FROM gphotos WHERE state='present'")}
        known = {r["sha256"] for r in self.state.execute("SELECT sha256 FROM gphotos_uploads")} | present
        confirmed = matches if matches is not None else present
        todo, waiting = [], []
        for entry in entries:
            record = entry[2]
            digest = record["sha256"]
            if ipad_backup and record.get("source") == "ipad" and record["role"] == "edit":
                if digest not in confirmed:
                    waiting.append(entry)
            elif digest not in known:
                todo.append(entry)
        return todo, waiting

    def pending_finals(self, shoot_id: str | None = None) -> tuple[list, list[dict]]:
        entries, skipped = self._eligible_finals(shoot_id)
        todo, _ = self._upload_plan(entries)
        return todo, skipped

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

    def check_finals(self, task=None) -> dict:
        """What ``upload_finals`` would do, found without uploading or touching an album."""
        entries, skipped = self._eligible_finals()
        connected = self.web.status().get("connected")
        matches = self._match_finals(entries, task) if connected else None
        todo, waiting = self._upload_plan(entries, matches)
        report = {
            "finals": len(entries),
            "pending": len(todo),
            "waiting_for_ipad": len(waiting),
            "unsupported": len(skipped),
            "indexing": 0,
            "unconfirmed": 0,
            "albums": 0,
        }
        if connected:
            expected = {r["sha256"] for _, _, r in [*todo, *waiting]}.union(matches)
            absent = {r["sha256"] for _, _, r in entries} - expected
            # Kira uploaded or saw these before. Google takes a while to show the newest.
            since = (datetime.now(UTC) - timedelta(hours=INDEXING_HOURS)).replace(microsecond=0).isoformat()
            recent = self.state.execute("SELECT sha256 FROM gphotos_uploads WHERE uploaded_at>=?", (since,))
            report["indexing"] = len(absent.intersection(row["sha256"] for row in recent))
            report["unconfirmed"] = len(absent) - report["indexing"]
            for album in self._album_plan(entries, matches, prune=not absent):
                desired, managed = set(album["desired"]), set(album["previous"].get("keys", []))
                report["albums"] += bool(desired - managed or (album["prune"] and managed - desired))
        return report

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
            todo, waiting = self._upload_plan(entries, matches if connected else None)
        report["waiting_for_ipad"] = [{"shoot": s["name"], "file": r["name"]} for s, _, r in waiting]
        if todo:
            self._upload_new(todo, report, task)
        if not connected:
            report["album_warning"] = "Sign in to Photos web and sync again to organize albums."
            return report

        # Allow time for new uploads to appear in the web index. Don't prune until replacements are confirmed.
        deferred = {r["sha256"] for _, _, r in waiting}
        unresolved = [e for e in entries if e[2]["sha256"] not in matches and e[2]["sha256"] not in deferred]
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

    def _album_plan(self, entries, matches, shoot_id=None, *, prune: bool) -> list[dict]:
        """Every album Kira manages, with the Finals it should hold and those Kira last put there."""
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
                return []
        # A delayed iPad backup must not remove the last version from its albums.
        # Keep only that photo's previous managed memberships, so other Finals can still change.
        keep = set()
        for shoot, photo, record in entries:
            hit = matches.get(record["sha256"])
            if hit:
                for key in ("all", shoot["id"]):
                    targets[key][1][hit["dedup_key"]] = hit["media_key"]
            elif prune:
                keep.update(r["sha256"] for r in photo["files"])
        retained = (
            {
                row["dedup_key"]
                for row in self.state.execute("SELECT sha256, dedup_key FROM gphotos WHERE dedup_key IS NOT NULL")
                if row["sha256"] in keep
            }
            if keep
            else set()
        )
        plan = []
        for key, (title, desired) in targets.items():
            state_key = f"final_album:{self.library.root}:{key}"
            previous = json.loads(self.state.get(state_key) or "{}")
            remove = prune and key not in incomplete and not (shoot_id and key == "all")
            held = retained.intersection(previous.get("keys", [])) if remove else set()
            if held:
                previous["keys"] = sorted(set(previous["keys"]) - held)
            if not desired and (not previous.get("keys") or not remove):
                continue
            plan.append(
                {
                    "title": title,
                    "desired": desired,
                    "previous": previous,
                    "held": held,
                    "prune": remove,
                    "state_key": state_key,
                }
            )
        return plan

    def _sync_albums(self, entries, matches, report, task, shoot_id, *, prune: bool) -> None:
        plan = self._album_plan(entries, matches, shoot_id, prune=prune)
        for i, album in enumerate(plan):
            if task and task.cancelled.is_set():
                break
            if task:
                task.progress(i, len(plan), album["title"])
            try:
                result = self.web.sync_final_album(
                    album["title"], album["desired"], album["previous"], prune=album["prune"]
                )
            except GoogleError as exc:
                report["failed"].append({"file": album["title"], "error": str(exc)})
                continue
            keys = sorted(album["held"].union(result["keys"]))
            self.state.set(album["state_key"], json.dumps({"album": result["album"], "keys": keys}))
            report["albums"] += 1
            report["added"] += result["added"]
            report["removed"] += result["removed"]
        if task:
            task.progress(len(plan), len(plan), "")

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

    def ipad_archive_enabled(self, account: str | None) -> bool:
        return bool(account and self.library.root and self.state.get(f"ipad_archive:{self.library.root}") == account)

    def set_ipad_archive(self, enabled: bool) -> None:
        account = self.web.status().get("account")
        if not self.library.root or (enabled and not account):
            raise KiraError(HTTPStatus.CONFLICT, "Choose a library and sign in to Photos web first.")
        self.state.set(f"ipad_archive:{self.library.root}", account if enabled else "")

    def _ipad_previews(self) -> dict:
        """Only Kira-uploaded small iPad exports superseded by a verified Update Photos save."""
        saved = self.state.execute(
            """SELECT o.shoot_id, o.photo_id, r.edit_sha FROM ipad_replacements r
               JOIN outbox o ON o.id=r.item_id WHERE r.saved=1 AND r.status='verified'"""
        )
        uploaded = {
            r["sha256"]
            for r in self.state.execute(
                """SELECT u.sha256 FROM gphotos_uploads u LEFT JOIN gphotos g USING(sha256)
               WHERE coalesce(g.archived,0)=0"""
            )
        }
        pairs = {}
        with self.library.lock:
            protected = {r["sha256"] for _, _, r in self._eligible_finals()[0]}
            for row in saved:
                shoot = self.library.shoots.get(row["shoot_id"])
                photo = shoot and shoot["photos"].get(row["photo_id"])
                if not photo or photo.get("rejected") or any(r["role"] == "live" for r in photo["files"]):
                    continue
                edits = [
                    r
                    for r in photo["files"]
                    if r["role"] == "edit"
                    and r.get("source") == "ipad"
                    and not r.get("missing")
                    and Path(r["name"]).suffix.lower() in {".jpg", ".jpeg"}
                ]
                final = self.library.effective_final(photo)
                new = next((r for r in edits if r["name"] == final and r["sha256"] == row["edit_sha"]), None)
                if not new:
                    continue
                for old in edits:
                    digest = old["sha256"]
                    if (
                        digest in uploaded
                        and digest not in protected
                        and old.get("edit", 0) < new.get("edit", 0)
                        and 0 < (old.get("width") or 0) < (new.get("width") or 0)
                        and 0 < (old.get("height") or 0) < (new.get("height") or 0)
                        and max(old["width"], old["height"]) <= 2048
                    ):
                        pairs[digest] = (shoot, photo, old, new)
        return pairs

    def check_ipad_backups(self, task) -> dict:
        """Refresh pending iPad matches without uploading or changing album membership."""
        confirmed = 0
        if self.library.ipad_auto_backup and self.library.online:
            _, waiting = self._upload_plan(self._eligible_finals()[0])
            if waiting:
                confirmed = len(self._match_finals(waiting, task))
        if task.cancelled.is_set():
            return {"cancelled": True}
        return {"confirmed": confirmed, **self.archive_ipad_previews(task)}

    def archive_ipad_previews(self, task) -> dict:
        account = self.web.status().get("account")
        root = self.library.root
        if not self.library.online or not self.ipad_archive_enabled(account):
            return {"archived": 0}
        candidates = self._ipad_previews()
        paths = {
            r["sha256"]: self.library.file_path(s, p, r) for s, p, old, new in candidates.values() for r in (old, new)
        }
        matches = self._lookup([(path, digest) for digest, path in paths.items()], task, "Checking mobile edit ")
        pairs = []
        for digest, (shoot, photo, _, new) in candidates.items():
            if task.cancelled.is_set():
                return {"archived": 0}
            target = new["sha256"]
            if digest not in matches or target not in matches:
                continue
            if _same_ipad_export(paths[digest], digest, paths[target], target):
                pairs.append(
                    {
                        "digest": digest,
                        "target": target,
                        "old": matches[digest],
                        "new": matches[target],
                        "description": f"{shoot['name']} / {photo['stem']}"[:1000],
                    }
                )

        def still_valid(selected):
            if task.cancelled.is_set() or self.library.root != root or not self.ipad_archive_enabled(account):
                return False
            current = self._ipad_previews()
            return all(p["digest"] in current and current[p["digest"]][3]["sha256"] == p["target"] for p in selected)

        count = 0
        size = GooglePhotosWebService.INFO_BATCH_SIZE // 2
        for start in range(0, len(pairs), size):
            batch = pairs[start : start + size]
            done = set(self.web.archive_ipad_previews(batch, account, still_valid))
            now = utc_now()
            with self.state.lock, self.state.connection as db:
                for pair in batch:
                    if pair["old"]["media_key"] not in done:
                        continue
                    for key, digest in (("old", pair["digest"]), ("new", pair["target"])):
                        item = pair[key]
                        db.execute(
                            "INSERT OR REPLACE INTO gphotos VALUES (?,'present',?,?,?,'lookup',?)",
                            (digest, item["media_key"], item["dedup_key"], int(key == "old"), now),
                        )
                    db.execute("UPDATE gp_items SET archived=1 WHERE media_key=?", (pair["old"]["media_key"],))
            count += len(done)
        return {"archived": count}

    def _find(self, wanted: dict[str, Path], task=None) -> dict[str, dict]:
        """``_lookup``, plus photos Google compressed: its file search skips them, but the last scan lists them."""
        found = self._lookup([(path, sha) for sha, path in wanted.items()], task, "Looking up ")
        for sha in wanted.keys() - found.keys():
            rows = self.state.execute("SELECT google_hash FROM ghash WHERE sha256=?", (sha,))
            if rows:
                rows = self.state.execute(
                    "SELECT media_key, dedup_key FROM gp_items WHERE dedup_key=? AND owned=1",
                    (dedup_key_of(rows[0]["google_hash"]),),
                )
            if rows:
                found[sha] = dict(rows[0])
        return found

    def _cleanup_items(self, task=None, only: set[str] | None = None) -> list[dict]:
        """The copies to tidy away and how, checked against Google Photos now. ``only`` limits it to some photos."""
        candidates: list[dict] = []
        finals: dict[str, str] = {}
        paths: dict[str, Path] = {}
        with self.library.lock:
            for shoot in self.library.shoots.values():
                for photo in shoot["photos"].values():
                    if only is not None and photo["id"] not in only:
                        continue
                    final = self.library.effective_final(photo)
                    rejected = photo.get("rejected")
                    if not final and not rejected:
                        continue
                    final_record = self.library.file_record(photo, final) if final and not rejected else None
                    if final_record:
                        if final_record.get("missing"):
                            continue
                        finals[photo["id"]] = final_record["sha256"]
                        paths[final_record["sha256"]] = self.library.file_path(shoot, photo, final_record)
                    for record in photo["files"]:
                        if record.get("missing") or format_group(record["name"]) != "still":
                            continue
                        reason = None
                        if rejected and record["role"] in {"original", "edit", "copy"}:
                            reason = "rejected"
                        elif record["role"] == "edit":
                            reason = "edit"
                        elif record["role"] == "original" and final_record and final_record["role"] == "edit":
                            reason = "phone_original" if photo.get("origin") == "phone" else "original"
                        elif record["role"] == "copy":
                            reason = "copy"
                        if reason:
                            paths[record["sha256"]] = self.library.file_path(shoot, photo, record)
                            candidates.append(
                                {
                                    "shoot_id": shoot["id"],
                                    "shoot_name": shoot["name"],
                                    "photo_id": photo["id"],
                                    "stem": photo["stem"],
                                    "name": record["name"],
                                    "sha256": record["sha256"],
                                    "reason": reason,
                                }
                            )
            protected = {r["sha256"] for _, _, r in self._eligible_finals()[0]} | set(finals.values())
        candidates = [item for item in candidates if item["sha256"] not in protected]
        wanted = {item["sha256"] for item in candidates}
        wanted |= {finals[item["photo_id"]] for item in candidates if item["photo_id"] in finals}
        found = self._find({sha: paths[sha] for sha in wanted}, task)
        if task and task.cancelled.is_set():
            return []
        states = self.web.cleanup_states(list(found.values()))
        uploads = {row["sha256"] for row in self.state.execute("SELECT sha256 FROM gphotos_uploads")}
        on_ipad = {
            row["edit_sha"] for row in self.state.execute("SELECT edit_sha FROM ipad_replacements WHERE saved=1")
        }
        items, seen = [], set()
        for item in candidates:
            match = found.get(item["sha256"])
            state = states.get(match["media_key"]) if match else None
            if not state or state["archived"] or state["favorite"] or match["media_key"] in seen:
                continue
            final = found.get(finals.get(item["photo_id"], ""))
            shown = states.get(final["media_key"]) if final else None
            if item["reason"] == "rejected":
                action = "reject"
            elif not shown or shown["archived"]:
                continue  # hiding it would leave nothing of this photo in the timeline
            elif (
                item["reason"] == "edit"
                and item["sha256"] in uploads
                and item["sha256"] not in on_ipad
                and state["app_upload"]
                and not state["shared"]
                and shown["original_quality"]
            ):
                action = "trash"
            else:
                action = "archive"  # trashing a photo that came from a phone deletes it there too
            seen.add(match["media_key"])
            items.append({**item, **match, "action": action, "reason_text": CLEANUP_REASONS[item["reason"]]})
        return items

    def cleanup_plan(self, task=None) -> dict:
        """List what tidying would do. Nothing changes until :meth:`cleanup_apply`."""
        self.library._require_online()
        items = self._cleanup_items(task)
        if task and task.cancelled.is_set():
            return {"cancelled": True}
        plan = {"created_at": utc_now(), "items": items}
        self.state.set(CLEANUP_PLAN, json.dumps(plan))
        return plan

    def cleanup_saved(self) -> dict:
        return json.loads(self.state.get(CLEANUP_PLAN) or '{"items": []}')

    def cleanup_apply(self, media_keys: list[str], task=None) -> dict:
        """Tidy away the chosen items from the last plan, unless something about them changed since."""
        plan = self.cleanup_saved()
        chosen = [item for item in plan["items"] if item["media_key"] in set(media_keys)]
        if not chosen:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Nothing selected; review the clean-up list again")
        self.library._require_online()
        # The list can be days old. A newer Final may not have reached Google Photos, or the choice changed.
        current = {
            (item["media_key"], item["sha256"], item["action"])
            for item in self._cleanup_items(task, {item["photo_id"] for item in chosen})
        }
        report = {"trash": 0, "archive": 0, "reject": 0}
        if task and task.cancelled.is_set():
            return report
        if any((item["media_key"], item["sha256"], item["action"]) not in current for item in chosen):
            raise KiraError(HTTPStatus.CONFLICT, "Some photos changed. Find copies again.")
        done: set[str] = set()
        for action in report:
            group = [item for item in chosen if item["action"] == action]
            for start in range(0, len(group), CLEANUP_BATCH):
                if task and task.cancelled.is_set():
                    break
                batch = group[start : start + CLEANUP_BATCH]
                if task:
                    task.progress(len(done), len(chosen), f"Tidying {len(batch)} photos")
                self._tidy(action, batch)
                report[action] += len(batch)
                done.update(item["media_key"] for item in batch)
                left = [item for item in plan["items"] if item["media_key"] not in done]
                self.state.set(CLEANUP_PLAN, json.dumps({**plan, "items": left}))
        return report

    def _tidy(self, action: str, batch: list[dict]) -> None:
        keys = [(item["media_key"],) for item in batch]
        if action == "trash":
            self.web.trash(batch)
            # Without this a later Sync Finals would still count the edit as uploaded.
            for table in ("gphotos", "gphotos_uploads"):
                self.state.executemany(f"DELETE FROM {table} WHERE sha256=?", [(item["sha256"],) for item in batch])
            self.state.executemany("DELETE FROM gp_items WHERE media_key=?", keys)
            return
        if action == "reject":
            self.web.organize([item["media_key"] for item in batch], REJECTS_ALBUM)
        else:
            self.web.archive(batch)
        now = utc_now()
        self.state.executemany(
            "INSERT OR REPLACE INTO gphotos VALUES (?,'present',?,?,1,'lookup',?)",
            [(item["sha256"], item["media_key"], item["dedup_key"], now) for item in batch],
        )
        self.state.executemany("UPDATE gp_items SET archived=1 WHERE media_key=?", keys)

    def organize_import(self, keys: list[str], album_title: str, cancelled) -> dict:
        """Add imported items to the shoot's album in Google Photos and archive them there."""
        outcome = {"album": album_title, "archived": 0, "error": None}
        try:
            keys = list(dict.fromkeys(keys))
            for start in range(0, len(keys), GooglePhotosWebService.MAX_MEDIA_ITEMS):
                if cancelled.is_set():
                    break
                batch = keys[start : start + GooglePhotosWebService.MAX_MEDIA_ITEMS]
                self.web.organize(batch, album_title)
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
        entries, skipped = self._eligible_finals() if self.library.root else ([], [])
        pending, waiting = self._upload_plan(entries)
        return {
            "upload_connected": auth["photos"],
            "web_signed_in": bool(web["connected"]),
            "web": web,
            "ipad_archive": self.ipad_archive_enabled(web.get("account")),
            "ipad_auto_backup": self.library.ipad_auto_backup,
            "waiting_for_ipad": len(waiting),
            "pending_finals": len(pending),
            "skipped_finals": len(skipped),
            "last_check": self.state.get("gphotos_last_check"),
            "phone_not_in_photos": len(self.phone_not_backed_up()) if self.library.root else 0,
        }


def _same_ipad_export(old: Path, old_sha: str, new: Path, new_sha: str) -> bool:
    """Check actual file bytes and color as well as composition before hiding a smaller export."""

    def preview(path, digest):
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError("File changed")
        with Image.open(BytesIO(raw)) as image:
            ratio = image.width / image.height
            image.draft("RGB", (256, 256))
            return ratio, ImageOps.exif_transpose(image).convert("RGB").resize((128, 128), Image.Resampling.LANCZOS)

    try:
        a, left = preview(old, old_sha)
        b, right = preview(new, new_sha)
    except (OSError, ValueError):
        return False
    # Allow rounding on resize and small JPEG differences, but skip crops and color changes.
    diff = ImageStat.Stat(ImageChops.difference(left, right))
    return abs(a / b - 1) < 0.002 and max(diff.mean) <= 4 and max(diff.rms) <= 6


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
