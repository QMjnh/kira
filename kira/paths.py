"""Where Kira's program files are, and where an installed Kira keeps its working data.

A source checkout keeps its data in ``kira-data`` next to the code. An installed Kira cannot: updates
replace its program folder. It uses the Windows profile instead, or the working folder of an older Kira
when the user points it there.
"""

from __future__ import annotations

import json
import os
import shutil
from http import HTTPStatus
from pathlib import Path

from .errors import KiraError
from .media import atomic_json_write
from .writer import WriterLease

APP_ROOT = Path(__file__).resolve().parent.parent
CLIENT_FILE = "google-oauth-client.json"


def profile_root() -> Path:
    return Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share") / "Kira"


def _pointer() -> Path:
    return profile_root() / "data-folder.json"


def installed_data_dir() -> Path:
    """The working folder of an installed Kira: the adopted one, or its own in the Windows profile."""
    if not _pointer().exists():
        return profile_root() / "data"
    try:
        folder = Path(json.loads(_pointer().read_text(encoding="utf-8"))["path"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise KiraError(HTTPStatus.CONFLICT, f"Could not read {_pointer()}. Delete it to start fresh.") from exc
    if not (folder / "config.json").is_file():
        # Starting empty here would look as if the user's settings and history were gone.
        raise KiraError(HTTPStatus.CONFLICT, f"Kira's working folder {folder} is not available. Reconnect its drive.")
    return folder


def adopt_data_dir(value: str, current: Path) -> Path:
    """Use an older Kira's working folder from the next start on. Its files stay where they are."""
    chosen = Path(str(value).strip()).expanduser()
    folder = next((path for path in (chosen, chosen / "kira-data") if (path / "config.json").is_file()), None)
    if not chosen.is_absolute() or folder is None or not (folder / "kira.sqlite3").is_file():
        raise KiraError(HTTPStatus.BAD_REQUEST, "That is not a Kira working folder. Choose the one named kira-data.")
    folder = folder.resolve()
    if folder == current.resolve():
        raise KiraError(HTTPStatus.CONFLICT, "Kira already uses this folder")
    WriterLease(folder).close()  # refuses while the older Kira is still running
    # A checkout keeps the Google credentials beside its working folder, where this Kira does not look.
    client = folder.parent / CLIENT_FILE
    if client.is_file() and not (folder / CLIENT_FILE).exists():
        shutil.copyfile(client, folder / CLIENT_FILE)
    profile_root().mkdir(parents=True, exist_ok=True)
    atomic_json_write(_pointer(), {"path": str(folder)})
    return folder
