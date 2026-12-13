#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
账户量化风控数据分析引擎 (Account Quant Analytics Engine)
==============================================================================
Orchestrator & CLI tying together:
1. `ledger_sync`: Binance `/fapi/v1/income` & `/fapi/v1/userTrades` incremental SQLite sync.
2. `trade_reconstructor` & `trade_enrichment`: FIFO trade reconstruction & metadata enrichment.
3. `quant_metrics`: Single-pass income aggregation, Sharpe/Sortino, equity curve & daily PnL.
4. `db_store`: Unified SQLite persistence (positions, history, ledger, snapshots).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import math
from pathlib import Path
import sys
from typing import Any, Dict, List, Mapping, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from binance_client import BinanceAPIError, BinanceFuturesClient  # noqa: E402
from config import (  # noqa: E402
    DEFAULT_DB_PATH,
    get_beijing_time_str,
    resolve_database_path,
)
import db_store  # noqa: E402
from ledger_sync import sync_db_ledger, try_incremental_ledger_sync  # noqa: E402
from quant_metrics import (  # noqa: E402
    aggregate_income_ledger,
    append_incremental_equity_point,
    build_db_daily_pnl,
    build_db_equity_curve,
    build_income_breakdown,
    build_pnl_distribution,
    calculate_quant_risk_metrics,
)
from trade_enrichment import (  # noqa: E402
    merge_active_positions,
    parse_to_timestamp,
)
from trade_reconstructor import reconstruct_binance_trades  # noqa: E402

logger = logging.getLogger("account_analytics")


