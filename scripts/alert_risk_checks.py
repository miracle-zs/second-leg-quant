#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
交易风控四大核心检查逻辑与 TradingView/Binance 批量行情拉取模块 (多空双向 · 15m入场 · 1h风控 · ATR动态保本)。
"""

from __future__ import annotations

import atexit
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import math
import sys
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Sequence

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from alert_notifier import ServerChanNotifier, build_tv_chart_link, format_alert_price  # noqa: E402
from binance_client import (  # noqa: E402
    BinanceAPIError,
    fetch_ticker_prices,
    get_closed_15m_candle,
    get_closed_candles,
)
import binance_position_client as bpc  # noqa: E402
from config import (  # noqa: E402
    DEFAULT_TV_LAYOUT_ID,
    DEFAULT_VOL_SURGE_15M_LOOKBACK,
    DEFAULT_VOL_SURGE_15M_MULT,
    clean_symbol,
    compute_atr_trailing_params,
    get_atr_trailing_config,
    get_beijing_time_str,
    get_watchlist_symbols,
    normalize_futures_symbol,
    normalize_position_side,
)
import db_store  # noqa: E402
from http_client import HttpError  # noqa: E402
import scan_second_leg_pool as scanner  # noqa: E402
from trade_enrichment import parse_to_timestamp  # noqa: E402
import tv_trendline_engine as tve  # noqa: E402
from tv_trendline_engine import (  # noqa: E402
    calculate_log_resistance,
    get_trendline_interval_label,
    is_valid_15m_trendline,
)

if TYPE_CHECKING:
    from trade_alert_daemon import PositionStore, ResonanceStateStore

logger = logging.getLogger("trade_alert_daemon")

_EXECUTOR_LOCK = threading.Lock()
_CANDLE_EXECUTOR: Optional[ThreadPoolExecutor] = None

_FIVE_TF_RESONANCE_SPECS: tuple[tuple[str, int], ...] = (
    ("4h", 14400),
    ("1h", 3600),
    ("15m", 900),
    ("5m", 300),
    ("1m", 60),
)
_FIVE_TF_KLINE_LIMIT = 50
_EMA10_PULLBACK_TOUCH_TOLERANCE = 0.0005  # 允许进入 live 15m EMA10 ±0.05% 触线缓冲区即触发
_EMA10_PULLBACK_MAX_OVERSHOOT = 0.01      # 超过 EMA10 逾 1.0% 视为已深度跌破/涨穿，不再提示回踩加仓
_EMA10_PULLBACK_MIN_PREV_CLOSE_SIDE = -0.001
_EMA10_PULLBACK_COOLDOWN_SEC = 1800       # 同持仓至少间隔 30 分钟 (2 根 15m K 线) 再报下一次回踩加仓
_SCALE_IN_MIN_PROFIT_PCT = 1.0            # 加仓提醒门槛：现价较上一次开仓价浮盈须 >= 1.0%


def _get_candle_executor() -> ThreadPoolExecutor:
    global _CANDLE_EXECUTOR
    with _EXECUTOR_LOCK:
        if _CANDLE_EXECUTOR is None:
            _CANDLE_EXECUTOR = ThreadPoolExecutor(max_workers=6, thread_name_prefix="candle-fetch")
        return _CANDLE_EXECUTOR


def _shutdown_candle_executor() -> None:
    global _CANDLE_EXECUTOR
    with _EXECUTOR_LOCK:
        executor = _CANDLE_EXECUTOR
        _CANDLE_EXECUTOR = None
    if executor is not None:
        executor.shutdown(wait=False)


atexit.register(_shutdown_candle_executor)


def _parse_optional_finite_float(val: Any) -> Optional[float]:
    if val is None:
        return None
    if isinstance(val, bool):
        raise ValueError(f"Unexpected boolean numeric value: {val!r}")
    num = float(val)
    if not math.isfinite(num):
        raise ValueError(f"Non-finite numeric value: {val!r}")
    return num


def _round_stop_price(raw_price: float) -> float:
    rounded = round(raw_price, 8)
    return rounded if rounded > 0 else float(f"{raw_price:.8g}")


def _short_coin(sym: str) -> str:
    """将交易对简化为短币种名（例如 BTCUSDT -> BTC），确保微信推送标题不被截断。"""
    cleaned = clean_symbol(sym)
    return cleaned[:-4] if cleaned.endswith("USDT") and len(cleaned) > 4 else cleaned


def _short_coin_side(sym: str, side: str) -> str:
    """返回紧凑的币种+持仓方向标签（例如 BTC空 / ETH多）。"""
    side_cn = "多" if normalize_position_side(side) == "LONG" else "空"
    return f"{_short_coin(sym)}{side_cn}"


def _short_beijing_time(ts_or_str: object) -> str:
    """格式化为紧凑时间 MM-DD HH:MM:SS。"""
    raw = str(ts_or_str or "").strip()
    if len(raw) >= 19 and raw[4] == "-":
        return raw[5:19]
    return raw


def _compute_last_entry_profit_pct(
    pos: Mapping[str, Any],
    curr_price: float,
    side: str,
) -> tuple[float, float]:
    """计算当前价格相对上一次开/加仓价的原始价格浮盈百分比 `(ref_entry_price, profit_pct)`。"""
    raw_last = _parse_optional_finite_float(pos.get("last_entry_price"))
    entry_price = float(pos["entry_price"])
    ref_price = raw_last if (raw_last is not None and raw_last > 0) else entry_price
    if ref_price <= 0:
        return ref_price, 0.0
    dir_sign = 1.0 if side == "LONG" else -1.0
    return ref_price, ((curr_price - ref_price) * dir_sign / ref_price) * 100.0


def _build_parallel_candle_fetcher(
    reqs: Sequence[tuple[str, str, int]],
    cache: Mapping[tuple[str, str], Mapping[str, Any]],
    candle_fetcher: Optional[Callable[[str, str, int], Sequence[Mapping[str, Any]]]],
) -> Callable[[str, str, int], Sequence[Mapping[str, Any]]]:
    """Prefetch uncached `(sym, interval, bucket_ts)` kline batches in parallel when using real network I/O."""
    if candle_fetcher is not None:
        return candle_fetcher

    uncached: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for sym, iv, bucket_ts in reqs:
        key = (sym, iv)
        if not sym or key in seen:
            continue
        seen.add(key)
        c_hit = cache.get(key)
        if c_hit is None or c_hit.get("bucket") != bucket_ts:
            uncached.append(key)

    prefetched: dict[tuple[str, str], tuple[Optional[Sequence[Mapping[str, Any]]], Optional[Exception]]] = {}
    if len(uncached) > 1:
        executor = _get_candle_executor()
        futs = {
            (s, iv): executor.submit(get_closed_candles, s, interval=iv, limit=_FIVE_TF_KLINE_LIMIT, allow_empty=False)
            for s, iv in uncached
        }
        for key, fut in futs.items():
            try:
                prefetched[key] = (fut.result(), None)
            except (BinanceAPIError, HttpError, TimeoutError, OSError) as exc:
                prefetched[key] = (None, exc)

    def _fetch(s: str, iv: str, lim: int) -> Sequence[Mapping[str, Any]]:
        pf = prefetched.get((s, iv))
        if pf is not None:
            bars_res, err = pf
            if err is not None:
                raise err
            assert bars_res is not None
            return bars_res
        return get_closed_candles(s, interval=iv, limit=lim, allow_empty=False)

    return _fetch


def _get_cached_tf_trend_entry(
    sym: str,
    interval: str,
    step_sec: int,
    bucket_ts: int,
    cache: dict[tuple[str, str], dict[str, Any]],
    fetch_candles: Callable[[str, str, int], Sequence[Mapping[str, Any]]],
    *,
    error_label: str,
    empty_warn: Optional[str] = None,
    status: Optional[Dict[str, Any]] = None,
) -> Optional[dict[str, Any]]:
    """按周期桶缓存拉取并评估单币单周期 EMA(5/10) 趋势结果及逐根历史方向序列。"""
    cache_key = (sym, interval)
    cached = cache.get(cache_key)
    if cached is not None and cached["bucket"] == bucket_ts:
        return cached
    try:
        bars = fetch_candles(sym, interval, _FIVE_TF_KLINE_LIMIT)
    except (BinanceAPIError, HttpError, TimeoutError, OSError) as e:
        logger.warning(f"{error_label}: {e}")
        if status is not None:
            status["had_error"] = True
        return None
    if not bars:
        if empty_warn:
            logger.warning(empty_warn)
        if status is not None:
            status["had_error"] = True
        return None

    series = scanner.evaluate_timeframe_trend_series(
        bars, fast=5, slow=10, neutral_band_pct=0.03
    )
    direction, ema5, ema10, spread_pct = series[-1]
    last_bar = bars[-1]
    open_time = int(last_bar["open_time"])
    close_time = int(last_bar["close_time"])
    candle_time = str(last_bar.get("candle_time") or get_beijing_time_str(open_time)[:16])
    entry: dict[str, Any] = {
        "bucket": bucket_ts,
        "direction": direction,
        "ema5": ema5,
        "ema10": ema10,
        "spread_pct": spread_pct,
        "close": float(last_bar["close"]),
        "open_time": open_time,
        "close_time": close_time,
        "candle_time": candle_time,
        "bars": list(bars),
        "bar_trends": [(int(bar["close_time"]), step[0]) for bar, step in zip(bars, series)],
    }
    # Only freeze into this bucket's cache once Binance has published this bucket's closed bar.
    if open_time >= bucket_ts - step_sec:
        cache[cache_key] = entry
    return entry


def _was_position_aligned_since_entry(
    pos: Mapping[str, Any],
    tf_info: Mapping[str, Any],
    expected_dir: str,
    step_sec: int,
) -> bool:
    """判断持仓在开仓时刻（最近已收盘K线）或开仓后已收盘K线中是否曾与目标方向同向。"""
    entry_ts = parse_to_timestamp(pos.get("entry_time"))
    if entry_ts is None:
        return False
    bar_trends = tf_info["bar_trends"]
    if not bar_trends:
        return False
    last_close_time = int(bar_trends[-1][0])
    if entry_ts > last_close_time + step_sec:
        return False
    entry_bar_dir: Optional[str] = None
    saw_aligned_after_entry = False
    for ct, b_dir in bar_trends:
        ct_int = int(ct)
        norm_dir = str(b_dir).upper()
        if ct_int <= entry_ts:
            entry_bar_dir = norm_dir
        elif ct_int < last_close_time and norm_dir == expected_dir:
            saw_aligned_after_entry = True
    return entry_bar_dir == expected_dir or saw_aligned_after_entry


def check_feature_1_resonance(
    notifier: ServerChanNotifier,
    state_store: ResonanceStateStore,
    layout_id: str = DEFAULT_TV_LAYOUT_ID,
    cold_start: bool = True,
    watchlist: Optional[Sequence[str]] = None,
    database_path: Optional[Path] = None,
    now_ts: Optional[float] = None,
    tf_trend_cache: Optional[dict[tuple[str, str], dict[str, Any]]] = None,
    candle_fetcher: Optional[Callable[[str, str, int], Sequence[Mapping[str, Any]]]] = None,
    status: Optional[Dict[str, Any]] = None,
    open_positions: Optional[Sequence[Mapping[str, Any]]] = None,
) -> List[dict]:
    """
    Feature 1 (五周期趋势共振信号 · 4h / 1h / 15m / 5m / 1m · 不含 1d):
    基于已收盘 K 线的纯 EMA(5/10) 趋势方向（复用 `scanner.evaluate_timeframe_trend`），
    不对 ADX/ER 流畅度设门槛，不设时间冷却：
    - 全部 5 周期均为 BULL → 触发五周期多头共振 (LONG)
    - 全部 5 周期均为 BEAR → 触发五周期空头共振 (SHORT)
    - 仅在边缘切换 (`NONE/反向 -> LONG/SHORT`) 时记录事件到 `signal_events` 与状态快照；
      任一周期破坏共振后再次集齐 5 周期共振时重新触发。
    - 告警降噪约束：已关闭五周期共振微信推送；触发时照常记录到 `signal_events` 与状态快照供前端驾驶舱与图表展示，
      始终静默不调用 Server酱推送，并固定返回 `[]`。
    - 冷启动首次初始化仅记录当前共振基线，不写入开单事件或发送打扰通知。
    """
    raw_watchlist = watchlist if watchlist is not None else get_watchlist_symbols()
    normalized_watchlist: list[str] = []
    seen_syms: set[str] = set()
    for raw in raw_watchlist:
        sym = normalize_futures_symbol(raw) if isinstance(raw, str) else ""
        if sym and sym not in seen_syms:
            seen_syms.add(sym)
            normalized_watchlist.append(sym)
    if not normalized_watchlist:
        return []

    eval_ts = float(now_ts) if now_ts is not None else time.time()
    now_str = get_beijing_time_str(eval_ts)
    cache = tf_trend_cache if tf_trend_cache is not None else {}
    fetch_candles = _build_parallel_candle_fetcher(
        [
            (sym, interval, int(eval_ts // step_sec) * step_sec)
            for sym in normalized_watchlist
            for interval, step_sec in _FIVE_TF_RESONANCE_SPECS
        ],
        cache,
        candle_fetcher,
    )

    evaluated: dict[str, tuple[str, dict[str, dict[str, Any]]]] = {}
    any_fetch_error = False

    for sym in normalized_watchlist:
        tf_results: dict[str, dict[str, Any]] = {}
        target_dir: Optional[str] = None
        aligned = True
        symbol_failed = False

        for interval, step_sec in _FIVE_TF_RESONANCE_SPECS:
            bucket_ts = int(eval_ts // step_sec) * step_sec
            entry = _get_cached_tf_trend_entry(
                sym,
                interval,
                step_sec,
                bucket_ts,
                cache,
                fetch_candles,
                error_label=f"五周期共振拉取 {sym} ({interval}) K线失败",
                empty_warn=f"五周期共振 {sym} ({interval}) 返回空 K线列表，跳过本轮判断",
                status=status,
            )
            if entry is None:
                symbol_failed = True
                any_fetch_error = True
                break

            tf_results[interval] = entry
            direction = entry["direction"]
            if interval == "4h":
                if direction not in ("BULL", "BEAR"):
                    aligned = False
                else:
                    target_dir = direction
            elif direction != target_dir:
                aligned = False

        if symbol_failed:
            continue

        resonance_state = (
            ("LONG" if target_dir == "BULL" else "SHORT")
            if (aligned and target_dir in ("BULL", "BEAR"))
            else "NONE"
        )
        evaluated[sym] = (resonance_state, tf_results)

    if not evaluated:
        return []

    pending_alerts: list[tuple[str, str, str, dict[str, dict[str, Any]]]] = []
    live_snapshots_update: dict[str, dict[str, Any]] = {}
    for sym, (res_state, tf_results) in evaluated.items():
        live_snapshots_update[sym] = {
            "state": res_state,
            "updated_at": now_str,
            "trend_4h": tf_results["4h"]["direction"],
            "trend_1h": tf_results["1h"]["direction"],
            "trend_15m": tf_results["15m"]["direction"],
            "trend_5m": tf_results["5m"]["direction"],
            "trend_1m": tf_results["1m"]["direction"],
            "spread_4h": tf_results["4h"]["spread_pct"],
            "spread_1h": tf_results["1h"]["spread_pct"],
            "spread_15m": tf_results["15m"]["spread_pct"],
            "spread_5m": tf_results["5m"]["spread_pct"],
            "spread_1m": tf_results["1m"]["spread_pct"],
        }

    with state_store.transaction():
        is_initialized = bool(state_store.data.get("five_tf_initialized"))
        last_states: dict[str, str] = {
            str(k): str(v).upper()
            for k, v in (state_store.data.get("five_tf_resonance_state") or {}).items()
        }
        prev_snapshots = dict(state_store.data.get("five_tf_snapshots") or {})
        next_snapshots = dict(prev_snapshots)
        next_snapshots.update(live_snapshots_update)

        if cold_start and not is_initialized:
            for sym, (res_state, _tf_res) in evaluated.items():
                last_states[sym] = res_state
            state_store.data["five_tf_resonance_state"] = last_states
            state_store.data["five_tf_snapshots"] = next_snapshots
            state_store.data["active_resonance_symbols"] = sorted(normalized_watchlist)
            if not any_fetch_error:
                state_store.data["five_tf_initialized"] = True
                logger.info(
                    f"五周期共振冷启动基准建立: 记录 {len(evaluated)} 个标的初始状态 {last_states}，不发送微信通知。"
                )
            else:
                logger.warning("五周期共振冷启动存在拉取异常，暂保留未初始化状态待下轮补齐。")
            state_store.save()
            return []

        state_dirty = (
            sorted(normalized_watchlist) != sorted(state_store.get_active_symbols())
            or next_snapshots != prev_snapshots
        )
        next_states = dict(last_states)

        for sym in normalized_watchlist:
            if sym not in evaluated:
                continue
            curr_state, tf_results = evaluated[sym]
            prev_state = last_states.get(sym, "NONE")

            if curr_state == "NONE":
                if prev_state != "NONE" or sym not in last_states:
                    next_states[sym] = "NONE"
                    state_dirty = True
                continue

            if curr_state == prev_state:
                continue

            pending_alerts.append((sym, curr_state, prev_state, tf_results))

        if state_dirty or (not is_initialized and not any_fetch_error):
            if not any_fetch_error:
                state_store.data["five_tf_initialized"] = True
            state_store.data["active_resonance_symbols"] = sorted(normalized_watchlist)
            state_store.data["five_tf_resonance_state"] = next_states
            state_store.data["five_tf_snapshots"] = next_snapshots
            state_store.save()

    if not pending_alerts:
        return []

    recorded_items: list[tuple[str, str, str, str, dict[str, Any]]] = []

    for sym, curr_state, prev_state, tf_results in pending_alerts:
        tv_15m_link = build_tv_chart_link(layout_id, sym, interval="15")
        bar_1m = tf_results["1m"]
        price_str = f"${format_alert_price(bar_1m['close'])}"

        event = {
            "symbol": sym,
            "direction": curr_state,
            "prev_state": prev_state,
            "price": bar_1m["close"],
            "close_time": bar_1m["close_time"],
            "timeframes": {
                iv: {
                    "direction": tf_results[iv]["direction"],
                    "ema5": tf_results[iv]["ema5"],
                    "ema10": tf_results[iv]["ema10"],
                    "spread_pct": tf_results[iv]["spread_pct"],
                }
                for iv, _ in _FIVE_TF_RESONANCE_SPECS
            },
            "triggered_at": now_str,
            "tv_link": tv_15m_link,
        }

        recorded_items.append((sym, curr_state, now_str, tv_15m_link, event))
        logger.info(f"📊 五周期共振已记录 (已取消微信推送): {sym} [{curr_state}] @ {price_str}")

    if recorded_items:
        with state_store.transaction() as tx_conn:
            states_now: dict[str, str] = {
                str(k): str(v).upper()
                for k, v in (state_store.data.get("five_tf_resonance_state") or {}).items()
            }
            history_now = state_store.data.setdefault("history", {})
            signal_rows: list[dict[str, Any]] = []
            for sym, curr_state, triggered_at, tv_link, event in recorded_items:
                states_now[sym] = curr_state
                history_now[sym] = {
                    "symbol": sym,
                    "direction": curr_state,
                    "last_notified_at": triggered_at,
                    "last_notified_time": int(eval_ts),
                    "tv_link": tv_link,
                }
                signal_rows.append({
                    "symbol": sym,
                    "direction": curr_state,
                    "signal_type": "FIVE_TF_RESONANCE",
                    "price": event["price"],
                    "timestamp": int(event["close_time"]),
                    "triggered_at": triggered_at,
                    "meta": {
                        "prev_state": event["prev_state"],
                        "spreads": {
                            iv: event["timeframes"][iv]["spread_pct"]
                            for iv in event["timeframes"]
                        },
                    },
                })
            if not any_fetch_error:
                state_store.data["five_tf_initialized"] = True
            state_store.data["active_resonance_symbols"] = sorted(normalized_watchlist)
            state_store.data["five_tf_resonance_state"] = states_now
            state_store.save()
            db_store.record_signal_events(state_store.database, signal_rows, conn=tx_conn)

    return []


def backfill_five_tf_resonance_signals(
    database: Path,
    *,
    watchlist: Optional[Sequence[str]] = None,
    hours: int = 48,
    now_ts: Optional[float] = None,
    candle_fetcher: Optional[
        Callable[[str, str, int, int, int], Sequence[Mapping[str, Any]]]
    ] = None,
) -> dict[str, Any]:
    """
    基于币安历史已收盘 K 线零前视回算近 `hours` 小时的五周期 (4h/1h/15m/5m/1m) EMA(5/10) 共振开单信号，
    幂等写入 SQLite `signal_events` 表（重复执行自动去重）。
    """
    if hours <= 0:
        raise ValueError(f"hours must be positive, got {hours}")
    raw_watchlist = watchlist if watchlist is not None else get_watchlist_symbols()
    symbols: list[str] = []
    seen: set[str] = set()
    for raw in raw_watchlist:
        sym = normalize_futures_symbol(raw) if isinstance(raw, str) else ""
        if sym and sym not in seen:
            seen.add(sym)
            symbols.append(sym)
    if not symbols:
        return {"hours": hours, "symbols": {}, "total_found": 0, "total_inserted": 0}

    end_sec = int(now_ts if now_ts is not None else time.time())
    window_start_sec = end_sec - int(hours) * 3600
    fetch_range = (
        candle_fetcher
        if candle_fetcher is not None
        else (
            lambda s, iv, s_ms, e_ms, lim: get_closed_candles(
                s,
                interval=iv,
                limit=lim,
                start_time_ms=s_ms,
                end_time_ms=e_ms,
                allow_empty=True,
            )
        )
    )

    all_events: list[dict[str, Any]] = []
    per_sym_counts: dict[str, dict[str, int]] = {}

    for sym in symbols:
        bars_by_tf: dict[str, list[dict[str, Any]]] = {}
        series_by_tf: dict[str, list[tuple[str, Optional[float], Optional[float], Optional[float]]]] = {}
        for iv, step_sec in _FIVE_TF_RESONANCE_SPECS:
            start_ms = (window_start_sec - 60 * step_sec) * 1000
            end_ms = end_sec * 1000
            cursor_ms = start_ms
            collected: dict[int, dict[str, Any]] = {}
            while cursor_ms < end_ms:
                batch = fetch_range(sym, iv, cursor_ms, end_ms, 1500)
                if not batch:
                    break
                for b in batch:
                    ot = int(b["open_time"])
                    collected[ot] = dict(b)
                last_ot_ms = int(batch[-1].get("open_time_ms") or (int(batch[-1]["open_time"]) * 1000))
                next_ms = last_ot_ms + step_sec * 1000
                if next_ms <= cursor_ms or len(batch) < 1500:
                    break
                cursor_ms = next_ms
            ordered_bars = [collected[k] for k in sorted(collected.keys())]
            bars_by_tf[iv] = ordered_bars
            series_by_tf[iv] = scanner.evaluate_timeframe_trend_series(
                ordered_bars, fast=5, slow=10, neutral_band_pct=0.03
            )

        bars_1m = bars_by_tf["1m"]
        series_1m = series_by_tf["1m"]
        higher_tfs = ("4h", "1h", "15m", "5m")
        ptrs = {iv: -1 for iv in higher_tfs}
        prev_state: Optional[str] = None
        sym_long = 0
        sym_short = 0

        for idx, bar_1m in enumerate(bars_1m):
            ct = int(bar_1m["close_time"])
            for iv in higher_tfs:
                h_bars = bars_by_tf[iv]
                p = ptrs[iv]
                while p + 1 < len(h_bars) and int(h_bars[p + 1]["close_time"]) <= ct:
                    p += 1
                ptrs[iv] = p

            dir_1m, _f1, _s1, sp_1m = series_1m[idx]
            dirs = {"1m": dir_1m}
            spreads: dict[str, Optional[float]] = {"1m": sp_1m}
            missing_tf = False
            for iv in higher_tfs:
                p = ptrs[iv]
                if p < 0:
                    missing_tf = True
                    break
                d_iv, _f, _s, sp_iv = series_by_tf[iv][p]
                dirs[iv] = d_iv
                spreads[iv] = sp_iv
            if missing_tf:
                continue

            if all(v == "BULL" for v in dirs.values()):
                curr_state = "LONG"
            elif all(v == "BEAR" for v in dirs.values()):
                curr_state = "SHORT"
            else:
                curr_state = "NONE"

            if prev_state is None:
                prev_state = curr_state
                continue

            if ct >= window_start_sec and curr_state in ("LONG", "SHORT") and curr_state != prev_state:
                all_events.append({
                    "symbol": sym,
                    "direction": curr_state,
                    "signal_type": "FIVE_TF_RESONANCE",
                    "price": float(bar_1m["close"]),
                    "timestamp": ct,
                    "triggered_at": get_beijing_time_str(float(ct)),
                    "meta": {"prev_state": prev_state, "spreads": spreads, "backfilled": True},
                })
                if curr_state == "LONG":
                    sym_long += 1
                else:
                    sym_short += 1
            prev_state = curr_state

        per_sym_counts[sym] = {"long": sym_long, "short": sym_short, "total": sym_long + sym_short}

    inserted = db_store.record_signal_events(Path(database), all_events)
    return {
        "hours": hours,
        "symbols": per_sym_counts,
        "total_found": len(all_events),
        "total_inserted": inserted,
    }


def _send_breakout_notification(
    notifier: ServerChanNotifier,
    sym: str,
    res_price: float,
    close_price: float,
    pct: float,
    candle_or_res: dict,
    layout_id: str,
    direction: str = "LONG",
    line_interval: str = "15m",
) -> bool:
    """发送 15m / 1D 突破开多 / 跌破开空通知。"""
    dir_norm = normalize_position_side(direction)
    tv_link = build_tv_chart_link(layout_id, sym, interval="15")
    tv_1h_link = build_tv_chart_link(layout_id, sym, interval="60")
    candle_time_str = candle_or_res.get("candle_time")
    if not candle_time_str:
        ts_val = candle_or_res.get("open_time")
        if ts_val is None:
            ts_val = candle_or_res.get("close_time")
        if ts_val is None:
            raise KeyError(
                f"Breakout candle payload for {sym} missing candle_time and open_time/close_time"
            )
        candle_time_str = get_beijing_time_str(float(ts_val))

    if dir_norm == "SHORT":
        emoji, action_short, line_label, signed_pct = "🔻", "跌破空", "上升线", f"-{abs(pct):.2f}%"
    else:
        emoji, action_short, line_label, signed_pct = "🚀", "突破多", "下降线", f"+{abs(pct):.2f}%"

    iv_disp = "1D" if str(line_interval).strip().lower() in ("1d", "d") else "15m"
    coin = _short_coin(sym)
    price_disp = format_alert_price(close_price)
    title = f"{emoji} {coin} {iv_disp}{action_short} ${price_disp}"
    desp = f"""- **15m 收盘 / {iv_disp}{line_label}**: `${price_disp}` / `${format_alert_price(res_price)}` (`{signed_pct}`)
