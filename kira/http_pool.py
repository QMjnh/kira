"""Shared, thread-safe HTTP transport for Google APIs and media transfers.

Transport priority:
  1. Native C ``curl_cffi`` (libcurl + BoringSSL + nghttp2 HTTP/2, or HTTP/3 QUIC
     when ``KIRA_HTTP3=1``) — runs TLS and HTTP/2 framing outside Python's GIL.
  2. Vendored ``requests``/``urllib3`` HTTP/1.1 keep-alive connection pools
     (automatic zero-dependency fallback, or selected via ``KIRA_HTTP2=0``).

Also provides a bounded-RAM, sequential-write multi-stream HTTP ``Range`` downloader
for large media files.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
import weakref
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any, NamedTuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .media import CHUNK_COPY_SIZE

try:
    from curl_cffi import CurlHttpVersion
    from curl_cffi import requests as curl_requests
except ImportError:  # pragma: no cover - optional native HTTP/2-3 acceleration
    CurlHttpVersion = None  # type: ignore[assignment]
    curl_requests = None  # type: ignore[assignment]

POOL_SIZE = 64
RANGE_MIN_BYTES = 6 * 1024 * 1024
RANGE_CHUNK_BYTES = 2 * 1024 * 1024
RANGE_STREAMS = 6
# Bodies up to this size are read in one call (or buffered before a locked write) instead of streamed.
SMALL_BODY_BYTES = 16 * 1024 * 1024
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
_RETRY_ATTEMPTS = 4
_RETRY_BACKOFF_SECONDS = 0.35
_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_RANGE_READ_BYTES = 256 * 1024

_state = threading.local()
_generation = 0
_sessions_lock = threading.Lock()
# Weak, so a session dies with the worker thread that owned it instead of holding its sockets forever.
_sessions: weakref.WeakSet[Any] = weakref.WeakSet()


class SizeExceeded(ValueError):
    """The response body grew past the caller's ``max_size``."""


class Download(NamedTuple):
    sha256: str
    sha1: bytes | None
    size: int
    headers: dict[str, str]


def _env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if not value:
        return default
    return value not in {"0", "false", "no", "off"}


def http2_enabled() -> bool:
    return curl_requests is not None and _env_flag("KIRA_HTTP2", True)


def _curl_http_version() -> Any:
    version = os.environ.get("KIRA_HTTP_VERSION", "").strip().lower()
    if version == "h1":
        return CurlHttpVersion.V1_1
    if version == "h3" or _env_flag("KIRA_HTTP3", False):
        return CurlHttpVersion.V3
    return CurlHttpVersion.V2TLS


def _ca_verify() -> str | bool:
    for env in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE"):
        value = os.environ.get(env, "").strip()
        if value and Path(value).is_file():
            return value
    return True


def lower_headers(headers: Any) -> dict[str, str]:
    return {key.lower(): value for key, value in headers.items()}


class _CurlResponse:
    """Adds ``requests``-style context management to a ``curl_cffi`` response."""

    def __init__(self, response: Any) -> None:
        self._response = response

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)

    def __enter__(self) -> _CurlResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._response.close()


class _CurlSession:
    """Keep-alive native libcurl HTTP/2 (or HTTP/3) session matching Kira's ``requests.Session`` surface."""

    def __init__(self, cookies: CookieJar | None = None) -> None:
        self._verify = _ca_verify()
        self._session = curl_requests.Session(
            http_version=_curl_http_version(), verify=self._verify, allow_redirects=True
        )
        for cookie in cookies or ():
            self._session.cookies.set(cookie.name, cookie.value, domain=cookie.domain, path=cookie.path)
        self.cookies = self._session.cookies

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        data: Any = None,
        params: dict[str, Any] | None = None,
        timeout: float | tuple[float, float] = 60,
        stream: bool = False,
    ) -> _CurlResponse:
        method = method.upper()
        if data is not None and not isinstance(data, (bytes, bytearray, str, dict)):
            data = b"".join(data)  # curl_cffi takes whole bodies, not iterables
        headers = dict(headers or {})
        if data is not None and method in {"POST", "PUT", "PATCH"}:
            headers.setdefault("Expect", "")  # skip libcurl's 1 s wait for "100 Continue"
        # libcurl has no separate connect timeout here; the read timeout bounds the whole request.
        total_timeout = float(timeout[1] if isinstance(timeout, tuple) else timeout)
        retries = _RETRY_ATTEMPTS - 1 if not stream and method in _IDEMPOTENT_METHODS else 0
        for attempt in range(retries + 1):
            last = attempt == retries
            try:
                response = self._session.request(
                    method,
                    url,
                    headers=headers,
                    data=data,
                    params=params,
                    timeout=total_timeout,
                    stream=stream,
                    verify=self._verify,
                )
            except Exception:
                if last:
                    raise
            else:
                if last or response.status_code not in RETRY_STATUSES:
                    return _CurlResponse(response)
                response.close()
            time.sleep(_RETRY_BACKOFF_SECONDS * 2**attempt)
        raise AssertionError("unreachable")

    def get(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float | tuple[float, float] = 60,
        stream: bool = False,
    ) -> _CurlResponse:
        return self.request("GET", url, headers=headers, timeout=timeout, stream=stream)

    def post(
        self,
        url: str,
        *,
        data: Any = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | tuple[float, float] = 60,
    ) -> _CurlResponse:
        return self.request("POST", url, headers=headers, data=data, params=params, timeout=timeout)

    def close(self) -> None:
        self._session.close()


