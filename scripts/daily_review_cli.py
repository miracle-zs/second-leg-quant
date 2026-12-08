#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
每日复盘持久化 CLI 工具 (`daily_review_cli.py`)
=================================================
1. `--inspect-date YYYY-MM-DD`：从 SQLite `account_snapshot` 与 `signal_events` 提取当日客观账单与信号数据供复盘。
2. `--input <path|->`：校验结构化复盘 JSON 与四维评分 (30/30/20/20)，自动挂载客观日结指标，幂等写入 `daily_reviews` 表。
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import sys
from typing import Any, Mapping, Optional

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from config import BEIJING_TZ, DEFAULT_DB_PATH, normalize_futures_symbol, open_sqlite_connection  # noqa: E402
import db_store  # noqa: E402


def compute_objective_day_metrics(database: Path, review_date: str) -> dict[str, Any]:
    """Compute authoritative daily PnL, trade count, win rate, and signal counts from SQLite."""
    day_dt = datetime.strptime(review_date, "%Y-%m-%d").replace(tzinfo=BEIJING_TZ)
    start_ts = int(day_dt.timestamp())
    end_ts = int((day_dt + timedelta(days=1)).timestamp())

    metrics: dict[str, Any] = {
        "realized_pnl": 0.0,
        "fee": 0.0,
        "funding_fee": 0.0,
        "net_pnl": 0.0,
        "orders_count": 0,
        "trades_count": 0,
        "wins": 0,
        "losses": 0,
        "breakeven": 0,
        "win_rate_pct": None,
        "capital_base": None,
        "return_pct": None,
        "symbols": [],
        "signals_total": 0,
        "signals_breakout_15m": 0,
        "signals_five_tf": 0,
        "signals_long": 0,
        "signals_short": 0,
    }

    raw_report = db_store.load_raw_report(database)
    if raw_report:
        report = json.loads(raw_report)
        if not isinstance(report, dict):
            raise ValueError(f"Corrupt account_snapshot payload type: {type(report).__name__}")

        for dp in report.get("daily_pnl") or []:
            if isinstance(dp, Mapping) and str(dp.get("date") or "") == review_date:
                metrics["realized_pnl"] = round(float(dp.get("realized_pnl") or 0.0), 4)
                metrics["fee"] = round(float(dp.get("fee") or 0.0), 4)
                metrics["funding_fee"] = round(float(dp.get("funding_fee") or 0.0), 4)
                metrics["net_pnl"] = round(float(dp.get("net_pnl") or 0.0), 4)
                metrics["trades_count"] = int(dp.get("trades_count") or 0)
                metrics["wins"] = int(dp.get("wins") or 0)
                metrics["losses"] = int(dp.get("losses") or 0)
                metrics["breakeven"] = int(dp.get("breakeven") or 0)
                metrics["capital_base"] = float(dp["capital_base"]) if dp.get("capital_base") is not None else None
                metrics["return_pct"] = float(dp["return_pct"]) if dp.get("return_pct") is not None else None
                break

        symbols_seen: set[str] = set()
        for trade in report.get("trade_history") or []:
            if not isinstance(trade, Mapping):
                continue
            closed_at = str(trade.get("closed_at") or "").strip()
            if closed_at.startswith(review_date):
                sym = normalize_futures_symbol(str(trade.get("symbol") or ""))
                if sym:
                    symbols_seen.add(sym)
        metrics["symbols"] = sorted(symbols_seen)

    t_cnt = int(metrics["trades_count"])
    if t_cnt > 0:
        metrics["win_rate_pct"] = round(float(metrics["wins"]) / t_cnt * 100.0, 1)

    if database.exists():
        with closing(open_sqlite_connection(database, readonly=True)) as conn:
            has_fills = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'trade_fills'"
            ).fetchone()
            if has_fills:
                fill_rows = conn.execute(
                    "SELECT trade_id, payload FROM trade_fills WHERE timestamp >= ? AND timestamp < ?",
                    (start_ts * 1000, end_ts * 1000),
                ).fetchall()
                distinct_orders: set[str] = set()
                for tid, payload_json in fill_rows:
                    p = json.loads(payload_json)
                    oid = p.get("orderId")
                    distinct_orders.add(str(oid) if oid is not None else f"fill:{tid}")
                metrics["orders_count"] = len(distinct_orders)

    events = db_store.load_signal_events(database, since_ts=start_ts, limit=None)
    day_events = [ev for ev in events if start_ts <= int(ev["timestamp"]) < end_ts]
    metrics["signals_total"] = len(day_events)
    metrics["signals_breakout_15m"] = sum(1 for ev in day_events if ev["signal_type"] == "BREAKOUT_15M")
    metrics["signals_five_tf"] = sum(1 for ev in day_events if ev["signal_type"] == "FIVE_TF_RESONANCE")
    metrics["signals_long"] = sum(1 for ev in day_events if ev["direction"] == "LONG")
    metrics["signals_short"] = sum(1 for ev in day_events if ev["direction"] == "SHORT")
    return metrics


