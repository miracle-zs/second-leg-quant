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
)
import binance_position_client as bpc  # noqa: E402
from config import (  # noqa: E402
    DEFAULT_TV_LAYOUT_ID,
    clean_symbol,
    compute_atr_trailing_params,
    get_atr_trailing_config,
    get_beijing_time_str,
    get_watchlist_symbols,
    normalize_futures_symbol,
    normalize_position_side,
)
import db_store  # noqa: E402
import scan_second_leg_pool as scanner  # noqa: E402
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

_ACTIONABLE_REGIMES = frozenset({"TREND_LONG", "TREND_SHORT", "PULLBACK_LONG", "PULLBACK_SHORT"})
_REGIME_LABELS: dict[str, tuple[str, str, str]] = {
    "TREND_LONG": (
        "📈 流畅多头",
        "📈 流畅多头趋势确立 (4h+1h 多头共振)",
        "请在 15m 图表顺势连接回调高点绘制下降对数趋势线，等待 15m 阳线实体突破做多；入场后切换 1h 图画上升防守线。",
    ),
    "TREND_SHORT": (
        "📉 流畅空头",
        "📉 流畅空头趋势确立 (4h+1h 空头共振)",
        "请在 15m 图表顺势连接反弹低点绘制上升对数趋势线，等待 15m 阴线实体跌破做空；入场后切换 1h 图画下降防守线。",
    ),
    "PULLBACK_LONG": (
        "🎯 多头回踩",
        "🎯 4h 多头顺势中的 1h 回踩蓄势",
        "大周期 4h 仍为多头结构，当前 1h 回调收敛；可在 15m 图绘制下降对数趋势线，等待实体突破开启二段多单。",
    ),
    "PULLBACK_SHORT": (
        "🎯 空头反抽",
        "🎯 4h 空头顺势中的 1h 反抽蓄势",
        "大周期 4h 仍为空头结构，当前 1h 反抽收敛；可在 15m 图绘制上升对数趋势线，等待实体跌破开启二段空单。",
    ),
}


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


def _load_candidate_pool(database: Path) -> Optional[list[dict[str, Any]]]:
    snapshot = db_store.load_candidates(database)
    if snapshot is None:
        logger.warning(f"观察池快照尚未生成: {database}")
        return None
    _, payload_json = snapshot
    payload = json.loads(payload_json)
    if not isinstance(payload, list):
        raise ValueError(f"Invalid candidate_snapshot payload type: {type(payload).__name__}")
    return payload


def _round_stop_price(raw_price: float) -> float:
    rounded = round(raw_price, 8)
    return rounded if rounded > 0 else float(f"{raw_price:.8g}")


