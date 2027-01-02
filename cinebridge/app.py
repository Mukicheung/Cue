import base64
import hmac
import mimetypes
import os
import posixpath
import re
import tempfile
import threading
import time
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import timezone
from email.utils import formatdate, parsedate_to_datetime
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit
from xml.sax.saxutils import escape as xml_escape

import httpx
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator
from starlette.requests import ClientDisconnect

from . import __version__
from .cd2 import CD2
from .connectors import (
    _split_bilingual_segment,
    choose_candidate,
    extract_douban_user_id,
    fetch_poster,
    is_valid_douban_uid,
    parse_release,
)
from .core import (
    REMOTE_SESSION_TTL,
    VIEWER_IP_CTX,
    Store,
    acquire_instance_lock,
    clean_folder_title,
    detect_lan_ip,
    detect_webhook_provider,
    extract_viewer_ip,
    is_container_env,
    is_external_host,
    is_fnos_relay_host,
    is_safe_user_error,
    is_trusted_proxy_ip,
    is_usable_lan_host,
    magnet_hash,
    normalize_cloud_path,
    normalize_magnet,
    parse_host_header,
    redact_webhook_url,
    torrent_magnet,
    validate_webhook_url,
)
from .engine import DEFAULT_PUBLIC_GATEWAY, DRIVE_KINDS, Engine
from .p115 import P115Direct, qr_image, qr_poll, qr_start
from .quark import QuarkAuthError, QuarkDirect
from .quark import qr_image as quark_qr_image
from .quark import qr_poll as quark_qr_poll
from .quark import qr_start as quark_qr_start

WEBDAV_PATH = "/dav"
DAV_READ_METHODS = ("OPTIONS", "PROPFIND", "GET", "HEAD")
_XML_ATTR_ESCAPES = {'"': "&quot;", "'": "&apos;"}
DAV_ROUTE_METHODS = [
    "OPTIONS",
    "PROPFIND",
    "GET",
    "HEAD",
    "PUT",
    "DELETE",
    "POST",
    "MKCOL",
    "MOVE",
    "COPY",
    "LOCK",
    "UNLOCK",
    "PROPPATCH",
]


def _is_webdav_path(path: str) -> bool:
    return path == WEBDAV_PATH or path.startswith(WEBDAV_PATH + "/")


def _dav_href(cloud_path: str, is_dir: bool) -> str:
    if cloud_path == "/":
        return "/dav/"
    href = "/dav" + quote(cloud_path, safe="/")
    if is_dir and not href.endswith("/"):
        href += "/"
    return href


def _dav_response_xml(
    href: str, name: str, is_dir: bool, size: int, fid: str = "", mtime: float = 0.0
) -> str:
    safe_href = xml_escape(href, _XML_ATTR_ESCAPES)
    safe_name = xml_escape(name or "", _XML_ATTR_ESCAPES)
    modified = formatdate(mtime if mtime > 0 else time.time(), usegmt=True)
    if is_dir:
        props = (
            f"<d:displayname>{safe_name}</d:displayname>"
            "<d:resourcetype><d:collection/></d:resourcetype>"
            f"<d:getlastmodified>{modified}</d:getlastmodified>"
        )
    else:
        ctype = mimetypes.guess_type(name or "")[0] or "application/octet-stream"
        etag = f'"{fid}-{int(size or 0)}"' if fid else f'"{int(size or 0)}"'
        props = (
            f"<d:displayname>{safe_name}</d:displayname>"
            "<d:resourcetype/>"
            f"<d:getcontentlength>{int(size or 0)}</d:getcontentlength>"
            f"<d:getcontenttype>{xml_escape(ctype)}</d:getcontenttype>"
            f"<d:getetag>{xml_escape(etag, _XML_ATTR_ESCAPES)}</d:getetag>"
            f"<d:getlastmodified>{modified}</d:getlastmodified>"
        )
    return (
        f"<d:response><d:href>{safe_href}</d:href>"
        f"<d:propstat><d:prop>{props}</d:prop>"
        "<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>"
    )


_DAV_CHUNK_SIZE = 256 * 1024
_DAV_FIRST_SEGMENT_SIZE = 1024 * 1024
_DAV_SEGMENT_SIZE = 4 * 1024 * 1024
_DAV_PREFETCH_SEGMENTS = 4
_DAV_GLOBAL_DOWNLOAD_SLOTS = 8
_DAV_CHUNK_CACHE_BYTES = 128 * 1024 * 1024
_DAV_CHUNK_CACHE_TTL = 300.0
_DAV_META_CACHE_TTL = 120.0
_DAV_LIST_CACHE_TTL = 60.0
_DAV_SEGMENT_ATTEMPTS = 3
_DAV_SEGMENT_MAX_SECONDS = 8.0
_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)


class _DavStreamCancelled(Exception):
    pass


class _DavSegmentTimeout(Exception):
    pass


class _DavRangeNotSatisfiable(Exception):
    pass


def _parse_dav_range(header: str, total_size: int) -> tuple[int, int] | None:
    raw = (header or "").strip()
    if not raw or "=" not in raw:
        return None
    unit, _, spec = raw.partition("=")
    if unit.strip().lower() != "bytes" or "," in spec:
        return None
    first, sep, last = spec.strip().partition("-")
    if not sep:
        return None
    first, last = first.strip(), last.strip()
    if not first:
        if not last.isdigit():
            return None
        suffix = int(last)
        if suffix <= 0 or total_size <= 0:
            raise _DavRangeNotSatisfiable
        return max(0, total_size - suffix), total_size - 1
    if not first.isdigit():
        return None
    start = int(first)
    if last:
        if not last.isdigit():
            return None
        end = int(last)
        if end < start:
            return None
    else:
        end = total_size - 1
    if total_size <= 0 or start >= total_size:
        raise _DavRangeNotSatisfiable
    return start, min(end, total_size - 1)


def _open_dav_segment(adapter, fid: str, start: int, end: int):
    range_header = f"bytes={start}-{end}"
    lease, response = adapter.open_download(fid, range_header)
    if response.status_code in (401, 403, 410, 412):
        response.close()
        lease.close()
        invalidate = getattr(adapter, "invalidate_download_link", None)
        if callable(invalidate):
            invalidate(fid)
        lease, response = adapter.open_download(fid, range_header)
    try:
        if response.status_code not in (200, 206):
            raise ValueError("夸克分段读取失败")
        if response.status_code == 200 and start != 0:
            raise ValueError("夸克分段读取被拒绝")
        if response.status_code == 206:
            match = _CONTENT_RANGE_RE.match((response.headers.get("content-range") or "").strip())
            if match and int(match.group(1)) != start:
                raise ValueError("夸克分段返回范围不匹配")
    except Exception:
        try:
            response.close()
        finally:
            lease.close()
        raise
    return lease, response


def _fetch_dav_segment(adapter, fid, start, end, cancel_event, active, active_lock):
    last_error: Exception | None = None
    attempts = max(1, _DAV_SEGMENT_ATTEMPTS)
    for _attempt in range(attempts):
        lease = None
        response = None
        deadline = time.monotonic() + _DAV_SEGMENT_MAX_SECONDS
        try:
            lease, response = _open_dav_segment(adapter, fid, start, end)
            with active_lock:
                active.append(response)
                if cancel_event.is_set():
                    raise _DavStreamCancelled()
            data = bytearray()
            for chunk in response.iter_bytes(_DAV_CHUNK_SIZE):
                if cancel_event.is_set():
                    raise _DavStreamCancelled()
                if time.monotonic() > deadline:
                    raise _DavSegmentTimeout
                if chunk:
                    data.extend(chunk)
            if len(data) != end - start + 1:
                raise ValueError("夸克分段数据不完整")
            return bytes(data)
        except _DavStreamCancelled:
            raise
        except _DavSegmentTimeout as exc:
            if cancel_event.is_set():
                raise _DavStreamCancelled() from None
            last_error = exc
        except httpx.HTTPError as exc:
            if cancel_event.is_set():
                raise _DavStreamCancelled() from None
            last_error = exc
        finally:
            if response is not None:
                with active_lock:
                    try:
                        active.remove(response)
                    except ValueError:
                        pass
                try:
                    response.close()
                except Exception:
                    pass
            if lease is not None:
                try:
                    lease.close()
                except Exception:
                    pass
    assert last_error is not None
    raise last_error


def _dav_chunk_bounds(index: int, total_size: int) -> tuple[int, int]:
    first = min(max(1, int(_DAV_FIRST_SEGMENT_SIZE)), total_size)
    if index <= 0:
        return 0, max(0, first - 1)
    seg_size = max(1, int(_DAV_SEGMENT_SIZE))
    start = first + (index - 1) * seg_size
    end = min(total_size, start + seg_size)
    return start, end - 1


def _dav_chunk_count(total_size: int) -> int:
    if total_size <= 0:
        return 0
    first = min(max(1, int(_DAV_FIRST_SEGMENT_SIZE)), total_size)
    rest = total_size - first
    if rest <= 0:
        return 1
    seg_size = max(1, int(_DAV_SEGMENT_SIZE))
    return 1 + (rest + seg_size - 1) // seg_size


def _dav_chunk_index(offset: int, total_size: int) -> int:
    first = min(max(1, int(_DAV_FIRST_SEGMENT_SIZE)), total_size)
    if offset < first:
        return 0
    seg_size = max(1, int(_DAV_SEGMENT_SIZE))
    return 1 + (offset - first) // seg_size


def _dav_range_segments(start: int, end: int, total_size: int) -> list[dict]:
    if end < start or total_size <= 0:
        return []
    first_idx = _dav_chunk_index(start, total_size)
    last_idx = _dav_chunk_index(end, total_size)
    segments: list[dict] = []
    for index in range(first_idx, last_idx + 1):
        chunk_start, chunk_end = _dav_chunk_bounds(index, total_size)
        if chunk_end < chunk_start:
            continue
        want_start = max(start, chunk_start)
        want_end = min(end, chunk_end)
        if want_end < want_start:
            continue
        segments.append(
            {
                "chunk_index": index,
                "chunk_start": chunk_start,
                "chunk_end": chunk_end,
                "want_start": want_start,
                "want_end": want_end,
            }
        )
    return segments


class _DavAdapterLease:
    """Reference-counted adapter owner so disconnected streams let in-flight chunks finish."""

    def __init__(self, adapter):
        self.adapter = adapter
        self._lock = threading.Lock()
        self._refs = 0
        self._owner_released = False
        self._closed = False

    def acquire(self) -> bool:
        with self._lock:
            if self._closed:
                return False
            self._refs += 1
            return True

    def release(self) -> None:
        close = False
        with self._lock:
            if self._refs > 0:
                self._refs -= 1
            if self._owner_released and self._refs == 0 and not self._closed:
                self._closed = True
                close = True
        if close:
            try:
                self.adapter.close()
            except Exception:
                pass

    def release_owner(self) -> None:
        close = False
        with self._lock:
            self._owner_released = True
            if self._refs == 0 and not self._closed:
                self._closed = True
                close = True
        if close:
            try:
                self.adapter.close()
            except Exception:
                pass


class _DavChunkCacheEntry:
    __slots__ = ("future", "expires_at", "size")

    def __init__(self, future):
        self.future = future
        self.expires_at = 0.0
        self.size = 0


class _DavChunkCache:
    """Bounded cross-request chunk cache with single-flight and a global download slot limit."""

    def __init__(self):
        self.max_bytes = max(0, int(_DAV_CHUNK_CACHE_BYTES))
        self.ttl = max(0.0, float(_DAV_CHUNK_CACHE_TTL))
        slots = max(1, int(_DAV_GLOBAL_DOWNLOAD_SLOTS))
        self._executor = ThreadPoolExecutor(max_workers=slots, thread_name_prefix="cue-dav")
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple, _DavChunkCacheEntry] = OrderedDict()
        self._total_bytes = 0
        self._shutdown_event = threading.Event()
        self._active: list[object] = []
        self._active_lock = threading.Lock()
        self._closed = False

    def _drop_locked(self, key: tuple) -> None:
        entry = self._entries.pop(key, None)
        if entry is None:
            return
        fut = entry.future
        if fut.done() and not fut.cancelled() and fut.exception() is None and entry.size:
            self._total_bytes = max(0, self._total_bytes - entry.size)

    def _lookup_locked(self, key: tuple, now: float):
        entry = self._entries.get(key)
        if entry is None:
            return None
        fut = entry.future
        if not fut.done():
            self._entries.move_to_end(key)
            return fut
        if fut.cancelled():
            self._drop_locked(key)
            return None
        if fut.exception() is not None:
            self._drop_locked(key)
            return None
        if entry.expires_at > now or entry.expires_at == 0.0:
            self._entries.move_to_end(key)
            return fut
        self._drop_locked(key)
        return None

    def _evict_locked(self, now: float) -> None:
        for key, entry in list(self._entries.items()):
            fut = entry.future
            if not fut.done():
                continue
            if fut.cancelled() or fut.exception() is not None:
                self._drop_locked(key)
            elif entry.expires_at and entry.expires_at <= now:
                self._drop_locked(key)
        while self._total_bytes > self.max_bytes:
            victim = None
            for key, entry in self._entries.items():
                if entry.future.done():
                    victim = key
                    break
            if victim is None:
                break
            self._drop_locked(victim)

    def _finalize(self, key: tuple, entry: _DavChunkCacheEntry, future) -> None:
        try:
            size = len(future.result())
        except BaseException:
            size = -1
        with self._lock:
            if self._entries.get(key) is not entry:
                return
            if size < 0:
                self._entries.pop(key, None)
                return
            entry.size = size
            entry.expires_at = time.monotonic() + self.ttl
            self._total_bytes += size
            self._entries.move_to_end(key)
            self._evict_locked(time.monotonic())

    def _run_loader(self, loader):
        if self._shutdown_event.is_set():
            raise _DavStreamCancelled()
        return loader()

    def peek_existing(self, key: tuple):
        with self._lock:
            return self._lookup_locked(key, time.monotonic())

    def get_or_schedule(self, key: tuple, loader):
        now = time.monotonic()
        with self._lock:
            if self._closed:
                raise _DavStreamCancelled()
            fut = self._lookup_locked(key, now)
            if fut is not None:
                return fut
            fut = self._executor.submit(self._run_loader, loader)
            entry = _DavChunkCacheEntry(fut)
            self._entries[key] = entry
            self._entries.move_to_end(key)
        fut.add_done_callback(lambda f, k=key, e=entry: self._finalize(k, e, f))
        return fut

    def fetch_segment(self, adapter, fid: str, start: int, end: int) -> bytes:
        return _fetch_dav_segment(
            adapter,
            fid,
            start,
            end,
            self._shutdown_event,
            self._active,
            self._active_lock,
        )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._shutdown_event.set()
            self._entries.clear()
            self._total_bytes = 0
        with self._active_lock:
            active = list(self._active)
        for response in active:
            try:
                response.close()
            except Exception:
                pass
        self._executor.shutdown(wait=False, cancel_futures=True)


