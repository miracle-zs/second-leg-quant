"""Store/serve static HUD shells and JSON APIs backed by SQLite (WAL) via db_store."""
import argparse
from collections import OrderedDict, deque
import gzip
import hashlib
import http.client
import json
import math
import mimetypes
import os
import re
import sqlite3
import stat
import sys
import threading
import time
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
    DEFAULT_TV_LAYOUT_ID,
    HIGH_TURNOVER_THRESHOLD,
    clean_symbol,
    get_atr_trailing_config,
    get_env_setting,
    get_watchlist_symbols,
    normalize_position_side,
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
_BINANCE_PROXY_TIMEOUT_SEC = 10.0
_BINANCE_SINGLEFLIGHT_WAIT_TIMEOUT_SEC = 25.0
_STATIC_IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"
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
_GZIP_MIN_BYTES = 1024
_GZIP_COMPRESS_LEVEL = 6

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


def _maybe_gzip(body: bytes) -> Optional[bytes]:
    if len(body) >= _GZIP_MIN_BYTES:
        return gzip.compress(body, compresslevel=_GZIP_COMPRESS_LEVEL)
    return None


def _etag_pair(body: bytes, gz_body: Optional[bytes]) -> tuple[str, Optional[str]]:
    digest = hashlib.sha256(body).hexdigest()[:16]
    etag = f'"{digest}"'
    gz_etag = f'"{digest}-gzip"' if gz_body is not None else None
    return etag, gz_etag


def _get_header(headers: Any, name: str) -> Optional[str]:
    if not headers:
        return None
    raw = headers.get(name)
    if raw is not None:
        return str(raw)
    target = name.lower()
    for key, val in headers.items():
        if str(key).lower() == target:
            return str(val)
    return None


def _accepts_gzip(headers: Any) -> bool:
    raw = _get_header(headers, "Accept-Encoding")
    if not raw:
        return False
    for part in str(raw).split(","):
        tokens = [tok.strip().lower() for tok in part.split(";")]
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


def _extract_client_ip(handler: Any) -> str:
    client_addr = getattr(handler, "client_address", None)
    peer_ip = (
        str(client_addr[0]).strip()
        if isinstance(client_addr, tuple) and client_addr and client_addr[0]
        else "127.0.0.1"
    )
    if peer_ip in _TRUSTED_PROXY_IPS:
        real_ip = (_get_header(getattr(handler, "headers", None), "X-Real-IP") or "").strip()
        if real_ip:
            return real_ip[:64]
        forwarded_for = _get_header(getattr(handler, "headers", None), "X-Forwarded-For") or ""
        if forwarded_for:
            parts = [part.strip() for part in forwarded_for.split(",") if part.strip()]
            if parts:
                return parts[-1][:64]
    return peer_ip[:64]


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