def check_feature_1_resonance(
    notifier: ServerChanNotifier,
    state_store: ResonanceStateStore,
    layout_id: str = DEFAULT_TV_LAYOUT_ID,
    cold_start: bool = True,
    debounce_hours: float = 0.0,
    database_path: Optional[Path] = None,
    status: Optional[Dict[str, Any]] = None,
) -> List[dict]:
    """
    Feature 1 (核心标的趋势状态切换预警):
    监控 SQLite `candidate_snapshot` 中核心白名单标的的市场状态 (`regime`):
    - 冷启动基准建立：首次运行仅记录各标的当前 regime 与观察列表，不发打扰通知。
    - 状态切换：当标的切入可操作趋势状态 (`TREND_LONG` / `TREND_SHORT` / `PULLBACK_LONG` / `PULLBACK_SHORT`)
      且不同于上次记录的状态时推送 Server酱 微信提醒，指引在 15m 绘制顺势对数趋势线。
    - 保留 `active_resonance_symbols` 为当前观察池全部标的，供下游兼容读取。
    """
    db_target = Path(database_path) if database_path is not None else state_store.database
    candidates = _load_candidate_pool(db_target)
    if candidates is None:
        return []

    current_coins: dict[str, dict[str, Any]] = {}
    for idx, c in enumerate(candidates):
        if not isinstance(c, dict):
            logger.warning(f"跳过第 {idx} 条非字典候选记录: {type(c).__name__}")
            continue
        raw_sym = c.get("symbol")
        sym = normalize_futures_symbol(raw_sym) if isinstance(raw_sym, str) else ""
        if not sym:
            logger.warning(f"跳过缺失有效 symbol 的候选记录: {c!r}")
            continue
        try:
            price_val = _parse_optional_finite_float(c.get("price"))
            if price_val is not None and price_val <= 0:
                raise ValueError(f"non-positive price={price_val}")
            _parse_optional_finite_float(c.get("atr_1h_pct"))
            _parse_optional_finite_float(c.get("adx_1h"))
            _parse_optional_finite_float(c.get("er_1h"))
            _parse_optional_finite_float(c.get("funding_rate_4h_pct"))
        except (TypeError, ValueError) as e:
            logger.warning(f"跳过 {sym} 畸形观察池记录: {e}")
            continue
        current_coins[sym] = c

    now_ts = time.time()
    now_str = get_beijing_time_str(now_ts)
    all_symbols = set(current_coins.keys())
    pending_notifications: list[tuple[str, dict[str, Any], str, str, str, str, str]] = []

    with state_store.transaction():
        is_initialized = bool(state_store.data.get("initialized"))
        last_regimes: dict[str, str] = dict(state_store.data.get("last_regimes") or {})
        history = state_store.data.setdefault("history", {})

        if cold_start and not is_initialized:
            logger.info(
                f"冷启动基准建立: 记录当前 {len(all_symbols)} 个核心标的趋势状态为初始基准，不发送微信通知。"
            )
            state_store.data["initialized"] = True
            state_store.data["active_resonance_symbols"] = sorted(all_symbols)
            for sym, coin in current_coins.items():
                regime = str(coin.get("regime") or "RANGE").upper()
                last_regimes[sym] = regime
                if sym not in history:
                    history[sym] = {
                        "symbol": sym,
                        "regime": regime,
                        "first_detected": coin.get("regime_detected_at") or now_str,
                        "last_notified_at": now_str,
                        "last_notified_time": int(now_ts),
                        "tv_link": build_tv_chart_link(layout_id, sym, interval="15"),
                    }
            state_store.data["last_regimes"] = last_regimes
            state_store.save()
            return []

        state_dirty = sorted(all_symbols) != sorted(state_store.get_active_symbols())
        next_regimes = dict(last_regimes)

        for sym in sorted(all_symbols):
            coin = current_coins[sym]
            regime = str(coin.get("regime") or "RANGE").upper()
            prev_regime = last_regimes.get(sym)

            if regime not in _ACTIONABLE_REGIMES:
                if next_regimes.get(sym) != regime:
                    next_regimes[sym] = regime
                    state_dirty = True
                continue

            if prev_regime == regime:
                continue

            hist = history.get(sym, {})
            last_notified_ts = hist.get("last_notified_time")
            if debounce_hours > 0 and last_notified_ts is not None and hist.get("regime") == regime:
                age_sec = now_ts - float(last_notified_ts)
                if age_sec < (debounce_hours * 3600.0):
                    logger.info(
                        f"{debounce_hours:g}h防抖拦截: {sym} ({regime}) 在前 {debounce_hours:g} 小时内已通知过。"
                    )
                    next_regimes[sym] = regime
                    state_dirty = True
                    continue

            badge, heading, guidance = _REGIME_LABELS[regime]
            tv_link = build_tv_chart_link(layout_id, sym, interval="15")
            price_val = _parse_optional_finite_float(coin.get("price"))
            atr_pct = _parse_optional_finite_float(coin.get("atr_1h_pct"))
            act_pct = _parse_optional_finite_float(coin.get("atr_activation_pct"))
            lock_pct = _parse_optional_finite_float(coin.get("atr_lock_pct"))
            adx_val = _parse_optional_finite_float(coin.get("adx_1h"))
            er_val = _parse_optional_finite_float(coin.get("er_1h"))
            fr_pct = _parse_optional_finite_float(coin.get("funding_rate_4h_pct"))

            price_str = f"${format_alert_price(price_val)}" if price_val is not None else "--"
            atr_str = f"{atr_pct:.2f}%" if atr_pct is not None else "--"
            be_str = (
                f"浮盈 +{act_pct:.2f}% 启动 → 锁 +{lock_pct:.2f}%"
                if (act_pct is not None and lock_pct is not None)
                else "--"
            )
            tf_str = (
                f"15m:{coin.get('trend_15m', '--')} / "
                f"1h:{coin.get('trend_1h', '--')} / "
                f"4h:{coin.get('trend_4h', '--')} / "
                f"1d:{coin.get('trend_1d', '--')}"
            )
            smooth_str = f"ADX {adx_val:.1f} / ER {er_val:.2f}" if (adx_val is not None and er_val is not None) else "--"
            fr_str = f"{fr_pct:+.4f}%" if fr_pct is not None else "--"
            detected_at = str(coin.get("regime_detected_at") or now_str)

            title = f"{badge} 切换: {sym} 进入{badge.split()[-1]}，请画 15m 趋势线"
            desp = f"""### {heading}

- **标的代码**: `BINANCE:{sym}.P`
- **状态切换**: `{prev_regime or 'INIT'}` → `{regime}`
- **当前市价**: `{price_str}`
- **四周期方向**: `{tf_str}`
- **流畅度指标**: `{smooth_str}`
- **1h ATR(14) 波动**: `{atr_str}`
- **ATR 自动保本预估**: `{be_str}`
- **4h 资金费率**: `{fr_str}`
- **触发时间**: {now_str}

---
> 🎯 **操作指引**:
> {guidance}

👉 **[点击打开 TradingView 15m 画线图表]({tv_link})**
"""
            pending_notifications.append((sym, coin, regime, title, desp, detected_at, tv_link))

        if state_dirty or not is_initialized:
            state_store.data["initialized"] = True
            state_store.data["active_resonance_symbols"] = sorted(all_symbols)
            state_store.data["last_regimes"] = next_regimes
            state_store.save()

    sent_items: list[tuple[str, dict[str, Any], str, str, str]] = []
    alerted_list: list[dict[str, Any]] = []
    for sym, coin, regime, title, desp, detected_at, tv_link in pending_notifications:
        if notifier.send_alert(title, desp):
            sent_items.append((sym, coin, regime, detected_at, tv_link))
            alerted_list.append(coin)
        else:
            if status is not None:
                status["had_error"] = True
            logger.warning(f"Server酱发送失败，保留 {sym} ({regime}) 待下轮重试。")

    if sent_items:
        with state_store.transaction():
            regimes_now = dict(state_store.data.get("last_regimes") or {})
            history_now = state_store.data.setdefault("history", {})
            for sym, _coin, regime, detected_at, tv_link in sent_items:
                regimes_now[sym] = regime
                history_now[sym] = {
                    "symbol": sym,
                    "regime": regime,
                    "first_detected": detected_at,
                    "last_notified_at": now_str,
                    "last_notified_time": int(now_ts),
                    "tv_link": tv_link,
                }
            state_store.data["initialized"] = True
            state_store.data["active_resonance_symbols"] = sorted(all_symbols)
            state_store.data["last_regimes"] = regimes_now
            state_store.save()

    return alerted_list


