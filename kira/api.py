"""HTTP layer: request dispatch, authentication, and API route handlers."""

from __future__ import annotations

import hashlib
import hmac
import html
import ipaddress
import json
import logging
import mimetypes
import os
import re
import secrets
import shutil
import socket
import sys
import threading
import zipfile
from contextlib import nullcontext
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import BinaryIO
from urllib.parse import parse_qs, quote, unquote, urlparse

import qrcode
import qrcode.image.svg

from . import APP_NAME, APP_VERSION
from .app import KiraApp, suggested_library
from .errors import KiraError
from .google_auth import SERVICES, GoogleError
from .ipad import SHORTCUT_INSTALLER, SHORTCUT_VERSIONS
from .logs import log
from .media import CHUNK_COPY_SIZE, browse_directories, reveal_directory, safe_download_name, safe_filename
from .metadata import file_kind
from .paths import APP_ROOT, adopt_data_dir
from .preview_cache import BUCKETS
from .sources import camera_cards
from .winshell import keep_awake

MAX_JSON_BODY = 1024 * 1024
MAX_DRAINED_BODY = 16 * 1024 * 1024
MAX_UPLOAD_BYTES = 8 * 1024 * 1024 * 1024
NETWORK_ADDRESS = "0.0.0.0"

# (pattern, methods, handler, requires_local). "{name}" segments become params.
# Routes that are not desktop-only are the ones the iPad and its Shortcuts use.
AUTHED_ROUTES: list[tuple[tuple[str, ...], tuple[str, ...], str, bool]] = [
    (("api", "network"), ("POST",), "_h_network", True),
    (("api", "preview-cache"), ("GET", "POST"), "_h_preview_cache", True),
    (("api", "data-folder"), ("POST",), "_h_data_folder", True),
    (("api", "library"), ("GET",), "_h_library", False),
    (("api", "library", "root"), ("POST",), "_h_library_root", True),
    (("api", "browse"), ("GET",), "_h_browse", True),
    (("api", "file-path"), ("GET",), "_h_file_path", True),
    (("api", "shoots"), ("POST",), "_h_shoot_create", True),
    (("api", "shoots", "{shoot_id}"), ("GET",), "_h_shoot", False),
    (("api", "shoots", "{shoot_id}", "rename"), ("POST",), "_h_shoot_rename", True),
    (("api", "shoots", "{shoot_id}", "move"), ("POST",), "_h_shoot_move", True),
    (("api", "shoots", "{shoot_id}", "trash"), ("POST",), "_h_shoot_trash", True),
    (("api", "shoots", "{shoot_id}", "rescan"), ("POST",), "_h_shoot_rescan", True),
    (("api", "shoots", "{shoot_id}", "reveal"), ("POST",), "_h_shoot_reveal", True),
    (("api", "shoots", "{shoot_id}", "reject"), ("POST",), "_h_shoot_reject", False),
    (("api", "shoots", "{shoot_id}", "final"), ("POST",), "_h_shoot_final", False),
    (("api", "shoots", "{shoot_id}", "tags"), ("POST",), "_h_shoot_tags", False),
    (("api", "shoots", "{shoot_id}", "quick-edit"), ("POST",), "_h_shoot_quick_edit", False),
    (("api", "shoots", "{shoot_id}", "quick-edit", "save"), ("POST",), "_h_shoot_quick_edit_save", False),
    (("api", "shoots", "{shoot_id}", "delete"), ("POST",), "_h_shoot_delete", True),
    (("api", "shoots", "{shoot_id}", "upload"), ("POST",), "_h_shoot_upload", False),
    (
        ("api", "shoots", "{shoot_id}", "photos", "{photo_id}", "{name}", "preview"),
        ("GET", "HEAD"),
        "_h_preview",
        False,
    ),
    (("api", "shoots", "{shoot_id}", "photos", "{photo_id}", "{name}"), ("GET", "HEAD"), "_h_file", False),
    (("api", "import"), ("POST",), "_h_import", True),
    (("api", "import", "cards"), ("GET",), "_h_import_cards", True),
    (("api", "import", "source"), ("GET",), "_h_import_source", True),
    (("api", "import", "check"), ("POST",), "_h_import_check", True),
    (("api", "review"), ("GET",), "_h_review_list", False),
    (("api", "review", "{review_id}", "preview"), ("GET", "HEAD"), "_h_review_preview", False),
    (("api", "review", "{review_id}"), ("POST",), "_h_review_resolve", False),
    (("api", "source"), ("GET",), "_h_source", True),
    (("api", "source", "preview"), ("GET", "HEAD"), "_h_source_preview", True),
    (("api", "source", "file"), ("GET", "HEAD"), "_h_source_file", True),
    (("api", "source", "scan"), ("POST",), "_h_source_scan", True),
    (("api", "source", "links"), ("POST",), "_h_source_links", True),
    (("api", "source", "trash-copies"), ("POST",), "_h_source_trash_copies", True),
    (("api", "trash"), ("GET",), "_h_trash", True),
    (("api", "trash", "empty"), ("POST",), "_h_trash_empty", True),
    (("api", "sync"), ("GET",), "_h_sync", True),
    (("api", "sync", "check"), ("POST",), "_h_sync_check", True),
    (("api", "sync", "run"), ("POST",), "_h_sync_run", True),
    (("api", "tasks"), ("GET",), "_h_tasks", False),
    (("api", "tasks", "{task_id}"), ("GET",), "_h_task", False),
    (("api", "tasks", "{task_id}", "cancel"), ("POST",), "_h_task_cancel", True),
    (("api", "ipad", "send"), ("POST",), "_h_ipad_send", False),
    (("api", "ipad", "import"), ("GET",), "_h_ipad_import", False),
    (
        ("api", "ipad", "import", "photos", "chunk", "{batch_id}", "{chunk}"),
        ("GET", "HEAD", "POST"),
        "_h_ipad_photos_chunk",
        False,
    ),
    (("api", "ipad", "import", "{item_id}", "{name}"), ("GET", "HEAD", "POST"), "_h_ipad_import_item", False),
    (("api", "ipad", "import", "photos", "{item_id}", "{name}"), ("GET", "HEAD", "POST"), "_h_ipad_photos_item", False),
    (("api", "ipad", "outbox"), ("GET",), "_h_ipad_outbox", False),
    (("api", "ipad", "outbox"), ("DELETE",), "_h_ipad_clear_all", False),
    (("api", "ipad", "outbox.zip"), ("GET", "HEAD"), "_h_ipad_outbox_zip", False),
    (("api", "ipad", "outbox", "{item_id}"), ("GET", "HEAD"), "_h_ipad_outbox_file", False),
    (("api", "ipad", "outbox", "{item_id}"), ("DELETE",), "_h_ipad_outbox_remove", False),
    (("api", "ipad", "receive"), ("POST", "PUT"), "_h_ipad_receive", False),
    (("api", "ipad", "shortcut", "{file}"), ("GET", "HEAD"), "_h_ipad_shortcut", False),
    (("api", "ipad", "received"), ("GET",), "_h_ipad_received", False),
    (("api", "ipad", "replace"), ("GET",), "_h_ipad_replace", False),
    (("api", "ipad", "replace", "retry"), ("POST",), "_h_ipad_retry", False),
    (("api", "ipad", "replace", "mode"), ("POST",), "_h_ipad_replace_mode", False),
    (("api", "ipad", "replace", "match"), ("POST",), "_h_ipad_replace_match", False),
    (("api", "ipad", "replace", "batch", "{batch_id}", "{chunk}"), ("GET", "HEAD"), "_h_ipad_replace_batch", False),
    (("api", "ipad", "replace", "done", "{batch_id}"), ("POST",), "_h_ipad_replace_done", False),
    (("api", "ipad", "replace", "{item_id}", "{digest}", "{name}"), ("GET", "POST"), "_h_ipad_replacement", False),
    (("api", "google", "status"), ("GET",), "_h_google_status", True),
    (("api", "google", "connect"), ("POST",), "_h_google_connect", True),
    (("api", "google", "disconnect"), ("POST",), "_h_google_disconnect", True),
    (("api", "google", "web-signin"), ("POST",), "_h_web_signin_start", True),
    (("api", "google", "web-signin"), ("GET",), "_h_web_signin_status", True),
    (("api", "google", "web-signin"), ("DELETE",), "_h_web_signin_cancel", True),
    (("api", "google", "web-session"), ("DELETE",), "_h_web_session_delete", True),
    (("api", "backup", "run"), ("POST",), "_h_backup_run", True),
    (("api", "backup", "card"), ("POST",), "_h_backup_card", True),
    (("api", "backup", "restore"), ("POST",), "_h_backup_restore", True),
    (("api", "gphotos", "index"), ("GET",), "_h_gphotos_index", True),
    (("api", "gphotos", "import"), ("POST",), "_h_gphotos_import", True),
    (("api", "gphotos", "scan"), ("POST",), "_h_gphotos_scan", True),
    (("api", "gphotos", "skip"), ("POST",), "_h_gphotos_skip", True),
    (("api", "gphotos", "thumbnail"), ("GET", "HEAD"), "_h_gphotos_thumbnail", True),
    (("api", "gphotos", "video"), ("GET", "HEAD"), "_h_gphotos_video", True),
    (("api", "photos", "check"), ("POST",), "_h_photos_check", True),
    (("api", "photos", "web"), ("POST",), "_h_photos_web", True),
    (("api", "photos", "ipad-archive"), ("POST",), "_h_ipad_archive", True),
    (("api", "photos", "ipad-auto-backup"), ("POST",), "_h_ipad_auto_backup", True),
    (("api", "photos", "upload-finals"), ("POST",), "_h_photos_upload", True),
    (("api", "photos", "cleanup", "plan"), ("POST",), "_h_cleanup_plan", True),
    (("api", "photos", "cleanup"), ("GET",), "_h_cleanup_get", True),
    (("api", "photos", "cleanup", "apply"), ("POST",), "_h_cleanup_apply", True),
]

