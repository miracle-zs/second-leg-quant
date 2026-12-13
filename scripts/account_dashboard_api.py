"""Store/serve static HUD shells and JSON APIs backed by SQLite (WAL) via db_store.

High-performance architecture:
- Pre-baked HTTP/1.1 wire frames (single-write, TCP_NODELAY) eliminating the 40ms
  Nagle + Delayed ACK stall and per-request header assembly overhead.
- Thread-local persistent read-only SQLite connections with PRAGMA data_version
  invalidation caching across all read endpoints (/api/config, /api/candidate-version,
  /api/candidates, /api/account, /api/active-positions, /api/signals, /api/resonance,
  /api/drawings, /api/position-watch, /api/reviews).
- Event-driven selectors (epoll/kqueue) multi-worker HTTP/1.1 server (SO_REUSEPORT)
  for production (`main()`), plus full `create_handler` / `DashboardHTTPServer`
  compatibility for embedded use and unit tests.
- Background Binance ticker/premium cache warmer fetching per-symbol endpoints when
  the watchlist is small (~1 KB vs 520 KB) so dashboard refreshes hit RAM cache in <0.2ms.
"""
from __future__ import annotations

import argparse
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
import errno
import gzip
import hashlib
import http.client
import json
import math
import mimetypes
import os
import re
import selectors
import signal
import socket
import sqlite3
import stat
import sys
import threading
import time
import weakref
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional, TypeVar
from urllib.parse import parse_qs, quote, urlsplit

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
WEB_DIR = PROJECT_ROOT / "web"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from binance_client import BINANCE_FUTURES_BASE_URL  # noqa: E402
from config import (  # noqa: E402
    DEFAULT_ENV_PATH,
    DEFAULT_TV_LAYOUT_ID,
    HIGH_TURNOVER_THRESHOLD,
    clean_symbol,
    get_atr_trailing_config,
    get_env_setting,
    get_watchlist_symbols,
    normalize_position_side,
    open_sqlite_connection,
    position_storage_key,
)
import db_store  # noqa: E402
import http_client  # noqa: E402
from tv_trendline_engine import (  # noqa: E402
    is_valid_15m_trendline,
    is_valid_1h_trendline,
)

_TEXT_CONTENT_TYPES = {"application/javascript", "application/json"}
_BINANCE_FAPI_BASE = BINANCE_FUTURES_BASE_URL
_BINANCE_ALLOWED_INTERVALS = frozenset({"1m", "5m", "15m", "1h", "4h", "1d"})
_BINANCE_PROXY_TTL_SEC = 15.0
_BINANCE_KLINES_TTL_SEC = 12.0
_BINANCE_PROXY_CACHE_MAX_ENTRIES = 128
_STATIC_CACHE_MAX_ENTRIES = 64
_SIGNALS_CACHE_MAX_ENTRIES = 64
_REVIEWS_CACHE_MAX_ENTRIES = 16
_BINANCE_PROXY_TIMEOUT_SEC = 10.0
_BINANCE_SINGLEFLIGHT_WAIT_TIMEOUT_SEC = 25.0
_STATIC_IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
_PER_SYMBOL_WARMER_MAX_SYMBOLS = 12
_BG_WARMER_INTERVAL_SEC = 10.0
_BG_WARMER_TTL_SEC = 20.0
CHINESE_TV_MAP: dict[str, str] = {
    "龙虾USDT": "BINANCE:LONGXIAUSDT.P",
    "哈基米USDT": "BINANCE:HAJIMIUSDT.P",
    "我踏马来了USDT": "BINANCE:WOTAMALAILIAOUSDT.P",
    "币安人生USDT": "BINANCE:BIANRENSHENGUSDT.P",
    "牛来USDT": "BINANCE:NIULAIUSDT.P",
}
_HTML_STATIC_ASSET_RE = re.compile(
    r"""(?P<prefix>\b(?:href|src)\s*=\s*)(?P<quote>["'])(?P<path>static/[^"'?#\s]+)(?P<query>\?[^"'#\s]*)?(?P<frag>#[^"'\s]*)?(?P=quote)""",
    re.IGNORECASE,
)
_BINANCE_RATE_LIMIT_MAX_REQUESTS = 30
_BINANCE_RATE_LIMIT_WINDOW_SEC = 60.0
_RATE_LIMIT_MAX_CLIENTS = 4096
_TRUSTED_PROXY_IPS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
_SYMBOL_PATTERN = re.compile(r"^[A-Z0-9\u4e00-\u9fa5]{1,28}(?:USDT|USDC|BUSD)\Z")
_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "frame-src https://s.tradingview.com; "
    "frame-ancestors 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)
_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "SAMEORIGIN"),
    ("Referrer-Policy", "strict-origin-when-cross-origin"),
    ("Content-Security-Policy", _CONTENT_SECURITY_POLICY),
)
_SECURITY_HEADERS_WIRE = "".join(f"{k}: {v}\r\n" for k, v in _SECURITY_HEADERS).encode("latin-1")
_GZIP_MIN_BYTES = 1024
_GZIP_COMPRESS_LEVEL = 6

_STATUS_PHRASES: dict[int, str] = {
    200: "OK",
    304: "Not Modified",
    400: "Bad Request",
    403: "Forbidden",
    404: "Not Found",
    405: "Method Not Allowed",
    413: "Payload Too Large",
    429: "Too Many Requests",
    500: "Internal Server Error",
    502: "Bad Gateway",
    503: "Service Unavailable",
    504: "Gateway Timeout",
}

_CONFIG_ENV_KEYS: tuple[str, ...] = (
    "TRADINGVIEW_LAYOUT_ID",
    "WATCHLIST_SYMBOLS",
    "ATR_PERIOD",
    "ATR_ACTIVATION_MULT",
    "ATR_LOCK_MULT",
    "ATR_ACTIVATION_MIN_PCT",
    "ATR_ACTIVATION_MAX_PCT",
    "ATR_LOCK_MIN_PCT",
    "ATR_LOCK_MAX_PCT",
    "ATR_TRAIL_STEP_MULT",
)

_T = TypeVar("_T")


class _ProxyFlight:
    """Singleflight coordination slot for concurrent cache-miss proxy requests."""

    __slots__ = ("event", "status", "body", "gz_body", "err_exc")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.status: int = 0
        self.body: bytes = b""
        self.gz_body: Optional[bytes] = None
        self.err_exc: Optional[BaseException] = None


class _ResponseSpec:
    """Immutable HTTP response descriptor shared by BaseHTTPRequestHandler and FastHTTPServer."""

    __slots__ = (
        "status",
        "body",
        "content_type",
        "cache_control",
        "extra_headers",
        "send_body",
        "is_plain_error",
        "wire",
    )

    def __init__(
        self,
        status: int,
        body: bytes,
        content_type: str = "",
        *,
        cache_control: str = "no-store",
        extra_headers: Optional[tuple[tuple[str, str], ...]] = None,
        send_body: bool = True,
        is_plain_error: bool = False,
        wire: Optional[bytes] = None,
    ) -> None:
        self.status = status
        self.body = body
        self.content_type = content_type
        self.cache_control = cache_control
        self.extra_headers = extra_headers or ()
        self.send_body = send_body
        self.is_plain_error = is_plain_error
        self.wire = wire

    def to_wire(self, *, close_conn: bool = False) -> bytes:
        if self.wire is not None and not close_conn:
            return self.wire
        phrase = _STATUS_PHRASES.get(self.status, "OK")
        parts: list[bytes] = [f"HTTP/1.1 {self.status} {phrase}\r\n".encode("latin-1")]
        if self.content_type:
            parts.append(f"Content-Type: {self.content_type}\r\n".encode("latin-1"))
        if self.cache_control:
            parts.append(f"Cache-Control: {self.cache_control}\r\n".encode("latin-1"))
        if self.status != 304:
            parts.append(f"Content-Length: {len(self.body)}\r\n".encode("latin-1"))
        parts.append(_SECURITY_HEADERS_WIRE)
        for k, v in self.extra_headers:
            parts.append(f"{k}: {v}\r\n".encode("latin-1"))
        if close_conn:
            parts.append(b"Connection: close\r\n")
        parts.append(b"\r\n")
        if self.send_body and self.status != 304 and self.body:
            parts.append(self.body)
        return b"".join(parts)


class _BakedEntry:
    """Pre-serialized, pre-gzipped response bundle with pre-baked HTTP/1.1 wire frames."""

    __slots__ = (
        "body",
        "gz_body",
        "content_type",
        "etag",
        "gz_etag",
        "cache_control",
        "wire_200_raw",
        "wire_200_gz",
        "wire_304_raw",
        "wire_304_gz",
        "wire_head_raw",
        "wire_head_gz",
    )

    def __init__(
        self,
        body: bytes,
        gz_body: Optional[bytes],
        content_type: str,
        etag: str,
        gz_etag: Optional[str],
        cache_control: str = "no-cache",
    ) -> None:
        self.body = body
        self.gz_body = gz_body
        self.content_type = content_type
        self.etag = etag
        self.gz_etag = gz_etag
        self.cache_control = cache_control

        ct_b = content_type.encode("latin-1")
        cc_b = cache_control.encode("latin-1")
        etag_b = etag.encode("latin-1")
        vary_b = b"Vary: Accept-Encoding\r\n" if gz_body is not None else b""

        raw_hdr = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: " + ct_b + b"\r\n"
            b"Cache-Control: " + cc_b + b"\r\n"
            b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
            + _SECURITY_HEADERS_WIRE
            + b"ETag: " + etag_b + b"\r\n"
            + vary_b
            + b"\r\n"
        )
        self.wire_head_raw = raw_hdr
        self.wire_200_raw = raw_hdr + body
        self.wire_304_raw = (
            b"HTTP/1.1 304 Not Modified\r\n"
            b"ETag: " + etag_b + b"\r\n"
            b"Cache-Control: " + cc_b + b"\r\n"
            + vary_b
            + _SECURITY_HEADERS_WIRE
            + b"\r\n"
        )

        if gz_body is not None and gz_etag is not None:
            gz_etag_b = gz_etag.encode("latin-1")
            gz_hdr = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: " + ct_b + b"\r\n"
                b"Cache-Control: " + cc_b + b"\r\n"
                b"Content-Length: " + str(len(gz_body)).encode("ascii") + b"\r\n"
                + _SECURITY_HEADERS_WIRE
                + b"ETag: " + gz_etag_b + b"\r\n"
                b"Vary: Accept-Encoding\r\n"
                b"Content-Encoding: gzip\r\n"
                b"\r\n"
            )
            self.wire_head_gz: Optional[bytes] = gz_hdr
            self.wire_200_gz: Optional[bytes] = gz_hdr + gz_body
            self.wire_304_gz: Optional[bytes] = (
                b"HTTP/1.1 304 Not Modified\r\n"
                b"ETag: " + gz_etag_b + b"\r\n"
                b"Cache-Control: " + cc_b + b"\r\n"
                b"Vary: Accept-Encoding\r\n"
                + _SECURITY_HEADERS_WIRE
                + b"\r\n"
            )
        else:
            self.wire_head_gz = None
            self.wire_200_gz = None
            self.wire_304_gz = None

    def make_response(
        self,
        headers: Any,
        *,
        send_body: bool = True,
        cache_control_override: Optional[str] = None,
    ) -> _ResponseSpec:
        use_gzip = self.gz_body is not None and _accepts_gzip(headers)
        active_etag = self.gz_etag if (use_gzip and self.gz_etag is not None) else self.etag
        active_body = self.gz_body if use_gzip else self.body
        cc = cache_control_override if cache_control_override is not None else self.cache_control
        can_use_wire = cache_control_override is None or cache_control_override == self.cache_control

        if _matches_etag(_get_header(headers, "If-None-Match"), active_etag):
            extra: list[tuple[str, str]] = [("ETag", active_etag)]
            if self.gz_body is not None:
                extra.append(("Vary", "Accept-Encoding"))
            wire = (self.wire_304_gz if use_gzip else self.wire_304_raw) if can_use_wire else None
            return _ResponseSpec(
                304,
                b"",
                "",
                cache_control=cc,
                extra_headers=tuple(extra),
                send_body=False,
                wire=wire,
            )

        extra = [("ETag", active_etag)]
        if self.gz_body is not None:
            extra.append(("Vary", "Accept-Encoding"))
        if use_gzip:
            extra.append(("Content-Encoding", "gzip"))
        if can_use_wire:
            if send_body:
                wire = self.wire_200_gz if use_gzip else self.wire_200_raw
            else:
                wire = self.wire_head_gz if use_gzip else self.wire_head_raw
        else:
            wire = None
        return _ResponseSpec(
            200,
            active_body,
            self.content_type,
            cache_control=cc,
            extra_headers=tuple(extra),
            send_body=send_body,
            wire=wire,
        )


