"""Google Drive backup: a one-way, never-overwriting mirror of the library folders.

Drive holds exact bytes of everything Kira keeps, except phone photos that Google
Photos has already been confirmed to hold (their cloud home is Photos). Rules:

* Every upload is verified against Drive's own SHA-256 of the stored bytes.
* A file that changed locally is uploaded as a new Drive file; the old one is
  renamed with a timestamp, never replaced.
* A file that disappears locally is never deleted from Drive. It can be restored.
* A file that only moved (for example into ``_rejects``) is moved on Drive too.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from typing import NamedTuple
from urllib.parse import quote, urlencode

from . import http_pool
from .errors import KiraError
from .google_auth import (
    DRIVE_SCOPE,
    GoogleAuth,
    GoogleError,
    error_message,
    request_json,
    send_bytes,
    send_file,
    upload_with_retries,
)
from .library import MANIFEST_NAME, Library
from .media import sha256_file, utc_now

DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER_MIME = "application/vnd.google-apps.folder"
ROOT_FOLDER_NAME = "Kira Library"
PHONE_ROLES = {"original", "live"}
DRIVE_UPLOAD_WORKERS = 8
DRIVE_DOWNLOAD_WORKERS = 12
MULTIPART_MAX_BYTES = 5 * 1024 * 1024
RESUMABLE_CHUNK_SIZE = 16 * 1024 * 1024
UPLOAD_FIELDS = "id,sha256Checksum,size"
DB_FLUSH_EVERY = 25
RESTORE_SAVE_EVERY = 50


class _Work(NamedTuple):
    """One file to bring up to date on Drive: moved from ``moved_from`` or uploaded (renaming ``previous_id``)."""

    relative: str
    path: Path
    digest: str
    moved_from: tuple[str, str] | None  # (file_id, old relative path)
    previous_id: str | None


def _changed_locally() -> KiraError:
    return KiraError(HTTPStatus.CONFLICT, "changed since Kira last checked it; rescan the shoot")


class DriveBackup:
    def __init__(self, library: Library, auth: GoogleAuth) -> None:
        self.library = library
        self.auth = auth
        self.state = library.state
        self._folder_lock = threading.Lock()
        self._folder_cache: dict[str, str] = {}

    # -- Planning -------------------------------------------------------------------

    def _in_photos(self, digest: str) -> bool:
        rows = self.library.state.execute("SELECT state FROM gphotos WHERE sha256=?", (digest,))
        return bool(rows) and rows[0]["state"] == "present"

    def wanted(self) -> dict[str, tuple[Path, str]]:
        """Every file that should be on Drive: relative path -> (local path, sha256)."""
        wanted: dict[str, tuple[Path, str]] = {}
        with self.library.lock:
            for shoot, photo, record in self.library.all_files():
                phone = photo.get("origin") == "phone" and record["role"] in PHONE_ROLES
                if phone and self._in_photos(record["sha256"]):
                    continue
                if record["role"] == "loose":
                    continue
                path = self.library.file_path(shoot, photo, record)
                wanted[self.library.relative_path(shoot, photo, record)] = (path, record["sha256"])
            for shoot in self.library.shoots.values():
                for record in shoot.get("loose", []):
                    if not record.get("missing"):
                        path = shoot["path"] / record["name"]
                        wanted[path.relative_to(self.library.root).as_posix()] = (path, record["sha256"])
        return wanted

    def status(self) -> dict:
        auth = self.auth.status()
        if not self.library.root:
            return {"connected": auth["drive"], "pending": 0, "backed_up": 0, "last_run": ""}
        wanted = self.wanted()
        stored = {row["relative_path"]: row["sha256"] for row in self.state.execute("SELECT * FROM drive_files")}
        pending = [path for path, (_, digest) in wanted.items() if stored.get(path) != digest]
        return {
            "connected": auth["drive"],
            "pending": len(pending),
            "pending_bytes": sum(_size(wanted[path][0]) for path in pending),
            "backed_up": len(wanted) - len(pending),
            "last_run": self.state.get("drive_last_run"),
            "last_error": self.state.get("drive_last_error"),
        }

    # -- Drive calls ----------------------------------------------------------------

    def _token(self) -> str:
        return self.auth.access_token(DRIVE_SCOPE)

    def _folder(self, relative: str) -> str:
        """The Drive folder id for a library-relative folder, created on demand."""
        key = relative.strip("/")
        cached = self._folder_cache.get(key)
        if cached:
            return cached
        with self._folder_lock:
            return self._folder_locked(key)

    def _folder_locked(self, key: str) -> str:
        if key in self._folder_cache:
            return self._folder_cache[key]
        rows = self.state.execute("SELECT folder_id FROM drive_folders WHERE relative_path=?", (key,))
        if rows:
            folder_id = rows[0]["folder_id"]
        else:
            if key:
                parent, name = self._folder_locked(_parent(key)), PurePosixPath(key).name
            else:
                parent, name = None, ROOT_FOLDER_NAME
            metadata = {"name": name, "mimeType": FOLDER_MIME}
            if parent:
                metadata["parents"] = [parent]
            created = request_json(f"{DRIVE_API}/files?fields=id", method="POST", token=self._token(), payload=metadata)
            folder_id = created["id"]
            self.state.execute("INSERT OR REPLACE INTO drive_folders VALUES (?,?)", (key, folder_id))
        self._folder_cache[key] = folder_id
        return folder_id

    def _verify_root(self) -> None:
        """Forget cached folder ids if the Kira folder was deleted on Drive."""
        rows = self.state.execute("SELECT folder_id FROM drive_folders WHERE relative_path=''")
        if not rows:
            return
        try:
            meta = request_json(
                f"{DRIVE_API}/files/{rows[0]['folder_id']}?fields=id,trashed", token=self._token(), timeout=30
            )
            if not meta.get("trashed"):
                return
        except GoogleError as exc:
            if "not found" not in str(exc).casefold():
                raise
        with self._folder_lock:
            self._folder_cache.clear()
        self.state.execute("DELETE FROM drive_folders")
        self.state.execute("DELETE FROM drive_files")

    def _verify_uploaded(self, stored: dict, name: str, digest: str) -> str:
        file_id = stored["id"]
        checksum = str(stored.get("sha256Checksum", "")).lower()
        if not checksum:
            fetched = request_json(f"{DRIVE_API}/files/{file_id}?fields={UPLOAD_FIELDS}", token=self._token())
            checksum = str(fetched.get("sha256Checksum", "")).lower()
        if checksum != digest:
            raise GoogleError(f"Drive's copy of {name} does not match the local file")
        return file_id

    def _upload_multipart(self, data: bytes, name: str, parent: str, digest: str) -> str:
        """One request carrying metadata and bytes: the cheapest path for small files."""
        boundary = f"kira-{uuid.uuid4().hex}"
        metadata = json.dumps({"name": name, "parents": [parent]}, separators=(",", ":")).encode("utf-8")
        body = b"".join(
            (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode("ascii"),
                metadata,
                f"\r\n--{boundary}\r\nContent-Type: application/octet-stream\r\n\r\n".encode("ascii"),
                data,
                f"\r\n--{boundary}--\r\n".encode("ascii"),
            )
        )
        _, _, reply = upload_with_retries(
            lambda: send_bytes(
                f"{DRIVE_UPLOAD}?uploadType=multipart&fields={UPLOAD_FIELDS}",
                body,
                {"Authorization": f"Bearer {self._token()}", "Content-Type": f"multipart/related; boundary={boundary}"},
            )
        )
        return self._verify_uploaded(json.loads(reply), name, digest)

    def _upload_resumable(self, path: Path, size: int, name: str, parent: str, digest: str) -> str:
        """Chunked upload that hashes as it reads, refusing to finish if the file changed mid-way."""
        metadata = json.dumps({"name": name, "parents": [parent]}, separators=(",", ":")).encode("utf-8")
        _, headers, _ = upload_with_retries(
            lambda: send_bytes(
                f"{DRIVE_UPLOAD}?uploadType=resumable&fields={UPLOAD_FIELDS}",
                metadata,
                {
                    "Authorization": f"Bearer {self._token()}",
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-Upload-Content-Length": str(size),
                },
                timeout=60,
            )
        )
        session = headers.get("location")
        if not session:
            raise GoogleError(f"Google Drive did not start an upload session for {name}")
        running = hashlib.sha256()
        offset = 0
        with path.open("rb") as source:
            while chunk := source.read(RESUMABLE_CHUNK_SIZE):
                running.update(chunk)
                end = offset + len(chunk) - 1
                last = end + 1 >= size
                if last and running.hexdigest() != digest:
                    raise _changed_locally()
                chunk_headers = {
                    "Content-Type": "application/octet-stream",
                    "Content-Range": f"bytes {offset}-{end}/{size}",
                }
                _, _, reply = upload_with_retries(
                    lambda chunk=chunk, chunk_headers=chunk_headers: send_bytes(
                        session, chunk, chunk_headers, method="PUT"
                    ),
                    accept=frozenset({200, 201}) if last else frozenset({308}),
                )
                if last:
                    return self._verify_uploaded(json.loads(reply), name, digest)
                offset = end + 1
        raise _changed_locally()  # the file shrank since it was planned

    def _upload(self, path: Path, name: str, parent: str, digest: str) -> str:
        """Upload ``path`` as a new Drive file, verifying both the local bytes and Drive's copy against ``digest``."""
        size = path.stat().st_size
        if size > MULTIPART_MAX_BYTES:
            return self._upload_resumable(path, size, name, parent, digest)
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise _changed_locally()
        return self._upload_multipart(data, name, parent, digest)

    def _rename_old(self, file_id: str, name: str) -> None:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = PurePosixPath(name)
        request_json(
            f"{DRIVE_API}/files/{file_id}?fields=id",
            method="PATCH",
            token=self._token(),
            payload={"name": f"{path.stem}.{stamp}{path.suffix}"},
        )

    def _move(self, file_id: str, old: str, new: str) -> None:
        query = urlencode(
            {"addParents": self._folder(_parent(new)), "removeParents": self._folder(_parent(old)), "fields": "id"}
        )
        request_json(
            f"{DRIVE_API}/files/{file_id}?{query}",
            method="PATCH",
            token=self._token(),
            payload={"name": PurePosixPath(new).name},
        )

    # -- Backup ---------------------------------------------------------------------

    def backup(self, task=None) -> dict:
        """Bring Drive up to date with the library. Safe to stop and run again at any time."""
        root = self.library._require_online()
        self.library.flush()
        self._verify_root()
        wanted = self.wanted()
        manifests = {
            shoot["path"].joinpath(MANIFEST_NAME).relative_to(root).as_posix(): shoot["path"] / MANIFEST_NAME
            for shoot in self.library.shoots.values()
            if (shoot["path"] / MANIFEST_NAME).exists()
        }
        stored = {row["relative_path"]: dict(row) for row in self.state.execute("SELECT * FROM drive_files")}
        by_sha: dict[str, list[str]] = {}
        for relative, row in stored.items():
            by_sha.setdefault(row["sha256"], []).append(relative)
        todo = sorted(
            relative for relative, (_, digest) in wanted.items() if stored.get(relative, {}).get("sha256") != digest
        )
        report = {"uploaded": 0, "moved": 0, "manifests": 0, "failed": [], "skipped_phone": 0}
        total = len(todo) + len(manifests)
        self.state.set("drive_last_error", "")

        # Plan moves vs uploads up front so worker threads never mutate shared lookup maps.
        work: list[_Work] = []
        folders = {_parent(relative) for relative in manifests}
        for relative in todo:
            path, digest = wanted[relative]
            folders.add(_parent(relative))
            moved_from = next((old for old in by_sha.get(digest, []) if old not in wanted and old in stored), None)
            if moved_from:
                by_sha[digest].remove(moved_from)
                folders.add(_parent(moved_from))
                work.append(_Work(relative, path, digest, (stored.pop(moved_from)["file_id"], moved_from), None))
            else:
                previous = stored.get(relative)
                work.append(_Work(relative, path, digest, None, previous["file_id"] if previous else None))

        fatal = threading.Event()

        def stopped() -> bool:
            return bool(task and task.cancelled.is_set()) or fatal.is_set()

        # Create folders parent-first on one thread so Drive never gets two folders with the same name.
        for folder in sorted(folders):
            if stopped():
                break
            self._folder(folder)

        upserts: list[tuple[str, str, str, str]] = []
        deletes: list[tuple[str]] = []
        completed = 0

        def flush_db() -> None:
            with self.state.lock, self.state.connection as db:
                db.executemany("DELETE FROM drive_files WHERE relative_path=?", deletes)
                db.executemany("INSERT OR REPLACE INTO drive_files VALUES (?,?,?,?)", upserts)
            deletes.clear()
            upserts.clear()

        def sync(item: _Work) -> tuple[str, str] | None:
            """Move or upload one file on a worker thread; returns (report key, Drive file id)."""
            if stopped():
                return None
            if not item.path.is_file():
                raise KiraError(HTTPStatus.NOT_FOUND, "missing on the library drive")
            if item.moved_from:
                if sha256_file(item.path) != item.digest:
                    raise _changed_locally()
                file_id, old = item.moved_from
                self._move(file_id, old, item.relative)
                return "moved", file_id
            if item.previous_id:
                self._rename_old(item.previous_id, item.relative)
            name, parent = PurePosixPath(item.relative).name, self._folder(_parent(item.relative))
            return "uploaded", self._upload(item.path, name, parent, item.digest)

        def advance(relative: str) -> None:
            nonlocal completed
            completed += 1
            if task:
                task.progress(completed, total, relative)

        workers = min(DRIVE_UPLOAD_WORKERS, max(1, len(work), len(manifests)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="kira-drive-ul") as pool:
            futures = {pool.submit(sync, item): item for item in work}
            for future in as_completed(futures):
                item = futures[future]
                try:
                    outcome = future.result()
                except (GoogleError, KiraError, OSError) as exc:
                    message = getattr(exc, "message", str(exc))
                    report["failed"].append({"file": item.relative, "error": message})
                    self.state.set("drive_last_error", f"{item.relative}: {message}")
                    if isinstance(exc, GoogleError) and _fatal(message):
                        fatal.set()
                else:
                    if outcome:
                        kind, file_id = outcome
                        if item.moved_from:
                            deletes.append((item.moved_from[1],))
                        upserts.append((item.relative, file_id, item.digest, utc_now()))
                        report[kind] += 1
                        if len(upserts) >= DB_FLUSH_EVERY:
                            flush_db()
                advance(item.relative)
            flush_db()

            if not stopped():
                manifest_jobs = {
                    pool.submit(self._sync_manifest, relative, path): relative for relative, path in manifests.items()
                }
                for future in as_completed(manifest_jobs):
                    relative = manifest_jobs[future]
                    try:
                        future.result()
                        report["manifests"] += 1
                    except (GoogleError, OSError) as exc:
                        report["failed"].append({"file": relative, "error": str(exc)})
                    advance(relative)

        if task:
            task.progress(total, total, "")
        self.state.set("drive_last_run", utc_now())
        return report

    def _sync_manifest(self, relative: str, path: Path) -> None:
        """Manifests are Kira's own bookkeeping, so they are updated in place on Drive."""
        digest = sha256_file(path)
        rows = self.state.execute("SELECT * FROM drive_files WHERE relative_path=?", (relative,))
        if rows and rows[0]["sha256"] == digest:
            return
        if rows:
            status, _, body = send_file(
                f"{DRIVE_UPLOAD}/{rows[0]['file_id']}?uploadType=media&fields=id",
                path,
                {"Authorization": f"Bearer {self._token()}", "Content-Type": "application/json"},
                method="PATCH",
            )
            if status == 404:
                self.state.execute("DELETE FROM drive_files WHERE relative_path=?", (relative,))
                return self._sync_manifest(relative, path)
            if status not in {200, 201}:
                raise GoogleError(error_message(body, status))
            file_id = rows[0]["file_id"]
        else:
            file_id = self._upload(path, MANIFEST_NAME, self._folder(_parent(relative)), digest)
        self.state.execute(
            "INSERT OR REPLACE INTO drive_files VALUES (?,?,?,?)", (relative, file_id, digest, utc_now())
        )

    # -- Restore --------------------------------------------------------------------

    def missing(self) -> list[dict]:
        """Tracked files gone from the library drive that Drive can put back."""
        found = []
        with self.library.lock:
            for shoot in self.library.shoots.values():
                for photo in shoot["photos"].values():
                    for record in photo["files"]:
                        if not record.get("missing"):
                            continue
                        rows = self.state.execute(
                            "SELECT file_id FROM drive_files WHERE sha256=? LIMIT 1", (record["sha256"],)
                        )
                        found.append(
                            {
                                "shoot_id": shoot["id"],
                                "photo_id": photo["id"],
                                "name": record["name"],
                                "restorable": bool(rows),
                            }
                        )
        return found

    def restore(self, task=None) -> dict:
        self.library._require_online()
        items = [item for item in self.missing() if item["restorable"]]
        report = {"restored": 0, "failed": []}
        if not items:
            return report

        cancelled = task.cancelled if task else None

        def is_cancelled() -> bool:
            return bool(cancelled and cancelled.is_set())

        def fetch(item: dict) -> tuple[Path, str]:
            """Download one file from Drive into staging, hashing it on the worker thread."""
            if is_cancelled():
                raise GoogleError("Restore cancelled")
            _, photo = self.library.photo(item["shoot_id"], item["photo_id"])
            record = self.library.file_record(photo, item["name"])
            rows = self.state.execute("SELECT file_id FROM drive_files WHERE sha256=? LIMIT 1", (record["sha256"],))
            staged = self.library.staging_path(item["name"])
            try:
                digest = self._download(
                    rows[0]["file_id"], staged, expected_size=record.get("size") or None, cancelled=cancelled
                )
            except BaseException:
                staged.unlink(missing_ok=True)
                raise
            return staged, digest

        pending: set = set()
        try:
            with ThreadPoolExecutor(
                max_workers=min(DRIVE_DOWNLOAD_WORKERS, len(items)), thread_name_prefix="kira-drive-dl"
            ) as pool:
                futures = {pool.submit(fetch, item): item for item in items}
                pending.update(futures)
                for done, future in enumerate(as_completed(futures)):
                    pending.discard(future)
                    item = futures[future]
                    if task:
                        task.progress(done, len(items), item["name"])
                    staged = None
                    try:
                        staged, digest = future.result()
                        if not is_cancelled():
                            # The worker already hashed the download; restore_file only compares digests.
                            self.library.restore_file(
                                item["shoot_id"], item["photo_id"], item["name"], staged, digest=digest, save=False
                            )
                            report["restored"] += 1
                            if report["restored"] % RESTORE_SAVE_EVERY == 0:
                                self.library.flush()
                    except (GoogleError, KiraError, OSError) as exc:
                        if not is_cancelled():
                            report["failed"].append({"file": item["name"], "error": getattr(exc, "message", str(exc))})
                    finally:
                        if staged is not None:
                            staged.unlink(missing_ok=True)
                    if is_cancelled():
                        for other in pending:
                            other.cancel()
                        break
        finally:
            # Downloads that were already running when the restore stopped still left staged copies.
            for future in pending:
                if not future.cancelled() and future.exception() is None:
                    future.result()[0].unlink(missing_ok=True)
            self.library.flush()
        if task:
            task.progress(len(items), len(items), "")
        return report

    def _download(
        self,
        file_id: str,
        destination: Path,
        *,
        expected_size: int | None = None,
        cancelled: threading.Event | None = None,
    ) -> str:
        """Download a Drive file into ``destination`` and return its SHA-256."""

        def validate(response) -> None:
            if response.status_code >= 400:
                raise GoogleError(error_message(response.content, response.status_code), response.status_code)

        try:
            return http_pool.download_file(
                f"{DRIVE_API}/files/{quote(file_id)}?alt=media",
                destination,
                headers={"Authorization": f"Bearer {self._token()}"},
                expected_size=expected_size,
                timeout=(15, 300),
                cancelled=cancelled,
                validate_response=validate,
                write_lock=self.library._stage_write_lock,
            ).sha256
        except GoogleError:
            raise
        except InterruptedError as exc:
            raise GoogleError("Restore cancelled") from exc
        except Exception as exc:
            raise GoogleError(f"Could not reach Google Drive: {exc}") from exc


def _parent(relative: str) -> str:
    parent = str(PurePosixPath(relative).parent)
    return "" if parent == "." else parent


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _fatal(message: str) -> bool:
    lowered = message.casefold()
    return any(word in lowered for word in ("connect", "quota", "storage", "reconnect", "expired", "reach google"))
