"""End-to-end transfer benchmark for Kira's Google Drive and Google Photos paths.

Spins up a local HTTPS server (supporting both HTTP/1.1 keep-alive and HTTP/2 via ALPN)
that implements the real wire protocols used by Kira:
  - Google Drive v3 API (folders, resumable uploads, multipart uploads, media PATCH, Range downloads)
  - Google Photos Library API v1 (albums, /v1/uploads, mediaItems:batchCreate, Picker media)
  - Google Photos Web RPCs (WIZ_global_data page, batchexecute VrseUb/yCLA7/dnv2s, CDN Range, bulk ZIP)

Simulates realistic WAN physics at the socket layer so every optimization is measured honestly:
  - Per-new-connection TCP + TLS handshake latency
  - Cold-connection TCP slow-start penalty on initial payload transfer
  - Per-request WAN RTT
  - Per-TCP-stream download pacing on large files (videos / big RAWs)
  - Realistic server-side commit latency on Photos mediaItems:batchCreate and GetItemInfo

Usage:
    python scripts/bench_google_transfers.py [--json out.json] [--label baseline]
"""

from __future__ import annotations

import argparse
import base64
import datetime
import hashlib
import io
import ipaddress
import json
import os
import queue
import re
import select
import socket
import ssl
import struct
import sys
import tempfile
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor"))

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402
from PIL import Image  # noqa: E402

import kira.drive as drive_mod  # noqa: E402
import kira.google_photos_web as gpw_mod  # noqa: E402
import kira.gphotos as gphotos_mod  # noqa: E402
from kira.drive import DriveBackup  # noqa: E402
from kira.google_auth import DRIVE_SCOPE, PHOTOS_APPEND_SCOPE, PICKER_SCOPE, GoogleAuth, protect_json  # noqa: E402
from kira.google_photos_web import GooglePhotosWebService  # noqa: E402
from kira.gphotos import PhotosSync  # noqa: E402
from kira.gpindex import GooglePhotosIndex, dedup_key_of  # noqa: E402
from kira.library import Library  # noqa: E402
from kira.tasks import Task  # noqa: E402

try:
    import h2.config
    import h2.connection
    import h2.events
except ImportError:  # pragma: no cover
    h2 = None

# ---------------------------------------------------------------------------
# WAN simulation parameters (typical 300-500 Mbps broadband, ~30 ms RTT)
# ---------------------------------------------------------------------------
HANDSHAKE_MS = 45.0  # TCP SYN + TLS 1.3 handshake on a brand-new socket
SLOW_START_MS = 65.0  # IW10 TCP slow-start overhead for first >256 KB on a cold socket
RTT_HTTP1_MS = 28.0  # Per-request WAN RTT over HTTP/1.1
RTT_HTTP2_MS = 18.0  # Lower effective RTT/header framing over warm HTTP/2
BATCH_CREATE_BASE_MS = 180.0  # Google Photos mediaItems:batchCreate server commit latency
BATCH_CREATE_PER_ITEM_MS = 3.0
GET_ITEM_INFO_BASE_MS = 60.0
GET_ITEM_INFO_PER_ITEM_MS = 2.0
ZIP_PREP_MS = 180.0  # Server-side zip assembly latency for GetDownloadToken
PER_STREAM_DL_MBPS = 10.0  # Single-TCP-stream CDN pacing on large downloads (>4 MB)
PER_STREAM_UL_MBPS = 18.0  # Single-TCP-stream upload pacing on large uploads (>4 MB)


@dataclass
class ServerStats:
    lock: threading.Lock = field(default_factory=threading.Lock)
    new_connections: int = 0
    h2_connections: int = 0
    http1_connections: int = 0
    requests: int = 0
    bytes_in: int = 0
    bytes_out: int = 0
    by_endpoint: dict[str, int] = field(default_factory=dict)

    def reset(self) -> None:
        with self.lock:
            self.new_connections = 0
            self.h2_connections = 0
            self.http1_connections = 0
            self.requests = 0
            self.bytes_in = 0
            self.bytes_out = 0
            self.by_endpoint.clear()

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "new_connections": self.new_connections,
                "h2_connections": self.h2_connections,
                "http1_connections": self.http1_connections,
                "requests": self.requests,
                "bytes_in": self.bytes_in,
                "bytes_out": self.bytes_out,
                "by_endpoint": dict(self.by_endpoint),
            }

    def count_request(self, endpoint: str, bytes_in: int = 0, bytes_out: int = 0) -> None:
        with self.lock:
            self.requests += 1
            self.bytes_in += bytes_in
            self.bytes_out += bytes_out
            self.by_endpoint[endpoint] = self.by_endpoint.get(endpoint, 0) + 1


def _generate_self_signed_cert(temp_dir: Path) -> tuple[Path, Path]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")), x509.DNSName("localhost")]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert_path = temp_dir / "bench-cert.pem"
    key_path = temp_dir / "bench-key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def _parse_range(header: str | None, total: int) -> tuple[int, int] | None:
    if not header or not header.lower().startswith("bytes="):
        return None
    spec = header.split("=", 1)[1].strip().split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    start = int(start_s) if start_s else 0
    end = int(end_s) if end_s else total - 1
    end = min(end, total - 1)
    if start < 0 or start > end or start >= total:
        return None
    return start, end