- **时间**: {_short_beijing_time(candle_time_str)}

[15m 图表]({tv_link}) · [1h 图表]({tv_1h_link})
"""
    return notifier.send_alert(title, desp)


def _is_candle_for_closed_bucket(candle: dict[str, Any], current_bucket: int, bucket_sec: int = 900) -> bool:
    expected_open = current_bucket - bucket_sec
    open_t = int(candle["open_time"])
    close_t = int(candle["close_time"])
    return open_t == expected_open and expected_open <= close_t < current_bucket


def _fetch_closed_candles_batch(
    symbols: Sequence[str],
    *,
    interval: str = "15m",
    bucket_sec: int = 900,
    candle_cache: Optional[Dict[str, dict]] = None,
    status: Optional[Dict[str, Any]] = None,
    current_bucket: Optional[int] = None,
    error_label: str = "15m K线",
) -> dict[str, dict[str, Any]]:
    """
    批量并发拉取多个币种的最新已收盘 K线（支持 15m / 1h），并校验窗口对齐与缓存。
    """
    resolved: dict[str, dict[str, Any]] = {}
    to_fetch: list[str] = []
    seen: set[str] = set()

    for sym_clean in symbols:
        if not sym_clean or sym_clean in seen:
            continue
        seen.add(sym_clean)
        cache_key = f"{sym_clean}:{interval}"
        cached = None
        if candle_cache is not None:
            cached = candle_cache.get(cache_key)
            if cached is None and interval == "15m":
                cached = candle_cache.get(sym_clean)
        if cached is not None:
            if current_bucket is not None and not _is_candle_for_closed_bucket(cached, current_bucket, bucket_sec):
                logger.warning(
                    f"{sym_clean} {error_label}尚未对齐当前已收盘窗口 "
                    f"(open={cached.get('open_time')}, close={cached.get('close_time')}, expected_open={current_bucket - bucket_sec})"
                )
                if status is not None:
                    status["had_error"] = True
                continue
            resolved[sym_clean] = cached
        else:
            to_fetch.append(sym_clean)

    if not to_fetch:
        return resolved

    def _fetch_one(sym_clean: str) -> tuple[str, Optional[dict[str, Any]], Optional[BinanceAPIError]]:
        try:
            return sym_clean, get_closed_15m_candle(sym_clean, interval=interval), None
        except BinanceAPIError as exc:
            return sym_clean, None, exc

    if len(to_fetch) == 1:
        results = [_fetch_one(to_fetch[0])]
    else:
        results = list(_get_candle_executor().map(_fetch_one, to_fetch))

    for sym_clean, candle, err in results:
        if err is not None:
            logger.warning(f"拉取 {sym_clean} {error_label}失败: {err}")
            if status is not None:
                status["had_error"] = True
            continue
        assert candle is not None
        if current_bucket is not None and not _is_candle_for_closed_bucket(candle, current_bucket, bucket_sec):
            logger.warning(
                f"{sym_clean} {error_label}尚未对齐当前已收盘窗口 "
                f"(open={candle.get('open_time')}, close={candle.get('close_time')}, expected_open={current_bucket - bucket_sec})"
            )
            if status is not None:
                status["had_error"] = True
            continue
        resolved[sym_clean] = candle
        if candle_cache is not None:
            candle_cache[f"{sym_clean}:{interval}"] = candle
            if interval == "15m":
                candle_cache[sym_clean] = candle

    return resolved


def _flush_retried_breakouts(
    state_store: ResonanceStateStore,
    retried_succeeded: Sequence[tuple[str, list[str]]],
    *,
    active_line_keys: Optional[set[str]] = None,
) -> None:
    if not retried_succeeded:
        return
    with state_store.transaction():
        pending = state_store.data.setdefault("pending_breakouts", {})
        for key, keys_to_mark in retried_succeeded:
            for k in keys_to_mark:
                state_store.mark_breakout_notified(
                    k,
                    active_line_keys=active_line_keys,
                    save=False,
                )
            pending.pop(key, None)
        state_store.save()


def check_feature_2_breakout(
    notifier: ServerChanNotifier,
    state_store: ResonanceStateStore,
    layout_id: str = DEFAULT_TV_LAYOUT_ID,
    *,
    watchlist: Optional[Sequence[str]] = None,
    retry_only: bool = False,
    candle_cache: Optional[Dict[str, dict]] = None,
    status: Optional[Dict[str, Any]] = None,
    current_bucket: Optional[int] = None,
) -> List[dict]:
    """
    Feature 2 (15m 多空双向突破入场提醒):
    扫描核心观察池全部标的的 15m TradingView 对数趋势线：
    - 下降趋势线被 15m 收盘价向上突破 -> 做多开仓提醒 (LONG)
    - 上升趋势线被 15m 收盘价向下跌破 -> 做空开仓提醒 (SHORT)
    - 水平线 -> 双向均可触发突破/跌破提醒
    """
    with state_store.transaction():
        pending_snapshot = [
            (key, dict(event))
            for key, event in state_store.data.get("pending_breakouts", {}).items()
        ]
        stored_symbols = set(state_store.get_active_symbols())
        notified_keys = set(state_store.data.get("notified_breakout_keys", []))

    retried_succeeded: list[tuple[str, list[str]]] = []
    for key, event in pending_snapshot:
        if _send_breakout_notification(
            notifier,
            event["symbol"],
            event["res_price"],
            event["close_price"],
            event["pct"],
            event["candle"],
            event["layout_id"],
            direction=str(event.get("direction") or "LONG"),
        ):
            retried_succeeded.append((key, list(event["keys"])))
        elif status is not None:
            status["had_error"] = True

    if retry_only:
        _flush_retried_breakouts(state_store, retried_succeeded)
        return []

    try:
        drawings_map = tve.get_layout_drawings(layout_id, cache_ttl_sec=60.0)
    except (BinanceAPIError, tve.TradingViewError, TimeoutError, OSError) as e:
        logger.warning(f"获取 TV 布局画线异常，跳过本轮 15m 突破扫描: {e}")
        _flush_retried_breakouts(state_store, retried_succeeded)
        if status is not None:
            status["had_error"] = True
        return []

    if not drawings_map:
        _flush_retried_breakouts(state_store, retried_succeeded)
        logger.debug(f"TV 布局 {layout_id} 暂无可用画线数据")
        return []

    active_line_keys: set[str] = set()
    for sym_k, lines in drawings_map.items():
        for line in lines:
            if isinstance(line, dict) and line.get("id"):
                active_line_keys.add(f"{sym_k}_{line['id']}")

    _flush_retried_breakouts(state_store, retried_succeeded, active_line_keys=active_line_keys)
    pending_keys_set = {key for key, _ in pending_snapshot} - {key for key, _ in retried_succeeded}
    blocked_symbols = {
        clean_symbol(str(event["symbol"]))
        for _, event in pending_snapshot
        if event.get("symbol")
    }

    if watchlist is not None:
        base_watch = {normalize_futures_symbol(s) for s in watchlist if str(s).strip()}
    else:
        base_watch = set(get_watchlist_symbols())
    monitored_symbols = sorted(base_watch | stored_symbols)

    target_symbols = [
        clean_symbol(sym)
        for sym in monitored_symbols
        if clean_symbol(sym) not in blocked_symbols and drawings_map.get(clean_symbol(sym))
    ]
    candles_by_symbol = _fetch_closed_candles_batch(
        target_symbols,
        interval="15m",
        bucket_sec=900,
        candle_cache=candle_cache,
        status=status,
        current_bucket=current_bucket,
        error_label="15m K线",
    )

    candidates_by_sym: list[list[dict[str, Any]]] = []
    for sym in monitored_symbols:
        sym_clean = clean_symbol(sym)
        if sym_clean in blocked_symbols:
            continue
        matched_lines = drawings_map.get(sym_clean)
        candle = candles_by_symbol.get(sym_clean)
        if not matched_lines or candle is None:
            continue

        c_ts = int(candle["open_time"])
        sym_candidates: list[dict[str, Any]] = []
        for line in matched_lines:
            if not isinstance(line, dict):
                logger.warning(f"跳过 {sym} 非字典画线数据: {type(line).__name__}")
                continue
            line_id = line.get("id")
            if not line_id:
                logger.warning(f"跳过 {sym} 缺失 id 的趋势线: {line!r}")
                continue
            trendline_key = f"{sym}_{line_id}:{c_ts}"

            if trendline_key in pending_keys_set or trendline_key in notified_keys:
                continue
            if not is_valid_15m_trendline(line, current_time=c_ts):
                continue
            try:
                raw_p1 = line["p1"]
                raw_p2 = line["p2"]
                raw_t1 = line["t1"]
                raw_t2 = line["t2"]
                if any(isinstance(v, bool) for v in (raw_p1, raw_p2, raw_t1, raw_t2)):
                    raise TypeError("boolean trendline coordinate")
                p1_val = float(raw_p1)
                p2_val = float(raw_p2)
                t1_val = int(raw_t1)
                t2_val = int(raw_t2)
            except (KeyError, TypeError, ValueError) as e:
                logger.warning(f"跳过 {sym} 畸形趋势线 ({line_id}): {e}")
                continue
            if (
                not math.isfinite(p1_val)
                or not math.isfinite(p2_val)
                or p1_val <= 0
                or p2_val <= 0
                or t1_val == t2_val
            ):
                logger.warning(
                    f"跳过 {sym} 无效几何趋势线 ({line_id}): p1={p1_val!r} t1={t1_val!r} p2={p2_val!r} t2={t2_val!r}"
                )
                continue

            try:
                res = tve.check_symbol_breakout(sym_clean, line, candle=candle, direction="AUTO")
            except ValueError as e:
                logger.warning(f"跳过 {sym} 无效几何趋势线 ({line_id}): {e}")
                continue
            if not res["is_breakout"]:
                continue

            res_price = float(res["res_price"])
            close_price = float(res["close_price"])
            pct = float(res["pct"])
            sig_dir = normalize_position_side(res.get("direction"))

            info = {
                "symbol": sym,
                "direction": sig_dir,
                "close_price": close_price,
                "res_price": res_price,
                "pct": pct,
                "candle_time": res["candle_time"],
                "trendline": line,
                "trendline_id": line_id,
            }
            pending_record = {
                "symbol": sym,
                "direction": sig_dir,
                "res_price": res_price,
                "close_price": close_price,
                "pct": pct,
                "candle": res,
                "layout_id": layout_id,
                "keys": [trendline_key],
            }
            sym_candidates.append({
                "trendline_key": trendline_key,
                "info": info,
                "pending_record": pending_record,
                "res_price": res_price,
                "close_price": close_price,
                "pct": pct,
                "direction": sig_dir,
                "res": res,
            })

        if sym_candidates:
            candidates_by_sym.append(sym_candidates)

    breakout_alerts: list[dict[str, Any]] = []
    for sym_candidates in candidates_by_sym:
        for cand in sym_candidates:
            trendline_key = cand["trendline_key"]
            sym = cand["info"]["symbol"]
            sym_clean = clean_symbol(sym)
            with state_store.transaction():
                pending = state_store.data.setdefault("pending_breakouts", {})
                if any(clean_symbol(str(ev.get("symbol", ""))) == sym_clean for ev in pending.values()):
                    break
                if trendline_key in pending or state_store.has_breakout_notified(trendline_key):
                    continue
                pending[trendline_key] = cand["pending_record"]
                state_store.save()

            if _send_breakout_notification(
                notifier,
                sym,
                cand["res_price"],
                cand["close_price"],
                cand["pct"],
                cand["res"],
                layout_id,
                direction=cand["direction"],
                line_interval=get_trendline_interval_label(cand["info"]["trendline"]),
            ):
                with state_store.transaction() as tx_conn:
                    state_store.mark_breakout_notified(
                        trendline_key,
                        active_line_keys=active_line_keys,
                        save=False,
                    )
                    state_store.data.setdefault("pending_breakouts", {}).pop(trendline_key, None)
                    state_store.save()
                    sig_ts = int(
                        cand["res"].get("close_time")
                        or cand["res"].get("open_time")
                        or time.time()
                    )
                    db_store.record_signal_events(
                        state_store.database,
                        [
                            {
                                "symbol": sym,
                                "direction": cand["direction"],
                                "signal_type": "BREAKOUT_15M",
                                "price": cand["close_price"],
                                "timestamp": sig_ts,
                                "triggered_at": get_beijing_time_str(float(sig_ts)),
                                "meta": {
                                    "trendline_id": cand["info"]["trendline_id"],
                                    "res_price": cand["res_price"],
                                    "pct": cand["pct"],
                                },
                            }
                        ],
                        conn=tx_conn,
                    )
                breakout_alerts.append(cand["info"])
            elif status is not None:
                status["had_error"] = True
            break

    return breakout_alerts


def check_position_trend_misalignment(
    notifier: ServerChanNotifier,
    pos_store: PositionStore,
    interval: str,
    layout_id: str = DEFAULT_TV_LAYOUT_ID,
    *,
    now_ts: Optional[float] = None,
    tf_trend_cache: Optional[dict[tuple[str, str], dict[str, Any]]] = None,
    candle_fetcher: Optional[Callable[[str, str, int], Sequence[Mapping[str, Any]]]] = None,
    status: Optional[Dict[str, Any]] = None,
) -> List[dict]:
    """
    信号 A 对称持仓风控（15m / 1h 趋势非同向预警）:
    针对活跃持仓校验对应周期已收盘 EMA(5/10) 趋势方向是否与持仓方向一致（LONG 需 BULL / SHORT 需 BEAR）：
    - 仅对开仓时已同向（或开仓后曾确认同向）、之后才被破坏的仓位发出提醒；若开仓后始终尚未进入同向（例如左侧破位初期均线未及交叉），保持静默，待其真正走成同向后再监控。
    - 15m 非同向 → 发送「⚠️ 15m 趋势非同向提醒」（短线转弱，提示减仓/警惕）
    - 1h 非同向 → 发送「🚨 1h 趋势非同向强烈离场警报」（核心结构破坏，提示离场）
    采用边缘去重：每次破坏同向仅推送一次；一旦重新恢复同向自动重置，再次破坏时重新提醒。
    """
    if interval not in ("15m", "1h"):
        raise ValueError(f"Unsupported trend-misalignment interval: {interval!r}")

    open_positions = [dict(p) for p in pos_store.get_open_positions()]
    if not open_positions:
        return []

    step_sec = 900 if interval == "15m" else 3600
    flag_key = "trend_15m_misaligned_notified" if interval == "15m" else "trend_1h_misaligned_notified"
    aligned_key = "trend_15m_aligned_seen" if interval == "15m" else "trend_1h_aligned_seen"
    eval_ts = float(now_ts) if now_ts is not None else time.time()
    bucket_ts = int(eval_ts // step_sec) * step_sec
    cache = tf_trend_cache if tf_trend_cache is not None else {}
    fetch_candles = _build_parallel_candle_fetcher(
        [(normalize_futures_symbol(p["symbol"]), interval, bucket_ts) for p in open_positions],
        cache,
        candle_fetcher,
    )

    trend_by_sym: dict[str, dict[str, Any]] = {}
    for pos in open_positions:
        sym = normalize_futures_symbol(pos["symbol"])
        if not sym or sym in trend_by_sym:
            continue
        entry = _get_cached_tf_trend_entry(
            sym,
            interval,
            step_sec,
            bucket_ts,
            cache,
            fetch_candles,
            error_label=f"持仓 {interval} 趋势风控拉取 {sym} K线失败",
            status=status,
        )
        if entry is not None:
            trend_by_sym[sym] = entry

    newly_aligned_keys: set[tuple[str, str]] = set()
    recovered_keys: set[tuple[str, str]] = set()
    pending_alerts: list[tuple[tuple[str, str], str, str, dict[str, Any]]] = []
    dir_cn_map = {"BULL": "多头", "BEAR": "空头", "NEUTRAL": "震荡中性"}

    for pos in open_positions:
        sym = normalize_futures_symbol(pos["symbol"])
        side = normalize_position_side(pos.get("side"))
        pos_key = (sym, side)
        tf_info = trend_by_sym.get(sym)
        if tf_info is None:
            continue

        expected_dir = "BULL" if side == "LONG" else "BEAR"
        actual_dir = str(tf_info["direction"]).upper()
        already_notified = bool(pos.get(flag_key, False))
        already_aligned = bool(pos.get(aligned_key, False))

        if actual_dir == expected_dir:
            if not already_aligned:
                newly_aligned_keys.add(pos_key)
            if already_notified:
                recovered_keys.add(pos_key)
            continue

        if not already_aligned:
            if not _was_position_aligned_since_entry(pos, tf_info, expected_dir, step_sec):
                continue
            newly_aligned_keys.add(pos_key)

        if already_notified:
            continue

        entry_price = float(pos["entry_price"])
        close_price = float(tf_info["close"])
        dir_sign = 1.0 if side == "LONG" else -1.0
        pnl_pct = ((close_price - entry_price) * dir_sign / entry_price) * 100.0 if entry_price > 0 else 0.0
        sp = tf_info["spread_pct"]
        sp_str = f"{sp:+.2f}%" if sp is not None else "--"
        close_time_str = get_beijing_time_str(float(tf_info["close_time"]))
        tv_15m_link = build_tv_chart_link(layout_id, sym, interval="15")
        tv_1h_link = build_tv_chart_link(layout_id, sym, interval="60")
        dir_cn_map = {"BULL": "多头", "BEAR": "空头", "NEUTRAL": "震荡中性"}
        dir_title_map = {"BULL": "多", "BEAR": "空", "NEUTRAL": "中性"}
        dir_short = dir_cn_map.get(actual_dir, actual_dir)
        dir_title = dir_title_map.get(actual_dir, actual_dir)
        coin_side = _short_coin_side(sym, side)
        close_disp = format_alert_price(close_price)
        if interval == "15m":
            title = f"⚠️ {coin_side} 15m转{dir_title} ${close_disp}"
        else:
            title = f"🚨 {coin_side} 1h转{dir_title}离场 ${close_disp}"

        desp = f"""- **趋势**: `{interval}` 转为{dir_short} (`EMA5/10` 差 `{sp_str}`)