def inspect_day_context(database: Path, review_date: str) -> dict[str, Any]:
    """Return objective metrics plus raw trades & signals on YYYY-MM-DD for review drafting."""
    day_dt = datetime.strptime(review_date, "%Y-%m-%d").replace(tzinfo=BEIJING_TZ)
    start_ts = int(day_dt.timestamp())
    end_ts = int((day_dt + timedelta(days=1)).timestamp())

    metrics = compute_objective_day_metrics(database, review_date)
    trades: list[dict[str, Any]] = []
    raw_report = db_store.load_raw_report(database)
    if raw_report:
        report = json.loads(raw_report)
        for trade in report.get("trade_history") or []:
            if not isinstance(trade, Mapping):
                continue
            if str(trade.get("closed_at") or "").strip().startswith(review_date):
                trades.append({
                    "trade_id": trade.get("trade_id"),
                    "symbol": trade.get("symbol"),
                    "side": trade.get("side"),
                    "entry_time": trade.get("entry_time"),
                    "closed_at": trade.get("closed_at"),
                    "entry_price": trade.get("entry_price"),
                    "exit_price": trade.get("exit_price"),
                    "net_pnl": trade.get("net_pnl"),
                    "realized_pnl": trade.get("realized_pnl"),
                    "fee": trade.get("fee"),
                    "pnl_pct": trade.get("pnl_pct"),
                    "roe_pct": trade.get("roe_pct"),
                    "duration_str": trade.get("duration_str"),
                    "trendline_label": trade.get("trendline_label"),
                })

    signals = [
        ev
        for ev in db_store.load_signal_events(database, since_ts=start_ts, limit=None)
        if start_ts <= int(ev["timestamp"]) < end_ts
    ]
    existing = db_store.load_daily_review(database, review_date)
    return {
        "review_date": review_date,
        "metrics": metrics,
        "trades": trades,
        "signals": signals,
        "existing_review": existing,
    }


def save_daily_review_from_payload(
    database: Path,
    payload: Mapping[str, Any],
    *,
    attach_db_metrics: bool = True,
) -> dict[str, Any]:
    """Merge objective DB metrics (when enabled) and persist a validated daily review."""
    review_date = str(payload["review_date"]).strip()
    merged = dict(payload)
    caller_metrics = dict(payload.get("metrics") or {}) if isinstance(payload.get("metrics"), Mapping) else {}
    if attach_db_metrics:
        computed = compute_objective_day_metrics(database, review_date)
        merged["metrics"] = {**caller_metrics, **computed}
    else:
        merged["metrics"] = caller_metrics
    return db_store.upsert_daily_review(database, merged)


def _read_json_input(source: str) -> dict[str, Any]:
    raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected review JSON object, got {type(parsed).__name__}")
    return parsed


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Write or inspect daily trading reviews in SQLite")
    parser.add_argument("--database", type=Path, default=DEFAULT_DB_PATH, help="Path to account.sqlite3")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--input", help="JSON review file path, or '-' to read from stdin")
    group.add_argument("--inspect-date", help="Inspect objective trades and signals for YYYY-MM-DD")
    parser.add_argument("--no-auto-metrics", action="store_true", help="Do not overwrite metrics from account_snapshot")
    args = parser.parse_args(argv)

    if args.inspect_date:
        datetime.strptime(args.inspect_date, "%Y-%m-%d")
        out = inspect_day_context(args.database, args.inspect_date)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    payload = _read_json_input(args.input)
    saved = save_daily_review_from_payload(
        args.database,
        payload,
        attach_db_metrics=not args.no_auto_metrics,
    )
    print(json.dumps(saved, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
