"""Non-destructive quick-edit adjustments for photo triage and optional JPEG export.

Quick edits are lightweight parameters stored per photo in ``_kira.json`` so the user
can test brightness, contrast, crop, rotation, and shear while deciding which shots
to pick for full editing (or optionally bake one into a new ``_editN.jpg`` version).
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from http import HTTPStatus
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from .errors import KiraError

BRIGHTNESS_MIN, BRIGHTNESS_MAX = -100.0, 100.0
CONTRAST_MIN, CONTRAST_MAX = -100.0, 100.0
ANGLE_MIN, ANGLE_MAX = -45.0, 45.0
SHEAR_MIN, SHEAR_MAX = -30.0, 30.0
MIN_CROP_SIZE = 0.05
EPSILON = 1e-4

DEFAULT_CROP = {"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0}
DEFAULT_QUICK_EDIT = {
    "brightness": 0.0,
    "contrast": 0.0,
    "rotate90": 0,
    "angle": 0.0,
    "shear_x": 0.0,
    "shear_y": 0.0,
    "crop": dict(DEFAULT_CROP),
}


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _number(value: object, name: str, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise KiraError(HTTPStatus.BAD_REQUEST, f"{name} must be a number")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise KiraError(HTTPStatus.BAD_REQUEST, f"{name} must be finite")
    return numeric


def _clean_float(value: float, places: int = 1) -> float | int:
    rounded = round(value, places)
    if abs(rounded) < 10 ** (-places):
        return 0
    if rounded == int(rounded):
        return int(rounded)
    return rounded


def normalize_quick_edit(raw: object) -> dict | None:
    """Validate and normalize a quick-edit payload. Returns ``None`` for identity/reset."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise KiraError(HTTPStatus.BAD_REQUEST, "quick_edit must be an object or null")

    brightness = _clamp(_number(raw.get("brightness", 0), "brightness"), BRIGHTNESS_MIN, BRIGHTNESS_MAX)
    contrast = _clamp(_number(raw.get("contrast", 0), "contrast"), CONTRAST_MIN, CONTRAST_MAX)

    raw_rot = raw.get("rotate90", 0)
    if isinstance(raw_rot, bool) or not isinstance(raw_rot, (int, float)) or not math.isfinite(float(raw_rot)):
        raise KiraError(HTTPStatus.BAD_REQUEST, "rotate90 must be 0, 90, 180, or 270")
    rotate90 = (round(float(raw_rot) / 90.0) * 90) % 360

    angle = _clamp(_number(raw.get("angle", 0), "angle"), ANGLE_MIN, ANGLE_MAX)
    shear_x = _clamp(_number(raw.get("shear_x", 0), "shear_x"), SHEAR_MIN, SHEAR_MAX)
    shear_y = _clamp(_number(raw.get("shear_y", 0), "shear_y"), SHEAR_MIN, SHEAR_MAX)

    raw_crop = raw.get("crop")
    if raw_crop is None:
        cx, cy, cw, ch = 0.0, 0.0, 1.0, 1.0
    else:
        if not isinstance(raw_crop, dict):
            raise KiraError(HTTPStatus.BAD_REQUEST, "crop must be an object")
        cx = _clamp(_number(raw_crop.get("x", 0.0), "crop.x"), 0.0, 1.0 - MIN_CROP_SIZE)
        cy = _clamp(_number(raw_crop.get("y", 0.0), "crop.y"), 0.0, 1.0 - MIN_CROP_SIZE)
        cw = _clamp(_number(raw_crop.get("w", 1.0), "crop.w", 1.0), MIN_CROP_SIZE, 1.0)
        ch = _clamp(_number(raw_crop.get("h", 1.0), "crop.h", 1.0), MIN_CROP_SIZE, 1.0)
        if cx + cw > 1.0:
            cw = max(MIN_CROP_SIZE, 1.0 - cx)
            if cx + cw > 1.0:
                cx = max(0.0, 1.0 - cw)
        if cy + ch > 1.0:
            ch = max(MIN_CROP_SIZE, 1.0 - cy)
            if cy + ch > 1.0:
                cy = max(0.0, 1.0 - ch)

    normalized = {
        "brightness": _clean_float(brightness, 1),
        "contrast": _clean_float(contrast, 1),
        "rotate90": int(rotate90),
        "angle": _clean_float(angle, 1),
        "shear_x": _clean_float(shear_x, 1),
        "shear_y": _clean_float(shear_y, 1),
        "crop": {"x": round(cx, 5), "y": round(cy, 5), "w": round(cw, 5), "h": round(ch, 5)},
    }
    if is_identity(normalized):
        return None
    return normalized


