"""Shared HTTP sessions for Google APIs and media transfers, and a parallel ``Range`` downloader for large files."""

from __future__ import annotations

import hashlib
import os
import threading
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from typing import Any, NamedTuple

import requests
from requests.adapters import HTTPAdapter
from requests.cookies import RequestsCookieJar
from urllib3.util.retry import Retry

from .media import CHUNK_COPY_SIZE

POOL_SIZE = 64
RANGE_MIN_BYTES = 6 * 1024 * 1024
RANGE_CHUNK_BYTES = 2 * 1024 * 1024
RANGE_STREAMS = 6
# Bodies up to this size are buffered before a locked write instead of streamed.
SMALL_BODY_BYTES = 16 * 1024 * 1024
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_RETRY_ATTEMPTS = 4
_RETRY_BACKOFF_SECONDS = 0.35
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_RANGE_READ_BYTES = 256 * 1024

_state = threading.local()


class SizeExceeded(ValueError):
    """The response body grew past the caller's ``max_size``."""


class Download(NamedTuple):
    sha256: str
    sha1: bytes | None
    size: int
    headers: dict[str, str]


def _ca_verify() -> str | bool:
    for env in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE"):
        value = os.environ.get(env, "").strip()
        if value and Path(value).is_file():
            return value
    return True


def lower_headers(headers: Any) -> dict[str, str]:
    return {key.lower(): value for key, value in headers.items()}


class _OneCookiePerHost(RequestsCookieJar):
    """Lets a renewed cookie replace the saved one when only the dot before the host differs.

    A sign-in saved through curl, up to 1.0.0, holds hosts with that dot and Google renews them without it.
    Google refuses a request that carries both.
    """

    def set_cookie(self, cookie: Cookie, *args: Any, **kwargs: Any) -> None:
        host = cookie.domain.removeprefix(".")
        with suppress(KeyError):
            self.clear(host if cookie.domain != host else f".{host}", cookie.path, cookie.name)
        super().set_cookie(cookie, *args, **kwargs)


def new_session(cookies: CookieJar | None = None) -> requests.Session:
    session = requests.Session()
    session.cookies = _OneCookiePerHost()
    retry = Retry(
        total=_RETRY_ATTEMPTS,
        backoff_factor=_RETRY_BACKOFF_SECONDS,
        status_forcelist=tuple(RETRY_STATUSES),
        allowed_methods=_IDEMPOTENT_METHODS,
        raise_on_status=False,
    )
    adapter = HTTPAdapter(pool_connections=POOL_SIZE, pool_maxsize=POOL_SIZE, max_retries=retry)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.verify = _ca_verify()
    if cookies is not None:
        session.cookies.update(cookies)
    return session


def get_session() -> requests.Session:
    """This thread's session, so its connections stay open between requests."""
    session = getattr(_state, "session", None)
    if session is None:
        session = _state.session = new_session()
    return session


def request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: Any = None,
    timeout: float | tuple[float, float] = 60,
    stream: bool = False,
) -> requests.Response:
    """Execute an HTTP request over this thread's kept-alive connections."""
    return get_session().request(method, url, headers=headers, data=data, timeout=timeout, stream=stream)


# -- Downloads ------------------------------------------------------------------------


class _Digest:
    """SHA-256 (and optionally SHA-1) of a byte stream, enforcing an optional size cap."""

    def __init__(self, sha1: bool, max_size: int | None = None) -> None:
        self.sha256 = hashlib.sha256()
        self.sha1 = hashlib.sha1() if sha1 else None
        self.max_size = max_size
        self.size = 0

    def update(self, chunk: bytes) -> None:
        self.size += len(chunk)
        if self.max_size is not None and self.size > self.max_size:
            raise SizeExceeded(f"Response exceeded {self.max_size} bytes")
        self.sha256.update(chunk)
        if self.sha1 is not None:
            self.sha1.update(chunk)

    def result(self, headers: dict[str, str]) -> Download:
        return Download(self.sha256.hexdigest(), self.sha1.digest() if self.sha1 else None, self.size, headers)


def _raise_if_set(*events: threading.Event | None) -> None:
    if any(event is not None and event.is_set() for event in events):
        raise InterruptedError("Download cancelled")


def _body_chunks(response: Any, chunk_size: int, *stop: threading.Event | None) -> Iterator[bytes]:
    for chunk in response.iter_content(chunk_size):
        if chunk:
            _raise_if_set(*stop)
            yield chunk