- **收盘 / 均价**: `${close_disp}` / `${format_alert_price(entry_price)}` (`{pnl_pct:+.2f}%`)
- **时间**: {_short_beijing_time(close_time_str)}

[15m 图表]({tv_15m_link}) · [1h 图表]({tv_1h_link})
"""
        event = {
            "symbol": sym,
            "side": side,
            "interval": interval,
            "expected_dir": expected_dir,
            "actual_dir": actual_dir,
            "close_price": close_price,
            "pnl_pct": round(pnl_pct, 2),
        }
        pending_alerts.append((pos_key, title, desp, event))

    notified_keys: set[tuple[str, str]] = set()
    alerted: list[dict[str, Any]] = []
    for pos_key, title, desp, event in pending_alerts:
        if notifier.send_alert(title, desp):
            notified_keys.add(pos_key)
            alerted.append(event)
            logger.warning(
                f"{'🚨' if interval == '1h' else '⚠️'} 持仓 {event['symbol']} [{event['side']}] "
                f"{interval} 趋势非同向 ({event['actual_dir']}) 警报已发送！"
            )
        elif status is not None:
            status["had_error"] = True

    if newly_aligned_keys or recovered_keys or notified_keys:
        with pos_store.transaction():
            changed = False
            for p in pos_store.get_open_positions():
                p_key = (normalize_futures_symbol(p["symbol"]), normalize_position_side(p.get("side")))
                if p_key in newly_aligned_keys and not bool(p.get(aligned_key, False)):
                    p[aligned_key] = True
                    changed = True
                if p_key in notified_keys:
                    p[flag_key] = True
                    changed = True
                elif p_key in recovered_keys:
                    p[flag_key] = False
                    changed = True
            if changed:
                pos_store.save()

    return alerted


def check_feature_3_15m_reentry_warning(
    notifier: ServerChanNotifier,
    pos_store: PositionStore,
    layout_id: str = DEFAULT_TV_LAYOUT_ID,
    *,
    candle_cache: Optional[Dict[str, dict]] = None,
    status: Optional[Dict[str, Any]] = None,
    current_bucket: Optional[int] = None,
) -> List[dict]:
    """
    信号 B 对称持仓硬止损（15m 收盘重回趋势线内 · 破线硬止损警报）:
    在每个 15m 收盘后，对活跃持仓检验其绑定的防守线及 TV 15m 趋势线是否出现「严格穿越回线内」：
    - LONG 多单: 上根 15m 收盘 >= 趋势线，本根 15m 收盘 < 趋势线 → 🚨 15m 破线平多硬止损
    - SHORT 空单: 上根 15m 收盘 <= 趋势线，本根 15m 收盘 > 趋势线 → 🚨 15m 破线平空硬止损
    采用严格两根 K 线穿越校验，避免无关趋势线误报；1h 整点仍保留作为大周期双保险。
    """
    open_positions = [dict(p) for p in pos_store.get_open_positions()]
    if not open_positions:
        return []

    drawings_map: dict[str, Any] = {}
    try:
        drawings_map = tve.get_layout_drawings(layout_id, cache_ttl_sec=60.0)
    except (BinanceAPIError, tve.TradingViewError, TimeoutError, OSError) as e:
        logger.warning(f"15m 破线硬止损校验获取 TV 画线失败，仅校验已绑定趋势线: {e}")
        if status is not None:
            status["had_error"] = True

    symbols_to_fetch = [clean_symbol(pos["symbol"]) for pos in open_positions]
    candles_by_symbol = _fetch_closed_candles_batch(
        symbols_to_fetch,
        interval="15m",
        bucket_sec=900,
        candle_cache=candle_cache,
        status=status,
        current_bucket=current_bucket,
        error_label="15m 破线止损校验 K线",
    )

    pending_warnings: list[tuple[tuple[str, str], str, str, str, dict[str, Any]]] = []
    for pos in open_positions:
        sym = normalize_futures_symbol(pos["symbol"])
        side = normalize_position_side(pos.get("side"))
        sym_clean = clean_symbol(sym)
        candle = candles_by_symbol.get(sym_clean)
        if candle is None:
            continue
        prev_candle = candle.get("prev_candle")
        if not isinstance(prev_candle, Mapping):
            continue

        try:
            open_t = int(candle["open_time"])
            close_t = int(candle["close_time"])
            close_price = float(candle["close"])
            prev_open_t = int(prev_candle["open_time"])
            prev_close = float(prev_candle["close"])
        except (KeyError, TypeError, ValueError):
            continue

        candidate_lines: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        bound_line = pos.get("trendline")
        if isinstance(bound_line, dict) and bound_line.get("id"):
            lid = str(bound_line["id"])
            seen_ids.add(lid)
            candidate_lines.append(bound_line)
        for ln in drawings_map.get(sym_clean, []) or []:
            if not isinstance(ln, dict) or not ln.get("id"):
                continue
            lid = str(ln["id"])
            if lid in seen_ids:
                continue
            if is_valid_15m_trendline(ln, current_time=open_t):
                seen_ids.add(lid)
                candidate_lines.append(ln)

        if not candidate_lines:
            continue

        already_notified = set(str(k) for k in (pos.get("reentry_15m_notified_keys") or []))
        entry_price = float(pos["entry_price"])

        for line in candidate_lines:
            lid = str(line["id"])
            event_key = f"{lid}:{open_t}"
            if event_key in already_notified:
                continue
            try:
                p1 = float(line["p1"])
                t1 = int(line["t1"])
                p2 = float(line["p2"])
                t2 = int(line["t2"])
                line_now = calculate_log_resistance(p1, t1, p2, t2, open_t)
                line_prev = calculate_log_resistance(p1, t1, p2, t2, prev_open_t)
            except (KeyError, TypeError, ValueError):
                continue
            if line_now <= 0 or line_prev <= 0:
                continue

            if side == "LONG":
                crossed_back = prev_close >= line_prev and close_price < line_now
                breach_pct = (line_now - close_price) / line_now * 100.0
                pnl_pct = (close_price - entry_price) / entry_price * 100.0 if entry_price > 0 else 0.0
                close_cmd = "市价平多止损"
                close_title = "平多止损"
            else:
                crossed_back = prev_close <= line_prev and close_price > line_now
                breach_pct = (close_price - line_now) / line_now * 100.0
                pnl_pct = (entry_price - close_price) / entry_price * 100.0 if entry_price > 0 else 0.0
                close_cmd = "市价平空止损"
                close_title = "平空止损"

            if not crossed_back:
                continue

            iv_label = get_trendline_interval_label(line)
            iv_disp = "1D" if iv_label in ("1d", "d") else iv_label
            close_time_str = get_beijing_time_str(float(close_t))
            tv_15m_link = build_tv_chart_link(layout_id, sym, interval="15")
            tv_1h_link = build_tv_chart_link(layout_id, sym, interval="60")
            coin_side = _short_coin_side(sym, side)
            close_disp = format_alert_price(close_price)
            title = f"🚨 {coin_side} {iv_disp}破线{close_title} ${close_disp}"
            desp = f"""- **操作**: **{close_cmd}** · 收回 `{iv_disp}` 线内 (`{breach_pct:.2f}%`)
