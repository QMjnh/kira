"""The mobile round trip over local Wi-Fi, driven by two iOS Shortcuts.

* **Send to mobile** queues originals. Kira Photos saves to Apple Photos and
  Kira Import imports directly into Lightroom. Each confirms one file at a time.
* **Send to Kira** (Lightroom > Share > Share to...) uploads finished exports.
  Kira files each one as an edit of its original. Matching only has to consider
  the photos that were sent to the device, so it is close to certain.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import uuid
import zipfile
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta, timezone
from http import HTTPStatus
from pathlib import Path

from PIL import Image

from .errors import KiraError
from .library import Library, format_group, is_to_edit
from .media import safe_filename, sha256_file, utc_now

HINT_DAYS = 60
INBOX_SHOOT = "Mobile inbox"
# The version of each shortcut in web/shortcuts, see scripts/build_ipad_shortcuts.py. The first ones sent none.
SHORTCUT_INSTALLER = "Kira Installer"
SHORTCUT_VERSIONS = {
    SHORTCUT_INSTALLER: 1,
    "Kira Import": 5,
    "Kira Photos": 5,
    "Send to Kira": 5,
    "Kira + Photos": 5,
    "Kira Cleanup": 5,
}
PHOTOS_EXTENSIONS = {".jpg", ".jpeg", ".heic", ".heif", ".png", ".tif", ".tiff"}
REPLACE_BATCH_LIMIT = 200
REPLACE_CHUNK_BYTES = 160 * 1024 * 1024
REPLACE_CHUNK_ITEMS = 30
FAST_REENCODE_MIN_BYTES = 3 * 1024 * 1024
FAST_JPEG_QUALITY = 88
PHOTOS_CHUNK_BYTES = 160 * 1024 * 1024
PHOTOS_CHUNK_ITEMS = 30
_OFFSET_RE = re.compile(r"^([+-])(\d{2}):?(\d{2})$")
_LOCALE_FORMATS = (
    ("%b %d, %Y at %I:%M:%S %p", True),
    ("%b %d, %Y at %I:%M %p", False),
    ("%B %d, %Y at %I:%M:%S %p", True),
    ("%B %d, %Y at %I:%M %p", False),
    ("%d %b %Y at %H:%M:%S", True),
    ("%d %b %Y at %H:%M", False),
    ("%Y-%m-%d %H:%M:%S", True),
    ("%Y-%m-%d %H:%M", False),
    ("%m/%d/%Y, %I:%M:%S %p", True),
    ("%m/%d/%Y, %I:%M %p", False),
    ("%Y-%m-%d", False),
)


def _parse_offset(text: str) -> timezone | None:
    match = _OFFSET_RE.match(text.strip())
    if not match:
        return None
    sign = 1 if match.group(1) == "+" else -1
    return timezone(timedelta(minutes=sign * (int(match.group(2)) * 60 + int(match.group(3)))))


def _parse_capture_dt(time_str: str, offset_str: str = "") -> datetime | None:
    if not time_str:
        return None
    cleaned = time_str.strip()
    try:
        dt = datetime.strptime(cleaned, "%Y:%m:%d %H:%M:%S")
    except ValueError:
        try:
            dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        except ValueError:
            return None
    if dt.tzinfo is None and offset_str:
        tz = _parse_offset(offset_str)
        if tz is not None:
            dt = dt.replace(tzinfo=tz)
    return dt


def _parse_ios_date(text: str) -> tuple[datetime | None, bool]:
    cleaned = text.strip().replace("\u202f", " ").replace("\u00a0", " ")
    if not cleaned:
        return None, False
    try:
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return dt, ("T" in cleaned or ":" in cleaned) and len(cleaned.split(":")) >= 3
    except ValueError:
        pass
    for fmt, has_seconds in _LOCALE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt), has_seconds
        except ValueError:
            continue
    return None, False


def _dates_compatible(ios_dt: datetime | None, has_seconds: bool, cap_dt: datetime | None) -> bool:
    if ios_dt is None or cap_dt is None:
        return True
    if ios_dt.tzinfo is not None and cap_dt.tzinfo is not None:
        diff = abs((ios_dt.astimezone(UTC) - cap_dt.astimezone(UTC)).total_seconds())
        return diff <= (5 if has_seconds else 120)
    # Without timezone on one side, compare as naive UTC-ish within ±26h and matching minute/second.
    a = ios_dt.replace(tzinfo=None)
    b = cap_dt.replace(tzinfo=None)
    diff = abs((a - b).total_seconds())
    if diff > 26 * 3600:
        return False
    if has_seconds:
        # Allow exact timezone-hour (or half-hour) offset difference while seconds match within ±5s.
        rem = diff % 1800
        return min(rem, 1800 - rem) <= 5
    rem = diff % 1800
    return min(rem, 1800 - rem) <= 120


def _dims_match(w1: int, h1: int, w2: int, h2: int) -> bool:
    if w1 <= 0 or h1 <= 0 or w2 <= 0 or h2 <= 0:
        return True
    return (w1 == w2 and h1 == h2) or (w1 == h2 and h1 == w2)


def _split_lines(value: object) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value]
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return []
    return [line.strip() for line in text.split("\n")]


def _parse_int(text: str) -> int:
    try:
        return int(float(text.strip()))
    except (ValueError, TypeError):
        return 0


def _optimize_jpeg_for_ipad(raw: bytes) -> bytes:
    """Keep full pixel dimensions, EXIF and ICC profile while cutting bloated Q100 Lightroom JPEGs ~4x."""
    if len(raw) <= FAST_REENCODE_MIN_BYTES:
        return raw
    try:
        with Image.open(io.BytesIO(raw)) as image:
            exif = image.info.get("exif")
            icc = image.info.get("icc_profile")
            out = io.BytesIO()
            params: dict[str, object] = {"format": "JPEG", "quality": FAST_JPEG_QUALITY, "subsampling": 2}
            if exif:
                params["exif"] = exif
            if icc:
                params["icc_profile"] = icc
            image.save(out, **params)
            compact = out.getvalue()
            return compact if len(compact) < len(raw) else raw
    except OSError:
        return raw


class Outbox:
    def __init__(self, library: Library) -> None:
        self.library = library
        self.state = library.state
        self._replace_batches: dict[str, dict] = {}
        self._photos_batches: dict[str, dict] = {}
        self._update_hints: dict[str, date] = {}
        self._prefetch_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="kira-ipad-prefetch")

    def close(self) -> None:
        self._prefetch_pool.shutdown(wait=False, cancel_futures=True)

    def shortcuts(self) -> dict[str, int]:
        """The version of each shortcut last seen on the iPad, 0 when it never ran."""
        seen = json.loads(self.state.get("ipad_shortcuts") or "{}")
        return {name: seen.get(name, 0) for name in SHORTCUT_VERSIONS}

    def shortcut_seen(self, name: str, version: int) -> None:
        with self.library.lock:
            seen = self.shortcuts()
            if seen[name] != version:
                self.state.set("ipad_shortcuts", json.dumps({**seen, name: version}))

    def update_hint(self, name: str) -> str:
        """What an outdated shortcut adds to its message, once a day since it asks for every photo it sends."""
        with self.library.lock:
            today = date.today()
            if self.shortcuts()[name] >= SHORTCUT_VERSIONS[name] or self._update_hints.get(name) == today:
                return ""
            self._update_hints[name] = today
            return f" · Update {name} on Kira's Mobile page"

    def replace_mode(self) -> str:
        if self.library.ipad_auto_backup:
            return "exact"  # The Photos hash must match the same Final on the PC.
        return "fast" if self.state.get("ipad_replace_mode") == "fast" else "exact"

    def set_replace_mode(self, mode: str) -> str:
        if mode not in {"exact", "fast"}:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Mode must be 'exact' or 'fast'")
        if mode == "fast" and self.library.ipad_auto_backup:
            raise KiraError(HTTPStatus.CONFLICT, "Mobile backup uses exact files for Google Photos matching.")
        self.state.set("ipad_replace_mode", mode)
        return mode

    def _pick(self, photo: dict, prefer: str) -> dict | None:
        """The file to edit: the RAW when there is one (unless JPEG is asked for), else the still original."""
        originals = [r for r in photo["files"] if r["role"] == "original" and not r.get("missing")]
        by_group = {format_group(r["name"]): r for r in originals}
        order = ("raw", "still") if prefer == "raw" else ("still", "raw")
        for group in order:
            if group in by_group:
                return by_group[group]
        final = self.library.effective_final(photo)
        return self.library.file_record(photo, final) if final else None

    def send(self, shoot_id: str, photo_ids: list[str], prefer: str = "raw", resend: bool = False) -> dict:
        queued, skipped, on_ipad = 0, [], []
        with self.library.lock:
            shoot = self.library.shoot(shoot_id)
            waiting = {
                (row["photo_id"], row["file_name"])
                for row in self.state.execute("SELECT photo_id, file_name FROM outbox WHERE state='waiting'")
            }
            # Any delivered copy counts, RAW or JPEG: Photos saves the still even when the RAW was queued.
            delivered = {
                row["photo_id"]
                for row in self.state.execute(
                    "SELECT photo_id FROM outbox WHERE shoot_id=? AND sent_at IS NOT NULL", (shoot["id"],)
                )
            }
            for photo_id in photo_ids:
                photo = shoot["photos"].get(str(photo_id))
                if photo is None:
                    continue
                if photo["id"] in delivered and not resend:
                    on_ipad.append(photo["stem"])
                    continue
                if photo.get("kind") == "video":
                    skipped.append(photo["stem"])
                    continue
                record = self._pick(photo, prefer)
                if record is None:
                    skipped.append(photo["stem"])
                    continue
                if (photo["id"], record["name"]) in waiting:
                    continue
                self.state.execute(
                    "INSERT INTO outbox (id, shoot_id, photo_id, file_name, state, queued_at) VALUES (?,?,?,?,?,?)",
                    (uuid.uuid4().hex[:12], shoot["id"], photo["id"], record["name"], "waiting", utc_now()),
                )
                queued += 1
        return {"queued": queued, "skipped": skipped, "on_ipad": on_ipad, "waiting": len(self.items("waiting"))}

    def to_send(self) -> dict[str, list[str]]:
        """Photos marked To edit that have no edit yet and were never queued for the iPad, by shoot."""
        with self.library.lock:
            queued = {row["photo_id"] for row in self.state.execute("SELECT photo_id FROM outbox")}
            found = {}
            for shoot in self.library.shoots.values():
                photos = [
                    photo["id"]
                    for photo in shoot["photos"].values()
                    if is_to_edit(photo)
                    and photo["id"] not in queued
                    and not photo.get("rejected")
                    and photo.get("kind") != "video"
                    and not any(record["role"] == "edit" for record in photo["files"])
                    and self._pick(photo, "raw")
                ]
                if photos:
                    found[shoot["id"]] = photos
            return found

    def items(self, state: str | None = None) -> list[dict]:
        sql = "SELECT * FROM outbox WHERE state!='cleared'"
        params: tuple = ()
        if state:
            sql += " AND state=?"
            params = (state,)
        result = []
        for row in self.state.execute(sql + " ORDER BY queued_at", params):
            item = dict(row)
            shoot = self.library.shoots.get(item["shoot_id"])
            photo = shoot["photos"].get(item["photo_id"]) if shoot else None
            if photo is None:
                continue
            item["shoot_name"] = shoot["name"]
            item["stem"] = photo["stem"]
            try:
                item["size"] = self.library.file_record(photo, item["file_name"]).get("size", 0)
            except KiraError:
                continue
            item["returned"] = any(
                r["role"] == "edit" and r.get("source") == "ipad" and r.get("added_at", "") >= item["queued_at"]
                for r in photo["files"]
            )
            result.append(item)
        return result

    def _photos_name(self, item: dict) -> str | None:
        """Use a camera still for a queued RAW. Never substitute a rendered preview."""
        name = item["file_name"]
        if format_group(name) == "raw":
            _, photo = self.library.photo(item["shoot_id"], item["photo_id"])
            still = self._pick(photo, "jpeg")
            if not still:
                return None
            name = still["name"]
        return name if Path(name).suffix.lower() in PHOTOS_EXTENSIONS else None

    def photos_batch(self, items: list[dict]) -> list[dict]:
        batch = []
        seen = set()
        with self.library.lock:
            for item in items:
                if item["state"] != "waiting":
                    continue
                name = self._photos_name(item)
                key = (item["shoot_id"], item["photo_id"], name)
                if name and key not in seen:
                    batch.append({**item, "file_name": name})
                    seen.add(key)
        return batch

    def photos_file(self, item_id: str, name: str) -> Path:
        rows = self.state.execute("SELECT * FROM outbox WHERE id=? AND state='waiting'", (item_id,))
        if not rows or self._photos_name(dict(rows[0])) != name:
            raise KiraError(HTTPStatus.NOT_FOUND, "Photo is no longer waiting for Apple Photos")
        return self._file_path({**dict(rows[0]), "file_name": name})

    def confirm_photos(self, item_id: str, name: str) -> None:
        # A RAW and its matching JPEG can both be queued. One Photos save satisfies both requests.
        with self.library.lock, self.state.lock, self.state.connection as db:
            row = db.execute("SELECT * FROM outbox WHERE id=? AND state='waiting'", (item_id,)).fetchone()
            if not row:
                return
            if self._photos_name(dict(row)) != name:
                raise KiraError(HTTPStatus.CONFLICT, "The queued file changed")
            _, photo = self.library.photo(row["shoot_id"], row["photo_id"])
            record = self.library.file_record(photo, name)
            if record["role"] == "original":
                db.execute("INSERT INTO ipad_photo_saves VALUES (?,?)", (item_id, record["sha256"]))
            rows = db.execute(
                "SELECT * FROM outbox WHERE shoot_id=? AND photo_id=? AND state='waiting'",
                (row["shoot_id"], row["photo_id"]),
            ).fetchall()
            for candidate in rows:
                if self._photos_name(dict(candidate)) == name:
                    state = "sent" if candidate["id"] == item_id else "cleared"
                    db.execute(
                        "UPDATE outbox SET state=?, sent_at=?, file_name=? WHERE id=?",
                        (state, utc_now(), name, candidate["id"]),
                    )

    def replacement_candidates(self, *, include_held: bool = False) -> dict[str, dict]:
        """Build a small catalog-only index. Verify file bytes separately, on demand."""
        since = (datetime.now(UTC) - timedelta(days=HINT_DAYS)).replace(microsecond=0).isoformat()
        candidates = {}
        with self.library.lock:
            ipad_backup = self.library.ipad_auto_backup
            for row in self.state.execute(
                """SELECT o.*, s.sha256 FROM outbox o JOIN ipad_photo_saves s ON o.id=s.item_id
                   WHERE o.state IN ('sent','cleared') AND o.sent_at>=? ORDER BY o.sent_at, o.id""",
                (since,),
            ):
                shoot = self.library.shoots.get(row["shoot_id"])
                photo = shoot["photos"].get(row["photo_id"]) if shoot else None
                if not photo or photo.get("rejected") or any(f["role"] == "live" for f in photo["files"]):
                    continue
                files = {r["name"]: r for r in photo["files"] if not r.get("missing")}
                original = files.get(row["file_name"])
                final = files.get(self.library.effective_final(photo))
                if not original or original["role"] != "original" or original["sha256"] != row["sha256"]:
                    continue
                if not final or final["role"] != "edit" or final.get("source") != "ipad":
                    continue
                if final.get("added_at", "") <= row["sent_at"] or original["sha256"] == final["sha256"]:
                    continue
                if any(Path(f["name"]).suffix.lower() not in {".jpg", ".jpeg"} for f in (original, final)):
                    continue
                # Lightroom's small export can arrive before the full export. Don't put
                # both on the camera roll. Pinning the small edit explicitly accepts it.
                held = (
                    ipad_backup
                    and not photo.get("final")
                    and 0 < max(final.get("width") or 0, final.get("height") or 0) <= 2048
                    and max(original.get("width") or 0, original.get("height") or 0) > 2048
                )
                if held and not include_held:
                    continue
                capture = photo.get("capture") or {}
                candidates[original["sha256"]] = {
                    "held": held,
                    "id": row["id"],
                    "stem": Path(original["name"]).stem,
                    "source": original["sha256"],
                    "target": final["sha256"],
                    "added_at": final["added_at"],
                    "sent_at": row["sent_at"],
                    "orig_width": int(original.get("width") or 0),
                    "orig_height": int(original.get("height") or 0),
                    "edit_width": int(final.get("width") or 0),
                    "edit_height": int(final.get("height") or 0),
                    "edit_size": int(final.get("size") or 0),
                    "capture_time": str(capture.get("time") or ""),
                    "capture_offset": str(capture.get("offset") or ""),
                    "original_path": self.library.file_path(shoot, photo, original),
                    "edit_path": self.library.file_path(shoot, photo, final),
                }
        return {item["id"]: item for item in candidates.values() if item["target"] not in candidates}

    def replacement_plan(self) -> list[dict]:
        seen = {
            (row["item_id"], row["edit_sha"]): (row["status"], row["saved"])
            for row in self.state.execute("SELECT * FROM ipad_replacements")
        }
        items = self.replacement_candidates(include_held=True).values()
        for item in items:
            item["status"], item["saved"] = seen.get((item["id"], item["target"]), ("pending", 0))
            if item["held"] and item["status"] == "pending":
                item["status"] = "waiting_full_size"
        return sorted(items, key=lambda item: (item["added_at"], item["id"]), reverse=True)

    def replacement_window(self, limit: int = REPLACE_BATCH_LIMIT) -> dict:
        """Compute the tightest indexed Date Taken window covering pending replacements."""
        pending = [item for item in self.replacement_plan() if item["status"] == "pending"][:limit]
        if not pending:
            return {"count": 0, "start": "", "end": ""}
        dates: list[datetime] = []
        for item in pending:
            dt = _parse_capture_dt(item.get("capture_time", ""), item.get("capture_offset", ""))
            if dt is None and item.get("sent_at"):
                dt = _parse_capture_dt(item["sent_at"])
            if dt is not None:
                dates.append(dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC))
        if not dates:
            now = datetime.now(UTC)
            low, high = now - timedelta(days=HINT_DAYS + 2), now + timedelta(days=2)
        else:
            low = min(dates) - timedelta(days=2)
            high = max(dates) + timedelta(days=2)
        return {
            "count": len(pending),
            "start": low.strftime("%Y-%m-%d 00:00:00"),
            "end": high.strftime("%Y-%m-%d 23:59:59"),
        }

    def _record_statuses(self, rows: list[tuple[str, str, str]]) -> None:
        if not rows:
            return
        self.state.executemany(
            """INSERT INTO ipad_replacements VALUES (?,?,?,?)
               ON CONFLICT(item_id, edit_sha) DO UPDATE SET status=excluded.status, saved=max(saved,excluded.saved)""",
            [
                (item_id, target, status, int(status in {"saved", "verified", "present"}))
                for item_id, target, status in rows
            ],
        )

    def match_replacements(self, payload: dict, limit: int = REPLACE_BATCH_LIMIT) -> dict:
        """Match Apple Photos window metadata against pending replacements in one server pass."""
        names = _split_lines(payload.get("names"))
        widths = _split_lines(payload.get("widths"))
        heights = _split_lines(payload.get("heights"))
        exts = _split_lines(payload.get("exts"))
        dates = _split_lines(payload.get("dates"))
        if not names or len(widths) != len(names) or len(heights) != len(names):
            return {
                "batch_id": "",
                "indices": [],
                "chunk_count": 0,
                "matched": 0,
                "to_download": 0,
                "summary": "Could not read photo metadata from Apple Photos. Nothing deleted.",
            }
        has_exts = len(exts) == len(names)
        has_dates = len(dates) == len(names)
        parsed_widths = [_parse_int(w) for w in widths]
        parsed_heights = [_parse_int(h) for h in heights]
        parsed_dates = [_parse_ios_date(d) for d in dates] if has_dates else [(None, False)] * len(names)

        by_name: dict[str, list[int]] = {}
        for pos, name in enumerate(names, start=1):
            by_name.setdefault(name.casefold(), []).append(pos)

        pending = [item for item in self.replacement_plan() if item["status"] == "pending"][:limit]
        matched_entries: list[tuple[int, dict, bool]] = []
        status_updates: list[tuple[str, str, str]] = []
        counts = {"present": 0, "missing": 0, "ambiguous": 0}

        for item in pending:
            stem = item["stem"]
            stem_key = stem.casefold()
            edit_key = f"{stem}-kira".casefold()
            cap_dt = _parse_capture_dt(item.get("capture_time", ""), item.get("capture_offset", ""))
            orig_w, orig_h = item.get("orig_width", 0), item.get("orig_height", 0)
            edit_w, edit_h = item.get("edit_width", 0), item.get("edit_height", 0)

            edit_present = bool(by_name.get(edit_key))
            orig_matches: list[int] = []
            for pos in by_name.get(stem_key, ()):
                idx = pos - 1
                if has_exts and exts[idx].lower().lstrip(".") not in {"", "jpg", "jpeg"}:
                    continue
                w, h = parsed_widths[idx], parsed_heights[idx]
                ios_dt, has_secs = parsed_dates[idx]
                if not _dates_compatible(ios_dt, has_secs, cap_dt):
                    continue
                if _dims_match(w, h, orig_w, orig_h):
                    orig_matches.append(pos)
                elif edit_w and edit_h and _dims_match(w, h, edit_w, edit_h):
                    edit_present = True

            if len(orig_matches) == 1:
                needs_download = not edit_present and not item["saved"]
                matched_entries.append((orig_matches[0], item, needs_download))
            elif len(orig_matches) > 1:
                counts["ambiguous"] += 1
                status_updates.append((item["id"], item["target"], "ambiguous"))
            elif edit_present:
                counts["present"] += 1
                status_updates.append((item["id"], item["target"], "present"))
            else:
                counts["missing"] += 1
                status_updates.append((item["id"], item["target"], "missing"))

        self._record_statuses(status_updates)

        if not matched_entries:
            parts = []
            if counts["present"]:
                parts.append(f"{counts['present']} already updated")
            if counts["missing"]:
                parts.append(f"{counts['missing']} not found in Photos")
            if counts["ambiguous"]:
                parts.append(f"{counts['ambiguous']} skipped (ambiguous)")
            detail = ", ".join(parts) or "no pending items"
            return {
                "batch_id": "",
                "indices": [],
                "chunk_count": 0,
                "matched": 0,
                "to_download": 0,
                "summary": f"No originals to replace ({detail}). Nothing deleted.",
            }

        fast = self.replace_mode() == "fast"
        chunk_bytes_limit = (200 * 1024 * 1024) if fast else REPLACE_CHUNK_BYTES
        chunk_items_limit = 16 if fast else REPLACE_CHUNK_ITEMS
        chunks: list[list[tuple[str, str]]] = []
        current: list[tuple[str, str]] = []
        current_bytes = 0
        for _, item, needs_download in matched_entries:
            if not needs_download:
                continue
            size = max(1, int(item.get("edit_size") or 0))
            if current and (len(current) >= chunk_items_limit or current_bytes + size > chunk_bytes_limit):
                chunks.append(current)
                current = []
                current_bytes = 0
            current.append((item["id"], item["target"]))
            current_bytes += size
        if current:
            chunks.append(current)

        batch_id = uuid.uuid4().hex[:16]
        with self.library.lock:
            self._replace_batches[batch_id] = {
                "items": [(item["id"], item["target"]) for _, item, _ in matched_entries],
                "chunks": chunks,
                "fast": fast,
                "prefetch": {},
            }
            if len(self._replace_batches) > 8:
                oldest = next(iter(self._replace_batches))
                self._replace_batches.pop(oldest, None)

        to_download = sum(len(chunk) for chunk in chunks)
        summary = f"Matched {len(matched_entries)} originals"
        if to_download:
            summary += f" ({to_download} edits to save in {len(chunks)} batch{'es' if len(chunks) != 1 else ''})"
        return {
            "batch_id": batch_id,
            "indices": [pos for pos, _, _ in matched_entries],
            "chunk_count": len(chunks),
            "matched": len(matched_entries),
            "to_download": to_download,
            "summary": summary,
        }

    def _build_replacement_chunk_bytes(
        self, entries: list[tuple[str, str]], chunk_index: int, *, fast: bool
    ) -> tuple[bytes, str]:
        """Verify originals and edits in parallel and pack one in-RAM uncompressed ZIP chunk."""
        candidates = self.replacement_candidates()
        resolved: list[dict] = []
        for item_id, target in entries:
            item = candidates.get(item_id)
            if not item or item["target"] != target:
                raise KiraError(HTTPStatus.CONFLICT, "An edit changed on the PC. Run Update Photos again.")
            resolved.append(item)

        def read_and_verify(item: dict) -> tuple[dict, bytes]:
            try:
                if sha256_file(item["original_path"]) != item["source"]:
                    raise KiraError(HTTPStatus.CONFLICT, "Could not verify an original on the library drive.")
                raw = item["edit_path"].read_bytes()
            except OSError as exc:
                raise KiraError(HTTPStatus.CONFLICT, "Could not read a file on the library drive.") from exc
            if hashlib.sha256(raw).hexdigest() != item["target"]:
                raise KiraError(HTTPStatus.CONFLICT, f"Could not verify {item['stem']} on the library drive.")
            payload = _optimize_jpeg_for_ipad(raw) if fast else raw
            return item, payload

        workers = min(os.cpu_count() or 4, 8 if fast else 4, max(1, len(resolved)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            verified = list(pool.map(read_and_verify, resolved))

        buf = io.BytesIO()
        used_names: set[str] = set()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
            for item, payload in verified:
                stem = safe_filename(item["stem"])
                member_name = f"{stem}-Kira.jpg"
                n = 1
                while member_name.casefold() in used_names:
                    n += 1
                    member_name = f"{stem}-Kira ({n}).jpg"
                used_names.add(member_name.casefold())
                info = zipfile.ZipInfo.from_file(item["edit_path"], member_name, strict_timestamps=False)
                info.file_size = len(payload)
                archive.writestr(info, payload, compress_type=zipfile.ZIP_STORED)
        return buf.getvalue(), f"Kira-Edits-{chunk_index + 1}.zip"

    def _schedule_prefetch(self, batch: dict, start_index: int) -> None:
        prefetch: dict[int, Future] = batch["prefetch"]
        total = len(batch["chunks"])
        for idx in range(start_index, min(total, start_index + 2)):
            if idx not in prefetch:
                entries = batch["chunks"][idx]
                fast = batch["fast"]
                prefetch[idx] = self._prefetch_pool.submit(self._build_replacement_chunk_bytes, entries, idx, fast=fast)

    def get_replacement_chunk(self, batch_id: str, chunk_index: int) -> tuple[bytes, str]:
        """Return one verified in-RAM ZIP chunk and prefetch upcoming chunks concurrently."""
        with self.library.lock:
            batch = self._replace_batches.get(batch_id)
            if not batch or chunk_index < 0 or chunk_index >= len(batch["chunks"]):
                raise KiraError(HTTPStatus.NOT_FOUND, "Replacement batch expired. Run Update Photos again.")
            if batch["fast"] and self.library.ipad_auto_backup:
                raise KiraError(HTTPStatus.CONFLICT, "Backup settings changed. Run Update Photos again.")
            future: Future | None = batch["prefetch"].pop(chunk_index, None)
            entries = batch["chunks"][chunk_index]
            fast = batch["fast"]
            self._schedule_prefetch(batch, chunk_index + 1)
        if future is not None:
            return future.result()
        return self._build_replacement_chunk_bytes(entries, chunk_index, fast=fast)

    def photos_chunk_batch(self, items: list[dict]) -> tuple[str, int]:
        """Group waiting Apple Photos items into ~160 MB uncompressed ZIP chunks for fast batch import."""
        chunks: list[list[tuple[str, str]]] = []
        current: list[tuple[str, str]] = []
        current_bytes = 0
        for item in items:
            size = max(1, int(item.get("size") or 0))
            if current and (len(current) >= PHOTOS_CHUNK_ITEMS or current_bytes + size > PHOTOS_CHUNK_BYTES):
                chunks.append(current)
                current = []
                current_bytes = 0
            current.append((item["id"], item["file_name"]))
            current_bytes += size
        if current:
            chunks.append(current)
        if not chunks:
            return "", 0
        batch_id = uuid.uuid4().hex[:16]
        with self.library.lock:
            self._photos_batches[batch_id] = {"chunks": chunks, "prefetch": {}}
            if len(self._photos_batches) > 8:
                oldest = next(iter(self._photos_batches))
                self._photos_batches.pop(oldest, None)
        return batch_id, len(chunks)

    def _build_photos_chunk_bytes(self, entries: list[tuple[str, str]], chunk_index: int) -> tuple[bytes, str]:
        paths = [(self.photos_file(item_id, name), name) for item_id, name in entries]

        def read_one(pair: tuple[Path, str]) -> tuple[Path, str, bytes]:
            path, name = pair
            return path, name, path.read_bytes()

        workers = min(4, max(1, len(paths)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            loaded = list(pool.map(read_one, paths))

        buf = io.BytesIO()
        used_names: set[str] = set()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED, allowZip64=False) as archive:
            for path, name, raw in loaded:
                member = safe_filename(name)
                stem, suffix = Path(member).stem, Path(member).suffix
                n = 1
                while member.casefold() in used_names:
                    n += 1
                    member = f"{stem} ({n}){suffix}"
                used_names.add(member.casefold())
                info = zipfile.ZipInfo.from_file(path, member, strict_timestamps=False)
                info.file_size = len(raw)
                archive.writestr(info, raw, compress_type=zipfile.ZIP_STORED)
        return buf.getvalue(), f"Kira-Photos-{chunk_index + 1}.zip"

    def get_photos_chunk(self, batch_id: str, chunk_index: int) -> tuple[bytes, str]:
        with self.library.lock:
            batch = self._photos_batches.get(batch_id)
            if not batch or chunk_index < 0 or chunk_index >= len(batch["chunks"]):
                raise KiraError(HTTPStatus.NOT_FOUND, "Photos batch expired. Tap Save to Photos again.")
            future: Future | None = batch["prefetch"].pop(chunk_index, None)
            entries = batch["chunks"][chunk_index]
            total = len(batch["chunks"])
            for idx in range(chunk_index + 1, min(total, chunk_index + 3)):
                if idx not in batch["prefetch"]:
                    batch["prefetch"][idx] = self._prefetch_pool.submit(
                        self._build_photos_chunk_bytes, batch["chunks"][idx], idx
                    )
        if future is not None:
            return future.result()
        return self._build_photos_chunk_bytes(entries, chunk_index)

    def confirm_photos_chunk(self, batch_id: str, chunk_index: int) -> None:
        with self.library.lock:
            batch = self._photos_batches.get(batch_id)
            if not batch or chunk_index < 0 or chunk_index >= len(batch["chunks"]):
                return
            entries = list(batch["chunks"][chunk_index])
        for item_id, name in entries:
            self.confirm_photos(item_id, name)

    def finish_replacement_batch(self, batch_id: str, stage: str) -> dict:
        if stage not in {"saved", "verified"}:
            raise KiraError(HTTPStatus.BAD_REQUEST, "Invalid replacement stage")
        with self.library.lock:
            batch = self._replace_batches.get(batch_id)
        if not batch:
            raise KiraError(HTTPStatus.NOT_FOUND, "Replacement batch expired")
        self._record_statuses([(item_id, target, stage) for item_id, target in batch["items"]])
        return {"ok": True, "count": len(batch["items"]), "stage": stage}

    def replacement(self, item_id: str, target: str, status: str = "") -> dict:
        item = self.replacement_candidates().get(item_id)
        if not item or item["target"] != target:
            raise KiraError(HTTPStatus.CONFLICT, "This edit changed. Refresh the Mobile page.")
        if status:
            if status not in {"checking", "missing", "ambiguous", "changed", "saved", "verified", "present", "failed"}:
                raise KiraError(HTTPStatus.BAD_REQUEST, "Invalid replacement status")
            self.state.execute(
                """INSERT INTO ipad_replacements VALUES (?,?,?,?)
                   ON CONFLICT(item_id, edit_sha) DO UPDATE SET status=excluded.status, saved=max(saved,excluded.saved)""",
                (item_id, target, status, int(status in {"saved", "verified", "present"})),
            )
        return item

    @staticmethod
    def replacement_verified(item: dict) -> bool:
        try:
            return (
                sha256_file(item["original_path"]) == item["source"]
                and sha256_file(item["edit_path"]) == item["target"]
            )
        except OSError:
            return False

    def received(self, limit: int) -> dict:
        """Show saved versions across shoots, independent of the outgoing queue."""
        self.library.prepare_edit_versions()
        with self.library.lock:
            versions = [
                (shoot, photo, record)
                for shoot in self.library.shoots.values()
                for photo in shoot["photos"].values()
                for record in self.library.version_files(photo, source="ipad")
                if not record.get("missing") and record["role"] in {"original", "edit", "copy"}
            ]
            versions.sort(key=lambda row: (row[2].get("added_at", ""), row[2]["sha256"]), reverse=True)
            pending = sum(item.get("source") == "ipad" for item in self.library.review_items())
            backed = {row["sha256"] for row in self.state.execute("SELECT sha256 FROM drive_sources")}
            items = [
                {
                    "shoot_id": shoot["id"],
                    "shoot_name": shoot["name"],
                    "photo_id": photo["id"],
                    "name": record["name"],
                    "role": record["role"],
                    "edit": record.get("edit"),
                    "width": record.get("width"),
                    "height": record.get("height"),
                    "added_at": record.get("added_at", ""),
                    "drive_backup": record["sha256"] in backed,
                }
                for shoot, photo, record in versions[:limit]
            ]
            return {"items": items, "total": len(versions), "review_count": pending}

    def file(self, item_id: str) -> tuple[Path, str]:
        rows = self.state.execute("SELECT * FROM outbox WHERE id=? AND state!='cleared'", (item_id,))
        if not rows:
            raise KiraError(HTTPStatus.NOT_FOUND, "Outbox item not found")
        path = self._file_path(dict(rows[0]))
        return path, path.name

    def _file_path(self, item: dict) -> Path:
        shoot, photo = self.library.photo(item["shoot_id"], item["photo_id"])
        record = self.library.file_record(photo, item["file_name"])
        path = self.library.file_path(shoot, photo, record)
        if not path.is_file():
            raise KiraError(HTTPStatus.SERVICE_UNAVAILABLE, f"{record['name']} is unavailable on the library drive")
        return path

    def download_batch(self) -> list[tuple[str, Path, str]]:
        with self.library.lock:
            files = [(item["id"], self._file_path(item)) for item in self.items("waiting")]
        names: set[str] = set()
        entries = []
        for item_id, path in files:
            name = safe_filename(path.name)
            stem, suffix = Path(name).stem, Path(name).suffix
            copy_number = 1
            while name.casefold() in names:
                copy_number += 1
                name = f"{stem} ({copy_number}){suffix}"
            names.add(name.casefold())
            entries.append((item_id, path, name))
        return entries

    def mark_sent(self, item_ids: list[str]) -> None:
        sent_at = utc_now()
        self.state.executemany(
            "UPDATE outbox SET state='sent', sent_at=? WHERE id=? AND state='waiting'",
            [(sent_at, item_id) for item_id in item_ids],
        )

    def remove(self, item_id: str) -> None:
        self.state.execute("DELETE FROM outbox WHERE id=? AND state!='cleared'", (item_id,))

    def clear(self) -> dict:
        with self.library.lock, self.state.lock, self.state.connection as db:
            # Keep records of downloads so Lightroom exports still match their originals.
            cleared = db.execute("UPDATE outbox SET state='cleared' WHERE state='sent'").rowcount
            cleared += db.execute("DELETE FROM outbox WHERE state='waiting'").rowcount
        return {"cleared": cleared}

    def _hints(self) -> tuple[set[str], str | None]:
        """Photos recently sent to the iPad, and the shoot most recently sent from."""
        since = (datetime.now(UTC) - timedelta(days=HINT_DAYS)).replace(microsecond=0).isoformat()
        rows = self.state.execute(
            "SELECT photo_id, shoot_id FROM outbox WHERE queued_at>=? ORDER BY queued_at", (since,)
        )
        hints = {row["photo_id"] for row in rows}
        shoot_id = rows[-1]["shoot_id"] if rows else None
        return hints, shoot_id if shoot_id in self.library.shoots else None

    def receive(self, staged: Path, name: str) -> dict:
        """File one upload from the iPad. ``staged`` must already sit on the library drive."""
        hints, shoot_id = self._hints()
        if shoot_id is None:
            shoot = self.library.find_shoot(INBOX_SHOOT) or self.library.create_shoot(INBOX_SHOOT)
            shoot_id = shoot["id"]
        result = self.library.ingest_file(
            staged, shoot_id, source_kind="ipad", original_name=name, hints=hints or None, consume=True
        )
        self.library.flush()
        return result