def _send_breakout_notification(
    notifier: ServerChanNotifier,
    sym: str,
    res_price: float,
    close_price: float,
    pct: float,
    candle_or_res: dict,
    layout_id: str,
    direction: str = "LONG",
) -> bool:
    """发送 15m 突破开多 / 跌破开空通知。"""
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
        title = f"🔻 跌破开空信号: {sym} 15m 跌破上升趋势线 (-{abs(pct):.2f}%)"
        desp = f"""### 🔻 【15m 实体跌破确认】做空入场信号！

- **交易标的**: `BINANCE:{sym}.P`
- **信号方向**: `SHORT (做空)`
- **K线周期**: 15m (已确定收盘)
- **收盘时间**: {candle_time_str}
- **最新收盘价**: `${format_alert_price(close_price)}`
- **对数支撑线**: `${format_alert_price(res_price)}`
- **跌破幅度**: `-{abs(pct):.2f}%`

---
> 🎯 **实战交易指令**:
> 1. **顺势开空**: 按纪律执行 15m 跌破追空入场。
> 2. **1h 破线风控**: 开仓后切换至 **1h 图表**绘制下降防守线（未补画前系统自动沿用该 15m 线并按 **1h 收盘上穿**校验止损）。
> 3. **ATR 动态保本**: 系统在同步到空单后自动按开仓 1h ATR(14) 锁定动态保本激活位与锁利位。

👉 **[查看 TradingView 15m 图表]({tv_link})** | **[前往 1h 画防守线]({tv_1h_link})**
"""
    else:
        title = f"🚀 突破开多信号: {sym} 15m 突破下降趋势线 (+{abs(pct):.2f}%)"
        desp = f"""### 🚀 【15m 实体突破确认】做多入场信号！

- **交易标的**: `BINANCE:{sym}.P`
- **信号方向**: `LONG (做多)`
- **K线周期**: 15m (已确定收盘)
- **收盘时间**: {candle_time_str}
- **最新收盘价**: `${format_alert_price(close_price)}`
- **对数阻力线**: `${format_alert_price(res_price)}`
- **突破幅度**: `+{abs(pct):.2f}%`

---
> 🎯 **实战交易指令**:
> 1. **顺势开多**: 按纪律执行 15m 突破追多入场。
> 2. **1h 破线风控**: 开仓后切换至 **1h 图表**绘制上升防守线（未补画前系统自动沿用该 15m 线并按 **1h 收盘跌破**校验止损）。
> 3. **ATR 动态保本**: 系统在同步到多单后自动按开仓 1h ATR(14) 锁定动态保本激活位与锁利位。

👉 **[查看 TradingView 15m 图表]({tv_link})** | **[前往 1h 画防守线]({tv_1h_link})**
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
            trendline_key = f"{sym}_{line_id}"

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
            ):
                with state_store.transaction():
                    state_store.mark_breakout_notified(
                        trendline_key,
                        active_line_keys=active_line_keys,
                        save=False,
                    )
                    state_store.data.setdefault("pending_breakouts", {}).pop(trendline_key, None)
                    state_store.save()
                breakout_alerts.append(cand["info"])
            elif status is not None:
                status["had_error"] = True
            break

    return breakout_alerts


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
        needs_tv = any(
            p.get("pending_stop_loss_candle") is None
            and (not p.get("trendline") or get_trendline_interval_label(p["trendline"]) != "1h")
            for p in eligible
        )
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
        if drawings_map and (not line or get_trendline_interval_label(line) != "1h"):
            matched = drawings_map.get(sym_clean)
            if matched:
                upgraded = bpc.select_best_position_trendline(
                    matched, current_time=candle_open_time, side=side, prefer_1h=True
                )
                if upgraded and (not line or get_trendline_interval_label(upgraded) == "1h"):
                    line = upgraded
                    matched_trendlines[pos_key] = upgraded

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
            action_verb = "跌破趋势线"
            close_cmd = "市价平多止损"
            side_cn = "多单 (LONG)"
        else:
            if close_price <= line_price:
                continue
            breach_pct = (close_price - line_price) / line_price * 100.0
            pnl_pct = (entry_price - close_price) / entry_price * 100.0 if entry_price > 0 else 0.0
            action_verb = "上穿趋势线"
            close_cmd = "市价平空止损"
            side_cn = "空单 (SHORT)"

        if entry_price <= 0:
            logger.error(f"持仓 {sym} [{side}] entry_price={entry_price} 非法，跳过破线止损计算")
            continue

        line_iv_label = get_trendline_interval_label(line)
        line_source_desc = "1h 趋势防守线" if line_iv_label == "1h" else f"回退 {line_iv_label} 入场趋势线"
        tv_link = build_tv_chart_link(layout_id, sym_clean, interval="60")

        title = f"🚨 【1h 破线止损】{sym} [{side}] 1h 收盘{action_verb}，请立即{close_cmd}！"
        desp = f"""### 🚨 【1h 破线无条件止损】纪律执行警报！