- **收盘 / 线位**: `${close_disp}` / `${format_alert_price(line_now)}`
- **均价 / 盈亏**: `${format_alert_price(entry_price)}` (`{pnl_pct:+.2f}%`)
- **时间**: {_short_beijing_time(close_time_str)}

[15m 图表]({tv_15m_link}) · [1h 图表]({tv_1h_link})
"""
            event = {
                "symbol": sym,
                "side": side,
                "trendline_id": lid,
                "line_price": line_now,
                "close_price": close_price,
                "breach_pct": round(breach_pct, 2),
                "pnl_pct": round(pnl_pct, 2),
            }
            pending_warnings.append(((sym, side), event_key, title, desp, event))
            break  # At most one 15m stop-loss alert per position per 15m bar

    sent_keys: list[tuple[tuple[str, str], str]] = []
    alerted: list[dict[str, Any]] = []
    for pos_key, event_key, title, desp, event in pending_warnings:
        if notifier.send_alert(title, desp):
            sent_keys.append((pos_key, event_key))
            alerted.append(event)
            logger.warning(
                f"🚨 持仓 {event['symbol']} [{event['side']}] 15m 收盘重回趋势线内 (TL#{event['trendline_id']}) 硬止损警报已发送！"
            )
        elif status is not None:
            status["had_error"] = True

    if sent_keys:
        with pos_store.transaction():
            for p in pos_store.get_open_positions():
                p_key = (normalize_futures_symbol(p["symbol"]), normalize_position_side(p.get("side")))
                matched_keys = [ek for pk, ek in sent_keys if pk == p_key]
                if matched_keys:
                    keys_list = list(p.get("reentry_15m_notified_keys") or [])
                    for ek in matched_keys:
                        if ek not in keys_list:
                            keys_list.append(ek)
                    p["reentry_15m_notified_keys"] = keys_list[-20:]
            pos_store.save()

    return alerted


def check_feature_3_stop_loss(
    notifier: ServerChanNotifier,
    pos_store: PositionStore,
    layout_id: str = DEFAULT_TV_LAYOUT_ID,
    *,
    retry_only: bool = False,
    candle_cache: Optional[Dict[str, dict]] = None,
    status: Optional[Dict[str, Any]] = None,
    current_bucket: Optional[int] = None,
) -> List[dict]:
    """
    Feature 3 (1h 持仓破线双向风控止损):
    在每个 1h K 线收盘后校验收盘价是否有效跌破/上穿趋势线：
    - 趋势线优先绑定有效 1h 防守线，未补画 1h 线前自动回退 15m 入场线兜底，检测到新 1h 线时自动升级。
    - LONG 多单: 1h 收盘价 < 趋势线投影价 -> 触发紧急平多止损预警。
    - SHORT 空单: 1h 收盘价 > 趋势线投影价 -> 触发紧急平空止损预警。
    """
    open_positions = [dict(p) for p in pos_store.get_open_positions()]
    if not open_positions:
        return []

    eligible = [p for p in open_positions if not p.get("stop_loss_notified", False)]
    if retry_only:
        eligible = [p for p in eligible if p.get("pending_stop_loss_candle") is not None]
    if not eligible:
        return []

    drawings_map: dict[str, Any] = {}
    candles_by_symbol: dict[str, dict[str, Any]] = {}
    if not retry_only:
        needs_tv = any(p.get("pending_stop_loss_candle") is None for p in eligible)
        if needs_tv:
            try:
                drawings_map = tve.get_layout_drawings(layout_id, cache_ttl_sec=60.0)
            except (BinanceAPIError, tve.TradingViewError, TimeoutError, OSError) as e:
                logger.warning(f"获取 TV 画线失败，仅校验已缓存趋势线的持仓: {e}")
                if status is not None:
                    status["had_error"] = True

        symbols_to_fetch = [
            clean_symbol(pos["symbol"])
            for pos in eligible
            if pos.get("pending_stop_loss_candle") is None
        ]
        if symbols_to_fetch:
            candles_by_symbol = _fetch_closed_candles_batch(
                symbols_to_fetch,
                interval="1h",
                bucket_sec=3600,
                candle_cache=candle_cache,
                status=status,
                current_bucket=current_bucket,
                error_label="止损校验 1h K线",
            )

    matched_trendlines: dict[tuple[str, str], dict[str, Any]] = {}
    triggered_alerts: list[tuple[str, str, dict[str, Any], float, str, str]] = []

    for pos in eligible:
        sym = pos["symbol"]
        side = normalize_position_side(pos.get("side"))
        pos_key = (sym, side)
        sym_clean = clean_symbol(sym)
        pending_candle = pos.get("pending_stop_loss_candle")
        candle = pending_candle if pending_candle is not None else candles_by_symbol.get(sym_clean)
        if candle is None:
            continue

        try:
            close_time = int(candle["close_time"])
            candle_open_time = int(candle["open_time"])
            close_price = float(candle["close"])
        except (KeyError, TypeError, ValueError) as e:
            logger.warning(f"跳过 {sym} [{side}] 缺失关键时间/收盘价字段的 1h K线: {e}")
            if status is not None:
                status["had_error"] = True
            continue

        entry_price = float(pos["entry_price"])
        amount_val = _parse_optional_finite_float(pos["amount"])
        if amount_val is None or amount_val < 0:
            raise ValueError(f"持仓 {sym} [{side}] amount={pos['amount']!r} 非法")

        line = pos.get("trendline")
        if drawings_map:
            matched = drawings_map.get(sym_clean)
            if matched:
                reconciled, tl_changed = bpc.reconcile_position_trendline(
                    line,
                    matched,
                    side=side,
                    current_time=candle_open_time,
                    reference_price=entry_price if entry_price > 0 else close_price,
                )
                if tl_changed and reconciled is not None:
                    line = reconciled
                    matched_trendlines[pos_key] = reconciled

        if not line:
            continue

        try:
            p1_price = float(line["p1"])
            p1_time = int(line["t1"])
            p2_price = float(line["p2"])
            p2_time = int(line["t2"])
            line_price = calculate_log_resistance(p1_price, p1_time, p2_price, p2_time, candle_open_time)
        except (KeyError, TypeError, ValueError) as e:
            logger.error(f"跳过 {sym} [{side}] 无效止损趋势线: {e}")
            continue

        if line_price <= 0:
            continue

        if side == "LONG":
            if close_price >= line_price:
                continue
            breach_pct = (line_price - close_price) / line_price * 100.0
            pnl_pct = (close_price - entry_price) / entry_price * 100.0 if entry_price > 0 else 0.0
            close_cmd = "平多止损"
        else:
            if close_price <= line_price:
                continue
            breach_pct = (close_price - line_price) / line_price * 100.0
            pnl_pct = (entry_price - close_price) / entry_price * 100.0 if entry_price > 0 else 0.0
            close_cmd = "平空止损"

        if entry_price <= 0:
            logger.error(f"持仓 {sym} [{side}] entry_price={entry_price} 非法，跳过破线止损计算")
            continue

        line_iv_label = get_trendline_interval_label(line)
        line_source_desc = "1h 趋势防守线" if line_iv_label == "1h" else f"回退 {line_iv_label} 入场趋势线"
        tv_link = build_tv_chart_link(layout_id, sym_clean, interval="60")
        coin_side = _short_coin_side(sym, side)
        close_disp = format_alert_price(close_price)

        title = f"🚨 {coin_side} 1h破线{close_cmd} ${close_disp}"
        desp = f"""- **1h 收盘 / 线位**: `${close_disp}` / `${format_alert_price(line_price)}` (`{breach_pct:.2f}%` · {line_source_desc})