STATIC_PATHS = {
    "/",
    "/index.html",
    "/app.js",
    "/shoot.js",
    "/sync.js",
    "/compare.js",
    "/quick_edit.js",
    "/sha256.js",
    "/styles.css",
    "/shortcuts/Kira%20Installer.shortcut",
    "/shortcuts/Kira%20Import.shortcut",
    "/shortcuts/Kira%20Photos.shortcut",
    "/shortcuts/Kira%20+%20Photos.shortcut",
    "/shortcuts/Kira%20Cleanup.shortcut",
    "/shortcuts/Send%20to%20Kira.shortcut",
}
MEDIA_ROOT = APP_ROOT / "media"
MEDIA_FILES = {"/media/kira_light.png", "/media/kira_k_light.png"}


def discover_local_ip() -> str:
    candidates: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            # A public destination makes Windows choose the real default-route
            # adapter (usually Wi-Fi), instead of a Hyper-V/WSL virtual switch.
            # UDP connect does not send data and does not require internet access.
            probe.connect(("8.8.8.8", 80))
            candidates.append(probe.getsockname()[0])
    except OSError:
        pass

    try:
        for result in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            candidates.append(result[4][0])
    except OSError:
        pass

    for candidate in candidates:
        try:
            address = ipaddress.ip_address(candidate)
        except ValueError:
            continue
        if address.is_private and not address.is_loopback and not address.is_link_local:
            return candidate
    return "127.0.0.1"


def _match_route(pattern: tuple[str, ...], segments: list[str]) -> dict[str, str] | None:
    if len(pattern) != len(segments):
        return None
    params: dict[str, str] = {}
    for expected, actual in zip(pattern, segments, strict=False):
        if expected.startswith("{") and expected.endswith("}"):
            params[expected[1:-1]] = actual
        elif expected != actual:
            return None
    return params


def _string_list(body: dict, key: str) -> list[str]:
    values = body.get(key, [])
    if not isinstance(values, list):
        raise KiraError(HTTPStatus.BAD_REQUEST, f"{key} must be a list")
    return [str(item) for item in values]


def _query(query: dict, key: str, default: str = "") -> str:
    return query.get(key, [default])[0]


def _inline_type(name: str) -> str | None:
    """The type to play a file in the page with; browsers refuse QuickTime's own type for H.264/HEVC .mov."""
    return "video/mp4" if Path(name).suffix.casefold() == ".mov" else None


def _sniff_extension(path: Path) -> str:
    """Tell a file's type from its first bytes, for uploads whose name lost its extension."""
    with path.open("rb") as handle:
        head = handle.read(16)
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG"):
        return ".png"
    if head[:4] in {b"II*\x00", b"MM\x00*"}:
        return ".tif"
    if head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in {b"heic", b"heix", b"mif1", b"msf1", b"hevc"}:
            return ".heic"
        if brand == b"avif":
            return ".avif"
        return ".mov" if brand == b"qt  " else ".mp4"
    if head.startswith(b"8BPS"):
        return ".psd"
    return ""


class _Listener(ThreadingHTTPServer):
    """One address Kira answers on. All listeners of a running Kira share its app and writer lease."""

    daemon_threads = True
    # On Windows this option lets two programs listen on the same port, each getting some of the requests.
    allow_reuse_address = os.name != "nt"
    accepting = True

    def __init__(self, address: tuple[str, int], app: KiraApp, static_root: Path) -> None:
        self.app = app
        self.static_root = static_root
        super().__init__(address, KiraRequestHandler)

    def handle_error(self, request, client_address) -> None:
        # Browsers and the iPad drop connections they no longer need, which is nothing to look into.
        if not isinstance(sys.exc_info()[1], ConnectionError):
            log.exception("Connection from %s failed", client_address[0])

    def process_request(self, request, client_address) -> None:
        lease = getattr(self, "writer_lease", None)
        if lease:
            lease.retain_request()
        try:
            super().process_request(request, client_address)
        except BaseException:
            if lease:
                lease.release_request()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            lease = getattr(self, "writer_lease", None)
            if lease:
                lease.release_request()


class KiraHTTPServer(_Listener):
    installed = False  # an installed Kira keeps its data in the Windows profile and can adopt an older folder
    restart = False  # asks main() to start again, on the working folder chosen since, once this server stops

    def __init__(self, address: tuple[str, int], app: KiraApp, static_root: Path) -> None:
        self._network: _Listener | None = None
        self._network_lock = threading.Lock()
        super().__init__(address, app, static_root)  # closes itself, and the app, when the port is taken

    @property
    def network_fixed(self) -> bool:
        """Started with ``--host`` on a network address, which leaves nothing to switch."""
        return not ipaddress.ip_address(self.server_address[0]).is_loopback

    @property
    def on_network(self) -> bool:
        return self.network_fixed or self._network is not None

    def set_network(self, enabled: bool) -> None:
        """Start or stop answering other devices. This PC's own connections carry on either way."""
        with self._network_lock:
            if enabled and not self.on_network:
                listener = _Listener((NETWORK_ADDRESS, self.server_address[1]), self.app, self.static_root)
                listener.writer_lease = getattr(self, "writer_lease", None)
                threading.Thread(target=listener.serve_forever, name="kira-network", daemon=True).start()
                self._network = listener
            elif not enabled and self._network:
                listener, self._network = self._network, None
                listener.accepting = False
                listener.shutdown()
                listener.server_close()

    def server_close(self) -> None:
        try:
            self.set_network(False)
            self.app.close()
        finally:
            try:
                super().server_close()
            finally:
                lease = getattr(self, "writer_lease", None)
                if lease:
                    lease.close()


class _ChunkedBody:
    """A sequential HTTP response body for zipfile's unseekable output mode."""

    def __init__(self, output: BinaryIO) -> None:
        self.output = output

    def write(self, data: bytes) -> int:
        if data:
            self.output.write(f"{len(data):X}\r\n".encode("ascii"))
            self.output.write(data)
            self.output.write(b"\r\n")
        return len(data)

    def flush(self) -> None:
        self.output.flush()

    def finish(self) -> None:
        self.output.write(b"0\r\n\r\n")
        self.flush()