class _DavSegmentPrefetcher:
    def __init__(self, lease: _DavAdapterLease, cache: _DavChunkCache, conn_id: str, fid: str, total_size: int, start: int, end: int):
        self.lease = lease
        self.cache = cache
        self.conn_id = conn_id
        self.fid = fid
        self.total_size = total_size
        self.start = start
        self.end = end
        self.ahead = max(1, int(_DAV_PREFETCH_SEGMENTS))
        segments = _dav_range_segments(start, end, total_size)
        self.deliver_count = len(segments)
        # Read-ahead beyond a bounded Range request keeps enough CDN requests in flight
        # when players (VidHub/Infuse) ask for small chunks and reconnect frequently.
        if segments and (end - start + 1) >= int(_DAV_FIRST_SEGMENT_SIZE) and end < total_size - 1:
            last_index = segments[-1]["chunk_index"]
            total_chunks = _dav_chunk_count(total_size)
            for index in range(last_index + 1, min(total_chunks, last_index + 1 + self.ahead)):
                chunk_start, chunk_end = _dav_chunk_bounds(index, total_size)
                if chunk_end < chunk_start:
                    continue
                segments.append(
                    {
                        "chunk_index": index,
                        "chunk_start": chunk_start,
                        "chunk_end": chunk_end,
                        "want_start": chunk_start,
                        "want_end": chunk_end,
                    }
                )
        self.segments = segments
        self.segment_count = len(segments)
        self.pending: dict[int, tuple] = {}
        self.closed = False

    def _full_key(self, segment: dict) -> tuple:
        return (self.conn_id, self.fid, self.total_size, segment["chunk_index"])

    def schedule(self, index: int) -> None:
        if self.closed or index < 0 or index >= self.segment_count or index in self.pending:
            return
        segment = self.segments[index]
        chunk_start = segment["chunk_start"]
        chunk_end = segment["chunk_end"]
        want_start = segment["want_start"]
        want_end = segment["want_end"]
        full_key = self._full_key(segment)
        existing = None
        if want_end >= chunk_end:
            fetch_start, fetch_end = chunk_start, chunk_end
        else:
            existing = self.cache.peek_existing(full_key)
            if existing is not None:
                fetch_start, fetch_end = chunk_start, chunk_end
            else:
                fetch_start, fetch_end = want_start, want_end
        if not self.lease.acquire():
            return
        released = False
        release_lock = threading.Lock()

        def release_once() -> None:
            nonlocal released
            with release_lock:
                if released:
                    return
                released = True
            self.lease.release()

        if existing is not None:
            fut = existing
        else:
            key = full_key if (fetch_start, fetch_end) == (chunk_start, chunk_end) else (
                *full_key,
                fetch_start,
                fetch_end,
            )
            adapter = self.lease.adapter
            fetch_segment = self.cache.fetch_segment
            fid = self.fid

            def loader(a=adapter, fs=fetch_start, fe=fetch_end):
                return fetch_segment(a, fid, fs, fe)

            try:
                fut = self.cache.get_or_schedule(key, loader)
            except Exception:
                release_once()
                raise
        fut.add_done_callback(lambda _f: release_once())
        self.pending[index] = (fut, fetch_start, want_start, want_end, release_once)

    def prefetch_initial(self) -> None:
        for index in range(min(self.segment_count, self.ahead)):
            self.schedule(index)

    def result(self, index: int) -> bytes:
        if index not in self.pending:
            self.schedule(index)
        fut, fetch_start, want_start, want_end, release_once = self.pending.pop(index)
        try:
            raw = fut.result()
        finally:
            release_once()
        if not self.closed:
            self.schedule(index + self.ahead)
        offset = want_start - fetch_start
        length = want_end - want_start + 1
        if offset == 0 and len(raw) == length:
            return raw
        return raw[offset : offset + length]

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self.pending.clear()
        self.lease.release_owner()


def _dav_stream_chunks(prefetcher: _DavSegmentPrefetcher, first_data: bytes):
    try:
        for offset in range(0, len(first_data), _DAV_CHUNK_SIZE):
            yield first_data[offset : offset + _DAV_CHUNK_SIZE]
        for index in range(1, prefetcher.deliver_count):
            data = prefetcher.result(index)
            for offset in range(0, len(data), _DAV_CHUNK_SIZE):
                yield data[offset : offset + _DAV_CHUNK_SIZE]
    finally:
        prefetcher.close()


def _drive_adapter(connection: dict):
    kind = connection["kind"]
    if kind == "p115":
        return P115Direct(connection["config"])
    if kind == "quark":
        return QuarkDirect(connection["config"])
    return CD2(connection["config"])


def _drive_label(kind: str) -> str:
    return {"p115": " 115", "quark": "夸克"}.get(kind, "网盘")


class DemoModeBlocked(Exception):
    """Raised when a mutating or private endpoint is invoked on the public demo site."""


REMOTE_COOKIE_NAME = "cue_remote_session"

# Windows registry often maps .js to text/plain, breaking scripts under X-Content-Type-Options: nosniff
mimetypes.init()
for _ext, _mime in (
    (".js", "application/javascript"),
    (".mjs", "application/javascript"),
    (".css", "text/css"),
    (".svg", "image/svg+xml"),
    (".webp", "image/webp"),
    (".ico", "image/x-icon"),
):
    mimetypes.add_type(_mime, _ext, strict=True)
AUTH_MAX_ATTEMPTS = 8
AUTH_COOLDOWN_SECONDS = 60.0
AUTH_WINDOW_SECONDS = 300.0
_DUP_SHORTCUT_RE = re.compile(r"^(?:/api/cue/shortcut){2,}$")
_DUP_SHORTCUT_BYTES_RE = re.compile(rb"^(?:/api/cue/shortcut){2,}$")


def is_external_request(request: Request) -> bool:
    client_ip = (request.client.host if request.client else "") or ""
    if not is_trusted_proxy_ip(client_ip):
        return True
    if (request.headers.get("cf-ray") or "").strip() or (request.headers.get("cf-connecting-ip") or "").strip():
        return True
    for hdr_name in ("true-client-ip", "x-real-ip", "x-forwarded-for"):
        raw_val = (request.headers.get(hdr_name) or "").strip()
        if not raw_val:
            continue
        parts = [p.strip().strip("[]") for p in raw_val.split(",") if p.strip()]
        if not parts or any(not is_trusted_proxy_ip(p) for p in parts):
            return True
    if is_external_host(request.headers.get("host", "")):
        return True
    return False


_GATE_BASE_CSS = """
:root {
  color-scheme: light dark;
  --font: "Source Han Sans SC", "思源黑体", "PingFang SC", -apple-system, BlinkMacSystemFont, sans-serif;
  --bg: #0c0c0e;
  --card: #16161a;
  --border: rgba(255, 255, 255, 0.1);
  --ink: #f5f5f7;
  --sub: rgba(245, 245, 247, 0.68);
  --muted: rgba(245, 245, 247, 0.46);
  --input-bg: rgba(255, 255, 255, 0.06);
  --input-border: rgba(255, 255, 255, 0.14);
  --blue: #0071e3;
  --blue-hover: #0077ed;
  --danger: #ff453a;
  --shadow: 0 24px 64px rgba(0, 0, 0, 0.46);
}
@media (prefers-color-scheme: light) {
  :root {
    --bg: #f5f5f7;
    --card: #ffffff;
    --border: rgba(0, 0, 0, 0.08);
    --ink: #1d1d1f;
    --sub: #515154;
    --muted: #86868b;
    --input-bg: #f5f5f7;
    --input-border: rgba(0, 0, 0, 0.14);
    --danger: #d70015;
    --shadow: 0 18px 48px rgba(0, 0, 0, 0.08);
  }
}
*, *::before, *::after { box-sizing: border-box; }
html, body { height: 100%; margin: 0; }
body {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 24px;
  background: var(--bg);
  color: var(--ink);
  font-family: var(--font);
  -webkit-font-smoothing: antialiased;
}
.card {
  width: min(440px, 100%);
  padding: 36px 32px 32px;
  border-radius: 22px;
  background: var(--card);
  border: 1px solid var(--border);
  box-shadow: var(--shadow);
}
.brand {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  font-size: 16px;
  font-weight: 600;
  color: var(--ink);
  margin-bottom: 20px;
}
.brand svg { width: 22px; height: 22px; flex: none; }
.brand-arc { fill: none; stroke: currentColor; stroke-width: 3.1; stroke-linecap: round; }
.brand-play { fill: currentColor; }
h1 {
  margin: 0 0 12px;
  font-size: 22px;
  line-height: 1.3;
  font-weight: 600;
  letter-spacing: -0.01em;
}
p {
  margin: 0;
  font-size: 14.5px;
  line-height: 1.65;
  color: var(--sub);
}
.path-pill {
  display: inline-block;
  padding: 1px 7px;
  margin: 0 2px;
  border-radius: 6px;
  background: var(--input-bg);
  border: 1px solid var(--border);
  color: var(--ink);
  font-size: 13px;
  font-weight: 500;
}
form {
  margin-top: 22px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}
input[type="password"] {
  width: 100%;
  height: 44px;
  padding: 0 14px;
  border-radius: 12px;
  border: 1px solid var(--input-border);
  background: var(--input-bg);
  color: var(--ink);
  font: inherit;
  font-size: 16px;
  outline: none;
  transition: border-color 0.2s ease;
}
input[type="password"]:focus {
  border-color: var(--blue);
}
button {
  height: 44px;
  padding: 0 18px;
  border: 0;
  border-radius: 12px;
  background: var(--blue);
  color: #ffffff;
  font: inherit;
  font-size: 15px;
  font-weight: 500;
  cursor: pointer;
  transition: background-color 0.2s ease, opacity 0.2s ease;
}
button:hover { background: var(--blue-hover); }
button:disabled { opacity: 0.55; cursor: not-allowed; }
.err {
  font-size: 13px;
  line-height: 1.45;
  color: var(--danger);
}
.err[hidden] { display: none !important; }
.foot {
  margin-top: 18px;
  font-size: 12.5px;
  color: var(--muted);
}
"""

_BRAND_SVG = (
    '<div class="brand" aria-label="Cue">'
    '<svg viewBox="0 0 36 36" aria-hidden="true">'
    '<path class="brand-arc" d="M15.5 8.5a9.5 9.5 0 1 0 0 19" />'
    '<path class="brand-play" d="m19.5 11.5 10 6.5-10 6.5z" />'
    "</svg>"
    "<span>Cue</span>"
    "</div>"
)


def _render_external_blocked_html() -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover" />
    <title>Cue · 外网访问已受保护</title>
    <link rel="icon" href="/static/icon.svg" type="image/svg+xml" />
    <style>{_GATE_BASE_CSS}</style>
  </head>
  <body>
    <main class="card">
      {_BRAND_SVG}
      <h1>Cue · 外网访问已受保护</h1>
      <p>Cue 是个人私有影音工具，默认仅在家庭局域网与 Tailscale 内免密使用。如需通过公网或域名远程访问，请先在局域网打开 Cue，进入 设置 -&gt; 外网访问保护 设置你的个人访问密码。</p>
      <p class="foot">家庭局域网与 Tailscale 设备直连不受影响，打开即用。</p>
    </main>
  </body>