- **持仓标的**: `{sym}` · `{side_cn}`
- **开仓均价**: `${format_alert_price(entry_price)}`
- **1h 收盘价**: `${format_alert_price(close_price)}`
- **趋势线基准**: `${format_alert_price(line_price)}` ({line_source_desc})
- **破线幅度**: `{breach_pct:.2f}%`
- **持仓盈亏**: `{pnl_pct:+.2f}%`
- **持仓数量**: `{amount_val}`
- **收盘时间**: {get_beijing_time_str(close_time)}

---
> ⚠️ **1h 风控铁律提醒**:
> 1h K 线已确定收盘{action_verb}，趋势结构失效！请立即执行**{close_cmd}**，杜绝抗单侥幸心理。

👉 **[查看 TradingView 1h 图表]({tv_link})**
"""
        triggered_alerts.append((sym, side, candle, close_price, title, desp))

    if matched_trendlines or triggered_alerts:
        triggered_candles = {(sym, side): candle for sym, side, candle, _, _, _ in triggered_alerts}
        with pos_store.transaction():
            dirty = False
            for pos in pos_store.get_open_positions():
                p_key = (pos["symbol"], normalize_position_side(pos.get("side")))
                if p_key in matched_trendlines:
                    if not pos.get("trendline") or get_trendline_interval_label(pos["trendline"]) != "1h":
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
            side_cn = "多单 (LONG)" if side == "LONG" else "空单 (SHORT)"
            best_label = f"最高: `${format_alert_price(highest_price)}`" if side == "LONG" else f"最低: `${format_alert_price(lowest_price)}`"

            if needs_activation:
                assert lock_price is not None
                activation_price = float(pos["pending_trailing_activation_price"])
                activation_gain = ((activation_price - entry_price) * direction_sign / entry_price) * 100.0
                title = f"🎯 【ATR 移动保本】{sym} [{side}] 浮盈 +{activation_gain:.2f}%，锁定 +{eff_lock_pct:.2f}% 保本！"
                desp = f"""### 🎯 【ATR 动态移动保本启动】移动锁利提醒