class AccountAnalyticsEngine:
    """账户量化风控数据分析与指标聚合引擎。"""

    def __init__(
        self,
        client: Optional[Any] = None,
        fee_rate: float = 0.0005,
        default_leverage: Optional[int] = None,
    ) -> None:
        self.fee_rate = float(fee_rate)
        if default_leverage is not None:
            lev_val = int(default_leverage)
            if lev_val <= 0:
                raise ValueError(f"default_leverage must be positive, got {default_leverage!r}")
            self.default_leverage: Optional[int] = lev_val
        else:
            self.default_leverage = None
        self.client = client if client is not None else BinanceFuturesClient.from_env()

    def fetch_binance_data(self) -> Tuple[Optional[dict], List[dict], dict]:
        """
        拉取币安实盘合约账户与活跃持仓快照（资金流水由 ledger_sync 增量同步）。
        仅捕获明确的接口/网络异常 (BinanceAPIError / TimeoutError / OSError)，不吞掉内部逻辑 Bug。
        """
        api_status = {
            "configured": False,
            "connected": False,
            "positions_available": False,
            "income_available": False,
            "status_code": 0,
            "message": "Binance account request failed",
            "mode": "API_ERROR",
            "last_sync": get_beijing_time_str(),
        }

        if not self.client.is_configured():
            api_status["status_code"] = "NOT_CONFIGURED"
            api_status["message"] = "Binance API keys not configured"
            api_status["mode"] = "NOT_CONFIGURED"
            logger.warning("⚠️ 币安 API 凭证未配置 (NOT_CONFIGURED)。")
            return None, [], api_status

        api_status["configured"] = True

        # Fetch /fapi/v2/account and /fapi/v2/positionRisk concurrently to halve REST round-trip latency.
        with ThreadPoolExecutor(max_workers=2) as pool:
            acct_fut = pool.submit(self.client.get_account_info)
            pos_fut = pool.submit(self.client.get_active_positions, include_short=True)

            try:
                account_info = acct_fut.result()
                if not isinstance(account_info, dict):
                    raise BinanceAPIError(
                        "Invalid /fapi/v2/account response",
                        code="INVALID_RESPONSE",
                        endpoint="/fapi/v2/account",
                    )
            except (BinanceAPIError, TimeoutError, OSError) as e:
                code = e.code if isinstance(e, BinanceAPIError) and e.code is not None else -1
                api_status["status_code"] = code
                api_status["message"] = str(e)
                logger.warning("⚠️ 币安 /fapi/v2/account 请求异常 [%s]: %s。", code, e)
                return None, [], api_status

            active_positions_binance: List[dict] = []
            try:
                pos_data = pos_fut.result()
                if not isinstance(pos_data, list):
                    raise BinanceAPIError(
                        "Invalid /fapi/v2/positionRisk response",
                        code="INVALID_RESPONSE",
                        endpoint="/fapi/v2/positionRisk",
                    )
                active_positions_binance = list(pos_data)
                api_status["positions_available"] = True
            except (BinanceAPIError, TimeoutError, OSError) as e:
                api_status["positions_error"] = str(e)
                if isinstance(e, BinanceAPIError) and e.code is not None and api_status["status_code"] == 0:
                    api_status["status_code"] = e.code
                logger.warning("⚠️ 币安 /fapi/v2/positionRisk 查询失败: %s", e)

        api_status["connected"] = True
        api_status["status_code"] = 200
        if api_status["positions_available"]:
            api_status["mode"] = "BINANCE_SNAPSHOT_PENDING_INCOME"
            api_status["message"] = "Connected; pending incremental income sync"
        else:
            api_status["mode"] = "BINANCE_PARTIAL"
            api_status["message"] = "Binance position data unavailable"

        return account_info, active_positions_binance, api_status

    def load_local_positions_store(
        self, database: Optional[Path] = None
    ) -> Tuple[List[dict], List[dict]]:
        """Load open positions and closed position history from SQLite (`db_store`)."""
        db_path = resolve_database_path(database) or DEFAULT_DB_PATH
        return (
            db_store.load_open_positions(db_path),
            db_store.load_position_history(db_path),
        )

    def run(
        self,
        database: Optional[Path] = None,
        *,
        recording_start_ms: Optional[int] = None,
    ) -> dict:
        """执行账户数据拉取、交易重构、风控指标核算并持久化到 SQLite。"""
        db_path = resolve_database_path(database) or DEFAULT_DB_PATH

        account_info, active_positions_binance, api_status = self.fetch_binance_data()

        if api_status["mode"] == "NOT_CONFIGURED":
            raise BinanceAPIError(
                "币安 API 凭证未配置 (NOT_CONFIGURED)",
                code="NOT_CONFIGURED",
            )
        if api_status["mode"] != "BINANCE_SNAPSHOT_PENDING_INCOME":
            detail = (
                api_status.get("positions_error")
                or api_status.get("message")
                or "Unknown error"
            )
            code = api_status.get("status_code")
            raise RuntimeError(
                f"币安账户快照不完整 [{code}]: {detail}（保留上一次完整实盘快照）"
            )
        assert account_info is not None

        # O(1) incremental fast path when no new income/fills/position_history rows arrived.
        prefetched_delta = None
        if recording_start_ms is None:
            fast_res, prefetched_delta = try_incremental_ledger_sync(
                self.client,
                db_path,
                account_info,
                active_positions_binance,
                fee_rate=self.fee_rate,
                default_leverage=self.default_leverage,
            )
            if fast_res is not None:
                recording, cache_state, prev_snapshot = fast_res
                api_status["income_available"] = True
                api_status["mode"] = "BINANCE_REALTIME"
                api_status["message"] = "Connected to Binance Live Futures API"

                local_positions = db_store.load_open_positions(db_path)
                active_positions = merge_active_positions(
                    active_positions_binance,
                    local_positions,
                    default_leverage=self.default_leverage,
                )
                initial_equity = float(recording["initial_equity"])
                net_flow = float(cache_state["net_flow"])
                current_ms = int(recording["ledger_synced_until_ms"])
                last_obs = cache_state["last_obs_point"]
                prev_curve = list(prev_snapshot["equity_curve"])
                obs_count = int(cache_state.get("obs_count") or len(prev_curve))
                new_point, replaced_last, replaced_ts, new_peak_adj, new_peak_cap = append_incremental_equity_point(
                    last_obs,
                    curve_len=obs_count,
                    initial_equity=initial_equity,
                    net_flow=net_flow,
                    peak_adjusted_before_last=float(cache_state["peak_adjusted_before_last"]),
                    peak_capital_base_before_last=float(cache_state["peak_capital_base_before_last"]),
                    peak_adjusted_after_last=float(cache_state["peak_adjusted_after_last"]),
                    peak_capital_base_after_last=float(cache_state["peak_capital_base_after_last"]),
                    account_info=account_info,
                    current_ms=current_ms,
                )

                append_pt = (
                    db_store.slim_equity_curve_for_snapshot([new_point])[0]
                    if len(prev_curve) >= db_store._SNAPSHOT_MAX_EQUITY_POINTS
                    else new_point
                )
                if replaced_last and prev_curve:
                    prev_curve[-1] = append_pt
                else:
                    prev_curve.append(append_pt)

                summary = dict(prev_snapshot["summary"])
                total_equity = float(account_info["totalMarginBalance"])
                wallet_balance = float(account_info["totalWalletBalance"])
                available_margin = float(account_info["availableBalance"])
                total_unrealized_pnl = round(sum(float(p["unrealized_pnl"]) for p in active_positions), 4)
                total_position_margin = round(
                    sum(float(p["initial_margin"]) for p in active_positions if p.get("initial_margin") is not None),
                    4,
                )
                capital_base = initial_equity + max(0.0, net_flow)
                pt_dd_usd = max(
                    float(new_point["drawdown_usd"]),
                    float(new_point.get("bucket_max_dd_usd") or 0.0),
                )
                pt_dd_pct = max(
                    float(new_point["drawdown_pct"]),
                    float(new_point.get("bucket_max_dd_pct") or 0.0),
                )
                prev_mdd_usd = float(cache_state["max_dd_usd_before_last"] if replaced_last else cache_state["max_dd_usd"])
                prev_mdd_pct = float(cache_state["max_dd_pct_before_last"] if replaced_last else cache_state["max_dd_pct"])
                max_dd_usd = max(prev_mdd_usd, pt_dd_usd)
                max_dd_pct = max(prev_mdd_pct, pt_dd_pct)

                summary["total_equity"] = round(total_equity, 2)
                summary["wallet_balance"] = round(wallet_balance, 2)
                summary["available_margin"] = round(available_margin, 2)
                summary["position_margin"] = round(total_position_margin, 2)
                summary["total_unrealized_pnl"] = round(total_unrealized_pnl, 2)
                summary["open_trades"] = len(active_positions)
                summary["max_drawdown_usd"] = round(max_dd_usd, 2)
                summary["max_drawdown_pct"] = round(max_dd_pct, 2)
                summary["total_return_pct"] = (
                    round((total_equity - initial_equity - net_flow) / capital_base * 100.0, 2)
                    if capital_base > 0
                    else 0.0
                )

                next_cache = dict(cache_state)
                if not replaced_last:
                    next_cache["obs_count"] = obs_count + 1
                    next_cache["peak_adjusted_before_last"] = cache_state["peak_adjusted_after_last"]
                    next_cache["peak_capital_base_before_last"] = cache_state["peak_capital_base_after_last"]
                    next_cache["max_dd_usd_before_last"] = cache_state["max_dd_usd"]
                    next_cache["max_dd_pct_before_last"] = cache_state["max_dd_pct"]
                next_cache["peak_adjusted_after_last"] = new_peak_adj
                next_cache["peak_capital_base_after_last"] = new_peak_cap
                next_cache["max_dd_usd"] = max_dd_usd
                next_cache["max_dd_pct"] = max_dd_pct
                next_cache["last_obs_point"] = new_point

                report: Dict[str, Any] = {
                    "version": 1,
                    "generated_at": get_beijing_time_str(),
                    "data_source": "BINANCE_API",
                    "positions_source": "BINANCE_API",
                    "api_status": api_status,
                    "summary": summary,
                    "active_positions": active_positions,
                    "trade_history": prev_snapshot["trade_history"],
                    "equity_curve": prev_curve,
                    "daily_pnl": prev_snapshot["daily_pnl"],
                    "pnl_distribution": prev_snapshot["pnl_distribution"],
                    "income_breakdown": prev_snapshot["income_breakdown"],
                    "recording": recording,
                }
                db_store.publish_report(
                    db_path,
                    report,
                    (),
                    (),
                    incremental_equity_point=new_point,
                    replaced_equity_timestamp=replaced_ts,
                    analytics_cache_payload=next_cache,
                )
                logger.info("✅ 账户实盘快照已写入 SQLite (O(1)增量): %s", db_path)
                return report

        (
            recording,
            income_list,
            fills_list,
            new_income,
            new_fills,
            previous_report,
            effective_recording_start_ms,
        ) = sync_db_ledger(
            self.client,
            db_path,
            account_info,
            active_positions_binance,
            recording_start_ms,
            prefetched=prefetched_delta,
        )
        api_status["income_available"] = True
        api_status["mode"] = "BINANCE_REALTIME"
        api_status["message"] = "Connected to Binance Live Futures API"

        local_positions, local_history = self.load_local_positions_store(db_path)
        raw_pos_hist_count = len(local_history)
        cutoff = int(recording["start_ms"])
        income_list = [item for item in income_list if int(item["time"]) >= cutoff]
        filtered_local: List[dict] = []
        for trade in local_history:
            raw_closed = trade.get("closed_at")
            ts = parse_to_timestamp(raw_closed)
            if ts is None:
                raise ValueError(
                    f"Local position_history record for {trade.get('symbol')!r} has missing or unparseable closed_at: {raw_closed!r}"
                )
            if ts * 1000 >= cutoff:
                filtered_local.append(trade)
        local_history = filtered_local

        active_positions = merge_active_positions(
            active_positions_binance,
            local_positions,
            default_leverage=self.default_leverage,
        )

        trade_history, open_position_fee = reconstruct_binance_trades(
            income_list,
            local_history,
            fills=fills_list,
            fee_rate=self.fee_rate,
            default_leverage=self.default_leverage,
        )
        income_agg = aggregate_income_ledger(income_list, start_ms=cutoff)
        funding_fee_usdt = float(income_agg["funding_fee_usdt"])
        initial_equity = float(recording["initial_equity"])
        if not math.isfinite(initial_equity) or initial_equity < 0:
            raise ValueError(f"Invalid recording.initial_equity: {recording['initial_equity']!r}")
        curve_now_ms = (
            int(recording["ledger_synced_until_ms"])
            if recording.get("ledger_synced_until_ms") is not None
            else None
        )
        equity_curve_db, net_flow = build_db_equity_curve(
            recording,
            effective_recording_start_ms,
            previous_report,
            account_info,
            income_agg["transfers"],
            now_ms=curve_now_ms,
        )
        daily_pnl_db = build_db_daily_pnl(
            income_list,
            trade_history,
            initial_equity,
            income_agg=income_agg,
            start_ms=cutoff,
        )
        summary, equity_curve, daily_pnl = calculate_quant_risk_metrics(
            trades=trade_history,
            active_positions=active_positions,
            account_info=account_info,
            initial_capital=initial_equity,
            total_funding_fee=funding_fee_usdt,
            daily_pnl=daily_pnl_db,
            equity_curve=equity_curve_db,
        )
        equity_now = float(account_info["totalMarginBalance"])
        capital_base = initial_equity + max(0.0, net_flow)
        summary["initial_capital"] = round(initial_equity, 2)
        summary["total_return_pct"] = (
            round((equity_now - initial_equity - net_flow) / capital_base * 100.0, 2)
            if capital_base > 0
            else 0.0
        )
        summary["net_external_transfers"] = round(net_flow, 4)
        principal_source = "recording_start"

        income_breakdown = build_income_breakdown(
            summary=summary,
            open_position_fee=open_position_fee,
            income_agg=income_agg,
            income_available=api_status["income_available"],
            principal_source=principal_source,
        )

        report = {
            "version": 1,
            "generated_at": get_beijing_time_str(),
            "data_source": "BINANCE_API",
            "positions_source": "BINANCE_API",
            "api_status": api_status,
            "summary": summary,
            "active_positions": active_positions,
            "trade_history": trade_history,
            "equity_curve": equity_curve,
            "daily_pnl": daily_pnl,
            "pnl_distribution": build_pnl_distribution(trade_history),
            "income_breakdown": income_breakdown,
        }
        report["recording"] = recording

        # Build O(1) incremental cache state for subsequent runs when no new ledger rows arrive.
        def _pt_peak_adj(pt: Mapping[str, Any]) -> float:
            if pt.get("peak_adjusted_equity") is not None:
                return float(pt["peak_adjusted_equity"])
            return initial_equity + float(pt.get("cumulative_pnl") or 0.0) + float(pt.get("drawdown_usd") or 0.0)

        def _pt_peak_cap(pt: Mapping[str, Any]) -> float:
            if pt.get("peak_capital_base") is not None:
                return float(pt["peak_capital_base"])
            return max(initial_equity, _pt_peak_adj(pt))

        def _max_dd(pts: List[dict]) -> Tuple[float, float]:
            u = max(
                (max(float(p["drawdown_usd"]), float(p.get("bucket_max_dd_usd") or 0.0)) for p in pts),
                default=0.0,
            )
            pc = max(
                (max(float(p["drawdown_pct"]), float(p.get("bucket_max_dd_pct") or 0.0)) for p in pts),
                default=0.0,
            )
            return u, pc

        mdd_u_all, mdd_p_all = _max_dd(equity_curve)
        mdd_u_prev, mdd_p_prev = _max_dd(equity_curve[:-1]) if len(equity_curve) > 1 else (0.0, 0.0)
        prev_pt = equity_curve[-2] if len(equity_curve) >= 2 else None
        last_pt = equity_curve[-1]
        analytics_cache: Dict[str, Any] = {
            "version": 1,
            "start_ms": cutoff,
            "initial_equity": initial_equity,
            "fee_rate": self.fee_rate,
            "default_leverage": self.default_leverage,
            "income_count": len(income_list),
            "fills_count": len(fills_list),
            "position_history_count": raw_pos_hist_count,
            "obs_count": len(equity_curve),
            "net_flow": net_flow,
            "peak_adjusted_before_last": _pt_peak_adj(prev_pt) if prev_pt is not None else initial_equity,
            "peak_capital_base_before_last": _pt_peak_cap(prev_pt) if prev_pt is not None else initial_equity,
            "peak_adjusted_after_last": _pt_peak_adj(last_pt),
            "peak_capital_base_after_last": _pt_peak_cap(last_pt),
            "max_dd_usd_before_last": mdd_u_prev,
            "max_dd_pct_before_last": mdd_p_prev,
            "max_dd_usd": mdd_u_all,
            "max_dd_pct": mdd_p_all,
            "last_obs_point": last_pt,
        }

        db_store.publish_report(
            db_path,
            report,
            new_income,
            new_fills,
            analytics_cache_payload=analytics_cache,
        )
        logger.info("✅ 账户实盘快照已写入 SQLite: %s", db_path)
        return report