- **均价 / 盈亏**: `${format_alert_price(entry_price)}` (`{pnl_pct:+.2f}%` · 数量 `{amount_val}`)
- **时间**: {_short_beijing_time(get_beijing_time_str(close_time))}

[1h 图表]({tv_link})
"""
        triggered_alerts.append((sym, side, candle, close_price, title, desp))

    if matched_trendlines or triggered_alerts:
        triggered_candles = {(sym, side): candle for sym, side, candle, _, _, _ in triggered_alerts}
        with pos_store.transaction():
            dirty = False
            for pos in pos_store.get_open_positions():
                p_key = (pos["symbol"], normalize_position_side(pos.get("side")))
                if p_key in matched_trendlines:
                    pos["trendline"] = matched_trendlines[p_key]
                    dirty = True
                if p_key in triggered_candles and not pos.get("stop_loss_notified", False):
                    if "pending_stop_loss_candle" not in pos:
                        pos["pending_stop_loss_candle"] = triggered_candles[p_key]
                        dirty = True
            if dirty:
                pos_store.save()

    succeeded: list[tuple[str, str, float]] = []
    for sym, side, _candle, close_price, title, desp in triggered_alerts:
        if notifier.send_alert(title, desp):
            succeeded.append((sym, side, close_price))
        else:
            if status is not None:
                status["had_error"] = True

    if not succeeded:
        return []

    stop_loss_alerts: list[dict[str, Any]] = []
    with pos_store.transaction():
        dirty = False
        for sym, side, close_price in succeeded:
            pos = next(
                (
                    p for p in pos_store.get_open_positions()
                    if p["symbol"] == sym and normalize_position_side(p.get("side")) == side
                ),
                None,
            )
            if pos is None:
                continue
            pos.pop("pending_stop_loss_candle", None)
            pos["stop_loss_notified"] = True
            if pos.get("source") != "BINANCE_SYNC":
                closed_pos = pos_store.close_position(
                    sym,
                    reason="STOP_LOSS_TRIGGERED",
                    exit_price=close_price,
                    side=side,
                )
                if closed_pos is None:
                    raise RuntimeError(f"Position {sym} [{side}] disappeared before close_position")
                stop_loss_alerts.append(closed_pos)
            else:
                dirty = True
                stop_loss_alerts.append(pos)
            logger.warning(f"🚨 标的 {sym} [{side}] 1h 破线止损警报已发送！")
        if dirty:
            pos_store.save()

    return stop_loss_alerts


def check_feature_4_trailing_stops(
    notifier: ServerChanNotifier,
    pos_store: PositionStore,
    activation_pct: Optional[float] = None,
    lock_pct: Optional[float] = None,
    price_cache: Optional[Dict[str, float]] = None,
    *,
    atr_cfg: Optional[Mapping[str, float]] = None,
    atr_fetcher: Optional[Callable[[str], tuple[float, float]]] = None,
) -> List[dict]:
    """
    Feature 4 (多空对称 1h ATR 动态移动保本锁利):
    1. 批量获取币安实时最新成交价，对称追踪 LONG 最高价 (`highest_price`) 与 SHORT 最低价 (`lowest_price`)。
    2. 优先使用每笔持仓入场锁定的 `trailing_activation_pct` / `trailing_lock_pct`（由开仓时 1h ATR(14)% 自动计算）；
       若持仓尚未绑定 ATR 基准且未显式传入固定覆盖值，则自动拉取 1h ATR(14) 补齐并持久化。
    3. 当配置 `atr_trail_step_mult > 0` 时，激活保本后锁利价随极值按 `best_price ∓ step_mult * entry_atr_1h` 单向推进。
    """
    initial_open = pos_store.get_open_positions()
    if not initial_open:
        return []

    resolved_atr_cfg = dict(atr_cfg) if atr_cfg is not None else get_atr_trailing_config()
    trail_step_mult = float(resolved_atr_cfg.get("atr_trail_step_mult", 0.0))

    resolved_prices: dict[str, float] = dict(price_cache) if price_cache else {}
    missing_syms = [
        clean_symbol(p["symbol"])
        for p in initial_open
        if not resolved_prices.get(p["symbol"]) and not resolved_prices.get(clean_symbol(p["symbol"]))
    ]
    if missing_syms:
        try:
            fetched = fetch_ticker_prices(missing_syms)
            resolved_prices.update(fetched)
        except BinanceAPIError as e:
            logger.warning(f"批量获取移动保本实时价格失败: {e}")

    # Pre-fetch missing ATR outside SQLite write transaction when dynamic ATR mode applies
    atr_backfill: dict[str, tuple[float, float, float, float]] = {}
    if activation_pct is None or lock_pct is None:
        atr_period = int(resolved_atr_cfg["atr_period"])
        for p in initial_open:
            if p.get("trailing_activation_pct") is not None and p.get("trailing_lock_pct") is not None:
                continue
            sym_clean = clean_symbol(p["symbol"])
            if sym_clean in atr_backfill:
                continue
            try:
                atr_val, atr_pct = (
                    atr_fetcher(sym_clean)
                    if atr_fetcher is not None
                    else scanner.fetch_symbol_atr_1h(sym_clean, period=atr_period)
                )
                act_v, lock_v = compute_atr_trailing_params(atr_pct, resolved_atr_cfg)
                atr_backfill[sym_clean] = (atr_val, atr_pct, act_v, lock_v)
            except (BinanceAPIError, ValueError, TimeoutError, OSError) as exc:
                logger.warning(f"回填 {sym_clean} 1h ATR 保本参数失败: {exc}")

    if not resolved_prices and not any(
        "pending_trailing_activation_price" in p or "pending_profit_lock_price" in p
        for p in initial_open
    ):
        return []

    activation_alerts: list[tuple[str, str, float, str, str]] = []
    profit_lock_alerts: list[tuple[str, str, float, float, str, str]] = []

    with pos_store.transaction():
        open_positions = pos_store.get_open_positions()
        if not open_positions:
            return []

        dirty = False
        for pos in open_positions:
            sym = pos["symbol"]
            side = normalize_position_side(pos.get("side"))
            sym_clean = clean_symbol(sym)
            raw_curr = resolved_prices.get(sym)
            if raw_curr is None:
                raw_curr = resolved_prices.get(sym_clean)
            curr_price = _parse_optional_finite_float(raw_curr)
            if curr_price is not None and curr_price <= 0:
                raise ValueError(f"Invalid ticker price for {sym}: {curr_price}")
            if curr_price is None and not (
                "pending_trailing_activation_price" in pos or "pending_profit_lock_price" in pos
            ):
                continue

            entry_price = float(pos["entry_price"])
            if entry_price <= 0:
                logger.error(f"持仓 {sym} [{side}] entry_price={entry_price} 非法，跳过移动保本计算")
                continue

            # Resolve effective activation_pct & lock_pct for this position
            pos_act = _parse_optional_finite_float(pos.get("trailing_activation_pct"))
            pos_lock = _parse_optional_finite_float(pos.get("trailing_lock_pct"))
            if (pos_act is None or pos_lock is None) and sym_clean in atr_backfill:
                atr_v, atr_p, act_v, lock_v = atr_backfill[sym_clean]
                pos["entry_atr_1h"] = atr_v
                pos["entry_atr_1h_pct"] = atr_p
                pos["trailing_activation_pct"] = act_v
                pos["trailing_lock_pct"] = lock_v
                pos["trailing_mode"] = "ATR"
                pos_act, pos_lock = act_v, lock_v
                dirty = True

            eff_act_pct = pos_act if pos_act is not None else activation_pct
            eff_lock_pct = pos_lock if pos_lock is not None else lock_pct
            if eff_act_pct is None or eff_lock_pct is None:
                continue

            raw_highest = pos.get("highest_price")
            prev_highest = entry_price if raw_highest is None else float(raw_highest)
            if not math.isfinite(prev_highest) or prev_highest <= 0:
                raise ValueError(f"Invalid highest_price for {sym}: {raw_highest!r}")

            raw_lowest = pos.get("lowest_price")
            prev_lowest = entry_price if raw_lowest is None else float(raw_lowest)
            if not math.isfinite(prev_lowest) or prev_lowest <= 0:
                raise ValueError(f"Invalid lowest_price for {sym}: {raw_lowest!r}")

            direction_sign = 1.0 if side == "LONG" else -1.0
            if curr_price is not None:
                highest_price = max(prev_highest, curr_price)
                lowest_price = min(prev_lowest, curr_price)
                new_pnl_pct = round(((curr_price - entry_price) * direction_sign / entry_price) * 100.0, 2)
                if (
                    highest_price != pos.get("highest_price")
                    or lowest_price != pos.get("lowest_price")
                    or curr_price != pos.get("current_price")
                    or new_pnl_pct != pos.get("pnl_pct")
                ):
                    pos["highest_price"] = highest_price
                    pos["lowest_price"] = lowest_price
                    pos["current_price"] = curr_price
                    pos["pnl_pct"] = new_pnl_pct
                    dirty = True
            else:
                highest_price = prev_highest
                lowest_price = prev_lowest

            if side == "LONG":
                target_activation_price = entry_price * (1.0 + eff_act_pct / 100.0)
                should_activate = curr_price is not None and curr_price >= target_activation_price
                base_lock_price = entry_price * (1.0 + eff_lock_pct / 100.0)
            else:
                target_activation_price = entry_price * (1.0 - eff_act_pct / 100.0)
                should_activate = curr_price is not None and curr_price <= target_activation_price
                base_lock_price = entry_price * (1.0 - eff_lock_pct / 100.0)

            if not pos.get("trailing_stop_triggered", False) and should_activate:
                pos["trailing_stop_triggered"] = True
                pos["trailing_stop_price"] = _round_stop_price(base_lock_price)
                pos["trailing_stop_activated_at"] = get_beijing_time_str()
                pos["pending_trailing_activation_price"] = curr_price
                dirty = True

            # Optional second-stage ATR Chandelier trailing ratchet after activation
            entry_atr_val = _parse_optional_finite_float(pos.get("entry_atr_1h"))
            if (
                pos.get("trailing_stop_triggered", False)
                and not pos.get("profit_lock_notified", False)
                and trail_step_mult > 0
                and entry_atr_val is not None
                and entry_atr_val > 0
                and pos.get("trailing_stop_price") is not None
            ):
                cur_lock = float(pos["trailing_stop_price"])
                if side == "LONG":
                    ratchet = highest_price - trail_step_mult * entry_atr_val
                    if ratchet > cur_lock:
                        pos["trailing_stop_price"] = _round_stop_price(ratchet)
                        dirty = True
                else:
                    ratchet = lowest_price + trail_step_mult * entry_atr_val
                    if ratchet < cur_lock and ratchet > 0:
                        pos["trailing_stop_price"] = _round_stop_price(ratchet)
                        dirty = True

            needs_activation = "pending_trailing_activation_price" in pos
            needs_profit_lock = (
                pos.get("trailing_stop_triggered", False) and not pos.get("profit_lock_notified", False)
            )
            lock_price: Optional[float] = None
            if needs_activation or needs_profit_lock:
                raw_lock = pos["trailing_stop_price"] if "trailing_stop_price" in pos else None
                lock_price = _parse_optional_finite_float(raw_lock)
                if lock_price is None or lock_price <= 0:
                    raise ValueError(
                        f"持仓 {sym} [{side}] 已触发移动保本但缺失有效的 trailing_stop_price: {raw_lock!r}"
                    )

            atr_pct_disp = _parse_optional_finite_float(pos.get("entry_atr_1h_pct"))
            atr_note = f" (1h ATR {atr_pct_disp:.2f}%)" if atr_pct_disp is not None else ""
            best_label = f"最高 `${format_alert_price(highest_price)}`" if side == "LONG" else f"最低 `${format_alert_price(lowest_price)}`"

            coin_side = _short_coin_side(sym, side)
            if needs_activation:
                assert lock_price is not None
                activation_price = float(pos["pending_trailing_activation_price"])
                activation_gain = ((activation_price - entry_price) * direction_sign / entry_price) * 100.0
                title = f"🎯 {coin_side} 保本激活锁+{eff_lock_pct:.2f}%"
                desp = f"""- **均价 / 现价**: `${format_alert_price(entry_price)}` / `${format_alert_price(activation_price)}` (`+{activation_gain:.2f}%` · {best_label})
