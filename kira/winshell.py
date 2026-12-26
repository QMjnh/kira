"""The few Windows shell calls Kira makes itself, through ctypes instead of an extra package."""

from __future__ import annotations

import ctypes
import os
from collections.abc import Iterator
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path

from PIL import Image

IID_IMAGE_FACTORY = "{BCC18B79-BA16-442F-80C4-8A59C30C463B}"  # IShellItemImageFactory
THUMBNAIL_ONLY = 0x8  # SIIGBF_THUMBNAILONLY: fail rather than return the file type's icon
KEEP_STATE, SYSTEM_BUSY = 0x80000000, 0x1  # ES_CONTINUOUS, ES_SYSTEM_REQUIRED
REMOVABLE_DRIVE, FIXED_DRIVE = 2, 3  # DRIVE_REMOVABLE, DRIVE_FIXED
NO_DISK_PROMPTS = 0x1  # SEM_FAILCRITICALERRORS
SHARE_ALL, OPEN_EXISTING = 0x7, 3
DISK_PERFORMANCE = 0x70020  # IOCTL_DISK_PERFORMANCE


@contextmanager
def keep_awake() -> Iterator[None]:
    """Keep the PC from falling asleep by itself while this thread works. The screen may still turn off."""
    if os.name != "nt":
        yield
        return
    set_state = ctypes.windll.kernel32.SetThreadExecutionState
    set_state(ctypes.c_uint(KEEP_STATE | SYSTEM_BUSY))
    try:
        yield
    finally:
        set_state(ctypes.c_uint(KEEP_STATE))


def drives(kind: int) -> dict[str, str]:
    """Drives of one kind that are ready to use, as ``{root: label}``."""
    if os.name != "nt":
        return {}
    kernel32 = ctypes.WinDLL("kernel32")
    previous = wintypes.DWORD()
    # Windows would otherwise ask the user to insert a disk into an empty card reader.
    kernel32.SetThreadErrorMode(NO_DISK_PROMPTS, ctypes.byref(previous))
    try:
        found = {}
        for root in (f"{letter}:\\" for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
            if kernel32.GetDriveTypeW(root) == kind:
                label = ctypes.create_unicode_buffer(261)
                if kernel32.GetVolumeInformationW(root, label, len(label), None, None, None, None, 0):
                    found[root] = label.value
        return found
    finally:
        kernel32.SetThreadErrorMode(previous, None)


class _DiskPerformance(ctypes.Structure):
    _fields_ = [
        *((name, ctypes.c_int64) for name in ("read_bytes", "written_bytes", "read_time", "write_time", "idle_time")),
        *((name, wintypes.DWORD) for name in ("reads", "writes", "queue_depth", "splits")),
        ("query_time", ctypes.c_int64),
        ("device", wintypes.DWORD),
        ("manager", wintypes.WCHAR * 8),
    ]


def drive_idle_time(path: Path) -> tuple[int, int] | None:
    """How long the drive holding ``path`` has rested so far, and the time now, both in 100 ns.

    Every program's use of the drive counts. None where Windows does not measure it, as on a network drive.
    """
    if os.name != "nt" or not path.drive.endswith(":"):
        return None
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.CreateFileW.restype = wintypes.HANDLE
    # Asking for no access at all is what makes this work without administrator rights.
    volume = wintypes.HANDLE(kernel32.CreateFileW(rf"\\.\{path.drive}", 0, SHARE_ALL, None, OPEN_EXISTING, 0, None))
    if volume.value == wintypes.HANDLE(-1).value:
        return None
    try:
        counted, length = _DiskPerformance(), wintypes.DWORD()
        if not kernel32.DeviceIoControl(
            volume, DISK_PERFORMANCE, None, 0, ctypes.byref(counted), ctypes.sizeof(counted), ctypes.byref(length), None
        ):
            return None
        return counted.idle_time, counted.query_time
    finally:
        kernel32.CloseHandle(volume)


class Guid(ctypes.Structure):
    _fields_ = [("a", ctypes.c_uint32), ("b", ctypes.c_uint16), ("c", ctypes.c_uint16), ("d", ctypes.c_ubyte * 8)]


def guid(text: str) -> Guid:
    value = Guid()
    ctypes.oledll.ole32.CLSIDFromString(text, ctypes.byref(value))
    return value


def com_call(pointer: ctypes.c_void_p, index: int, types: tuple = (), *arguments) -> None:
    """Call method ``index`` of a COM interface; failures raise OSError."""
    table = ctypes.cast(pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, *types)(table[index])(pointer, *arguments)


class _BitmapHeader(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("width", wintypes.LONG),
        ("height", wintypes.LONG),
        ("planes", wintypes.WORD),
        ("bits", wintypes.WORD),
        ("compression", wintypes.DWORD),
        ("image_size", wintypes.DWORD),
        ("x_resolution", wintypes.LONG),
        ("y_resolution", wintypes.LONG),
        ("colors_used", wintypes.DWORD),
        ("colors_important", wintypes.DWORD),
    ]


def _take_bitmap(bitmap: wintypes.HBITMAP) -> Image.Image:
    """Copy a GDI bitmap into an image and free it."""
    gdi32, user32 = ctypes.WinDLL("gdi32"), ctypes.WinDLL("user32")
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = (wintypes.HWND, wintypes.HDC)
    gdi32.GetDIBits.argtypes = (
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(_BitmapHeader),
        wintypes.UINT,
    )
    gdi32.DeleteObject.argtypes = (wintypes.HGDIOBJ,)
    screen = user32.GetDC(None)
    try:
        header = _BitmapHeader(size=ctypes.sizeof(_BitmapHeader))
        if not gdi32.GetDIBits(screen, bitmap, 0, 0, None, ctypes.byref(header), 0):  # only fills in the size
            raise OSError("Windows returned an unreadable thumbnail")
        width, height = header.width, abs(header.height)
        header = _BitmapHeader(size=ctypes.sizeof(_BitmapHeader), width=width, height=-height, planes=1, bits=32)
        pixels = ctypes.create_string_buffer(width * height * 4)
        if not gdi32.GetDIBits(screen, bitmap, 0, height, pixels, ctypes.byref(header), 0):
            raise OSError("Windows returned an unreadable thumbnail")
    finally:
        user32.ReleaseDC(None, screen)
        gdi32.DeleteObject(bitmap)
    return Image.frombuffer("RGB", (width, height), pixels.raw, "raw", "BGRX", 0, 1)


def video_frame(path: Path, size: int = 1600) -> Image.Image:
    """The frame File Explorer shows for a video, already upright. OSError when Windows cannot decode it."""
    ole32 = ctypes.oledll.ole32
    try:
        ole32.CoInitialize(None)
        initialized = True
    except OSError:
        initialized = False  # this thread already runs COM in another mode, which works here too
    try:
        factory, bitmap = ctypes.c_void_p(), wintypes.HBITMAP()
        ctypes.oledll.shell32.SHCreateItemFromParsingName(
            ctypes.c_wchar_p(str(path)), None, ctypes.byref(guid(IID_IMAGE_FACTORY)), ctypes.byref(factory)
        )
        try:
            com_call(
                factory,
                3,  # GetImage
                (wintypes.SIZE, ctypes.c_int, ctypes.POINTER(wintypes.HBITMAP)),
                wintypes.SIZE(size, size),
                THUMBNAIL_ONLY,
                ctypes.byref(bitmap),
            )
        finally:
            com_call(factory, 2)  # Release
        return _take_bitmap(bitmap)
    finally:
        if initialized:
            ole32.CoUninitialize()