def create_handler(
    database: Path,
    *,
    rate_limit_max: int = _BINANCE_RATE_LIMIT_MAX_REQUESTS,
    rate_limit_window_sec: float = _BINANCE_RATE_LIMIT_WINDOW_SEC,
    singleflight_timeout_sec: Optional[float] = None,
):
    """Build an HTTP request handler serving static HUD shells, /static/* assets, and JSON APIs."""
    web_root = WEB_DIR.resolve()
    proxy_cache: OrderedDict[str, tuple[float, bytes, Optional[bytes]]] = OrderedDict()
    proxy_inflight: dict[str, _ProxyFlight] = {}
    proxy_lock = threading.Lock()
    cand_symbols_state: dict[str, Any] = {"version": None, "symbols": frozenset()}
    filtered_proxy_cache: dict[str, tuple[str, bytes, bytes, Optional[bytes]]] = {}
    static_cache: OrderedDict[
        Path, tuple[bytes, Optional[bytes], str, str, Optional[str], tuple[int, int]]
    ] = OrderedDict()
    html_cache: dict[
        Path,
        tuple[
            tuple[int, int],
            tuple[tuple[Path, tuple[int, int]], ...],
            bytes,
            Optional[bytes],
            str,
            Optional[str],
        ],
    ] = {}
    static_lock = threading.Lock()
    snapshot_cache: dict[str, tuple[Any, bytes, Optional[bytes], str, Optional[str]]] = {}
    snapshot_lock = threading.Lock()
    rate_limit_lock = threading.Lock()
    rate_limit_buckets: OrderedDict[str, deque[float]] = OrderedDict()

    def _stat_stamp(target: Path) -> Optional[tuple[int, int]]:
        try:
            st = target.stat()
        except OSError:
            return None
        if not stat.S_ISREG(st.st_mode):
            return None
        return st.st_mtime_ns, st.st_size

    def _load_static_entry(
        asset: Path,
    ) -> Optional[tuple[bytes, Optional[bytes], str, str, Optional[str], tuple[int, int]]]:
        with static_lock:
            cached = static_cache.get(asset)

        if cached is not None:
            stamp = _stat_stamp(asset)
            if stamp is None:
                return None
            if cached[5] == stamp:
                with static_lock:
                    if asset in static_cache:
                        static_cache.move_to_end(asset)
                return cached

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
        gz_body = _maybe_gzip(body)
        etag, gz_etag = _etag_pair(body, gz_body)
        entry = (body, gz_body, content_type, etag, gz_etag, fresh_stamp)
        with static_lock:
            static_cache[asset] = entry
            static_cache.move_to_end(asset)
            while len(static_cache) > _STATIC_CACHE_MAX_ENTRIES:
                static_cache.popitem(last=False)
        return entry

    def _load_html_entry(
        html_path: Path,
    ) -> Optional[tuple[bytes, Optional[bytes], str, str, Optional[str]]]:
        raw_entry = _load_static_entry(html_path)
        if raw_entry is None:
            return None
        html_stamp = raw_entry[5]
        with static_lock:
            cached_html = html_cache.get(html_path)
        if cached_html is not None:
            c_stamp, deps, c_body, c_gz, c_etag, c_gz_etag = cached_html
            if c_stamp == html_stamp and all(_stat_stamp(dep_p) == dep_s for dep_p, dep_s in deps):
                return c_body, c_gz, raw_entry[2], c_etag, c_gz_etag

        dep_stamps: dict[Path, tuple[int, int]] = {}
        html_text = raw_entry[0].decode("utf-8")

        def _replace_asset(match: re.Match[str]) -> str:
            query = match.group("query") or ""
            if query and "v" in parse_qs(query[1:], keep_blank_values=True):
                return match.group(0)
            rel_name = match.group("path")[len("static/") :]
            if not rel_name or rel_name.startswith("/"):
                return match.group(0)
            asset_path = (web_root / rel_name).resolve()
            if not asset_path.is_relative_to(web_root):
                return match.group(0)
            asset_entry = _load_static_entry(asset_path)
            if asset_entry is None:
                return match.group(0)
            dep_stamps[asset_path] = asset_entry[5]
            short_hash = asset_entry[3].strip('"')[:10]
            new_query = f"{query}&v={short_hash}" if query else f"?v={short_hash}"
            frag = match.group("frag") or ""
            return f'{match.group("prefix")}{match.group("quote")}{match.group("path")}{new_query}{frag}{match.group("quote")}'

        rewritten = _HTML_STATIC_ASSET_RE.sub(_replace_asset, html_text).encode("utf-8")
        gz_body = _maybe_gzip(rewritten)
        etag, gz_etag = _etag_pair(rewritten, gz_body)
        with static_lock:
            html_cache[html_path] = (
                html_stamp,
                tuple(dep_stamps.items()),
                rewritten,
                gz_body,
                etag,
                gz_etag,
            )
        return rewritten, gz_body, raw_entry[2], etag, gz_etag

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 30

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

        def _consume_binance_rate_limit(self) -> Optional[int]:
            if rate_limit_max <= 0 or rate_limit_window_sec <= 0:
                return None
            client_ip = _extract_client_ip(self)
            now = time.monotonic()
            cutoff = now - rate_limit_window_sec
            with rate_limit_lock:
                bucket = rate_limit_buckets.get(client_ip)
                if bucket is None:
                    bucket = deque()
                    rate_limit_buckets[client_ip] = bucket
                else:
                    rate_limit_buckets.move_to_end(client_ip)
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()
                if len(bucket) >= rate_limit_max:
                    return max(1, math.ceil(bucket[0] + rate_limit_window_sec - now))
                bucket.append(now)
                while len(rate_limit_buckets) > _RATE_LIMIT_MAX_CLIENTS:
                    rate_limit_buckets.popitem(last=False)
            return None

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            *,
            cache_control: str = "no-store",
            extra_headers: Optional[dict[str, str]] = None,
            send_body: bool = True,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Cache-Control", cache_control)
            self.send_header("Content-Length", str(len(body)))
            self._send_security_headers()
            if extra_headers:
                for key, value in extra_headers.items():
                    self.send_header(key, value)
            self.end_headers()
            if send_body:
                self.wfile.write(body)

        def _send_json_error(
            self,
            status: int,
            message: str,
            *,
            extra_headers: Optional[dict[str, str]] = None,
            send_body: bool = True,
        ) -> None:
            err_body = json.dumps({"error": message}, ensure_ascii=False).encode("utf-8")
            self._send_bytes(
                status,
                err_body,
                "application/json; charset=utf-8",
                cache_control="no-store",
                extra_headers=extra_headers,
                send_body=send_body,
            )

        def _send_cached_response(
            self,
            body: bytes,
            gz_body: Optional[bytes],
            content_type: str,
            etag: str,
            gz_etag: Optional[str],
            *,
            cache_control: str = "no-cache",
            send_body: bool = True,
        ) -> None:
            use_gzip = gz_body is not None and _accepts_gzip(self.headers)
            active_etag = gz_etag if (use_gzip and gz_etag is not None) else etag
            active_body = gz_body if use_gzip else body
            if _matches_etag(self.headers.get("If-None-Match"), active_etag):
                self.send_response(304)
                self.send_header("ETag", active_etag)
                self.send_header("Cache-Control", cache_control)
                if gz_body is not None:
                    self.send_header("Vary", "Accept-Encoding")
                self._send_security_headers()
                self.end_headers()
                return
            extra_headers = {"ETag": active_etag}
            if gz_body is not None:
                extra_headers["Vary"] = "Accept-Encoding"
            if use_gzip:
                extra_headers["Content-Encoding"] = "gzip"
            self._send_bytes(
                200,
                active_body,
                content_type,
                cache_control=cache_control,
                extra_headers=extra_headers,
                send_body=send_body,
            )

        def _serve_snapshot_json(
            self,
            cache_key: str,
            loader: Callable[[], Optional[_T]],
            build_body: Callable[[_T], bytes],
            err_context: str,
            *,
            send_body: bool = True,
        ) -> None:
            try:
                raw = loader()
            except sqlite3.Error as exc:
                self.log_error("SQLite error reading %s: %s", err_context, exc)
                self._send_json_error(500, "Database error", send_body=send_body)
                return
            if raw is None:
                self._send_json_error(503, "Snapshot unavailable", send_body=send_body)
                return
            with snapshot_lock:
                cached = snapshot_cache.get(cache_key)
                if cached is not None and cached[0] == raw:
                    _, body, gz_body, etag, gz_etag = cached
                else:
                    body = build_body(raw)
                    gz_body = _maybe_gzip(body)
                    etag, gz_etag = _etag_pair(body, gz_body)
                    snapshot_cache[cache_key] = (raw, body, gz_body, etag, gz_etag)
            self._send_cached_response(
                body, gz_body, "application/json; charset=utf-8", etag, gz_etag, send_body=send_body
            )

        def _send_static_file(
            self,
            asset: Path,
            *,
            cache_control: str = "no-cache",
            inject_static_versions: bool = False,
            send_body: bool = True,
        ) -> None:
            if inject_static_versions:
                html_entry = _load_html_entry(asset)
                if html_entry is None:
                    self.send_error(404)
                    return
                body, gz_body, content_type, etag, gz_etag = html_entry
            else:
                entry = _load_static_entry(asset)
                if entry is None:
                    self.send_error(404)
                    return
                body, gz_body, content_type, etag, gz_etag, _ = entry

            self._send_cached_response(
                body,
                gz_body,
                content_type,
                etag,
                gz_etag,
                cache_control=cache_control,
                send_body=send_body,
            )

        def _send_proxy_payload(
            self,
            status: int,
            body: bytes,
            gz_body: Optional[bytes],
            *,
            send_body: bool,
        ) -> None:
            if status == 200 and gz_body is not None:
                if _accepts_gzip(self.headers):
                    self._send_bytes(
                        200,
                        gz_body,
                        "application/json; charset=utf-8",
                        cache_control="no-store",
                        extra_headers={"Content-Encoding": "gzip", "Vary": "Accept-Encoding"},
                        send_body=send_body,
                    )
                    return
                self._send_bytes(
                    200,
                    body,
                    "application/json; charset=utf-8",
                    cache_control="no-store",
                    extra_headers={"Vary": "Accept-Encoding"},
                    send_body=send_body,
                )
                return
            self._send_bytes(
                status,
                body,
                "application/json; charset=utf-8",
                cache_control="no-store",
                send_body=send_body,
            )

        def _filter_to_candidates(
            self,
            cache_key: str,
            body: bytes,
            gz_body: Optional[bytes],
        ) -> tuple[bytes, Optional[bytes]]:
            cand_ver = db_store.load_candidate_version(database)
            if cand_ver is None:
                return body, gz_body
            with proxy_lock:
                cached_filtered = filtered_proxy_cache.get(cache_key)
                if (
                    cached_filtered is not None
                    and cached_filtered[0] == cand_ver
                    and cached_filtered[1] is body
                ):
                    return cached_filtered[2], cached_filtered[3]
                if cand_symbols_state["version"] == cand_ver:
                    symbols = cand_symbols_state["symbols"]
                else:
                    symbols = None
            if symbols is None:
                cand_row = db_store.load_candidates(database)
                if cand_row is None:
                    return body, gz_body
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
                return body, gz_body
            filtered_items = [
                item for item in items if isinstance(item, dict) and item.get("symbol") in symbols
            ]
            f_body = json.dumps(filtered_items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            f_gz = _maybe_gzip(f_body)
            with proxy_lock:
                cand_symbols_state["version"] = cand_ver
                cand_symbols_state["symbols"] = symbols
                filtered_proxy_cache[cache_key] = (cand_ver, body, f_body, f_gz)
            return f_body, f_gz

        def _send_binance_proxy(
            self,
            cache_key: Optional[str],
            url: str,
            *,
            ttl_sec: float = _BINANCE_PROXY_TTL_SEC,
            filter_candidates: bool = False,
            send_body: bool = True,
        ) -> None:
            cached_hit: Optional[tuple[bytes, Optional[bytes]]] = None
            flight: Optional[_ProxyFlight] = None
            is_leader = True
            if cache_key is not None:
                now = time.monotonic()
                with proxy_lock:
                    cached = proxy_cache.get(cache_key)
                    if cached is not None:
                        expires_at, cached_body, cached_gz = cached
                        if now < expires_at:
                            proxy_cache.move_to_end(cache_key)
                            cached_hit = (cached_body, cached_gz)
                        else:
                            del proxy_cache[cache_key]
                    if cached_hit is None:
                        existing = proxy_inflight.get(cache_key)
                        if existing is None:
                            flight = _ProxyFlight()
                            proxy_inflight[cache_key] = flight
                            is_leader = True
                        else:
                            flight = existing
                            is_leader = False

            status = 200
            body = b""
            gz_body: Optional[bytes] = None
            if cached_hit is not None:
                body, gz_body = cached_hit
            elif not is_leader:
                assert flight is not None
                wait_timeout = (
                    singleflight_timeout_sec
                    if singleflight_timeout_sec is not None
                    else _BINANCE_SINGLEFLIGHT_WAIT_TIMEOUT_SEC
                )
                if not flight.event.wait(timeout=wait_timeout):
                    self.log_error(
                        "Binance proxy singleflight timeout for %s after %.2fs",
                        url,
                        wait_timeout,
                    )
                    self._send_json_error(
                        504,
                        "Gateway timeout waiting for upstream response",
                        send_body=send_body,
                    )
                    return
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
                            self.log_error("Binance proxy error for %s: %s", url, exc)
                            status = 502
                            body = json.dumps(
                                {"error": "Binance upstream error"}, ensure_ascii=False
                            ).encode("utf-8")
                    except (http.client.HTTPException, TimeoutError, OSError) as exc:
                        self.log_error("Binance proxy error for %s: %s", url, exc)
                        status = 502
                        body = json.dumps(
                            {"error": "Binance upstream error"}, ensure_ascii=False
                        ).encode("utf-8")
                    else:
                        gz_body = _maybe_gzip(body)
                        if cache_key is not None:
                            store_now = time.monotonic()
                            with proxy_lock:
                                expired_keys = [k for k, (exp, _, _) in proxy_cache.items() if store_now >= exp]
                                for k in expired_keys:
                                    del proxy_cache[k]
                                proxy_cache[cache_key] = (store_now + ttl_sec, body, gz_body)
                                proxy_cache.move_to_end(cache_key)
                                while len(proxy_cache) > _BINANCE_PROXY_CACHE_MAX_ENTRIES:
                                    proxy_cache.popitem(last=False)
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
                        with proxy_lock:
                            if proxy_inflight.get(cache_key) is flight:
                                del proxy_inflight[cache_key]
                        flight.event.set()

            if filter_candidates and cache_key is not None and status == 200:
                try:
                    body, gz_body = self._filter_to_candidates(cache_key, body, gz_body)
                except sqlite3.Error as exc:
                    self.log_error("SQLite error filtering Binance proxy %s: %s", cache_key, exc)
                    self._send_json_error(500, "Database error", send_body=send_body)
                    return
            self._send_proxy_payload(status, body, gz_body, send_body=send_body)

        def _handle_get(self, *, send_body: bool) -> None:
            self._security_headers_sent = False
            parsed = urlsplit(self.path)
            path = parsed.path

            if path.startswith("/static/"):
                rel_name = path[len("/static/"):]
                static_file = (web_root / rel_name).resolve()
                if (
                    not rel_name
                    or rel_name.startswith("/")
                    or not static_file.is_relative_to(web_root)
                ):
                    self.send_error(404)
                    return
                qs = parse_qs(parsed.query, keep_blank_values=False)
                cache_control = _STATIC_IMMUTABLE_CACHE_CONTROL if qs.get("v") else "no-cache"
                self._send_static_file(static_file, cache_control=cache_control, send_body=send_body)
                return

            if path in ("/", "/index.html"):
                self._send_static_file(
                    web_root / "index.html",
                    cache_control="no-cache",
                    inject_static_versions=True,
                    send_body=send_body,
                )
                return

            if path in ("/account.html", "/playbook.html", "/review.html"):
                self._send_static_file(
                    web_root / path.lstrip("/"),
                    cache_control="no-cache",
                    inject_static_versions=True,
                    send_body=send_body,
                )
                return

            if path == "/api/config":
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
                ).encode("utf-8")
                self._send_bytes(
                    200,
                    body,
                    "application/json; charset=utf-8",
                    cache_control="no-store",
                    send_body=send_body,
                )
                return

            if path == "/api/account":
                self._serve_snapshot_json(
                    "account",
                    lambda: db_store.load_raw_report(database),
                    lambda payload_json: payload_json.encode("utf-8"),
                    "account_snapshot",
                    send_body=send_body,
                )
                return

            if path == "/api/candidate-version":
                try:
                    updated_at = db_store.load_candidate_version(database)
                except sqlite3.Error as exc:
                    self.log_error("SQLite error reading candidate_snapshot version: %s", exc)
                    self._send_json_error(500, "Database error", send_body=send_body)
                    return
                if updated_at is None:
                    self._send_json_error(503, "Snapshot unavailable", send_body=send_body)
                    return
                body = json.dumps({"updated_at": updated_at}, ensure_ascii=False).encode("utf-8")
                self._send_bytes(
                    200,
                    body,
                    "application/json; charset=utf-8",
                    cache_control="no-store",
                    send_body=send_body,
                )
                return

            if path == "/api/candidates":
                self._serve_snapshot_json(
                    "candidates",
                    lambda: db_store.load_candidates(database),
                    lambda row: (
                        b'{"updated_at":'
                        + json.dumps(row[0], ensure_ascii=False).encode("utf-8")
                        + b',"candidates":'
                        + row[1].encode("utf-8")
                        + b"}"
                    ),
                    "candidate_snapshot",
                    send_body=send_body,
                )
                return

            if path == "/api/reviews":
                qs = parse_qs(parsed.query, keep_blank_values=True)
                raw_limits = qs.get("limit") or ["60"]
                if len(raw_limits) > 1:
                    self._send_json_error(400, "Invalid reviews parameters", send_body=send_body)
                    return
                limit_str = raw_limits[0].strip()
                if not (limit_str.isascii() and limit_str.isdigit()):
                    self._send_json_error(400, "Invalid limit parameter", send_body=send_body)
                    return
                limit_val = int(limit_str)
                if not (1 <= limit_val <= 365):
                    self._send_json_error(400, "Invalid limit range", send_body=send_body)
                    return
                try:
                    reviews = db_store.load_daily_reviews(database, limit=limit_val)
                except sqlite3.Error as exc:
                    self.log_error("SQLite error reading daily_reviews: %s", exc)
                    self._send_json_error(500, "Database error", send_body=send_body)
                    return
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
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                gz_body = _maybe_gzip(body)
                etag, gz_etag = _etag_pair(body, gz_body)
                self._send_cached_response(
                    body,
                    gz_body,
                    "application/json; charset=utf-8",
                    etag,
                    gz_etag,
                    cache_control="no-cache",
                    send_body=send_body,
                )
                return

            if path == "/api/signals":
                qs = parse_qs(parsed.query, keep_blank_values=True)
                raw_symbols = qs.get("symbol") or [""]
                raw_hours = qs.get("hours") or ["168"]
                raw_limits = qs.get("limit") or ["600"]
                if len(raw_symbols) > 1 or len(raw_hours) > 1 or len(raw_limits) > 1:
                    self._send_json_error(400, "Invalid signals parameters", send_body=send_body)
                    return
                sym_filter = raw_symbols[0].strip().upper()
                if sym_filter and not _is_valid_symbol(sym_filter):
                    self._send_json_error(400, "Invalid symbol parameter", send_body=send_body)
                    return
                hours_str = raw_hours[0].strip()
                limit_str = raw_limits[0].strip()
                if not (hours_str.isascii() and hours_str.isdigit()) or not (limit_str.isascii() and limit_str.isdigit()):
                    self._send_json_error(400, "Invalid numeric parameters", send_body=send_body)
                    return
                hours_val = int(hours_str)
                limit_val = int(limit_str)
                if hours_val > 720 or not (1 <= limit_val <= 2000):
                    self._send_json_error(400, "Invalid signals range", send_body=send_body)
                    return
                since_ts = int(time.time()) - hours_val * 3600 if hours_val > 0 else None
                try:
                    signals = db_store.load_signal_events(
                        database,
                        symbol=sym_filter or None,
                        since_ts=since_ts,
                        limit=limit_val,
                    )
                except sqlite3.Error as exc:
                    self.log_error("SQLite error reading signal_events: %s", exc)
                    self._send_json_error(500, "Database error", send_body=send_body)
                    return
                updated_at = signals[-1]["triggered_at"] if signals else None
                payload = {
                    "updated_at": updated_at,
                    "signals": signals,
                }
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                gz_body = _maybe_gzip(body)
                etag, gz_etag = _etag_pair(body, gz_body)
                self._send_cached_response(
                    body,
                    gz_body,
                    "application/json; charset=utf-8",
                    etag,
                    gz_etag,
                    cache_control="no-cache",
                    send_body=send_body,
                )
                return

            if path == "/api/resonance":
                try:
                    res_state = db_store.load_resonance_state(database)
                except sqlite3.Error as exc:
                    self.log_error("SQLite error reading resonance_state: %s", exc)
                    self._send_json_error(500, "Database error", send_body=send_body)
                    return
                raw_snaps = res_state.get("five_tf_snapshots")
                symbols_map = raw_snaps if isinstance(raw_snaps, dict) else {}
                payload = {
                    "updated_at": res_state.get("last_updated") or None,
                    "symbols": symbols_map,
                }
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                gz_body = _maybe_gzip(body)
                etag, gz_etag = _etag_pair(body, gz_body)
                self._send_cached_response(
                    body,
                    gz_body,
                    "application/json; charset=utf-8",
                    etag,
                    gz_etag,
                    cache_control="no-cache",
                    send_body=send_body,
                )
                return

            if path == "/api/position-watch":
                try:
                    positions = db_store.load_open_positions(database)
                except sqlite3.Error as exc:
                    self.log_error("SQLite error reading open_positions: %s", exc)
                    self._send_json_error(500, "Database error", send_body=send_body)
                    return
                body = json.dumps(
                    {"watches": _build_position_watch_map(positions)},
                    ensure_ascii=False,
                ).encode("utf-8")
                self._send_bytes(
                    200,
                    body,
                    "application/json; charset=utf-8",
                    cache_control="no-store",
                    send_body=send_body,
                )
                return

            if path == "/api/drawings":
                layout_id = get_env_setting("TRADINGVIEW_LAYOUT_ID", DEFAULT_TV_LAYOUT_ID)
                cache_path = database.parent / f"tradingview_drawings_{layout_id}.json"
                try:
                    payload = _build_drawings_summary_payload(cache_path, layout_id)
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    self.log_error("Failed reading TV drawings cache %s: %s", cache_path, exc)
                    self._send_json_error(500, "Failed reading drawings cache", send_body=send_body)
                    return
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                gz_body = _maybe_gzip(body)
                etag, gz_etag = _etag_pair(body, gz_body)
                self._send_cached_response(
                    body,
                    gz_body,
                    "application/json; charset=utf-8",
                    etag,
                    gz_etag,
                    cache_control="no-cache",
                    send_body=send_body,
                )
                return

            if path.startswith("/api/binance/"):
                retry_after = self._consume_binance_rate_limit()
                if retry_after is not None:
                    self._send_json_error(
                        429,
                        "Rate limit exceeded. Too many requests.",
                        extra_headers={"Retry-After": str(retry_after)},
                        send_body=send_body,
                    )
                    return

            if path == "/api/binance/ticker24hr":
                self._send_binance_proxy(
                    "ticker24hr",
                    f"{_BINANCE_FAPI_BASE}/fapi/v1/ticker/24hr",
                    ttl_sec=_BINANCE_PROXY_TTL_SEC,
                    filter_candidates=True,
                    send_body=send_body,
                )
                return

            if path == "/api/binance/premiumIndex":
                self._send_binance_proxy(
                    "premiumIndex",
                    f"{_BINANCE_FAPI_BASE}/fapi/v1/premiumIndex",
                    ttl_sec=_BINANCE_PROXY_TTL_SEC,
                    filter_candidates=True,
                    send_body=send_body,
                )
                return

            if path == "/api/binance/klines":
                qs = parse_qs(parsed.query, keep_blank_values=True)
                raw_symbols = qs.get("symbol") or [""]
                raw_intervals = qs.get("interval") or [""]
                raw_limits = qs.get("limit") or ["168"]
                if len(raw_symbols) > 1 or len(raw_intervals) > 1 or len(raw_limits) > 1:
                    self._send_json_error(400, "Invalid klines parameters", send_body=send_body)
                    return
                symbol = raw_symbols[0].strip().upper()
                interval = raw_intervals[0].strip()
                raw_limit = raw_limits[0].strip()
                if raw_limit.isascii() and raw_limit.isdigit():
                    limit = int(raw_limit)
                else:
                    limit = -1
                if (
                    not _is_valid_symbol(symbol)
                    or interval not in _BINANCE_ALLOWED_INTERVALS
                    or not (1 <= limit <= 500)
                ):
                    self._send_json_error(400, "Invalid klines parameters", send_body=send_body)
                    return
                upstream = (
                    f"{_BINANCE_FAPI_BASE}/fapi/v1/klines"
                    f"?symbol={quote(symbol, safe='')}&interval={interval}&limit={limit}"
                )
                self._send_binance_proxy(
                    f"klines:{symbol}:{interval}:{limit}",
                    upstream,
                    ttl_sec=_BINANCE_KLINES_TTL_SEC,
                    send_body=send_body,
                )
                return

            if path.startswith("/api/"):
                self._send_json_error(404, "Not found", send_body=send_body)
                return

            self.send_error(404)

        def _handle_post_position_watch(self) -> None:
            raw_len = _get_header(self.headers, "Content-Length")
            if raw_len is None:
                self._send_json_error(400, "Missing Content-Length")
                return
            try:
                content_len = int(raw_len.strip())
            except ValueError:
                self._send_json_error(400, "Invalid Content-Length")
                return
            if content_len <= 0 or content_len > 4096:
                status = 413 if content_len > 4096 else 400
                self._send_json_error(status, "Invalid request payload size")
                return
            raw_body = self.rfile.read(content_len)
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_json_error(400, "Invalid JSON payload")
                return
            if not isinstance(payload, dict):
                self._send_json_error(400, "JSON object expected")
                return

            raw_sym = payload.get("symbol")
            raw_side = payload.get("side")
            enabled = payload.get("enabled")
            if not isinstance(raw_sym, str):
                self._send_json_error(400, "Invalid symbol")
                return
            sym = clean_symbol(raw_sym.strip().upper())
            if not _is_valid_symbol(sym):
                self._send_json_error(400, "Invalid symbol")
                return
            if not isinstance(raw_side, str) or raw_side.strip().upper() not in ("LONG", "SHORT"):
                self._send_json_error(400, "side must be LONG or SHORT")
                return
            side = normalize_position_side(raw_side.strip().upper())
            if not isinstance(enabled, bool):
                self._send_json_error(400, "enabled must be boolean")
                return

            try:
                with db_store.transaction(database) as conn:
                    positions = db_store.load_open_positions(database, conn=conn)
                    target: Optional[dict[str, object]] = None
                    for pos in positions:
                        if pos.get("symbol") == sym and pos.get("side") == side:
                            target = pos
                            break
                    if target is None:
                        self._send_json_error(404, f"Open position not found: {sym} [{side}]")
                        return
                    target["ema_1m_cross_watch"] = enabled
                    if enabled:
                        target["ema_1m_cross_watch_since"] = int(time.time())
                        target.pop("ema_1m_cross_triggered_at", None)
                        target.pop("ema_1m_cross_triggered_bucket", None)
                    else:
                        target.pop("ema_1m_cross_watch_since", None)
                    db_store.save_open_positions(database, positions, conn=conn)
                    watches = _build_position_watch_map(positions)
            except sqlite3.Error as exc:
                self.log_error("SQLite error updating open_positions watch: %s", exc)
                self._send_json_error(500, "Database error")
                return

            body = json.dumps(
                {"ok": True, "symbol": sym, "side": side, "enabled": enabled, "watches": watches},
                ensure_ascii=False,
            ).encode("utf-8")
            self._send_bytes(
                200,
                body,
                "application/json; charset=utf-8",
                cache_control="no-store",
            )

        def do_GET(self) -> None:
            self._handle_get(send_body=True)

        def do_HEAD(self) -> None:
            self._handle_get(send_body=False)

        def do_POST(self) -> None:
            self._security_headers_sent = False
            path = urlsplit(self.path).path
            if path == "/api/position-watch":
                self._handle_post_position_watch()
                return
            if path.startswith("/api/"):
                self._send_json_error(404, "Not found")
                return
            self.send_error(404)

    return Handler


class DashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--port", type=int, default=18083)
    args = parser.parse_args()
    handler_cls = create_handler(args.database)
    with DashboardHTTPServer(("127.0.0.1", args.port), handler_cls) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
