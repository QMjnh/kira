"""Google sign-in for the official APIs Kira uses: Drive backup and Google Photos uploads.

One OAuth consent covers both. Tokens are encrypted with Windows DPAPI for the
current user. ``drive.file`` only reaches files Kira created; Photos access is
append-only plus read access to what Kira itself uploaded.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
import random
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from urllib.parse import urlencode

from . import http_pool
from .media import CHUNK_COPY_SIZE, atomic_json_write
from .paths import CLIENT_FILE

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
PHOTOS_APPEND_SCOPE = "https://www.googleapis.com/auth/photoslibrary.appendonly"
PHOTOS_APP_READ_SCOPE = "https://www.googleapis.com/auth/photoslibrary.readonly.appcreateddata"
PICKER_SCOPE = "https://www.googleapis.com/auth/photospicker.mediaitems.readonly"
SCOPES = (DRIVE_SCOPE, PHOTOS_APPEND_SCOPE, PHOTOS_APP_READ_SCOPE, PICKER_SCOPE)
AUTH_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
REVOKE_ENDPOINT = "https://oauth2.googleapis.com/revoke"


class GoogleError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # HTTP status when Google answered with an error


if os.name == "nt":
    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_ubyte))]

    def _dpapi(function: object, data: bytes, description: str | None) -> bytes:
        """Run a Windows DPAPI protect/unprotect call over ``data`` for the current user."""
        source = ctypes.create_string_buffer(data)
        incoming = _DataBlob(len(data), ctypes.cast(source, ctypes.POINTER(ctypes.c_ubyte)))
        outgoing = _DataBlob()
        if not function(ctypes.byref(incoming), description, None, None, None, 0, ctypes.byref(outgoing)):
            raise ctypes.WinError()
        try:
            return ctypes.string_at(outgoing.pbData, outgoing.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(outgoing.pbData)


def _windows_protect(data: bytes) -> bytes:
    return _dpapi(ctypes.windll.crypt32.CryptProtectData, data, "Kira Google")


def _windows_unprotect(data: bytes) -> bytes:
    return _dpapi(ctypes.windll.crypt32.CryptUnprotectData, data, None)


def protect_json(path: Path, payload: dict) -> None:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    protected = _windows_protect(raw) if os.name == "nt" else raw
    atomic_json_write(path, {"encrypted": os.name == "nt", "data": base64.b64encode(protected).decode("ascii")})
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def unprotect_json(path: Path) -> dict:
    wrapper = json.loads(path.read_text(encoding="utf-8"))
    raw = base64.b64decode(wrapper["data"])
    if wrapper.get("encrypted"):
        if os.name != "nt":
            raise GoogleError("Google credentials belong to another desktop")
        raw = _windows_unprotect(raw)
    return json.loads(raw)


def error_message(body: bytes, status: int) -> str:
    try:
        payload = json.loads(body)
        error = payload.get("error", payload)
        if isinstance(error, dict):
            return str(error.get("message") or error.get("error_description") or f"Google request failed ({status})")
        return str(error)
    except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
        return f"Google request failed ({status})"


class GoogleAuth:
    def __init__(self, data_root: Path, app_root: Path) -> None:
        self.root = data_root
        # The working folder first: updating an installed Kira replaces its program folder.
        self.credentials_paths = (data_root / CLIENT_FILE, app_root / CLIENT_FILE)
        self.token_path = data_root / "google-token.json"
        self.lock = threading.RLock()
        self.pending: dict[str, dict] = {}
        self._token_cache: tuple[int, dict] | None = None

    def _client(self) -> dict:
        client_id = os.environ.get("KIRA_GOOGLE_CLIENT_ID", "").strip()
        if client_id:
            return {"client_id": client_id, "client_secret": os.environ.get("KIRA_GOOGLE_CLIENT_SECRET", "").strip()}
        credentials = next((path for path in self.credentials_paths if path.exists()), None)
        if credentials is None:
            raise GoogleError(f"Add Google OAuth credentials at {self.credentials_paths[0]}")
        try:
            payload = json.loads(credentials.read_text(encoding="utf-8"))
            client = payload.get("installed") or payload.get("web") or payload
            return {"client_id": str(client["client_id"]), "client_secret": str(client.get("client_secret", ""))}
        except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            raise GoogleError("Google OAuth credential file is invalid") from exc

    def _load(self) -> dict:
        try:
            mtime_ns = self.token_path.stat().st_mtime_ns
        except OSError as exc:
            self._token_cache = None
            raise GoogleError("Connect your Google account first") from exc
        cached = self._token_cache
        if cached is not None and cached[0] == mtime_ns:
            return dict(cached[1])
        try:
            token = unprotect_json(self.token_path)
        except GoogleError:
            raise
        except Exception as exc:
            raise GoogleError("Stored Google credentials are unreadable; connect again") from exc
        self._token_cache = (mtime_ns, dict(token))
        return token

    def granted(self) -> set[str]:
        try:
            return set(str(self._load().get("scope", "")).split())
        except GoogleError:
            return set()

    def status(self) -> dict:
        try:
            self._client()
            configured = True
        except GoogleError:
            configured = False
        granted = self.granted()
        return {
            "configured": configured,
            "connected": bool(granted),
            "drive": DRIVE_SCOPE in granted,
            "photos_upload": PHOTOS_APPEND_SCOPE in granted,
            "photos_picker": PICKER_SCOPE in granted,
            "needs_consent": bool(granted) and not set(SCOPES) <= granted,
        }

    def start(self, redirect_uri: str) -> str:
        client = self._client()
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        with self.lock:
            self.pending[state] = {"verifier": verifier, "redirect_uri": redirect_uri, "expires": time.time() + 600}
        query = urlencode(
            {
                "client_id": client["client_id"],
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(SCOPES),
                "access_type": "offline",
                "prompt": "consent",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return f"{AUTH_ENDPOINT}?{query}"

    def finish(self, code: str, state: str) -> None:
        with self.lock:
            pending = self.pending.pop(state, None)
        if not pending or pending["expires"] < time.time():
            raise GoogleError("Google sign-in expired or could not be verified")
        client = self._client()
        token = request_json(
            TOKEN_ENDPOINT,
            method="POST",
            form={
                "code": code,
                "client_id": client["client_id"],
                "client_secret": client["client_secret"],
                "redirect_uri": pending["redirect_uri"],
                "grant_type": "authorization_code",
                "code_verifier": pending["verifier"],
            },
        )
        if not token.get("access_token"):
            raise GoogleError("Google did not return an access token")
        token["expires_at"] = time.time() + int(token.get("expires_in", 3600)) - 60
        protect_json(self.token_path, token)
        with self.lock:
            self._token_cache = None

    def access_token(self, scope: str) -> str:
        # Lock-free fast path: every upload worker asks for a token, and a live one needs no disk read.
        cached = self._token_cache
        if cached is not None and _has_scope(cached[1], scope) and _live(cached[1]):
            return str(cached[1]["access_token"])
        with self.lock:
            token = self._load()
            if not _has_scope(token, scope):
                raise GoogleError("Reconnect your Google account to allow Drive backup and Photos uploads")
            if _live(token):
                return str(token["access_token"])
            refresh = token.get("refresh_token")
            if not refresh:
                raise GoogleError("Google sign-in expired; connect again")
            client = self._client()
            refreshed = request_json(
                TOKEN_ENDPOINT,
                method="POST",
                form={
                    "client_id": client["client_id"],
                    "client_secret": client["client_secret"],
                    "refresh_token": refresh,
                    "grant_type": "refresh_token",
                },
            )
            token.update(refreshed)
            token["refresh_token"] = refresh
            token["expires_at"] = time.time() + int(refreshed.get("expires_in", 3600)) - 60
            protect_json(self.token_path, token)
            self._token_cache = None
            return str(token["access_token"])

    def disconnect(self) -> None:
        try:
            token = self._load()
            revoke = token.get("refresh_token") or token.get("access_token")
            if revoke:
                request_json(REVOKE_ENDPOINT, method="POST", form={"token": revoke})
        except GoogleError:
            pass
        self.token_path.unlink(missing_ok=True)
        with self.lock:
            self._token_cache = None


def _has_scope(token: dict, scope: str) -> bool:
    return scope in str(token.get("scope", "")).split()


def _live(token: dict) -> bool:
    return bool(token.get("access_token")) and float(token.get("expires_at", 0)) > time.time()


def request_json(
    url: str,
    method: str = "GET",
    token: str | None = None,
    payload: dict | None = None,
    form: dict | None = None,
    timeout: int = 60,
) -> dict:
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    elif form is not None:
        data = urlencode(form).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    try:
        response = http_pool.request(method, url, headers=headers, data=data, timeout=timeout)
    except Exception as exc:
        raise GoogleError(f"Could not reach Google: {exc}") from exc
    body = response.content
    if response.status_code >= 400:
        raise GoogleError(error_message(body, response.status_code), response.status_code)
    try:
        return json.loads(body) if body else {}
    except json.JSONDecodeError as exc:
        raise GoogleError("Google returned an invalid response") from exc


Reply = tuple[int, dict[str, str], bytes]
UPLOAD_ATTEMPTS = 4


def upload_with_retries(send: Callable[[], Reply], accept: frozenset[int] = frozenset({200, 201})) -> Reply:
    """Call ``send`` until Google answers with a status in ``accept``, backing off on transient errors."""
    for attempt in range(UPLOAD_ATTEMPTS):
        status, headers, body = send()
        if status in accept:
            return status, headers, body
        if status not in http_pool.RETRY_STATUSES or attempt == UPLOAD_ATTEMPTS - 1:
            raise GoogleError(error_message(body, status), status)
        time.sleep(0.4 * 2**attempt + random.uniform(0, 0.2))
    raise AssertionError("unreachable")


def _send(url: str, method: str, headers: dict[str, str], body: object, length: int, timeout: int) -> Reply:
    response = http_pool.request(
        method, url, headers={**headers, "Content-Length": str(length)}, data=body, timeout=timeout
    )
    return response.status_code, http_pool.lower_headers(response.headers), response.content


def send_bytes(url: str, data: bytes, headers: dict[str, str], method: str = "POST", timeout: int = 300) -> Reply:
    """Send an in-memory payload over the pooled connection. Returns status, headers and body."""
    try:
        return _send(url, method, headers, data, len(data), timeout)
    except Exception as exc:
        raise GoogleError(f"Upload was interrupted: {exc}") from exc


def _file_chunks(path: Path, offset: int, length: int) -> Iterator[bytes]:
    with path.open("rb") as source:
        source.seek(offset)
        while length > 0 and (chunk := source.read(min(CHUNK_COPY_SIZE, length))):
            length -= len(chunk)
            yield chunk


def send_file(url: str, path: Path, headers: dict[str, str], method: str = "POST", offset: int = 0) -> Reply:
    """Send a file (from ``offset``) as a request body over the pooled connection."""
    length = max(0, path.stat().st_size - offset)
    try:
        if length <= CHUNK_COPY_SIZE:
            with path.open("rb") as source:
                source.seek(offset)
                body: object = source.read(length)
        else:
            body = _file_chunks(path, offset, length)
        return _send(url, method, headers, body, length, 300)
    except Exception as exc:
        raise GoogleError(f"Upload of {path.name} was interrupted: {exc}") from exc
