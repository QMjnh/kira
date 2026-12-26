"""Kira entry point: argument parsing and server startup."""

from __future__ import annotations

import _thread
import argparse
import http.client
import json
import os
import sys
import threading
import webbrowser
from http import HTTPStatus
from pathlib import Path

from . import APP_NAME, APP_VERSION, logs
from .api import KiraHTTPServer, discover_local_ip
from .app import KiraApp
from .errors import KiraError
from .logs import log
from .paths import APP_ROOT, installed_data_dir, profile_root
from .writer import WriterLease

STATIC_ROOT = APP_ROOT / "web"


def build_server(host: str, port: int, data_dir: Path) -> KiraHTTPServer:
    lease = WriterLease(data_dir.resolve())
    try:
        app = KiraApp(data_dir, APP_ROOT)
        try:
            server = KiraHTTPServer((host, port), app, STATIC_ROOT)
        except OSError as exc:
            raise KiraError(
                HTTPStatus.CONFLICT,
                f"Another program is using port {port}. Close it, or start Kira with --port and another number.",
            ) from exc
        server.writer_lease = lease
        return server
    except BaseException:
        lease.close()
        raise


def running_version(port: int) -> str | None:
    """The version of a Kira already answering on this PC, or None.

    Binding the port is not enough to tell: Windows allows it while an older Kira listens on every address.
    """
    # Windows takes two seconds to report a closed local port, while an open one answers at once.
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=0.3)
    try:
        connection.connect()
        connection.sock.settimeout(3)
        connection.request("GET", "/api/system")
        payload = json.loads(connection.getresponse().read(4096))
        return str(payload["version"]) if payload["name"] == APP_NAME else None
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        return None
    finally:
        connection.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Kira — connects your camera, phone, PC and cloud into one photo workflow"
    )
    parser.add_argument(
        "--host", help="Listen on this address only, instead of turning mobile access on and off in Kira"
    )
    parser.add_argument("--port", type=int, default=8787, help="TCP port")
    folder = parser.add_mutually_exclusive_group()
    folder.add_argument(
        "--data-dir",
        type=Path,
        default=APP_ROOT / "kira-data",
        help="Folder for Kira's catalog and settings (the photos and their previews are on the library drive)",
    )
    folder.add_argument(
        "--installed", action="store_true", help="Keep that folder in the Windows profile, outside the program folder"
    )
    parser.add_argument("--no-open", action="store_true", help="Do not open the desktop dashboard")
    parser.add_argument(
        "--stop-with-stdin", action="store_true", help="Stop when standard input closes, as when the desktop app exits"
    )
    return parser.parse_args()


def _stop_with_stdin() -> None:
    try:
        while os.read(0, 4096):
            pass
    except OSError:
        pass
    _thread.interrupt_main()  # the same clean stop as Ctrl+C


def start_server(args: argparse.Namespace) -> KiraHTTPServer:
    version = running_version(args.port)
    if version:
        raise KiraError(
            HTTPStatus.CONFLICT, f"Kira {version} is already running at http://127.0.0.1:{args.port}. Stop it first."
        )
    # Elsewhere one port cannot be open to this PC and to the network separately, so there it is always both.
    host = args.host or ("127.0.0.1" if os.name == "nt" else "0.0.0.0")
    server = build_server(host, args.port, installed_data_dir() if args.installed else args.data_dir)
    server.installed = args.installed
    if not args.host and server.app.network_enabled:
        try:
            server.set_network(True)
        except OSError as exc:
            log.warning("Mobile devices cannot connect: another program uses port %s (%s)", args.port, exc)
    server.app.tiles.start()
    return server


def main() -> None:
    args = parse_args()
    logs.start((profile_root() if args.installed else args.data_dir) / "logs")
    if args.stop_with_stdin:
        threading.Thread(target=_stop_with_stdin, name="kira-stdin", daemon=True).start()
    try:
        while run(args):
            args.no_open = True  # restarting on another working folder; the dashboard is already open
    except KiraError as exc:
        log.error("Kira could not start: %s", exc)
        raise SystemExit(1) from exc
    except KeyboardInterrupt:
        pass
    except Exception:
        log.exception("Kira stopped unexpectedly")
        raise SystemExit(1) from None


def run(args: argparse.Namespace) -> bool:
    """Serve until stopped. True when Kira should start again, on the working folder chosen meanwhile."""
    server = start_server(args)
    actual_port = server.server_address[1]
    local_url = f"http://127.0.0.1:{actual_port}"
    ipad_url = (
        f"http://{discover_local_ip()}:{actual_port}" if server.on_network else "off (turn on from the Mobile page)"
    )
    log.info("Kira %s started at %s, working folder %s", APP_VERSION, local_url, server.app.root)
    if sys.stdout is not None:
        print()
        print(f"Kira {APP_VERSION} is running")
        print(f"Desktop dashboard: {local_url}")
        print(f"Mobile address: {ipad_url}")
        print(f"Pairing code:   {server.app.pair_code}")
        print(f"Data folder:    {server.app.root}")
        print(f"Library:        {server.app.library.root or 'not chosen yet'}")
        print("Press Ctrl+C to stop Kira.")
        print(flush=True)
    if not args.no_open:
        threading.Timer(0.7, lambda: webbrowser.open(local_url)).start()
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        log.info("Stopping Kira")
        server.server_close()
    return server.restart


if __name__ == "__main__":
    main()