class MockGoogleBackend:
    """In-memory Google Drive + Google Photos server state and HTTP request dispatcher."""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url
        self.lock = threading.Lock()
        self.stats = ServerStats()
        # Drive state
        self.drive_folders: dict[str, dict] = {}
        self.drive_files: dict[str, dict] = {}
        self.drive_sessions: dict[str, dict] = {}
        # Photos official API state
        self.photos_albums: dict[str, dict] = {}
        self.photos_uploads: dict[str, bytes] = {}
        self.photos_items: dict[str, dict] = {}
        self.picker_media: dict[str, tuple[bytes, str]] = {}
        # Photos web state
        self.gp_web_items: dict[str, dict] = {}  # media_key -> {bytes, file_name, mime, dedup_key, video, ...}
        self.gp_zips: dict[str, bytes] = {}

    def seed_drive_file(self, file_id: str, name: str, data: bytes) -> None:
        with self.lock:
            self.drive_files[file_id] = {
                "id": file_id,
                "name": name,
                "bytes": data,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }

    def seed_picker_item(self, picker_id: str, data: bytes, mime: str) -> None:
        with self.lock:
            self.picker_media[picker_id] = (data, mime)

    def seed_web_item(
        self,
        media_key: str,
        file_name: str,
        data: bytes,
        mime: str,
        *,
        video: bool = False,
        taken_ms: int = 1783159200000,
    ) -> dict:
        sha1_b64 = base64.b64encode(hashlib.sha1(data).digest()).decode("ascii")
        dedup = dedup_key_of(sha1_b64)
        item = {
            "media_key": media_key,
            "dedup_key": dedup,
            "file_name": file_name,
            "size": len(data),
            "mime": mime,
            "video": video,
            "original_quality": True,
            "archived": False,
            "owned": True,
            "taken_ms": taken_ms,
            "local_time": "2026:07:04 10:00:00",
            "thumbnail_url": f"{self.base_url}/gp-media/{media_key}",
            "bytes": data,
        }
        with self.lock:
            self.gp_web_items[media_key] = item
        return item

    def _pace(self, nbytes: int, mbps: float, cold_conn: bool, is_h2: bool) -> None:
        delay = (RTT_HTTP2_MS if is_h2 else RTT_HTTP1_MS) / 1000.0
        if cold_conn and nbytes >= 256 * 1024:
            delay += SLOW_START_MS / 1000.0
        if nbytes >= 4 * 1024 * 1024:
            delay += nbytes / (mbps * 1024 * 1024)
        elif nbytes >= 256 * 1024:
            delay += nbytes / (mbps * 3.0 * 1024 * 1024)
        if delay > 0:
            time.sleep(delay)

    def dispatch(
        self, method: str, target: str, headers: dict[str, str], body: bytes, *, cold_conn: bool, is_h2: bool
    ) -> tuple[int, dict[str, str], bytes]:
        parts = urlsplit(target)
        path = parts.path
        query = parse_qs(parts.query)
        h = {k.lower(): v for k, v in headers.items()}

        # ---- Drive API: folders & file metadata / download ----
        if path == "/drive/v3/files" and method == "POST":
            self._pace(len(body), PER_STREAM_UL_MBPS, cold_conn, is_h2)
            payload = json.loads(body)
            fid = f"drv-folder-{uuid.uuid4().hex[:10]}"
            with self.lock:
                self.drive_folders[fid] = {"id": fid, "name": payload.get("name", ""), "trashed": False}
            self.stats.count_request("drive.create_folder", len(body), 32)
            return 200, {"Content-Type": "application/json"}, json.dumps({"id": fid}).encode()

        if path.startswith("/drive/v3/files/") and method == "GET":
            fid = path.rsplit("/", 1)[-1]
            if query.get("alt") == ["media"]:
                with self.lock:
                    rec = self.drive_files.get(fid)
                if not rec:
                    return 404, {"Content-Type": "application/json"}, b'{"error":{"message":"File not found"}}'
                data = rec["bytes"]
                rng = _parse_range(h.get("range"), len(data))
                if rng is not None:
                    start, end = rng
                    chunk = data[start : end + 1]
                    self._pace(len(chunk), PER_STREAM_DL_MBPS, cold_conn, is_h2)
                    self.stats.count_request("drive.download_range", 0, len(chunk))
                    return (
                        206,
                        {
                            "Content-Type": "application/octet-stream",
                            "Accept-Ranges": "bytes",
                            "Content-Range": f"bytes {start}-{end}/{len(data)}",
                        },
                        chunk,
                    )
                self._pace(len(data), PER_STREAM_DL_MBPS, cold_conn, is_h2)
                self.stats.count_request("drive.download", 0, len(data))
                return 200, {"Content-Type": "application/octet-stream", "Accept-Ranges": "bytes"}, data
            self._pace(0, PER_STREAM_DL_MBPS, cold_conn, is_h2)
            with self.lock:
                rec = self.drive_files.get(fid) or self.drive_folders.get(fid)
            if not rec:
                return 404, {"Content-Type": "application/json"}, b'{"error":{"message":"File not found"}}'
            out = {
                "id": rec["id"],
                "trashed": rec.get("trashed", False),
                "sha256Checksum": rec.get("sha256", ""),
                "size": str(rec.get("size", 0)),
            }
            raw = json.dumps(out).encode()
            self.stats.count_request("drive.get_meta", 0, len(raw))
            return 200, {"Content-Type": "application/json"}, raw

        if path.startswith("/drive/v3/files/") and method == "PATCH":
            self._pace(len(body), PER_STREAM_UL_MBPS, cold_conn, is_h2)
            fid = path.rsplit("/", 1)[-1]
            self.stats.count_request("drive.patch_meta", len(body), 32)
            return 200, {"Content-Type": "application/json"}, json.dumps({"id": fid}).encode()

        # ---- Drive Uploads: resumable, multipart, media PATCH ----
        if path == "/upload/drive/v3/files" and method == "POST":
            upload_type = (query.get("uploadType") or [""])[0]
            fields_param = (query.get("fields") or ["id"])[0]
            if upload_type == "resumable":
                self._pace(len(body), PER_STREAM_UL_MBPS, cold_conn, is_h2)
                meta = json.loads(body) if body else {}
                sid = uuid.uuid4().hex
                with self.lock:
                    self.drive_sessions[sid] = {
                        "meta": meta,
                        "fields": fields_param,
                        "buf": bytearray(),
                        "total": int(h.get("x-upload-content-length") or 0),
                    }
                self.stats.count_request("drive.upload_init", len(body), 0)
                return 200, {"Location": f"{self.base_url}/upload/drive/v3/sessions/{sid}"}, b""
            if upload_type == "multipart":
                self._pace(len(body), PER_STREAM_UL_MBPS, cold_conn, is_h2)
                ctype = h.get("content-type", "")
                match = re.search(r'boundary="?([^";]+)"?', ctype)
                if not match:
                    return 400, {"Content-Type": "application/json"}, b'{"error":{"message":"Missing boundary"}}'
                boundary = b"--" + match.group(1).encode("ascii")
                sections = [s for s in body.split(boundary) if s and s.strip() not in (b"--", b"")]
                meta_part = sections[0].split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")
                file_part = sections[1].split(b"\r\n\r\n", 1)[1]
                if file_part.endswith(b"\r\n"):
                    file_part = file_part[:-2]
                meta = json.loads(meta_part)
                fid = f"drv-{uuid.uuid4().hex[:10]}"
                sha = hashlib.sha256(file_part).hexdigest()
                with self.lock:
                    self.drive_files[fid] = {
                        "id": fid,
                        "name": meta.get("name", ""),
                        "bytes": file_part,
                        "sha256": sha,
                        "size": len(file_part),
                    }
                resp = {"id": fid}
                if "sha256Checksum" in fields_param:
                    resp["sha256Checksum"] = sha
                if "size" in fields_param:
                    resp["size"] = str(len(file_part))
                raw = json.dumps(resp).encode()
                self.stats.count_request("drive.upload_multipart", len(body), len(raw))
                return 200, {"Content-Type": "application/json"}, raw

        if path.startswith("/upload/drive/v3/sessions/") and method == "PUT":
            sid = path.rsplit("/", 1)[-1]
            self._pace(len(body), PER_STREAM_UL_MBPS, cold_conn, is_h2)
            with self.lock:
                sess = self.drive_sessions.get(sid)
            if not sess:
                return 404, {"Content-Type": "application/json"}, b'{"error":{"message":"Unknown session"}}'
            cr = h.get("content-range")
            complete = True
            if cr and cr.lower().startswith("bytes "):
                span, total_s = cr.split(" ", 1)[1].split("/", 1)
                start_s, end_s = span.split("-", 1)
                total = int(total_s)
                end = int(end_s)
                with self.lock:
                    sess["buf"].extend(body)
                if end + 1 < total:
                    complete = False
                    self.stats.count_request("drive.upload_chunk", len(body), 0)
                    return 308, {"Range": f"bytes=0-{end}"}, b""
            else:
                with self.lock:
                    sess["buf"].extend(body)
            if complete:
                with self.lock:
                    sess = self.drive_sessions.pop(sid)
                data = bytes(sess["buf"])
                fid = f"drv-{uuid.uuid4().hex[:10]}"
                sha = hashlib.sha256(data).hexdigest()
                with self.lock:
                    self.drive_files[fid] = {
                        "id": fid,
                        "name": sess["meta"].get("name", ""),
                        "bytes": data,
                        "sha256": sha,
                        "size": len(data),
                    }
                resp = {"id": fid}
                if "sha256Checksum" in sess["fields"]:
                    resp["sha256Checksum"] = sha
                if "size" in sess["fields"]:
                    resp["size"] = str(len(data))
                raw = json.dumps(resp).encode()
                self.stats.count_request("drive.upload_put", len(body), len(raw))
                return 200, {"Content-Type": "application/json"}, raw

        if path.startswith("/upload/drive/v3/files/") and method == "PATCH":
            fid = path.rsplit("/", 1)[-1]
            self._pace(len(body), PER_STREAM_UL_MBPS, cold_conn, is_h2)
            sha = hashlib.sha256(body).hexdigest()
            with self.lock:
                if fid not in self.drive_files:
                    return 404, {"Content-Type": "application/json"}, b'{"error":{"message":"Not found"}}'
                self.drive_files[fid].update({"bytes": body, "sha256": sha, "size": len(body)})
            raw = json.dumps({"id": fid, "sha256Checksum": sha, "size": str(len(body))}).encode()
            self.stats.count_request("drive.patch_media", len(body), len(raw))
            return 200, {"Content-Type": "application/json"}, raw

        # ---- Photos Library API v1 ----
        if path == "/v1/albums" and method == "POST":
            self._pace(len(body), PER_STREAM_UL_MBPS, cold_conn, is_h2)
            payload = json.loads(body)
            aid = f"album-{uuid.uuid4().hex[:10]}"
            with self.lock:
                self.photos_albums[aid] = payload.get("album", {})
            raw = json.dumps({"id": aid, "title": payload.get("album", {}).get("title", "")}).encode()
            self.stats.count_request("photos.create_album", len(body), len(raw))
            return 200, {"Content-Type": "application/json"}, raw

        if path == "/v1/uploads" and method == "POST":
            self._pace(len(body), PER_STREAM_UL_MBPS, cold_conn, is_h2)
            token = f"utok-{uuid.uuid4().hex}"
            with self.lock:
                self.photos_uploads[token] = body
            raw = token.encode("utf-8")
            self.stats.count_request("photos.upload_bytes", len(body), len(raw))
            return 200, {"Content-Type": "text/plain"}, raw

        if path == "/v1/mediaItems:batchCreate" and method == "POST":
            payload = json.loads(body)
            new_items = payload.get("newMediaItems", [])
            if len(new_items) > 50:
                return (
                    400,
                    {"Content-Type": "application/json"},
                    b'{"error":{"message":"Max 50 items per batchCreate"}}',
                )
            time.sleep((BATCH_CREATE_BASE_MS + BATCH_CREATE_PER_ITEM_MS * len(new_items)) / 1000.0)
            self._pace(len(body), PER_STREAM_UL_MBPS, cold_conn, is_h2)
            results = []
            for entry in new_items:
                utok = entry["simpleMediaItem"]["uploadToken"]
                with self.lock:
                    data = self.photos_uploads.get(utok)
                if data is None:
                    results.append({"uploadToken": utok, "status": {"code": 3, "message": "Invalid upload token"}})
                else:
                    iid = f"pitem-{uuid.uuid4().hex[:10]}"
                    with self.lock:
                        self.photos_items[iid] = {
                            "id": iid,
                            "albumId": payload.get("albumId"),
                            "sha256": hashlib.sha256(data).hexdigest(),
                        }
                    results.append(
                        {
                            "uploadToken": utok,
                            "status": {"message": "Success"},
                            "mediaItem": {"id": iid, "filename": entry["simpleMediaItem"].get("fileName", "")},
                        }
                    )
            raw = json.dumps({"newMediaItemResults": results}).encode()
            self.stats.count_request("photos.batch_create", len(body), len(raw))
            return 200, {"Content-Type": "application/json"}, raw

        # ---- Photos Picker Media ----
        if path.startswith("/picker-media/") and method == "GET":
            raw_id = path.rsplit("/", 1)[-1]
            pid = raw_id.split("=", 1)[0]
            with self.lock:
                entry = self.picker_media.get(pid)
            if not entry:
                return 404, {"Content-Type": "text/plain"}, b"not found"
            data, mime = entry
            rng = _parse_range(h.get("range"), len(data))
            if rng is not None:
                start, end = rng
                chunk = data[start : end + 1]
                self._pace(len(chunk), PER_STREAM_DL_MBPS, cold_conn, is_h2)
                self.stats.count_request("picker.download_range", 0, len(chunk))
                return (
                    206,
                    {
                        "Content-Type": mime,
                        "Accept-Ranges": "bytes",
                        "Content-Range": f"bytes {start}-{end}/{len(data)}",
                    },
                    chunk,
                )
            self._pace(len(data), PER_STREAM_DL_MBPS, cold_conn, is_h2)
            self.stats.count_request("picker.download", 0, len(data))
            return 200, {"Content-Type": mime, "Accept-Ranges": "bytes"}, data

        # ---- Photos Web Media CDN ----
        if path.startswith("/gp-media/") and method == "GET":
            raw_key = path.rsplit("/", 1)[-1]
            key = raw_key.split("=", 1)[0]
            with self.lock:
                item = self.gp_web_items.get(key)
            if not item:
                return 404, {"Content-Type": "text/plain"}, b"not found"
            data = item["bytes"]
            rng = _parse_range(h.get("range"), len(data))
            if rng is not None:
                start, end = rng
                chunk = data[start : end + 1]
                self._pace(len(chunk), PER_STREAM_DL_MBPS, cold_conn, is_h2)
                self.stats.count_request("gphotos_web.download_range", 0, len(chunk))
                return (
                    206,
                    {
                        "Content-Type": item["mime"],
                        "Accept-Ranges": "bytes",
                        "Content-Range": f"bytes {start}-{end}/{len(data)}",
                    },
                    chunk,
                )
            self._pace(len(data), PER_STREAM_DL_MBPS, cold_conn, is_h2)
            self.stats.count_request("gphotos_web.download", 0, len(data))
            return 200, {"Content-Type": item["mime"], "Accept-Ranges": "bytes"}, data

        # ---- Photos Web Bulk ZIP CDN ----
        if path.startswith("/gp-zip/") and method == "GET":
            token = path.rsplit("/", 1)[-1]
            with self.lock:
                zbytes = self.gp_zips.get(token)
            if zbytes is None:
                return 404, {"Content-Type": "text/plain"}, b"not found"
            self._pace(len(zbytes), PER_STREAM_DL_MBPS * 3.0, cold_conn, is_h2)
            self.stats.count_request("gphotos_web.download_zip", 0, len(zbytes))
            return 200, {"Content-Type": "application/zip"}, zbytes

        # ---- Photos Web Homepage + batchexecute ----
        if path in ("/", "/u/0/") and method == "GET":
            time.sleep(0.14)  # Realistic full HTML page load
            self._pace(120 * 1024, PER_STREAM_DL_MBPS, cold_conn, is_h2)
            wiz = json.dumps(
                {
                    "oPEP7c": "bench@example.com",
                    "FdrFJe": "sid-123",
                    "cfb2h": "bl-123",
                    "SNlM0e": "at-token-123",
                    "Im6cmf": "/_/PhotosUi",
                }
            )
            html = f'<html><script data-id="_gd">window.WIZ_global_data = {wiz};</script></html>'.encode()
            self.stats.count_request("gphotos_web.homepage", 0, len(html))
            return 200, {"Content-Type": "text/html"}, html

        if path == "/_/PhotosUi/data/batchexecute" and method == "POST":
            form = parse_qs(body.decode("utf-8"))
            freq = json.loads(form["f.req"][0])[0]
            lines = [")]}'", ""]
            n_info = sum(1 for call in freq if call[0] == "VrseUb")
            if n_info:
                time.sleep((GET_ITEM_INFO_BASE_MS + GET_ITEM_INFO_PER_ITEM_MS * n_info) / 1000.0)
            self._pace(len(body), PER_STREAM_UL_MBPS, cold_conn, is_h2)
            for rpcid, raw_args, _, req_id in freq:
                args = json.loads(raw_args)
                if rpcid == "VrseUb":
                    key = args[0]
                    with self.lock:
                        item = self.gp_web_items.get(key)
                    if item:
                        ext = {"318563170": [[None, item["size"], 2]]}
                        if item["video"]:
                            ext["76647426"] = [5000]
                        dl_url = "" if item["video"] else f"{self.base_url}/gp-media/{key}"
                        inner = [None] * 13
                        inner[0] = [
                            key,
                            [item["thumbnail_url"], 1600, 1200],
                            item["taken_ms"],
                            item["dedup_key"],
                            0,
                            item["taken_ms"],
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            False,
                            None,
                            ext,
                        ]
                        inner[1] = dl_url
                        inner[7] = dl_url
                        inner[12] = item["thumbnail_url"]
                        lines.append(json.dumps([["wrb.fr", rpcid, json.dumps(inner), None, None, None, req_id]]))
                elif rpcid == "yCLA7":
                    # GetDownloadToken: args = [[[key], ...]]
                    keys = [entry[0] for entry in args[0]]
                    token = f"zip-{uuid.uuid4().hex[:10]}"
                    buf = io.BytesIO()
                    unzipped = 0
                    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
                        with self.lock:
                            for key in keys:
                                item = self.gp_web_items.get(key)
                                if item:
                                    zf.writestr(item["file_name"], item["bytes"])
                                    unzipped += len(item["bytes"])
                    zbytes = buf.getvalue()
                    time.sleep(ZIP_PREP_MS / 1000.0)
                    with self.lock:
                        self.gp_zips[token] = zbytes
                    lines.append(json.dumps([["wrb.fr", rpcid, json.dumps([token]), None, None, None, req_id]]))
                elif rpcid == "dnv2s":
                    token = args[0][0]
                    with self.lock:
                        zbytes = self.gp_zips.get(token, b"")
                    url = f"{self.base_url}/gp-zip/{token}"
                    inner = [[[[None, None, [[f"{token}.zip", url, len(zbytes), len(zbytes)]]]]]]
                    lines.append(json.dumps([["wrb.fr", rpcid, json.dumps(inner), None, None, None, req_id]]))
            resp_body = "\n".join(lines).encode("utf-8")
            self.stats.count_request(f"gphotos_web.rpc.{freq[0][0]}", len(body), len(resp_body))
            return 200, {"Content-Type": "application/json"}, resp_body

        return 404, {"Content-Type": "text/plain"}, f"Unhandled {method} {target}".encode()


