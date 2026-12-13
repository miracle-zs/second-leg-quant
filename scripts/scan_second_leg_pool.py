#!/usr/bin/env python3
"""
主流趋势双向观察池扫描引擎 (Watchlist Multi-Timeframe & ATR Smoothness Engine)
==============================================================================
专注高流动性核心标的（默认 BTCUSDT / ETHUSDT / ZECUSDT，通过 WATCHLIST_SYMBOLS 配置），
完全基于币安 USDⓈ-M 合约公开接口（零 CMC 外部付费依赖），计算：
1. 15m / 1h / 4h / 1d 四周期 EMA(5/10) 趋势结构与方向。
2. 1h Wilder ATR(14) 波动率及动态移动保本参数预览 (activation_pct / lock_pct)。
3. 1h ADX(14)、Kaufman 效率比 ER(20) 与影线毛刺率 (wick_ratio)，区分流畅单边趋势与震荡市。
4. 持仓量 (Open Interest) 与 4h 标准化资金费率。
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence, TypedDict

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from binance_client import (  # noqa: E402
    BINANCE_FUTURES_BASE_URL,
    BinanceAPIError,
    get_closed_candles,
    get_server_time_ms,
)
from config import (  # noqa: E402
    BEIJING_TZ,
    DEFAULT_ATR_PERIOD,
    DEFAULT_DB_PATH,
    compute_atr_trailing_params,
    get_atr_trailing_config,
    get_watchlist_symbols,
    normalize_futures_symbol,
    resolve_database_path,
)
import db_store  # noqa: E402
from http_client import HttpClient, HttpError  # noqa: E402

ACTIONABLE_REGIMES = frozenset({"TREND_LONG", "TREND_SHORT", "PULLBACK_LONG", "PULLBACK_SHORT"})


class WatchlistCandidateRecord(TypedDict):
    symbol: str
    base: str
    watchlist_order: int
    price: float
    high_24h: float
    low_24h: float
    price_chg_24h: float
    volume_24h_usd: float
    open_interest: Optional[float]
    open_interest_usd: Optional[float]
    funding_interval_hours: int
    funding_rate_pct: float
    funding_rate_4h_pct: float
    is_neg_funding: bool
    trend_15m: str
    trend_1h: str
    trend_4h: str
    trend_1d: str
    ema5_1h: Optional[float]
    ema10_1h: Optional[float]
    ema_spread_pct: Optional[float]
    ema5_4h: Optional[float]
    ema10_4h: Optional[float]
    ema_spread_4h_pct: Optional[float]
    atr_1h: Optional[float]
    atr_1h_pct: Optional[float]
    atr_15m_pct: Optional[float]
    atr_activation_pct: Optional[float]
    atr_lock_pct: Optional[float]
    adx_1h: Optional[float]
    er_1h: Optional[float]
    wick_ratio_1h: Optional[float]
    smoothness_score: int
    regime: str
    bias: str
    is_actionable: bool
    is_trend_long: bool
    is_trend_short: bool
    is_pullback: bool
    is_range: bool
    regime_duration_hours: int
    regime_entry_time: str
    regime_detected_at: str
    zones: list[str]
    regime_score: int
    status: str


def calc_ema(values: Sequence[float], period: int) -> Optional[float]:
    """单趟 O(N) 计算 SMA 种子启动的最终 EMA 标量值。"""
    if period <= 0:
        raise ValueError(f"EMA period must be positive, got {period}")
    if len(values) < period:
        return None
    alpha = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = alpha * v + (1.0 - alpha) * ema
    return ema


def calc_wilder_atr(bars: Sequence[Mapping[str, Any]], period: int = DEFAULT_ATR_PERIOD) -> Optional[float]:
    """计算 Wilder 平滑 ATR(period)；至少需要 period + 1 根已收盘 OHLC K 线。"""
    if period <= 0:
        raise ValueError(f"ATR period must be positive, got {period}")
    if len(bars) < period + 1:
        return None
    true_ranges: list[float] = []
    for idx in range(1, len(bars)):
        high = float(bars[idx]["high"])
        low = float(bars[idx]["low"])
        prev_close = float(bars[idx - 1]["close"])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        true_ranges.append(tr)
    if len(true_ranges) < period:
        return None
    atr = sum(true_ranges[:period]) / period
    for tr in true_ranges[period:]:
        atr = (atr * (period - 1) + tr) / period
    return atr if math.isfinite(atr) and atr > 0 else None


def calc_adx(bars: Sequence[Mapping[str, Any]], period: int = 14) -> Optional[float]:
    """计算 Wilder ADX(period) 趋势强度（0~100）；至少需要 2 * period + 1 根已收盘 K 线。"""
    if period <= 0:
        raise ValueError(f"ADX period must be positive, got {period}")
    if len(bars) < 2 * period + 1:
        return None
    trs: list[float] = []
    plus_dms: list[float] = []
    minus_dms: list[float] = []
    for idx in range(1, len(bars)):
        high = float(bars[idx]["high"])
        low = float(bars[idx]["low"])
        prev_high = float(bars[idx - 1]["high"])
        prev_low = float(bars[idx - 1]["low"])
        prev_close = float(bars[idx - 1]["close"])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        up_move = high - prev_high
        down_move = prev_low - low
        plus_dm = up_move if (up_move > down_move and up_move > 0.0) else 0.0
        minus_dm = down_move if (down_move > up_move and down_move > 0.0) else 0.0
        trs.append(tr)
        plus_dms.append(plus_dm)
        minus_dms.append(minus_dm)

    tr_s = sum(trs[:period])
    pdm_s = sum(plus_dms[:period])
    mdm_s = sum(minus_dms[:period])
    dxs: list[float] = []

    def _compute_dx(tr_val: float, pdm_val: float, mdm_val: float) -> float:
        if tr_val <= 0.0:
            return 0.0
        pdi = 100.0 * (pdm_val / tr_val)
        mdi = 100.0 * (mdm_val / tr_val)
        denom = pdi + mdi
        return 0.0 if denom <= 0.0 else 100.0 * abs(pdi - mdi) / denom

    dxs.append(_compute_dx(tr_s, pdm_s, mdm_s))
    for i in range(period, len(trs)):
        tr_s = tr_s - (tr_s / period) + trs[i]
        pdm_s = pdm_s - (pdm_s / period) + plus_dms[i]
        mdm_s = mdm_s - (mdm_s / period) + minus_dms[i]
        dxs.append(_compute_dx(tr_s, pdm_s, mdm_s))

    if len(dxs) < period:
        return None
    adx = sum(dxs[:period]) / period
    for dx in dxs[period:]:
        adx = (adx * (period - 1) + dx) / period
    return round(adx, 2) if math.isfinite(adx) else None


def calc_efficiency_ratio(closes: Sequence[float], period: int = 20) -> Optional[float]:
    """计算 Kaufman 趋势效率比 ER = |净位移| / 累计单根涨跌绝对值之和（0~1，越高越流畅）。"""
    if period <= 0:
        raise ValueError(f"ER period must be positive, got {period}")
    if len(closes) < period + 1:
        return None
    window = closes[-(period + 1):]
    net = abs(float(window[-1]) - float(window[0]))
    path = sum(abs(float(window[i]) - float(window[i - 1])) for i in range(1, len(window)))
    if path <= 0.0:
        return 0.0
    return round(min(1.0, max(0.0, net / path)), 3)


def calc_wick_ratio(bars: Sequence[Mapping[str, Any]], lookback: int = 12) -> Optional[float]:
    """计算近 lookback 根 K 线平均上下影线占总振幅比例（0~1，越低说明毛刺插针越少）。"""
    if lookback <= 0:
        raise ValueError(f"wick lookback must be positive, got {lookback}")
    if not bars:
        return None
    sample = bars[-lookback:]
    ratios: list[float] = []
    for bar in sample:
        high = float(bar["high"])
        low = float(bar["low"])
        open_p = float(bar["open"])
        close_p = float(bar["close"])
        rng = high - low
        if rng <= 0.0:
            continue
        body = abs(close_p - open_p)
        ratios.append(max(0.0, min(1.0, (rng - body) / rng)))
    if not ratios:
        return None
    return round(sum(ratios) / len(ratios), 3)


def evaluate_timeframe_trend_series(
    bars: Sequence[Mapping[str, Any]],
    *,
    fast: int = 5,
    slow: int = 10,
    neutral_band_pct: float = 0.03,
) -> list[tuple[str, Optional[float], Optional[float], Optional[float]]]:
    """逐根计算已收盘 K 线序列的 EMA(fast/slow) 趋势方向 `(direction, ema_fast, ema_slow, spread_pct)`。"""
    n = len(bars)
    out: list[tuple[str, Optional[float], Optional[float], Optional[float]]] = [
        ("NEUTRAL", None, None, None) for _ in range(n)
    ]
    if n < slow or fast <= 0 or slow <= 0:
        return out
    closes = [float(b["close"]) for b in bars]
    alpha_f = 2.0 / (fast + 1.0)
    alpha_s = 2.0 / (slow + 1.0)
    ema_f = sum(closes[:fast]) / fast
    ema_s = sum(closes[:slow]) / slow
    for i in range(fast, slow):
        ema_f = closes[i] * alpha_f + ema_f * (1.0 - alpha_f)

    for i in range(slow - 1, n):
        if i >= slow:
            c = closes[i]
            ema_f = c * alpha_f + ema_f * (1.0 - alpha_f)
            ema_s = c * alpha_s + ema_s * (1.0 - alpha_s)
        if ema_s <= 0:
            continue
        spread_pct = ((ema_f - ema_s) / ema_s) * 100.0
        last_close = closes[i]
        if ema_f > ema_s and last_close >= ema_s and spread_pct >= neutral_band_pct:
            direction = "BULL"
        elif ema_f < ema_s and last_close <= ema_s and spread_pct <= -neutral_band_pct:
            direction = "BEAR"
        else:
            direction = "NEUTRAL"
        out[i] = (direction, round(ema_f, 8), round(ema_s, 8), round(spread_pct, 3))
    return out


def evaluate_timeframe_trend(
    bars: Sequence[Mapping[str, Any]],
    *,
    fast: int = 5,
    slow: int = 10,
    neutral_band_pct: float = 0.03,
) -> tuple[str, Optional[float], Optional[float], Optional[float]]:
    """根据 EMA(fast/slow)（默认 EMA5/EMA10）与最新收盘价判断单周期趋势方向 (BULL / BEAR / NEUTRAL)。"""
    if len(bars) < slow:
        return "NEUTRAL", None, None, None
    return evaluate_timeframe_trend_series(
        bars, fast=fast, slow=slow, neutral_band_pct=neutral_band_pct
    )[-1]


def classify_market_regime(
    trend_1h: str,
    trend_4h: str,
    adx_1h: Optional[float],
    er_1h: Optional[float],
) -> tuple[str, str]:
    """
    结合 1h/4h 方向与趋势强度 (ADX / ER) 划分市场阶段：
    - TREND_LONG / TREND_SHORT: 流畅单边趋势（1h 与 4h 同向或 4h 中性 + 趋势强度达标）
    - PULLBACK_LONG / PULLBACK_SHORT: 4h 趋势中的 1h 逆势回踩/反抽（适合画 15m 线等二段启动）
    - RANGE: 震荡观望
    """
    is_smooth = (adx_1h is not None and adx_1h >= 20.0) or (er_1h is not None and er_1h >= 0.30)
    if trend_1h == "BULL" and trend_4h in ("BULL", "NEUTRAL") and is_smooth:
        return "TREND_LONG", "LONG"
    if trend_1h == "BEAR" and trend_4h in ("BEAR", "NEUTRAL") and is_smooth:
        return "TREND_SHORT", "SHORT"
    if trend_4h == "BULL" and trend_1h != "BULL":
        return "PULLBACK_LONG", "LONG"
    if trend_4h == "BEAR" and trend_1h != "BEAR":
        return "PULLBACK_SHORT", "SHORT"
    return "RANGE", "NEUTRAL"


def compute_smoothness_score(
    adx_1h: Optional[float],
    er_1h: Optional[float],
    wick_ratio_1h: Optional[float],
) -> int:
    """合成 0~100 趋势流畅度评分：高效率比 + 高 ADX + 低影线毛刺得分更高。"""
    er_part = min(1.0, max(0.0, (er_1h or 0.0) / 0.65)) * 45.0
    adx_part = min(1.0, max(0.0, ((adx_1h or 0.0) - 10.0) / 30.0)) * 35.0
    wick_clean = 1.0 - min(1.0, max(0.0, wick_ratio_1h if wick_ratio_1h is not None else 0.5))
    wick_part = wick_clean * 20.0
    return int(round(max(0.0, min(100.0, er_part + adx_part + wick_part))))


def fetch_symbol_atr_1h(
    symbol: str,
    *,
    period: int = DEFAULT_ATR_PERIOD,
    session: Optional[HttpClient] = None,
) -> tuple[float, float]:
    """
    拉取单个标的已收盘 1h K 线并计算 (atr_1h, atr_1h_pct)。
    供持仓同步与动态保本引擎在建仓时锁定 ATR 基准。
    """
    sym = normalize_futures_symbol(symbol)
    limit = max(60, period * 4)
    closed_bars = get_closed_candles(
        sym,
        interval="1h",
        limit=limit,
        allow_empty=False,
        session=session,
        backoff=0.5,
    )
    atr_val = calc_wilder_atr(closed_bars, period=period)
    last_close = float(closed_bars[-1]["close"])
    if atr_val is None or last_close <= 0:
        raise ValueError(f"Unable to calculate valid 1h ATR({period}) for {sym} (bars={len(closed_bars)})")
    atr_pct = round((atr_val / last_close) * 100.0, 4)
    return round(atr_val, 8), atr_pct


def _parse_detected_datetime(
    sym: str,
    regime: str,
    res_history: Mapping[str, object],
    prev_regime_detected: Mapping[str, tuple[str, str]],
) -> Optional[datetime.datetime]:
    raw_detected: Optional[str] = None
    prev_entry = prev_regime_detected.get(sym)
    if prev_entry is not None and prev_entry[0] == regime:
        raw_detected = prev_entry[1]
    elif sym in res_history and isinstance(res_history[sym], dict):
        hist_item = res_history[sym]
        if hist_item.get("regime") == regime and isinstance(hist_item.get("first_detected"), str):
            raw_val = hist_item["first_detected"].strip()
            if raw_val:
                raw_detected = raw_val
    if not raw_detected:
        return None
    try:
        dt = datetime.datetime.fromisoformat(raw_detected.replace("Z", "+00:00"))
    except ValueError:
        dt = datetime.datetime.strptime(raw_detected, "%Y-%m-%d %H:%M:%S")
    if dt.tzinfo is not None:
        dt = dt.astimezone(BEIJING_TZ).replace(tzinfo=None)
    return dt


def scan_pool(
    database: Optional[Path] = None,
    *,
    symbols: Optional[Sequence[str]] = None,
) -> list[WatchlistCandidateRecord]:
    """执行核心白名单多周期趋势、流畅度与 1h ATR 动态保本扫描并写入 SQLite。"""
    watchlist = (
        [normalize_futures_symbol(s) for s in symbols if str(s).strip()]
        if symbols is not None
        else get_watchlist_symbols()
    )
    if not watchlist:
        raise RuntimeError("观察池白名单为空，请检查 WATCHLIST_SYMBOLS 配置。")

    atr_cfg = get_atr_trailing_config()
    atr_period = int(atr_cfg["atr_period"])
    db_path = resolve_database_path(database) or DEFAULT_DB_PATH
    now_ts = time.time()

    with HttpClient(max_per_host=16) as client:
        binance_endpoints = {
            "exchangeInfo": f"{BINANCE_FUTURES_BASE_URL}/fapi/v1/exchangeInfo",
            "ticker24hr": f"{BINANCE_FUTURES_BASE_URL}/fapi/v1/ticker/24hr",
            "premiumIndex": f"{BINANCE_FUTURES_BASE_URL}/fapi/v1/premiumIndex",
            "fundingInfo": f"{BINANCE_FUTURES_BASE_URL}/fapi/v1/fundingInfo",
        }
        with ThreadPoolExecutor(max_workers=4) as executor:
            futs = {
                key: executor.submit(
                    client.request_json,
                    url,
                    timeout=15.0,
                    max_retries=2,
                    backoff_base=0.8,
                )
                for key, url in binance_endpoints.items()
            }
            ex_info = futs["exchangeInfo"].result()
            tickers_list = futs["ticker24hr"].result()
            premiums_list = futs["premiumIndex"].result()
            funding_infos = futs["fundingInfo"].result()

        if not isinstance(ex_info, dict) or not isinstance(ex_info.get("symbols"), list):
            raise RuntimeError(f"Unexpected /fapi/v1/exchangeInfo payload: {type(ex_info).__name__}")
        if not isinstance(tickers_list, list):
            raise RuntimeError(f"Unexpected /fapi/v1/ticker/24hr payload: {type(tickers_list).__name__}")
        if not isinstance(premiums_list, list):
            raise RuntimeError(f"Unexpected /fapi/v1/premiumIndex payload: {type(premiums_list).__name__}")
        if not isinstance(funding_infos, list):
            raise RuntimeError(f"Unexpected /fapi/v1/fundingInfo payload: {type(funding_infos).__name__}")

        symbol_meta = {s["symbol"]: s for s in ex_info["symbols"]}
        tickers = {t["symbol"]: t for t in tickers_list}
        premiums = {p["symbol"]: p for p in premiums_list}
        funding_intervals = {item["symbol"]: int(item["fundingIntervalHours"]) for item in funding_infos}

        valid_targets: list[tuple[int, str, dict[str, Any], dict[str, Any], int]] = []
        for order_idx, sym in enumerate(watchlist):
            meta = symbol_meta.get(sym)
            if meta is None or meta.get("status") != "TRADING" or meta.get("contractType") != "PERPETUAL":
                print(f"⚠️ 观察池标的 {sym} 非币安可交易永续合约，已跳过。")
                continue
            if sym not in tickers or sym not in premiums:
                print(f"⚠️ 观察池标的 {sym} 缺少实时行情或费率数据，已跳过。")
                continue
            interval_h = funding_intervals.get(sym, 8)
            if interval_h <= 0:
                raise ValueError(f"Invalid fundingIntervalHours for {sym}: {interval_h}")
            valid_targets.append((order_idx, sym, tickers[sym], premiums[sym], interval_h))

        if not valid_targets:
            raise RuntimeError("❌ 致命异常：观察池中没有有效的币安永续合约标的，拒绝写入 SQLite！")

        print(f"[*] 正在并发拉取 {len(valid_targets)} 个核心标的的 15m/1h/4h/1d K线与 OI 持仓量...")
        get_server_time_ms()

        def _fetch_oi(sym: str) -> Optional[float]:
            try:
                oi_resp = client.request_json(
                    f"{BINANCE_FUTURES_BASE_URL}/fapi/v1/openInterest?symbol={sym}",
                    timeout=10.0,
                    max_retries=1,
                    backoff_base=0.5,
                )
                if isinstance(oi_resp, dict) and oi_resp.get("openInterest") is not None:
                    parsed_oi = float(oi_resp["openInterest"])
                    if math.isfinite(parsed_oi) and parsed_oi >= 0:
                        return parsed_oi
            except (HttpError, ValueError, TypeError) as exc:
                print(f"⚠️ 拉取 {sym} 持仓量失败（忽略不影响主流程）: {exc}")
            return None

        # Flatten all (symbol x 5) HTTP requests into one parallel wave instead of 5 sequential RTTs/symbol.
        kline_specs: tuple[tuple[str, int], ...] = (("15m", 120), ("1h", 168), ("4h", 120), ("1d", 90))
        bundles: dict[str, dict[str, Any]] = {
            sym: {"open_interest": None} for _, sym, _, _, _ in valid_targets
        }
        bundle_errors: dict[str, str] = {}
        max_workers = min(20, max(4, len(valid_targets) * 5))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            task_futs: dict[Any, tuple[str, str]] = {}
            for _, sym, _, _, _ in valid_targets:
                for iv, lim in kline_specs:
                    fut = executor.submit(
                        get_closed_candles, sym, interval=iv, limit=lim, allow_empty=True, session=client, backoff=0.5
                    )
                    task_futs[fut] = (sym, iv)
                task_futs[executor.submit(_fetch_oi, sym)] = (sym, "open_interest")

            for fut in as_completed(task_futs):
                sym, field = task_futs[fut]
                try:
                    bundles[sym][field] = fut.result()
                except (HttpError, BinanceAPIError) as exc:
                    if field != "open_interest":
                        bundle_errors.setdefault(sym, str(exc))

        for bad_sym in list(bundle_errors):
            bundles.pop(bad_sym, None)

        if bundle_errors:
            preview = "; ".join(f"{s}: {m}" for s, m in list(bundle_errors.items())[:5])
            if not bundles:
                raise RuntimeError(f"❌ 核心标的 K 线全部拉取失败: {preview}")
            print(f"⚠️ 跳过拉取失败标的 ({len(bundle_errors)} 个): {preview}")

    res_state = db_store.load_resonance_state(db_path)
    raw_history = res_state.get("history", {})
    if not isinstance(raw_history, dict):
        raise ValueError(f"Corrupt resonance_state.history: expected dict, got {type(raw_history).__name__}")

    prev_regime_detected: dict[str, tuple[str, str]] = {}
    prev_snapshot = db_store.load_candidates(db_path)
    if prev_snapshot is not None:
        _, prev_json = prev_snapshot
        prev_items = json.loads(prev_json)
        if not isinstance(prev_items, list):
            raise ValueError(f"Corrupt candidate_snapshot payload: expected list, got {type(prev_items).__name__}")
        for item in prev_items:
            if (
                isinstance(item, dict)
                and isinstance(item.get("symbol"), str)
                and isinstance(item.get("regime"), str)
                and isinstance(item.get("regime_detected_at"), str)
                and item["regime_detected_at"].strip()
            ):
                prev_regime_detected[item["symbol"]] = (item["regime"], item["regime_detected_at"].strip())

    records: list[WatchlistCandidateRecord] = []
    for order_idx, sym, tick, prem, interval_h in valid_targets:
        bundle = bundles.get(sym)
        if bundle is None:
            continue

        last_price = float(tick["lastPrice"])
        high_24h = float(tick["highPrice"])
        low_24h = float(tick["lowPrice"])
        price_chg_24h = float(tick["priceChangePercent"])
        vol_24h_usd = float(tick["quoteVolume"])
        fr = float(prem["lastFundingRate"])
        fr_4h_pct = round(fr * (4.0 / interval_h) * 100.0, 4)
        fr_pct = round(fr * 100.0, 4)

        oi_val: Optional[float] = bundle["open_interest"]
        oi_usd = round(oi_val * last_price, 2) if (oi_val is not None and last_price > 0) else None

        bars_15m = bundle["15m"]
        bars_1h = bundle["1h"]
        bars_4h = bundle["4h"]
        bars_1d = bundle["1d"]

        trend_15m, _, _, _ = evaluate_timeframe_trend(bars_15m, fast=5, slow=10)
        trend_1h, ema5_1h, ema10_1h, ema_spread_1h = evaluate_timeframe_trend(bars_1h, fast=5, slow=10)
        trend_4h, ema5_4h, ema10_4h, ema_spread_4h = evaluate_timeframe_trend(bars_4h, fast=5, slow=10)
        trend_1d, _, _, _ = evaluate_timeframe_trend(bars_1d, fast=5, slow=10)

        atr_1h = calc_wilder_atr(bars_1h, period=atr_period)
        atr_1h_pct = round((atr_1h / last_price) * 100.0, 4) if (atr_1h is not None and last_price > 0) else None
        atr_15m = calc_wilder_atr(bars_15m, period=atr_period)
        atr_15m_pct = round((atr_15m / last_price) * 100.0, 4) if (atr_15m is not None and last_price > 0) else None

        if atr_1h_pct is not None and atr_1h_pct > 0:
            atr_act_pct, atr_lock_pct = compute_atr_trailing_params(atr_1h_pct, atr_cfg)
        else:
            atr_act_pct, atr_lock_pct = None, None

        adx_1h = calc_adx(bars_1h, period=14)
        closes_1h = [float(b["close"]) for b in bars_1h]
        er_1h = calc_efficiency_ratio(closes_1h, period=20)
        wick_ratio_1h = calc_wick_ratio(bars_1h, lookback=12)
        smoothness = compute_smoothness_score(adx_1h, er_1h, wick_ratio_1h)

        regime, bias = classify_market_regime(trend_1h, trend_4h, adx_1h, er_1h)
        is_actionable = regime in ACTIONABLE_REGIMES
        is_trend_long = regime == "TREND_LONG"
        is_trend_short = regime == "TREND_SHORT"
        is_pullback = regime in ("PULLBACK_LONG", "PULLBACK_SHORT")
        is_range = regime == "RANGE"

        f_dt = _parse_detected_datetime(sym, regime, raw_history, prev_regime_detected)
        if f_dt is not None:
            f_ts = f_dt.replace(tzinfo=BEIJING_TZ).timestamp()
            dur_h = max(0, int((now_ts - f_ts) // 3600))
            detected_str = f_dt.strftime("%Y-%m-%d %H:%M:%S")
            ent_str = f_dt.strftime("%m-%d %H:%M")
        else:
            dur_h = 0
            now_dt = datetime.datetime.fromtimestamp(now_ts, BEIJING_TZ)
            detected_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")
            ent_str = now_dt.strftime("%m-%d %H:%M")

        atr_hint = (
            f" · 1h ATR {atr_1h_pct:.2f}% (保本+{atr_act_pct:.2f}%/锁+{atr_lock_pct:.2f}%)"
            if (atr_1h_pct is not None and atr_act_pct is not None and atr_lock_pct is not None)
            else ""
        )
        if regime == "TREND_LONG":
            zones = ["流畅多头"]
            regime_score = 3
            status = f"📈 流畅多头：4h+1h 顺势推进 (ADX {adx_1h or 0:.1f} / ER {er_1h or 0:.2f}){atr_hint}"
        elif regime == "TREND_SHORT":
            zones = ["流畅空头"]
            regime_score = 3
            status = f"📉 流畅空头：4h+1h 顺势下行 (ADX {adx_1h or 0:.1f} / ER {er_1h or 0:.2f}){atr_hint}"
        elif regime == "PULLBACK_LONG":
            zones = ["多头回踩", "待15m画线"]
            regime_score = 2
            status = f"🎯 多头回踩蓄势：4h多头/1h回踩，适宜绘制 15m 下降趋势线等突破做多{atr_hint}"
        elif regime == "PULLBACK_SHORT":
            zones = ["空头反抽", "待15m画线"]
            regime_score = 2
            status = f"🎯 空头反抽蓄势：4h空头/1h反抽，适宜绘制 15m 上升趋势线等跌破做空{atr_hint}"
        else:
            zones = ["震荡观望"]
            regime_score = 1
            status = f"⏸️ 震荡观望：均线粘合或趋势效率不足 (ADX {adx_1h or 0:.1f} / ER {er_1h or 0:.2f}){atr_hint}"

        records.append({
            "symbol": sym,
            "base": sym.removesuffix("USDT"),
            "watchlist_order": order_idx,
            "price": last_price,
            "high_24h": round(high_24h, 8),
            "low_24h": round(low_24h, 8),
            "price_chg_24h": price_chg_24h,
            "volume_24h_usd": vol_24h_usd,
            "open_interest": round(oi_val, 4) if oi_val is not None else None,
            "open_interest_usd": oi_usd,
            "funding_interval_hours": interval_h,
            "funding_rate_pct": fr_pct,
            "funding_rate_4h_pct": fr_4h_pct,
            "is_neg_funding": fr_4h_pct < 0,
            "trend_15m": trend_15m,
            "trend_1h": trend_1h,
            "trend_4h": trend_4h,
            "trend_1d": trend_1d,
            "ema5_1h": ema5_1h,
            "ema10_1h": ema10_1h,
            "ema_spread_pct": ema_spread_1h,
            "ema5_4h": ema5_4h,
            "ema10_4h": ema10_4h,
            "ema_spread_4h_pct": ema_spread_4h,
            "atr_1h": round(atr_1h, 8) if atr_1h is not None else None,
            "atr_1h_pct": atr_1h_pct,
            "atr_15m_pct": atr_15m_pct,
            "atr_activation_pct": atr_act_pct,
            "atr_lock_pct": atr_lock_pct,
            "adx_1h": adx_1h,
            "er_1h": er_1h,
            "wick_ratio_1h": wick_ratio_1h,
            "smoothness_score": smoothness,
            "regime": regime,
            "bias": bias,
            "is_actionable": is_actionable,
            "is_trend_long": is_trend_long,
            "is_trend_short": is_trend_short,
            "is_pullback": is_pullback,
            "is_range": is_range,
            "regime_duration_hours": dur_h,
            "regime_entry_time": ent_str,
            "regime_detected_at": detected_str,
            "zones": zones,
            "regime_score": regime_score,
            "status": status,
        })

    if not records:
        raise RuntimeError("❌ 未能生成任何有效观察池标的快照，拒绝写入 SQLite！")

    records.sort(key=lambda x: (x["watchlist_order"], -x["regime_score"], -x["smoothness_score"]))

    updated_at = db_store.now_beijing_iso()
    db_store.publish_candidates(db_path, records, updated_at=updated_at)

    _dir_sym = {"BULL": "↑", "BEAR": "↓", "NEUTRAL": "·"}
    print(f"\n✅ 主流趋势观察池扫描完成！核心标的共 {len(records)} 个：")
    for c in records:
        atr_str = f"{c['atr_1h_pct']:.2f}%" if c["atr_1h_pct"] is not None else "--"
        act_str = f"+{c['atr_activation_pct']:.2f}%/+{c['atr_lock_pct']:.2f}%" if c["atr_activation_pct"] is not None else "--"
        tf_flags = "/".join(_dir_sym.get(c[k], "·") for k in ("trend_15m", "trend_1h", "trend_4h", "trend_1d"))
        print(
            f"  • {c['symbol']:10s} | 状态:{c['regime']:14s} | "
            f"15m/1h/4h/1d:{tf_flags} | "
            f"1h ATR:{atr_str:>6s} (保本:{act_str}) | ADX:{c['adx_1h'] or 0:4.1f} | ER:{c['er_1h'] or 0:.2f}"
        )
    return records


def main() -> None:
    parser = argparse.ArgumentParser(description="主流趋势双向观察池多周期与 ATR 扫描引擎")
    parser.add_argument(
        "--database",
        type=Path,
        default=None,
        help="SQLite 数据库路径（默认读取 COIN_DATABASE 或 runs/account.sqlite3）",
    )
    parser.add_argument(
        "--symbols",
        type=str,
        default=None,
        help="覆盖观察池白名单（逗号分隔，例如 BTCUSDT,ETHUSDT,ZECUSDT）",
    )
    args = parser.parse_args()
    override_syms = (
        [s.strip() for s in args.symbols.split(",") if s.strip()]
        if args.symbols
        else None
    )
    scan_pool(database=args.database, symbols=override_syms)


if __name__ == "__main__":
    main()