- **保本触发线**: `${format_alert_price(lock_price)}` (`+{eff_lock_pct:.2f}%`{atr_note})
- **时间**: {_short_beijing_time(get_beijing_time_str())}
"""
                activation_alerts.append((sym, side, lock_price, title, desp))

            if needs_profit_lock:
                assert lock_price is not None
                hit_lock = (
                    curr_price is not None
                    and ((side == "LONG" and curr_price <= lock_price) or (side == "SHORT" and curr_price >= lock_price))
                )
                if "pending_profit_lock_price" in pos or hit_lock:
                    if "pending_profit_lock_price" not in pos:
                        assert curr_price is not None
                        pos["pending_profit_lock_price"] = curr_price
                        dirty = True
                    trigger_price = float(pos["pending_profit_lock_price"])
                    trigger_pct = ((trigger_price - entry_price) * direction_sign / entry_price) * 100.0
                    close_action = "平多" if side == "LONG" else "平空"

                    title = f"🔔 {coin_side} 保本{close_action} ${format_alert_price(trigger_price)}"
                    desp = f"""- **触发价 / 锁利线**: `${format_alert_price(trigger_price)}` / `${format_alert_price(lock_price)}` (`+{eff_lock_pct:.2f}%`{atr_note})
- **均价 / 收益**: `${format_alert_price(entry_price)}` (`{trigger_pct:+.2f}%`)
- **时间**: {_short_beijing_time(get_beijing_time_str())}
"""
                    profit_lock_alerts.append((sym, side, trigger_price, lock_price, title, desp))

        if dirty:
            pos_store.save()

    activated_items: list[tuple[str, str, float]] = []
    for sym, side, lock_price, title, desp in activation_alerts:
        if notifier.send_alert(title, desp):
            activated_items.append((sym, side, lock_price))

    exited_items: list[tuple[str, str, float, float]] = []
    for sym, side, trigger_price, lock_price, title, desp in profit_lock_alerts:
        if notifier.send_alert(title, desp):
            exited_items.append((sym, side, trigger_price, lock_price))

    if not activated_items and not exited_items:
        return []

    events: list[dict[str, Any]] = []
    with pos_store.transaction():
        dirty = False
        for sym, side, lock_price in activated_items:
            pos = next(
                (
                    p for p in pos_store.get_open_positions()
                    if p["symbol"] == sym and normalize_position_side(p.get("side")) == side
                ),
                None,
            )
            if pos is None:
                continue
            if "pending_trailing_activation_price" in pos:
                del pos["pending_trailing_activation_price"]
                dirty = True
            events.append({"type": "TRAILING_ACTIVATED", "pos": dict(pos)})
            logger.info(f"🎯 {sym} [{side}] 已发送 ATR 移动保本激活通知: {lock_price}")

        for sym, side, trigger_price, lock_price in exited_items:
            pos = next(
                (
                    p for p in pos_store.get_open_positions()
                    if p["symbol"] == sym and normalize_position_side(p.get("side")) == side
                ),
                None,
            )
            if pos is None:
                continue
            pos.pop("pending_profit_lock_price", None)
            pos["profit_lock_notified"] = True
            if pos.get("source") != "BINANCE_SYNC":
                closed_pos = pos_store.close_position(
                    sym,
                    reason="PROFIT_LOCKED",
                    exit_price=trigger_price,
                    side=side,
                )
                if closed_pos is None:
                    raise RuntimeError(f"Position {sym} [{side}] disappeared before close_position")
                events.append({"type": "PROFIT_LOCK_EXIT", "pos": closed_pos})
            else:
                dirty = True
                events.append({"type": "PROFIT_LOCK_EXIT", "pos": pos})
            logger.info(f"🔔 {sym} [{side}] 触及移动保本线 {lock_price}，已通知平仓锁利离场！")

        if dirty:
            pos_store.save()

    return events


def check_position_15m_ema10_pullback(
    notifier: ServerChanNotifier,
    pos_store: PositionStore,
    layout_id: str = DEFAULT_TV_LAYOUT_ID,
    *,
    now_ts: Optional[float] = None,
    tf_trend_cache: Optional[Dict[tuple[str, str], dict[str, Any]]] = None,
    price_cache: Optional[Dict[str, float]] = None,
    candle_fetcher: Optional[Callable[[str, str, int], list[dict]]] = None,
) -> List[dict]:
    """
    持仓盘中触及 15m EMA10 顺势加仓提醒（多空对称 · 每 10s 实时巡检）:
    1. 仅对当前活跃持仓且未触发破线硬止损、距离上次加仓提醒 >= 30 分钟的标的生效。
    2. 复用已收盘 15m K 线 EMA(5/10) 与实时成交价递推盘中 live EMA5 / live EMA10。
    3. 当 15m EMA(5/10) 仍保持持仓同向排列、上一根 15m 收盘未破 EMA10，且实时价格盘中进入
       live EMA10 触线带（LONG <= +0.05%~-1.0%；SHORT >= -0.05%~+1.0%）时立即推送加仓提醒。
    """
    initial_open = [dict(p) for p in pos_store.get_open_positions()]
    if not initial_open:
        return []

    eval_ts = float(now_ts) if now_ts is not None else time.time()
    bucket_15m = int(eval_ts // 900) * 900

    eligible: list[dict[str, Any]] = []
    for pos in initial_open:
        if pos.get("stop_loss_notified"):
            continue
        last_bucket = pos.get("ema10_pullback_last_bucket")
        if last_bucket is not None and (bucket_15m - int(last_bucket)) < _EMA10_PULLBACK_COOLDOWN_SEC:
            continue
        eligible.append(pos)

    if not eligible:
        return []

    cache = tf_trend_cache if tf_trend_cache is not None else {}
    fetch_candles = _build_parallel_candle_fetcher(
        [(normalize_futures_symbol(p["symbol"]), "15m", bucket_15m) for p in eligible],
        cache,
        candle_fetcher,
    )

    trend_by_sym: dict[str, dict[str, Any]] = {}
    for pos in eligible:
        sym = normalize_futures_symbol(pos["symbol"])
        if not sym or sym in trend_by_sym:
            continue
        entry = _get_cached_tf_trend_entry(
            sym,
            "15m",
            900,
            bucket_15m,
            cache,
            fetch_candles,
            error_label=f"15m EMA10 回踩检测拉取 {sym} K线失败",
        )
        if entry is not None:
            trend_by_sym[sym] = entry

    if not trend_by_sym:
        return []

    resolved_prices: dict[str, float] = dict(price_cache) if price_cache else {}
    missing_syms = [
        clean_symbol(p["symbol"])
        for p in eligible
        if normalize_futures_symbol(p["symbol"]) in trend_by_sym
        and not resolved_prices.get(p["symbol"])
        and not resolved_prices.get(clean_symbol(p["symbol"]))
    ]
    if missing_syms:
        try:
            resolved_prices.update(fetch_ticker_prices(missing_syms))
        except BinanceAPIError as e:
            logger.warning(f"15m EMA10 回踩检测获取实时行情失败: {e}")

    if not resolved_prices:
        return []

    alpha_5 = 2.0 / 6.0
    alpha_10 = 2.0 / 11.0
    pending_alerts: list[tuple[tuple[str, str], str, str, dict[str, Any]]] = []

    for pos in eligible:
        sym = normalize_futures_symbol(pos["symbol"])
        side = normalize_position_side(pos.get("side"))
        sym_clean = clean_symbol(sym)
        tf_info = trend_by_sym.get(sym)
        if tf_info is None:
            continue

        prev_ema5 = _parse_optional_finite_float(tf_info.get("ema5"))
        prev_ema10 = _parse_optional_finite_float(tf_info.get("ema10"))
        prev_close = _parse_optional_finite_float(tf_info.get("close"))
        if (
            prev_ema5 is None
            or prev_ema10 is None
            or prev_close is None
            or prev_ema10 <= 0
        ):
            continue

        raw_curr = resolved_prices.get(sym)
        if raw_curr is None:
            raw_curr = resolved_prices.get(sym_clean)
        curr_price = _parse_optional_finite_float(raw_curr)
        if curr_price is None or curr_price <= 0:
            continue

        dir_sign = 1.0 if side == "LONG" else -1.0
        if (prev_ema5 - prev_ema10) * dir_sign <= 0:
            continue
        prev_close_side = ((prev_close - prev_ema10) / prev_ema10) * dir_sign
        if prev_close_side < _EMA10_PULLBACK_MIN_PREV_CLOSE_SIDE:
            continue

        live_ema5 = curr_price * alpha_5 + prev_ema5 * (1.0 - alpha_5)
        live_ema10 = curr_price * alpha_10 + prev_ema10 * (1.0 - alpha_10)
        if live_ema10 <= 0 or (live_ema5 - live_ema10) * dir_sign <= 0:
            continue

        dist_signed = ((curr_price - live_ema10) / live_ema10) * dir_sign
        if not (-_EMA10_PULLBACK_MAX_OVERSHOOT <= dist_signed <= _EMA10_PULLBACK_TOUCH_TOLERANCE):
            continue

        last_entry_price, last_entry_pnl_pct = _compute_last_entry_profit_pct(pos, curr_price, side)
        if last_entry_pnl_pct < _SCALE_IN_MIN_PROFIT_PCT:
            logger.debug(
                f"⏭️ 跳过 {sym} [{side}] 15m EMA10 加仓提醒: 距上次开仓(${format_alert_price(last_entry_price)}) "
                f"浮盈 {last_entry_pnl_pct:+.2f}% < +{_SCALE_IN_MIN_PROFIT_PCT:.1f}%"
            )
            continue

        entry_price = float(pos["entry_price"])
        pnl_pct = ((curr_price - entry_price) * dir_sign / entry_price) * 100.0 if entry_price > 0 else 0.0
        dist_raw_pct = ((curr_price - live_ema10) / live_ema10) * 100.0
        add_count_next = int(pos.get("ema10_pullback_count") or 0) + 1
        tv_15m_link = build_tv_chart_link(layout_id, sym, interval="15")
        tv_1h_link = build_tv_chart_link(layout_id, sym, interval="60")

        coin_side = _short_coin_side(sym, side)
        curr_disp = format_alert_price(curr_price)
        has_distinct_last = abs(last_entry_price - entry_price) / max(abs(entry_price), 1e-12) > 1e-5
        if has_distinct_last:
            cost_line = (
                f"- **上次开仓 / 均价**: `${format_alert_price(last_entry_price)}` (`{last_entry_pnl_pct:+.2f}%`) / "
                f"`${format_alert_price(entry_price)}` (`{pnl_pct:+.2f}%`) · 第 `{add_count_next}` 次"
            )
        else:
            cost_line = f"- **开仓均价**: `${format_alert_price(entry_price)}` (`{pnl_pct:+.2f}%`) · 第 `{add_count_next}` 次"

        title = f"⚡ {coin_side} EMA10加仓 ${curr_disp}"
        desp = f"""- **现价 / 15m EMA10**: `${curr_disp}` / `${format_alert_price(live_ema10)}` (`{dist_raw_pct:+.2f}%`)
{cost_line}
- **时间**: {_short_beijing_time(get_beijing_time_str(eval_ts))}