class LocalHTTPSServer:
    """Dual HTTP/1.1 + HTTP/2 (ALPN) local TLS server."""

    def __init__(self, cert_path: Path, key_path: Path) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(128)
        self.port = self.sock.getsockname()[1]
        self.base_url = f"https://127.0.0.1:{self.port}"
        self.backend = MockGoogleBackend(self.base_url)

        self.ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.ssl_ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
        if h2 is not None:
            self.ssl_ctx.set_alpn_protocols(["h2", "http/1.1"])
        else:
            self.ssl_ctx.set_alpn_protocols(["http/1.1"])

        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self.sock.close()
        except OSError:
            pass
        self._thread.join(timeout=2)

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                raw_conn, _ = self.sock.accept()
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(raw_conn,), daemon=True).start()

    def _handle_conn(self, raw_conn: socket.socket) -> None:
        raw_conn.settimeout(30.0)
        try:
            conn = self.ssl_ctx.wrap_socket(raw_conn, server_side=True)
        except OSError:
            raw_conn.close()
            return
        proto = conn.selected_alpn_protocol() or "http/1.1"
        with self.backend.stats.lock:
            self.backend.stats.new_connections += 1
            if proto == "h2":
                self.backend.stats.h2_connections += 1
            else:
                self.backend.stats.http1_connections += 1
        time.sleep(HANDSHAKE_MS / 1000.0)
        try:
            if proto == "h2" and h2 is not None:
                self._serve_h2(conn)
            else:
                self._serve_http1(conn)
        except OSError:
            pass
        except Exception as exc:
            print(f"[bench-server {proto} error]: {type(exc).__name__}: {exc}", file=sys.stderr)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def _serve_http1(self, conn: ssl.SSLSocket) -> None:
        rfile = conn.makefile("rb")
        first_request = True
        while not self._stop.is_set():
            line = rfile.readline()
            if not line:
                return
            parts = line.decode("latin-1").strip().split(" ")
            if len(parts) < 3:
                return
            method, target = parts[0], parts[1]
            headers: dict[str, str] = {}
            while True:
                hline = rfile.readline()
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                k, _, v = hline.decode("latin-1").partition(":")
                headers[k.strip().lower()] = v.strip()
            body = b""
            if headers.get("transfer-encoding", "").lower() == "chunked":
                chunks = []
                while True:
                    size_line = rfile.readline().strip()
                    if not size_line:
                        break
                    n = int(size_line.split(b";", 1)[0], 16)
                    if n == 0:
                        rfile.readline()
                        break
                    chunks.append(rfile.read(n))
                    rfile.readline()
                body = b"".join(chunks)
            elif "content-length" in headers:
                length = int(headers["content-length"])
                body = rfile.read(length) if length > 0 else b""

            status, resp_headers, resp_body = self.backend.dispatch(
                method, target, headers, body, cold_conn=first_request, is_h2=False
            )
            first_request = False
            keep_alive = headers.get("connection", "").lower() != "close"
            out_headers = {
                **resp_headers,
                "Content-Length": str(len(resp_body)),
                "Connection": "keep-alive" if keep_alive else "close",
            }
            head = f"HTTP/1.1 {status} OK\r\n" + "".join(f"{k}: {v}\r\n" for k, v in out_headers.items()) + "\r\n"
            conn.sendall(head.encode("latin-1") + resp_body)
            if not keep_alive:
                return

    def _serve_h2(self, conn: ssl.SSLSocket) -> None:
        config = h2.config.H2Configuration(client_side=False, header_encoding="utf-8")
        h2conn = h2.connection.H2Connection(config=config)
        h2conn.initiate_connection()
        h2conn.update_settings(
            {
                h2.settings.SettingCodes.MAX_CONCURRENT_STREAMS: 128,
                h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 16 * 1024 * 1024,
                h2.settings.SettingCodes.MAX_FRAME_SIZE: 1024 * 1024,
            }
        )
        h2conn.increment_flow_control_window(64 * 1024 * 1024)
        conn.sendall(h2conn.data_to_send())

        ready_q: queue.Queue[tuple[int, int, dict[str, str], bytes]] = queue.Queue()
        wake_r, wake_w = socket.socketpair()
        wake_r.setblocking(False)
        wake_w.setblocking(False)
        streams: dict[int, dict] = {}
        outbound: dict[int, tuple[bytes, int]] = {}
        first_seen = {"cold": True}

        def run_dispatch(stream_id: int, method: str, target: str, hdrs: dict[str, str], body: bytes) -> None:
            cold = first_seen["cold"]
            first_seen["cold"] = False
            status, resp_headers, resp_body = self.backend.dispatch(
                method, target, hdrs, body, cold_conn=cold, is_h2=True
            )
            ready_q.put((stream_id, status, resp_headers, resp_body))
            try:
                wake_w.send(b"1")
            except OSError:
                pass

        def flush_outbound() -> None:
            while True:
                try:
                    stream_id, status, resp_headers, resp_body = ready_q.get_nowait()
                except queue.Empty:
                    break
                out_hdrs = [(":status", str(status)), ("content-length", str(len(resp_body)))]
                for k, v in resp_headers.items():
                    out_hdrs.append((k.lower(), str(v)))
                h2conn.send_headers(stream_id, out_hdrs, end_stream=len(resp_body) == 0)
                if resp_body:
                    outbound[stream_id] = (resp_body, 0)
            for stream_id in list(outbound):
                resp_body, offset = outbound[stream_id]
                while offset < len(resp_body):
                    window = min(
                        h2conn.local_flow_control_window(stream_id),
                        h2conn.max_outbound_frame_size,
                        len(resp_body) - offset,
                    )
                    if window <= 0:
                        outbound[stream_id] = (resp_body, offset)
                        break
                    chunk = resp_body[offset : offset + window]
                    offset += window
                    h2conn.send_data(stream_id, chunk, end_stream=offset >= len(resp_body))
                else:
                    outbound.pop(stream_id, None)
            pending = h2conn.data_to_send()
            if pending:
                conn.settimeout(10.0)
                conn.sendall(pending)

        try:
            while not self._stop.is_set():
                flush_outbound()
                if conn.pending() > 0:
                    readable = [conn]
                else:
                    readable, _, _ = select.select([conn, wake_r], [], [], 1.0)
                if wake_r in readable:
                    try:
                        wake_r.recv(4096)
                    except OSError:
                        pass
                if conn not in readable:
                    continue
                conn.settimeout(10.0)
                data = conn.recv(65536)
                if not data:
                    return
                events = h2conn.receive_data(data)
                for event in events:
                    if isinstance(event, h2.events.RequestReceived):
                        hdrs = dict(event.headers)
                        streams[event.stream_id] = {
                            "method": hdrs.pop(":method", "GET"),
                            "target": hdrs.pop(":path", "/"),
                            "headers": hdrs,
                            "body": bytearray(),
                        }
                    elif isinstance(event, h2.events.DataReceived):
                        s = streams.get(event.stream_id)
                        if s is not None:
                            s["body"].extend(event.data)
                        h2conn.acknowledge_received_data(event.flow_controlled_length, event.stream_id)
                    elif isinstance(event, h2.events.StreamEnded):
                        s = streams.pop(event.stream_id, None)
                        if s is not None:
                            threading.Thread(
                                target=run_dispatch,
                                args=(event.stream_id, s["method"], s["target"], s["headers"], bytes(s["body"])),
                                daemon=True,
                            ).start()
                    elif isinstance(event, h2.events.ConnectionTerminated):
                        return
                flush_outbound()
        finally:
            wake_r.close()
            wake_w.close()


