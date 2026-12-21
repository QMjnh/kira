"""Album and Archive automation through the vendored ``gpwc`` Google Photos web client."""

from __future__ import annotations

import base64
import hashlib
import importlib
import json
import os
import tempfile
import threading
import time
import zipfile
from bisect import bisect_left, bisect_right
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from http.cookiejar import MozillaCookieJar
from pathlib import Path
from urllib.parse import urlsplit

from . import http_pool
from .google_auth import GoogleError, _windows_protect, _windows_unprotect
from .google_signin import GoogleSignInBrowser, GoogleSignInError, find_browser
from .media import CHUNK_COPY_SIZE, atomic_json_write


class GooglePhotosWebError(GoogleError):
    pass


class GooglePhotosWebService:
    """Focused adapter for album assignment and Archive through Google Photos' web client."""

    MAX_COOKIE_BYTES = 5 * 1024 * 1024
    MAX_MEDIA_ITEMS = 500
    MAX_HASHES = 5000
    HASH_BATCH_SIZE = 100
    INFO_BATCH_SIZE = 100
    PRIME_INFO_BATCH = 16
    ZIP_MIN_ITEMS = 16
    ZIP_MAX_ITEMS = 250
    ZIP_POLL_ATTEMPTS = 15
    ZIP_SPOOL_BYTES = 64 * 1024 * 1024  # larger exports spill to a temporary file
    VERIFY_ATTEMPTS = 10
    VERIFY_INTERVAL_SECONDS = 0.5
    # Google retires the __Secure-*PSIDTS cookies every few hours; a browser swaps in fresh ones
    # through RotateCookies. Kira does the same while it runs and saves whatever Google sends back.
    ROTATE_URL = "https://accounts.google.com/RotateCookies"
    ROTATE_EVERY_SECONDS = 10 * 60
    BROWSER_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

    def __init__(
        self, data_root: Path, client_factory: object | None = None, payloads_module: object | None = None
    ) -> None:
        self.root = data_root.resolve()
        self.session_path = self.root / "google-web-session.json"
        self._client_factory = client_factory
        self._payloads_module = payloads_module
        self._signin_lock = threading.RLock()
        self._signin_cancelled = threading.Event()
        self._signin_thread = None
        self._signin_state = {"status": "idle"}
        self._thumbnail_lock = threading.Lock()
        self._media_local = threading.local()
        # gpwc's page data (WIZ_global_data), keyed by (saved sign-in mtime, account index).
        self._wiz_cache: tuple[tuple[int, int], dict] | None = None
        self._cookie_lock = threading.Lock()
        self._rotated_at: float | None = None
        self._keepalive_stop = threading.Event()
        self._keepalive_thread: threading.Thread | None = None
        # Set once Google turns the saved session away, so status stops calling it connected.
        self._session_expired = False

    def status(self) -> dict:
        metadata = self._session_metadata()
        try:
            self._dependency()
            available = True
        except GooglePhotosWebError:
            available = False
        readable = self._session_readable()
        return {
            "available": available,
            "connected": readable and not self._session_expired,
            "expired": readable and self._session_expired,
            "account": metadata.get("account"),
            "account_index": metadata.get("account_index", 0),
            "session_path": str(self.session_path),
            "browser_available": find_browser() is not None,
            "sign_in": self.sign_in_status(),
        }

    def sign_in_status(self) -> dict:
        with self._signin_lock:
            return dict(self._signin_state)

    def start_sign_in(self) -> dict:
        self._dependency()
        if not find_browser():
            raise GooglePhotosWebError("Install Google Chrome or Microsoft Edge to sign in to Google Photos.")
        with self._signin_lock:
            if self._signin_thread and self._signin_thread.is_alive():
                return dict(self._signin_state)
            cancelled = threading.Event()
            self._signin_cancelled = cancelled
            self._signin_state = {"status": "starting"}
            self._signin_thread = threading.Thread(target=self._run_sign_in, args=(cancelled,), daemon=True)
            self._signin_thread.start()
            return dict(self._signin_state)

    def cancel_sign_in(self) -> dict:
        with self._signin_lock:
            self._signin_cancelled.set()
            if self._signin_state["status"] in {"starting", "waiting", "verifying"}:
                self._signin_state = {"status": "cancelled"}
            return dict(self._signin_state)

    def close(self) -> None:
        self.cancel_sign_in()
        self._keepalive_stop.set()
        if self._signin_thread:
            self._signin_thread.join(timeout=10)

    def start_keepalive(self, on_connected=None) -> None:
        """Refresh the saved sign-in in the background so it outlasts Google's short cookie life."""

        def run() -> None:
            while True:
                try:
                    self.refresh_session()
                    if self.verify_session() and on_connected and not self._keepalive_stop.is_set():
                        on_connected()
                except Exception:
                    pass
                if self._keepalive_stop.wait(self.ROTATE_EVERY_SECONDS):
                    return

        if self._keepalive_thread is None:
            self._keepalive_thread = threading.Thread(target=run, name="kira-google-keepalive", daemon=True)
            self._keepalive_thread.start()

    def refresh_session(self, force: bool = False) -> bool:
        """Ask Google for fresh session cookies and save them; True when the saved sign-in changed.

        Runs at most once per ROTATE_EVERY_SECONDS unless forced. Any failure leaves the saved
        session as it was, so a later sign-in check reports the real state.
        """
        if self._client_factory is not None or not self.session_path.exists():
            return False  # an injected client (tests) never talks to Google
        with self._cookie_lock:
            now = time.monotonic()
            if not force and self._rotated_at is not None and now - self._rotated_at < self.ROTATE_EVERY_SECONDS:
                return False
            self._rotated_at = now
        try:
            raw, _ = self._load_session()
            session = self._cookie_session(raw)
            response = session.post(
                self.ROTATE_URL,
                headers={
                    "Content-Type": "application/json",
                    # Google answers 403 unless the call looks like it came from its own sign-in page.
                    "Origin": "https://accounts.google.com",
                    "User-Agent": self.BROWSER_USER_AGENT,
                },
                data='[000,"-0000000000000000000"]',
                timeout=15,
            )
        except Exception:
            return False
        if response.status_code == 401:
            self._session_expired = True
        if response.status_code != 200:
            return False
        return self._save_cookies(session.cookies)

    def verify_session(self) -> bool | None:
        """Load the Photos home page with the saved cookies; False when Google wants a new sign-in.

        None when there is nothing to check or Google could not be reached, leaving the last answer.
        """
        if self._client_factory is not None or not self.session_path.exists():
            return None
        try:
            raw, account_index = self._load_session()
            session = self._cookie_session(raw)
            base = f"/u/{account_index}/" if account_index else "/"
            response = session.get(f"https://photos.google.com{base}", timeout=30)
        except GooglePhotosWebError:
            self._session_expired = True
            return False
        except Exception:
            return None
        self._session_expired = 'data-id="_gd"' not in response.text
        return not self._session_expired

    def _cookie_session(self, raw: bytes) -> object:
        """A pooled cookie session carrying the saved cookies, with no page load."""
        self._dependency()
        with self._temporary_cookie_file(raw) as path:
            jar = MozillaCookieJar(str(path))
            jar.load(ignore_discard=True, ignore_expires=True)
        return http_pool.create_cookie_session(jar)

    def _save_cookies(self, cookies: object) -> bool:
        """Fold cookies Google set during a session back into the saved sign-in.

        Only Google cookies whose value changed are written, so ordinary requests leave the file
        alone. Returns True when something was saved.
        """
        with self._cookie_lock:
            try:
                raw, _ = self._load_session()
                wrapper = json.loads(self.session_path.read_text(encoding="utf-8"))
            except (GooglePhotosWebError, OSError, ValueError):
                return False
            with self._temporary_cookie_file(raw) as path:
                jar = MozillaCookieJar(str(path))
                jar.load(ignore_discard=True, ignore_expires=True)
                saved = {(c.domain.lstrip("."), c.path, c.name): c for c in jar}
                changed = False
                # curl_cffi iterates cookie names, its jar holds the Cookie objects.
                for cookie in getattr(cookies, "jar", cookies):
                    domain = cookie.domain.casefold().lstrip(".")
                    if domain != "google.com" and not domain.endswith(".google.com"):
                        continue
                    key = (domain, cookie.path, cookie.name)
                    previous = saved.get(key)
                    if previous is None or previous.value != cookie.value:
                        if previous is not None:
                            jar.clear(previous.domain, previous.path, previous.name)
                        jar.set_cookie(cookie)
                        saved[key] = cookie
                        changed = True
                if not changed:
                    return False
                jar.save(ignore_discard=True, ignore_expires=True)
                updated = path.read_bytes()
            protected = _windows_protect(updated) if wrapper.get("encrypted") else updated
            wrapper["data"] = base64.b64encode(protected).decode("ascii")
            self._write_session(wrapper)
            return True

    def _run_sign_in(self, cancelled: threading.Event) -> None:
        try:
            with GoogleSignInBrowser(self.root, cancelled) as browser:
                with self._signin_lock:
                    if cancelled.is_set():
                        return
                    self._signin_state = {"status": "waiting"}
                closed = browser.wait_until_closed(time.monotonic() + 900)
                if cancelled.is_set():
                    return
                if not closed:
                    raise GoogleSignInError("Sign-in timed out. Click Sign in to Photos web and try again.")
                with self._signin_lock:
                    self._signin_state = {"status": "verifying"}
                session = browser.session()
            if session is None:
                raise GoogleSignInError(
                    "The window closed before Google sign-in finished. Sign in to Google Photos, then close the window."
                )
            cookies, account_index = session
            raw = self._normalize_cookie_export(json.dumps(cookies).encode("utf-8"))
            try:
                wrapper = self._verified_session(raw, account_index)
            except GooglePhotosWebError as exc:
                raise GoogleSignInError("Signed in, but Google Photos did not accept the session. Try again.") from exc
            with self._signin_lock:
                if cancelled.is_set():
                    return
                self._write_session(wrapper)
                self._signin_state = {"status": "completed"}
        except Exception as exc:
            message = (
                str(exc)
                if isinstance(exc, GoogleSignInError)
                else "The Google sign-in window closed or could not be verified. Try again."
            )
            with self._signin_lock:
                if not cancelled.is_set():
                    self._signin_state = {"status": "failed", "error": message}

    def check(self) -> None:
        """Verify the stored cookie JSON can be decrypted and used."""
        if not self.session_path.exists():
            raise GooglePhotosWebError("Sign in to Google Photos to connect album and Archive automation.")
        with self._client():
            pass

    def _session_readable(self) -> bool:
        if not self.session_path.exists():
            return False
        try:
            self._load_session()
            return True
        except GooglePhotosWebError:
            return False

    def import_session(self, cookies_path: Path, account_index: int = 0) -> dict:
        self.cancel_sign_in()
        try:
            source = cookies_path.expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise GooglePhotosWebError("Cookie file not found") from exc
        if not source.is_file():
            raise GooglePhotosWebError("Cookie path is not a file")
        if account_index < 0 or account_index > 99:
            raise GooglePhotosWebError("Google account index must be between 0 and 99")
        try:
            if source.stat().st_size > self.MAX_COOKIE_BYTES:
                raise GooglePhotosWebError("Cookie file is too large")
            raw = source.read_bytes()
        except GooglePhotosWebError:
            raise
        except OSError as exc:
            raise GooglePhotosWebError(f"Could not read cookie file: {exc}") from exc
        normalized = self._normalize_cookie_export(raw)
        if b"google.com" not in normalized.lower():
            raise GooglePhotosWebError("Cookie file does not contain a Google browser session")

        wrapper = self._verified_session(normalized, account_index)
        with self._signin_lock:
            self._write_session(wrapper)
        return self.status()

    def _verified_session(self, normalized: bytes, account_index: int) -> dict:
        account = ""
        client_factory, _ = self._dependency()
        with self._temporary_cookie_file(normalized) as temporary:
            client = None
            try:
                client = client_factory(temporary, account_index=account_index)
                account = str(getattr(client, "global_data", {}).get("oPEP7c", "")).strip()
            except IndexError as exc:
                raise GooglePhotosWebError("Google Photos cookie export is expired or not signed in") from exc
            except Exception as exc:
                raise GooglePhotosWebError(f"Google Photos web session could not be verified: {exc}") from exc
            finally:
                self._close_client(client)

        protected = _windows_protect(normalized) if os.name == "nt" else normalized
        return {
            "version": 1,
            "encrypted": os.name == "nt",
            "account": account or None,
            "account_index": account_index,
            "data": base64.b64encode(protected).decode("ascii"),
        }

    @staticmethod
    def _normalize_cookie_export(raw: bytes) -> bytes:
        stripped = raw.lstrip()
        if not stripped.startswith((b"{", b"[")):
            return raw

        try:
            parsed = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GooglePhotosWebError("Cookie JSON export is unreadable") from exc
        entries = parsed.get("cookies") if isinstance(parsed, dict) else parsed
        if not isinstance(entries, list):
            raise GooglePhotosWebError("Cookie JSON export must contain a cookies list")

        lines = ["# Netscape HTTP Cookie File", "# Converted privately by Kira; do not edit."]
        google_entries = 0
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            domain = str(entry.get("domain") or entry.get("host") or "").strip()
            normalized_domain = domain.casefold().lstrip(".")
            if normalized_domain != "google.com" and not normalized_domain.endswith(".google.com"):
                continue
            name = str(entry.get("name") or "")
            value = str(entry.get("value") or "")
            path = str(entry.get("path") or "/")
            if not name:
                continue
            if any(character in field for field in (domain, name, value, path) for character in "\t\r\n"):
                raise GooglePhotosWebError("Cookie JSON export contains an unsupported field")
            host_only = bool(entry.get("hostOnly", not domain.startswith(".")))
            include_subdomains = "FALSE" if host_only else "TRUE"
            secure = "TRUE" if bool(entry.get("secure")) else "FALSE"
            expiration = 0
            if not bool(entry.get("session")) and entry.get("expirationDate") is not None:
                try:
                    expiration = max(0, int(float(entry["expirationDate"])))
                except (TypeError, ValueError, OverflowError) as exc:
                    raise GooglePhotosWebError("Cookie JSON export has an invalid expiration") from exc
            stored_domain = f"#HttpOnly_{domain}" if bool(entry.get("httpOnly")) else domain
            lines.append("\t".join((stored_domain, include_subdomains, path, secure, str(expiration), name, value)))
            google_entries += 1
        if not google_entries:
            raise GooglePhotosWebError("Cookie JSON export contains no Google cookies")
        return ("\n".join(lines) + "\n").encode("utf-8")

    def disconnect(self) -> dict:
        with self._signin_lock:
            self.cancel_sign_in()
            self.session_path.unlink(missing_ok=True)
        return self.status()

    def list_albums(self) -> list[dict]:
        with self._client() as (client, payloads):
            albums = self._list_albums(client, payloads)
        return sorted(albums, key=lambda album: (album["title"].casefold(), album["media_key"]))

    def find_remote_matches(self, hashes: list[str]) -> list[dict]:
        requested = list(dict.fromkeys(str(value).strip() for value in hashes if str(value).strip()))
        if not requested:
            return []
        if len(requested) > self.MAX_HASHES:
            raise GooglePhotosWebError(f"Match at most {self.MAX_HASHES} local files at once")
        matches: dict[tuple[str, str], dict] = {}
        with self._client() as (client, payloads):
            for start in range(0, len(requested), self.HASH_BATCH_SIZE):
                batch = requested[start : start + self.HASH_BATCH_SIZE]
                try:
                    response = client.send_api_request(payloads.GetRemoteMatchesByHash(batch))
                    items = getattr(response, "data", None) or []
                except Exception as exc:
                    raise GooglePhotosWebError(f"Could not match local files in Google Photos: {exc}") from exc
                for item in items:
                    content_hash = str(getattr(item, "hash", "") or "")
                    media_key = str(getattr(item, "media_key", "") or "")
                    dedup_key = str(getattr(item, "dedup_key", "") or "")
                    if content_hash in batch and media_key and dedup_key:
                        matches[(content_hash, media_key)] = {"content_hash": content_hash, "media_key": media_key}
        return list(matches.values())

    def _read_batches(self, keys, size, request, progress=None, cancelled=None):
        """Bound parallel metadata RPCs. Each worker reuses one independent web session."""
        if not keys:
            return {}
        starts = iter(range(0, len(keys), size))
        lock = threading.Lock()
        completed = 0

        def worker():
            nonlocal completed
            results = {}
            with self._client() as (client, payloads):
                while not (cancelled and cancelled.is_set()):
                    with lock:
                        start = next(starts, None)
                    if start is None:
                        break
                    batch = keys[start : start + size]
                    results.update(request(client, payloads, batch))
                    if progress:
                        with lock:
                            completed += len(batch)
                            progress(completed, len(keys))
            return results

        workers = min(4, (len(keys) + size - 1) // size)
        if workers == 1:
            return worker()
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="kira-photos-info") as pool:
            futures = [pool.submit(worker) for _ in range(workers)]
            return {key: row for future in futures for key, row in future.result().items()}

    def lookup_hashes(self, hashes: list[str]) -> dict[str, dict]:
        """Which exact files Google Photos holds: content hash -> media key and dedup key."""
        requested = list(dict.fromkeys(value for value in hashes if value))

        def lookup(client, payloads, batch):
            found = {}
            try:
                response = client.send_api_request(payloads.GetRemoteMatchesByHash(batch))
            except Exception as exc:
                raise GooglePhotosWebError(f"Could not look up files in Google Photos: {exc}") from exc
            for item in getattr(response, "data", None) or []:
                content_hash = str(getattr(item, "hash", "") or "")
                media_key = str(getattr(item, "media_key", "") or "")
                dedup_key = str(getattr(item, "dedup_key", "") or "")
                if content_hash in batch and media_key and dedup_key:
                    found[content_hash] = {"media_key": media_key, "dedup_key": dedup_key}
            return found

        return self._read_batches(requested, self.HASH_BATCH_SIZE, lookup)

    def find_by_name_and_time(self, wanted: list[dict]) -> dict[int, dict]:
        """Find library items by original filename and capture time (UTC epoch ms).

        Used when hashes cannot match, e.g. picker downloads that Google stripped of location.
        Returns ``{index into wanted: {media_key, dedup_key}}``; ambiguous entries are left out.
        """
        if not wanted:
            return {}
        # This match can archive a file. A lone reused filename hours away is not enough.
        tolerance_ms = 2000
        times = sorted((entry["time_ms"], index) for index, entry in enumerate(wanted))
        oldest = times[0][0] - tolerance_ms
        candidates: dict[int, list[dict]] = {}
        with self._client() as (client, payloads):
            page_id, timestamp, seen_pages = None, None, set()
            while True:
                try:
                    page = client.send_api_request(
                        payloads.GetLibraryPageByTakenDate(
                            timestamp=timestamp, page_id=page_id, source="both", page_size=500
                        )
                    ).data
                except Exception as exc:
                    raise GooglePhotosWebError(f"Could not scan the Google Photos library: {exc}") from exc
                for item in page.items:
                    taken = self._epoch_ms(item.timestamp)
                    if not item.media_key or taken is None:
                        continue
                    start = bisect_left(times, (taken - tolerance_ms, 0))
                    stop = bisect_right(times, (taken + tolerance_ms, len(wanted)))
                    for _, index in times[start:stop]:
                        candidates.setdefault(index, []).append(
                            {"media_key": str(item.media_key), "dedup_key": str(item.dedup_key or "")}
                        )
                token = (str(page.next_page_id or ""), str(page.last_item_timestamp or ""))
                last = self._epoch_ms(page.last_item_timestamp)
                if not token[0] or (last is not None and last < oldest):
                    break
                if token in seen_pages:
                    raise GooglePhotosWebError("Google Photos repeated a page. Scan incomplete, please retry.")
                seen_pages.add(token)
                page_id, timestamp = page.next_page_id, page.last_item_timestamp

            keys = list(dict.fromkeys(item["media_key"] for items in candidates.values() for item in items))
            # Reuse the timeline client for small selections. Larger sets can read batches concurrently.
            if len(keys) <= self.INFO_BATCH_SIZE:
                details = self._read_details(client, payloads, keys) if keys else {}
        if len(keys) > self.INFO_BATCH_SIZE:
            details = self.media_details(keys)

        found: dict[int, dict] = {}
        for index, items in candidates.items():
            name = wanted[index]["name"].casefold()
            if any(not details.get(item["media_key"], {}).get("file_name") for item in items):
                continue
            same_name = [item for item in items if details[item["media_key"]]["file_name"].casefold() == name]
            if len(same_name) == 1 and same_name[0]["dedup_key"]:
                found[index] = {"media_key": same_name[0]["media_key"], "dedup_key": same_name[0]["dedup_key"]}
        return found

    @staticmethod
    def _epoch_ms(value: object) -> int | None:
        # GetLibraryPageByTakenDate uses milliseconds, including for pre-1970
        # captures. Inferring units by magnitude breaks dates around the epoch.
        try:
            ms = int(value)
            return ms if -62_135_596_800_000 <= ms < 253_402_300_800_000 else None
        except (OverflowError, TypeError, ValueError):
            return None

    def archive(self, items: list[dict]) -> list[str]:
        """Hide items from the Photos timeline (nothing is deleted). Returns confirmed media keys."""
        items = [item for item in items if item.get("media_key") and item.get("dedup_key")][: self.MAX_MEDIA_ITEMS]
        if not items:
            return []
        with self._client() as (client, payloads):
            try:
                client.send_api_request(payloads.SetArchive([item["dedup_key"] for item in items]))
            except Exception as exc:
                raise GooglePhotosWebError(f"Google Photos Archive failed: {exc}") from exc
            keys = [item["media_key"] for item in items]
            self._verify_archive(client, payloads, keys)
            return keys

    def archive_ipad_previews(self, pairs: list[dict], account: str, still_valid) -> list[str]:
        """Recheck both items and archive only the old upload in the same signed-in session."""
        if not pairs or not account:
            return []
        with self._client() as (client, payloads):
            if client.global_data.get("oPEP7c") != account:
                raise GooglePhotosWebError("Google Photos account changed. Check the iPad archive setting.")
            requests = {
                item["media_key"]: payloads.GetItemInfo(item["media_key"])
                for pair in pairs
                for item in (pair["old"], pair["new"])
            }
            responses = client.send_api_request(list(requests.values()))
            by_id = {r.response_id: r.data for r in responses}

            def visible(item):
                key = item["media_key"]
                info = by_id.get(requests[key].payload_id)
                if (
                    info
                    and info.media_key == key
                    and info.dedup_key == item["dedup_key"]
                    and info.is_archived is False
                    and not info.is_partial_upload
                    and not info.trash_timestamp
                    and info.video_duration is None
                    and info.live_photo_duration is None
                    and info.is_original_quality
                ):
                    return info
                return None

            selected = []
            for pair in pairs:
                old, new = visible(pair["old"]), visible(pair["new"])
                if (
                    old
                    and new
                    and old.dedup_key != new.dedup_key
                    and old.is_favorite is False
                    and old.description_full == pair["description"]
                    and old.timestamp is not None
                    and old.timestamp == new.timestamp
                    and 0 < (old.res_width or 0) < (new.res_width or 0)
                    and 0 < (old.res_height or 0) < (new.res_height or 0)
                ):
                    selected.append(pair)
            if not selected or self._keepalive_stop.is_set() or not still_valid(selected):
                return []
            keys = [pair["old"]["media_key"] for pair in selected]
            client.send_api_request(payloads.SetArchive([pair["old"]["dedup_key"] for pair in selected]))
            self._verify_archive(client, payloads, keys)
            return keys

    @classmethod
    def _remote_capture_time(cls, timestamp: object, timezone_offset: object) -> str | None:
        """Google supplies both the UTC instant and the signed offset in milliseconds."""
        ms = cls._epoch_ms(timestamp)
        if ms is None:
            return None
        try:
            offset = int(timezone_offset or 0)
            if abs(offset) > 14 * 3_600_000:
                return None
            captured = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=ms + offset)
            return captured.strftime("%Y:%m:%d %H:%M:%S")
        except (OverflowError, TypeError, ValueError):
            return None

    def library_items(self, progress=None, cancelled: threading.Event | None = None) -> list[dict]:
        """Every item in the Google Photos library, newest first. Metadata only; nothing is downloaded."""
        items: dict[str, dict] = {}
        page_id, timestamp, seen_pages = None, None, set()
        with self._client() as (client, payloads):
            while not (cancelled and cancelled.is_set()):
                try:
                    page = client.send_api_request(
                        payloads.GetLibraryPageByTakenDate(
                            timestamp=timestamp, page_id=page_id, source="both", page_size=500
                        )
                    ).data
                except Exception as exc:
                    raise GooglePhotosWebError(f"Could not scan the Google Photos library: {exc}") from exc
                for item in page.items:
                    media_key = str(item.media_key or "")
                    if not media_key:
                        continue
                    items[media_key] = {
                        "media_key": media_key,
                        "dedup_key": str(item.dedup_key or ""),
                        "taken_ms": self._epoch_ms(item.timestamp),
                        "local_time": self._remote_capture_time(item.timestamp, item.timezone_offset),
                        "thumbnail_url": str(item.thumbnail_url or ""),
                        "width": int(item.res_width or 0),
                        "height": int(item.res_height or 0),
                        "video": item.video_duration is not None,
                        "archived": bool(item.is_archived),
                        "owned": bool(item.is_owned),
                    }
                if progress:
                    progress(len(items))
                token = (str(page.next_page_id or ""), str(page.last_item_timestamp or ""))
                if not token[0]:
                    break
                if token in seen_pages:
                    raise GooglePhotosWebError("Google Photos repeated a page. Scan incomplete, please retry.")
                seen_pages.add(token)
                page_id, timestamp = page.next_page_id, page.last_item_timestamp
        return list(items.values())

    def media_details(
        self, media_keys: list[str], progress=None, cancelled: threading.Event | None = None
    ) -> dict[str, dict]:
        """Original file name, byte size and storage quality of each item, a batch per request."""

        return self._read_batches(media_keys, self.INFO_BATCH_SIZE, self._read_details, progress, cancelled)

    @staticmethod
    def _read_details(client, payloads, batch):
        details = {}
        try:
            response = client.send_api_request(payloads.GetBatchMediaInfo(batch))
        except Exception as exc:
            raise GooglePhotosWebError(f"Could not read Google Photos file details: {exc}") from exc
        for metadata in getattr(response, "data", None) or []:
            key = str(getattr(metadata, "media_key", "") or "")
            if key:
                details[key] = {
                    "file_name": str(getattr(metadata, "file_name", "") or ""),
                    "size": int(getattr(metadata, "size", 0) or 0),
                    "original_quality": bool(getattr(metadata, "is_original_quality", False)),
                }
        return details

    def original_batches(self, items: list[dict], cancelled: threading.Event) -> Iterator[list[tuple[dict, str]]]:
        """Resolve short-lived download URLs in bounded batches. Never use preview URLs."""
        with self._client() as (client, payloads):
            # A small first batch gets downloads started while the larger batches resolve.
            bounds = [0, *range(min(self.PRIME_INFO_BATCH, len(items)), len(items), self.INFO_BATCH_SIZE), len(items)]
            for start, end in zip(bounds, bounds[1:], strict=False):
                if cancelled.is_set():
                    return
                batch = items[start:end]
                requests = [payloads.GetItemInfo(item["media_key"]) for item in batch]
                try:
                    replies = {r.response_id: r.data for r in client.send_api_request(requests)}
                except Exception as exc:
                    raise GooglePhotosWebError(
                        "Could not obtain download links. Check Photos web sign-in and retry."
                    ) from exc
                sources = []
                for item, request in zip(batch, requests, strict=True):
                    info = replies.get(request.payload_id)
                    url = ""
                    if (
                        info
                        and info.media_key == item["media_key"]
                        and info.dedup_key == item["dedup_key"]
                        and not info.trash_timestamp
                    ):
                        url = info.download_original_url or info.download_url or ""
                        # Standalone videos usually have no still-image download links. Google's
                        # video rendition is available from the scanned media base URL.
                        if item.get("video") and not url and item.get("thumbnail_url"):
                            url = item["thumbnail_url"] + "=dv"
                    # iPhone Live Photos have a combined size but separate original and motion URLs.
                    motion = getattr(info, "live_photo_video_download_url", None) if url else None
                    if motion and info.download_original_url and not item.get("video"):
                        sources.append(({**item, "live": True}, url))
                        sources.append(({**item, "motion": True}, motion))
                    else:
                        sources.append((item, url))
                yield sources

    def download_zip_batch(
        self, items: list[dict], staging_fn, cancelled: threading.Event, *, write_lock: threading.Lock | None = None
    ) -> tuple[dict[str, tuple[Path, str]], list[dict]]:
        """Download original-quality photos through Google Photos' bulk ZIP export.

        Each ZIP entry is matched to an item strictly by SHA-1 (``dedup_key``) and byte size, and staged
        at ``staging_fn(item)``. Returns ``({media_key: (staged path, sha256)}, fallback)``; items not
        found in the ZIP (such as Live Photos, whose size includes the video) are in ``fallback`` for
        individual download. Any failure sends the whole batch to ``fallback``, unless cancelled.
        """
        if len(items) < self.ZIP_MIN_ITEMS or cancelled.is_set():
            return {}, list(items)
        try:
            _, payloads = self._dependency()
        except GooglePhotosWebError:
            return {}, list(items)
        if not (hasattr(payloads, "GetDownloadToken") and hasattr(payloads, "CheckDownloadToken")):
            return {}, list(items)

        matched: dict[str, tuple[Path, str]] = {}
        fallback: list[dict] = []
        try:
            with self._client() as (client, payloads):
                for start in range(0, len(items), self.ZIP_MAX_ITEMS):
                    chunk = items[start : start + self.ZIP_MAX_ITEMS]
                    url = self._zip_url(client, payloads, chunk, cancelled)
                    if cancelled.is_set():
                        break
                    with tempfile.SpooledTemporaryFile(max_size=self.ZIP_SPOOL_BYTES) as archive:
                        if not url or not self._fetch_zip(url, archive, cancelled):
                            fallback.extend(chunk)
                            continue
                        fallback.extend(self._extract_zip(archive, chunk, staging_fn, write_lock, matched))
        except Exception:
            for staged, _ in matched.values():
                staged.unlink(missing_ok=True)
            return {}, [] if cancelled.is_set() else list(items)
        return matched, fallback

    def _zip_url(self, client, payloads, items: list[dict], cancelled: threading.Event) -> str:
        """Ask Google to build a ZIP of ``items`` and wait for its download link ("" if it never comes)."""
        reply = client.send_api_request(payloads.GetDownloadToken([item["media_key"] for item in items]))
        data = getattr(reply, "data", None)
        token = data[0] if isinstance(data, list) and data else ""
        if not token:
            return ""
        for attempt in range(self.ZIP_POLL_ATTEMPTS):
            info = getattr(client.send_api_request(payloads.CheckDownloadToken(token)), "data", None)
            url = str(getattr(info, "download_url", "") or "")
            if url or cancelled.wait(min(1.5, 0.25 * (attempt + 1))):
                return url
        return ""

    def _fetch_zip(self, url: str, archive, cancelled: threading.Event) -> bool:
        self._check_media_url(url)
        with self._media_session().get(url, stream=True, timeout=(15, 180)) as response:
            if response.status_code != 200:
                return False
            for part in response.iter_content(CHUNK_COPY_SIZE):
                if cancelled.is_set():
                    raise GooglePhotosWebError("Download cancelled")
                archive.write(part)
        archive.seek(0)
        return True

    @staticmethod
    def _extract_zip(
        archive, items: list[dict], staging_fn, write_lock: threading.Lock | None, matched: dict[str, tuple[Path, str]]
    ) -> list[dict]:
        """Stage every ZIP entry that matches an item into ``matched``; return the unmatched items."""
        by_signature: dict[tuple[str, int], list[dict]] = {}
        for item in items:
            by_signature.setdefault((item["dedup_key"], int(item["size"])), []).append(item)
        with zipfile.ZipFile(archive) as bundle:
            for entry in bundle.infolist():
                if entry.is_dir():
                    continue
                data = bundle.read(entry)
                dedup = base64.urlsafe_b64encode(hashlib.sha1(data).digest()).decode("ascii").rstrip("=")
                candidates = by_signature.get((dedup, len(data)))
                if not candidates:
                    continue
                item = candidates.pop(0)
                staged = staging_fn(item)
                with write_lock or nullcontext():
                    staged.write_bytes(data)
                matched[item["media_key"]] = (staged, hashlib.sha256(data).hexdigest())
        return [item for remaining in by_signature.values() for item in remaining]

    @staticmethod
    def _check_media_url(url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme != "https" or not (parts.hostname or "").endswith((".google.com", ".googleusercontent.com")):
            raise GooglePhotosWebError("Original unavailable or changed. Refresh the Google Photos grid.")

    @contextmanager
    def video_preview(self, base_url: str):
        """Stream only on Play. The browser never receives Google's cookies or media URL."""
        self._check_media_url(base_url)
        self.refresh_session()
        try:
            response = self._media_session().get(base_url + "=dv", stream=True, timeout=(15, 90))
        except Exception as exc:
            raise GooglePhotosWebError("Could not open video preview. Refresh the Google Photos grid.") from exc
        with response:
            mime = response.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if response.status_code != 200 or not mime.startswith("video/"):
                raise GooglePhotosWebError("Google did not return a playable video.")
            length = response.headers.get("Content-Length", "")
            yield mime, int(length) if length.isdigit() else None, response.iter_content(128 * 1024)

    def download_original(
        self, item: dict, url: str, path: Path, cancelled: threading.Event, *, write_lock: threading.Lock | None = None
    ) -> tuple[str, bool]:
        """Stream to staging and return SHA-256 and whether Google's upload hash matches."""
        self._check_media_url(url)
        motion = item.get("motion", False)
        video = bool(item.get("video"))
        expected_type = "video/" if motion or video else "image/"
        # Google may transcode Storage saver videos on demand. The returned length
        # can differ from the size on the timeline, in either direction.
        transcoded = video and not item["original_quality"]
        expected = int(item["size"])
        length = 0
        # Live Photo parts are sized as a pair, so only plain originals can be split into ranges.
        ranged = item["original_quality"] and not item.get("live") and not motion

        def validate(response) -> None:
            nonlocal expected, length
            if response.status_code in (401, 403):
                raise GooglePhotosWebError("Google denied the download. Check Photos web sign-in.")
            mime = response.headers.get("Content-Type", "").split(";")[0].lower()
            if response.status_code not in (200, 206) or not (
                mime.startswith(expected_type) or mime == "application/octet-stream"
            ):
                raise GooglePhotosWebError(f"Google did not return the requested media (HTTP {response.status_code}).")
            if response.status_code == 200:
                length = int(response.headers.get("Content-Length") or 0)
                if transcoded and length:
                    expected = length

        try:
            download = http_pool.download_file(
                url,
                path,
                expected_size=expected if ranged else None,
                max_size=None if transcoded else expected,
                timeout=(15, 90),
                cancelled=cancelled,
                session_getter=self._media_session,
                validate_response=validate,
                compute_sha1=True,
                write_lock=write_lock,
            )
        except GooglePhotosWebError:
            raise
        except InterruptedError as exc:
            raise GooglePhotosWebError("Download cancelled") from exc
        except http_pool.SizeExceeded:
            raise GooglePhotosWebError("Unexpected file size. Scan again before retrying.") from None
        except Exception as exc:
            # Transport errors can include a signed URL. Keep it out of task results.
            raise GooglePhotosWebError(
                "Download interrupted. Check the connection and library drive, then retry."
            ) from exc
        size = download.size
        length = length or int(download.headers.get("content-length") or 0)
        if size > expected:
            raise GooglePhotosWebError("Unexpected file size. Scan again before retrying.")
        if not size or (length and size != length):
            raise GooglePhotosWebError("Incomplete download. Retry this item.")
        if motion:
            return download.sha256, False
        if not item.get("live") and size != expected:
            raise GooglePhotosWebError("Incomplete download. Retry this item.")
        exact = base64.urlsafe_b64encode(download.sha1 or b"").decode().rstrip("=") == item["dedup_key"]
        if transcoded and not exact:
            self._check_video(path)
        # Storage saver may retain the upload hash after recompression.
        if item["original_quality"] and not exact:
            raise GooglePhotosWebError("The downloaded file did not match the original. Scan again before retrying.")
        return download.sha256, exact

    @staticmethod
    def _check_video(path: Path) -> None:
        """For a recompressed file the original hash cannot verify the returned media."""
        try:
            import av
        except ImportError:
            # The desktop app also supports installations without the optional decoder.
            with path.open("rb") as source:
                if source.read(12)[4:8] != b"ftyp":
                    raise GooglePhotosWebError("Cannot verify this video without PyAV.") from None
            return
        try:
            with av.open(str(path)) as container:
                if not container.streams.video or not any(packet.size for packet in container.demux(video=0)):
                    raise ValueError("missing video stream")
        except (OSError, ValueError) as exc:
            raise GooglePhotosWebError("Google returned an unreadable video. Retry this item.") from exc

    def thumbnail(self, url: str, size: int) -> bytes:
        """One of Google's own thumbnails. Google refuses them without the signed-in session."""
        crop = "-c" if size <= 480 else ""
        self.refresh_session()
        try:
            response = self._media_session().get(f"{url}=w{size}-h{size}{crop}", timeout=30)
        except Exception as exc:
            raise GooglePhotosWebError(f"Could not load the Google Photos thumbnail: {exc}") from exc
        if response.status_code in {401, 403}:
            self._session_expired = True
            raise GooglePhotosWebError("Google Photos web session expired; click Sign in to Photos web")
        if response.status_code != 200 or not response.headers.get("Content-Type", "").startswith("image/"):
            raise GooglePhotosWebError(f"Google Photos thumbnail returned HTTP {response.status_code}")
        return response.content

    def _media_session(self) -> object:
        """A thread-local pooled cookie session for media downloads and previews, rebuilt when sign-in changes.

        The full web client loads the Photos home page on every start, far too slow for a grid
        of thumbnails; image links need only the cookies.
        """
        try:
            stamp = self.session_path.stat().st_mtime_ns
        except OSError as exc:
            raise GooglePhotosWebError("Sign in to Photos web to see Google Photos thumbnails") from exc
        cached = getattr(self._media_local, "session", None)
        if cached is None or cached[0] != stamp:
            with self._thumbnail_lock:
                raw, _ = self._load_session()
            session = self._cookie_session(raw)
            self._media_local.session = (stamp, session)
            return session
        return cached[1]

    def ensure_album(self, album_title: str) -> dict:
        """Resolve one exact album once, creating it when it does not exist."""
        title = self._validated_album_title(album_title)
        with self._client() as (client, payloads):
            return self._ensure_album(client, payloads, title)

    @staticmethod
    def _final_members(client, payloads, album: dict) -> dict[str, str]:
        """Map content identities to album-specific item IDs, never library media IDs."""
        members = {}
        seen = set()
        page_id = None
        while True:
            page = client.send_api_request(payloads.GetAlbumPage(album["media_key"], page_id=page_id)).data
            if (
                (page.media_key and page.media_key != album["media_key"])
                or (page.title and page.title != album["title"])
                or page.auth_key
            ):
                raise GooglePhotosWebError("Album identity or sharing changed. Check the album in Google Photos.")
            for item in page.items:
                if not item.dedup_key or not item.media_key or item.dedup_key in members:
                    raise GooglePhotosWebError("Ambiguous album item. No further changes were made.")
                members[item.dedup_key] = item.media_key
            page_id = page.next_page_id
            if not page_id:
                return members
            if page_id in seen:
                raise GooglePhotosWebError("Google Photos returned a repeated album page.")
            seen.add(page_id)

    def sync_final_album(self, title: str, desired: dict[str, str], previous: dict, *, prune: bool) -> dict:
        """Add missing Finals and remove only previously managed memberships from this private album."""
        title = self._validated_album_title(title)
        with self._client() as (client, payloads):
            if previous:
                matches = [a for a in self._list_albums(client, payloads) if a["title"].casefold() == title.casefold()]
                if len(matches) != 1 or matches[0]["shared"] or matches[0]["media_key"] != previous["album"]:
                    raise GooglePhotosWebError(
                        "The managed album is missing, shared or ambiguous. Check Google Photos."
                    )
                album = matches[0]
            else:
                album = self._ensure_album(client, payloads, title, private_only=True)
            managed = set(previous.get("keys", []))
            members = self._final_members(client, payloads, album)
            if not previous and members.keys() - desired.keys():
                raise GooglePhotosWebError("This album already contains other photos. Rename it before syncing.")
            missing = [key for key in desired if key not in members]

            def verify(removed=()):
                for attempt in range(self.VERIFY_ATTEMPTS):
                    current = self._final_members(client, payloads, album)
                    if desired.keys() <= current.keys() and current.keys().isdisjoint(removed):
                        return current
                    if attempt + 1 < self.VERIFY_ATTEMPTS:
                        time.sleep(self.VERIFY_INTERVAL_SECONDS)
                raise GooglePhotosWebError("Google did not confirm the album changes. Sync Finals again.")

            for start in range(0, len(missing), self.MAX_MEDIA_ITEMS):
                batch = [desired[key] for key in missing[start : start + self.MAX_MEDIA_ITEMS]]
                client.send_api_request(payloads.AddItemsToExistingAlbum(batch, album["media_key"]))
            if missing:
                members = verify()
            stale = sorted((managed - desired.keys()) & members.keys()) if prune else []
            for start in range(0, len(stale), self.MAX_MEDIA_ITEMS):
                batch = [members[key] for key in stale[start : start + self.MAX_MEDIA_ITEMS]]
                client.send_api_request(payloads.RemoveItemsFromAlbum(batch))
            if stale:
                verify(stale)
            return {
                "album": album["media_key"],
                "keys": sorted(desired.keys() if prune else managed | desired.keys()),
                "added": len(missing),
                "removed": len(stale),
            }

    def organize(
        self, media_keys: list[str], album_title: str, archive: bool = False, resolved_album: dict | None = None
    ) -> dict:
        keys = list(dict.fromkeys(str(key).strip() for key in media_keys if str(key).strip()))
        title = self._validated_album_title(album_title)
        if not keys:
            raise GooglePhotosWebError("At least one Google media ID is required")
        if len(keys) > self.MAX_MEDIA_ITEMS:
            raise GooglePhotosWebError(f"Organize at most {self.MAX_MEDIA_ITEMS} items at once")

        with self._client() as (client, payloads):
            album = (
                dict(resolved_album)
                if resolved_album
                else self._ensure_album(client, payloads, title, private_only=archive)
            )
            return self._organize_with_client(client, payloads, keys, title, archive, album)

    def _organize_with_client(
        self, client: object, payloads: object, keys: list[str], title: str, archive: bool, album: dict
    ) -> dict:
        if not str(album.get("media_key", "")).strip():
            raise GooglePhotosWebError("Google Photos album ID is missing")
        if str(album.get("title", "")).strip().casefold() != title.casefold():
            raise GooglePhotosWebError("Resolved Google Photos album does not match the requested name")
        info = self._item_info(client, payloads, keys)

        try:
            if album.get("shared"):
                client.send_api_request(payloads.AddItemsToExistingSharedAlbum(keys, album["media_key"]))
            else:
                client.send_api_request(payloads.AddItemsToExistingAlbum(keys, album["media_key"]))
        except Exception as exc:
            raise GooglePhotosWebError(f"Could not add media to the Google Photos album: {exc}") from exc

        verified_items = self._verify_album(client, payloads, keys, album["media_key"])
        if archive:
            try:
                client.send_api_request(payloads.SetArchive([info[key]["dedup_key"] for key in keys]))
            except Exception as exc:
                raise GooglePhotosWebError(f"Media was added to the album, but Archive failed: {exc}") from exc
            self._verify_archive(client, payloads, keys)

        return {
            "album": {"title": title, "media_key": album["media_key"]},
            "archived": archive,
            "items": [
                {
                    "google_media_key": key,
                    "google_dedup_key": info[key]["dedup_key"],
                    "album_media_key": verified_items[index]["album_media_key"],
                    "album_added": True,
                    "archived": archive,
                    "status": "complete",
                }
                for index, key in enumerate(keys)
            ],
        }

    @staticmethod
    def _validated_album_title(album_title: str) -> str:
        title = str(album_title).strip()
        if not title:
            raise GooglePhotosWebError("Album name is required")
        if len(title) > 500:
            raise GooglePhotosWebError("Album name must be 500 characters or fewer")
        return title

    def _ensure_album(self, client: object, payloads: object, title: str, *, private_only: bool = False) -> dict:
        def matching_albums():
            matches = [
                album for album in self._list_albums(client, payloads) if album["title"].casefold() == title.casefold()
            ]
            if private_only and matches and (len(matches) != 1 or matches[0].get("shared")):
                raise GooglePhotosWebError("The album name is shared or ambiguous. No items were added or archived.")
            return matches

        exact = matching_albums()
        if exact:
            return exact[0]

        try:
            client.send_api_request(payloads.CreateAlbum(title))
        except Exception as exc:
            raise GooglePhotosWebError(f"Could not create the Google Photos album: {exc}") from exc

        for attempt in range(5):
            exact = matching_albums()
            if exact:
                return exact[0]
            if attempt < 4:
                time.sleep(0.25 * (2**attempt))
        raise GooglePhotosWebError("Google created the album but did not return its ID yet; wait a moment and retry")

    def _dependency(self) -> tuple[object, object]:
        if self._client_factory is not None and self._payloads_module is not None:
            return self._client_factory, self._payloads_module
        try:
            gpwc = importlib.import_module("gpwc")
        except (ImportError, OSError) as exc:
            raise GooglePhotosWebError("Google Photos web client is not installed") from exc
        return gpwc.Client, gpwc.payloads

    def _session_metadata(self) -> dict:
        if not self.session_path.exists():
            return {}
        try:
            wrapper = json.loads(self.session_path.read_text(encoding="utf-8"))
            return {"account": wrapper.get("account"), "account_index": int(wrapper.get("account_index", 0))}
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return {}

    def _write_session(self, wrapper: dict) -> None:
        try:
            atomic_json_write(self.session_path, wrapper)
            self._session_expired = False
            if os.name != "nt":
                try:
                    os.chmod(self.session_path, 0o600)
                except OSError:
                    pass
        except OSError as exc:
            raise GooglePhotosWebError(f"Could not store Google Photos web session: {exc}") from exc

    def _load_session(self) -> tuple[bytes, int]:
        if not self.session_path.exists():
            raise GooglePhotosWebError("Sign in to Google Photos first")
        try:
            wrapper = json.loads(self.session_path.read_text(encoding="utf-8"))
            if isinstance(wrapper, dict) and "data" not in wrapper and ("cookies" in wrapper or "url" in wrapper):
                raise GooglePhotosWebError(
                    "google-web-session.json is a cookie export, not an imported Kira session. "
                    "Paste that file's path into Cookie export path and click Import session."
                )
            raw = base64.b64decode(wrapper["data"])
            if wrapper.get("encrypted"):
                if os.name != "nt":
                    raise GooglePhotosWebError("Google web session belongs to another desktop")
                raw = _windows_unprotect(raw)
            return raw, int(wrapper.get("account_index", 0))
        except GooglePhotosWebError:
            raise
        except Exception as exc:
            raise GooglePhotosWebError("Stored Google Photos web session is unreadable; import it again") from exc

    @staticmethod
    def _unique_cookies(raw: bytes) -> bytes:
        # curl can round-trip a host as .photos.google.com. requests sends both
        # spellings from older jars, which Google rejects with CookieMismatch.
        lines = raw.splitlines(keepends=True)
        seen = set()
        for index in reversed(range(len(lines))):
            fields = lines[index].removeprefix(b"#HttpOnly_").split(b"\t")
            if len(fields) != 7 or fields[0].startswith(b"#"):
                continue
            key = (fields[0].lower().lstrip(b"."), fields[2], fields[5])
            if key in seen:
                lines[index] = b""
            seen.add(key)
        return b"".join(lines)

    @contextmanager
    def _temporary_cookie_file(self, raw: bytes) -> Iterator[Path]:
        handle = tempfile.NamedTemporaryFile(prefix=".kira-google-web-", suffix=".txt", dir=self.root, delete=False)
        path = Path(handle.name)
        try:
            with handle:
                handle.write(self._unique_cookies(raw))
                handle.flush()
                os.fsync(handle.fileno())
            yield path
        finally:
            path.unlink(missing_ok=True)

    @contextmanager
    def _client(self) -> Iterator[tuple[object, object]]:
        self.refresh_session()
        raw, account_index = self._load_session()
        client_factory, payloads = self._dependency()
        with self._temporary_cookie_file(raw) as cookies_path:
            client = None
            try:
                client = self._new_client(client_factory, cookies_path, account_index)
                self._session_expired = False
                yield client, payloads
                self._save_cookies(getattr(getattr(client, "session", None), "cookies", []))
            except GooglePhotosWebError:
                raise
            except IndexError as exc:
                self._session_expired = True
                self._wiz_cache = None
                raise GooglePhotosWebError("Google Photos web session expired; click Sign in to Photos web") from exc
            except Exception as exc:
                raise GooglePhotosWebError(f"Google Photos web session failed: {exc}") from exc
            finally:
                self._close_client(client)

    def _new_client(self, client_factory, cookies_path: Path, account_index: int) -> object:
        """Build a gpwc client, reusing the account's page data while the saved sign-in is unchanged.

        gpwc's constructor loads the whole Photos home page only to read WIZ_global_data, which
        changes with the sign-in, not between requests. Later clients get the cached copy instead.
        """
        try:
            key = (self.session_path.stat().st_mtime_ns, account_index)
        except OSError:
            key = (-1, account_index)
        reusable = hasattr(client_factory, "get_global_data")
        cached = self._wiz_cache if reusable else None
        if cached is not None and cached[0] == key:
            client = client_factory.__new__(client_factory)
            client.get_global_data = lambda: dict(cached[1])  # skips the page load for this instance only
            client.__init__(cookies_path, account_index=account_index)
            return client
        client = client_factory(cookies_path, account_index=account_index)
        if reusable and isinstance(getattr(client, "global_data", None), dict):
            self._wiz_cache = (key, dict(client.global_data))
        return client

    @staticmethod
    def _close_client(client: object | None) -> None:
        session = getattr(client, "session", None)
        close = getattr(session, "close", None)
        if callable(close):
            close()

    def _list_albums(self, client: object, payloads: object) -> list[dict]:
        albums: list[dict] = []
        page_id = None
        seen_pages: set[str] = set()
        while True:
            try:
                response = client.send_api_request(payloads.GetAlbumsPage(page_id=page_id, page_size=100))
                page = response.data
            except Exception as exc:
                raise GooglePhotosWebError(f"Could not list Google Photos albums: {exc}") from exc
            for album in page.items:
                title = str(album.title or "").strip()
                if title and album.media_key:
                    albums.append(
                        {
                            "media_key": str(album.media_key),
                            "title": title,
                            "item_count": int(album.item_count or 0),
                            "shared": bool(album.is_shared),
                        }
                    )
            next_page = str(page.next_page_id or "")
            if not next_page:
                return albums
            if next_page in seen_pages:
                raise GooglePhotosWebError("Google Photos returned a repeated albums page.")
            seen_pages.add(next_page)
            page_id = next_page

    def _item_info(self, client: object, payloads: object, media_keys: list[str]) -> dict[str, dict]:
        result: dict[str, dict] = {}
        for start in range(0, len(media_keys), self.INFO_BATCH_SIZE):
            batch = media_keys[start : start + self.INFO_BATCH_SIZE]
            requests = [(key, payloads.GetItemInfo(key)) for key in batch]
            responses = client.send_api_request([payload for _, payload in requests])
            by_id = {response.response_id: response for response in responses}
            for key, payload in requests:
                data = getattr(by_id.get(payload.payload_id), "data", None)
                dedup_key = str(getattr(data, "dedup_key", "") or "")
                if not dedup_key:
                    raise GooglePhotosWebError(f"Google media ID is unavailable: {key}")
                result[key] = {"dedup_key": dedup_key}
        return result

    def _verify_album(
        self, client: object, payloads: object, media_keys: list[str], album_media_key: str
    ) -> list[dict]:
        remaining = list(media_keys)
        for attempt in range(self.VERIFY_ATTEMPTS):
            unconfirmed: list[str] = []
            for start in range(0, len(remaining), self.INFO_BATCH_SIZE):
                batch = remaining[start : start + self.INFO_BATCH_SIZE]
                requests = [(key, payloads.GetItemInfoExt(key)) for key in batch]
                responses = client.send_api_request([payload for _, payload in requests])
                by_id = {response.response_id: response for response in responses}
                for key, payload in requests:
                    data = getattr(by_id.get(payload.payload_id), "data", None)
                    if not any(
                        str(getattr(album, "media_key", "")) == album_media_key
                        for album in getattr(data, "albums", []) or []
                    ):
                        unconfirmed.append(key)
            if not unconfirmed:
                return [{"album_media_key": album_media_key} for _key in media_keys]
            remaining = unconfirmed
            if attempt < self.VERIFY_ATTEMPTS - 1:
                time.sleep(self.VERIFY_INTERVAL_SECONDS)
        raise GooglePhotosWebError(f"Google did not confirm album membership: {remaining[0]}")

    def _verify_archive(self, client: object, payloads: object, media_keys: list[str]) -> None:
        remaining = list(media_keys)
        for attempt in range(self.VERIFY_ATTEMPTS):
            unconfirmed: list[str] = []
            for start in range(0, len(remaining), self.INFO_BATCH_SIZE):
                batch = remaining[start : start + self.INFO_BATCH_SIZE]
                requests = [(key, payloads.GetItemInfo(key)) for key in batch]
                responses = client.send_api_request([payload for _, payload in requests])
                by_id = {response.response_id: response for response in responses}
                for key, payload in requests:
                    data = getattr(by_id.get(payload.payload_id), "data", None)
                    if not bool(getattr(data, "is_archived", False)):
                        unconfirmed.append(key)
            if not unconfirmed:
                return
            remaining = unconfirmed
            if attempt < self.VERIFY_ATTEMPTS - 1:
                time.sleep(self.VERIFY_INTERVAL_SECONDS)
        raise GooglePhotosWebError(f"Google did not confirm Archive: {remaining[0]}")