def is_identity(qe: dict | None) -> bool:
    if not qe:
        return True
    crop = qe.get("crop") or DEFAULT_CROP
    return (
        abs(float(qe.get("brightness", 0))) < EPSILON
        and abs(float(qe.get("contrast", 0))) < EPSILON
        and int(qe.get("rotate90", 0)) % 360 == 0
        and abs(float(qe.get("angle", 0))) < EPSILON
        and abs(float(qe.get("shear_x", 0))) < EPSILON
        and abs(float(qe.get("shear_y", 0))) < EPSILON
        and abs(float(crop.get("x", 0))) < EPSILON
        and abs(float(crop.get("y", 0))) < EPSILON
        and abs(float(crop.get("w", 1)) - 1.0) < EPSILON
        and abs(float(crop.get("h", 1)) - 1.0) < EPSILON
    )


def quick_edit_hash(qe: dict | None) -> str:
    """Short stable hash of a normalized quick-edit dict, or empty string when absent."""
    if not qe or is_identity(qe):
        return ""
    encoded = json.dumps(qe, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:12]


def brightness_factor(brightness: float) -> float:
    """Photographic exposure multiplier: -100 -> 0.25x (-2 EV), 0 -> 1x, +100 -> 4x (+2 EV)."""
    return 2.0 ** (float(brightness) / 50.0)


def contrast_factor(contrast: float) -> float:
    """Contrast multiplier around mid-gray: -100 -> 0.5x, 0 -> 1x, +100 -> 2x."""
    return 2.0 ** (float(contrast) / 100.0)


def inverse_geometry_matrix(angle: float, shear_x: float, shear_y: float) -> tuple[float, float, float, float]:
    """Return ``(a, b, c, d)`` of ``M^-1`` where ``M = Shear(shear_x, shear_y) * Rotate(angle)``."""
    theta = math.radians(float(angle))
    cos_t = math.cos(theta)
    sin_t = math.sin(theta)
    sx = math.tan(math.radians(float(shear_x)))
    sy = math.tan(math.radians(float(shear_y)))

    # Forward linear matrix M = S * R:
    m00 = cos_t + sx * sin_t
    m01 = -sin_t + sx * cos_t
    m10 = sy * cos_t + sin_t
    m11 = -sy * sin_t + cos_t

    det = m00 * m11 - m01 * m10
    if abs(det) < 1e-9:
        return (1.0, 0.0, 0.0, 1.0)
    return (m11 / det, -m01 / det, -m10 / det, m00 / det)


def inscribed_crop(
    width: float, height: float, angle: float, shear_x: float, shear_y: float, aspect: float | None = None
) -> dict[str, float]:
    """Largest centered axis-aligned crop inside the transformed image with no blank corners."""
    w = float(width)
    h = float(height)
    if w <= 0 or h <= 0:
        return dict(DEFAULT_CROP)
    a, b, c, d = inverse_geometry_matrix(angle, shear_x, shear_y)
    ratio = float(aspect) if (aspect and aspect > 0) else (w / h)
    half_w = w / 2.0
    half_h = h / 2.0

    denom_x = abs(a) * ratio + abs(b)
    denom_y = abs(c) * ratio + abs(d)
    candidates = [half_h, half_w / ratio]
    if denom_x > 1e-9:
        candidates.append(half_w / denom_x)
    if denom_y > 1e-9:
        candidates.append(half_h / denom_y)
    v_max = max(0.0, min(candidates))
    u_max = ratio * v_max

    cw = _clamp((2.0 * u_max) / w, MIN_CROP_SIZE, 1.0)
    ch = _clamp((2.0 * v_max) / h, MIN_CROP_SIZE, 1.0)
    return {"x": round((1.0 - cw) / 2.0, 5), "y": round((1.0 - ch) / 2.0, 5), "w": round(cw, 5), "h": round(ch, 5)}


def _tone_lut(brightness: float, contrast: float) -> list[int]:
    b_mult = brightness_factor(brightness)
    c_mult = contrast_factor(contrast)
    lut: list[int] = []
    for value in range(256):
        lit = min(255.0, max(0.0, value * b_mult))
        contrasted = (lit - 127.5) * c_mult + 127.5
        lut.append(int(round(min(255.0, max(0.0, contrasted)))))
    return lut