[15m 图表]({tv_15m_link}) · [1h 图表]({tv_1h_link})
"""
        event = {
            "symbol": sym,
            "side": side,
            "curr_price": curr_price,
            "live_ema10": round(live_ema10, 8),
            "live_ema5": round(live_ema5, 8),
            "dist_pct": round(dist_raw_pct, 3),
            "pnl_pct": round(pnl_pct, 2),
            "bucket_15m": bucket_15m,
            "pullback_count": add_count_next,
        }
        pending_alerts.append(((sym, side), title, desp, event))

    notified_keys: set[tuple[str, str]] = set()
    alerted: list[dict[str, Any]] = []
    for pos_key, title, desp, event in pending_alerts:
        if notifier.send_alert(title, desp):
            notified_keys.add(pos_key)
            alerted.append(event)
            logger.info(
                f"⚡ {event['symbol']} [{event['side']}] 盘中触及 15m EMA10 (${format_alert_price(event['live_ema10'])}) "
                f"顺势加仓提醒已发送 (第 {event['pullback_count']} 次)！"
            )

    if notified_keys:
        with pos_store.transaction():
            dirty = False
            for p in pos_store.get_open_positions():
                p_key = (normalize_futures_symbol(p["symbol"]), normalize_position_side(p.get("side")))
                if p_key in notified_keys:
                    p["ema10_pullback_last_bucket"] = bucket_15m
                    p["ema10_pullback_count"] = int(p.get("ema10_pullback_count") or 0) + 1
                    dirty = True
            if dirty:
                pos_store.save()

    return alerted


def check_position_1m_ema_cross_take_profit(
    notifier: ServerChanNotifier,
    pos_store: PositionStore,
    layout_id: str = DEFAULT_TV_LAYOUT_ID,
    *,
    now_ts: Optional[float] = None,
    candle_fetcher: Optional[Callable[[str, str, int], list[dict]]] = None,
    status: Optional[Dict[str, Any]] = None,
) -> List[dict]:
    """
    持仓 1m EMA(5/10) 反向交叉止盈提醒（开关触发 · 每 1m 收盘检查）:
    仅当持仓开启了 `ema_1m_cross_watch = True` 时生效：
    - LONG 多单: 上根 1m 收盘 EMA5 >= EMA10，本根 1m 收盘 EMA5 < EMA10（死叉）→ 推送平多止盈提醒
    - SHORT 空单: 上根 1m 收盘 EMA5 <= EMA10，本根 1m 收盘 EMA5 > EMA10（金叉）→ 推送平空止盈提醒
    推送成功后自动复位开关 (`ema_1m_cross_watch = False`)，避免 1m 震荡反复刷屏。
    """
    armed = [
        dict(p)
        for p in pos_store.get_open_positions()
        if bool(p.get("ema_1m_cross_watch"))
    ]
    if not armed:
        return []

    fetch_candles = (
        candle_fetcher
        if candle_fetcher is not None
        else (lambda s, iv, lim: get_closed_candles(s, interval=iv, limit=lim, allow_empty=False))
    )

    series_by_sym: dict[str, tuple[list[dict], list[tuple[str, Optional[float], Optional[float], Optional[float]]]]] = {}
    for pos in armed:
        sym = normalize_futures_symbol(pos["symbol"])
        if not sym or sym in series_by_sym:
            continue
        try:
            bars = fetch_candles(sym, "1m", _FIVE_TF_KLINE_LIMIT)
        except (BinanceAPIError, HttpError, TimeoutError, OSError) as e:
            logger.warning(f"1m EMA 交叉止盈拉取 {sym} K线失败: {e}")
            if status is not None:
                status["had_error"] = True
            continue
        if not bars or len(bars) < 11:
            continue
        series = scanner.evaluate_timeframe_trend_series(bars, fast=5, slow=10, neutral_band_pct=0.03)
        series_by_sym[sym] = (bars, series)

    if not series_by_sym:
        return []

    eval_ts = float(now_ts) if now_ts is not None else time.time()
    pending_alerts: list[tuple[tuple[str, str], str, str, dict[str, Any]]] = []

    for pos in armed:
        sym = normalize_futures_symbol(pos["symbol"])
        side = normalize_position_side(pos.get("side"))
        pair = series_by_sym.get(sym)
        if pair is None:
            continue
        bars, series = pair
        if len(series) < 2:
            continue

        _, prev_ema5, prev_ema10, _ = series[-2]
        _, curr_ema5, curr_ema10, _ = series[-1]
        if (
            prev_ema5 is None
            or prev_ema10 is None
            or curr_ema5 is None
            or curr_ema10 is None
            or prev_ema10 <= 0
            or curr_ema10 <= 0
        ):
            continue

        last_bar = bars[-1]
        curr_open_t = int(last_bar["open_time"])
        curr_close_t = int(last_bar["close_time"])
        curr_close = float(last_bar["close"])

        since_raw = pos.get("ema_1m_cross_watch_since")
        if since_raw is not None and curr_close_t < int(since_raw):
            continue

        dir_sign = 1.0 if side == "LONG" else -1.0
        prev_aligned = (prev_ema5 - prev_ema10) * dir_sign >= 0
        curr_crossed = (curr_ema5 - curr_ema10) * dir_sign < 0
        if not (prev_aligned and curr_crossed):
            continue

        entry_price = float(pos["entry_price"])
        pnl_pct = ((curr_close - entry_price) * dir_sign / entry_price) * 100.0 if entry_price > 0 else 0.0
        spread_pct = ((curr_ema5 - curr_ema10) / curr_ema10) * 100.0
        cross_short = "1m金叉" if side == "SHORT" else "1m死叉"
        action_hint = "平空止盈" if side == "SHORT" else "平多止盈"
        tv_15m_link = build_tv_chart_link(layout_id, sym, interval="15")
        tv_1h_link = build_tv_chart_link(layout_id, sym, interval="60")
        coin_side = _short_coin_side(sym, side)
        close_disp = format_alert_price(curr_close)

        title = f"✂️ {coin_side} {cross_short}{action_hint} ${close_disp}"
        desp = f"""- **1m EMA5 / EMA10**: `{format_alert_price(curr_ema5)}` / `{format_alert_price(curr_ema10)}` (`{spread_pct:+.3f}%`)