# ---------------------------------------------------------------------------
# Realistic media fixture generators
# ---------------------------------------------------------------------------
def _make_jpeg_bytes(seed: int, target_size: int) -> bytes:
    img = Image.new("RGB", (64, 48), ((seed * 37) % 256, (seed * 73) % 256, (seed * 19) % 256))
    exif = Image.Exif()
    exif[271] = "Sony"
    exif[272] = "ILCE-7M4"
    sec = seed % 60
    minute = (seed // 60) % 60
    hour = (seed // 3600) % 24
    exif.get_ifd(0x8769)[36867] = f"2026:07:04 {hour:02d}:{minute:02d}:{sec:02d}"
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85, exif=exif.tobytes())
    raw = buf.getvalue()
    if len(raw) < target_size:
        pad_len = target_size - len(raw)
        block = hashlib.sha256(f"jpeg-{seed}".encode()).digest()
        raw = raw + (block * (pad_len // len(block) + 1))[:pad_len]
    return raw


def _make_mp4_bytes(seed: int, target_size: int) -> bytes:
    # Minimal valid ISO BMFF ftyp + mdat header so Kira's video check passes
    ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"isom", 0, b"isom")
    payload_len = max(16, target_size - len(ftyp) - 8)
    mdat_hdr = struct.pack(">I4s", payload_len + 8, b"mdat")
    block = hashlib.sha256(f"mp4-{seed}".encode()).digest()
    body = (block * (payload_len // len(block) + 1))[:payload_len]
    return ftyp + mdat_hdr + body


def _make_raw_bytes(seed: int, target_size: int) -> bytes:
    block = hashlib.sha256(f"raw-{seed}".encode()).digest()
    return (block * (target_size // len(block) + 1))[:target_size]


# ---------------------------------------------------------------------------
# Benchmark runners
# ---------------------------------------------------------------------------
def _make_auth(data_root: Path, app_root: Path) -> GoogleAuth:
    auth = GoogleAuth(data_root, app_root)
    protect_json(
        auth.token_path,
        {
            "access_token": "bench-access-token",
            "refresh_token": "bench-refresh-token",
            "scope": f"{DRIVE_SCOPE} {PHOTOS_APPEND_SCOPE} {PICKER_SCOPE}",
            "expires_at": time.time() + 3600,
        },
    )
    return auth


def bench_drive_upload(server: LocalHTTPSServer, tmp: Path) -> dict:
    data_root = tmp / "drive_ul_data"
    lib_root = tmp / "drive_ul_lib"
    card = tmp / "drive_ul_card"
    data_root.mkdir()
    lib_root.mkdir()
    card.mkdir()

    # 36 pinned JPEGs in a single resumable ZIP. Videos must stay out.
    total_bytes = 0
    for i in range(36):
        b = _make_jpeg_bytes(i + 1, 450 * 1024 + (i % 5) * 32 * 1024)
        (card / f"IMG_{i:04d}.JPG").write_bytes(b)
        total_bytes += len(b)
    for i in range(2):
        b = _make_mp4_bytes(i + 100, 8 * 1024 * 1024)
        (card / f"CLIP_{i:04d}.MP4").write_bytes(b)

    lib = Library(data_root, lib_root)
    try:
        shoot = lib.create_shoot("BenchDriveUL", "2026")
        lib.import_folder(card, shoot["id"])
        for photo in shoot["photos"].values():
            if photo["kind"] == "photo":
                photo["final"] = photo["files"][0]["name"]
        lib._save(shoot)
        lib.flush()

        auth = _make_auth(data_root, tmp)
        drive = DriveBackup(lib, auth)

        server.backend.stats.reset()
        t0 = time.perf_counter()
        report = drive.backup()
        elapsed = time.perf_counter() - t0
        stats = server.backend.stats.snapshot()
    finally:
        lib.state.close()

    assert report["uploaded"] == 1, f"Expected one ZIP, got {report}"
    assert not report["failed"], f"Drive upload failures: {report['failed']}"
    mb = total_bytes / (1024 * 1024)
    return {
        "name": "drive_upload",
        "files": report["uploaded"],
        "mb": round(mb, 2),
        "seconds": round(elapsed, 3),
        "mb_per_s": round(mb / elapsed, 2),
        "new_connections": stats["new_connections"],
        "h2_connections": stats["h2_connections"],
        "requests": stats["requests"],
    }


def bench_photos_upload(server: LocalHTTPSServer, tmp: Path) -> dict:
    data_root = tmp / "photos_ul_data"
    lib_root = tmp / "photos_ul_lib"
    card = tmp / "photos_ul_card"
    data_root.mkdir()
    lib_root.mkdir()
    card.mkdir()

    total_bytes = 0
    for i in range(50):
        b = _make_jpeg_bytes(i + 200, 400 * 1024 + (i % 4) * 32 * 1024)
        (card / f"FINAL_{i:04d}.JPG").write_bytes(b)
        total_bytes += len(b)

    lib = Library(data_root, lib_root)
    try:
        shoot = lib.create_shoot("BenchPhotosUL", "2026")
        lib.import_folder(card, shoot["id"])
        with lib.lock:
            for photo in shoot["photos"].values():
                photo["final"] = photo["files"][0]["name"]
            lib._save(shoot)
        lib.flush()

        auth = _make_auth(data_root, tmp)
        web = GooglePhotosWebService(data_root)
        photos = PhotosSync(lib, auth, web)

        server.backend.stats.reset()
        t0 = time.perf_counter()
        report = photos.upload_finals()
        elapsed = time.perf_counter() - t0
        stats = server.backend.stats.snapshot()
    finally:
        lib.state.close()

    assert report["uploaded"] == 50, f"Expected 50 uploaded, got {report}"
    assert not report["failed"], f"Photos upload failures: {report['failed']}"
    mb = total_bytes / (1024 * 1024)
    return {
        "name": "photos_upload",
        "files": report["uploaded"],
        "mb": round(mb, 2),
        "seconds": round(elapsed, 3),
        "mb_per_s": round(mb / elapsed, 2),
        "new_connections": stats["new_connections"],
        "h2_connections": stats["h2_connections"],
        "requests": stats["requests"],
    }


def bench_drive_restore(server: LocalHTTPSServer, tmp: Path) -> dict:
    data_root = tmp / "drive_dl_data"
    lib_root = tmp / "drive_dl_lib"
    card = tmp / "drive_dl_card"
    data_root.mkdir()
    lib_root.mkdir()
    card.mkdir()

    # Put 2 large 14 MB files FIRST to expose HoL blocking + single-stream pacing, then 30 JPEGs
    files_spec: list[tuple[str, bytes]] = []
    for i in range(2):
        files_spec.append((f"AAA_BIG_{i:02d}.MP4", _make_mp4_bytes(i + 400, 14 * 1024 * 1024)))
    for i in range(30):
        files_spec.append((f"IMG_{i:04d}.JPG", _make_jpeg_bytes(i + 500, 400 * 1024)))

    total_bytes = 0
    for name, b in files_spec:
        (card / name).write_bytes(b)
        total_bytes += len(b)

    lib = Library(data_root, lib_root)
    try:
        shoot = lib.create_shoot("BenchDriveDL", "2026")
        lib.import_folder(card, shoot["id"])
        lib.flush()

        # Seed Drive server with all files, record in drive_files, then delete local copies to trigger restore
        with lib.lock:
            for s, photo, record in lib.all_files():
                p = lib.file_path(s, photo, record)
                fid = f"restore-{uuid.uuid4().hex[:10]}"
                server.backend.seed_drive_file(fid, record["name"], p.read_bytes())
                rel = lib.relative_path(s, photo, record)
                lib.state.execute(
                    "INSERT OR REPLACE INTO drive_files VALUES (?,?,?,?)",
                    (rel, fid, record["sha256"], "2026-07-04T10:00:00+00:00"),
                )
                os.chmod(p, 0o666)
                p.unlink()
                record["missing"] = True
            lib._save(shoot)

        auth = _make_auth(data_root, tmp)
        drive = DriveBackup(lib, auth)

        server.backend.stats.reset()
        t0 = time.perf_counter()
        report = drive.restore()
        elapsed = time.perf_counter() - t0
        stats = server.backend.stats.snapshot()
    finally:
        lib.state.close()

    assert report["restored"] == 32, f"Expected 32 restored, got {report}"
    assert not report["failed"], f"Drive restore failures: {report['failed']}"
    mb = total_bytes / (1024 * 1024)
    return {
        "name": "drive_restore",
        "files": report["restored"],
        "mb": round(mb, 2),
        "seconds": round(elapsed, 3),
        "mb_per_s": round(mb / elapsed, 2),
        "new_connections": stats["new_connections"],
        "h2_connections": stats["h2_connections"],
        "requests": stats["requests"],
    }


def bench_photos_download(server: LocalHTTPSServer, tmp: Path) -> dict:
    data_root = tmp / "photos_dl_data"
    lib_root = tmp / "photos_dl_lib"
    data_root.mkdir()
    lib_root.mkdir()

    lib = Library(data_root, lib_root)
    try:
        shoot = lib.create_shoot("BenchPhotosDL", "2026")

        auth = _make_auth(data_root, tmp)
        web = GooglePhotosWebService(data_root)
        # Write a minimal valid web session cookie file so GooglePhotosWebService._media_session() works
        cookie_txt = b"# Netscape HTTP Cookie File\n.google.com\tTRUE\t/\tTRUE\t2147483647\tSID\tbench-sid\n"
        web._write_session(
            {
                "version": 1,
                "encrypted": False,
                "account": "bench@example.com",
                "account_index": 0,
                "data": base64.b64encode(cookie_txt).decode("ascii"),
            }
        )
        photos = PhotosSync(lib, auth, web)
        gp_index = GooglePhotosIndex(lib, photos)

        # Seed 1 big 14 MB video FIRST (exposes HoL + video pacing) + 32 grid JPEGs + 12 picker JPEGs
        grid_items = []
        total_bytes = 0

        vid_bytes = _make_mp4_bytes(700, 14 * 1024 * 1024)
        total_bytes += len(vid_bytes)
        vid = server.backend.seed_web_item("vid0", "VID_0000.MP4", vid_bytes, "video/mp4", video=True)
        grid_items.append({k: v for k, v in vid.items() if k != "bytes"})

        for i in range(32):
            b = _make_jpeg_bytes(800 + i, 400 * 1024)
            total_bytes += len(b)
            it = server.backend.seed_web_item(
                f"gp{i:03d}", f"GP_{i:04d}.JPG", b, "image/jpeg", taken_ms=1783159200000 + i * 5000
            )
            grid_items.append({k: v for k, v in it.items() if k != "bytes"})

        picked_items = []
        for i in range(12):
            b = _make_jpeg_bytes(900 + i, 350 * 1024)
            total_bytes += len(b)
            pid = f"pick{i:03d}"
            server.backend.seed_picker_item(pid, b, "image/jpeg")
            picked_items.append(
                {
                    "picker_id": pid,
                    "file_name": f"PICK_{i:04d}.JPG",
                    "video": False,
                    "time_ms": 1783160000000 + i * 5000,
                    "base_url": f"{server.base_url}/picker-media/{pid}",
                    "video_status": None,
                }
            )

        # Patch gpwc Client to point at our local HTTPS benchmark server instead of photos.google.com
        import gpwc.client as gpwc_client_mod

        class LocalGpwcClient(gpwc_client_mod.Client):
            def get_global_data(self) -> dict:
                response = self.session.get(f"{server.base_url}{self.base_path}")
                return self.parse_main_page(response.text)

            def send_api_request(self, payloads):
                from gpwc.payloads import Payload

                _payloads = [payloads] if isinstance(payloads, Payload) else list(payloads)
                querystring = {
                    "rpcids": ",".join([p.rpcid for p in _payloads]),
                    "source-path": self.base_path,
                    "f.sid": self.global_data["FdrFJe"],
                    "bl": self.global_data["cfb2h"],
                    "rt": "c",
                }
                payload = {
                    "f.req": json.dumps([[self.prepare_payload(p) for p in _payloads]], separators=(",", ":")),
                    "at": self.global_data["SNlM0e"],
                }
                from urllib.parse import quote

                payload_encoded = "&".join(f"{k}={quote(v, safe='')}" for k, v in payload.items())
                url = f"{server.base_url}{self.global_data['Im6cmf']}/data/batchexecute"
                response = self.session.post(url, data=payload_encoded, params=querystring)
                response.raise_for_status()
                parsed = self.parse_api_response(response.text, _payloads)
                return parsed[0] if isinstance(payloads, Payload) else parsed

        import gpwc.payloads as gpwc_payloads

        web._client_factory = LocalGpwcClient
        web._payloads_module = gpwc_payloads

        server.backend.stats.reset()
        task = Task("gphotos-import", "Benchmark Google Photos Download")
        t0 = time.perf_counter()
        report = gp_index.import_selected(grid_items, shoot["id"], shoot["name"], "2026", task, picked=picked_items)
        elapsed = time.perf_counter() - t0
        stats = server.backend.stats.snapshot()
    finally:
        lib.state.close()

    assert len(report["completed"]) == 33, f"Expected 33 grid completed, got {report}"
    assert len(report["picked_completed"]) == 12, f"Expected 12 picker completed, got {report}"
    assert not report["failed"], f"Photos download failures: {report['failed']}"
    mb = total_bytes / (1024 * 1024)
    return {
        "name": "photos_download",
        "files": len(report["completed"]) + len(report["picked_completed"]),
        "mb": round(mb, 2),
        "seconds": round(elapsed, 3),
        "mb_per_s": round(mb / elapsed, 2),
        "new_connections": stats["new_connections"],
        "h2_connections": stats["h2_connections"],
        "requests": stats["requests"],
    }


def run_all(label: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="kira-bench-") as raw_tmp:
        tmp = Path(raw_tmp)
        cert_path, key_path = _generate_self_signed_cert(tmp)

        # Trust our ephemeral localhost cert across stdlib ssl, requests/urllib3, and httpx
        os.environ["SSL_CERT_FILE"] = str(cert_path)
        os.environ["REQUESTS_CA_BUNDLE"] = str(cert_path)

        server = LocalHTTPSServer(cert_path, key_path)
        server.start()
        try:
            # Point Kira API endpoints at our local HTTPS benchmark server
            def allow_local_url(url: str) -> None:
                parts = urlsplit(url)
                if parts.scheme != "https" or parts.hostname not in {"127.0.0.1", "localhost"}:
                    raise gpw_mod.GooglePhotosWebError("Unexpected URL in benchmark")

            # Also ensure stdlib HTTPSConnection/urlopen use our cert on Windows
            bench_ssl_ctx = ssl.create_default_context(cafile=str(cert_path))

            with (
                patch.object(drive_mod, "DRIVE_API", f"{server.base_url}/drive/v3"),
                patch.object(drive_mod, "DRIVE_UPLOAD", f"{server.base_url}/upload/drive/v3/files"),
                patch.object(gphotos_mod, "LIBRARY_API", f"{server.base_url}/v1"),
                patch.object(gphotos_mod, "PICKER_API", f"{server.base_url}/v1"),
                patch.object(GooglePhotosWebService, "_check_media_url", staticmethod(allow_local_url)),
                patch("ssl._create_default_https_context", lambda: bench_ssl_ctx),
            ):
                # Reset any shared HTTP pool so it picks up SSL_CERT_FILE cleanly
                try:
                    import kira.http_pool as http_pool_mod

                    http_pool_mod.reset_clients()
                except ImportError:
                    pass

                results = [
                    bench_drive_upload(server, tmp),
                    bench_photos_upload(server, tmp),
                    bench_drive_restore(server, tmp),
                    bench_photos_download(server, tmp),
                ]
        finally:
            server.stop()

    total_s = round(sum(r["seconds"] for r in results), 3)
    return {"label": label, "total_seconds": total_s, "benchmarks": results}


def _print_table(data: dict) -> None:
    print(f"\n=== Kira Google Transfer Benchmark [{data['label']}] ===")
    print(
        f"{'Benchmark':<18} {'Files':>5} {'Size MB':>8} {'Time (s)':>9} {'MB/s':>8} {'Conns':>6} {'H2':>4} {'Reqs':>6}"
    )
    print("-" * 72)
    for r in data["benchmarks"]:
        print(
            f"{r['name']:<18} {r['files']:>5} {r['mb']:>8.2f} {r['seconds']:>9.3f} "
            f"{r['mb_per_s']:>8.2f} {r['new_connections']:>6} {r['h2_connections']:>4} {r['requests']:>6}"
        )
    print("-" * 72)
    print(f"{'TOTAL':<18} {'':>5} {'':>8} {data['total_seconds']:>9.3f}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="run")
    parser.add_argument("--json", type=Path, default=None)
    args = parser.parse_args()
    data = run_all(args.label)
    _print_table(data)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(data, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
