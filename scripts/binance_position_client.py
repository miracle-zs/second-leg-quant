#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
币安合约实时多空持仓同步客户端 (Binance USDⓈ-M Futures Bidirectional Position Client)
==============================================================================
1. 复用 scripts/binance_client.py 的统一 BinanceFuturesClient。
2. 与本地 SQLite 风控持仓存储 (PositionStore / open_positions + position_history) 执行多空双向自动同步:
   - 同步 LONG 与 SHORT 全部活跃持仓，按 (symbol, side) 复合键隔离单向反手与双向持仓模式。
   - 新开仓或均价变化 -> 计算并锁定开仓时的 1h ATR(14) 波动率基准与动态移动保本阈值 (activation_pct / lock_pct)。
   - 趋势线匹配优先 1h 风控线，若未在 1h 图补画则自动回退 15m 入场线；后续一旦检测到 1h 线自动升级绑定。
   - 币安已平仓 -> 自动归档至 position_history 历史记录。
"""

from __future__ import annotations

import logging
import math
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from binance_client import BinanceAPIError, BinanceFuturesClient  # noqa: E402
from config import (  # noqa: E402
    DEFAULT_TV_LAYOUT_ID,
    compute_atr_trailing_params,
    get_atr_trailing_config,
    normalize_position_side,
)
import scan_second_leg_pool as scanner  # noqa: E402
import tv_trendline_engine as tve  # noqa: E402

logger = logging.getLogger("binance_client")


def _trendline_is_1h(line: Optional[Mapping[str, Any]]) -> bool:
    if not isinstance(line, Mapping):
        return False
    return str(line.get("interval") or "").strip().upper() in ("60", "60M", "1H")


def select_best_position_trendline(
    lines: Optional[list[dict[str, Any]]],
    current_time: Optional[float] = None,
    *,
    side: str = "LONG",
    prefer_1h: bool = True,
) -> Optional[dict[str, Any]]:
    """
    从同一币种的多条规范化 TradingView 画线中筛选最适合作为持仓 1h 风控止损线的趋势线：
    1. 优先级：有效 1h 线 (interval 60/1H, 168h内) > 有效 15m 线 (interval 15/15M, 72h内)。
    2. 同周期方向偏好：
       - 1h 线：LONG 优先上行支撑线 (slope >= 0)，SHORT 优先下行压力线 (slope <= 0)。
       - 15m 回退线：LONG 优先下行突破线 (slope <= 0)，SHORT 优先上行跌破线 (slope >= 0)。
    3. 其次按最近更新时间降序选取。
    """
    if not lines:
        return None
    norm_side = normalize_position_side(side)
    valid: list[tuple[int, int, int, dict[str, Any]]] = []
    for line in lines:
        if not isinstance(line, Mapping):
            logger.warning("跳过非字典格式的趋势线条目: %r", line)
            continue
        line_dict = dict(line)
        is_1h = tve.is_valid_1h_trendline(line_dict, current_time=current_time)
        is_15m = (not is_1h) and tve.is_valid_15m_trendline(line_dict, current_time=current_time)
        if not (is_1h or is_15m):
            continue
        try:
            raw_p1 = line_dict["p1"]
            raw_p2 = line_dict["p2"]
            raw_t1 = line_dict["t1"]
            raw_t2 = line_dict["t2"]
            if any(isinstance(v, bool) for v in (raw_p1, raw_p2, raw_t1, raw_t2)):
                raise TypeError("boolean trendline coordinate")
            p1 = float(raw_p1)
            p2 = float(raw_p2)
            t1 = int(raw_t1)
            t2 = int(raw_t2)
            s_time = line_dict.get("server_update_time")
            recency = int(s_time) if s_time is not None else max(t1, t2)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("跳过畸形趋势线 (%s): %s", line_dict.get("id"), exc)
            continue
        if not math.isfinite(p1) or not math.isfinite(p2) or p1 <= 0 or p2 <= 0 or t1 == t2:
            logger.warning(
                "跳过无效几何参数趋势线 (%s): p1=%r p2=%r t1=%r t2=%r",
                line_dict.get("id"), p1, p2, t1, t2,
            )
            continue

        slope_prod = (p2 - p1) * (t2 - t1)
        if is_1h:
            tier = 2 if prefer_1h else 1
            dir_match = 1 if ((norm_side == "LONG" and slope_prod >= 0) or (norm_side == "SHORT" and slope_prod <= 0)) else 0
        else:
            tier = 1 if prefer_1h else 2
            dir_match = 1 if ((norm_side == "LONG" and slope_prod <= 0) or (norm_side == "SHORT" and slope_prod >= 0)) else 0
        valid.append((tier, dir_match, recency, line_dict))

    if not valid:
        return None
    valid.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return valid[0][3]


def _resolve_atr_metadata(
    symbol: str,
    atr_cfg: Mapping[str, float],
    atr_fetcher: Optional[Callable[[str], tuple[float, float]]],
    atr_cache: dict[str, Optional[tuple[float, float]]],
) -> dict[str, Any]:
    if symbol not in atr_cache:
        try:
            if atr_fetcher is not None:
                res = atr_fetcher(symbol)
            else:
                res = scanner.fetch_symbol_atr_1h(symbol, period=int(atr_cfg["atr_period"]))
            atr_cache[symbol] = res
        except (BinanceAPIError, ValueError, TimeoutError, OSError) as exc:
            logger.warning("拉取 %s 1h ATR 基准失败，待下轮重试: %s", symbol, exc)
            atr_cache[symbol] = None

    fetched = atr_cache[symbol]
    if fetched is None:
        return {}
    atr_val, atr_pct = fetched
    act_pct, lock_pct = compute_atr_trailing_params(atr_pct, atr_cfg)
    return {
        "entry_atr_1h": atr_val,
        "entry_atr_1h_pct": atr_pct,
        "trailing_activation_pct": act_pct,
        "trailing_lock_pct": lock_pct,
        "trailing_mode": "ATR",
        "risk_interval": "1h",
    }


def sync_binance_positions(
    client: BinanceFuturesClient,
    pos_store: Any,
    layout_id: str = DEFAULT_TV_LAYOUT_ID,
    *,
    load_drawings: Optional[Callable[[str], dict[str, list[dict[str, Any]]]]] = None,
    atr_fetcher: Optional[Callable[[str], tuple[float, float]]] = None,
    atr_cfg: Optional[Mapping[str, float]] = None,
) -> dict[str, Any]:
    """
    自动双向同步币安实盘多头与空头持仓到本地 PositionStore（按 (symbol, side) 隔离）。
    """
    if not client.is_configured():
        logger.info("ℹ️ 币安 API 未配置，维持手动/本地持仓管理模式。")
        return {
            "synced": False,
            "reason": "API_NOT_CONFIGURED",
            "active_count": len(pos_store.get_open_positions()),
            "new_added": [],
            "auto_closed": [],
        }

    try:
        active_positions = client.get_active_positions(include_short=True)
    except BinanceAPIError as e:
        logger.warning("同步币安持仓快照失败: %s", e)
        return {
            "synced": False,
            "reason": "POSITION_SNAPSHOT_FAILED",
            "active_count": len(pos_store.get_open_positions()),
            "new_added": [],
            "auto_closed": [],
        }

    resolved_atr_cfg = dict(atr_cfg) if atr_cfg is not None else get_atr_trailing_config()
    binance_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for p in active_positions:
        side = normalize_position_side(p.get("side"), signed_amount=p.get("signed_amount"))
        binance_by_key[(p["symbol"], side)] = {**p, "side": side}

    new_added: list[str] = []
    auto_closed: list[str] = []

    pre_open_by_key = {
        (p["symbol"], normalize_position_side(p.get("side"))): p
        for p in pos_store.get_open_positions()
    }
    need_drawings = any(
        key not in pre_open_by_key or not _trendline_is_1h(pre_open_by_key[key].get("trendline"))
        for key in binance_by_key
    )

    drawings_map: dict[str, list[dict[str, Any]]] = {}
    if need_drawings:
        try:
            raw_drawings = (
                load_drawings(layout_id)
                if load_drawings is not None
                else tve.get_layout_drawings(layout_id, cache_ttl_sec=60.0)
            )
        except (BinanceAPIError, tve.TradingViewError, TimeoutError, OSError) as e:
            logger.warning("同步拉取 TV 画线失败: %s", e)
        else:
            if not isinstance(raw_drawings, Mapping):
                raise TypeError(
                    f"Expected mapping from load_drawings({layout_id!r}), got {type(raw_drawings).__name__}"
                )
            drawings_map = dict(raw_drawings)

    # Pre-fetch 1h ATR outside the SQLite write transaction for any new/entry-changed/uninitialized positions
    atr_cache: dict[str, Optional[tuple[float, float]]] = {}
    atr_meta_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    for key, b_pos in binance_by_key.items():
        sym, _ = key
        existing = pre_open_by_key.get(key)
        needs_atr = existing is None or existing.get("entry_atr_1h_pct") is None
        if existing is not None:
            old_e = float(existing["entry_price"])
            new_e = float(b_pos["entry_price"])
            if abs(old_e - new_e) / max(abs(new_e), 1e-12) > 1e-5:
                needs_atr = True
        if needs_atr:
            atr_meta_by_key[key] = _resolve_atr_metadata(sym, resolved_atr_cfg, atr_fetcher, atr_cache)

    with pos_store.transaction():
        current_open_by_key = {
            (p["symbol"], normalize_position_side(p.get("side"))): p
            for p in pos_store.get_open_positions()
        }
        dirty = False

        for key, b_pos in binance_by_key.items():
            sym, side = key
            if key not in current_open_by_key:
                matched_lines = drawings_map.get(sym)
                matched_trendline = select_best_position_trendline(matched_lines, side=side)
                atr_meta = atr_meta_by_key.get(key) or {}
                mark_val = float(b_pos["mark_price"])
                entry_val = float(b_pos["entry_price"])
                init_high = max(mark_val, entry_val) if mark_val > 0 else entry_val
                init_low = min(mark_val, entry_val) if mark_val > 0 else entry_val
                notes = f"Binance Real-Time Auto-Sync ({side}, Leverage: {b_pos['leverage']}x)"
                pos_store.add_position(
                    symbol=sym,
                    entry_price=entry_val,
                    amount=b_pos["amount"],
                    trendline=matched_trendline,
                    notes=notes,
                    side=side,
                    source="BINANCE_SYNC",
                    leverage=b_pos["leverage"],
                    mark_price=b_pos["mark_price"],
                    current_price=b_pos["mark_price"],
                    highest_price=init_high,
                    lowest_price=init_low,
                    save=False,
                    **atr_meta,
                )
                dirty = True
                new_added.append(f"{sym}:{side}" if side == "SHORT" else sym)
                logger.info(
                    "⚡ [币安实盘自动同步] 发现新开%s仓: %s @ %s (数量: %s, ATR保本: %s)",
                    "空" if side == "SHORT" else "多",
                    sym,
                    b_pos["entry_price"],
                    b_pos["amount"],
                    f"+{atr_meta['trailing_activation_pct']}%/+{atr_meta['trailing_lock_pct']}%"
                    if atr_meta.get("trailing_activation_pct") is not None
                    else "待计算",
                )
                continue

            local_p = current_open_by_key[key]
            old_entry = float(local_p["entry_price"])
            new_entry = float(b_pos["entry_price"])
            entry_changed = abs(old_entry - new_entry) / max(abs(new_entry), 1e-12) > 1e-5
            old_amount = float(local_p["amount"])
            new_amount = float(b_pos["amount"])
            amount_changed = abs(old_amount - new_amount) > max(1e-12, max(abs(old_amount), abs(new_amount)) * 1e-6)

            if entry_changed:
                logger.info(
                    "🔄 [币安实盘自动同步] 更新 %s [%s] 持仓均价: %s -> %s",
                    sym, side, local_p["entry_price"], b_pos["entry_price"],
                )
                local_p["entry_price"] = b_pos["entry_price"]
                local_p["trailing_stop_triggered"] = False
                local_p["trailing_stop_price"] = None
                local_p["profit_lock_notified"] = False
                local_p["stop_loss_notified"] = False
                mark_val = float(b_pos["mark_price"])
                entry_val = float(b_pos["entry_price"])
                local_p["highest_price"] = max(mark_val, entry_val) if mark_val > 0 else entry_val
                local_p["lowest_price"] = min(mark_val, entry_val) if mark_val > 0 else entry_val
                for pending_key in (
                    "trailing_stop_activated_at",
                    "pending_stop_loss_candle",
                    "pending_trailing_activation_price",
                    "pending_profit_lock_price",
                ):
                    local_p.pop(pending_key, None)
                atr_meta = atr_meta_by_key.get(key) or {}
                if atr_meta:
                    local_p.update(atr_meta)
                else:
                    for stale_atr_key in ("entry_atr_1h", "entry_atr_1h_pct", "trailing_activation_pct", "trailing_lock_pct"):
                        local_p.pop(stale_atr_key, None)
                dirty = True
            elif local_p.get("entry_atr_1h_pct") is None and atr_meta_by_key.get(key):
                local_p.update(atr_meta_by_key[key])
                dirty = True

            if amount_changed:
                local_p["amount"] = b_pos["amount"]
                dirty = True

            # Match trendline if missing, OR auto-upgrade a 15m fallback line when a 1h line appears
            if drawings_map and not _trendline_is_1h(local_p.get("trendline")):
                matched_trendline = select_best_position_trendline(drawings_map.get(sym), side=side)
                if matched_trendline is not None and (
                    not local_p.get("trendline") or _trendline_is_1h(matched_trendline)
                ):
                    local_p["trendline"] = matched_trendline
                    dirty = True

            if local_p.get("leverage") != b_pos["leverage"]:
                local_p["leverage"] = b_pos["leverage"]
                dirty = True
            if b_pos["mark_price"] > 0:
                if local_p.get("mark_price") != b_pos["mark_price"]:
                    local_p["mark_price"] = b_pos["mark_price"]
                    dirty = True
                if not local_p.get("current_price") or float(local_p["current_price"]) <= 0:
                    local_p["current_price"] = b_pos["mark_price"]
                    dirty = True

        for p in list(pos_store.get_open_positions()):
            sym = p["symbol"]
            side = normalize_position_side(p.get("side"))
            key = (sym, side)
            if p.get("source") == "BINANCE_SYNC" and key not in binance_by_key:
                exit_price = p.get("mark_price") or p.get("current_price")
                closed_p = pos_store.close_position(
                    sym,
                    reason="BINANCE_POSITION_CLOSED",
                    exit_price=exit_price,
                    side=side,
                    save=False,
                )
                if closed_p:
                    dirty = True
                    auto_closed.append(f"{sym}:{side}" if side == "SHORT" else sym)
                    logger.info("🏁 [币安实盘自动同步] 监测到币安已平仓，自动归档: %s [%s]", sym, side)

        if dirty:
            pos_store.save()

    return {
        "synced": True,
        "reason": "OK",
        "active_count": len(active_positions),
        "new_added": new_added,
        "auto_closed": auto_closed,
        "active_positions": active_positions,
    }


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    client = BinanceFuturesClient.from_env()
    print(f"Binance Futures Client: Configured={client.is_configured()}")
    if client.is_configured():
        server_ts = client.get_server_time()
        print(f"Server Time: {server_ts}")
        positions = client.get_active_positions(include_short=True)
        print(f"Active Positions ({len(positions)}):")
        for p in positions:
            print(
                f"  - {p['symbol']} [{p['side']}]: {p['amount']} @ {p['entry_price']} "
                f"(mark: {p['mark_price']}, pnl: {p['unrealized_pnl']})"
            )
    else:
        print("Tip: Set BINANCE_API_KEY and BINANCE_API_SECRET env variables to test live positions.")