def download_file(
    url: str,
    destination: Path,
    *,
    headers: dict[str, str] | None = None,
    expected_size: int | None = None,
    max_size: int | None = None,
    range_threshold: int = RANGE_MIN_BYTES,
    range_chunk: int = RANGE_CHUNK_BYTES,
    streams: int = RANGE_STREAMS,
    timeout: float | tuple[float, float] = (15, 180),
    cancelled: threading.Event | None = None,
    session_getter: Callable[[], Any] = get_session,
    validate_response: Callable[[Any], None] | None = None,
    compute_sha1: bool = False,
    write_lock: threading.Lock | None = None,
    mode: str = "xb",
) -> Download:
    """Download ``url`` into ``destination``, computing SHA-256 (and optional SHA-1) in one pass.

    For large files (>= ``range_threshold``) with a known ``expected_size``, fetches chunks in
    parallel using HTTP ``Range`` requests over a bounded sliding window (<= ``streams`` chunks
    in flight), writing sequentially in order so disk writes stay contiguous and RAM stays bounded.
    Automatically falls back to single-stream if the server returns HTTP 200 instead of 206.

    ``write_lock`` serializes small-file writes to a shared staging disk; ``validate_response``
    runs on every response before its body is read. Raises ``InterruptedError`` when
    ``cancelled`` is set and ``SizeExceeded`` past ``max_size``.
    """
    headers = dict(headers or {})
    if expected_size is not None and expected_size >= range_threshold and streams > 1:
        ranged = _download_ranged(
            url,
            destination,
            headers,
            expected_size,
            range_chunk=range_chunk,
            streams=streams,
            timeout=timeout,
            cancelled=cancelled,
            session_getter=session_getter,
            validate_response=validate_response,
            compute_sha1=compute_sha1,
            mode=mode,
        )
        if ranged is not None:
            return ranged
    return _download_single(
        url,
        destination,
        headers,
        max_size=max_size,
        timeout=timeout,
        cancelled=cancelled,
        session_getter=session_getter,
        validate_response=validate_response,
        compute_sha1=compute_sha1,
        write_lock=write_lock,
        mode=mode,
    )


def _download_single(
    url: str,
    destination: Path,
    headers: dict[str, str],
    *,
    max_size: int | None,
    timeout: float | tuple[float, float],
    cancelled: threading.Event | None,
    session_getter: Callable[[], Any],
    validate_response: Callable[[Any], None] | None,
    compute_sha1: bool,
    write_lock: threading.Lock | None,
    mode: str,
) -> Download:
    kwargs: dict[str, Any] = {"stream": True, "timeout": timeout}
    if headers:
        kwargs["headers"] = headers
    with session_getter().get(url, **kwargs) as response:
        if validate_response is not None:
            validate_response(response)
        response_headers = lower_headers(response.headers)
        length = response_headers.get("content-length", "")
        digest = _Digest(compute_sha1, max_size)
        if write_lock is not None and length.isdigit() and 0 < int(length) <= SMALL_BODY_BYTES:
            # Hash in memory so the shared write lock covers one contiguous write, never the network.
            parts = []
            for chunk in _body_chunks(response, CHUNK_COPY_SIZE, cancelled):
                digest.update(chunk)
                parts.append(chunk)
            with write_lock, destination.open(mode) as output:
                output.writelines(parts)
        else:
            with destination.open(mode) as output:
                for chunk in _body_chunks(response, CHUNK_COPY_SIZE, cancelled):
                    digest.update(chunk)
                    output.write(chunk)
    return digest.result(response_headers)


def _download_ranged(
    url: str,
    destination: Path,
    headers: dict[str, str],
    expected_size: int,
    *,
    range_chunk: int,
    streams: int,
    timeout: float | tuple[float, float],
    cancelled: threading.Event | None,
    session_getter: Callable[[], Any],
    validate_response: Callable[[Any], None] | None,
    compute_sha1: bool,
    mode: str,
) -> Download | None:
    """Parallel ``Range`` download, or ``None`` when the server ignores ``Range`` (caller falls back)."""
    spans = [(start, min(start + range_chunk, expected_size) - 1) for start in range(0, expected_size, range_chunk)]
    if len(spans) < 2:
        return None
    stop = threading.Event()
    range_ignored = threading.Event()

    def fetch(span: tuple[int, int]) -> tuple[bytes, dict[str, str]] | None:
        start, end = span
        _raise_if_set(stop, cancelled)
        range_headers = {**headers, "Range": f"bytes={start}-{end}"}
        with session_getter().get(url, headers=range_headers, stream=True, timeout=timeout) as response:
            if response.status_code == 200:
                range_ignored.set()
                stop.set()
                return None
            if validate_response is not None:
                validate_response(response)
            if response.status_code != 206:
                raise RuntimeError(f"HTTP {response.status_code}")
            data = b"".join(_body_chunks(response, _RANGE_READ_BYTES, stop, cancelled))
            if len(data) != end - start + 1:
                raise RuntimeError(f"Incomplete range {start}-{end}: got {len(data)} of {end - start + 1}")
            return data, lower_headers(response.headers)

    digest = _Digest(compute_sha1)
    first_headers: dict[str, str] | None = None
    workers = min(streams, len(spans))
    queued = iter(spans)
    in_flight: deque[Future] = deque()
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="kira-range") as pool:

        def refill() -> None:
            while len(in_flight) < workers and not stop.is_set() and not (cancelled and cancelled.is_set()):
                span = next(queued, None)
                if span is None:
                    return
                in_flight.append(pool.submit(fetch, span))

        try:
            with destination.open(mode) as output:
                refill()
                while in_flight:
                    try:
                        part = in_flight.popleft().result()
                    except InterruptedError:
                        if not range_ignored.is_set():
                            raise
                        part = None  # aborted because another span saw HTTP 200
                    if part is None:
                        break
                    data, response_headers = part
                    first_headers = first_headers or response_headers
                    output.write(data)
                    digest.update(data)
                    refill()
        except BaseException:
            stop.set()
            for future in in_flight:
                future.cancel()
            destination.unlink(missing_ok=True)
            raise
        if range_ignored.is_set():
            for future in in_flight:
                future.cancel()
    if range_ignored.is_set():
        destination.unlink(missing_ok=True)
        return None
    return digest.result({**(first_headers or {}), "content-length": str(expected_size)})