def apply_quick_edit(image: Image.Image, qe: dict | None) -> Image.Image:
    """Apply quick-edit geometry and tone adjustments to an upright RGB Pillow image."""
    normalized = normalize_quick_edit(qe)
    result = image if image.mode == "RGB" else image.convert("RGB")
    if normalized is None:
        return result.copy()

    rotate90 = int(normalized["rotate90"])
    if rotate90 == 90:
        result = result.transpose(Image.Transpose.ROTATE_270)
    elif rotate90 == 180:
        result = result.transpose(Image.Transpose.ROTATE_180)
    elif rotate90 == 270:
        result = result.transpose(Image.Transpose.ROTATE_90)

    width, height = result.size
    crop = normalized["crop"]
    crop_x = crop["x"] * width
    crop_y = crop["y"] * height
    out_w = max(1, int(round(crop["w"] * width)))
    out_h = max(1, int(round(crop["h"] * height)))

    angle = float(normalized["angle"])
    shear_x = float(normalized["shear_x"])
    shear_y = float(normalized["shear_y"])
    has_affine = abs(angle) >= EPSILON or abs(shear_x) >= EPSILON or abs(shear_y) >= EPSILON
    has_crop = (
        abs(crop["x"]) >= EPSILON
        or abs(crop["y"]) >= EPSILON
        or abs(crop["w"] - 1.0) >= EPSILON
        or abs(crop["h"] - 1.0) >= EPSILON
    )

    if has_affine:
        a, b, c, d = inverse_geometry_matrix(angle, shear_x, shear_y)
        cx = width / 2.0
        cy = height / 2.0
        # Output pixel (x_out, y_out) sits at (crop_x + x_out + 0.5, crop_y + y_out + 0.5) in canvas space.
        dx0 = crop_x - cx
        dy0 = crop_y - cy
        e = a * dx0 + b * dy0 + cx
        f = c * dx0 + d * dy0 + cy
        result = result.transform(
            (out_w, out_h),
            Image.Transform.AFFINE,
            (a, b, e, c, d, f),
            resample=Image.Resampling.BICUBIC,
            fillcolor=(16, 21, 18),
        )
    elif has_crop:
        left = max(0, min(width - 1, int(round(crop_x))))
        top = max(0, min(height - 1, int(round(crop_y))))
        right = max(left + 1, min(width, left + out_w))
        bottom = max(top + 1, min(height, top + out_h))
        result = result.crop((left, top, right, bottom))

    brightness = float(normalized["brightness"])
    contrast = float(normalized["contrast"])
    if abs(brightness) >= EPSILON or abs(contrast) >= EPSILON:
        lut = _tone_lut(brightness, contrast)
        result = result.point(lut * 3)

    return result


def render_quick_edit_jpeg(
    source: Path,
    qe: dict,
    *,
    is_raw: bool = False,
    raw_preview_fn: Callable[[Path], Image.Image | None] | None = None,
    capture: dict | None = None,
    quality: int = 92,
) -> bytes:
    """Render a full-resolution JPEG edit from ``source`` with capture EXIF preserved."""
    if is_raw:
        if raw_preview_fn is None:
            raise KiraError(HTTPStatus.UNPROCESSABLE_ENTITY, "This RAW file has no embedded preview to edit")
        opened = raw_preview_fn(source)
        if opened is None:
            raise KiraError(HTTPStatus.UNPROCESSABLE_ENTITY, "This RAW file has no embedded preview to edit")
    else:
        opened = Image.open(source)

    with opened:
        upright = ImageOps.exif_transpose(opened)
        edited = apply_quick_edit(upright, qe)

    exif = Image.Exif()
    exif[0x0112] = 1  # Orientation: already upright
    exif[0x0131] = "Kira Quick Edit"
    if capture:
        if capture.get("make"):
            exif[0x010F] = str(capture["make"])
        if capture.get("model"):
            exif[0x0110] = str(capture["model"])
        detail = exif.get_ifd(0x8769)
        if capture.get("time"):
            detail[0x9003] = str(capture["time"])
        if capture.get("subsec"):
            detail[0x9291] = str(capture["subsec"])
        if capture.get("offset"):
            detail[0x9011] = str(capture["offset"])

    buffer = BytesIO()
    edited.save(buffer, format="JPEG", quality=quality, subsampling=0, exif=exif.tobytes())
    return buffer.getvalue()