- **1m 收盘 / 均价**: `${close_disp}` / `${format_alert_price(entry_price)}` (`{pnl_pct:+.2f}%`)
- **时间**: {_short_beijing_time(get_beijing_time_str(float(curr_close_t)))}（止盈开关已自动复位）

[15m 图表]({tv_15m_link}) · [1h 图表]({tv_1h_link})
"""
        event = {
            "symbol": sym,
            "side": side,
            "prev_ema5": prev_ema5,
            "prev_ema10": prev_ema10,
            "curr_ema5": curr_ema5,
            "curr_ema10": curr_ema10,
            "close_price": curr_close,
            "pnl_pct": round(pnl_pct, 2),
            "open_time": curr_open_t,
            "close_time": curr_close_t,
            "evaluated_at": int(eval_ts),
        }
        pending_alerts.append(((sym, side), title, desp, event))

    notified_map: dict[tuple[str, str], dict[str, Any]] = {}
    alerted: list[dict[str, Any]] = []
    for pos_key, title, desp, event in pending_alerts:
        if notifier.send_alert(title, desp):
            notified_map[pos_key] = event
            alerted.append(event)
            logger.info(
                f"✂️ {event['symbol']} [{event['side']}] 触发 1m EMA5/10 交叉止盈提醒并自动关闭开关！"
            )
        elif status is not None:
            status["had_error"] = True

    if notified_map:
        with pos_store.transaction():
            dirty = False
            for p in pos_store.get_open_positions():
                p_key = (normalize_futures_symbol(p["symbol"]), normalize_position_side(p.get("side")))
                ev = notified_map.get(p_key)
                if ev is not None:
                    p["ema_1m_cross_watch"] = False
                    p.pop("ema_1m_cross_watch_since", None)
                    p["ema_1m_cross_triggered_at"] = ev["close_time"]
                    p["ema_1m_cross_triggered_bucket"] = ev["open_time"]
                    dirty = True
            if dirty:
                pos_store.save()

    return alerted


def check_position_15m_volume_surge(
    notifier: ServerChanNotifier,
    pos_store: PositionStore,
    layout_id: str = DEFAULT_TV_LAYOUT_ID,
    *,
    vol_mult: float = DEFAULT_VOL_SURGE_15M_MULT,
    lookback: int = DEFAULT_VOL_SURGE_15M_LOOKBACK,
    now_ts: Optional[float] = None,
    current_bucket: Optional[int] = None,
    tf_trend_cache: Optional[dict[tuple[str, str], dict[str, Any]]] = None,
    candle_fetcher: Optional[Callable[[str, str, int], Sequence[Mapping[str, Any]]]] = None,
    status: Optional[Dict[str, Any]] = None,
) -> List[dict]:
    """
    持仓 15m 收盘放量提醒（仅对当前实盘持仓标的生效，空仓不打扰）:
    - 判定口径：最新已收盘 15m K 线成交额 (quote_volume) / 前 `lookback` 根已收盘 15m 平均成交额 >= `vol_mult`（默认前 4 根均额的 3.0x）。
    - 去重：按 `(symbol, side)` 记录 `vol_surge_15m_last_open_time`，同一根已收盘 15m K 线至多推送一次。
    """
    if vol_mult <= 0 or not math.isfinite(vol_mult):
        raise ValueError(f"vol_mult must be a positive finite float, got {vol_mult!r}")
    if lookback < 1:
        raise ValueError(f"lookback must be >= 1, got {lookback!r}")

    open_positions = [dict(p) for p in pos_store.get_open_positions()]
    if not open_positions:
        return []

    eval_ts = float(now_ts) if now_ts is not None else time.time()
    bucket_15m = int(current_bucket) if current_bucket is not None else int(eval_ts // 900) * 900
    min_bars = lookback + 1
    fetch_limit = max(_FIVE_TF_KLINE_LIMIT, lookback + 2)
    cache = tf_trend_cache if tf_trend_cache is not None else {}

    # Reuse already-cached closed 15m bars from tf_trend_cache when no custom fetcher is injected.
    bars_by_sym: dict[str, list[dict[str, Any]]] = {}
    missing_syms: list[str] = []
    seen_syms: set[str] = set()
    for pos in open_positions:
        sym = normalize_futures_symbol(pos["symbol"])
        if not sym or sym in seen_syms:
            continue
        seen_syms.add(sym)
        if candle_fetcher is None:
            cached = cache.get((sym, "15m"))
            if (
                cached is not None
                and cached.get("bucket") == bucket_15m
                and isinstance(cached.get("bars"), list)
                and len(cached["bars"]) >= min_bars
            ):
                bars_by_sym[sym] = cached["bars"]
                continue
        missing_syms.append(sym)

    if missing_syms:
        if candle_fetcher is not None:
            fetcher = candle_fetcher
        else:
            fetcher = _build_parallel_candle_fetcher(
                [(sym, "15m", bucket_15m) for sym in missing_syms],
                {},
                None,
            )
        for sym in missing_syms:
            try:
                bars = list(fetcher(sym, "15m", fetch_limit))
            except (BinanceAPIError, HttpError, TimeoutError, OSError) as e:
                logger.warning(f"持仓 15m 放量检测拉取 {sym} K线失败: {e}")
                if status is not None:
                    status["had_error"] = True
                continue
            if len(bars) < min_bars:
                logger.warning(
                    f"持仓 15m 放量检测: {sym} 已收盘 K 线不足 ({len(bars)} < {min_bars})，跳过本次校验。"
                )
                if status is not None:
                    status["had_error"] = True
                continue
            bars_by_sym[sym] = [dict(b) for b in bars]

    pending_alerts: list[tuple[tuple[str, str], str, str, dict[str, Any]]] = []
    for pos in open_positions:
        sym = normalize_futures_symbol(pos["symbol"])
        side = normalize_position_side(pos.get("side"))
        bars = bars_by_sym.get(sym)
        if not bars or len(bars) < min_bars:
            continue

        latest = bars[-1]
        if current_bucket is not None and not _is_candle_for_closed_bucket(latest, bucket_15m, bucket_sec=900):
            logger.warning(
                f"持仓 15m 放量检测: {sym} 最新已收盘 K 线 ({latest.get('candle_time')}) 尚未对齐本窗口，延后重试。"
            )
            if status is not None:
                status["had_error"] = True
            continue

        latest_open_time = int(latest["open_time"])
        if pos.get("vol_surge_15m_last_open_time") == latest_open_time:
            continue

        curr_qv = float(latest["quote_volume"])
        prev_qvs = [float(b["quote_volume"]) for b in bars[-(lookback + 1) : -1]]
        avg_qv = sum(prev_qvs) / len(prev_qvs)
        if avg_qv <= 0:
            continue

        vol_ratio = curr_qv / avg_qv
        if vol_ratio < vol_mult:
            continue

        open_p = float(latest["open"])
        high_p = float(latest["high"])
        low_p = float(latest["low"])
        close_p = float(latest["close"])
        bar_pct = ((close_p - open_p) / open_p) * 100.0 if open_p > 0 else 0.0
        bar_range = high_p - low_p

        if close_p > open_p:
            dir_label, bar_dir = "上涨放量", "UP"
            wick_pct = ((high_p - close_p) / bar_range * 100.0) if bar_range > 0 else 0.0
            wick_label = f"上影 `{wick_pct:.0f}%`"
        elif close_p < open_p:
            dir_label, bar_dir = "下跌放量", "DOWN"
            wick_pct = ((close_p - low_p) / bar_range * 100.0) if bar_range > 0 else 0.0
            wick_label = f"下影 `{wick_pct:.0f}%`"
        else:
            dir_label, bar_dir = "平盘放量", "FLAT"
            wick_pct = 0.0
            wick_label = "十字星"

        entry_price = float(pos["entry_price"])
        dir_sign = 1.0 if side == "LONG" else -1.0
        pnl_pct = ((close_p - entry_price) * dir_sign / entry_price) * 100.0 if entry_price > 0 else 0.0

        qv_strs: list[str] = []
        for qv in (curr_qv, avg_qv):
            if qv >= 1e9:
                qv_strs.append(f"${qv / 1e9:.2f}B")
            elif qv >= 1e6:
                qv_strs.append(f"${qv / 1e6:.2f}M")
            elif qv >= 1e3:
                qv_strs.append(f"${qv / 1e3:.1f}K")
            else:
                qv_strs.append(f"${qv:.0f}")
        curr_qv_disp, avg_qv_disp = qv_strs

        latest_close_time = int(latest["close_time"])
        close_time_str = get_beijing_time_str(float(latest_close_time))
        tv_15m_link = build_tv_chart_link(layout_id, sym, interval="15")
        tv_1h_link = build_tv_chart_link(layout_id, sym, interval="60")
        coin_side = _short_coin_side(sym, side)
        close_disp = format_alert_price(close_p)

        title = f"🔥 {coin_side} 15m{dir_label} {vol_ratio:.1f}x ${close_disp}"
        desp = f"""- **成交额**: `{vol_ratio:.2f}x` 前{lookback}均（`{curr_qv_disp}` / `{avg_qv_disp}`）
- **15m K线**: `{bar_pct:+.2f}%`（{wick_label}，收盘 `${close_disp}`）
- **持仓均价**: `${format_alert_price(entry_price)}` (`{pnl_pct:+.2f}%`)
- **时间**: {_short_beijing_time(close_time_str)}

[15m 图表]({tv_15m_link}) · [1h 图表]({tv_1h_link})
"""
        event = {
            "symbol": sym,
            "side": side,
            "direction": bar_dir,
            "vol_ratio": round(vol_ratio, 2),
            "quote_volume": curr_qv,
            "avg_quote_volume": avg_qv,
            "lookback": lookback,
            "bar_pct": round(bar_pct, 2),
            "wick_pct": round(wick_pct, 1),
            "close_price": close_p,
            "pnl_pct": round(pnl_pct, 2),
            "open_time": latest_open_time,
            "close_time": latest_close_time,
        }
        pending_alerts.append(((sym, side), title, desp, event))

    notified_map: dict[tuple[str, str], int] = {}
    alerted: list[dict[str, Any]] = []
    for pos_key, title, desp, event in pending_alerts:
        if notifier.send_alert(title, desp):
            notified_map[pos_key] = int(event["open_time"])
            alerted.append(event)
            logger.info(
                f"🔥 持仓 {event['symbol']} [{event['side']}] 15m {event['direction']} 放量 "
                f"{event['vol_ratio']:.2f}x (前{lookback}均) 提醒已发送！"
            )
        elif status is not None:
            status["had_error"] = True

    if notified_map:
        with pos_store.transaction():
            dirty = False
            for p in pos_store.get_open_positions():
                p_key = (normalize_futures_symbol(p["symbol"]), normalize_position_side(p.get("side")))
                notified_open_t = notified_map.get(p_key)
                if notified_open_t is not None:
                    p["vol_surge_15m_last_open_time"] = notified_open_t
                    dirty = True
            if dirty:
                pos_store.save()

    return alerted