def print_cli_summary(report: Mapping[str, Any]) -> None:
    """格式化打印终端量化风控仪表盘。"""
    summary = report["summary"]
    active_positions = report["active_positions"]
    trade_history = report["trade_history"]

    print("\n" + "=" * 78)
    print(" 🚀 币安合约账户量化风控指标与交易评测仪表盘 (HUD)")
    print("=" * 78)
    print(f" 状态模式: 🟢 币安实盘在线 | 更新时间: {report['generated_at']}")
    print("-" * 78)

    eq = summary["total_equity"]
    init_cap = summary["initial_capital"]
    ret_pct = summary["total_return_pct"]
    avail = summary["available_margin"]
    pnl = summary["cumulative_realized_pnl"]
    net_pnl = summary["net_realized_pnl"]
    fee = summary["total_fee"]

    ret_color = "\033[32m" if ret_pct >= 0 else "\033[31m"
    reset = "\033[0m"

    print(f" 💰 总资金净值 (Equity):     ${eq:,.2f} USDT  (初始本金: ${init_cap:,.2f})")
    print(f" 📈 账户总收益率 (Return):    {ret_color}{ret_pct:+.2f}%{reset}  (累计实现盈亏: ${pnl:+,.2f}, 净利润: ${net_pnl:+,.2f})")
    print(f" 🛡️  可用保证金 (Available):  ${avail:,.2f} USDT  (手续费支出: ${fee:,.2f})")
    print("-" * 78)

    wr = summary["win_rate_pct"]
    pf = summary["profit_factor"]
    if pf is None:
        pf_str = "∞ (全胜)" if summary["win_count"] > 0 and summary["loss_count"] == 0 else "--"
    else:
        pf_str = f"{pf:.2f}"
    mdd_pct = summary["max_drawdown_pct"]
    mdd_usd = summary["max_drawdown_usd"]
    sharpe = summary["sharpe_ratio"]
    sortino = summary["sortino_ratio"]
    sharpe_str = f"{sharpe:.2f}" if sharpe is not None else "--"
    sortino_str = f"{sortino:.2f}" if sortino is not None else "--"
    payoff_str = f"{summary['payoff_ratio']:.2f}" if summary["payoff_ratio"] is not None else "--"

    print(f" 🎯 交易胜率 (Win Rate):     {wr:.1f}%  (盈亏笔数: {summary['win_count']}胜 / {summary['loss_count']}负 / {summary['breakeven_count']}平)")
    print(f" ⚖️  盈亏比 (Profit Factor):  {pf_str}  (盈亏比率 Payoff: {payoff_str})")
    print(f" ⚠️  最大回撤 (Max Drawdown): {mdd_pct:.2f}% (${mdd_usd:,.2f} USDT)")
    print(f" 📊 夏普比率 (Sharpe Ratio): {sharpe_str}  |  索提诺比率 (Sortino): {sortino_str}")
    print(f" ⏳ 平均持仓周期:             {summary['avg_hold_duration_str']}  | 最大连胜: {summary['max_consecutive_wins']} 笔")
    print("-" * 78)

    print(f" ⚡ 活跃持仓监控 (Active Positions: {len(active_positions)}):")
    if active_positions:
        for p in active_positions:
            pnl_c = "\033[32m" if p["unrealized_pnl"] >= 0 else "\033[31m"
            lev_str = f"{p['leverage']}x" if p["leverage"] is not None else "--"
            roe_str = f"{p['roe_pct']:+.2f}% ROE" if p["roe_pct"] is not None else "ROE 未知"
            p_tl_id = p.get("trendline_id")
            p_tl_label = p.get("trendline_label")
            p_has_tl = (p_tl_id is not None and not isinstance(p_tl_id, bool) and str(p_tl_id).strip() != "") or (
                isinstance(p_tl_label, str) and p_tl_label.strip() not in ("", "--")
            )
            p_tl = f" [{p_tl_label if (isinstance(p_tl_label, str) and p_tl_label.strip() not in ('', '--')) else p_tl_id}]" if p_has_tl else ""
            print(
                f"   • {p['symbol']} ({lev_str}): {p['amount']} @ ${p['entry_price']:.4f} -> 现价 ${p['mark_price']:.4f} | "
                f"浮盈: {pnl_c}{p['unrealized_pnl']:+.2f} USDT ({roe_str}){reset} | 周期: {p['holding_str']}{p_tl}"
            )
    else:
        print("   (当前无活跃持仓)")
    print("-" * 78)

    print(f" 📜 历史平仓明细 (Recent Closed Trades: {len(trade_history)}):")
    for t in trade_history[-5:]:
        net_val = t.get("net_pnl")
        pnl_c = "\033[32m" if (net_val is not None and net_val >= 0) else "\033[31m"
        t_tl_id = t.get("trendline_id")
        t_tl_label = t.get("trendline_label")
        t_has_tl = (t_tl_id is not None and not isinstance(t_tl_id, bool) and str(t_tl_id).strip() != "") or (
            isinstance(t_tl_label, str) and t_tl_label.strip() not in ("", "--")
        )
        tl = f"[{t_tl_label if (isinstance(t_tl_label, str) and t_tl_label.strip() not in ('', '--')) else t_tl_id}] " if t_has_tl else ""
        roe = f"{t['roe_pct']:+.2f}% ROE" if t["roe_pct"] is not None else "ROE 未知"
        entry_str = f"${t['entry_price']:.4f}" if t.get("entry_price") is not None else "--"
        exit_str = f"${t['exit_price']:.4f}" if t.get("exit_price") is not None else "--"
        net_str = f"{net_val:+.2f} USDT" if net_val is not None else "--"
        print(
            f"   [{t['closed_at']}] {t['symbol']} | 开: {entry_str} -> 平: {exit_str} | "
            f"净盈: {pnl_c}{net_str} ({roe}){reset} | 原因: {t['close_reason']} {tl}"
        )
    print("=" * 78 + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="币安合约账户量化风控数据分析引擎")
    parser.add_argument(
        "--database",
        type=Path,
        help="将完整实盘快照保存到 SQLite (默认: COIN_DATABASE 或 runs/account.sqlite3)",
    )
    parser.add_argument("--json", action="store_true", help="仅输出 JSON 内容到终端")
    parser.add_argument("--summary", action="store_true", help="打印终端量化风控摘要")
    parser.add_argument("--recording-start-ms", type=int, help="开始记录的 Unix 时间戳（毫秒）")
    args = parser.parse_args()

    db_path = resolve_database_path(args.database) or DEFAULT_DB_PATH
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    engine = AccountAnalyticsEngine()
    report = engine.run(
        database=db_path,
        recording_start_ms=args.recording_start_ms,
    )

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif args.summary:
        print_cli_summary(report)


if __name__ == "__main__":
    main()
