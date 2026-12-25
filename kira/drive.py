"""Verified per-shoot ZIP backup and restore, including legacy individual Drive files."""

from __future__ import annotations

import hashlib
import json
import shutil
import threading
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from http import HTTPStatus
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlencode

from . import archives, http_pool
from .errors import KiraError
from .google_auth import (
    DRIVE_SCOPE,
    GoogleAuth,
    GoogleError,
    error_message,
    request_json,
    send_bytes,
    upload_with_retries,
)
from .library import Library
from .media import sha256_file, utc_now
from .tasks import ordered_parallel

DRIVE_API = "https://www.googleapis.com/drive/v3"
DRIVE_UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
FOLDER_MIME = "application/vnd.google-apps.folder"
ROOT_FOLDER_NAME = "Kira Library"
DRIVE_DOWNLOAD_WORKERS = 12
CHECK_WORKERS = 8
MULTIPART_MAX_BYTES = 5 * 1024 * 1024
RESUMABLE_CHUNK_SIZE = 16 * 1024 * 1024
UPLOAD_FIELDS = "id,sha256Checksum,size"
RESTORE_SAVE_EVERY = 50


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

    def _plan(self) -> list[archives.Archive]:
        """One ZIP per shoot: the Final of each edited photo and its original, RAW as well as JPEG."""
        return archives.plan(self.library, raws=True)

    def _stored(self) -> dict[str, dict]:
        return {row["shoot_id"]: dict(row) for row in self.state.execute("SELECT * FROM drive_archives")}

    def status(self) -> dict:
        plans = self._plan()
        stored = self._stored()
        pending = [a for a in plans if stored.get(a.shoot_id, {}).get("fingerprint") != a.fingerprint]
        return {
            "connected": self.auth.status()["drive"],
            "pending": len(pending),
            "pending_bytes": sum(a.size for a in pending),
            "backed_up": len(plans) - len(pending),
            "finals": sum(m.name.startswith("Finals/") for a in plans for m in a.members),
            "unedited": sum(m.name.startswith("Unedited/") for a in plans for m in a.members),
            "total_bytes": sum(a.size for a in plans),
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
        self.state.execute("DELETE FROM drive_archives")
        self.state.execute("DELETE FROM drive_members")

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
        metadata = json.dumps(
            {"name": name, "parents": [parent], "mimeType": "application/zip"}, separators=(",", ":")
        ).encode("utf-8")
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

    def _upload_resumable(
        self, path: Path, size: int, name: str, parent: str, digest: str, previous: dict | None = None, task=None
    ) -> str:
        """Start a new Drive file or update the existing ZIP in place."""
        fields = {"name": name, "mimeType": "application/zip"}
        endpoint = DRIVE_UPLOAD
        params = {"uploadType": "resumable", "fields": UPLOAD_FIELDS}
        if previous:
            endpoint += "/" + previous["file_id"]
            old_folder = _parent(previous["relative_path"])
            if self._folder(old_folder) != parent:
                params.update(addParents=parent, removeParents=self._folder(old_folder))
        else:
            fields["parents"] = [parent]
        metadata = json.dumps(fields).encode()
        _, headers, _ = upload_with_retries(
            lambda: send_bytes(
                f"{endpoint}?{urlencode(params)}",
                metadata,
                {
                    "Authorization": f"Bearer {self._token()}",
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-Upload-Content-Length": str(size),
                },
                method="PATCH" if previous else "POST",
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
                if task:
                    if task.cancelled.is_set():
                        raise InterruptedError("Backup cancelled")  # Drive keeps the previous ZIP
                    task.current = f"{name}: {offset / 1e6:.0f} of {size / 1e6:.0f} MB"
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

    def _upload(self, path: Path, name: str, parent: str, digest: str, task=None) -> str:
        """Upload ``path`` as a new Drive file, verifying both the local bytes and Drive's copy against ``digest``."""
        size = path.stat().st_size
        if size > MULTIPART_MAX_BYTES:
            return self._upload_resumable(path, size, name, parent, digest, task=task)
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise _changed_locally()
        return self._upload_multipart(data, name, parent, digest)

    # -- Backup ---------------------------------------------------------------------

    def _check_remote(self, previous: dict) -> bool:
        """A deleted ZIP no longer counts. Never overwrite a ZIP edited outside Kira."""
        try:
            remote = request_json(
                f"{DRIVE_API}/files/{previous['file_id']}?fields=trashed,sha256Checksum", token=self._token()
            )
        except GoogleError as exc:
            if exc.status != 404:
                raise
            remote = {"trashed": True}
        if not remote.get("trashed"):
            if not remote.get("sha256Checksum"):
                raise GoogleError("Drive did not return a ZIP checksum. Try again later.")
            if remote["sha256Checksum"] == previous["sha256"]:
                return True
        with self.state.lock, self.state.connection as db:
            db.execute("DELETE FROM drive_members WHERE shoot_id=?", (previous["shoot_id"],))
            db.execute("DELETE FROM drive_archives WHERE shoot_id=?", (previous["shoot_id"],))
        return False

    def check(self, task=None) -> dict:
        """Ask Drive whether it still holds every ZIP as Kira left it. One that is gone counts as pending again."""
        self._verify_root()
        stored = list(self._stored().values())
        gone = 0
        for index, (previous, kept, error) in enumerate(
            ordered_parallel(stored, self._check_remote, CHECK_WORKERS, task.cancelled if task else None), 1
        ):
            if error:
                raise error
            gone += not kept
            if task:
                task.progress(index, len(stored), previous["relative_path"])
        return {"checked": len(stored), "gone": gone}

    def _save_archive(self, archive: archives.Archive, file_id: str, digest: str) -> None:
        with self.state.lock, self.state.connection as db:
            db.execute("DELETE FROM drive_members WHERE shoot_id=?", (archive.shoot_id,))
            db.execute(
                "INSERT OR REPLACE INTO drive_archives VALUES (?,?,?,?,?,?)",
                (archive.shoot_id, file_id, archive.relative, archive.fingerprint, digest, utc_now()),
            )
            db.executemany(
                "INSERT INTO drive_members VALUES (?,?,?)",
                [(archive.shoot_id, m.name, m.digest) for m in archive.members],
            )

    def backup(self, task=None) -> dict:
        self.library._require_online()
        self.library.flush()
        self._verify_root()
        plans = self._plan()
        stored = self._stored()
        report = {"uploaded": 0, "updated": 0, "unchanged": 0, "failed": []}
        self.state.set("drive_last_error", "")
        # Stage one ZIP at a time on the library volume, even for a large initial backup.
        for i, archive in enumerate(plans):
            if task:
                if task.cancelled.is_set():
                    break
                task.progress(i, len(plans), archive.relative)
            staged = self.library.staging_path("backup.zip")
            try:
                previous = stored.get(archive.shoot_id)
                if previous and not self._check_remote(previous):
                    previous = None
                if previous and previous["fingerprint"] == archive.fingerprint:
                    report["unchanged"] += 1
                    continue
                if previous and archive.missing:
                    members = self.state.execute(
                        "SELECT sha256 FROM drive_members WHERE shoot_id=?", (archive.shoot_id,)
                    )
                    if any(row["sha256"] in archive.missing for row in members):
                        raise KiraError(HTTPStatus.CONFLICT, "Restore missing files before updating this ZIP.")
                archive.write(staged, task)
                archive.verify(staged, task)
                digest = sha256_file(staged)
                if task and task.cancelled.is_set():
                    break
                parent = self._folder(_parent(archive.relative))
                name = PurePosixPath(archive.relative).name
                if previous:
                    size = staged.stat().st_size
                    file_id = self._upload_resumable(staged, size, name, parent, digest, previous, task)
                else:
                    file_id = self._upload(staged, name, parent, digest, task)
                self._save_archive(archive, file_id, digest)
                report["updated" if previous else "uploaded"] += 1
            except (GoogleError, KiraError, OSError, zipfile.BadZipFile) as exc:
                if task and task.cancelled.is_set():
                    break
                report["failed"].append({"file": archive.relative, "error": str(exc)})
                self.state.set("drive_last_error", f"{archive.relative}: {exc}")
                if isinstance(exc, GoogleError) and _fatal(str(exc)):
                    break
            finally:
                staged.unlink(missing_ok=True)
        if task and not task.cancelled.is_set():
            task.progress(len(plans), len(plans), "")
        self.state.set("drive_last_run", utc_now())
        return report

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
                            "SELECT * FROM drive_sources WHERE sha256=? LIMIT 1", (record["sha256"],)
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
        report = {"restored": 0, "failed": []}
        groups = {}
        individual = []
        for item in self.missing():
            if not item["restorable"]:
                continue
            _, photo = self.library.photo(item["shoot_id"], item["photo_id"])
            record = self.library.file_record(photo, item["name"])
            rows = self.state.execute("SELECT * FROM drive_sources WHERE sha256=? LIMIT 1", (record["sha256"],))
            if not rows:
                continue
            src = rows[0]
            if src["member"] is None:
                individual.append({**item, "file_id": src["file_id"], "size": record.get("size")})
            else:
                key = (src["file_id"], src["archive_sha"])
                groups.setdefault(key, []).append((item, src["member"]))

        # Download each archive only once. Extract only indexed members into fresh staging paths.
        for i, ((file_id, expected), members) in enumerate(groups.items()):
            if task:
                if task.cancelled.is_set():
                    return report
                task.progress(i, len(groups), members[0][0]["name"])
            path = self.library.staging_path("restore.zip")
            try:
                if self._download(file_id, path, cancelled=task.cancelled if task else None) != expected:
                    raise GoogleError("Downloaded ZIP failed verification")
                with zipfile.ZipFile(path) as archive:
                    for item, member in members:
                        if task and task.cancelled.is_set():
                            return report
                        staged = self.library.staging_path(item["name"])
                        try:
                            with archive.open(member) as src, staged.open("xb") as dest:
                                shutil.copyfileobj(src, dest)
                            self.library.restore_file(
                                item["shoot_id"], item["photo_id"], item["name"], staged, save=False
                            )
                            report["restored"] += 1
                        except (KiraError, KeyError, OSError, zipfile.BadZipFile) as exc:
                            report["failed"].append({"file": item["name"], "error": str(exc)})
                        finally:
                            staged.unlink(missing_ok=True)
            except (GoogleError, OSError, zipfile.BadZipFile) as exc:
                report["failed"].extend({"file": item["name"], "error": str(exc)} for item, _ in members)
            finally:
                path.unlink(missing_ok=True)
                self.library.flush()
        if individual:
            self._restore_individual(individual, report, task)
        elif task:
            task.progress(len(groups), len(groups), "")
        return report

    def _restore_individual(self, items: list[dict], report: dict, task) -> None:
        """Earlier backups stored one Drive file per source file."""
        cancelled = task.cancelled if task else None

        def is_cancelled() -> bool:
            return bool(cancelled and cancelled.is_set())

        def fetch(item: dict) -> tuple[Path, str]:
            """Download one file from Drive into staging, hashing it on the worker thread."""
            if is_cancelled():
                raise GoogleError("Restore cancelled")
            staged = self.library.staging_path(item["name"])
            try:
                digest = self._download(
                    item["file_id"], staged, expected_size=item["size"] or None, cancelled=cancelled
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


def _fatal(message: str) -> bool:
    lowered = message.casefold()
    return any(word in lowered for word in ("connect", "quota", "storage", "reconnect", "expired", "reach google"))