- **持仓标的**: `{sym}` · `{side_cn}`
- **开仓均价**: `${format_alert_price(entry_price)}`
- **激活行情价**: `${format_alert_price(activation_price)}` ({best_label})
- **激活浮盈**: `+{activation_gain:.2f}%` (触发门槛 `+{eff_act_pct:.2f}%`{atr_note})
- **移动保本线**: `${format_alert_price(lock_price)}` (`+{eff_lock_pct:.2f}%` 利润安全线)
- **触发时间**: {get_beijing_time_str()}

---
> 系统已记录动态保本预警线 `${format_alert_price(lock_price)}`。10s 实时巡检触线时将发送平仓锁利通知。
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

                    title = f"🔔 【移动保本离场】{sym} [{side}] 触及保本线，请{close_action}锁利离场！"
                    desp = f"""### 🔔 【ATR 移动保本触发】建议市价{close_action}落袋为安！

- **持仓标的**: `{sym}` · `{side_cn}`
- **开仓均价**: `${format_alert_price(entry_price)}`
- **触发行情价**: `${format_alert_price(trigger_price)}`
- **锁利触发线**: `${format_alert_price(lock_price)}` (`+{eff_lock_pct:.2f}%`{atr_note})
- **触发浮动收益**: `{trigger_pct:+.2f}%`
- **触发时间**: {get_beijing_time_str()}

---
> 💰 **操作指引**:
> 行情回撤触及动态保本安全线，请在币安确认当前仓位与可执行价格并及时{close_action}锁利。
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