class KiraRequestHandler(BaseHTTPRequestHandler):
    server: KiraHTTPServer
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    @property
    def app(self) -> KiraApp:
        return self.server.app

    def log_message(self, format: str, *args: object, level: int = logging.INFO) -> None:
        message = re.sub(r"([?&](?:token|pair|code|state)=)[^&\s]+", r"\1[redacted]", format % args)
        log.log(level, "%s %s", self.client_address[0], message)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        # Requests that worked only matter on the console; the log file keeps the ones that did not.
        served = isinstance(code, int) and code < HTTPStatus.BAD_REQUEST
        self.log_message('"%s" %s', self.requestline, code, level=logging.DEBUG if served else logging.INFO)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_HEAD(self) -> None:
        self._dispatch("HEAD")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        self._body_read = False
        try:
            if not self.server.accepting:  # a connection the iPad kept open after access was switched off
                self.close_connection = True
                raise KiraError(HTTPStatus.SERVICE_UNAVAILABLE, "Mobile access is turned off on the desktop")
            if path == "/" and method == "GET" and "state" in query and ("code" in query or "error" in query):
                self._google_oauth_callback(query)
                return
            if path in STATIC_PATHS | MEDIA_FILES and method in {"GET", "HEAD"}:
                self._serve_static(path)
                return
            if path == "/api/system" and method == "GET":
                self._send_json({"name": APP_NAME, "version": APP_VERSION})
                return
            if path == "/api/bootstrap" and method == "GET":
                self._bootstrap()
                return
            if path == "/api/pair-qr.svg" and method in {"GET", "HEAD"}:
                self._pair_qr()
                return
            if path == "/api/pair" and method == "POST":
                self._pair()
                return

            self._require_auth(query)
            if not self._is_loopback():
                self.app.note_ipad()
            segments = [unquote(segment) for segment in path.strip("/").split("/")]

            seen_methods: set[str] = set()
            for pattern, methods, handler_name, local_only in AUTHED_ROUTES:
                params = _match_route(pattern, segments)
                if params is None:
                    continue
                seen_methods.update(methods)
                if method not in methods:
                    continue
                if local_only:
                    self._require_local()
                transfer = path.startswith("/api/ipad/") and not self._is_loopback()
                with keep_awake() if transfer else nullcontext():
                    getattr(self, handler_name)(params, query)
                return
            if seen_methods:
                raise KiraError(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed")
            raise KiraError(HTTPStatus.NOT_FOUND, "Not found")
        except KiraError as exc:
            self._drain_unread(method)
            self._send_json({"error": exc.message, **exc.extra}, status=exc.status)
        except GoogleError as exc:
            log.warning("[Google] %s %s: %s", method, path, " ".join(str(exc).splitlines()))
            self._drain_unread(method)
            if path == "/" and "state" in query:
                self._send_html(
                    "<!doctype html><meta charset='utf-8'><title>Kira</title>"
                    "<body style='font:16px system-ui;padding:40px'><h1>Could not connect</h1>"
                    f"<p>{html.escape(str(exc))}</p></body>",
                    status=HTTPStatus.BAD_REQUEST,
                )
            else:
                self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_GATEWAY)
        except (ValueError, TypeError):  # bad input, or a mistake of Kira's own that only the log can show
            log.warning("Invalid request: %s %s", method, path, exc_info=True)
            self._send_json({"error": "Invalid request"}, status=HTTPStatus.BAD_REQUEST)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
            return
        except Exception:  # pragma: no cover - last-resort server protection
            log.exception("Unhandled error in %s %s", method, path)
            self._send_json({"error": "Internal server error"}, status=HTTPStatus.INTERNAL_SERVER_ERROR)

    def _drain_unread(self, method: str) -> None:
        """A rejected upload may still have an unread body. Drain it so the connection can be reused."""
        if method not in {"PUT", "POST"} or self._body_read:
            return
        try:
            unread = int(self.headers.get("Content-Length", "0"))
            if 0 < unread <= MAX_DRAINED_BODY:
                self.rfile.read(unread)
            elif unread > MAX_DRAINED_BODY:
                self.close_connection = True
        except (OSError, ValueError):
            self.close_connection = True

    # -- This PC --------------------------------------------------------------------

    def _h_network(self, params: dict, query: dict) -> None:
        enabled = self._read_json().get("enabled")
        if not isinstance(enabled, bool):
            raise KiraError(HTTPStatus.BAD_REQUEST, "enabled must be true or false")
        if self.server.network_fixed:
            raise KiraError(HTTPStatus.CONFLICT, "Kira was started with --host. Restart it without to change this.")
        try:
            self.server.set_network(enabled)
        except OSError as exc:
            port = self.server.server_address[1]
            raise KiraError(HTTPStatus.CONFLICT, f"Another program is using port {port} on this network") from exc
        self.app.save_setting("network", enabled)
        self._bootstrap()

    def _h_data_folder(self, params: dict, query: dict) -> None:
        if not self.server.installed:
            raise KiraError(HTTPStatus.CONFLICT, "Start Kira with --data-dir to use another working folder")
        value = str(self._read_json().get("path", ""))
        if any(task["state"] == "running" for task in self.app.tasks.list()):
            raise KiraError(HTTPStatus.CONFLICT, "Wait for running tasks to finish first")
        folder = adopt_data_dir(value, self.app.root)
        self._send_json({"data_dir": str(folder)})
        self.close_connection = True
        self.server.restart = True
        threading.Thread(target=self.server.shutdown, name="kira-restart", daemon=True).start()

    # -- Library --------------------------------------------------------------------

    def _h_preview_cache(self, params: dict, query: dict) -> None:
        library = self.app.library
        if self.command == "POST":
            body = self._read_json()
            bucket, action = body.get("bucket"), body.get("action")
            if bucket not in BUCKETS or action not in ("clear", "rebuild", "enable", "disable"):
                raise KiraError(HTTPStatus.BAD_REQUEST, "Unknown preview cache or action")
            if action in ("clear", "rebuild"):
                library.preview_cache.clear(bucket)
            # Clearing makes room until the user chooses to save previews again.
            library.state.set(f"preview_enabled:{bucket}", "0" if action in ("clear", "disable") else "1")
            if bucket == "grid":
                self.app.tiles.invalidate()
        result = library.preview_cache.stats()
        for bucket, info in result["buckets"].items():
            info["enabled"] = library.preview_enabled(bucket)
        self._send_json(result)

    def _h_library(self, params: dict, query: dict) -> None:
        overview = self.app.library.overview()
        overview["outbox_waiting"] = len(self.app.outbox.items("waiting"))
        self._send_json(overview)

    def _h_library_root(self, params: dict, query: dict) -> None:
        body = self._read_json()
        self._send_json(self.app.set_library_root(str(body.get("path", "")), anyway=body.get("anyway") is True))

    def _h_browse(self, params: dict, query: dict) -> None:
        self._send_json(browse_directories(_query(query, "path")))

    def _h_shoot_create(self, params: dict, query: dict) -> None:
        body = self._read_json()
        shoot = self.app.library.create_shoot(str(body.get("name", "")), body.get("year") or None)
        self._send_json(self.app.library.shoot_summary(shoot), status=HTTPStatus.CREATED)

    def _h_shoot(self, params: dict, query: dict) -> None:
        data = self.app.library.shoot_view_json(params["shoot_id"], defer=_query(query, "defer") == "1")
        self._send_bytes(data, "application/json; charset=utf-8")

    def _h_shoot_rename(self, params: dict, query: dict) -> None:
        shoot = self.app.library.rename_shoot(params["shoot_id"], str(self._read_json().get("name", "")))
        self._send_json(self.app.library.shoot_summary(shoot))

    def _h_shoot_move(self, params: dict, query: dict) -> None:
        body = self._read_json()
        self._send_json(
            self.app.library.move_photos(
                params["shoot_id"], _string_list(body, "photo_ids"), str(body.get("dest_shoot_id", "")).strip()
            )
        )

    def _h_shoot_trash(self, params: dict, query: dict) -> None:
        self._discard_optional_body()
        self._send_json(self.app.library.delete_shoot(params["shoot_id"]))

    def _h_shoot_rescan(self, params: dict, query: dict) -> None:
        self._discard_optional_body()
        self._send_json(self.app.library.rescan(params["shoot_id"]))

    def _h_shoot_reveal(self, params: dict, query: dict) -> None:
        self._discard_optional_body()
        reveal_directory(str(self.app.library.shoot(params["shoot_id"])["path"]))
        self._send_json({"ok": True})

    def _h_shoot_reject(self, params: dict, query: dict) -> None:
        body = self._read_json()
        rejected = body.get("rejected", True)
        if not isinstance(rejected, bool):
            raise KiraError(HTTPStatus.BAD_REQUEST, "rejected must be true or false")
        self._send_json(self.app.library.set_rejected(params["shoot_id"], _string_list(body, "photo_ids"), rejected))

    def _h_shoot_final(self, params: dict, query: dict) -> None:
        body = self._read_json()
        name = body.get("name")
        self._send_json(
            self.app.library.set_final(params["shoot_id"], str(body.get("photo_id", "")), str(name) if name else None)
        )

    def _h_shoot_tags(self, params: dict, query: dict) -> None:
        body = self._read_json()
        self._send_json(
            self.app.library.update_tags(
                params["shoot_id"],
                _string_list(body, "photo_ids"),
                _string_list(body, "add"),
                _string_list(body, "remove"),
            )
        )

    def _h_shoot_quick_edit(self, params: dict, query: dict) -> None:
        body = self._read_json()
        self._send_json(
            self.app.library.set_quick_edit(params["shoot_id"], str(body.get("photo_id", "")), body.get("quick_edit"))
        )

    def _h_shoot_quick_edit_save(self, params: dict, query: dict) -> None:
        body = self._read_json()
        source = body.get("source")
        self._send_json(
            self.app.library.save_quick_edit(
                params["shoot_id"],
                str(body.get("photo_id", "")),
                body.get("quick_edit"),
                str(source) if source else None,
            )
        )

    def _h_shoot_delete(self, params: dict, query: dict) -> None:
        body = self._read_json()
        name = body.get("name")
        self._send_json(
            self.app.library.delete_file(params["shoot_id"], str(body.get("photo_id", "")), str(name) if name else None)
        )

    def _h_shoot_upload(self, params: dict, query: dict) -> None:
        """One file dropped onto a shoot in the browser. The body is the raw file."""
        shoot_id = params["shoot_id"]
        self.app.library.shoot(shoot_id)
        staged, name = self._receive_body(self._upload_name(query))
        try:
            result = self.app.library.ingest_file(
                staged, shoot_id, source_kind="upload", original_name=name, consume=True
            )
            self.app.library.flush()
        finally:
            staged.unlink(missing_ok=True)
        self._send_json(result)

    def _h_preview(self, params: dict, query: dict) -> None:
        size = int(_query(query, "size", "480") or 480)
        qe = _query(query, "qe")
        prefetch = _query(query, "prefetch") == "1"
        library = self.app.library
        data = library.preview(params["shoot_id"], params["photo_id"], params["name"], size, qe=qe, prefetch=prefetch)
        self._send_bytes(data, "image/jpeg")

    def _h_file(self, params: dict, query: dict) -> None:
        shoot, photo = self.app.library.photo(params["shoot_id"], params["photo_id"])
        record = self.app.library.file_record(photo, params["name"])
        path = self.app.library.file_path(shoot, photo, record)
        if not path.is_file():
            raise KiraError(HTTPStatus.SERVICE_UNAVAILABLE, "The library drive is not connected")
        if _query(query, "inline"):
            self._serve_file(path, record["name"], self.command == "HEAD", _inline_type(record["name"]), "inline")
        else:
            self._serve_file(path, record["name"], self.command == "HEAD")

    def _h_file_path(self, params: dict, query: dict) -> None:
        """Which file a picture or video on the page shows. The Windows app's right-click menu asks."""
        shown = urlparse(_query(query, "url"))
        library = self.app.library
        match [unquote(segment) for segment in shown.path.strip("/").split("/")]:
            case ["api", "shoots", shoot_id, "photos", photo_id, name, *_]:
                shoot, photo = library.photo(shoot_id, photo_id)
                path = library.file_path(shoot, photo, library.file_record(photo, name))
            case ["api", "review", review_id, "preview"]:
                path = library.review_path(review_id)
            case ["api", "source", "preview" | "file"]:
                path = Path(_query(parse_qs(shown.query), "path"))
            case _:
                raise KiraError(HTTPStatus.NOT_FOUND, "This is not a file on this PC")
        self._send_json({"path": str(path)})

    # -- Import ---------------------------------------------------------------------

    def _shoot_for(self, body: dict) -> str:
        shoot_id = str(body.get("shoot_id", "")).strip()
        if shoot_id:
            return self.app.library.shoot(shoot_id)["id"]
        name = str(body.get("shoot_name", "")).strip()
        if not name:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Choose a shoot or name a new one")
        existing = self.app.library.find_shoot(name)
        return (existing or self.app.library.create_shoot(name, body.get("year") or None))["id"]

    def _h_import(self, params: dict, query: dict) -> None:
        body = self._read_json()
        source = Path(str(body.get("source", "")).strip())
        if not str(source).strip(". ") or not source.is_dir():
            raise KiraError(HTTPStatus.NOT_FOUND, "Import folder not found")
        task = self.app.start_import(source, lambda: self._shoot_for(body))
        self._send_json(task, status=HTTPStatus.ACCEPTED)

    def _h_import_cards(self, params: dict, query: dict) -> None:
        self._send_json({"cards": camera_cards()})

    def _h_import_source(self, params: dict, query: dict) -> None:
        self._send_json(self.app.library.source_summary(Path(_query(query, "path"))))

    def _h_import_check(self, params: dict, query: dict) -> None:
        result = self.app.library.check_source(Path(str(self._read_json().get("source", ""))))
        digests = result.pop("sha256")
        state = self.app.library.state
        backed = {row["sha256"] for row in state.execute("SELECT sha256 FROM drive_sources")}
        in_photos = {row["sha256"] for row in state.execute("SELECT sha256 FROM gphotos WHERE state='present'")}
        result["backed_up"] = sum(1 for digest in digests if digest in backed or digest in in_photos)
        result["safe_to_wipe"] = (
            not result["not_imported"] and result["backed_up"] == len(digests) and result["total"] > 0
        )
        self._send_json(result)

    # -- Browsing a card or folder ---------------------------------------------------

    def _h_source(self, params: dict, query: dict) -> None:
        self._send_json(self.app.sources.listing(_query(query, "path"), _query(query, "recursive") == "1"))

    def _h_source_preview(self, params: dict, query: dict) -> None:
        size = int(_query(query, "size", "480") or 480)
        self._send_bytes(self.app.sources.preview(_query(query, "path"), size), "image/jpeg")

    def _h_source_file(self, params: dict, query: dict) -> None:
        path = Path(_query(query, "path"))
        if not path.is_file():
            raise KiraError(HTTPStatus.NOT_FOUND, "File not found")
        self._serve_file(path, path.name, self.command == "HEAD", _inline_type(path.name), "inline")

    def _h_source_scan(self, params: dict, query: dict) -> None:
        source = Path(str(self._read_json().get("path", "")).strip())
        sources = self.app.sources
        task = self.app.tasks.start(
            "scan",
            f"Check {source.name or source}",
            lambda task: sources.scan(source, progress=task.progress, cancelled=task.cancelled),
            conflicts=("scan",),
        )
        self._send_json(task, status=HTTPStatus.ACCEPTED)

    def _h_source_links(self, params: dict, query: dict) -> None:
        self._send_json(self.app.sources.write_links(str(self._read_json().get("path", ""))))

    def _h_source_trash_copies(self, params: dict, query: dict) -> None:
        self._send_json(self.app.sources.trash_library_copies(str(self._read_json().get("path", ""))))

    # -- Review and trash -------------------------------------------------------------

    def _h_review_list(self, params: dict, query: dict) -> None:
        self._send_json({"items": self.app.library.review_items()})

    def _h_review_preview(self, params: dict, query: dict) -> None:
        size = int(_query(query, "size", "480") or 480)
        self._send_bytes(self.app.library.review_preview(params["review_id"], size), "image/jpeg")

    def _h_review_resolve(self, params: dict, query: dict) -> None:
        body = self._read_json()
        self._send_json(
            self.app.library.resolve_review(
                params["review_id"],
                str(body.get("action", "")),
                str(body.get("shoot_id") or "") or None,
                str(body.get("photo_id") or "") or None,
            )
        )

    def _h_trash(self, params: dict, query: dict) -> None:
        self._send_json({"items": self.app.library.trash_items()})

    def _h_trash_empty(self, params: dict, query: dict) -> None:
        body = self._read_json()
        if body.get("confirm") is not True:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Emptying the trash needs confirm: true")
        self._send_json(self.app.library.empty_trash())

    # -- Sync -----------------------------------------------------------------------

    def _h_sync(self, params: dict, query: dict) -> None:
        self._send_json(self.app.sync.view())

    def _h_sync_check(self, params: dict, query: dict) -> None:
        self._started(self.app.sync.start_check)

    def _h_sync_run(self, params: dict, query: dict) -> None:
        self._send_json(self.app.sync.start_run(self._read_json().get("steps")), status=HTTPStatus.ACCEPTED)

    # -- Tasks ----------------------------------------------------------------------

    def _h_tasks(self, params: dict, query: dict) -> None:
        self._send_json({"tasks": self.app.tasks.list()})

    def _h_task(self, params: dict, query: dict) -> None:
        self._send_json(self.app.tasks.get(params["task_id"]))

    def _h_task_cancel(self, params: dict, query: dict) -> None:
        self._discard_optional_body()
        self._send_json(self.app.tasks.cancel(params["task_id"]))

    # -- iPad -----------------------------------------------------------------------

    def _h_ipad_send(self, params: dict, query: dict) -> None:
        body = self._read_json()
        prefer = "jpeg" if body.get("format") == "jpeg" else "raw"
        self._send_json(
            self.app.outbox.send(
                str(body.get("shoot_id", "")),
                _string_list(body, "photo_ids"),
                prefer,
                resend=body.get("resend") is True,
            )
        )

    def _h_ipad_outbox(self, params: dict, query: dict) -> None:
        items = self.app.outbox.items(_query(query, "state") or None)
        base = self._ipad_url()
        token = quote(self.app.token, safe="")
        for item in items:
            item["url"] = f"{base}/api/ipad/outbox/{item['id']}?token={token}"
        if _query(query, "format") == "urls":
            # A plain list of download links is the easiest thing for a Shortcut to loop over.
            body = "\n".join(item["url"] for item in items if item["state"] == "waiting")
            self._send_bytes(body.encode("utf-8"), "text/plain; charset=utf-8")
            return
        photos = self.app.outbox.photos_batch(items)
        replacements = self.app.outbox.replacement_plan()
        counts = {}
        for item in replacements:
            counts[item["status"]] = counts.get(item["status"], 0) + 1
        self._send_json(
            {
                "items": items,
                "photos_count": len(photos),
                "replace_url": self._shortcut_url(base, "/api/ipad/replace"),
                "replace_mode": self.app.outbox.replace_mode(),
                "ipad_auto_backup": self.app.library.ipad_auto_backup,
                "replacement_counts": counts,
                "import_url": self._shortcut_url(base, "/api/ipad/import"),
                "return_url": self._return_url(base),
                "shortcuts": [
                    {
                        "name": name,
                        "url": self._install_link(base, name),
                        "installed": seen > 0,
                        "outdated": 0 < seen < SHORTCUT_VERSIONS[name],
                    }
                    for name, seen in self.app.outbox.shortcuts().items()
                ],
            }
        )

    def _shortcut_token(self, path: str) -> str:
        # A saved share-sheet action only needs access to its specific endpoint.
        return hmac.new(self.app.token.encode(), path.encode(), "sha256").hexdigest()

    def _shortcut_url(self, base: str, path: str) -> str:
        return f"{base}{path}?token={self._shortcut_token(path)}"

    def _return_url(self, base: str) -> str:
        return self._shortcut_url(base, "/api/ipad/receive") + "&format=text"

    def _install_link(self, base: str, name: str) -> str:
        """Run Kira Installer on the iPad with the address of a shortcut file."""
        address = self._shortcut_url(base, f"/api/ipad/shortcut/{quote(name, safe='')}.shortcut")
        installer = quote(SHORTCUT_INSTALLER, safe="")
        return f"shortcuts://run-shortcut?name={installer}&input=text&text={quote(address, safe='')}"

    def _shortcut_ran(self, name: str, query: dict) -> None:
        """Remember which version of a shortcut the iPad has. The first ones did not say."""
        self.app.outbox.shortcut_seen(name, int(_query(query, "version", "1")))

    def _h_ipad_shortcut(self, params: dict, query: dict) -> None:
        """Kira Installer asks for a shortcut's name, and then for the file."""
        name = params["file"].removesuffix(".shortcut")
        if name not in SHORTCUT_VERSIONS:
            raise KiraError(HTTPStatus.NOT_FOUND, "Shortcut not found")
        if "name" in query:
            self._shortcut_ran(SHORTCUT_INSTALLER, query)
            self._send_bytes(name.encode(), "text/plain; charset=utf-8")
            return
        path = self.server.static_root / "shortcuts" / f"{name}.shortcut"
        self._serve_file(path, path.name, self.command == "HEAD", "application/octet-stream")
        if self.command == "GET":
            # If it was not added after all, the old one says so on its next run.
            self.app.outbox.shortcut_seen(name, SHORTCUT_VERSIONS[name])

    def _h_ipad_import(self, params: dict, query: dict) -> None:
        if _query(query, "format") == "return":
            self._send_bytes(self._return_url(self._ipad_url()).encode(), "text/plain; charset=utf-8")
            return
        if _query(query, "connect") == "1":
            self._send_json([])
            return
        limit = int(_query(query, "limit", "0"))
        if limit < 0:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Invalid batch size")
        self._shortcut_ran("Kira Photos" if _query(query, "destination") == "photos" else "Kira Import", query)
        items = self.app.outbox.items("waiting")
        prefix = "/api/ipad/import"
        if _query(query, "destination") == "photos":
            items = self.app.outbox.photos_batch(items)
            prefix += "/photos"
        base = self._ipad_url()
        # Shortcuts reads a JSON array directly as the input to Repeat with Each.
        if limit:
            items = items[:limit]
        if _query(query, "destination") == "photos" and _query(query, "mode") == "chunks":
            batch_id, chunk_count = self.app.outbox.photos_chunk_batch(items)
            self._send_json(
                [
                    self._shortcut_url(base, f"/api/ipad/import/photos/chunk/{batch_id}/{idx}")
                    for idx in range(chunk_count)
                ]
            )
            return
        self._send_json(
            [self._shortcut_url(base, f"{prefix}/{item['id']}/{quote(item['file_name'], safe='')}") for item in items]
        )

    def _h_ipad_photos_chunk(self, params: dict, query: dict) -> None:
        try:
            chunk_index = int(params["chunk"])
        except ValueError as exc:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Invalid chunk index") from exc
        if self.command == "POST":
            self._discard_optional_body()
            self.app.outbox.confirm_photos_chunk(params["batch_id"], chunk_index)
            self._send_json({"ok": True})
            return
        payload, filename = self.app.outbox.get_photos_chunk(params["batch_id"], chunk_index)
        self._serve_memory(payload, filename, self.command == "HEAD", "application/zip")

    def _h_ipad_photos_item(self, params: dict, query: dict) -> None:
        item_id, name = params["item_id"], params["name"]
        if self.command == "POST":
            self._discard_optional_body()
            self.app.outbox.confirm_photos(item_id, name)
            self._send_json({"ok": True})
            return
        path = self.app.outbox.photos_file(item_id, name)
        self._serve_file(path, name, self.command == "HEAD")

    def _h_ipad_import_item(self, params: dict, query: dict) -> None:
        item_id = params["item_id"]
        if self.command == "POST":
            # The shortcut posts back to the same URL after the import action succeeds.
            self._discard_optional_body()
            self.app.outbox.mark_sent([item_id])
            self._send_json({"ok": True})
            return
        path, name = self.app.outbox.file(item_id)
        self._serve_file(path, name, self.command == "HEAD")

    def _h_ipad_outbox_file(self, params: dict, query: dict) -> None:
        path, name = self.app.outbox.file(params["item_id"])
        self._serve_file(path, name, self.command == "HEAD")
        if self.command == "GET" and not self.headers.get("Range"):
            self.app.outbox.mark_sent([params["item_id"]])

    def _h_ipad_outbox_zip(self, params: dict, query: dict) -> None:
        files = self.app.outbox.download_batch()
        if not files:
            raise KiraError(HTTPStatus.NOT_FOUND, "No photos are waiting to download")
        try:
            entries = [
                (item_id, path, zipfile.ZipInfo.from_file(path, name, strict_timestamps=False))
                for item_id, path, name in files
            ]
        except OSError as exc:
            raise KiraError(
                HTTPStatus.SERVICE_UNAVAILABLE, "A queued photo is unavailable on the library drive"
            ) from exc

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", 'attachment; filename="Kira Photos.zip"')
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Accept-Ranges", "none")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if self.command == "HEAD":
            return

        body = _ChunkedBody(self.wfile)
        try:
            # RAW and JPEG files benefit little from compression. Stream ZIP64 directly from disk.
            with zipfile.ZipFile(body, "w") as archive:
                for _, path, info in entries:
                    with path.open("rb") as source, archive.open(info, "w") as member:
                        size = info.file_size
                        shutil.copyfileobj(source, member, CHUNK_COPY_SIZE)
                        if source.tell() != size:
                            raise OSError(f"{path.name} changed during the ZIP download")
            body.finish()
            self.app.outbox.mark_sent([item_id for item_id, _, _ in entries])
        except OSError:
            # An incomplete chunked response tells the browser the download failed.
            self.close_connection = True
        except Exception as exc:
            self.log_error("Could not finish the iPad ZIP download: %s", exc)
            self.close_connection = True

    def _h_ipad_outbox_remove(self, params: dict, query: dict) -> None:
        self.app.outbox.remove(params["item_id"])
        self._send_json({"ok": True})

    def _h_ipad_clear_all(self, params: dict, query: dict) -> None:
        self._send_json(self.app.outbox.clear())

    def _h_ipad_replace(self, params: dict, query: dict) -> None:
        self._shortcut_ran("Kira Cleanup", query)
        window = self.app.outbox.replacement_window()
        base = self._ipad_url()
        window["match_url"] = self._shortcut_url(base, "/api/ipad/replace/match") if window["count"] else ""
        self._send_json(window)

    def _h_ipad_replace_match(self, params: dict, query: dict) -> None:
        body = self._read_json()
        result = self.app.outbox.match_replacements(body)
        base = self._ipad_url()
        batch_id = result["batch_id"]
        chunks = [
            self._shortcut_url(base, f"/api/ipad/replace/batch/{batch_id}/{idx}")
            for idx in range(result["chunk_count"])
        ]
        done_url = self._shortcut_url(base, f"/api/ipad/replace/done/{batch_id}") if batch_id else ""
        self._send_json(
            {
                "indices": result["indices"],
                "chunks": chunks,
                "done_url": done_url,
                "matched": result["matched"],
                "to_download": result["to_download"],
                "summary": result["summary"],
            }
        )

    def _h_ipad_replace_batch(self, params: dict, query: dict) -> None:
        try:
            chunk_index = int(params["chunk"])
        except ValueError as exc:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Invalid chunk index") from exc
        payload, filename = self.app.outbox.get_replacement_chunk(params["batch_id"], chunk_index)
        self._serve_memory(payload, filename, self.command == "HEAD", "application/zip")

    def _h_ipad_replace_mode(self, params: dict, query: dict) -> None:
        body = self._read_json()
        mode = self.app.outbox.set_replace_mode(str(body.get("mode", "")))
        self._send_json({"mode": mode})

    def _h_ipad_replace_done(self, params: dict, query: dict) -> None:
        self._discard_optional_body()
        stage = _query(query, "stage", "verified")
        self._send_json(self.app.outbox.finish_replacement_batch(params["batch_id"], stage))

    def _h_ipad_retry(self, params: dict, query: dict) -> None:
        self._discard_optional_body()
        self.app.library.state.execute("UPDATE ipad_replacements SET status='pending'")
        self._send_json({"ok": True})

    def _h_ipad_replacement(self, params: dict, query: dict) -> None:
        outbox = self.app.outbox
        digest = params["digest"]
        if self.command == "POST":
            self._discard_optional_body()
            outbox.replacement(params["item_id"], digest, _query(query, "status"))
            self._send_json({"ok": True})
            return
        item = outbox.replacement(params["item_id"], digest)
        if not outbox.replacement_verified(item):
            raise KiraError(HTTPStatus.CONFLICT, "Could not verify the original and final on the library drive.")
        self._serve_file(item["edit_path"], item["stem"] + "-Kira.jpg", False)

    def _h_ipad_received(self, params: dict, query: dict) -> None:
        limit = int(_query(query, "limit", "120"))
        if limit < 1:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Invalid number of received files")
        self._send_json(self.app.outbox.received(limit))

    def _h_ipad_receive(self, params: dict, query: dict) -> None:
        """An edit coming back from the iPad, sent by the Shortcut or the browser."""
        staged, name = self._receive_body(self._upload_name(query))
        try:
            result = self.app.outbox.receive(staged, name)
        finally:
            staged.unlink(missing_ok=True)
        if _query(query, "format") == "text":
            shortcut = "Kira + Photos" if _query(query, "photos") == "1" else "Send to Kira"
            self._shortcut_ran(shortcut, query)
            if _query(query, "photos") == "1":
                # Kira + Photos uses the "Saved " prefix to add only new exports to the camera roll.
                if result["status"] == "duplicate":
                    message = f"Already in Kira as {result['file']}. Skipped Photos."
                elif result["status"] == "review":
                    message = f"Saved {name} in Kira for review"
                elif result.get("file"):
                    message = f"Saved {result['file']} in Kira"
                else:
                    message = f"Could not save {name}. Check Kira."
            elif result["status"] == "edit":
                message = f"Saved {result['file']}"
            elif result["status"] == "review":
                message = f"Check {name} in Review"
            else:
                message = f"{name}: {result.get('detail') or result['status']}"
            if result.get("small"):
                message += " · Small copy (2048 px). Use Export as for full size"
            message += self.app.outbox.update_hint(shortcut)
            self._send_bytes(message.encode("utf-8"), "text/plain; charset=utf-8")
            return
        self._send_json(result)

    # -- Google ---------------------------------------------------------------------

    def _h_google_status(self, params: dict, query: dict) -> None:
        missing = self.app.drive.missing() if self.app.library.root else []
        self._send_json(
            {
                "account": self.app.auth.status(),
                "drive": self.app.drive.status(),
                "photos": self.app.photos.status(),
                "missing": len(missing),
                "restorable": sum(item["restorable"] for item in missing),
            }
        )

    def _h_google_connect(self, params: dict, query: dict) -> None:
        service = self._read_json().get("service")
        if service not in SERVICES:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Choose Google Drive or Google Photos")
        port = self.server.server_address[1]
        self._send_json({"url": self.app.auth.start(f"http://127.0.0.1:{port}/", service)})

    def _h_google_disconnect(self, params: dict, query: dict) -> None:
        self._discard_optional_body()
        self.app.auth.disconnect()
        self._send_json(self.app.auth.status())

    def _h_web_signin_start(self, params: dict, query: dict) -> None:
        self._discard_optional_body()
        self._send_json(self.app.web.start_sign_in())

    def _h_web_signin_status(self, params: dict, query: dict) -> None:
        self._send_json(self.app.web.status())

    def _h_web_signin_cancel(self, params: dict, query: dict) -> None:
        self._send_json(self.app.web.cancel_sign_in())

    def _h_web_session_delete(self, params: dict, query: dict) -> None:
        self._send_json(self.app.web.disconnect())

    def _started(self, start) -> None:
        self._discard_optional_body()
        self._send_json(start(), status=HTTPStatus.ACCEPTED)

    def _h_backup_run(self, params: dict, query: dict) -> None:
        self._started(self.app.start_drive_backup)

    def _h_backup_card(self, params: dict, query: dict) -> None:
        body = self._read_json()
        folder = Path(str(body.get("folder", "")).strip())
        if not folder.is_absolute() or not folder.is_dir():
            raise KiraError(HTTPStatus.BAD_REQUEST, "Choose a connected card or folder.")
        self._send_json(self.app.start_card_backup(folder, body.get("all_jpegs") is True), status=HTTPStatus.ACCEPTED)

    def _h_backup_restore(self, params: dict, query: dict) -> None:
        self._started(self.app.start_drive_restore)

    def _h_gphotos_index(self, params: dict, query: dict) -> None:
        self._send_json(
            self.app.gphotos_index.listing(_query(query, "month"), _query(query, "status"), _query(query, "kind"))
        )

    def _h_gphotos_thumbnail(self, params: dict, query: dict) -> None:
        size = int(_query(query, "size", "400") or 400)
        self._send_bytes(self.app.gphotos_index.thumbnail(_query(query, "key"), size), "image/jpeg")

    def _h_gphotos_video(self, params: dict, query: dict) -> None:
        # Google serves these as sequential streams and may ignore byte-range requests.
        with self.app.gphotos_index.video_preview(_query(query, "key")) as (mime, length, chunks):
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "video/mp4" if mime == "video/quicktime" else mime)
            self.send_header("Cache-Control", "private, no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Accept-Ranges", "none")
            if length is not None:
                self.send_header("Content-Length", str(length))
            else:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            if self.command == "HEAD":
                return
            try:
                for chunk in chunks:
                    self.wfile.write(chunk)
            except OSError:
                # Playback stopped or the upstream stream failed after headers were sent.
                self.close_connection = True

    def _h_gphotos_scan(self, params: dict, query: dict) -> None:
        self._started(self.app.start_gphotos_scan)

    def _h_gphotos_skip(self, params: dict, query: dict) -> None:
        body = self._read_json()
        skipped = body.get("skipped", True)
        if not isinstance(skipped, bool):
            raise KiraError(HTTPStatus.BAD_REQUEST, "Choose whether to skip these items")
        self._send_json(self.app.gphotos_index.skip(body.get("media_keys"), skipped))

    def _h_gphotos_import(self, params: dict, query: dict) -> None:
        body = self._read_json()
        index = self.app.gphotos_index
        shoot_id = str(body.get("shoot_id") or "").strip()
        name = str(body.get("shoot_name") or "").strip()
        year = str(body.get("year") or "").strip()
        if shoot_id:
            self.app.library.shoot(shoot_id)
        elif not name or (year and not re.fullmatch(r"[0-9]{4}", year)):
            raise KiraError(HTTPStatus.BAD_REQUEST, "Choose a shoot or enter a new name and four-digit year")
        organize = body.get("organize", False)
        if not isinstance(organize, bool):
            raise KiraError(HTTPStatus.BAD_REQUEST, "Invalid album option")
        if organize and not index.web.status()["connected"]:
            raise KiraError(HTTPStatus.CONFLICT, "Sign in to Photos web to add items to an album and archive them")
        self.app.library._require_online()
        items = index.selection(body.get("media_keys", []))
        task = self.app.tasks.start(
            "gphotos-import",
            "Download Google Photos",
            lambda task: index.import_selected(items, shoot_id, name, year, task, organize=organize),
            conflicts=("gphotos-scan", "gphotos-import"),
        )
        self._send_json(task, status=HTTPStatus.ACCEPTED)

    def _h_photos_check(self, params: dict, query: dict) -> None:
        check = self.app.photos.check
        self._started(lambda: self.app.tasks.start("photos-check", "Check what Google Photos holds", check))

    def _h_photos_web(self, params: dict, query: dict) -> None:
        enabled = self._read_json().get("enabled")
        if not isinstance(enabled, bool):
            raise KiraError(HTTPStatus.BAD_REQUEST, "enabled must be true or false")
        if not enabled:
            self.app.web.disconnect()
        self.app.save_setting("photos_web", enabled)
        self._bootstrap()

    def _h_ipad_archive(self, params: dict, query: dict) -> None:
        enabled = self._read_json().get("enabled")
        if not isinstance(enabled, bool):
            raise KiraError(HTTPStatus.BAD_REQUEST, "Choose whether to archive smaller mobile edits.")
        self.app.photos.set_ipad_archive(enabled)
        if enabled:
            self.app.check_ipad_backups()
        self._send_json({"enabled": enabled})

    def _h_ipad_auto_backup(self, params: dict, query: dict) -> None:
        enabled = self._read_json().get("enabled")
        if not isinstance(enabled, bool):
            raise KiraError(HTTPStatus.BAD_REQUEST, "Choose who backs up mobile edits.")
        with self.app.tasks.lock:
            if any(t.kind == "photos-upload" and t.state == "running" for t in self.app.tasks.tasks.values()):
                raise KiraError(HTTPStatus.CONFLICT, "Wait for the current Google Photos upload to finish.")
            self.app.library.set_ipad_auto_backup(enabled)
        self._send_json({"enabled": enabled})

    def _h_photos_upload(self, params: dict, query: dict) -> None:
        self._started(self.app.start_finals_sync)

    def _h_cleanup_plan(self, params: dict, query: dict) -> None:
        plan = self.app.photos.cleanup_plan
        self._started(lambda: self.app.tasks.start("photos-cleanup-plan", "Find copies to hide in Google Photos", plan))

    def _h_cleanup_get(self, params: dict, query: dict) -> None:
        self._send_json(self.app.photos.cleanup_saved())

    def _h_cleanup_apply(self, params: dict, query: dict) -> None:
        keys = _string_list(self._read_json(), "media_keys")
        photos = self.app.photos
        self._send_json(
            self.app.tasks.start(
                "photos-cleanup", "Tidy up Google Photos", lambda task: photos.cleanup_apply(keys, task)
            ),
            status=HTTPStatus.ACCEPTED,
        )

    # -- Request helpers -----------------------------------------------------------------

    def _upload_name(self, query: dict) -> str:
        raw = _query(query, "name") or unquote(self.headers.get("X-File-Name", ""))
        if not raw:
            disposition = self.headers.get("Content-Disposition", "")
            match = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)"?', disposition)
            raw = unquote(match.group(1)) if match else ""
        if not raw:
            raw = f"ipad-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        return safe_filename(Path(raw).name)

    def _receive_body(self, name: str) -> tuple[Path, str]:
        """Stream the request body onto the library drive, checking an optional sender SHA-256."""
        length = self._content_length()
        if length <= 0:
            raise KiraError(HTTPStatus.BAD_REQUEST, "The upload is empty")
        if length > MAX_UPLOAD_BYTES:
            raise KiraError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "The file is too large")
        staged = self.app.library.staging_path(name)
        digest = hashlib.sha256()
        remaining = length
        self._body_read = True
        try:
            with staged.open("xb") as output:
                while remaining:
                    chunk = self.rfile.read(min(CHUNK_COPY_SIZE, remaining))
                    if not chunk:
                        raise KiraError(HTTPStatus.BAD_REQUEST, "The upload was interrupted")
                    digest.update(chunk)
                    output.write(chunk)
                    remaining -= len(chunk)
                output.flush()
                os.fsync(output.fileno())
            expected = (self.headers.get("X-Kira-Sha256") or "").strip().lower()
            if expected and expected != digest.hexdigest():
                raise KiraError(HTTPStatus.CONFLICT, "The file was damaged on the way; send it again")
            if file_kind(name) == "other":
                # iOS Shortcuts often send a name without its extension; tell the type from the bytes.
                extension = _sniff_extension(staged)
                if extension:
                    name = f"{name}{extension}"
                    renamed = staged.with_suffix(extension)
                    staged.rename(renamed)
                    staged = renamed
            return staged, name
        except BaseException:
            staged.unlink(missing_ok=True)
            raise

    def _google_oauth_callback(self, query: dict[str, list[str]]) -> None:
        self._require_local()
        error = _query(query, "error")
        if error:
            raise GoogleError(f"Google sign-in was cancelled: {error}")
        name = self.app.auth.finish(_query(query, "code"), _query(query, "state"))
        self._send_html(
            "<!doctype html><meta charset='utf-8'><title>Kira</title>"
            "<body style='font:16px system-ui;padding:40px'>"
            f"<h1>{name} connected</h1>"
            "<p>You can close this window and return to Kira.</p>"
            "<script>setTimeout(() => window.close(), 1200)</script></body>"
        )

    def _bootstrap(self) -> None:
        if not self._is_loopback():
            raise KiraError(HTTPStatus.FORBIDDEN, "Bootstrap is only available on the desktop")
        ipad_url = self._ipad_url()
        self._send_json(
            {
                "token": self.app.token,
                "pair_code": self.app.pair_code,
                "ipad_url": ipad_url,
                "pair_qr_url": "/api/pair-qr.svg",
                "data_dir": str(self.app.root),
                "installed": self.server.installed,
                "launch": os.environ.get("KIRA_LAUNCH", ""),  # tells the desktop app this is the Kira it started
                "network": self.server.on_network,
                "network_fixed": self.server.network_fixed,
                "photos_web": self.app.photos_web_enabled,
                "suggested_library": None if self.app.library.root else suggested_library(),
                "version": APP_VERSION,
            }
        )

    def _is_loopback(self) -> bool:
        try:
            return ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            return False

    def _require_local(self) -> None:
        if not self._is_loopback():
            raise KiraError(HTTPStatus.FORBIDDEN, "This action is only available on the desktop")

    def _ipad_url(self) -> str:
        return f"http://{discover_local_ip()}:{self.server.server_address[1]}"

    def _pair_url(self, ipad_url: str) -> str:
        return f"{ipad_url}/?pair={quote(self.app.pair_secret, safe='')}"

    def _pair_qr(self) -> None:
        if not self._is_loopback():
            raise KiraError(HTTPStatus.FORBIDDEN, "Pairing QR is only displayed on the desktop")
        qr = qrcode.QRCode(
            version=None,
            error_correction=qrcode.constants.ERROR_CORRECT_M,
            box_size=8,
            border=4,
            image_factory=qrcode.image.svg.SvgPathFillImage,
        )
        qr.add_data(self._pair_url(self._ipad_url()))
        qr.make(fit=True)
        self._send_bytes(qr.make_image().to_string(encoding="utf-8"), "image/svg+xml; charset=utf-8")

    def _pair(self) -> None:
        body = self._read_json()
        supplied_code = str(body.get("code", "")).strip()
        supplied_secret = str(body.get("secret", "")).strip()
        code_matches = bool(supplied_code) and secrets.compare_digest(supplied_code, self.app.pair_code)
        secret_matches = bool(supplied_secret) and secrets.compare_digest(supplied_secret, self.app.pair_secret)
        if not code_matches and not secret_matches:
            raise KiraError(HTTPStatus.UNAUTHORIZED, "Pairing code is incorrect")
        self._send_json({"token": self.app.token})

    def _require_auth(self, query: dict[str, list[str]]) -> None:
        supplied = self.headers.get("X-Kira-Token") or query.get("token", [""])[0]
        if supplied and secrets.compare_digest(supplied, self.app.token):
            return
        path = urlparse(self.path).path
        if path in {"/api/ipad/receive", "/api/ipad/import", "/api/ipad/replace"} or (
            path.startswith(("/api/ipad/import/", "/api/ipad/replace/", "/api/ipad/shortcut/"))
            and path not in {"/api/ipad/replace/retry", "/api/ipad/replace/mode"}
        ):
            if supplied and secrets.compare_digest(supplied, self._shortcut_token(path)):
                return
        raise KiraError(HTTPStatus.UNAUTHORIZED, "Pair this device with Kira")

    def _read_json(self) -> dict:
        length = self._content_length()
        if length > MAX_JSON_BODY:
            raise KiraError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "JSON body is too large")
        raw = self.rfile.read(length)
        self._body_read = True
        payload = json.loads(raw.decode("utf-8") or "{}")
        if not isinstance(payload, dict):
            raise KiraError(HTTPStatus.BAD_REQUEST, "JSON object expected")
        return payload

    def _content_length(self) -> int:
        value = self.headers.get("Content-Length")
        if value is None:
            raise KiraError(HTTPStatus.LENGTH_REQUIRED, "Content-Length is required")
        length = int(value)
        if length < 0:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Content-Length is invalid")
        return length

    def _discard_optional_body(self) -> None:
        value = self.headers.get("Content-Length")
        if value is None:
            return
        length = int(value)
        if length < 0 or length > MAX_JSON_BODY:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Request body is invalid")
        if length:
            self.rfile.read(length)
        self._body_read = True

    def _serve_static(self, path: str) -> None:
        if path in MEDIA_FILES:
            target = MEDIA_ROOT / path.rsplit("/", 1)[1]
        else:
            filename = "index.html" if path in {"/", "/index.html"} else path.lstrip("/")
            target = self.server.static_root / unquote(filename)
        if not target.exists():
            raise KiraError(HTTPStatus.NOT_FOUND, "Not found")
        if target.suffix == ".shortcut":
            self._serve_file(target, target.name, self.command == "HEAD", "application/octet-stream")
            return
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if content_type.startswith("text/"):
            content_type += "; charset=utf-8"
        self._send_bytes(target.read_bytes(), content_type)

    def _send_bytes(self, data: bytes, content_type: str, status: int = HTTPStatus.OK) -> None:
        """Send a small, uncached in-memory response."""
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _send_html(self, markup: str, status: int = HTTPStatus.OK) -> None:
        self._send_bytes(markup.encode("utf-8"), "text/html; charset=utf-8", status)

    def _serve_file(
        self,
        path: Path,
        filename: str,
        head_only: bool,
        content_type: str | None = None,
        disposition: str = "attachment",
        cache_control: str = "private, no-store",
    ) -> None:
        total_size = path.stat().st_size
        start = 0
        end = total_size - 1
        status = HTTPStatus.OK
        range_header = self.headers.get("Range")
        if range_header:
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", range_header.strip())
            if not match:
                raise KiraError(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, "Invalid byte range")
            first, last = match.groups()
            if first:
                start = int(first)
                end = int(last) if last else total_size - 1
            elif last:
                suffix_length = int(last)
                start = max(0, total_size - suffix_length)
            if start >= total_size or end < start:
                raise KiraError(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, "Byte range is outside the file")
            end = min(end, total_size - 1)
            status = HTTPStatus.PARTIAL_CONTENT

        length = max(0, end - start + 1)
        guessed_type = content_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        ascii_name = safe_download_name(filename)
        encoded_name = quote(filename, safe="")
        self.send_response(status)
        self.send_header("Content-Type", guessed_type)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header(
            "Content-Disposition", f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded_name}"
        )
        self.send_header("Cache-Control", cache_control)
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
        self.end_headers()
        if head_only or not length:
            return
        self.wfile.flush()
        with path.open("rb") as handle:
            if hasattr(self.connection, "sendfile"):
                sent = 0
                while sent < length:
                    wrote = self.connection.sendfile(handle, offset=start + sent, count=length - sent)
                    if not wrote:
                        break
                    sent += wrote
                return
            handle.seek(start)
            remaining = length
            while remaining:
                chunk = handle.read(min(CHUNK_COPY_SIZE, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def _serve_memory(
        self,
        data: bytes | memoryview,
        filename: str,
        head_only: bool,
        content_type: str = "application/octet-stream",
        disposition: str = "attachment",
        cache_control: str = "private, no-store",
    ) -> None:
        length = len(data)
        ascii_name = safe_download_name(filename)
        encoded_name = quote(filename, safe="")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header(
            "Content-Disposition", f"{disposition}; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded_name}"
        )
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        if head_only or not length:
            return
        self.wfile.flush()
        self.connection.sendall(memoryview(data))

    def _send_json(self, payload: object, status: int = HTTPStatus.OK) -> None:
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(encoded, "application/json; charset=utf-8", status)