</html>"""


def _render_external_login_html() -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover" />
    <title>Cue · 外网访问验证</title>
    <link rel="icon" href="/static/icon.svg" type="image/svg+xml" />
    <style>{_GATE_BASE_CSS}</style>
  </head>
  <body>
    <main class="card">
      {_BRAND_SVG}
      <h1>输入个人访问密码</h1>
      <p>当前正通过外部网络访问你的私有 Cue 实例，验证密码后将在本设备保持 30 天登录。</p>
      <form id="cue-unlock-form" action="/api/auth/login" method="post">
        <input
          id="cue-password"
          type="password"
          name="password"
          placeholder="输入个人访问密码"
          autocomplete="current-password"
          aria-label="个人访问密码"
          autofocus
          required
        />
        <p id="cue-auth-error" class="err" role="alert" hidden></p>
        <button id="cue-unlock-btn" type="submit">解锁进入</button>
      </form>
    </main>
    <script src="/static/auth.js" defer></script>
  </body>
</html>"""


_UI_NOISE_RE = re.compile(
    r"^(?:\d{1,2}:\d{2}|\d{1,3}%|4G|5G|LTE|Wi-?Fi|中国移动|中国联通|中国电信|"
    r"想看|看过|在看|豆瓣评分|豆瓣电影|选集|简介|评论|弹幕|关注|已关注|收藏|分享|转发|点赞|"
    r"展开|收起|打开\s*App|立即观看|全屏|倍速|高清|超清|蓝光|搜索|返回|首页|我的|设置|"
    r"IMAX|HDR|HDR10\+?|Dolby\s*Vision|杜比视界|杜比全景声|预告|预告片|演职员|剧照|短评|影评)$",
    re.I,
)
_NUMERIC_TITLE_RE = re.compile(r"^(?:(?:18|19|20)\d{2}|\d{1,3}(?:-\d{1,3}){1,2}|300|24|9)$")


def _looks_like_binary_media(raw_bytes: bytes, content_type: str = "") -> bool:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith(("image/", "video/", "audio/")) or ct == "application/octet-stream":
        return True
    head = raw_bytes[:32]
    if not head:
        return False
    if head.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"BM")):
        return True
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return True
    if len(head) >= 12 and head[4:8] == b"ftyp" and head[8:12] in (
        b"heic",
        b"heix",
        b"mif1",
        b"msf1",
        b"avif",
    ):
        return True
    return b"\x00" in raw_bytes[:512]


def extract_shortcut_candidates(query: str = "", text: str = "") -> list[str]:
    candidates: list[str] = []
    seen: set[str] = set()

    def _push(val: str, trusted: bool = False) -> None:
        s = re.sub(r"\s+", " ", (val or "")).strip(" \t\r\n·•|/-_—:：\"'“”‘’《》【】[]()")
        if not (1 <= len(s) <= 64):
            return
        if _UI_NOISE_RE.fullmatch(s):
            return
        if re.fullmatch(r"[\d\W_]+", s):
            if not re.search(r"\d", s):
                return
            if re.fullmatch(r"\d{1,2}:\d{2}(?::\d{2})?|\d{1,3}%", s):
                return
            if not (trusted or _NUMERIC_TITLE_RE.fullmatch(s)):
                return
        low = s.lower()
        if low.startswith(("content-type", "content-disposition", "--boundary", "boundary=")):
            return
        if any(
            bad in s
            for bad in ("http://", "https://", "magnet:?", "豆瓣评分", "人评价", "快捷指令", "截屏", "识别")
        ):
            return
        k = s.casefold()
        if k not in seen:
            seen.add(k)
            candidates.append(s)

    if query and query.strip():
        for m in re.finditer(r"《([^《》]{1,64})》", query):
            _push(m.group(1), trusted=True)
        _push(query.strip(), trusted=True)

    raw_text = (text or "").strip()
    if raw_text:
        for m in re.finditer(r"《([^《》]{1,64})》", raw_text):
            _push(m.group(1), trusted=True)
        lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
        for ln in lines:
            clean_ln = re.sub(r"\s*[（(](?:19|20)\d{2}[)）]\s*$", "", ln).strip()
            if re.match(r"^(?:19|20)\d{2}\s*[/|｜]", clean_ln):
                continue
            clean_ln = re.split(r"\s+[|｜/]\s+|\s+豆瓣\s*\d", clean_ln)[0].strip()
            if re.search(r"[。！？；，,]{2,}|@\w+", clean_ln):
                continue
            bilingual_pairs = _split_bilingual_segment(clean_ln)
            if bilingual_pairs:
                zh_p, en_p = bilingual_pairs[0]
                if 1 <= len(zh_p) <= 28:
                    _push(zh_p)
                if 2 <= len(en_p) <= 60:
                    _push(en_p)
            if 2 <= len(clean_ln) <= 36 or (
                len(clean_ln) == 1 and "\u4e00" <= clean_ln <= "\u9fff"
            ):
                _push(clean_ln)
    return candidates[:8]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Connection(Model):
    id: str | None = None
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["alist", "json", "cd2", "gateway", "p115", "quark"]
    config: dict[str, str]
    enabled: bool = True


class CueModeBody(Model):
    mode: Literal["115", "magnet"]
    setup_done: bool = True


class CueDoubanBody(Model):
    input: str = Field(min_length=1, max_length=1000)
    enabled: bool = True


class QrStartBody(Model):
    app: str = "alipaymini"


class QrPollBody(Model):
    uid: str = Field(min_length=8, max_length=128)
    time: int = 0
    sign: str = ""
    app: str = "alipaymini"
    root: str = "/Cue影音"


class QuarkQrPollBody(Model):
    token: str = Field(min_length=8, max_length=128)
    root: str = "/Cue影音"


class P115FolderBody(Model):
    root: str = Field(min_length=1, max_length=300)
    create: bool = False


class ShortcutBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    query: str = Field(default="", max_length=300)
    text: str = Field(default="", max_length=20000)
    auto_enqueue: bool = True


class Import(Model):
    title: str = Field(min_length=1, max_length=200)
    magnet: str = Field(default="", max_length=16384)
    torrent: str = Field(default="", max_length=12 * 1024 * 1024)
    year: int | None = Field(default=None, ge=1880, le=2200)


class Task(Model):
    resource_id: str
    downloader_id: str = ""


class RetryOptions(Model):
    confirm_not_submitted: bool = False


class AuthLoginBody(Model):
    password: str = Field(default="", max_length=256)


class RemoteAccessBody(Model):
    enabled: bool
    password: str = Field(default="", max_length=256)


class WebhookSettingsBody(Model):
    webhook_url: str = Field(default="", max_length=2048)
    webhook_secret: str = Field(default="", max_length=512)
    webhook_include_meta: bool = False
    clear_secret: bool = False


class WebhookTestBody(Model):
    webhook_url: str | None = Field(default=None, max_length=2048)
    webhook_secret: str | None = Field(default=None, max_length=512)
    webhook_include_meta: bool | None = None
    use_saved_secret: bool = True


class Subscription(Model):
    id: str | None = None
    name: str = Field(min_length=1, max_length=100)
    user_id: str = Field(min_length=1, max_length=80)
    statuses: list[Literal["wish", "do", "collect"]] = Field(default=["wish"], min_length=1, max_length=3)
    auto_download: bool = False
    import_history: bool = False
    downloader_id: str = ""
    enabled: bool = True

    @field_validator("user_id")
    @classmethod
    def _check_uid(cls, v: str) -> str:
        if not is_valid_douban_uid(v):
            raise ValueError("豆瓣用户 ID 格式不正确")
        return v