def _maybe_gzip(body: bytes) -> Optional[bytes]:
    if len(body) >= _GZIP_MIN_BYTES:
        return gzip.compress(body, compresslevel=_GZIP_COMPRESS_LEVEL)
    return None


def _etag_pair(body: bytes, gz_body: Optional[bytes]) -> tuple[str, Optional[str]]:
    digest = hashlib.sha256(body).hexdigest()[:16]
    etag = f'"{digest}"'
    gz_etag = f'"{digest}-gzip"' if gz_body is not None else None
    return etag, gz_etag


def _bake_entry(
    body: bytes,
    content_type: str = "application/json; charset=utf-8",
    cache_control: str = "no-cache",
) -> _BakedEntry:
    gz_body = _maybe_gzip(body)
    etag, gz_etag = _etag_pair(body, gz_body)
    return _BakedEntry(body, gz_body, content_type, etag, gz_etag, cache_control)


def _make_nostore_json_wire(body: bytes) -> bytes:
    return (
        b"HTTP/1.1 200 OK\r\n"
        b"Content-Type: application/json; charset=utf-8\r\n"
        b"Cache-Control: no-store\r\n"
        b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
        + _SECURITY_HEADERS_WIRE
        + b"\r\n"
        + body
    )


def _get_header(headers: Any, name: str) -> Optional[str]:
    if not headers:
        return None
    raw = headers.get(name)
    if raw is not None:
        return str(raw)
    target = name.lower()
    raw_low = headers.get(target)
    if raw_low is not None:
        return str(raw_low)
    for key, val in headers.items():
        if str(key).lower() == target:
            return str(val)
    return None


def _accepts_gzip(headers: Any) -> bool:
    raw = _get_header(headers, "Accept-Encoding")
    if not raw:
        return False
    low = str(raw).lower()
    if "gzip" not in low:
        return False
    for part in low.split(","):
        tokens = [tok.strip() for tok in part.split(";")]
        if tokens[0] != "gzip":
            continue
        q_val = 1.0
        for param in tokens[1:]:
            if param.startswith("q="):
                try:
                    q_val = float(param[2:])
                except ValueError:
                    q_val = 0.0
                break
        if q_val > 0.0:
            return True
    return False