def _requests_session(cookies: CookieJar | None = None) -> requests.Session:
    session = requests.Session()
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


def _new_session(cookies: CookieJar | None = None) -> Any:
    session = _CurlSession(cookies) if http2_enabled() else _requests_session(cookies)
    with _sessions_lock:
        _sessions.add(session)
    return session


def _close_quietly(session: Any) -> None:
    try:
        session.close()
    except Exception:
        pass


def create_cookie_session(cookies: CookieJar) -> Any:
    """Create a pooled HTTP/2 (or HTTP/1.1 fallback) session carrying ``cookies``."""
    return _new_session(cookies)


def get_session() -> Any:
    """Return a warm per-thread native HTTP/2 (or HTTP/1.1 keep-alive) client."""
    key = (_generation, http2_enabled())
    session = getattr(_state, "session", None)
    if session is None or _state.key != key:
        if session is not None:
            _close_quietly(session)
        session = _state.session = _new_session()
        _state.key = key
    return session


def reset_clients() -> None:
    """Close all pooled sessions (used by tests/benchmarks when TLS settings change)."""
    global _generation
    with _sessions_lock:
        _generation += 1
        sessions = list(_sessions)
        _sessions.clear()
    for session in sessions:
        _close_quietly(session)


def request(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    data: Any = None,
    timeout: float | tuple[float, float] = 60,
    stream: bool = False,
) -> Any:
    """Execute an HTTP request over the pooled native HTTP/2 or keep-alive HTTP/1.1 transport."""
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
        expected_size=expected_size,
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
    expected_size: int | None,
    max_size: int | None,
    timeout: float | tuple[float, float],
    cancelled: threading.Event | None,
    session_getter: Callable[[], Any],
    validate_response: Callable[[Any], None] | None,
    compute_sha1: bool,
    write_lock: threading.Lock | None,
    mode: str,
) -> Download:
    session = session_getter()
    known_small = any(limit is not None and limit <= SMALL_BODY_BYTES for limit in (expected_size, max_size))
    # libcurl reads a small body in one native call; streaming it through Python only adds overhead.
    read_whole = isinstance(session, _CurlSession) and known_small
    kwargs: dict[str, Any] = {"stream": not read_whole, "timeout": timeout}
    if headers:
        kwargs["headers"] = headers
    with session.get(url, **kwargs) as response:
        if validate_response is not None:
            validate_response(response)
        response_headers = lower_headers(response.headers)
        length = response_headers.get("content-length", "")
        digest = _Digest(compute_sha1, max_size)
        if read_whole or (write_lock is not None and length.isdigit() and 0 < int(length) <= SMALL_BODY_BYTES):
            # Hash in memory so the shared write lock covers one contiguous write, never the network.
            if read_whole:
                _raise_if_set(cancelled)
                parts = [response.content]
                digest.update(parts[0])
            else:
                parts = []
                for chunk in _body_chunks(response, CHUNK_COPY_SIZE, cancelled):
                    digest.update(chunk)
                    parts.append(chunk)
            with write_lock or nullcontext(), destination.open(mode) as output:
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
        session = session_getter()
        stream = not isinstance(session, _CurlSession)
        range_headers = {**headers, "Range": f"bytes={start}-{end}"}
        with session.get(url, headers=range_headers, stream=stream, timeout=timeout) as response:
            if response.status_code == 200:
                range_ignored.set()
                stop.set()
                return None
            if validate_response is not None:
                validate_response(response)
            if response.status_code != 206:
                raise RuntimeError(f"HTTP {response.status_code}")
            if stream:
                data = b"".join(_body_chunks(response, _RANGE_READ_BYTES, stop, cancelled))
            else:
                data = response.content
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