def create_app(
    directory=None,
    worker=True,
    use_default_source: bool | None = None,
    demo_mode: bool | None = None,
):
    is_demo = (
        demo_mode
        if demo_mode is not None
        else os.environ.get("CUE_DEMO_MODE", "").strip().lower() in ("1", "true", "yes")
    )
    if is_demo:
        worker = False
    store = Store(
        directory or os.environ.get("CINEBRIDGE_DATA", Path.home() / ".local/share/cinebridge"),
        demo_mode=is_demo,
    )
    # Optional zero-config bootstrap from environment variables for Docker / fnOS deployments.
    env_src_url = (os.environ.get("CUE_SOURCE_URL") or "").strip()
    if not is_demo and env_src_url and not [c for c in store.connections() if c["kind"] not in DRIVE_KINDS]:
        env_kind = (os.environ.get("CUE_SOURCE_KIND") or "gateway").strip().lower()
        if env_kind in ("gateway", "alist", "json"):
            cfg = {"url": env_src_url}
            if os.environ.get("CUE_SOURCE_TOKEN"):
                cfg["token"] = os.environ["CUE_SOURCE_TOKEN"].strip()
            if env_kind == "alist":
                cfg["root"] = os.environ.get("CUE_SOURCE_ROOT", "/").strip() or "/"
            try:
                store.save_connection({"id": "env-source", "name": "默认片源", "kind": env_kind, "config": cfg, "enabled": True})
            except Exception:
                pass

    no_default = os.environ.get("CUE_NO_DEFAULT_SOURCE", "").strip() == "1"
    if no_default:
        default_gw = ""
    elif (
        use_default_source is True
        or (use_default_source is None and (worker or is_demo))
        or os.environ.get("CUE_DEFAULT_GATEWAY")
    ):
        default_gw = (os.environ.get("CUE_DEFAULT_GATEWAY") or DEFAULT_PUBLIC_GATEWAY).strip()
    else:
        default_gw = ""

    engine = Engine(store, default_gateway=default_gw)
    webdav_chunk_cache = _DavChunkCache()

    def _guard_demo():
        if is_demo:
            raise DemoModeBlocked(
                "当前为在线体验站（可直接搜片与复制 4K 磁力）；如需绑定私人 115 网盘与豆瓣自动追更，请一行命令部署到你自己的电脑或飞牛 NAS"
            )

    @asynccontextmanager
    async def lifespan(app):
        thread = None
        lockfile = None
        if worker:
            lockfile = acquire_instance_lock(store.directory / "worker.lock")
            thread = threading.Thread(target=engine.run, daemon=True, name="cinebridge-worker")
            thread.start()
        yield
        webdav_chunk_cache.close()
        engine.stop()
        if thread:
            thread.join(timeout=3)
        if lockfile:
            lockfile.close()

    app = FastAPI(
        title="Cue", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.store, app.state.engine = store, engine
    app.state.webdav_chunk_cache = webdav_chunk_cache
    auth_guard_lock = threading.Lock()
    auth_failures: dict[str, dict[str, float | int]] = {}
    app.state.auth_failures = auth_failures
    static = Path(__file__).parent / "static"

    def _auth_client_key(request: Request) -> str:
        client_ip = (request.client.host if request.client else "") or "unknown"
        if not is_trusted_proxy_ip(client_ip):
            return client_ip
        viewer = extract_viewer_ip(client_ip, request.headers.get("x-forwarded-for", ""))
        if viewer:
            return viewer
        for hdr_name in ("cf-connecting-ip", "true-client-ip", "x-real-ip"):
            val = (request.headers.get(hdr_name) or "").split(",")[0].strip().strip("[]")
            if val:
                return val
        return client_ip

    def _auth_is_locked(ip_key: str) -> bool:
        now = time.time()
        with auth_guard_lock:
            entry = auth_failures.get(ip_key)
            if not entry:
                return False
            locked_until = float(entry.get("locked_until", 0.0))
            if locked_until > now:
                return True
            if locked_until > 0.0 or now - float(entry.get("last_fail", 0.0)) > AUTH_WINDOW_SECONDS:
                auth_failures.pop(ip_key, None)
            return False

    def _auth_record_failure(ip_key: str) -> None:
        now = time.time()
        with auth_guard_lock:
            if len(auth_failures) >= 1024 and ip_key not in auth_failures:
                stale_keys = [
                    k
                    for k, v in auth_failures.items()
                    if float(v.get("locked_until", 0.0)) <= now
                    and now - float(v.get("last_fail", 0.0)) > AUTH_WINDOW_SECONDS
                ]
                for k in stale_keys or list(auth_failures.keys())[:256]:
                    auth_failures.pop(k, None)
            entry = auth_failures.get(ip_key)
            if not entry or now - float(entry.get("last_fail", 0.0)) > AUTH_WINDOW_SECONDS:
                entry = {"count": 0, "locked_until": 0.0, "last_fail": now}
                auth_failures[ip_key] = entry
            count = int(entry.get("count", 0)) + 1
            entry["last_fail"] = now
            if count >= AUTH_MAX_ATTEMPTS:
                entry["count"] = 0
                entry["locked_until"] = now + AUTH_COOLDOWN_SECONDS
            else:
                entry["count"] = count

    def _auth_clear_failures(ip_key: str) -> None:
        with auth_guard_lock:
            auth_failures.pop(ip_key, None)

    def _is_https_request(request: Request) -> bool:
        if request.url.scheme == "https":
            return True
        client_ip = (request.client.host if request.client else "") or ""
        if is_trusted_proxy_ip(client_ip):
            xfp = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
            if xfp == "https":
                return True
        return False

    def _set_remote_session_cookie(response: Response, request: Request) -> None:
        tok = store.sign_remote_session()
        response.set_cookie(
            key=REMOTE_COOKIE_NAME,
            value=tok,
            max_age=REMOTE_SESSION_TTL,
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
            path="/",
        )

    def _extract_bearer_token(request: Request) -> str:
        auth_hdr = (request.headers.get("authorization") or "").strip()
        if auth_hdr[:7].lower() == "bearer ":
            return auth_hdr[7:].strip()
        return ""

    def _has_valid_admin_token(request: Request) -> bool:
        if is_demo or not store.token:
            return False
        bearer = _extract_bearer_token(request)
        if not bearer:
            return False
        return hmac.compare_digest(bearer.encode("utf-8"), store.token.encode("utf-8"))

    def _has_valid_remote_cookie(request: Request) -> bool:
        raw_cookie = (request.cookies.get(REMOTE_COOKIE_NAME) or "").strip()
        return bool(raw_cookie) and store.verify_remote_session(raw_cookie)

    def _has_valid_webdav_basic(request: Request) -> bool:
        auth_hdr = (request.headers.get("authorization") or "").strip()
        if not auth_hdr.lower().startswith("basic "):
            return False
        try:
            decoded = base64.b64decode(auth_hdr[6:].strip(), validate=True).decode("utf-8")
        except Exception:
            return False
        _, sep, password = decoded.partition(":")
        if not sep or not password:
            return False
        if store.has_remote_password() and store.check_remote_password(password):
            return True
        return bool(
            store.token and hmac.compare_digest(password.encode("utf-8"), store.token.encode("utf-8"))
        )

    def _extract_shortcut_password(request: Request) -> str:
        q_key = (request.query_params.get("key") or "").strip()
        if q_key:
            return q_key
        h_pw = (request.headers.get("x-cue-password") or "").strip()
        if h_pw:
            return h_pw
        return _extract_bearer_token(request)

    _WEBVIEW_CONTAINER_SCHEMES = frozenset(
        {"capacitor", "ionic", "app", "fnos", "file", "applewebdata"}
    )

    def _extract_csrf_token(request: Request) -> str:
        hdr_tok = (request.headers.get("x-cue-csrf") or "").strip()
        if hdr_tok:
            return hdr_tok
        return (request.query_params.get("_csrf") or "").strip()

    def _has_valid_csrf_token(request: Request) -> bool:
        tok = _extract_csrf_token(request)
        return bool(tok) and store.verify_csrf_token(tok)

    def _norm_netloc(raw_host: str, default_scheme: str) -> tuple[str, int]:
        u = urlsplit(f"{default_scheme}://{raw_host.strip()}")
        h = (u.hostname or "").lower().rstrip(".")
        p = u.port or (443 if default_scheme == "https" else 80)
        return h, p

    def _inspect_origin_alignment(request: Request, origin: str) -> dict[str, object]:
        raw_origin = (origin or "").strip()
        if not raw_origin:
            return {
                "origin_kind": "none",
                "host_matches_origin": False,
                "forwarded_host_matches_origin": False,
            }
        if raw_origin.lower() == "null":
            return {
                "origin_kind": "null",
                "host_matches_origin": False,
                "forwarded_host_matches_origin": False,
            }
        try:
            parsed = urlsplit(raw_origin)
            o_port_val = parsed.port
        except ValueError:
            return {
                "origin_kind": "invalid",
                "host_matches_origin": False,
                "forwarded_host_matches_origin": False,
            }
        scheme = (parsed.scheme or "").lower()
        if scheme in _WEBVIEW_CONTAINER_SCHEMES:
            return {
                "origin_kind": "webview_scheme",
                "host_matches_origin": False,
                "forwarded_host_matches_origin": False,
            }
        o_host = (parsed.hostname or "").lower().rstrip(".")
        if scheme not in ("http", "https") or not o_host:
            return {
                "origin_kind": "invalid",
                "host_matches_origin": False,
                "forwarded_host_matches_origin": False,
            }
        o_port = o_port_val or (443 if scheme == "https" else 80)
        if not is_external_host(o_host):
            origin_kind = "local"
        elif is_fnos_relay_host(o_host):
            origin_kind = "fnos_relay"
        else:
            origin_kind = "external"

        host_matches = False
        req_host = (request.headers.get("host") or "").strip()
        if req_host:
            try:
                rh, rp = _norm_netloc(req_host, scheme)
                host_matches = (o_host, o_port) == (rh, rp)
            except ValueError:
                host_matches = False

        xfh_matches = False
        client_ip = (request.client.host if request.client else "") or ""
        if is_trusted_proxy_ip(client_ip):
            xfh = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
            xfp = (request.headers.get("x-forwarded-proto") or scheme).split(",")[0].strip().lower()
            if xfh:
                try:
                    fh, fp = _norm_netloc(xfh, xfp if xfp in ("http", "https") else scheme)
                    xfh_matches = o_host == fh and (o_port == fp or ":" not in xfh)
                except ValueError:
                    xfh_matches = False

        return {
            "origin_kind": origin_kind,
            "host_matches_origin": host_matches,
            "forwarded_host_matches_origin": xfh_matches,
        }

    def _is_same_origin(request: Request, origin: str) -> bool:
        # 1) Instance-bound HMAC CSRF token from same-origin /api/cue/state (unreadable cross-origin via SOP).
        #    Survives reverse proxies or embedded WebViews that rewrite Host, emit Origin: null / relay domains,
        #    mark Sec-Fetch-Site: cross-site on container frames, or even strip custom X-* headers.
        if _has_valid_csrf_token(request):
            return True

        sfs = (request.headers.get("sec-fetch-site") or "").strip().lower()
        has_cue_hdr = (request.headers.get("x-cue-request") or "").strip() == "1"
        raw_origin = (origin or "").strip()
        if not raw_origin:
            if sfs == "cross-site" and not has_cue_hdr:
                return False
            return True

        info = _inspect_origin_alignment(request, raw_origin)
        strict_sfs_ok = not sfs or sfs in ("same-origin", "none")
        if strict_sfs_ok and (info["host_matches_origin"] or info["forwarded_host_matches_origin"]):
            return True

        # 2) Non-CORS-safelisted X-Cue-Request: 1 header (blocked cross-origin by browser CORS preflight
        #    because Cue never emits Access-Control-Allow-Origin / Access-Control-Allow-Headers).
        if has_cue_hdr:
            req_path = request.url.path
            if (
                req_path in ("/api/auth/login", "/api/auth/logout")
                or _has_valid_remote_cookie(request)
                or _has_valid_admin_token(request)
            ):
                return True
            if not is_external_request(request) and info["origin_kind"] in (
                "local",
                "null",
                "webview_scheme",
                "fnos_relay",
            ):
                return True
        return False

    def _build_request_check(request: Request | None) -> dict[str, bool | str]:
        """Zero-side-effect, strictly redacted boolean/enum request gateway diagnostics."""
        if request is None:
            return {}
        client_ip = (request.client.host if request.client else "") or ""
        raw_origin = (request.headers.get("origin") or "").strip()
        raw_host = (request.headers.get("host") or "").strip()
        sfs_raw = (request.headers.get("sec-fetch-site") or "").strip().lower()
        sfs_enum = (
            "missing"
            if not sfs_raw
            else (
                sfs_raw
                if sfs_raw in ("same-origin", "same-site", "cross-site", "none")
                else "other"
            )
        )
        h_name, _ = parse_host_header(raw_host)
        if not raw_host:
            host_kind = "missing"
        elif h_name in ("127.0.0.1", "::1", "localhost"):
            host_kind = "loopback"
        elif not is_external_host(raw_host):
            host_kind = "lan"
        elif is_fnos_relay_host(raw_host):
            host_kind = "fnos_relay"
        else:
            host_kind = "external"

        align = _inspect_origin_alignment(request, raw_origin)
        has_cue_hdr = (request.headers.get("x-cue-request") or "").strip() == "1"
        has_csrf = _has_valid_csrf_token(request)
        return {
            "is_external_request": is_external_request(request),
            "client_is_trusted_proxy": is_trusted_proxy_ip(client_ip),
            "host_kind": host_kind,
            "has_origin": bool(raw_origin),
            "origin_kind": str(align["origin_kind"]),
            "host_matches_origin": bool(align["host_matches_origin"]),
            "forwarded_host_matches_origin": bool(align["forwarded_host_matches_origin"]),
            "sec_fetch_site": sfs_enum,
            "has_cue_request_header": has_cue_hdr,
            "has_valid_csrf_token": has_csrf,
            "has_forwarded_for": bool((request.headers.get("x-forwarded-for") or "").strip()),
            "has_forwarded_host": bool((request.headers.get("x-forwarded-host") or "").strip()),
            "has_forwarded_proto": bool((request.headers.get("x-forwarded-proto") or "").strip()),
            "has_real_ip": bool((request.headers.get("x-real-ip") or "").strip()),
            "has_remote_session_cookie": _has_valid_remote_cookie(request),
            "would_allow_mutation": _is_same_origin(request, raw_origin),
        }

    class _CollapseSlashesMiddleware:
        def __init__(self, asgi_app):
            self.app = asgi_app

        async def __call__(self, scope, receive, send):
            if scope.get("type") == "http":
                raw_path = scope.get("path", "")
                norm_path = re.sub(r"/+", "/", raw_path) if "//" in raw_path else raw_path
                if _DUP_SHORTCUT_RE.fullmatch(norm_path):
                    norm_path = "/api/cue/shortcut"
                if norm_path != raw_path:
                    scope = dict(scope)
                    scope["path"] = norm_path
                    if "raw_path" in scope and isinstance(scope["raw_path"], (bytes, bytearray)):
                        rp_bytes = bytes(scope["raw_path"])
                        q_idx = rp_bytes.find(b"?")
                        p_part = rp_bytes[:q_idx] if q_idx >= 0 else rp_bytes
                        q_part = rp_bytes[q_idx:] if q_idx >= 0 else b""
                        norm_p_bytes = re.sub(rb"/+", b"/", p_part)
                        if _DUP_SHORTCUT_BYTES_RE.fullmatch(norm_p_bytes):
                            norm_p_bytes = b"/api/cue/shortcut"
                        scope["raw_path"] = norm_p_bytes + q_part
            await self.app(scope, receive, send)

    @app.middleware("http")
    async def protect(request: Request, call_next):
        client_ip = (request.client.host if request.client else "") or ""
        viewer_ip = extract_viewer_ip(client_ip, request.headers.get("x-forwarded-for", ""))
        ctx_tok = VIEWER_IP_CTX.set(viewer_ip)
        response: Response | None = None
        try:
            req_path = request.url.path
            is_mutating = request.method not in ("GET", "HEAD", "OPTIONS")
            if req_path.startswith("/api/") and is_mutating:
                origin = request.headers.get("origin") or ""
                if not _is_same_origin(request, origin):
                    response = JSONResponse({"detail": "不允许跨站请求"}, status_code=403)
                elif request.method in ("POST", "PUT", "PATCH"):
                    size = 0
                    chunks = []
                    try:
                        async for chunk in request.stream():
                            size += len(chunk)
                            if size > 12 * 1024 * 1024:
                                if (
                                    req_path == "/api/cue/shortcut"
                                    and (request.query_params.get("format") or "").strip().lower() == "text"
                                ):
                                    response = Response(
                                        "发送内容过大，请在快捷指令中先提取屏幕文字后再试",
                                        media_type="text/plain; charset=utf-8",
                                    )
                                else:
                                    response = JSONResponse({"detail": "请求过大"}, status_code=413)
                                break
                            chunks.append(chunk)
                    except ClientDisconnect:
                        return Response(status_code=499)
                    if response is None:
                        request._body = b"".join(chunks)

            is_webdav = _is_webdav_path(req_path)
            if response is None and is_webdav:
                if is_demo:
                    response = Response(
                        "演示模式不提供 WebDAV 挂载",
                        status_code=403,
                        media_type="text/plain; charset=utf-8",
                    )
                elif is_external_request(request) and not (
                    _has_valid_admin_token(request)
                    or _has_valid_remote_cookie(request)
                    or _has_valid_webdav_basic(request)
                ):
                    if not store.has_remote_password():
                        response = Response(
                            "外网访问未开启，请先在局域网设置页设置个人访问密码",
                            status_code=403,
                            media_type="text/plain; charset=utf-8",
                        )
                    else:
                        ip_key = _auth_client_key(request)
                        if _auth_is_locked(ip_key):
                            response = Response(
                                "密码错误次数过多，请 1 分钟后再试",
                                status_code=429,
                                media_type="text/plain; charset=utf-8",
                            )
                        else:
                            auth_hdr = (request.headers.get("authorization") or "").strip().lower()
                            if auth_hdr.startswith("basic "):
                                _auth_record_failure(ip_key)
                            response = Response(
                                "需要 Cue 访问密码",
                                status_code=401,
                                media_type="text/plain; charset=utf-8",
                                headers={"WWW-Authenticate": 'Basic realm="Cue WebDAV", charset="UTF-8"'},
                            )

            if (
                response is None
                and not is_demo
                and not is_webdav
                and req_path not in ("/healthz", "/api/auth/login", "/api/auth/logout", "/static/auth.js", "/static/icon.svg")
                and is_external_request(request)
                and not _has_valid_admin_token(request)
            ):
                if not store.has_remote_password():
                    if req_path.startswith("/api/"):
                        response = JSONResponse(
                            {
                                "detail": "外网访问未开启，请先在局域网设置页设置个人访问密码",
                                "auth_required": True,
                                "password_configured": False,
                            },
                            status_code=403,
                        )
                    else:
                        response = HTMLResponse(_render_external_blocked_html(), status_code=403)
                elif not _has_valid_remote_cookie(request):
                    authed_via_shortcut_key = False
                    if req_path == "/api/cue/shortcut":
                        cand_pw = _extract_shortcut_password(request)
                        if cand_pw:
                            ip_key = _auth_client_key(request)
                            if _auth_is_locked(ip_key):
                                response = JSONResponse(
                                    {"detail": "密码错误次数过多，请 1 分钟后再试"},
                                    status_code=429,
                                )
                            elif store.check_remote_password(cand_pw):
                                _auth_clear_failures(ip_key)
                                authed_via_shortcut_key = True
                            else:
                                _auth_record_failure(ip_key)
                                response = JSONResponse(
                                    {
                                        "detail": "访问密码不正确",
                                        "auth_required": True,
                                        "password_configured": True,
                                    },
                                    status_code=401,
                                )
                    if response is None and not authed_via_shortcut_key:
                        if req_path.startswith("/api/"):
                            response = JSONResponse(
                                {
                                    "detail": "请先输入外网访问密码",
                                    "auth_required": True,
                                    "password_configured": True,
                                },
                                status_code=401,
                            )
                        else:
                            response = HTMLResponse(_render_external_login_html(), status_code=401)

            if response is None:
                response = await call_next(request)
        finally:
            VIEWER_IP_CTX.reset(ctx_tok)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        req_p = request.url.path
        if req_p.startswith("/static/") and req_p.endswith((".js", ".mjs")) and response.status_code == 200:
            response.headers["Content-Type"] = "application/javascript; charset=utf-8"
        elif req_p.startswith("/static/") and req_p.endswith(".css") and response.status_code == 200:
            response.headers["Content-Type"] = "text/css; charset=utf-8"
        if (req_p.startswith("/api/posters/") or req_p.startswith("/static/posters/")) and response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=604800"
        elif req_p.startswith("/static/") and req_p.endswith((".js", ".css", ".svg")) and response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=86400"
        else:
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(DemoModeBlocked)
    async def demo_blocked_error(request, exc):
        return JSONResponse({"detail": str(exc), "demo_mode": True}, status_code=403)

    @app.exception_handler(ValueError)
    async def validation_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        # Framework defaults echo invalid input, potentially including supplied credentials.
        return JSONResponse({"detail": "参数格式不正确，请检查必填字段和输入类型"}, status_code=422)

    @app.get("/healthz")
    def health():
        return {"ok": True, "status": "ok", "app": "Cue", "version": __version__, "demo_mode": is_demo}

    @app.post("/api/auth/login")
    def auth_login(body: AuthLoginBody, request: Request):
        _guard_demo()
        if not store.has_remote_password():
            return JSONResponse(
                {
                    "detail": "外网访问未开启，请先在局域网设置页设置个人访问密码",
                    "auth_required": True,
                    "password_configured": False,
                },
                status_code=403,
            )
        ip_key = _auth_client_key(request)
        if _auth_is_locked(ip_key):
            return JSONResponse({"detail": "密码错误次数过多，请 1 分钟后再试"}, status_code=429)
        if not store.check_remote_password(body.password):
            _auth_record_failure(ip_key)
            return JSONResponse({"detail": "访问密码不正确"}, status_code=401)
        _auth_clear_failures(ip_key)
        resp = JSONResponse({"ok": True})
        _set_remote_session_cookie(resp, request)
        return resp

    @app.post("/api/auth/logout")
    def auth_logout():
        resp = JSONResponse({"ok": True})
        resp.delete_cookie(key=REMOTE_COOKIE_NAME, path="/")
        return resp

    @app.get("/api/overview")
    def overview():
        if is_demo:
            return {
                "counts": {},
                "connections": [],
                "subscriptions": 0,
                "events": [],
                "worker": {"enabled": False, "last_tick": 0, "message": ""},
                "demo_mode": True,
            }
        return {
            "counts": dict(Counter(t["status"] for t in store.tasks())),
            "connections": store.connections(),
            "subscriptions": len(store.subscriptions()),
            "events": store.events(),
            "worker": {"enabled": worker, "last_tick": engine.last_tick, "message": engine.worker_error},
        }

    @app.get("/api/connections")
    def connections():
        return [] if is_demo else store.connections()

    @app.post("/api/connections")
    def connection_save(body: Connection):
        _guard_demo()
        payload = body.model_dump(exclude_none=True)
        cfg = dict(payload.get("config", {}))
        if body.kind in ("p115", "quark"):
            if set(cfg) - {"cookie", "root", "account", "uid"}:
                raise ValueError("不支持的网盘配置字段")
            cfg["root"] = normalize_cloud_path(cfg.get("root"), default="/Cue影音")
        else:
            if set(cfg) - {"url", "token", "root", "strip_prefix", "username", "password"}:
                raise ValueError("不支持的连接配置字段")
            if body.kind == "cd2":
                if not str(cfg.get("root", "")).strip().startswith("/"):
                    raise ValueError("请填写 CD2 内的完整入库路径")
                cfg["root"] = normalize_cloud_path(cfg["root"], default="/")
        payload["config"] = cfg
        with engine.lock:
            return store.save_connection(payload)

    @app.delete("/api/connections/{cid}")
    def connection_delete(cid: str):
        _guard_demo()
        with engine.lock:
            store.delete_connection(cid)
        return {"ok": True}

    @app.post("/api/connections/{cid}/test")
    def connection_test(cid: str):
        _guard_demo()
        c = store.connection(cid, private=True)
        if not c or c.get("broken"):
            raise ValueError("连接不存在或凭据已损坏，请重新保存配置")
        adapter = None
        try:
            if c["kind"] in ("p115", "quark"):
                adapter = _drive_adapter(c)
                info = adapter.user_info()
                rem = f"，剩余空间 {info['space_remain']}" if info.get("space_remain") else ""
                brand = _drive_label(c["kind"])
                return {"ok": True, "message": f"已连上{brand}（{info['account']}）{rem}"}
            if c["kind"] == "cd2":
                adapter = CD2(c["config"])
                entries = adapter.ls(c["config"].get("root", "/"))
                return {"ok": True, "message": f"目录可读，共 {len(entries)} 个条目；写入能力在下载时验证"}
            adapter = engine.source(c)
            adapter.search("__cinebridge_connection_test__")
            return {"ok": True, "message": "资源源可访问"}
        except Exception as exc:
            msg = str(exc) if is_safe_user_error(exc) else "连接测试失败，请检查网络与登录状态"
            raise ValueError(msg) from None
        finally:
            if adapter:
                if hasattr(adapter, "close"):
                    adapter.close()
                elif hasattr(adapter, "http"):
                    adapter.http.close()

    @app.get("/api/search")
    def search(q: str = ""):
        if not 1 <= len(q.strip()) <= 100:
            raise ValueError("请输入 1 至 100 字的关键词")
        return engine.search(q.strip())

    @app.post("/api/import")
    def import_resource(body: Import):
        _guard_demo()
        if body.torrent:
            try:
                magnet = torrent_magnet(base64.b64decode(body.torrent, validate=True))
            except Exception:
                raise ValueError("种子文件无效或暂不支持") from None
        else:
            magnet, _ = normalize_magnet(body.magnet)
        item = dict(
            parse_release(body.title),
            raw_title=body.title.strip(),
            magnet=magnet,
            size=0,
            format="magnet",
        )
        if body.year:
            item["year"] = body.year
        return store.cache_resource(item, "import")

    @app.post("/api/resources/{rid}/resolve")
    def resolve_resource(rid: str):
        try:
            mag = engine.resolve(rid)
            return {"magnet": mag, "info_hash": magnet_hash(mag)}
        except Exception as exc:
            if is_safe_user_error(exc):
                raise ValueError(str(exc)) from None
            raise ValueError("资源解析失败，请检查资源源和种子格式") from None

    @app.get("/api/tasks")
    def tasks():
        return [] if is_demo else store.tasks()

    @app.post("/api/tasks")
    def task_create(body: Task):
        _guard_demo()
        try:
            task = engine.enqueue_resource(body.resource_id, body.downloader_id)
            engine.wake()
            return task
        except Exception as exc:
            if is_safe_user_error(exc):
                raise ValueError(str(exc)) from None
            raise ValueError("无法创建任务，请检查资源和下载连接") from None

    @app.delete("/api/tasks/{tid}")
    def task_delete(tid: str):
        _guard_demo()
        with engine.lock:
            store.delete_task(tid)
        return {"ok": True}

    @app.post("/api/tasks/{tid}/readd")
    def task_readd(tid: str):
        _guard_demo()
        task = store.task(tid)
        if not task:
            raise ValueError("任务不存在")
        if task["status"] == "completed":
            connection = store.connection(task["downloader_id"], private=True)
            if not connection or connection["kind"] not in DRIVE_KINDS or not connection.get("enabled"):
                raise ValueError("任务关联的网盘连接不可用，请先重新绑定网盘")
            remote = _drive_adapter(connection)
            try:
                checker = getattr(remote, "media_files_strict", None)
                if not callable(checker):
                    raise ValueError("当前网盘暂不支持自动核对，请先在任务列表移除记录后重新添加")
                try:
                    current = checker(task.get("folder") or "")
                except QuarkAuthError:
                    raise
                except Exception:
                    raise ValueError("暂时无法核对网盘文件，请稍后重试") from None
            finally:
                close = getattr(remote, "close", None)
                if callable(close):
                    close()
            expected = {str(f) for f in (task.get("files") or []) if f}
            if current and (not expected or expected <= set(current)):
                return {"ok": True, "state": "exists", "task": task, "message": "网盘中仍有该资源"}
        with engine.lock:
            latest = store.task(tid)
            if not latest:
                raise ValueError("任务不存在")
            if latest["status"] not in ("completed", "failed", "cancelled"):
                raise ValueError("任务正在处理中，请稍候")
            store.update_task(
                tid,
                status="queued",
                progress=0,
                files=[],
                remote_id="",
                message="已安排重新添加",
            )
            updated = store.task(tid)
        engine.wake()
        return {"ok": True, "state": "requeued", "task": updated, "message": "已安排重新添加"}

    @app.post("/api/tasks/{tid}/{action}")
    def task_action(tid: str, action: Literal["cancel", "retry"], body: RetryOptions | None = None):
        _guard_demo()
        woke = False
        with engine.lock:
            task = store.task(tid)
            if not task:
                raise ValueError("任务不存在")
            if action == "retry" and task["status"] in ("failed", "cancelled"):
                store.update_task(tid, status="queued", progress=0, message="已安排重新提交", remote_id="")
                woke = True
            elif (
                action == "retry" and task["status"] == "needs_review" and body and body.confirm_not_submitted
            ):
                store.update_task(
                    tid,
                    status="queued",
                    progress=0,
                    message="用户已核对远端无此任务，安排重新提交",
                    remote_id="",
                )
                woke = True
            elif action == "cancel" and task["status"] == "queued":
                store.update_task(tid, status="cancelled", message="已取消本地待提交任务")
                store.release_watchlist_task(tid)
            else:
                raise ValueError("当前状态不允许此操作；已提交任务请在网盘或下载端中处理")
            updated = store.task(tid)
        if woke:
            engine.wake()
        return updated

    @app.get("/api/library")
    def library():
        return [] if is_demo else [t for t in store.tasks() if t["status"] == "completed"]

    @app.get("/api/library/browse")
    def browse_library(connection_id: str, path: str = ""):
        _guard_demo()
        c = store.connection(connection_id, private=True)
        if not c or c["kind"] not in DRIVE_KINDS or not c["enabled"]:
            raise ValueError("请先连接 115 或夸克网盘")
        root = posixpath.normpath(c["config"].get("root", "/"))
        requested = posixpath.normpath(path or root)
        if requested != root and not requested.startswith(root.rstrip("/") + "/"):
            raise ValueError("只能浏览已配置的片库目录")
        adapter = _drive_adapter(c)
        try:
            items = adapter.ls(requested)
            items = sorted(items, key=lambda f: (not f["is_dir"], f["name"].casefold()))
            return {
                "path": requested,
                "root": root,
                "parent": posixpath.dirname(requested) if requested != root else "",
                "items": items,
            }
        except Exception:
            raise ValueError("片库暂时无法读取，请检查网盘连接") from None
        finally:
            adapter.close()

    @app.get("/api/subscriptions")
    def subscriptions():
        return [] if is_demo else store.subscriptions()

    @app.post("/api/subscriptions")
    def subscription_save(body: Subscription):
        _guard_demo()
        with engine.lock:
            if body.auto_download:
                c = store.connection(body.downloader_id)
                if not c or c["kind"] not in DRIVE_KINDS or not c["enabled"]:
                    raise ValueError("自动下载需要已启用的网盘连接")
            if body.id:
                old = store.subscription(body.id)
                if not old:
                    raise ValueError("订阅不存在")
                if old["user_id"] != body.user_id or set(old["statuses"]) != set(body.statuses):
                    raise ValueError("变更账号或片单范围请新建订阅，避免混用历史基线")
            return store.save_subscription(body.model_dump(exclude_none=True))

    @app.post("/api/subscriptions/{sid}/sync")
    def subscription_sync(sid: str):
        _guard_demo()
        engine.sync(sid)
        return store.subscription(sid)

    @app.get("/api/watchlist")
    def watchlist():
        if is_demo:
            return []
        out = []
        for row in store.watchlist():
            cover = row.pop("cover", "")
            row["poster"] = f"/api/posters/{row['subject_id']}" if cover else None
            out.append(row)
        return out

    @app.post("/api/watchlist/watch-all")
    def watchlist_watch_all():
        _guard_demo()
        with engine.lock:
            updated = store.watch_all_baseline()
        engine.trigger_search_async()
        return {"ok": True, "updated": updated}

    @app.post("/api/watchlist/{wid}/watch")
    def watchlist_watch_one(wid: str):
        _guard_demo()
        with engine.lock:
            row = store.watch_item(wid)
        cover = row.pop("cover", "")
        row["poster"] = f"/api/posters/{row['subject_id']}" if cover else None
        engine.trigger_search_async()
        return row

    @app.delete("/api/watchlist/{wid}")
    def watchlist_dismiss_one(wid: str):
        _guard_demo()
        with engine.lock:
            store.dismiss_watchlist_item(wid)
        return {"ok": True, "id": wid}

    poster_dir = store.directory / "posters"
    poster_guard = threading.Lock()
    poster_locks: dict[str, threading.Lock] = {}
    poster_failures: dict[str, float] = {}
    poster_sem = threading.BoundedSemaphore(4)
    poster_fail_ttl = 60.0

    def image_type(data):
        if data[:3] == b"\xff\xd8\xff":
            return "image/jpeg"
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "image/png"
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return "image/gif"
        return None

    def poster_response(path: Path) -> FileResponse | None:
        try:
            if not path.is_file() or path.stat().st_size <= 16:
                path.unlink(missing_ok=True)
                return None
            with open(path, "rb") as f:
                head = f.read(16)
            mtype = image_type(head)
            if not mtype:
                path.unlink(missing_ok=True)
                return None
            return FileResponse(path, media_type=mtype)
        except OSError:
            return None

    def _poster_lock(subject_id: str) -> threading.Lock:
        with poster_guard:
            lock = poster_locks.get(subject_id)
            if lock is None:
                if len(poster_locks) >= 512:
                    idle = [k for k, lk in poster_locks.items() if not lk.locked()]
                    for k in idle[:256]:
                        poster_locks.pop(k, None)
                lock = threading.Lock()
                poster_locks[subject_id] = lock
            return lock

    @app.get("/api/posters/{subject_id}")
    def poster(subject_id: str):
        if not re.fullmatch(r"[0-9]{1,20}", subject_id):
            return JSONResponse({"detail": "海报不存在"}, status_code=404)
        path = poster_dir / f"{subject_id}.jpg"
        cached_resp = poster_response(path)
        if cached_resp is not None:
            return cached_resp
        now = time.time()
        with poster_guard:
            fail_ts = poster_failures.get(subject_id, 0.0)
            if fail_ts and now - fail_ts < poster_fail_ttl:
                return JSONResponse({"detail": "海报暂时无法获取"}, status_code=502)

        with _poster_lock(subject_id):
            cached_resp = poster_response(path)
            if cached_resp is not None:
                return cached_resp
            now = time.time()
            with poster_guard:
                fail_ts = poster_failures.get(subject_id, 0.0)
                if fail_ts and now - fail_ts < poster_fail_ttl:
                    return JSONResponse({"detail": "海报暂时无法获取"}, status_code=502)
            cover = store.watchlist_cover(subject_id)
            if not cover:
                return JSONResponse({"detail": "海报不存在"}, status_code=404)
            if not poster_sem.acquire(timeout=2.0):
                return JSONResponse({"detail": "海报请求繁忙，请稍后重试"}, status_code=503)
            try:
                data = fetch_poster(cover)
                if not image_type(data):
                    raise ValueError("海报格式不正确")
            except Exception:
                with poster_guard:
                    if len(poster_failures) >= 512:
                        cutoff = time.time() - poster_fail_ttl
                        stale = [k for k, ts in poster_failures.items() if ts <= cutoff]
                        for k in stale or list(poster_failures.keys())[:128]:
                            poster_failures.pop(k, None)
                    poster_failures[subject_id] = time.time()
                return JSONResponse({"detail": "海报暂时无法获取"}, status_code=502)
            finally:
                poster_sem.release()
            poster_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, tmp = tempfile.mkstemp(dir=poster_dir, suffix=".part")
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                    f.flush()
                    try:
                        os.fsync(f.fileno())
                    except OSError:
                        pass
                os.replace(tmp, path)
            except Exception:
                Path(tmp).unlink(missing_ok=True)
                raise
            with poster_guard:
                poster_failures.pop(subject_id, None)
            final_resp = poster_response(path)
            return final_resp or JSONResponse({"detail": "海报暂时无法获取"}, status_code=502)

    def _active_drive(conns_list=None):
        return store.active_drive(conns_list)

    def _find_webdav_connection():
        conns = store.connections()
        ordered: list[str] = []
        drive = _active_drive(conns)
        if drive and drive.get("kind") == "quark":
            ordered.append(drive["id"])
        for c in conns:
            if c["kind"] == "quark" and c["id"] not in ordered:
                ordered.append(c["id"])
        for cid in ordered:
            full = store.connection(cid, private=True)
            if full and full.get("enabled") and not full.get("broken"):
                return full
        return None

    webdav_cache_lock = threading.Lock()
    webdav_meta_cache: dict[tuple[str, str], tuple[float, dict]] = {}
    webdav_list_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}

    def _remember_webdav_children_locked(conn_id: str, children: list[dict], now: float) -> None:
        for child in children:
            path = str(child.get("path") or "")
            if not path:
                continue
            meta_key = (conn_id, path)
            if meta_key not in webdav_meta_cache and len(webdav_meta_cache) >= 2048:
                for cache_key, (expiry, _) in list(webdav_meta_cache.items()):
                    if expiry <= now:
                        webdav_meta_cache.pop(cache_key, None)
                if len(webdav_meta_cache) >= 2048:
                    webdav_meta_cache.pop(next(iter(webdav_meta_cache)), None)
            webdav_meta_cache[meta_key] = (now + _DAV_META_CACHE_TTL, dict(child))

    def _webdav_stat_cached(conn_id: str, cloud_path: str, adapter) -> dict:
        key = (conn_id, cloud_path)
        now = time.time()
        with webdav_cache_lock:
            entry = webdav_meta_cache.get(key)
            if entry and entry[0] > now:
                return dict(entry[1])
        try:
            item = adapter.stat(cloud_path)
        except QuarkAuthError:
            raise
        except ValueError:
            with webdav_cache_lock:
                webdav_meta_cache.pop(key, None)
                webdav_list_cache.pop(key, None)
            raise
        with webdav_cache_lock:
            if len(webdav_meta_cache) > 2048:
                for cache_key, (expiry, _) in list(webdav_meta_cache.items()):
                    if expiry <= now:
                        webdav_meta_cache.pop(cache_key, None)
            webdav_meta_cache[key] = (now + _DAV_META_CACHE_TTL, dict(item))
        return item

    def _webdav_children_cached(conn_id: str, cloud_path: str, adapter) -> list[dict]:
        key = (conn_id, cloud_path)
        now = time.time()
        with webdav_cache_lock:
            entry = webdav_list_cache.get(key)
            if entry and entry[0] > now:
                children = [dict(child) for child in entry[1]]
                _remember_webdav_children_locked(conn_id, children, now)
                return children
        try:
            children = adapter.ls(cloud_path)
        except QuarkAuthError:
            raise
        except ValueError:
            with webdav_cache_lock:
                webdav_list_cache.pop(key, None)
            return []
        children = [dict(child) for child in children]
        with webdav_cache_lock:
            webdav_list_cache[key] = (now + _DAV_LIST_CACHE_TTL, [dict(child) for child in children])
            _remember_webdav_children_locked(conn_id, children, now)
        return children

    shortcut_file = Path(__file__).parent / "shortcuts" / "cue.shortcut"
    lan_ip_cache: dict[str, object] = {"ts": 0.0, "ip": ""}

    def _compute_lan_url(request: Request | None) -> str:
        if is_demo:
            return ""
        in_container = is_container_env()
        if request is not None:
            client_ip = (request.client.host if request.client else "") or ""
            trusted_proxy = is_trusted_proxy_ip(client_ip)
            base_scheme = request.url.scheme if request.url.scheme in ("http", "https") else "http"
            xfp = (
                (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
                if trusted_proxy
                else ""
            )
            eff_scheme = xfp if xfp in ("http", "https") else base_scheme
            candidates: list[tuple[str, str]] = []
            if trusted_proxy:
                xfh = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
                if xfh:
                    candidates.append((xfh, eff_scheme))
            req_host = (request.headers.get("host") or "").strip()
            if req_host:
                candidates.append((req_host, eff_scheme))
            for cand_raw, cand_scheme in candidates:
                h_name, h_port = parse_host_header(cand_raw)
                if h_name and is_usable_lan_host(h_name, in_container=in_container):
                    host_fmt = f"[{h_name}]" if ":" in h_name else h_name
                    default_port = 443 if cand_scheme == "https" else 80
                    if h_port is not None and h_port != default_port:
                        return f"{cand_scheme}://{host_fmt}:{h_port}"
                    return f"{cand_scheme}://{host_fmt}"

        now = time.time()
        if now - float(lan_ip_cache["ts"]) > 30.0:
            lan_ip_cache["ip"] = detect_lan_ip()
            lan_ip_cache["ts"] = now
        lan_ip = str(lan_ip_cache["ip"] or "")
        if not lan_ip:
            return ""
        port = 8766
        if request is not None:
            raw_host = (request.headers.get("host") or "").strip()
            if raw_host:
                parsed_h = urlsplit(f"http://{raw_host}")
                if parsed_h.port:
                    port = parsed_h.port
                elif (parsed_h.hostname or "").lower() not in ("testserver", ""):
                    srv = request.scope.get("server")
                    port = int(srv[1]) if (srv and srv[1]) else 80
        return f"http://{lan_ip}:{port}"

    @app.get("/api/cue/state")
    def cue_state(request: Request = None):
        has_shortcut = shortcut_file.is_file()
        _is_external = is_external_request(request) if request is not None else False
        if is_demo:
            has_source = bool(engine.default_gateway)
            return {
                "version": __version__,
                "demo_mode": True,
                "csrf_token": store.sign_csrf_token(),
                "shortcut_available": has_shortcut,
                "lan_url": "",
                "remote_password_enabled": False,
                "is_external_request": False,
                "webhook": {
                    "webhook_url": "",
                    "has_webhook_secret": False,
                    "webhook_include_meta": False,
                },
                "mode": "magnet",
                "setup_done": True,
                "has_115": False,
                "has_quark": False,
                "drive_kind": "",
                "has_webdav": False,
                "webdav_url": "",
                "has_source": has_source,
                "drive": None,
                "sources": [],
                "connections": [],
                "douban": None,
                "watchlist": [],
                "tasks": [],
                "worker": {"enabled": False, "last_tick": 0, "message": ""},
            }
        conns = store.connections()
        sources = [c for c in conns if c["kind"] not in DRIVE_KINDS and c["enabled"]]
        drive = _active_drive(conns)
        lan_url = _compute_lan_url(request)
        has_webdav = any(c["kind"] == "quark" and c.get("enabled") for c in conns)
        subs = store.subscriptions()
        mode = store.get_setting("mode", "")
        if not mode:
            mode = "115" if drive else ""
        setup_done = store.get_setting("setup_done", "") == "1" or bool(drive) or mode == "magnet"
        wl = []
        for row in store.watchlist():
            cover = row.pop("cover", "")
            row["poster"] = f"/api/posters/{row['subject_id']}" if cover else None
            wl.append(row)
        has_source = bool(sources) or bool(engine.default_gateway)
        return {
            "version": __version__,
            "demo_mode": False,
            "csrf_token": store.sign_csrf_token(),
            "shortcut_available": has_shortcut,
            "lan_url": lan_url,
            "remote_password_enabled": store.has_remote_password(),
            "is_external_request": _is_external,
            "webhook": store.webhook_settings(private=False),
            "mode": mode or ("115" if drive else "magnet"),
            "setup_done": setup_done,
            "has_115": bool(drive),
            "has_quark": bool(drive and drive["kind"] == "quark"),
            "drive_kind": drive["kind"] if drive else "",
            "has_webdav": has_webdav,
            "webdav_url": f"{lan_url}/dav" if (has_webdav and lan_url) else "",
            "has_source": has_source,
            "drive": drive,
            "sources": sources,
            "connections": conns,
            "douban": subs[0] if subs else None,
            "watchlist": wl,
            "tasks": store.tasks(),
            "worker": {"enabled": worker, "last_tick": engine.last_tick, "message": engine.worker_error},
        }

    @app.post("/api/cue/remote-access")
    def cue_remote_access(body: RemoteAccessBody, request: Request):
        _guard_demo()
        _is_external = is_external_request(request)
        has_pw = store.has_remote_password()
        if _is_external and not _has_valid_admin_token(request):
            if not has_pw:
                return JSONResponse(
                    {"detail": "首次开启外网访问密码仅限在家庭局域网或本机操作"},
                    status_code=403,
                )
            if not _has_valid_remote_cookie(request):
                return JSONResponse(
                    {"detail": "请先输入外网访问密码", "auth_required": True, "password_configured": True},
                    status_code=401,
                )
        with engine.lock:
            if body.enabled:
                pw = (body.password or "").strip()
                if not (4 <= len(pw) <= 128):
                    raise ValueError("个人访问密码长度须在 4 至 128 位之间")
                store.set_remote_password(pw)
                resp = JSONResponse(
                    {
                        "ok": True,
                        "remote_password_enabled": True,
                        "is_external_request": _is_external,
                    }
                )
                if _is_external and not _has_valid_admin_token(request):
                    _set_remote_session_cookie(resp, request)
                return resp
            store.clear_remote_password()
            resp = JSONResponse(
                {
                    "ok": True,
                    "remote_password_enabled": False,
                    "is_external_request": _is_external,
                }
            )
            resp.delete_cookie(key=REMOTE_COOKIE_NAME, path="/")
            return resp

    @app.post("/api/cue/webhook")
    def cue_save_webhook(body: WebhookSettingsBody):
        _guard_demo()
        with engine.lock:
            saved = store.save_webhook_settings(
                webhook_url=body.webhook_url,
                webhook_secret=body.webhook_secret,
                webhook_include_meta=body.webhook_include_meta,
                clear_secret=body.clear_secret,
            )
        return {"ok": True, "webhook": saved}

    @app.post("/api/webhook/test")
    def webhook_test(body: WebhookTestBody | None = None):
        _guard_demo()
        saved = store.webhook_settings(private=True)
        raw_url = (
            body.webhook_url
            if (body is not None and body.webhook_url is not None)
            else saved["webhook_url"]
        )
        clean_url = validate_webhook_url(raw_url)
        if not clean_url:
            raise ValueError("请先填写有效的 Webhook 接收地址")
        if body is not None and (body.webhook_secret or "").strip():
            secret = body.webhook_secret.strip()
        elif (body is None or body.use_saved_secret) and saved["webhook_secret"]:
            secret = saved["webhook_secret"]
        else:
            secret = ""
        inc_meta = (
            bool(body.webhook_include_meta)
            if (body is not None and body.webhook_include_meta is not None)
            else bool(saved.get("webhook_include_meta", False))
        )
        res = engine.send_test_webhook(clean_url, secret, include_meta=inc_meta)
        if res.get("ok"):
            return res
        return JSONResponse(
            {
                "ok": False,
                "provider": res.get("provider"),
                "status_code": res.get("status_code"),
                "detail": res.get("message") or "Webhook 测试失败",
            },
            status_code=502,
        )

    @app.post("/api/cue/mode")
    def cue_set_mode(body: CueModeBody, request: Request):
        _guard_demo()
        promote_drive_id = ""
        with engine.lock:
            store.set_setting("mode", body.mode)
            if body.setup_done:
                store.set_setting("setup_done", "1")
            drive = _active_drive()
            for old_sub in store.subscriptions():
                sub = dict(old_sub)
                if body.mode == "115" and drive:
                    sub["auto_download"] = True
                    sub["downloader_id"] = drive["id"]
                    promote_drive_id = drive["id"]
                elif body.mode == "magnet":
                    sub["auto_download"] = False
                store.save_subscription(sub)
        if promote_drive_id:
            engine.promote_ready_magnets_to_drive(promote_drive_id)
            engine.trigger_search_async()
        return cue_state(request)

    @app.post("/api/cue/douban")
    def cue_save_douban(body: CueDoubanBody):
        _guard_demo()
        uid = extract_douban_user_id(body.input)
        with engine.lock:
            drive = _active_drive()
            mode = store.get_setting("mode", "") or ("115" if drive else "magnet")
            auto_dl = bool(drive) and mode == "115"
            subs = store.subscriptions()
            if subs and subs[0]["user_id"] == uid:
                sub = store.save_subscription(
                    {
                        **subs[0],
                        "enabled": body.enabled,
                        "auto_download": auto_dl,
                        "downloader_id": drive["id"] if auto_dl else "",
                    }
                )
            else:
                for old in subs:
                    store.delete_subscription(old["id"])
                sub = store.save_subscription(
                    {
                        "name": "我的豆瓣想看",
                        "user_id": uid,
                        "statuses": ["wish"],
                        "auto_download": auto_dl,
                        "import_history": False,
                        "downloader_id": drive["id"] if auto_dl else "",
                        "enabled": body.enabled,
                    }
                )
        sync_error = ""
        if body.enabled:
            try:
                if getattr(engine.sync, "__func__", None) is Engine.sync:
                    engine.sync_with_fast_preview(sub["id"])
                else:
                    engine.sync(sub["id"])
            except Exception as exc:
                sync_error = str(exc)
        return {"subscription": store.subscription(sub["id"]), "sync_error": sync_error}

    @app.delete("/api/cue/douban")
    def cue_delete_douban():
        _guard_demo()
        with engine.lock:
            for old in store.subscriptions():
                store.delete_subscription(old["id"])
        return {"ok": True}

    def _unbind_drive_and_return_state(kind: str, request: Request):
        _guard_demo()
        with engine.lock:
            store.unbind_drive(kind)
            if not _active_drive():
                store.set_setting("mode", "magnet")
        return cue_state(request)

    @app.delete("/api/cue/115")
    def cue_unbind_115(request: Request):
        return _unbind_drive_and_return_state("p115", request)

    @app.delete("/api/cue/quark")
    def cue_unbind_quark(request: Request):
        return _unbind_drive_and_return_state("quark", request)

    @app.post("/api/115/qr/start")
    def api_115_qr_start(body: QrStartBody | None = None):
        _guard_demo()
        app_name = body.app if body else "alipaymini"
        tok = qr_start(app_name)
        tok["image_url"] = f"/api/115/qr/image?uid={tok['uid']}&app={tok['app']}"
        return tok

    @app.get("/api/115/qr/image")
    def api_115_qr_image(uid: str, app: str = "alipaymini"):
        _guard_demo()
        png = qr_image(uid, app)
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})

    @app.post("/api/115/qr/poll")
    def api_115_qr_poll(body: QrPollBody):
        _guard_demo()
        res = qr_poll(body.uid, body.time, body.sign, body.app)
        if res.get("state") != "confirmed":
            return res
        root = normalize_cloud_path(body.root, default="/Cue影音")
        with engine.lock:
            existing = [c for c in store.connections() if c["kind"] == "p115"]
            cid = existing[0]["id"] if existing else "p115-direct"
            conn = store.save_connection(
                {
                    "id": cid,
                    "name": f"115 · {res['account']}",
                    "kind": "p115",
                    "config": {
                        "cookie": res["cookie"],
                        "account": res["account"],
                        "uid": res["user_id"],
                        "root": root,
                    },
                    "enabled": True,
                }
            )
            store.set_setting("mode", "115")
            store.set_setting("setup_done", "1")
            store.set_active_drive(cid)
            subs = store.subscriptions()
            has_sub = bool(subs)
            for old_sub in subs:
                sub = dict(old_sub)
                sub["auto_download"] = True
                sub["downloader_id"] = cid
                store.save_subscription(sub)
        if has_sub:
            engine.promote_ready_magnets_to_drive(cid)
            engine.trigger_search_async()
        return {"state": "confirmed", "account": res["account"], "connection": conn}

    @app.post("/api/quark/qr/start")
    def api_quark_qr_start():
        _guard_demo()
        tok = quark_qr_start()
        tok["image_url"] = f"/api/quark/qr/image?token={tok['token']}"
        return tok

    @app.get("/api/quark/qr/image")
    def api_quark_qr_image(token: str):
        _guard_demo()
        svg = quark_qr_image(token)
        return Response(content=svg, media_type="image/svg+xml", headers={"Cache-Control": "no-store"})

    @app.post("/api/quark/qr/poll")
    def api_quark_qr_poll(body: QuarkQrPollBody):
        _guard_demo()
        res = quark_qr_poll(body.token)
        if res.get("state") != "confirmed":
            return res
        root = normalize_cloud_path(body.root, default="/Cue影音")
        with engine.lock:
            existing = [c for c in store.connections() if c["kind"] == "quark"]
            cid = existing[0]["id"] if existing else "quark-direct"
            conn = store.save_connection(
                {
                    "id": cid,
                    "name": f"夸克 · {res['account']}",
                    "kind": "quark",
                    "config": {
                        "cookie": res["cookie"],
                        "account": res["account"],
                        "uid": res["user_id"],
                        "root": root,
                    },
                    "enabled": True,
                }
            )
            store.set_setting("mode", "115")
            store.set_setting("setup_done", "1")
            store.set_active_drive(cid)
            subs = store.subscriptions()
            has_sub = bool(subs)
            for old_sub in subs:
                sub = dict(old_sub)
                sub["auto_download"] = True
                sub["downloader_id"] = cid
                store.save_subscription(sub)
        if has_sub:
            engine.promote_ready_magnets_to_drive(cid)
            engine.trigger_search_async()
        return {"state": "confirmed", "account": res["account"], "connection": conn}

    @app.get("/api/115/folders")
    def api_115_folders(path: str = "/"):
        _guard_demo()
        drive = _active_drive()
        if not drive:
            raise ValueError("尚未绑定 115 或夸克网盘")
        full = store.connection(drive["id"], private=True)
        if not full or full.get("broken"):
            raise ValueError("网盘连接无效，请重新扫码绑定")
        norm_path = normalize_cloud_path(path, default="/")
        adapter = _drive_adapter(full)
        try:
            raw_items = (
                adapter.ls_dirs(norm_path) if hasattr(adapter, "ls_dirs") else adapter.ls(norm_path)
            )
            items = [x for x in raw_items if x.get("is_dir")]
            items.sort(key=lambda x: x["name"].casefold())
            return {"path": norm_path, "current_root": full["config"].get("root", "/Cue影音"), "folders": items}
        finally:
            adapter.close()

    @app.post("/api/115/folder")
    def api_115_set_folder(body: P115FolderBody):
        _guard_demo()
        drive = _active_drive()
        if not drive:
            raise ValueError("尚未绑定 115 或夸克网盘")
        root = normalize_cloud_path(body.root, default="/Cue影音")
        full = store.connection(drive["id"], private=True)
        if not full or full.get("broken"):
            raise ValueError("网盘连接无效，请重新扫码绑定")
        if body.create:
            adapter = _drive_adapter(full)
            try:
                adapter.prepare(root)
            finally:
                adapter.close()
        with engine.lock:
            latest = store.connection(drive["id"], private=True)
            if not latest or latest.get("broken"):
                raise ValueError("网盘连接已解绑或变更，请重新保存")
            cfg = dict(latest["config"], root=root)
            return store.save_connection(
                {"id": latest["id"], "name": latest["name"], "kind": latest["kind"], "config": cfg, "enabled": True}
            )

    @app.api_route("/dav", methods=DAV_ROUTE_METHODS)
    @app.api_route("/dav/{subpath:path}", methods=DAV_ROUTE_METHODS)
    def webdav_endpoint(request: Request):
        if is_demo:
            return Response("演示模式不提供 WebDAV 挂载", status_code=403, media_type="text/plain; charset=utf-8")
        method = request.method.upper()
        dav_headers = {
            "DAV": "1",
            "Allow": ", ".join(DAV_READ_METHODS),
            "Accept-Ranges": "bytes",
            "MS-Author-Via": "DAV",
        }
        if method == "OPTIONS":
            return Response(status_code=200, headers=dav_headers)
        if method not in DAV_READ_METHODS:
            return Response(
                "WebDAV 为只读挂载，不支持此操作",
                status_code=405,
                headers=dav_headers,
                media_type="text/plain; charset=utf-8",
            )
        raw_sub = str(request.path_params.get("subpath") or "").strip("/")
        try:
            cloud_path = normalize_cloud_path("/" + raw_sub, default="/") if raw_sub else "/"
        except ValueError:
            return Response("路径无效", status_code=400, media_type="text/plain; charset=utf-8")
        full = _find_webdav_connection()
        if not full:
            return Response(
                "尚未绑定可用的夸克网盘，请先在 Cue 中扫码绑定",
                status_code=503,
                media_type="text/plain; charset=utf-8",
            )
        adapter = None
        lease = None
        conn_id = str(full.get("id") or "")
        try:
            adapter = _drive_adapter(full)
            lease = _DavAdapterLease(adapter)
            adapter = None
            try:
                item = _webdav_stat_cached(conn_id, cloud_path, lease.adapter)
            except QuarkAuthError:
                raise
            except ValueError as exc:
                if "找不到" in str(exc):
                    return Response(
                        "文件或目录不存在", status_code=404, media_type="text/plain; charset=utf-8"
                    )
                raise
            if method == "PROPFIND":
                depth = (request.headers.get("depth") or "1").strip().lower()
                if depth not in ("0", "1"):
                    depth = "1"
                responses_xml = [
                    _dav_response_xml(
                        _dav_href(item["path"], bool(item["is_dir"])),
                        item.get("name") or "",
                        bool(item["is_dir"]),
                        item.get("size") or 0,
                        str(item.get("fid") or ""),
                        float(item.get("mtime") or 0.0),
                    )
                ]
                if item["is_dir"] and depth != "0":
                    children = _webdav_children_cached(conn_id, cloud_path, lease.adapter)
                    for child in children:
                        responses_xml.append(
                            _dav_response_xml(
                                _dav_href(child["path"], bool(child.get("is_dir"))),
                                child.get("name") or "",
                                bool(child.get("is_dir")),
                                child.get("size") or 0,
                                str(child.get("fid") or ""),
                                float(child.get("mtime") or 0.0),
                            )
                        )
                body = (
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<d:multistatus xmlns:d="DAV:">'
                    + "".join(responses_xml)
                    + "</d:multistatus>"
                )
                return Response(
                    content=body.encode("utf-8"),
                    status_code=207,
                    media_type='application/xml; charset="utf-8"',
                    headers={"DAV": "1"},
                )
            if item["is_dir"]:
                return Response(
                    "目录不支持直接下载",
                    status_code=405,
                    headers=dav_headers,
                    media_type="text/plain; charset=utf-8",
                )
            fid = str(item.get("fid") or "")
            if not fid:
                return Response("文件编号缺失", status_code=502, media_type="text/plain; charset=utf-8")
            total_size = int(item.get("size") or 0)
            mtime = float(item.get("mtime") or 0.0)
            etag = f'"{fid}-{total_size}"'
            last_modified = formatdate(mtime if mtime > 0 else time.time(), usegmt=True)
            range_hdr = (request.headers.get("range") or "").strip()
            if method in ("GET", "HEAD") and not range_hdr:
                not_modified = False
                inm = (request.headers.get("if-none-match") or "").strip()
                if inm:
                    tags = {part.strip().removeprefix("W/") for part in inm.split(",") if part.strip()}
                    not_modified = "*" in tags or etag in tags
                else:
                    ims = (request.headers.get("if-modified-since") or "").strip()
                    if ims and mtime > 0:
                        try:
                            parsed_dt = parsedate_to_datetime(ims)
                            if parsed_dt is not None:
                                if parsed_dt.tzinfo is None:
                                    parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
                                not_modified = int(mtime) <= int(parsed_dt.timestamp())
                        except (TypeError, ValueError, OverflowError):
                            not_modified = False
                if not_modified:
                    return Response(
                        status_code=304,
                        headers={"ETag": etag, "Last-Modified": last_modified, "DAV": "1"},
                    )
            try:
                parsed_range = _parse_dav_range(range_hdr, total_size) if range_hdr else None
            except _DavRangeNotSatisfiable:
                return Response(
                    status_code=416,
                    headers={
                        **dav_headers,
                        "Content-Range": f"bytes */{max(0, total_size)}",
                        "Content-Length": "0",
                    },
                    media_type="text/plain; charset=utf-8",
                )
            if parsed_range is None:
                status_code = 200
                start, end = 0, total_size - 1
            else:
                status_code = 206
                start, end = parsed_range
            ctype = mimetypes.guess_type(item.get("name") or "")[0] or "application/octet-stream"
            out_headers = {
                "Content-Type": ctype,
                "Accept-Ranges": "bytes",
                "DAV": "1",
                "ETag": etag,
                "Last-Modified": last_modified,
            }
            if total_size > 0:
                out_headers["Content-Length"] = str(end - start + 1)
                if status_code == 206:
                    out_headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"
            else:
                out_headers["Content-Length"] = "0"
            if method == "HEAD":
                return Response(status_code=status_code, headers=out_headers)
            if total_size <= 0:
                return Response(status_code=200, headers=out_headers)
            prefetcher = _DavSegmentPrefetcher(
                lease, webdav_chunk_cache, conn_id, fid, total_size, start, end
            )
            lease = None
            try:
                prefetcher.prefetch_initial()
                first_data = prefetcher.result(0)
            except Exception:
                prefetcher.close()
                raise
            if prefetcher.deliver_count == 1:
                prefetcher.close()
                return Response(content=first_data, status_code=status_code, headers=out_headers)
            stream_response = StreamingResponse(
                _dav_stream_chunks(prefetcher, first_data),
                status_code=status_code,
                headers=out_headers,
            )
            prefetcher = None
            return stream_response
        except QuarkAuthError:
            return Response(
                "夸克网盘登录态已过期，请在 Cue 中重新扫码绑定",
                status_code=401,
                media_type="text/plain; charset=utf-8",
            )
        except ValueError as exc:
            return Response(
                str(exc) or "WebDAV 请求失败", status_code=502, media_type="text/plain; charset=utf-8"
            )
        except Exception:
            return Response(
                "夸克网盘请求失败，请稍后重试", status_code=502, media_type="text/plain; charset=utf-8"
            )
        finally:
            if lease is not None:
                lease.release_owner()

    @app.post("/api/cue/shortcut")
    async def api_cue_shortcut(request: Request, format: str = "json"):
        as_text = (format or "").strip().lower() == "text"
        ctype = (request.headers.get("content-type") or "").lower()
        raw_bytes = await request.body()

        def _err_out(msg: str):
            if as_text:
                return Response(msg, media_type="text/plain; charset=utf-8")
            return {"ok": False, "action": "error", "message": msg, "detail": msg}

        if "multipart/form-data" not in ctype and _looks_like_binary_media(raw_bytes, ctype):
            return _err_out("检测到原始截图文件，请在快捷指令中添加“从图像中提取文本”后再发送到 Cue")

        q_val, t_val, auto_enq = "", "", True
        saw_binary_part = False
        try:
            if "application/json" in ctype or raw_bytes.lstrip().startswith(b"{"):
                import json as _json

                payload = _json.loads(raw_bytes.decode("utf-8", errors="replace") or "{}")
                if not isinstance(payload, dict):
                    raise ValueError("invalid json payload")
                body = ShortcutBody(**payload)
                q_val, t_val, auto_enq = body.query, body.text, body.auto_enqueue
            elif "multipart/form-data" in ctype:
                from email.parser import BytesParser
                from email.policy import default as _email_default

                mime_raw = f"Content-Type: {request.headers.get('content-type')}\r\n\r\n".encode("latin-1", "ignore") + raw_bytes
                msg_obj = BytesParser(policy=_email_default).parsebytes(mime_raw)
                fields: dict[str, str] = {}
                if msg_obj.is_multipart():
                    for part in msg_obj.iter_parts():
                        if part.get_content_disposition() == "form-data":
                            pname = part.get_param("name", header="content-disposition")
                            pbytes = part.get_payload(decode=True) or b""
                            pct = part.get_content_type() or ""
                            if _looks_like_binary_media(pbytes, pct):
                                saw_binary_part = True
                                continue
                            if pname:
                                fields[str(pname)] = pbytes.decode("utf-8", errors="replace")
                q_val = (fields.get("query") or "")[:300]
                t_val = (fields.get("text") or "")[:20000]
                if "auto_enqueue" in fields:
                    auto_enq = fields["auto_enqueue"].strip().lower() not in ("0", "false", "no")
            else:
                from urllib.parse import parse_qs as _pqs

                parsed_form = _pqs(raw_bytes.decode("utf-8", errors="replace"), keep_blank_values=True)
                q_val = (parsed_form.get("query") or [""])[0][:300]
                t_val = (parsed_form.get("text") or [""])[0][:20000]
                if "auto_enqueue" in parsed_form:
                    auto_enq = (parsed_form["auto_enqueue"][0] or "").strip().lower() not in ("0", "false", "no")
                if not q_val and not t_val and raw_bytes:
                    t_val = raw_bytes.decode("utf-8", errors="replace")[:20000]
        except Exception:
            return _err_out("请求格式无法识别，请更新快捷指令后重试")

        if not q_val and not t_val and saw_binary_part:
            return _err_out("检测到原始截图文件，请在快捷指令中添加“从图像中提取文本”后再发送到 Cue")

        cands = extract_shortcut_candidates(q_val, t_val)
        if is_demo:
            cands = cands[:2]
        if not cands:
            return _err_out("未在当前画面识别到电影或剧集名称，请切到有片名的画面重试")

        def _execute_shortcut():
            chosen = None
            matched_query = ""
            last_err = ""
            for cand in cands:
                res = engine.search(cand)
                items = res.get("items") or []
                if not items:
                    if res.get("errors"):
                        last_err = res["errors"][0].get("message") or ""
                    continue
                strict = choose_candidate(cand, None, items)
                if strict:
                    chosen = strict
                    matched_query = cand
                    break
            if not chosen:
                return _err_out(last_err or f"暂未找到《{cands[0]}》的高清片源")

            clean_title = clean_folder_title(chosen.get("title") or matched_query)
            res_num = int(chosen.get("resolution") or 0)
            res_label = "4K UHD" if res_num >= 2160 else (f"{res_num}P" if res_num >= 720 else "高清")
            drive = None if is_demo else _active_drive()
            saved_mode = "" if is_demo else store.get_setting("mode", "")
            mode = "magnet" if is_demo else (saved_mode or ("115" if drive else "magnet"))

            if not is_demo and auto_enq and mode == "115" and drive:
                brand = _drive_label(drive["kind"])
                try:
                    task = engine.enqueue_resource(chosen["id"], drive["id"])
                    engine.wake()
                except Exception as exc:
                    return _err_out(str(exc) if is_safe_user_error(exc) else f"提交{brand}离线任务失败")
                msg = f"已自动入库{brand}：《{clean_title}》（{res_label}）"
                if as_text:
                    return Response(msg, media_type="text/plain; charset=utf-8")
                return {
                    "ok": True,
                    "action": "queued_115",
                    "query": matched_query,
                    "title": clean_title,
                    "resource_name": chosen.get("name") or clean_title,
                    "resolution": res_num,
                    "magnet": task["magnet"],
                    "task_id": task["id"],
                    "message": msg,
                }

            try:
                mag = chosen.get("magnet") or engine.resolve(chosen["id"])
            except Exception as exc:
                return _err_out(str(exc) if is_safe_user_error(exc) else "提取高清磁力链失败")
            if not is_demo and auto_enq and saved_mode == "115" and not drive:
                msg = f"尚未连接 115 网盘，已改为提取《{clean_title}》（{res_label}）高清磁力链"
            else:
                msg = f"已找到《{clean_title}》（{res_label}）高清磁力链"
            if as_text:
                return Response(f"{msg}\n{mag}", media_type="text/plain; charset=utf-8")
            return {
                "ok": True,
                "action": "magnet",
                "query": matched_query,
                "title": clean_title,
                "resource_name": chosen.get("name") or clean_title,
                "resolution": res_num,
                "magnet": mag,
                "message": msg,
            }

        return await run_in_threadpool(_execute_shortcut)

    @app.get("/api/cue/shortcut.shortcut")
    def api_cue_shortcut_download():
        if not shortcut_file.is_file():
            return JSONResponse({"detail": "快捷指令文件不存在"}, status_code=404)
        return FileResponse(
            shortcut_file,
            media_type="application/octet-stream",
            filename="Cue.shortcut",
        )

    @app.get("/api/diagnostics/request-check")
    def diagnostics_request_check(request: Request):
        return {
            "app": "Cue",
            "version": __version__,
            "request_check": _build_request_check(request),
        }

    @app.get("/api/diagnostics")
    def diagnostics(request: Request = None):
        req_chk = _build_request_check(request)
        if is_demo:
            return {
                "app": "Cue",
                "version": __version__,
                "demo_mode": True,
                "mode": "magnet",
                "request_check": req_chk,
                "webhook": {
                    "enabled": False,
                    "provider": "",
                    "url": "",
                    "has_secret": False,
                    "include_meta": False,
                },
                "connections": [],
                "subscriptions": 0,
                "tasks_summary": {},
                "worker_error": "",
                "recent_events": [],
            }
        conns = store.connections()
        wh = store.webhook_settings(private=False)
        wh_url = wh["webhook_url"]
        return {
            "app": "Cue",
            "version": __version__,
            "mode": store.get_setting("mode", ""),
            "request_check": req_chk,
            "webhook": {
                "enabled": bool(wh_url),
                "provider": detect_webhook_provider(wh_url) if wh_url else "",
                "url": redact_webhook_url(wh_url),
                "has_secret": bool(wh["has_webhook_secret"]),
                "include_meta": bool(wh["webhook_include_meta"]),
            },
            "connections": [
                {
                    "kind": c["kind"],
                    "name": {
                        "p115": "115 网盘",
                        "quark": "夸克网盘",
                    }.get(c["kind"], c["name"]),
                    "enabled": bool(c["enabled"]),
                    "root": c["config"].get("root", ""),
                }
                for c in conns
            ],
            "subscriptions": len(store.subscriptions()),
            "tasks_summary": dict(Counter(t["status"] for t in store.tasks())),
            "worker_error": engine.worker_error,
            "recent_events": [e["message"] for e in store.events()[:12]],
        }

    @app.get("/")
    def index():
        html = (static / "index.html").read_text(encoding="utf-8")
        for asset in ("style.css", "app.js"):
            try:
                stamp = int((static / asset).stat().st_mtime)
            except OSError:
                continue
            html = html.replace(
                f"/static/{asset}?v={__version__}",
                f"/static/{asset}?v={__version__}-{stamp}",
            )
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    app.mount("/static", StaticFiles(directory=static), name="static")
    app.add_middleware(_CollapseSlashesMiddleware)
    return app