def _build_drawings_summary_payload(cache_path: Path, layout_id: str, now_ts: Optional[float] = None) -> dict[str, Any]:
    """Read local TV drawings cache and summarize each symbol's valid 15m/1h trendlines."""
    if not cache_path.is_file():
        return {"layout_id": layout_id, "updated_at": None, "drawings": {}}
    raw = json.loads(cache_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid TV drawings cache payload in {cache_path}")
    by_symbol = raw.get("drawings_by_symbol")
    if not isinstance(by_symbol, dict):
        by_symbol = {}
    ts = now_ts if now_ts is not None else time.time()

    def _serialize_lines(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not lines:
            return []
        ordered = sorted(
            lines,
            key=lambda ln: (int(ln.get("server_update_time") or 0), int(ln.get("t2") or 0)),
            reverse=True,
        )
        result: list[dict[str, Any]] = []
        for ln in ordered:
            p1 = float(ln["p1"])
            p2 = float(ln["p2"])
            slope = "DESC" if p2 < p1 else ("ASC" if p2 > p1 else "FLAT")
            result.append({
                "id": ln["id"],
                "interval": str(ln.get("interval") or ""),
                "t1": int(ln["t1"]),
                "p1": p1,
                "t2": int(ln["t2"]),
                "p2": p2,
                "slope": slope,
                "dt1_str": str(ln.get("dt1_str") or ""),
                "dt2_str": str(ln.get("dt2_str") or ""),
                "server_update_time": ln.get("server_update_time"),
            })
        return result

    summarized: dict[str, dict[str, Any]] = {}
    for sym, lines in by_symbol.items():
        if not isinstance(sym, str) or not isinstance(lines, list):
            continue
        valid_15m = _serialize_lines(
            [ln for ln in lines if isinstance(ln, dict) and is_valid_15m_trendline(ln, current_time=ts)]
        )
        valid_1h = _serialize_lines(
            [ln for ln in lines if isinstance(ln, dict) and is_valid_1h_trendline(ln, current_time=ts)]
        )
        if not valid_15m and not valid_1h:
            continue
        summarized[sym.strip().upper()] = {
            "line_15m": valid_15m[0] if valid_15m else None,
            "line_1h": valid_1h[0] if valid_1h else None,
            "lines_15m": valid_15m,
            "lines_1h": valid_1h,
            "count_15m": len(valid_15m),
            "count_1h": len(valid_1h),
        }

    return {
        "layout_id": str(raw.get("layout_id") or layout_id),
        "updated_at": raw.get("updated_at"),
        "drawings": summarized,
    }


def _is_valid_symbol(symbol: str) -> bool:
    if not isinstance(symbol, str) or not (5 <= len(symbol) <= 32):
        return False
    return _SYMBOL_PATTERN.fullmatch(symbol) is not None


def _build_position_watch_map(positions: list[dict[str, object]]) -> dict[str, dict[str, Any]]:
    watches: dict[str, dict[str, Any]] = {}
    for pos in positions:
        sym = clean_symbol(str(pos.get("symbol") or ""))
        if not sym:
            continue
        side = normalize_position_side(str(pos["side"]) if pos.get("side") is not None else None)
        key = position_storage_key(sym, side)
        watches[key] = {
            "symbol": sym,
            "side": side,
            "enabled": bool(pos.get("ema_1m_cross_watch")),
            "since": pos.get("ema_1m_cross_watch_since"),
            "triggered_at": pos.get("ema_1m_cross_triggered_at"),
        }
    return watches


def _extract_client_ip_from_parts(peer_ip: str, headers: Any) -> str:
    ip = peer_ip.strip() if peer_ip else "127.0.0.1"
    if ip in _TRUSTED_PROXY_IPS:
        real_ip = (_get_header(headers, "X-Real-IP") or "").strip()
        if real_ip:
            return real_ip[:64]
        forwarded_for = _get_header(headers, "X-Forwarded-For") or ""
        if forwarded_for:
            parts = [part.strip() for part in forwarded_for.split(",") if part.strip()]
            if parts:
                return parts[-1][:64]
    return ip[:64]


def _extract_client_ip(handler: Any) -> str:
    client_addr = getattr(handler, "client_address", None)
    peer_ip = (
        str(client_addr[0]).strip()
        if isinstance(client_addr, tuple) and client_addr and client_addr[0]
        else "127.0.0.1"
    )
    return _extract_client_ip_from_parts(peer_ip, getattr(handler, "headers", None))


def _content_type_for(asset: Path) -> str:
    ctype, _ = mimetypes.guess_type(str(asset))
    ctype = ctype or "application/octet-stream"
    if ctype.startswith("text/") or ctype in _TEXT_CONTENT_TYPES:
        return f"{ctype}; charset=utf-8"
    return ctype


def _matches_etag(if_none_match: Optional[str], etag: str) -> bool:
    if not if_none_match:
        return False
    for raw_tag in if_none_match.split(","):
        tag = raw_tag.strip()
        if tag == "*" or tag == etag or (tag.startswith("W/") and tag[2:] == etag):
            return True
    return False


def _stat_stamp(target: Path) -> Optional[tuple[int, int]]:
    try:
        st = target.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return st.st_mtime_ns, st.st_size


class _ReadonlyDBPool:
    """Thread-local persistent read-only SQLite connection with PRAGMA data_version tracking."""

    def __init__(self, database: Path, *, version_ttl_sec: float = 0.0) -> None:
        self.database = Path(database)
        self.version_ttl_sec = float(version_ttl_sec)
        self._local = threading.local()
        self._write_gen = 0
        self._write_lock = threading.Lock()
        self._all_conns: list[sqlite3.Connection] = []
        conns_ref = self._all_conns

        def _cleanup_conns(conns: list[sqlite3.Connection]) -> None:
            for c in list(conns):
                try:
                    c.close()
                except sqlite3.Error:
                    pass
            conns.clear()

        weakref.finalize(self, _cleanup_conns, conns_ref)

    def bump_local_write(self) -> None:
        with self._write_lock:
            self._write_gen += 1

    def close_all(self) -> None:
        with self._write_lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for c in conns:
            try:
                c.close()
            except sqlite3.Error:
                pass

    def _close_thread_conn(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self._local.conn = None
            self._local.inode = None
            self._local.last_ver = None
            self._local.last_check = 0.0

    def get_conn_and_version(
        self,
        *,
        force_check: bool = False,
    ) -> tuple[Optional[sqlite3.Connection], Optional[tuple[int, int, int, int]]]:
        now = time.monotonic() if (self.version_ttl_sec > 0.0 and not force_check) else 0.0
        write_gen = self._write_gen
        conn: Optional[sqlite3.Connection] = getattr(self._local, "conn", None)
        last_ver = getattr(self._local, "last_ver", None)
        if (
            self.version_ttl_sec > 0.0
            and not force_check
            and conn is not None
            and last_ver is not None
            and last_ver[3] == write_gen
            and (now - getattr(self._local, "last_check", 0.0)) < self.version_ttl_sec
        ):
            return conn, last_ver

        try:
            st = self.database.stat()
        except OSError:
            self._close_thread_conn()
            return None, None

        cur_inode = (st.st_dev, st.st_ino)
        if conn is not None and getattr(self._local, "inode", None) != cur_inode:
            self._close_thread_conn()
            conn = None

        if conn is None:
            conn = open_sqlite_connection(self.database, readonly=True, timeout=5.0)
            conn.isolation_level = None
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA cache_size=-8192")
            conn.execute("PRAGMA mmap_size=67108864")
            self._local.conn = conn
            self._local.inode = cur_inode
            with self._write_lock:
                self._all_conns.append(conn)

        row = conn.execute("PRAGMA data_version").fetchone()
        data_ver = int(row[0]) if row is not None else 0
        ver_token = (cur_inode[0], cur_inode[1], data_ver, write_gen)
        self._local.last_ver = ver_token
        self._local.last_check = now if self.version_ttl_sec > 0.0 else 0.0
        return conn, ver_token


class _DashboardEngine:
    """Core routing, caching, rate limiting, and SQLite/Binance proxy engine."""

    def __init__(
        self,
        database: Path,
        *,
        rate_limit_max: int = _BINANCE_RATE_LIMIT_MAX_REQUESTS,
        rate_limit_window_sec: float = _BINANCE_RATE_LIMIT_WINDOW_SEC,
        singleflight_timeout_sec: Optional[float] = None,
        db_version_ttl_sec: float = 0.0,
        static_stat_ttl_sec: float = 0.0,
        direct_db_calls: bool = False,
    ) -> None:
        self.database = Path(database)
        self.web_root = WEB_DIR.resolve()
        self.rate_limit_max = rate_limit_max
        self.rate_limit_window_sec = rate_limit_window_sec
        self.singleflight_timeout_sec = singleflight_timeout_sec
        self.static_stat_ttl_sec = float(static_stat_ttl_sec)
        self.direct_db_calls = bool(direct_db_calls)

        self.db_pool = _ReadonlyDBPool(self.database, version_ttl_sec=db_version_ttl_sec)

        self.proxy_cache: OrderedDict[str, tuple[float, bytes, Optional[bytes], Optional[bytes], Optional[bytes]]] = OrderedDict()
        self.proxy_inflight: dict[str, _ProxyFlight] = {}
        self.proxy_lock = threading.Lock()
        self.cand_symbols_state: dict[str, Any] = {"version": None, "symbols": frozenset()}
        self.filtered_proxy_cache: dict[str, tuple[str, bytes, bytes, Optional[bytes], bytes, Optional[bytes]]] = {}

        # static_cache: asset -> (_BakedEntry, stamp, last_checked_mono)
        self.static_cache: OrderedDict[Path, tuple[_BakedEntry, tuple[int, int], float]] = OrderedDict()
        # html_cache: html_path -> (html_stamp, deps, _BakedEntry, last_checked_mono)
        self.html_cache: dict[
            Path, tuple[tuple[int, int], tuple[tuple[Path, tuple[int, int]], ...], _BakedEntry, float]
        ] = {}
        self.static_lock = threading.Lock()

        # Endpoint caches guarded by cache_lock
        self.cache_lock = threading.Lock()
        self.config_cache: Optional[tuple[Any, bytes, bytes, float]] = None
        self.cand_ver_cache: Optional[tuple[Any, Optional[str], bytes, bytes]] = None
        self.candidates_cache: Optional[tuple[Any, Optional[tuple[str, str]], _BakedEntry]] = None
        self.account_cache: Optional[tuple[Any, Optional[str], _BakedEntry]] = None
        self.active_pos_cache: Optional[tuple[Any, Optional[str], _BakedEntry]] = None
        self.resonance_cache: Optional[tuple[Any, Optional[str], _BakedEntry]] = None
        self.watch_cache: Optional[tuple[Any, bytes, bytes]] = None
        self.drawings_cache: Optional[tuple[Any, _BakedEntry, float]] = None
        self.signals_cache: OrderedDict[tuple[str, int, int, int], tuple[Any, _BakedEntry]] = OrderedDict()
        self.reviews_cache: OrderedDict[int, tuple[Any, _BakedEntry]] = OrderedDict()

        self.rate_limit_lock = threading.Lock()
        self.rate_limit_buckets: OrderedDict[str, deque[float]] = OrderedDict()

        self._warmer_stop = threading.Event()
        self._warmer_thread: Optional[threading.Thread] = None

    def close(self) -> None:
        self.stop_binance_warmer()
        self.db_pool.close_all()

    # ------------------------------------------------------------------
    # Static & HTML version injection cache
    # ------------------------------------------------------------------

    def _load_static_entry(self, asset: Path) -> Optional[tuple[_BakedEntry, tuple[int, int]]]:
        now = time.monotonic() if self.static_stat_ttl_sec > 0.0 else 0.0
        with self.static_lock:
            cached = self.static_cache.get(asset)
            if cached is not None and self.static_stat_ttl_sec > 0.0 and (now - cached[2]) < self.static_stat_ttl_sec:
                return cached[0], cached[1]

        if cached is not None:
            stamp = _stat_stamp(asset)
            if stamp is None:
                return None
            if cached[1] == stamp:
                with self.static_lock:
                    if asset in self.static_cache:
                        self.static_cache[asset] = (cached[0], stamp, now)
                        self.static_cache.move_to_end(asset)
                return cached[0], stamp

        try:
            with open(asset, "rb") as f:
                st = os.fstat(f.fileno())
                if not stat.S_ISREG(st.st_mode):
                    return None
                body = f.read()
        except (FileNotFoundError, IsADirectoryError):
            return None
        fresh_stamp = (st.st_mtime_ns, st.st_size)
        content_type = _content_type_for(asset)
        baked = _bake_entry(body, content_type, "no-cache")
        with self.static_lock:
            self.static_cache[asset] = (baked, fresh_stamp, now)
            self.static_cache.move_to_end(asset)
            while len(self.static_cache) > _STATIC_CACHE_MAX_ENTRIES:
                self.static_cache.popitem(last=False)
        return baked, fresh_stamp

    def _load_html_entry(self, html_path: Path) -> Optional[_BakedEntry]:
        now = time.monotonic() if self.static_stat_ttl_sec > 0.0 else 0.0
        with self.static_lock:
            cached_html = self.html_cache.get(html_path)
            if (
                cached_html is not None
                and self.static_stat_ttl_sec > 0.0
                and (now - cached_html[3]) < self.static_stat_ttl_sec
            ):
                return cached_html[2]

        raw_res = self._load_static_entry(html_path)
        if raw_res is None:
            return None
        raw_baked, html_stamp = raw_res
        if cached_html is not None:
            c_stamp, deps, c_baked, _ = cached_html
            if c_stamp == html_stamp and all(_stat_stamp(dep_p) == dep_s for dep_p, dep_s in deps):
                with self.static_lock:
                    self.html_cache[html_path] = (c_stamp, deps, c_baked, now)
                return c_baked

        dep_stamps: dict[Path, tuple[int, int]] = {}
        html_text = raw_baked.body.decode("utf-8")

        def _replace_asset(match: re.Match[str]) -> str:
            query = match.group("query") or ""
            if query and "v" in parse_qs(query[1:], keep_blank_values=True):
                return match.group(0)
            rel_name = match.group("path")[len("static/") :]
            if not rel_name or rel_name.startswith("/"):
                return match.group(0)
            asset_path = (self.web_root / rel_name).resolve()
            if not asset_path.is_relative_to(self.web_root):
                return match.group(0)
            asset_res = self._load_static_entry(asset_path)
            if asset_res is None:
                return match.group(0)
            asset_baked, asset_stamp = asset_res
            dep_stamps[asset_path] = asset_stamp
            short_hash = asset_baked.etag.strip('"')[:10]
            new_query = f"{query}&v={short_hash}" if query else f"?v={short_hash}"
            frag = match.group("frag") or ""
            return f'{match.group("prefix")}{match.group("quote")}{match.group("path")}{new_query}{frag}{match.group("quote")}'

        rewritten = _HTML_STATIC_ASSET_RE.sub(_replace_asset, html_text).encode("utf-8")
        baked = _bake_entry(rewritten, raw_baked.content_type, "no-cache")
        with self.static_lock:
            self.html_cache[html_path] = (html_stamp, tuple(dep_stamps.items()), baked, now)
        return baked

    # ------------------------------------------------------------------
    # Rate limiting
    # ------------------------------------------------------------------

    def consume_binance_rate_limit(self, client_ip: str) -> Optional[int]:
        if self.rate_limit_max <= 0 or self.rate_limit_window_sec <= 0:
            return None
        now = time.monotonic()
        cutoff = now - self.rate_limit_window_sec
        with self.rate_limit_lock:
            bucket = self.rate_limit_buckets.get(client_ip)
            if bucket is None:
                bucket = deque()
                self.rate_limit_buckets[client_ip] = bucket
            else:
                self.rate_limit_buckets.move_to_end(client_ip)
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.rate_limit_max:
                return max(1, math.ceil(bucket[0] + self.rate_limit_window_sec - now))
            bucket.append(now)
            while len(self.rate_limit_buckets) > _RATE_LIMIT_MAX_CLIENTS:
                self.rate_limit_buckets.popitem(last=False)
        return None

    # ------------------------------------------------------------------
    # Proxy helpers + background warmer
    # ------------------------------------------------------------------

    @staticmethod
    def _build_proxy_wires(body: bytes, gz_body: Optional[bytes]) -> tuple[bytes, Optional[bytes]]:
        vary = b"Vary: Accept-Encoding\r\n" if gz_body is not None else b""
        raw_wire = (
            b"HTTP/1.1 200 OK\r\n"
            b"Content-Type: application/json; charset=utf-8\r\n"
            b"Cache-Control: no-store\r\n"
            b"Content-Length: " + str(len(body)).encode("ascii") + b"\r\n"
            + _SECURITY_HEADERS_WIRE
            + vary
            + b"\r\n"
            + body
        )
        if gz_body is not None:
            gz_wire: Optional[bytes] = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json; charset=utf-8\r\n"
                b"Cache-Control: no-store\r\n"
                b"Content-Length: " + str(len(gz_body)).encode("ascii") + b"\r\n"
                + _SECURITY_HEADERS_WIRE
                + b"Content-Encoding: gzip\r\n"
                b"Vary: Accept-Encoding\r\n"
                b"\r\n"
                + gz_body
            )
        else:
            gz_wire = None
        return raw_wire, gz_wire

    def _make_proxy_response(
        self,
        status: int,
        body: bytes,
        gz_body: Optional[bytes],
        raw_wire: Optional[bytes],
        gz_wire: Optional[bytes],
        headers: Any,
        *,
        send_body: bool,
    ) -> _ResponseSpec:
        if status == 200 and gz_body is not None:
            if _accepts_gzip(headers):
                return _ResponseSpec(
                    200,
                    gz_body,
                    "application/json; charset=utf-8",
                    cache_control="no-store",
                    extra_headers=(("Content-Encoding", "gzip"), ("Vary", "Accept-Encoding")),
                    send_body=send_body,
                    wire=gz_wire if send_body else None,
                )
            return _ResponseSpec(
                200,
                body,
                "application/json; charset=utf-8",
                cache_control="no-store",
                extra_headers=(("Vary", "Accept-Encoding"),),
                send_body=send_body,
                wire=raw_wire if send_body else None,
            )
        return _ResponseSpec(
            status,
            body,
            "application/json; charset=utf-8",
            cache_control="no-store",
            send_body=send_body,
            wire=(raw_wire if (status == 200 and send_body) else None),
        )

    def _get_candidate_version_for_proxy(self) -> Optional[str]:
        if self.direct_db_calls:
            return db_store.load_candidate_version(self.database)
        conn, ver_token = self.db_pool.get_conn_and_version()
        if conn is None:
            return None
        with self.cache_lock:
            cached = self.cand_ver_cache
            if cached is not None and cached[0] == ver_token:
                return cached[1]
        return db_store.load_candidate_version(self.database, conn=conn)

    def _filter_to_candidates(
        self,
        cache_key: str,
        body: bytes,
        gz_body: Optional[bytes],
        raw_wire: Optional[bytes],
        gz_wire: Optional[bytes],
    ) -> tuple[bytes, Optional[bytes], Optional[bytes], Optional[bytes]]:
        cand_ver = self._get_candidate_version_for_proxy()
        if cand_ver is None:
            return body, gz_body, raw_wire, gz_wire
        with self.proxy_lock:
            cached_filtered = self.filtered_proxy_cache.get(cache_key)
            if (
                cached_filtered is not None
                and cached_filtered[0] == cand_ver
                and cached_filtered[1] is body
            ):
                return cached_filtered[2], cached_filtered[3], cached_filtered[4], cached_filtered[5]
            if self.cand_symbols_state["version"] == cand_ver:
                symbols = self.cand_symbols_state["symbols"]
            else:
                symbols = None
        if symbols is None:
            if self.direct_db_calls:
                cand_row = db_store.load_candidates(self.database)
            else:
                conn, _ = self.db_pool.get_conn_and_version()
                cand_row = db_store.load_candidates(self.database, conn=conn) if conn is not None else None
            if cand_row is None:
                return body, gz_body, raw_wire, gz_wire
            cand_ver, cand_json = cand_row
            cand_items = json.loads(cand_json)
            if not isinstance(cand_items, list):
                raise ValueError(f"Expected list in candidate_snapshot, got {type(cand_items).__name__}")
            symbols = frozenset(
                str(item["symbol"])
                for item in cand_items
                if isinstance(item, dict) and item.get("symbol")
            )
        items = json.loads(body.decode("utf-8"))
        if not isinstance(items, list):
            return body, gz_body, raw_wire, gz_wire
        filtered_items = [
            item for item in items if isinstance(item, dict) and item.get("symbol") in symbols
        ]
        f_body = json.dumps(filtered_items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        f_gz = _maybe_gzip(f_body)
        f_raw_wire, f_gz_wire = self._build_proxy_wires(f_body, f_gz)
        with self.proxy_lock:
            self.cand_symbols_state["version"] = cand_ver
            self.cand_symbols_state["symbols"] = symbols
            self.filtered_proxy_cache[cache_key] = (cand_ver, body, f_body, f_gz, f_raw_wire, f_gz_wire)
        return f_body, f_gz, f_raw_wire, f_gz_wire

    def try_binance_proxy_cache_hit(
        self,
        cache_key: str,
        headers: Any,
        *,
        filter_candidates: bool = False,
        send_body: bool = True,
    ) -> Optional[_ResponseSpec]:
        """Non-blocking RAM cache check used by epoll fast path before falling back to worker pool."""
        now = time.monotonic()
        with self.proxy_lock:
            cached = self.proxy_cache.get(cache_key)
            if cached is None or now >= cached[0]:
                return None
            self.proxy_cache.move_to_end(cache_key)
            _, body, gz_body, raw_wire, gz_wire = cached
        if filter_candidates:
            try:
                body, gz_body, raw_wire, gz_wire = self._filter_to_candidates(
                    cache_key, body, gz_body, raw_wire, gz_wire
                )
            except sqlite3.Error:
                return None
        return self._make_proxy_response(200, body, gz_body, raw_wire, gz_wire, headers, send_body=send_body)

    def handle_binance_proxy(
        self,
        cache_key: Optional[str],
        url: str,
        headers: Any,
        log_error: Callable[..., Any],
        *,
        ttl_sec: float = _BINANCE_PROXY_TTL_SEC,
        filter_candidates: bool = False,
        send_body: bool = True,
    ) -> _ResponseSpec:
        cached_hit: Optional[tuple[bytes, Optional[bytes], Optional[bytes], Optional[bytes]]] = None
        flight: Optional[_ProxyFlight] = None
        is_leader = True
        if cache_key is not None:
            now = time.monotonic()
            with self.proxy_lock:
                cached = self.proxy_cache.get(cache_key)
                if cached is not None:
                    expires_at, c_body, c_gz, c_rw, c_gw = cached
                    if now < expires_at:
                        self.proxy_cache.move_to_end(cache_key)
                        cached_hit = (c_body, c_gz, c_rw, c_gw)
                    else:
                        del self.proxy_cache[cache_key]
                if cached_hit is None:
                    existing = self.proxy_inflight.get(cache_key)
                    if existing is None:
                        flight = _ProxyFlight()
                        self.proxy_inflight[cache_key] = flight
                        is_leader = True
                    else:
                        flight = existing
                        is_leader = False

        status = 200
        body = b""
        gz_body: Optional[bytes] = None
        raw_wire: Optional[bytes] = None
        gz_wire: Optional[bytes] = None

        if cached_hit is not None:
            body, gz_body, raw_wire, gz_wire = cached_hit
        elif not is_leader:
            assert flight is not None
            wait_timeout = (
                self.singleflight_timeout_sec
                if self.singleflight_timeout_sec is not None
                else _BINANCE_SINGLEFLIGHT_WAIT_TIMEOUT_SEC
            )
            if not flight.event.wait(timeout=wait_timeout):
                log_error("Binance proxy singleflight timeout for %s after %.2fs", url, wait_timeout)
                return self._json_error(504, "Gateway timeout waiting for upstream response", send_body=send_body)
            if flight.err_exc is not None:
                raise flight.err_exc
            status, body, gz_body = flight.status, flight.body, flight.gz_body
        else:
            try:
                try:
                    body = http_client.request_bytes(
                        url,
                        timeout=_BINANCE_PROXY_TIMEOUT_SEC,
                        max_retries=1,
                    )
                except http_client.HttpError as exc:
                    if exc.status_code is not None and 400 <= exc.status_code < 500:
                        err_body = b""
                        if exc.body:
                            try:
                                json.loads(exc.body)
                                err_body = exc.body.encode("utf-8")
                            except ValueError:
                                err_body = b""
                        if not err_body:
                            err_body = json.dumps(
                                {"error": exc.body or f"Upstream HTTP {exc.status_code}"},
                                ensure_ascii=False,
                            ).encode("utf-8")
                        status = exc.status_code
                        body = err_body
                    else:
                        log_error("Binance proxy error for %s: %s", url, exc)
                        status = 502
                        body = json.dumps({"error": "Binance upstream error"}, ensure_ascii=False).encode("utf-8")
                except (http.client.HTTPException, TimeoutError, OSError) as exc:
                    log_error("Binance proxy error for %s: %s", url, exc)
                    status = 502
                    body = json.dumps({"error": "Binance upstream error"}, ensure_ascii=False).encode("utf-8")
                else:
                    gz_body = _maybe_gzip(body)
                    raw_wire, gz_wire = self._build_proxy_wires(body, gz_body)
                    if cache_key is not None:
                        store_now = time.monotonic()
                        with self.proxy_lock:
                            expired_keys = [k for k, v in self.proxy_cache.items() if store_now >= v[0]]
                            for k in expired_keys:
                                del self.proxy_cache[k]
                            self.proxy_cache[cache_key] = (store_now + ttl_sec, body, gz_body, raw_wire, gz_wire)
                            self.proxy_cache.move_to_end(cache_key)
                            while len(self.proxy_cache) > _BINANCE_PROXY_CACHE_MAX_ENTRIES:
                                self.proxy_cache.popitem(last=False)
                if flight is not None:
                    flight.status = status
                    flight.body = body
                    flight.gz_body = gz_body
            except BaseException as exc:
                if flight is not None:
                    flight.err_exc = exc
                raise
            finally:
                if flight is not None and cache_key is not None:
                    with self.proxy_lock:
                        if self.proxy_inflight.get(cache_key) is flight:
                            del self.proxy_inflight[cache_key]
                    flight.event.set()

        if filter_candidates and cache_key is not None and status == 200:
            try:
                body, gz_body, raw_wire, gz_wire = self._filter_to_candidates(
                    cache_key, body, gz_body, raw_wire, gz_wire
                )
            except sqlite3.Error as exc:
                log_error("SQLite error filtering Binance proxy %s: %s", cache_key, exc)
                return self._json_error(500, "Database error", send_body=send_body)
        return self._make_proxy_response(status, body, gz_body, raw_wire, gz_wire, headers, send_body=send_body)

    def _warm_binance_once(self) -> None:
        """Warm ticker24hr and premiumIndex caches using lightweight per-symbol requests when watchlist is small."""
        conn, _ = self.db_pool.get_conn_and_version(force_check=True)
        if conn is None:
            return
        cand_row = db_store.load_candidates(self.database, conn=conn)
        if cand_row is None:
            return
        cand_ver, cand_json = cand_row
        cand_items = json.loads(cand_json)
        if not isinstance(cand_items, list) or not cand_items:
            return
        symbols = [
            str(item["symbol"])
            for item in cand_items
            if isinstance(item, dict) and item.get("symbol")
        ]
        if not symbols or len(symbols) > _PER_SYMBOL_WARMER_MAX_SYMBOLS:
            return

        sym_set = frozenset(symbols)
        endpoints = (
            ("ticker24hr", f"{_BINANCE_FAPI_BASE}/fapi/v1/ticker/24hr?symbol="),
            ("premiumIndex", f"{_BINANCE_FAPI_BASE}/fapi/v1/premiumIndex?symbol="),
        )
        with ThreadPoolExecutor(max_workers=min(8, len(symbols) * 2)) as pool:
            futs: dict[tuple[str, str], Any] = {}
            for key, prefix in endpoints:
                for sym in symbols:
                    futs[(key, sym)] = pool.submit(
                        http_client.request_bytes,
                        f"{prefix}{quote(sym, safe='')}",
                        timeout=6.0,
                        max_retries=1,
                    )
            for key, _ in endpoints:
                chunks: list[bytes] = []
                ok = True
                for sym in symbols:
                    try:
                        chunks.append(futs[(key, sym)].result())
                    except (http_client.HttpError, http.client.HTTPException, OSError, TimeoutError):
                        ok = False
                        break
                if not ok or not chunks:
                    continue
                combined = b"[" + b",".join(chunks) + b"]"
                gz = _maybe_gzip(combined)
                rw, gw = self._build_proxy_wires(combined, gz)
                exp = time.monotonic() + _BG_WARMER_TTL_SEC
                with self.proxy_lock:
                    self.proxy_cache[key] = (exp, combined, gz, rw, gw)
                    self.proxy_cache.move_to_end(key)
                    self.cand_symbols_state["version"] = cand_ver
                    self.cand_symbols_state["symbols"] = sym_set
                    self.filtered_proxy_cache[key] = (cand_ver, combined, combined, gz, rw, gw)

    def start_binance_warmer(self) -> None:
        if self._warmer_thread is not None:
            return
        self._warmer_stop.clear()

        def _loop() -> None:
            while not self._warmer_stop.is_set():
                try:
                    self._warm_binance_once()
                except (sqlite3.Error, ValueError, OSError):
                    pass
                self._warmer_stop.wait(_BG_WARMER_INTERVAL_SEC)

        t = threading.Thread(target=_loop, name="binance-cache-warmer", daemon=True)
        self._warmer_thread = t
        t.start()

    def stop_binance_warmer(self) -> None:
        self._warmer_stop.set()
        t = self._warmer_thread
        self._warmer_thread = None
        if t is not None and t.is_alive():
            t.join(timeout=1.0)

    # ------------------------------------------------------------------
    # Response helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _json_error(
        status: int,
        message: str,
        *,
        extra_headers: Optional[tuple[tuple[str, str], ...]] = None,
        send_body: bool = True,
    ) -> _ResponseSpec:
        err_body = json.dumps({"error": message}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return _ResponseSpec(
            status,
            err_body,
            "application/json; charset=utf-8",
            cache_control="no-store",
            extra_headers=extra_headers,
            send_body=send_body,
        )

    # ------------------------------------------------------------------
    # Cached API endpoint builders
    # ------------------------------------------------------------------

    def _handle_api_config(self, *, send_body: bool) -> _ResponseSpec:
        now = time.monotonic() if self.static_stat_ttl_sec > 0.0 else 0.0
        with self.cache_lock:
            cached = self.config_cache
            if (
                cached is not None
                and self.static_stat_ttl_sec > 0.0
                and (now - cached[3]) < self.static_stat_ttl_sec
            ):
                return _ResponseSpec(
                    200,
                    cached[1],
                    "application/json; charset=utf-8",
                    cache_control="no-store",
                    send_body=send_body,
                    wire=cached[2] if send_body else None,
                )
        env_stamp = _stat_stamp(DEFAULT_ENV_PATH)
        env_vals = tuple(os.environ.get(k) for k in _CONFIG_ENV_KEYS)
        cache_key = (env_stamp, env_vals)
        with self.cache_lock:
            cached = self.config_cache
            if cached is not None and cached[0] == cache_key:
                body, wire = cached[1], cached[2]
                if self.static_stat_ttl_sec > 0.0:
                    self.config_cache = (cache_key, body, wire, now)
                return _ResponseSpec(
                    200,
                    body,
                    "application/json; charset=utf-8",
                    cache_control="no-store",
                    send_body=send_body,
                    wire=wire if send_body else None,
                )
        layout_id = get_env_setting("TRADINGVIEW_LAYOUT_ID", DEFAULT_TV_LAYOUT_ID)
        body = json.dumps(
            {
                "tradingview_layout_id": layout_id,
                "watchlist_symbols": get_watchlist_symbols(),
                "atr_config": get_atr_trailing_config(),
                "entry_interval": "15m",
                "risk_interval": "1h",
                "high_turnover_threshold": HIGH_TURNOVER_THRESHOLD,
                "chinese_tv_map": CHINESE_TV_MAP,
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        wire = _make_nostore_json_wire(body)
        with self.cache_lock:
            self.config_cache = (cache_key, body, wire, now)
        return _ResponseSpec(
            200,
            body,
            "application/json; charset=utf-8",
            cache_control="no-store",
            send_body=send_body,
            wire=wire if send_body else None,
        )

    def _handle_api_candidate_version(self, log_error: Callable[..., Any], *, send_body: bool) -> _ResponseSpec:
        try:
            conn, ver_token = self.db_pool.get_conn_and_version()
            if conn is None:
                return self._json_error(503, "Snapshot unavailable", send_body=send_body)
            with self.cache_lock:
                cached = self.cand_ver_cache
                if cached is not None and cached[0] == ver_token:
                    if cached[1] is None:
                        return self._json_error(503, "Snapshot unavailable", send_body=send_body)
                    return _ResponseSpec(
                        200,
                        cached[2],
                        "application/json; charset=utf-8",
                        cache_control="no-store",
                        send_body=send_body,
                        wire=cached[3] if send_body else None,
                    )
            updated_at = db_store.load_candidate_version(self.database, conn=conn)
        except sqlite3.Error as exc:
            log_error("SQLite error reading candidate_snapshot version: %s", exc)
            return self._json_error(500, "Database error", send_body=send_body)
        if updated_at is None:
            with self.cache_lock:
                self.cand_ver_cache = (ver_token, None, b"", b"")
            return self._json_error(503, "Snapshot unavailable", send_body=send_body)
        body = json.dumps({"updated_at": updated_at}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        wire = _make_nostore_json_wire(body)
        with self.cache_lock:
            self.cand_ver_cache = (ver_token, updated_at, body, wire)
        return _ResponseSpec(
            200,
            body,
            "application/json; charset=utf-8",
            cache_control="no-store",
            send_body=send_body,
            wire=wire if send_body else None,
        )

    def _handle_api_candidates(self, headers: Any, log_error: Callable[..., Any], *, send_body: bool) -> _ResponseSpec:
        try:
            conn, ver_token = self.db_pool.get_conn_and_version()
            if conn is None:
                return self._json_error(503, "Snapshot unavailable", send_body=send_body)
            with self.cache_lock:
                cached = self.candidates_cache
                if cached is not None and cached[0] == ver_token:
                    return cached[2].make_response(headers, send_body=send_body)
            row = db_store.load_candidates(self.database, conn=conn)
        except sqlite3.Error as exc:
            log_error("SQLite error reading candidate_snapshot: %s", exc)
            return self._json_error(500, "Database error", send_body=send_body)
        if row is None:
            return self._json_error(503, "Snapshot unavailable", send_body=send_body)
        with self.cache_lock:
            cached = self.candidates_cache
            if cached is not None and cached[1] == row:
                baked = cached[2]
            else:
                body = (
                    b'{"updated_at":'
                    + json.dumps(row[0], ensure_ascii=False).encode("utf-8")
                    + b',"candidates":'
                    + row[1].encode("utf-8")
                    + b"}"
                )
                baked = _bake_entry(body)
            self.candidates_cache = (ver_token, row, baked)
        return baked.make_response(headers, send_body=send_body)

    def _handle_api_account(self, headers: Any, log_error: Callable[..., Any], *, send_body: bool) -> _ResponseSpec:
        try:
            conn, ver_token = self.db_pool.get_conn_and_version()
            if conn is None:
                return self._json_error(503, "Snapshot unavailable", send_body=send_body)
            with self.cache_lock:
                cached = self.account_cache
                if cached is not None and cached[0] == ver_token:
                    return cached[2].make_response(headers, send_body=send_body)
            raw = db_store.load_raw_report(self.database, conn=conn)
        except sqlite3.Error as exc:
            log_error("SQLite error reading account_snapshot: %s", exc)
            return self._json_error(500, "Database error", send_body=send_body)
        if raw is None:
            return self._json_error(503, "Snapshot unavailable", send_body=send_body)
        with self.cache_lock:
            cached = self.account_cache
            if cached is not None and cached[1] == raw:
                baked = cached[2]
            else:
                baked = _bake_entry(raw.encode("utf-8"))
            self.account_cache = (ver_token, raw, baked)
        return baked.make_response(headers, send_body=send_body)

    def _handle_api_active_positions(
        self, headers: Any, log_error: Callable[..., Any], *, send_body: bool
    ) -> _ResponseSpec:
        """Lightweight ~1 KB endpoint returning only active_positions for the main cockpit."""
        try:
            conn, ver_token = self.db_pool.get_conn_and_version()
            if conn is None:
                return self._json_error(503, "Snapshot unavailable", send_body=send_body)
            with self.cache_lock:
                cached = self.active_pos_cache
                if cached is not None and cached[0] == ver_token:
                    return cached[2].make_response(headers, send_body=send_body)
            raw = db_store.load_raw_report(self.database, conn=conn)
        except sqlite3.Error as exc:
            log_error("SQLite error reading account_snapshot for active_positions: %s", exc)
            return self._json_error(500, "Database error", send_body=send_body)
        if raw is None:
            return self._json_error(503, "Snapshot unavailable", send_body=send_body)
        with self.cache_lock:
            cached = self.active_pos_cache
            if cached is not None and cached[1] == raw:
                baked = cached[2]
            else:
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise ValueError(f"Expected dict in account_snapshot, got {type(parsed).__name__}")
                slim = {
                    "generated_at": parsed.get("generated_at"),
                    "active_positions": parsed.get("active_positions") or [],
                }
                body = json.dumps(slim, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                baked = _bake_entry(body)
            self.active_pos_cache = (ver_token, raw, baked)
        return baked.make_response(headers, send_body=send_body)

    def _handle_api_resonance(self, headers: Any, log_error: Callable[..., Any], *, send_body: bool) -> _ResponseSpec:
        try:
            conn, ver_token = self.db_pool.get_conn_and_version()
            with self.cache_lock:
                cached = self.resonance_cache
                if cached is not None and cached[0] == ver_token:
                    return cached[2].make_response(headers, send_body=send_body)
            raw_str: Optional[str] = None
            if conn is not None:
                tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'resonance_state'"
                ).fetchone()
                if tbl is not None:
                    row = conn.execute("SELECT payload FROM resonance_state WHERE id = 1").fetchone()
                    if row is not None:
                        raw_str = str(row[0])
        except sqlite3.Error as exc:
            log_error("SQLite error reading resonance_state: %s", exc)
            return self._json_error(500, "Database error", send_body=send_body)
        with self.cache_lock:
            cached = self.resonance_cache
            if cached is not None and cached[1] == raw_str:
                baked = cached[2]
            else:
                res_state = (
                    db_store.parse_resonance_state(raw_str)
                    if raw_str is not None
                    else db_store.default_resonance_state()
                )
                raw_snaps = res_state.get("five_tf_snapshots")
                symbols_map = raw_snaps if isinstance(raw_snaps, dict) else {}
                payload = {
                    "updated_at": res_state.get("last_updated") or None,
                    "symbols": symbols_map,
                }
                body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                baked = _bake_entry(body)
            self.resonance_cache = (ver_token, raw_str, baked)
        return baked.make_response(headers, send_body=send_body)

    def _handle_api_position_watch(self, log_error: Callable[..., Any], *, send_body: bool) -> _ResponseSpec:
        try:
            conn, ver_token = self.db_pool.get_conn_and_version()
            with self.cache_lock:
                cached = self.watch_cache
                if cached is not None and cached[0] == ver_token:
                    return _ResponseSpec(
                        200,
                        cached[1],
                        "application/json; charset=utf-8",
                        cache_control="no-store",
                        send_body=send_body,
                        wire=cached[2] if send_body else None,
                    )
            positions = db_store.load_open_positions(self.database, conn=conn) if conn is not None else []
        except sqlite3.Error as exc:
            log_error("SQLite error reading open_positions: %s", exc)
            return self._json_error(500, "Database error", send_body=send_body)
        body = json.dumps(
            {"watches": _build_position_watch_map(positions)},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        wire = _make_nostore_json_wire(body)
        with self.cache_lock:
            self.watch_cache = (ver_token, body, wire)
        return _ResponseSpec(
            200,
            body,
            "application/json; charset=utf-8",
            cache_control="no-store",
            send_body=send_body,
            wire=wire if send_body else None,
        )

    def _handle_api_drawings(self, headers: Any, log_error: Callable[..., Any], *, send_body: bool) -> _ResponseSpec:
        now_mono = time.monotonic() if self.static_stat_ttl_sec > 0.0 else 0.0
        with self.cache_lock:
            cached = self.drawings_cache
            if (
                cached is not None
                and self.static_stat_ttl_sec > 0.0
                and (now_mono - cached[2]) < self.static_stat_ttl_sec
            ):
                return cached[1].make_response(headers, send_body=send_body)
        layout_id = get_env_setting("TRADINGVIEW_LAYOUT_ID", DEFAULT_TV_LAYOUT_ID)
        cache_path = self.database.parent / f"tradingview_drawings_{layout_id}.json"
        stamp = _stat_stamp(cache_path)
        time_bucket = int(time.time() // 60)
        cache_key = (cache_path, layout_id, stamp, time_bucket)
        with self.cache_lock:
            cached = self.drawings_cache
            if cached is not None and cached[0] == cache_key:
                if self.static_stat_ttl_sec > 0.0:
                    self.drawings_cache = (cache_key, cached[1], now_mono)
                return cached[1].make_response(headers, send_body=send_body)
        try:
            payload = _build_drawings_summary_payload(cache_path, layout_id)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            log_error("Failed reading TV drawings cache %s: %s", cache_path, exc)
            return self._json_error(500, "Failed reading drawings cache", send_body=send_body)
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        baked = _bake_entry(body)
        with self.cache_lock:
            self.drawings_cache = (cache_key, baked, now_mono)
        return baked.make_response(headers, send_body=send_body)

    def _handle_api_signals(
        self, query: str, headers: Any, log_error: Callable[..., Any], *, send_body: bool
    ) -> _ResponseSpec:
        qs = parse_qs(query, keep_blank_values=True)
        raw_symbols = qs.get("symbol") or [""]
        raw_hours = qs.get("hours") or ["168"]
        raw_limits = qs.get("limit") or ["600"]
        if len(raw_symbols) > 1 or len(raw_hours) > 1 or len(raw_limits) > 1:
            return self._json_error(400, "Invalid signals parameters", send_body=send_body)
        sym_filter = raw_symbols[0].strip().upper()
        if sym_filter and not _is_valid_symbol(sym_filter):
            return self._json_error(400, "Invalid symbol parameter", send_body=send_body)
        hours_str = raw_hours[0].strip()
        limit_str = raw_limits[0].strip()
        if not (hours_str.isascii() and hours_str.isdigit()) or not (limit_str.isascii() and limit_str.isdigit()):
            return self._json_error(400, "Invalid numeric parameters", send_body=send_body)
        hours_val = int(hours_str)
        limit_val = int(limit_str)
        if hours_val > 720 or not (1 <= limit_val <= 2000):
            return self._json_error(400, "Invalid signals range", send_body=send_body)

        now_sec = int(time.time())
        time_bucket = now_sec // 60 if hours_val > 0 else 0
        q_key = (sym_filter, hours_val, limit_val, time_bucket)
        try:
            conn, ver_token = self.db_pool.get_conn_and_version()
            with self.cache_lock:
                cached = self.signals_cache.get(q_key)
                if cached is not None and cached[0] == ver_token:
                    self.signals_cache.move_to_end(q_key)
                    return cached[1].make_response(headers, send_body=send_body)
            since_ts = now_sec - hours_val * 3600 if hours_val > 0 else None
            signals = (
                db_store.load_signal_events(
                    self.database,
                    symbol=sym_filter or None,
                    since_ts=since_ts,
                    limit=limit_val,
                    conn=conn,
                )
                if conn is not None
                else []
            )
        except sqlite3.Error as exc:
            log_error("SQLite error reading signal_events: %s", exc)
            return self._json_error(500, "Database error", send_body=send_body)
        updated_at = signals[-1]["triggered_at"] if signals else None
        payload = {"updated_at": updated_at, "signals": signals}
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        baked = _bake_entry(body)
        with self.cache_lock:
            self.signals_cache[q_key] = (ver_token, baked)
            self.signals_cache.move_to_end(q_key)
            while len(self.signals_cache) > _SIGNALS_CACHE_MAX_ENTRIES:
                self.signals_cache.popitem(last=False)
        return baked.make_response(headers, send_body=send_body)

    def _handle_api_reviews(
        self, query: str, headers: Any, log_error: Callable[..., Any], *, send_body: bool
    ) -> _ResponseSpec:
        qs = parse_qs(query, keep_blank_values=True)
        raw_limits = qs.get("limit") or ["60"]
        if len(raw_limits) > 1:
            return self._json_error(400, "Invalid reviews parameters", send_body=send_body)
        limit_str = raw_limits[0].strip()
        if not (limit_str.isascii() and limit_str.isdigit()):
            return self._json_error(400, "Invalid limit parameter", send_body=send_body)
        limit_val = int(limit_str)
        if not (1 <= limit_val <= 365):
            return self._json_error(400, "Invalid limit range", send_body=send_body)
        try:
            conn, ver_token = self.db_pool.get_conn_and_version()
            with self.cache_lock:
                cached = self.reviews_cache.get(limit_val)
                if cached is not None and cached[0] == ver_token:
                    self.reviews_cache.move_to_end(limit_val)
                    return cached[1].make_response(headers, send_body=send_body)
            reviews = (
                db_store.load_daily_reviews(self.database, limit=limit_val, conn=conn)
                if conn is not None
                else []
            )
        except sqlite3.Error as exc:
            log_error("SQLite error reading daily_reviews: %s", exc)
            return self._json_error(500, "Database error", send_body=send_body)
        scores_list = [int(r["total_score"]) for r in reviews]
        avg_score = round(sum(scores_list) / len(scores_list), 1) if scores_list else None
        latest = reviews[0] if reviews else None
        updated_at = max((str(r["updated_at"]) for r in reviews), default=None)
        score_trend = [
            {
                "review_date": r["review_date"],
                "total_score": r["total_score"],
                "grade": r["grade"],
                "net_pnl": (r.get("metrics") or {}).get("net_pnl") if isinstance(r.get("metrics"), dict) else None,
            }
            for r in reversed(reviews)
        ]
        payload = {
            "updated_at": updated_at,
            "stats": {
                "count": len(reviews),
                "avg_score": avg_score,
                "latest_score": latest["total_score"] if latest else None,
                "latest_grade": latest["grade"] if latest else None,
                "latest_date": latest["review_date"] if latest else None,
            },
            "score_trend": score_trend,
            "reviews": reviews,
        }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        baked = _bake_entry(body)
        with self.cache_lock:
            self.reviews_cache[limit_val] = (ver_token, baked)
            self.reviews_cache.move_to_end(limit_val)
            while len(self.reviews_cache) > _REVIEWS_CACHE_MAX_ENTRIES:
                self.reviews_cache.popitem(last=False)
        return baked.make_response(headers, send_body=send_body)

    # ------------------------------------------------------------------
    # Top-level GET/HEAD/POST dispatch
    # ------------------------------------------------------------------

    def parse_binance_route(self, path: str, query: str) -> tuple[Optional[tuple[str, str, float, bool]], Optional[_ResponseSpec]]:
        """Validate a /api/binance/* route, returning `(cache_key, url, ttl, filter_cands)` or an error response."""
        if path == "/api/binance/ticker24hr":
            return ("ticker24hr", f"{_BINANCE_FAPI_BASE}/fapi/v1/ticker/24hr", _BINANCE_PROXY_TTL_SEC, True), None
        if path == "/api/binance/premiumIndex":
            return ("premiumIndex", f"{_BINANCE_FAPI_BASE}/fapi/v1/premiumIndex", _BINANCE_PROXY_TTL_SEC, True), None
        if path == "/api/binance/klines":
            qs = parse_qs(query, keep_blank_values=True)
            raw_symbols = qs.get("symbol") or [""]
            raw_intervals = qs.get("interval") or [""]
            raw_limits = qs.get("limit") or ["168"]
            if len(raw_symbols) > 1 or len(raw_intervals) > 1 or len(raw_limits) > 1:
                return None, self._json_error(400, "Invalid klines parameters")
            symbol = raw_symbols[0].strip().upper()
            interval = raw_intervals[0].strip()
            raw_limit = raw_limits[0].strip()
            limit = int(raw_limit) if (raw_limit.isascii() and raw_limit.isdigit()) else -1
            if (
                not _is_valid_symbol(symbol)
                or interval not in _BINANCE_ALLOWED_INTERVALS
                or not (1 <= limit <= 500)
            ):
                return None, self._json_error(400, "Invalid klines parameters")
            upstream = (
                f"{_BINANCE_FAPI_BASE}/fapi/v1/klines"
                f"?symbol={quote(symbol, safe='')}&interval={interval}&limit={limit}"
            )
            return (f"klines:{symbol}:{interval}:{limit}", upstream, _BINANCE_KLINES_TTL_SEC, False), None
        return None, self._json_error(404, "Not found")

    def handle_get_or_head(
        self,
        raw_path: str,
        headers: Any,
        client_ip: str,
        log_error: Callable[..., Any],
        *,
        send_body: bool = True,
        allow_blocking_proxy: bool = True,
    ) -> Optional[_ResponseSpec]:
        """Dispatch GET/HEAD. Returns None only when `allow_blocking_proxy=False` and an upstream fetch is required."""
        parsed = urlsplit(raw_path)
        path = parsed.path

        if path.startswith("/static/"):
            rel_name = path[len("/static/"):]
            static_file = (self.web_root / rel_name).resolve()
            if not rel_name or rel_name.startswith("/") or not static_file.is_relative_to(self.web_root):
                return _ResponseSpec(404, b"Not Found", "text/plain; charset=utf-8", is_plain_error=True, send_body=send_body)
            qs = parse_qs(parsed.query, keep_blank_values=False)
            cache_control = _STATIC_IMMUTABLE_CACHE_CONTROL if qs.get("v") else "no-cache"
            res = self._load_static_entry(static_file)
            if res is None:
                return _ResponseSpec(404, b"Not Found", "text/plain; charset=utf-8", is_plain_error=True, send_body=send_body)
            return res[0].make_response(headers, send_body=send_body, cache_control_override=cache_control)

        if path in ("/", "/index.html"):
            baked = self._load_html_entry(self.web_root / "index.html")
            if baked is None:
                return _ResponseSpec(404, b"Not Found", "text/plain; charset=utf-8", is_plain_error=True, send_body=send_body)
            return baked.make_response(headers, send_body=send_body)

        if path in ("/account.html", "/playbook.html", "/review.html"):
            baked = self._load_html_entry(self.web_root / path.lstrip("/"))
            if baked is None:
                return _ResponseSpec(404, b"Not Found", "text/plain; charset=utf-8", is_plain_error=True, send_body=send_body)
            return baked.make_response(headers, send_body=send_body)

        if path == "/api/config":
            return self._handle_api_config(send_body=send_body)

        if path == "/api/account":
            return self._handle_api_account(headers, log_error, send_body=send_body)

        if path == "/api/active-positions":
            return self._handle_api_active_positions(headers, log_error, send_body=send_body)

        if path == "/api/candidate-version":
            return self._handle_api_candidate_version(log_error, send_body=send_body)

        if path == "/api/candidates":
            return self._handle_api_candidates(headers, log_error, send_body=send_body)

        if path == "/api/reviews":
            return self._handle_api_reviews(parsed.query, headers, log_error, send_body=send_body)

        if path == "/api/signals":
            return self._handle_api_signals(parsed.query, headers, log_error, send_body=send_body)

        if path == "/api/resonance":
            return self._handle_api_resonance(headers, log_error, send_body=send_body)

        if path == "/api/position-watch":
            return self._handle_api_position_watch(log_error, send_body=send_body)

        if path == "/api/drawings":
            return self._handle_api_drawings(headers, log_error, send_body=send_body)

        if path.startswith("/api/binance/"):
            retry_after = self.consume_binance_rate_limit(client_ip)
            if retry_after is not None:
                return self._json_error(
                    429,
                    "Rate limit exceeded. Too many requests.",
                    extra_headers=(("Retry-After", str(retry_after)),),
                    send_body=send_body,
                )
            route_info, err_resp = self.parse_binance_route(path, parsed.query)
            if err_resp is not None:
                if not send_body:
                    err_resp.send_body = False
                return err_resp
            assert route_info is not None
            cache_key, upstream_url, ttl_sec, filter_cands = route_info
            if not allow_blocking_proxy:
                hit = self.try_binance_proxy_cache_hit(
                    cache_key,
                    headers,
                    filter_candidates=filter_cands,
                    send_body=send_body,
                )
                return hit  # None signals caller to dispatch to worker pool
            return self.handle_binance_proxy(
                cache_key,
                upstream_url,
                headers,
                log_error,
                ttl_sec=ttl_sec,
                filter_candidates=filter_cands,
                send_body=send_body,
            )

        if path.startswith("/api/"):
            return self._json_error(404, "Not found", send_body=send_body)

        return _ResponseSpec(404, b"Not Found", "text/plain; charset=utf-8", is_plain_error=True, send_body=send_body)

    def handle_post(
        self,
        raw_path: str,
        headers: Any,
        raw_body: Optional[bytes],
        log_error: Callable[..., Any],
        *,
        read_body: Optional[Callable[[int], bytes]] = None,
    ) -> _ResponseSpec:
        path = urlsplit(raw_path).path
        if path != "/api/position-watch":
            if path.startswith("/api/"):
                return self._json_error(404, "Not found")
            return _ResponseSpec(404, b"Not Found", "text/plain; charset=utf-8", is_plain_error=True)

        raw_len = _get_header(headers, "Content-Length")
        if raw_len is None:
            return self._json_error(400, "Missing Content-Length")
        try:
            content_len = int(raw_len.strip())
        except ValueError:
            return self._json_error(400, "Invalid Content-Length")
        if content_len <= 0 or content_len > 4096:
            status = 413 if content_len > 4096 else 400
            return self._json_error(status, "Invalid request payload size")

        if raw_body is None:
            if read_body is None:
                return self._json_error(400, "Missing request body")
            raw_body = read_body(content_len)
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return self._json_error(400, "Invalid JSON payload")
        if not isinstance(payload, dict):
            return self._json_error(400, "JSON object expected")

        raw_sym = payload.get("symbol")
        raw_side = payload.get("side")
        enabled = payload.get("enabled")
        if not isinstance(raw_sym, str):
            return self._json_error(400, "Invalid symbol")
        sym = clean_symbol(raw_sym.strip().upper())
        if not _is_valid_symbol(sym):
            return self._json_error(400, "Invalid symbol")
        if not isinstance(raw_side, str) or raw_side.strip().upper() not in ("LONG", "SHORT"):
            return self._json_error(400, "side must be LONG or SHORT")
        side = normalize_position_side(raw_side.strip().upper())
        if not isinstance(enabled, bool):
            return self._json_error(400, "enabled must be boolean")

        try:
            with db_store.transaction(self.database) as conn:
                positions = db_store.load_open_positions(self.database, conn=conn)
                target: Optional[dict[str, object]] = None
                for pos in positions:
                    if pos.get("symbol") == sym and pos.get("side") == side:
                        target = pos
                        break
                if target is None:
                    return self._json_error(404, f"Open position not found: {sym} [{side}]")
                target["ema_1m_cross_watch"] = enabled
                if enabled:
                    target["ema_1m_cross_watch_since"] = int(time.time())
                    target.pop("ema_1m_cross_triggered_at", None)
                    target.pop("ema_1m_cross_triggered_bucket", None)
                else:
                    target.pop("ema_1m_cross_watch_since", None)
                db_store.save_open_positions(self.database, positions, conn=conn)
                watches = _build_position_watch_map(positions)
            self.db_pool.bump_local_write()
            with self.cache_lock:
                self.watch_cache = None
        except sqlite3.Error as exc:
            log_error("SQLite error updating open_positions watch: %s", exc)
            return self._json_error(500, "Database error")

        body = json.dumps(
            {"ok": True, "symbol": sym, "side": side, "enabled": enabled, "watches": watches},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        return _ResponseSpec(
            200,
            body,
            "application/json; charset=utf-8",
            cache_control="no-store",
        )


def create_handler(
    database: Path,
    *,
    rate_limit_max: int = _BINANCE_RATE_LIMIT_MAX_REQUESTS,
    rate_limit_window_sec: float = _BINANCE_RATE_LIMIT_WINDOW_SEC,
    singleflight_timeout_sec: Optional[float] = None,
):
    """Build an HTTP request handler serving static HUD shells, /static/* assets, and JSON APIs."""
    engine = _DashboardEngine(
        database,
        rate_limit_max=rate_limit_max,
        rate_limit_window_sec=rate_limit_window_sec,
        singleflight_timeout_sec=singleflight_timeout_sec,
        db_version_ttl_sec=0.0,
        static_stat_ttl_sec=0.0,
        direct_db_calls=True,
    )
    access_log_enabled = os.environ.get("API_ACCESS_LOG", "") == "1"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30
        _engine = engine

        def setup(self) -> None:
            if getattr(self, "connection", None) is not None:
                try:
                    self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass
            super().setup()

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            if access_log_enabled:
                super().log_message(format, *args)

        def _send_security_headers(self) -> None:
            if getattr(self, "_security_headers_sent", False):
                return
            self._security_headers_sent = True
            for key, value in _SECURITY_HEADERS:
                self.send_header(key, value)

        def end_headers(self) -> None:
            self._send_security_headers()
            self._security_headers_sent = False
            super().end_headers()

        def _emit_response(self, resp: _ResponseSpec) -> None:
            if resp.is_plain_error:
                self.send_error(resp.status)
                return
            self.send_response(resp.status)
            if resp.content_type:
                self.send_header("Content-Type", resp.content_type)
            if resp.cache_control:
                self.send_header("Cache-Control", resp.cache_control)
            if resp.status != 304:
                self.send_header("Content-Length", str(len(resp.body)))
            self._send_security_headers()
            for key, value in resp.extra_headers:
                self.send_header(key, value)
            self.end_headers()
            if resp.send_body and resp.status != 304 and resp.body:
                self.wfile.write(resp.body)

        def _handle_get(self, *, send_body: bool) -> None:
            self._security_headers_sent = False
            resp = engine.handle_get_or_head(
                self.path,
                self.headers,
                _extract_client_ip(self),
                self.log_error,
                send_body=send_body,
                allow_blocking_proxy=True,
            )
            assert resp is not None
            self._emit_response(resp)

        def do_GET(self) -> None:
            self._handle_get(send_body=True)

        def do_HEAD(self) -> None:
            self._handle_get(send_body=False)

        def do_POST(self) -> None:
            self._security_headers_sent = False
            resp = engine.handle_post(
                self.path,
                self.headers,
                None,
                self.log_error,
                read_body=self.rfile.read,
            )
            self._emit_response(resp)

    return Handler


class DashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self) -> None:
        try:
            self.socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        super().server_bind()


# ------------------------------------------------------------------------------
# Ultra-fast event-driven selectors (epoll/kqueue) HTTP/1.1 production server
# ------------------------------------------------------------------------------


class _ConnState:
    __slots__ = (
        "sock",
        "peer_ip",
        "in_buf",
        "out_buf",
        "out_off",
        "close_after_write",
        "write_armed",
        "in_flight",
        "last_active",
        "closed",
    )

    def __init__(self, sock: socket.socket, peer_ip: str, now: float) -> None:
        self.sock = sock
        self.peer_ip = peer_ip
        self.in_buf = bytearray()
        self.out_buf = b""
        self.out_off = 0
        self.close_after_write = False
        self.write_armed = False
        self.in_flight = False
        self.last_active = now
        self.closed = False


def _parse_http_headers(header_block: bytes) -> Optional[tuple[str, str, str, dict[str, str]]]:
    lines = header_block.split(b"\r\n")
    if not lines:
        return None
    req_parts = lines[0].split(b" ")
    if len(req_parts) != 3:
        return None
    try:
        method = req_parts[0].decode("ascii")
        target = req_parts[1].decode("latin-1")
        version = req_parts[2].decode("ascii")
    except UnicodeDecodeError:
        return None
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        colon = line.find(b":")
        if colon <= 0:
            continue
        k = line[:colon].strip().decode("latin-1").lower()
        v = line[colon + 1 :].strip().decode("latin-1")
        if k in headers:
            headers[k] = f"{headers[k]}, {v}"
        else:
            headers[k] = v
    return method, target, version, headers


class FastHTTPServer:
    """Single-threaded non-blocking epoll/kqueue HTTP/1.1 server with zero-copy baked wire frames."""

    _MAX_HEADER_BYTES = 16384
    _MAX_CONNS = 1024
    _IDLE_TIMEOUT_SEC = 30.0
    _METHOD_NOT_ALLOWED_WIRE = (
        b"HTTP/1.1 405 Method Not Allowed\r\n"
        b"Content-Type: application/json; charset=utf-8\r\n"
        b"Cache-Control: no-store\r\n"
        b"Content-Length: 30\r\n"
        + _SECURITY_HEADERS_WIRE
        + b"\r\n"
        b'{"error":"Method not allowed"}'
    )
    _BAD_REQUEST_WIRE = (
        b"HTTP/1.1 400 Bad Request\r\n"
        b"Content-Type: application/json; charset=utf-8\r\n"
        b"Cache-Control: no-store\r\n"
        b"Content-Length: 23\r\n"
        + _SECURITY_HEADERS_WIRE
        + b"Connection: close\r\n"
        b"\r\n"
        b'{"error":"Bad request"}'
    )

    def __init__(
        self,
        host: str,
        port: int,
        engine: _DashboardEngine,
        *,
        reuse_port: bool = False,
        pool_workers: int = 8,
    ) -> None:
        self.host = host
        self.port = port
        self.engine = engine
        self.reuse_port = reuse_port
        self.selector = selectors.DefaultSelector()
        self.pool = ThreadPoolExecutor(max_workers=pool_workers, thread_name_prefix="api-worker")
        self._running = True
        self._conns: dict[int, _ConnState] = {}
        self._completed: deque[tuple[_ConnState, bytes, bool]] = deque()
        self._completed_lock = threading.Lock()
        self._wake_r, self._wake_w = os.pipe()
        os.set_blocking(self._wake_r, False)
        os.set_blocking(self._wake_w, False)

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if reuse_port and hasattr(socket, "SO_REUSEPORT"):
            try:
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        srv.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        srv.bind((host, port))
        srv.listen(512)
        srv.setblocking(False)
        self.server_sock = srv
        self.selector.register(srv, selectors.EVENT_READ, data=None)
        self.selector.register(self._wake_r, selectors.EVENT_READ, data="wake")

    @staticmethod
    def _log_error(fmt: str, *args: Any) -> None:
        msg = fmt % args if args else fmt
        sys.stderr.write(f"[account_dashboard_api] ERROR: {msg}\n")

    def stop(self) -> None:
        self._running = False
        try:
            os.write(self._wake_w, b"x")
        except OSError:
            pass

    def _close_conn(self, st: _ConnState) -> None:
        if st.closed:
            return
        st.closed = True
        fd = st.sock.fileno()
        self._conns.pop(fd, None)
        try:
            self.selector.unregister(st.sock)
        except (KeyError, ValueError, OSError):
            pass
        try:
            st.sock.close()
        except OSError:
            pass

    def _enqueue_write(self, st: _ConnState, wire: bytes, close_after: bool) -> None:
        if st.closed:
            return
        st.out_buf = wire
        st.out_off = 0
        st.close_after_write = close_after
        self._flush_write(st)

    def _flush_write(self, st: _ConnState) -> None:
        buf = st.out_buf
        off = st.out_off
        total = len(buf)
        while off < total:
            try:
                sent = st.sock.send(buf[off:])
            except BlockingIOError:
                st.out_off = off
                if not st.write_armed:
                    st.write_armed = True
                    try:
                        self.selector.modify(st.sock, selectors.EVENT_READ | selectors.EVENT_WRITE, data=st)
                    except (KeyError, ValueError, OSError):
                        self._close_conn(st)
                return
            except OSError:
                self._close_conn(st)
                return
            if sent == 0:
                self._close_conn(st)
                return
            off += sent
        st.out_buf = b""
        st.out_off = 0
        if st.close_after_write:
            self._close_conn(st)
            return
        if st.write_armed:
            st.write_armed = False
            try:
                self.selector.modify(st.sock, selectors.EVENT_READ, data=st)
            except (KeyError, ValueError, OSError):
                self._close_conn(st)
                return
        if st.in_buf:
            self._try_process_input(st)

    def _dispatch_worker(self, st: _ConnState, fn: Callable[[], _ResponseSpec], close_after: bool) -> None:
        st.in_flight = True

        def _run() -> None:
            try:
                resp = fn()
                wire = resp.to_wire(close_conn=close_after)
            except Exception as exc:
                self._log_error("Unhandled worker exception: %s", exc)
                wire = self.engine._json_error(500, "Internal server error").to_wire(close_conn=True)
                final_close = True
            else:
                final_close = close_after
            with self._completed_lock:
                self._completed.append((st, wire, final_close))
            try:
                os.write(self._wake_w, b"1")
            except OSError:
                pass

        self.pool.submit(_run)

    def _try_process_input(self, st: _ConnState) -> None:
        if st.closed or st.in_flight or st.out_buf:
            return
        buf = st.in_buf
        sep = buf.find(b"\r\n\r\n")
        if sep < 0:
            if len(buf) > self._MAX_HEADER_BYTES:
                self._enqueue_write(st, self._BAD_REQUEST_WIRE, True)
            return

        parsed = _parse_http_headers(bytes(buf[:sep]))
        if parsed is None:
            self._enqueue_write(st, self._BAD_REQUEST_WIRE, True)
            return
        method, target, version, headers = parsed
        conn_hdr = headers.get("connection", "").lower()
        close_after = (version == "HTTP/1.0" and conn_hdr != "keep-alive") or ("close" in conn_hdr)

        body_start = sep + 4
        if method == "POST":
            raw_len = headers.get("content-length")
            if raw_len is None:
                del buf[:body_start]
                wire = self.engine._json_error(400, "Missing Content-Length").to_wire(close_conn=close_after)
                self._enqueue_write(st, wire, close_after)
                return
            try:
                clen = int(raw_len.strip())
            except ValueError:
                del buf[:body_start]
                wire = self.engine._json_error(400, "Invalid Content-Length").to_wire(close_conn=close_after)
                self._enqueue_write(st, wire, close_after)
                return
            if clen <= 0 or clen > 4096:
                status = 413 if clen > 4096 else 400
                wire = self.engine._json_error(status, "Invalid request payload size").to_wire(close_conn=True)
                self._enqueue_write(st, wire, True)
                return
            if len(buf) < body_start + clen:
                return
            req_body = bytes(buf[body_start : body_start + clen])
            del buf[: body_start + clen]
            self._dispatch_worker(
                st,
                lambda: self.engine.handle_post(target, headers, req_body, self._log_error),
                close_after,
            )
            return

        del buf[:body_start]
        if method not in ("GET", "HEAD"):
            self._enqueue_write(st, self._METHOD_NOT_ALLOWED_WIRE, close_after)
            return

        send_body = method == "GET"
        client_ip = _extract_client_ip_from_parts(st.peer_ip, headers)
        resp = self.engine.handle_get_or_head(
            target,
            headers,
            client_ip,
            self._log_error,
            send_body=send_body,
            allow_blocking_proxy=False,
        )
        if resp is None:
            # Cache-miss Binance proxy: offload upstream HTTP to worker pool without blocking epoll loop
            parsed_url = urlsplit(target)
            route_info, _ = self.engine.parse_binance_route(parsed_url.path, parsed_url.query)
            assert route_info is not None
            c_key, up_url, ttl_s, filt = route_info
            self._dispatch_worker(
                st,
                lambda: self.engine.handle_binance_proxy(
                    c_key,
                    up_url,
                    headers,
                    self._log_error,
                    ttl_sec=ttl_s,
                    filter_candidates=filt,
                    send_body=send_body,
                ),
                close_after,
            )
            return

        self._enqueue_write(st, resp.to_wire(close_conn=close_after), close_after)

    def _drain_completed(self) -> None:
        while True:
            try:
                if not os.read(self._wake_r, 4096):
                    break
            except BlockingIOError:
                break
            except OSError:
                break
        while True:
            with self._completed_lock:
                if not self._completed:
                    break
                st, wire, close_after = self._completed.popleft()
            if st.closed:
                continue
            st.in_flight = False
            self._enqueue_write(st, wire, close_after)

    def serve_forever(self) -> None:
        last_sweep = time.monotonic()
        try:
            while self._running:
                events = self.selector.select(timeout=1.0)
                now = time.monotonic()
                for key, mask in events:
                    data = key.data
                    if data is None:
                        # Accept pending client connections in a batch
                        while True:
                            try:
                                csock, caddr = self.server_sock.accept()
                            except BlockingIOError:
                                break
                            except OSError:
                                break
                            if len(self._conns) >= self._MAX_CONNS:
                                csock.close()
                                continue
                            csock.setblocking(False)
                            try:
                                csock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                            except OSError:
                                pass
                            peer_ip = str(caddr[0]) if caddr else "127.0.0.1"
                            st = _ConnState(csock, peer_ip, now)
                            self._conns[csock.fileno()] = st
                            self.selector.register(csock, selectors.EVENT_READ, data=st)
                    elif data == "wake":
                        self._drain_completed()
                    else:
                        st = data
                        if st.closed:
                            continue
                        st.last_active = now
                        if mask & selectors.EVENT_WRITE:
                            self._flush_write(st)
                            if st.closed:
                                continue
                        if mask & selectors.EVENT_READ:
                            try:
                                chunk = st.sock.recv(16384)
                            except BlockingIOError:
                                continue
                            except OSError as exc:
                                if exc.errno in (errno.ECONNRESET, errno.EPIPE, errno.ENOTCONN):
                                    self._close_conn(st)
                                    continue
                                self._close_conn(st)
                                continue
                            if not chunk:
                                self._close_conn(st)
                                continue
                            st.in_buf.extend(chunk)
                            self._try_process_input(st)

                if now - last_sweep >= 5.0:
                    last_sweep = now
                    cutoff = now - self._IDLE_TIMEOUT_SEC
                    stale = [
                        s for s in self._conns.values()
                        if not s.in_flight and not s.out_buf and s.last_active < cutoff
                    ]
                    for s in stale:
                        self._close_conn(s)
        finally:
            for st in list(self._conns.values()):
                self._close_conn(st)
            try:
                self.selector.unregister(self.server_sock)
            except (KeyError, ValueError, OSError):
                pass
            try:
                self.selector.unregister(self._wake_r)
            except (KeyError, ValueError, OSError):
                pass
            self.selector.close()
            self.server_sock.close()
            os.close(self._wake_r)
            os.close(self._wake_w)
            self.pool.shutdown(wait=False)


def _run_fast_worker(database: Path, host: str, port: int, *, reuse_port: bool) -> None:
    engine = _DashboardEngine(
        database,
        db_version_ttl_sec=0.2,
        static_stat_ttl_sec=1.0,
        direct_db_calls=False,
    )
    engine.start_binance_warmer()
    server = FastHTTPServer(host, port, engine, reuse_port=reuse_port)

    def _on_signal(_sig: int, _frame: Any) -> None:
        server.stop()

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)
    try:
        server.serve_forever()
    finally:
        engine.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18083)
    parser.add_argument("--host", type=str, default="127.0.0.1")
    parser.add_argument(
        "--workers",
        type=int,
        default=0,
        help="Number of epoll worker processes (0 = auto: min(cpu_count, 2) on Linux with SO_REUSEPORT)",
    )
    args = parser.parse_args()

    can_reuseport = (
        sys.platform.startswith("linux")
        and hasattr(socket, "SO_REUSEPORT")
        and hasattr(os, "fork")
    )
    if args.workers > 0:
        workers = args.workers if (args.workers == 1 or can_reuseport) else 1
    else:
        workers = min(os.cpu_count() or 1, 2) if can_reuseport else 1

    if workers <= 1:
        _run_fast_worker(args.database, args.host, args.port, reuse_port=False)
        return

    child_pids: list[int] = []
    for _ in range(workers):
        pid = os.fork()
        if pid == 0:
            _run_fast_worker(args.database, args.host, args.port, reuse_port=True)
            os._exit(0)
        child_pids.append(pid)

    stopping = False

    def _forward_stop(sig: int, _frame: Any) -> None:
        nonlocal stopping
        if stopping:
            return
        stopping = True
        for pid in child_pids:
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass

    signal.signal(signal.SIGINT, _forward_stop)
    signal.signal(signal.SIGTERM, _forward_stop)

    exit_code = 0
    for pid in child_pids:
        while True:
            try:
                _, status = os.waitpid(pid, 0)
                if os.WIFEXITED(status) and os.WEXITSTATUS(status) != 0:
                    exit_code = os.WEXITSTATUS(status)
                break
            except InterruptedError:
                continue
    if exit_code:
        sys.exit(exit_code)


if __name__ == "__main__":
    main()
