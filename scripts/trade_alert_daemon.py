#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
“主流趋势双向风控系统”实盘风控与信号预警守护进程 (Trade Alert & Risk Management Daemon)
==============================================================================
核心四层节拍两入场两风控闭环架构:
1. Feature 1 (五周期趋势共振开单信号 · 每 1m 收盘+6s · 不含 1d):
   对白名单核心标的 (BTC/ETH/ZEC) 校验 4h / 1h / 15m / 5m / 1m 已收盘 K 线的 EMA(5/10) 趋势方向，
   全部 5 周期多头共振 → 开多提醒；全部 5 周期空头共振 → 开空提醒（边缘触发，无冷却，不推趋势状态切换）。
2. Feature 2 (15m 多空双向突破入场提醒 · 每 15m 收盘+10s):
   读取 TV 云端 15m 画线，下降线被 15m 收盘突破 → 开多提醒；上升线被 15m 收盘跌破 → 开空提醒。
3. Feature 3 (1h 持仓破线双向止损 · 每 1h 整点收盘+10s):
   对 LONG 与 SHORT 全部活跃持仓，优先匹配 1h 防守趋势线（未补画时回退 15m 线），
   在 1h 收盘跌破（多单）/ 上穿（空单）趋势线时发出最高级别止损警报。
4. Feature 4 (1h ATR 动态移动保本锁利 · 每 10s 实时巡检):
   按每笔持仓入场时锁定的 1h ATR(14)% 自动计算激活门槛与保本安全线，多空对称追踪并触线预警。
==============================================================================
"""

from __future__ import annotations

import argparse
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import signal
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from alert_notifier import ServerChanNotifier, format_alert_price  # noqa: E402
from alert_risk_checks import (  # noqa: E402
    backfill_five_tf_resonance_signals,
    check_feature_1_resonance,
    check_feature_2_breakout,
    check_feature_3_15m_reentry_warning,
    check_feature_3_stop_loss,
    check_feature_4_trailing_stops,
    check_position_15m_ema10_pullback,
    check_position_15m_volume_surge,
    check_position_1m_ema_cross_take_profit,
    check_position_trend_misalignment,
)
from binance_client import (  # noqa: E402
    BinanceAPIError,
    BinanceFuturesClient,
    fetch_ticker_prices,
)
import binance_position_client as bpc  # noqa: E402
from config import (  # noqa: E402
    DEFAULT_DB_PATH,
    DEFAULT_ENV_PATH,
    DEFAULT_TV_LAYOUT_ID,
    RUNS_DIR,
    clean_symbol,
    get_atr_trailing_config,
    get_beijing_time_str,
    get_env_setting,
    get_vol_surge_15m_config,
    get_watchlist_symbols,
    normalize_futures_symbol,
    normalize_position_side,
    open_sqlite_connection,
    resolve_database_path,
)
import db_store  # noqa: E402
from http_client import HttpError  # noqa: E402

LOG_FILE = RUNS_DIR / "trade_alert_daemon.log"
logger = logging.getLogger("trade_alert_daemon")
_NOTIFIED_KEY_MAX_AGE_SEC = 30 * 86400


def configure_logging(log_file: Optional[Path] = LOG_FILE) -> list[logging.Handler]:
    """配置标准输出与文件日志处理器（显式返回文件处理器便于退出时关闭）。"""
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")

    managed_handlers: list[logging.Handler] = []
    if not any(isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler) for h in root.handlers):
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        root.addHandler(sh)
        managed_handlers.append(sh)

    if log_file is not None:
        target = Path(log_file)
        target.parent.mkdir(parents=True, exist_ok=True)
        resolved = str(target.resolve())
        already = any(
            isinstance(h, logging.FileHandler) and getattr(h, "baseFilename", None) == resolved
            for h in root.handlers
        )
        if not already:
            fh = RotatingFileHandler(
                str(target),
                maxBytes=10 * 1024 * 1024,
                backupCount=5,
                encoding="utf-8",
            )
            fh.setFormatter(fmt)
            root.addHandler(fh)
            managed_handlers.append(fh)

    return managed_handlers


def close_managed_handlers(handlers: list[logging.Handler]) -> None:
    """刷新并关闭日志处理器，避免文件描述符泄漏。"""
    root = logging.getLogger()
    for h in handlers:
        try:
            h.flush()
            h.close()
        finally:
            if h in root.handlers:
                root.removeHandler(h)


def load_config(env_path: Optional[Path] = None) -> dict[str, Any]:
    """
    统一从环境变量与 .env 文件加载守护进程配置与密钥。
    优先级：OS 环境变量 > .env 文件 > 内置默认值。
    """
    target_env = Path(env_path) if env_path is not None else DEFAULT_ENV_PATH
    atr_cfg = get_atr_trailing_config(env_path=target_env)
    vol_surge_15m_cfg = get_vol_surge_15m_config(env_path=target_env)
    return {
        "watchlist_symbols": get_watchlist_symbols(env_path=target_env),
        "serverchan_sendkey": get_env_setting("SERVERCHAN_SENDKEY", "", env_path=target_env),
        "binance_api_key": get_env_setting("BINANCE_API_KEY", "", env_path=target_env),
        "binance_api_secret": get_env_setting("BINANCE_API_SECRET", "", env_path=target_env),
        "tradingview_layout_id": get_env_setting("TRADINGVIEW_LAYOUT_ID", DEFAULT_TV_LAYOUT_ID, env_path=target_env),
        "atr_cfg": atr_cfg,
        "vol_surge_15m_cfg": vol_surge_15m_cfg,
        "database_path": resolve_database_path(env_path=target_env) or DEFAULT_DB_PATH,
    }


class _SqliteStore:
    """Shared SQLite WAL BEGIN IMMEDIATE transaction manager for daemon stores."""

    def __init__(self, database: Path):
        self.database = Path(database)
        self._tx_conn: Optional[sqlite3.Connection] = None

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """跨进程原子 BEGIN IMMEDIATE 读写事务，支持同实例嵌套重入。"""
        if self._tx_conn is not None:
            yield self._tx_conn
            return
        with db_store.transaction(self.database) as conn:
            self._tx_conn = conn
            try:
                self.load()
                yield conn
            except BaseException:
                self._on_tx_rollback()
                raise
            finally:
                self._tx_conn = None

    def _on_tx_rollback(self) -> None:
        pass

    def load(self) -> None:
        raise NotImplementedError

    def save(self) -> None:
        raise NotImplementedError


class PositionStore(_SqliteStore):
    """基于 db_store.py 管理多空双向 open_positions（按 (symbol, side) 隔离）与只追加 position_history。"""

    def __init__(self, database: Path):
        super().__init__(database)
        self._open_positions: list[dict[str, Any]] = []
        self._loaded: bool = False
        self.load()

    def _on_tx_rollback(self) -> None:
        self._loaded = False

    def load(self, *, conn: Optional[sqlite3.Connection] = None) -> None:
        read_conn = self._tx_conn if self._tx_conn is not None else conn
        self._open_positions = db_store.load_open_positions(self.database, conn=read_conn)
        self._loaded = True

    def save(self) -> None:
        db_store.save_open_positions(self.database, self._open_positions, conn=self._tx_conn)
        self._loaded = True

    def cached_open_positions(self) -> List[Dict[str, Any]]:
        """Return currently cached open positions without issuing a DB read."""
        return [p for p in self._open_positions if p["status"] == "OPEN"]

    def get_open_positions(self, *, conn: Optional[sqlite3.Connection] = None) -> List[Dict[str, Any]]:
        if self._tx_conn is None:
            self.load(conn=conn)
        return self.cached_open_positions()

    def get_history(
        self,
        *,
        symbol: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        return db_store.load_position_history(
            self.database,
            symbol=symbol,
            limit=limit,
            conn=self._tx_conn,
        )

    def add_position(
        self,
        symbol: str,
        entry_price: float,
        amount: float = 0.0,
        trendline: Optional[dict] = None,
        notes: str = "",
        *,
        side: str = "LONG",
        save: bool = True,
        **kwargs: Any,
    ) -> dict:
        entry_val = float(entry_price)
        if not math.isfinite(entry_val) or entry_val <= 0:
            raise ValueError(f"entry_price must be positive for {symbol}: {entry_price}")
        norm_side = normalize_position_side(side)

        with self.transaction():
            sym = normalize_futures_symbol(symbol)
            for p in self.get_open_positions():
                if p["symbol"] == sym and normalize_position_side(p.get("side")) == norm_side:
                    old_entry = float(p["entry_price"])
                    entry_changed = not math.isclose(old_entry, entry_val, rel_tol=1e-9, abs_tol=1e-12)
                    logger.info(f"仓位 {sym} [{norm_side}] 已存在，正在更新开仓价 {entry_val}...")
                    p["entry_price"] = entry_val
                    p["side"] = norm_side
                    if entry_changed:
                        p["highest_price"] = entry_val
                        p["lowest_price"] = entry_val
                        p["trailing_stop_triggered"] = False
                        p["trailing_stop_price"] = None
                        p["profit_lock_notified"] = False
                        p["stop_loss_notified"] = False
                        p["trend_15m_misaligned_notified"] = False
                        p["trend_1h_misaligned_notified"] = False
                        p["trend_15m_aligned_seen"] = False
                        p["trend_1h_aligned_seen"] = False
                        p["last_entry_price"] = entry_val
                        p["reentry_15m_notified_keys"] = []
                        for key in [k for k in p if k.startswith("pending_")] + ["trailing_stop_activated_at"]:
                            p.pop(key, None)
                    if amount > 0:
                        p["amount"] = float(amount)
                    if trendline:
                        p["trendline"] = trendline
                    if notes:
                        p["notes"] = notes
                    p.update(kwargs)
                    p["updated_at"] = get_beijing_time_str()
                    if save:
                        self.save()
                    return p

            pos = {
                "symbol": sym,
                "side": norm_side,
                "entry_price": entry_val,
                "last_entry_price": entry_val,
                "amount": float(amount),
                "entry_time": get_beijing_time_str(),
                "highest_price": entry_val,
                "lowest_price": entry_val,
                "current_price": entry_val,
                "trailing_stop_triggered": False,
                "trailing_stop_price": None,
                "stop_loss_notified": False,
                "profit_lock_notified": False,
                "trendline": trendline,
                "risk_interval": "1h",
                "status": "OPEN",
                "notes": notes or "Manual / Signal Entry",
            }
            pos.update(kwargs)
            self._open_positions.append(pos)
            if save:
                self.save()
            logger.info(f"✅ 成功录入新持仓: {sym} [{norm_side}] @ {entry_val} (数量: {amount})")
            return pos

    def close_position(
        self,
        symbol: str,
        reason: str = "MANUAL_CLOSE",
        exit_price: Optional[float] = None,
        *,
        side: Optional[str] = None,
        save: bool = True,
    ) -> Optional[dict]:
        with self.transaction():
            sym = normalize_futures_symbol(symbol)
            norm_side = normalize_position_side(side) if side is not None else None
            matches = [
                p for p in self._open_positions
                if p["symbol"] == sym
                and p["status"] == "OPEN"
                and (norm_side is None or normalize_position_side(p.get("side")) == norm_side)
            ]
            if len(matches) > 1:
                raise ValueError(
                    f"Multiple open positions found for {sym} (both LONG and SHORT); specify side explicitly"
                )
            target_pos = matches[0] if matches else None

            if not target_pos:
                logger.warning(f"未找到 {sym} ({norm_side or 'ANY'}) 的开仓记录")
                return None

            pos_side = normalize_position_side(target_pos.get("side"))
            target_pos["side"] = pos_side
            target_pos["status"] = reason
            target_pos["closed_at"] = db_store.now_beijing_iso()
            if exit_price is not None and float(exit_price) > 0:
                target_pos["exit_price"] = float(exit_price)
                entry_val = float(target_pos["entry_price"])
                if entry_val > 0:
                    dir_sign = 1.0 if pos_side == "LONG" else -1.0
                    pnl_pct = ((target_pos["exit_price"] - entry_val) * dir_sign / entry_val) * 100.0
                    target_pos["realized_pnl_pct"] = round(pnl_pct, 2)

            self._open_positions.remove(target_pos)
            if save:
                self.save()
            db_store.append_position_history(self.database, target_pos, conn=self._tx_conn)
            logger.info(f"✅ 成功平仓/移除持仓: {sym} [{pos_side}] (原因: {reason})")
            return target_pos


class ResonanceStateStore(_SqliteStore):
    """基于 db_store.py 管理 SQLite resonance_state 趋势状态与突破防重记忆。"""

    def __init__(self, database: Path):
        super().__init__(database)
        self.data: Dict[str, Any] = db_store.default_resonance_state()
        self._state_loaded: bool = False
        self._last_raw_payload: Optional[str] = None
        self.load()

    def _on_tx_rollback(self) -> None:
        self._state_loaded = False
        self._last_raw_payload = None

    @staticmethod
    def _read_raw_payload(conn: sqlite3.Connection) -> Optional[str]:
        table_row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'resonance_state'"
        ).fetchone()
        if table_row is None:
            return None
        row = conn.execute("SELECT payload FROM resonance_state WHERE id = 1").fetchone()
        return str(row[0]) if row is not None else None

    def _apply_raw_payload(self, raw_payload: Optional[str]) -> None:
        if raw_payload is None:
            self.data = db_store.default_resonance_state()
            self._last_raw_payload = None
            self._state_loaded = True
            return
        self.data = db_store.parse_resonance_state(raw_payload)
        self._last_raw_payload = raw_payload
        self._state_loaded = True

    def load(
        self,
        *,
        only_if_changed: bool = False,
        conn: Optional[sqlite3.Connection] = None,
    ) -> None:
        read_conn = self._tx_conn if self._tx_conn is not None else conn
        if read_conn is not None:
            raw_payload = self._read_raw_payload(read_conn)
            if only_if_changed and self._state_loaded and raw_payload == self._last_raw_payload:
                return
            self._apply_raw_payload(raw_payload)
            return
        if not self.database.exists():
            if only_if_changed and self._state_loaded and self._last_raw_payload is None:
                return
            self._apply_raw_payload(None)
            return
        with closing(open_sqlite_connection(self.database, readonly=True)) as ro_conn:
            raw_payload = self._read_raw_payload(ro_conn)
        if only_if_changed and self._state_loaded and raw_payload == self._last_raw_payload:
            return
        self._apply_raw_payload(raw_payload)

    def save(self) -> None:
        self.data = db_store.save_resonance_state(self.database, self.data, conn=self._tx_conn)
        self._last_raw_payload = json.dumps(self.data, ensure_ascii=False, allow_nan=False)
        self._state_loaded = True

    def get_active_symbols(self) -> set[str]:
        if self._tx_conn is None:
            self.load()
        return set(self.data.get("active_resonance_symbols", []))

    def has_breakout_notified(self, key: str) -> bool:
        if self._tx_conn is None:
            self.load()
        return key in self.data.get("notified_breakout_keys", [])

    def mark_breakout_notified(
        self,
        key: str,
        *,
        timestamp_sec: Optional[int] = None,
        active_line_keys: Optional[set[str]] = None,
        save: bool = True,
    ) -> None:
        with self.transaction():
            now_sec = int(timestamp_sec if timestamp_sec is not None else time.time())
            keys: list[str] = self.data.setdefault("notified_breakout_keys", [])
            times: dict[str, int] = self.data.setdefault("notified_breakout_times", {})
            if key not in keys:
                keys.append(key)
            times[key] = now_sec
            self._prune_expired_breakout_keys(now_sec=now_sec, active_line_keys=active_line_keys)
            if save:
                self.save()

    def _prune_expired_breakout_keys(
        self,
        *,
        now_sec: Optional[int] = None,
        active_line_keys: Optional[set[str]] = None,
    ) -> None:
        cutoff = int(now_sec if now_sec is not None else time.time()) - _NOTIFIED_KEY_MAX_AGE_SEC
        keys: list[str] = self.data.get("notified_breakout_keys", [])
        times: dict[str, int] = self.data.get("notified_breakout_times", {})
        protected = active_line_keys or set()
        kept: list[str] = []
        for k in keys:
            recorded_ts = times.get(k)
            if k in protected or (recorded_ts is not None and recorded_ts >= cutoff):
                kept.append(k)
            else:
                times.pop(k, None)
        self.data["notified_breakout_keys"] = kept


def run_evaluation_cycle(
    notifier: ServerChanNotifier,
    state_store: ResonanceStateStore,
    pos_store: PositionStore,
    cfg: dict[str, Any],
    *,
    tf_trend_cache: Optional[dict[tuple[str, str], dict[str, Any]]] = None,
) -> dict[str, Any]:
    """运行全套多空开单与风控单次评测 (五周期共振 + 15m 突破 + 1h 止损 + 1h ATR 保本)。"""
    layout_id = cfg.get("tradingview_layout_id", DEFAULT_TV_LAYOUT_ID)
    atr_cfg = cfg.get("atr_cfg") or get_atr_trailing_config()
    vol_surge_cfg = cfg.get("vol_surge_15m_cfg") or get_vol_surge_15m_config()
    watchlist = cfg.get("watchlist_symbols") or get_watchlist_symbols()
    db_path = Path(cfg["database_path"]) if cfg.get("database_path") else state_store.database

    logger.info("--- 开始执行主流趋势双向风控与预警循环评测 ---")

    binance_sync_info = None
    b_client = BinanceFuturesClient(
        cfg.get("binance_api_key", ""),
        cfg.get("binance_api_secret", ""),
    )
    if b_client.is_configured():
        binance_sync_info = bpc.sync_binance_positions(
            b_client, pos_store, layout_id, atr_cfg=atr_cfg
        )

    now_ts = time.time()
    bucket_15m = int(now_ts // 900) * 900
    bucket_1h = int(now_ts // 3600) * 3600
    candle_cache: dict[str, dict] = {}
    f1_status: dict[str, Any] = {}
    f2_status: dict[str, Any] = {}
    f3_status: dict[str, Any] = {}
    res_alerts = check_feature_1_resonance(
        notifier,
        state_store,
        layout_id=layout_id,
        watchlist=watchlist,
        database_path=db_path,
        now_ts=now_ts,
        tf_trend_cache=tf_trend_cache,
        status=f1_status,
        open_positions=pos_store.get_open_positions(),
    )
    tp_1m_alerts = check_position_1m_ema_cross_take_profit(
        notifier,
        pos_store,
        layout_id=layout_id,
        now_ts=now_ts,
        status=f1_status,
    )
    bo_alerts = check_feature_2_breakout(
        notifier,
        state_store,
        layout_id,
        watchlist=watchlist,
        candle_cache=candle_cache,
        status=f2_status,
        current_bucket=bucket_15m,
    )
    trend_15m_warns = check_position_trend_misalignment(
        notifier,
        pos_store,
        "15m",
        layout_id=layout_id,
        now_ts=now_ts,
        tf_trend_cache=tf_trend_cache,
        status=f2_status,
    )
    vol_surge_15m_alerts = check_position_15m_volume_surge(
        notifier,
        pos_store,
        layout_id=layout_id,
        vol_mult=float(vol_surge_cfg["mult"]),
        lookback=int(vol_surge_cfg["lookback"]),
        now_ts=now_ts,
        current_bucket=bucket_15m,
        tf_trend_cache=tf_trend_cache,
        status=f2_status,
    )
    reentry_15m_warns = check_feature_3_15m_reentry_warning(
        notifier,
        pos_store,
        layout_id,
        candle_cache=candle_cache,
        status=f2_status,
        current_bucket=bucket_15m,
    )
    trend_1h_alerts = check_position_trend_misalignment(
        notifier,
        pos_store,
        "1h",
        layout_id=layout_id,
        now_ts=now_ts,
        tf_trend_cache=tf_trend_cache,
        status=f3_status,
    )
    open_for_live = pos_store.get_open_positions()
    live_prices: dict[str, float] = {}
    if open_for_live:
        try:
            live_prices = fetch_ticker_prices([clean_symbol(p["symbol"]) for p in open_for_live])
        except BinanceAPIError as e:
            logger.warning(f"批量获取持仓实时行情失败: {e}")

    ts_events = check_feature_4_trailing_stops(
        notifier, pos_store, atr_cfg=atr_cfg, price_cache=live_prices
    )
    ema10_pullback_alerts = check_position_15m_ema10_pullback(
        notifier,
        pos_store,
        layout_id,
        now_ts=now_ts,
        tf_trend_cache=tf_trend_cache,
        price_cache=live_prices,
    )

    result = {
        "timestamp": get_beijing_time_str(),
        "feature_1_five_tf_resonance": len(res_alerts),
        "feature_1_resonance_new": len(res_alerts),
        "feature_1_had_error": bool(f1_status.get("had_error")),
        "feature_2_breakout_signals": len(bo_alerts),
        "feature_2_had_error": bool(f2_status.get("had_error")),
        "position_15m_trend_warnings": len(trend_15m_warns),
        "position_15m_volume_surge_alerts": len(vol_surge_15m_alerts),
        "position_15m_reentry_warnings": len(reentry_15m_warns),
        "position_15m_ema10_pullback_alerts": len(ema10_pullback_alerts),
        "position_1m_ema_cross_tp_alerts": len(tp_1m_alerts),
        "position_1h_trend_alerts": len(trend_1h_alerts),
        "feature_3_stop_loss_signals": 0,
        "feature_3_had_error": bool(f3_status.get("had_error")),
        "feature_4_trailing_stop_events": len(ts_events),
        "watchlist_count": len(watchlist),
        "active_resonance_count": len(state_store.get_active_symbols()),
        "open_positions_count": len(pos_store.get_open_positions()),
        "binance_synced": binance_sync_info.get("synced") if binance_sync_info else False,
        "binance_active_positions": binance_sync_info.get("active_count", 0) if binance_sync_info else 0,
    }
    logger.info(
        f"✓ 评测完成: 五周期共振={len(res_alerts)}, 15m多空突破={len(bo_alerts)}, "
        f"15m风控(非同向={len(trend_15m_warns)}/放量={len(vol_surge_15m_alerts)}/破线硬止损={len(reentry_15m_warns)}/EMA10加仓={len(ema10_pullback_alerts)}), "
        f"1h离场(非同向={len(trend_1h_alerts)}), "
        f"ATR保本={len(ts_events)}, 币安同步={result['binance_synced']}"
    )
    return result


class TradeAlertDaemon:
    """持续后台守护进程（10s ATR保本 + 1m 五周期共振 + 15m 多空突破 + 1h 破线止损）。"""

    def __init__(self, cfg: dict[str, Any], dry_run: bool = False):
        self.cfg = cfg
        self.database = Path(cfg["database_path"])
        self.notifier = ServerChanNotifier(cfg.get("serverchan_sendkey", ""), dry_run=dry_run)
        self.state_store = ResonanceStateStore(self.database)
        self.pos_store = PositionStore(self.database)
        self.running = True
        self.last_evaluated_1m_bucket = 0
        self.last_evaluated_15m_bucket = 0
        self.last_evaluated_1h_bucket = 0
        self._eval_15m_bucket = 0
        self._eval_1h_bucket = 0
        self._tf_trend_cache: dict[tuple[str, str], dict[str, Any]] = {}
        self._feature_retry_state: dict[str, dict[str, Any]] = {
            "f2": {"done": False, "count": 0, "last_ts": 0.0},
            "f3": {"done": False, "count": 0, "last_ts": 0.0},
        }
        self._ro_loop_active: bool = False
        self._shared_ro_conn: Optional[sqlite3.Connection] = None
        self._ro_inode: Optional[tuple[int, int]] = None
        self._ro_data_version: Optional[int] = None
        self.binance_client = BinanceFuturesClient(
            cfg.get("binance_api_key", ""),
            cfg.get("binance_api_secret", ""),
        )
        if self.binance_client.is_configured():
            logger.info("✅ 币安合约 API 凭证已就绪，多空实盘持仓自动同步已激活。")
        else:
            logger.info("ℹ️ 币安 API 凭据未配置，采用本地/手动持仓模式。")

    def _close_shared_ro_conn(self) -> None:
        if self._shared_ro_conn is not None:
            try:
                self._shared_ro_conn.close()
            finally:
                self._shared_ro_conn = None
                self._ro_inode = None
                self._ro_data_version = None

    def _ensure_shared_ro_conn(self) -> tuple[Optional[sqlite3.Connection], bool, Optional[int]]:
        """Return `(ro_conn, db_unchanged, observed_data_version)` for daemon polling."""
        if not self.database.exists():
            self._close_shared_ro_conn()
            return None, False, None
        st = self.database.stat()
        cur_inode = (st.st_dev, st.st_ino)
        if self._shared_ro_conn is not None and self._ro_inode != cur_inode:
            self._close_shared_ro_conn()
        if self._shared_ro_conn is None:
            conn = open_sqlite_connection(self.database, readonly=True)
            conn.isolation_level = None
            self._shared_ro_conn = conn
            self._ro_inode = cur_inode
            self._ro_data_version = None
            row = conn.execute("PRAGMA data_version").fetchone()
            cur_ver = int(row[0]) if row is not None else None
            return conn, False, cur_ver
        row = self._shared_ro_conn.execute("PRAGMA data_version").fetchone()
        cur_ver = int(row[0]) if row is not None else None
        unchanged = (
            cur_ver is not None
            and cur_ver == self._ro_data_version
            and self.pos_store._loaded
            and self.state_store._state_loaded
        )
        return self._shared_ro_conn, unchanged, cur_ver

    def handle_signal(self, signum, frame):
        logger.info(f"收到终止信号 ({signum})，正在优雅关闭守护进程...")
        self.running = False

    def _run_bucket_feature(
        self,
        key: str,
        window_label: str,
        label: str,
        now_ts: float,
        fn: Callable[[dict[str, Any]], Any],
    ) -> bool:
        state = self._feature_retry_state[key]
        if state["done"]:
            return False
        if state["count"] > 0 and (now_ts - state["last_ts"]) < 60.0:
            return False
        if state["count"] > 0:
            logger.info(f"🔁 重试 {window_label} {label} (第 {state['count'] + 1} 次)...")
        status: dict[str, Any] = {}
        fn(status)
        if not status.get("had_error"):
            state["done"] = True
            state["count"] = 0
        else:
            state["count"] += 1
            state["last_ts"] = now_ts
            if state["count"] >= 3:
                logger.warning(f"{label} 本 {window_label} 窗口重试已达上限 (3 次)，等待下个 {window_label} 周期")
                state["done"] = True
        return True

    def run_iteration(self, now: Optional[float] = None) -> None:
        """执行单次守护主循环节拍 (10s 持仓+ATR保本 / 1m 五周期共振 / 15m 突破 / 1h 破线止损)。"""
        now_ts = now if now is not None else time.time()
        layout_id = self.cfg.get("tradingview_layout_id", DEFAULT_TV_LAYOUT_ID)
        atr_cfg = self.cfg.get("atr_cfg") or get_atr_trailing_config()
        vol_surge_cfg = self.cfg.get("vol_surge_15m_cfg") or get_vol_surge_15m_config()
        watchlist = self.cfg.get("watchlist_symbols") or get_watchlist_symbols()

        if self.binance_client.is_configured():
            try:
                bpc.sync_binance_positions(
                    self.binance_client, self.pos_store, layout_id, atr_cfg=atr_cfg
                )
            except (BinanceAPIError, HttpError, TimeoutError, OSError) as e:
                logger.warning(f"后台自动同步币安持仓异常: {e}")

        db_unchanged = False
        observed_ro_ver: Optional[int] = None
        ephemeral_ro_conn: Optional[sqlite3.Connection] = None
        if self._ro_loop_active:
            ro_conn, db_unchanged, observed_ro_ver = self._ensure_shared_ro_conn()
        elif self.database.exists():
            ephemeral_ro_conn = open_sqlite_connection(self.database, readonly=True)
            ro_conn = ephemeral_ro_conn
        else:
            ro_conn = None

        try:
            open_positions = (
                self.pos_store.cached_open_positions()
                if db_unchanged
                else self.pos_store.get_open_positions(conn=ro_conn)
            )
            bucket_1m = int(now_ts // 60) * 60
            seconds_into_1m = now_ts - bucket_1m
            bucket_15m = int(now_ts // 900) * 900
            seconds_into_15m = now_ts - bucket_15m
            bucket_1h = int(now_ts // 3600) * 3600
            seconds_into_1h = now_ts - bucket_1h
            candle_cache: dict[str, dict] = {}

            f1_checked_in_iteration = False
            f1_had_error = False

            # --- 1m 收盘窗口：Feature 1 五周期趋势共振 (4h/1h/15m/5m/1m, 不含 1d；全量落库供展示，已关闭微信推送) + 持仓 1m 交叉止盈开关 ---
            if seconds_into_1m >= 6 and self.last_evaluated_1m_bucket != bucket_1m:
                f1_status: dict[str, Any] = {}
                check_feature_1_resonance(
                    self.notifier,
                    self.state_store,
                    layout_id=layout_id,
                    watchlist=watchlist,
                    database_path=self.database,
                    now_ts=now_ts,
                    tf_trend_cache=self._tf_trend_cache,
                    status=f1_status,
                    open_positions=open_positions,
                )
                if any(bool(p.get("ema_1m_cross_watch")) for p in open_positions):
                    check_position_1m_ema_cross_take_profit(
                        self.notifier,
                        self.pos_store,
                        layout_id=layout_id,
                        now_ts=now_ts,
                        status=f1_status,
                    )
                f1_had_error = bool(f1_status.get("had_error"))
                if not f1_had_error:
                    self.last_evaluated_1m_bucket = bucket_1m
                f1_checked_in_iteration = True

            # --- 15m 收盘窗口：Feature 2 突破 + 持仓 15m 非同向警戒 + 15m 破线硬止损 ---
            if seconds_into_15m >= 10 and self.last_evaluated_15m_bucket != bucket_15m:
                if self._eval_15m_bucket != bucket_15m:
                    logger.info(f"⏰ 进入 15m 收盘确认窗口 ({get_beijing_time_str(now_ts)})，启动 15m 突破与持仓警戒扫描...")
                    self._eval_15m_bucket = bucket_15m
                    self._feature_retry_state["f2"] = {"done": False, "count": 0, "last_ts": 0.0}

                def _run_15m_checks(st: dict[str, Any]) -> None:
                    check_feature_2_breakout(
                        self.notifier,
                        self.state_store,
                        layout_id,
                        watchlist=watchlist,
                        candle_cache=candle_cache,
                        status=st,
                        current_bucket=bucket_15m,
                    )
                    if open_positions:
                        check_position_trend_misalignment(
                            self.notifier,
                            self.pos_store,
                            "15m",
                            layout_id=layout_id,
                            now_ts=now_ts,
                            tf_trend_cache=self._tf_trend_cache,
                            status=st,
                        )
                        check_position_15m_volume_surge(
                            self.notifier,
                            self.pos_store,
                            layout_id=layout_id,
                            vol_mult=float(vol_surge_cfg["mult"]),
                            lookback=int(vol_surge_cfg["lookback"]),
                            now_ts=now_ts,
                            current_bucket=bucket_15m,
                            tf_trend_cache=self._tf_trend_cache,
                            status=st,
                        )
                        check_feature_3_15m_reentry_warning(
                            self.notifier,
                            self.pos_store,
                            layout_id,
                            candle_cache=candle_cache,
                            status=st,
                            current_bucket=bucket_15m,
                        )

                f2_ran = self._run_bucket_feature(
                    "f2",
                    "15m",
                    "15m 多空突破与持仓警戒",
                    now_ts,
                    _run_15m_checks,
                )
                if not f2_ran:
                    if not db_unchanged and not f1_checked_in_iteration:
                        self.state_store.load(only_if_changed=True, conn=ro_conn)
                    if self.state_store.data.get("pending_breakouts"):
                        check_feature_2_breakout(
                            self.notifier,
                            self.state_store,
                            layout_id,
                            watchlist=watchlist,
                            retry_only=True,
                        )
                if self._feature_retry_state["f2"]["done"]:
                    self.last_evaluated_15m_bucket = bucket_15m
            else:
                if not db_unchanged and not f1_checked_in_iteration:
                    self.state_store.load(only_if_changed=True, conn=ro_conn)
                if self.state_store.data.get("pending_breakouts"):
                    check_feature_2_breakout(
                        self.notifier,
                        self.state_store,
                        layout_id,
                        watchlist=watchlist,
                        retry_only=True,
                    )

            # --- 1h 整点收盘窗口：1h 趋势非同向离场警报 (已移除 1h 破线止损推送，破线统一以 15m 硬止损为准) ---
            f3_mutated = False
            if seconds_into_1h >= 10 and self.last_evaluated_1h_bucket != bucket_1h:
                if self._eval_1h_bucket != bucket_1h:
                    logger.info(f"🕐 进入 1h 整点收盘风控窗口 ({get_beijing_time_str(now_ts)})，启动 1h 趋势非同向离场校验...")
                    self._eval_1h_bucket = bucket_1h
                    self._feature_retry_state["f3"] = {"done": False, "count": 0, "last_ts": 0.0}

                def _run_1h_checks(st: dict[str, Any]) -> None:
                    if open_positions:
                        check_position_trend_misalignment(
                            self.notifier,
                            self.pos_store,
                            "1h",
                            layout_id=layout_id,
                            now_ts=now_ts,
                            tf_trend_cache=self._tf_trend_cache,
                            status=st,
                        )

                f3_ran = self._run_bucket_feature(
                    "f3",
                    "1h",
                    "1h 趋势离场校验",
                    now_ts,
                    _run_1h_checks,
                )
                f3_mutated = f3_ran

                if self._feature_retry_state["f3"]["done"]:
                    self.last_evaluated_1h_bucket = bucket_1h

            if ro_conn is self._shared_ro_conn and ro_conn is not None:
                if f1_had_error:
                    self._ro_data_version = None
                elif not db_unchanged:
                    self._ro_data_version = observed_ro_ver

            current_open_positions = (
                self.pos_store.get_open_positions() if f3_mutated else open_positions
            )
            if current_open_positions:
                live_prices: dict[str, float] = {}
                try:
                    live_prices = fetch_ticker_prices(
                        [clean_symbol(p["symbol"]) for p in current_open_positions]
                    )
                except BinanceAPIError as e:
                    logger.warning(f"10s 实时持仓行情获取失败: {e}")

                check_feature_4_trailing_stops(
                    self.notifier,
                    self.pos_store,
                    atr_cfg=atr_cfg,
                    price_cache=live_prices,
                )
                check_position_15m_ema10_pullback(
                    self.notifier,
                    self.pos_store,
                    layout_id,
                    now_ts=now_ts,
                    tf_trend_cache=self._tf_trend_cache,
                    price_cache=live_prices,
                )
        finally:
            if ephemeral_ro_conn is not None:
                ephemeral_ro_conn.close()

    def start(self) -> None:
        signal.signal(signal.SIGINT, self.handle_signal)
        signal.signal(signal.SIGTERM, self.handle_signal)

        atr_cfg = self.cfg.get("atr_cfg") or get_atr_trailing_config()
        vol_surge_cfg = self.cfg.get("vol_surge_15m_cfg") or get_vol_surge_15m_config()
        watchlist = self.cfg.get("watchlist_symbols") or get_watchlist_symbols()

        logger.info("=======================================================")
        logger.info("🛡️ “主流趋势双向风控系统”预警守护进程 (Daemon) 启动")
        logger.info(f"   • 核心观察池: {', '.join(watchlist)}")
        logger.info(f"   • TV 布局 ID: {self.cfg.get('tradingview_layout_id')}")
        logger.info(
            f"   • ATR 动态保本: 1h ATR({int(atr_cfg['atr_period'])}) × {atr_cfg['atr_activation_mult']} 激活 "
            f"[{atr_cfg['atr_activation_min_pct']}%~{atr_cfg['atr_activation_max_pct']}%], "
            f"× {atr_cfg['atr_lock_mult']} 锁利 [{atr_cfg['atr_lock_min_pct']}%~{atr_cfg['atr_lock_max_pct']}%]"
        )
        logger.info("   • 五周期共振信号 (4h/1h/15m/5m/1m, 不含 1d): 每 1m 收盘+6s 落库展示 (已关闭微信推送)")
        logger.info(
            f"   • 15m 突破入场 + 持仓 15m 破线硬止损 / 非同向警戒 / 放量提醒"
            f" (>={vol_surge_cfg['mult']}x 前{vol_surge_cfg['lookback']}均): mm:00/15/30/45+10s"
        )
        logger.info("   • 1h 大周期趋势离场警报 (1h EMA 非同向): 每小时整点 HH:00+10s")
        logger.info("   • ATR 移动保本刷新周期: 每 10 秒")
        if self.binance_client.is_configured():
            logger.info("   • 币安实盘多空同步: 已开启 (LONG & SHORT 自动感知)")
        else:
            logger.info("   • 币安实盘多空同步: 未配置 (手动持仓模式)")
        logger.info("=======================================================")

        startup_ts = time.time()
        try:
            cycle_res = run_evaluation_cycle(
                self.notifier,
                self.state_store,
                self.pos_store,
                self.cfg,
                tf_trend_cache=self._tf_trend_cache,
            )
            startup_1m = int(startup_ts // 60) * 60
            startup_15m = int(startup_ts // 900) * 900
            startup_1h = int(startup_ts // 3600) * 3600
            if (startup_ts - startup_1m) >= 6 and not cycle_res.get("feature_1_had_error"):
                self.last_evaluated_1m_bucket = startup_1m
            if (startup_ts - startup_15m) >= 10 and not cycle_res.get("feature_2_had_error"):
                self.last_evaluated_15m_bucket = startup_15m
            if (startup_ts - startup_1h) >= 10 and not cycle_res.get("feature_3_had_error"):
                self.last_evaluated_1h_bucket = startup_1h
        except (BinanceAPIError, HttpError, TimeoutError, OSError) as e:
            logger.error(f"初始初检网络/接口异常: {e}")

        self._ro_loop_active = True
        try:
            while self.running:
                try:
                    self.run_iteration()
                    time.sleep(10)
                except (BinanceAPIError, HttpError, TimeoutError, OSError) as e:
                    logger.error(f"守护主循环网络/接口异常: {e}", exc_info=True)
                    time.sleep(5)
        finally:
            self._ro_loop_active = False
            self._close_shared_ro_conn()

        logger.info("🛡️ 交易风控与预警守护进程已安全退出。")


def format_positions_table(positions: List[dict]) -> str:
    """生成格式化多空持仓控制台输出表格。"""
    if not positions:
        return "  (当前无未平仓持仓记录)"

    header = (
        f"{'Symbol':<11} | {'方向':<5} | {'开仓价':<10} | {'现价/极值':<18} | "
        f"{'盈亏%':<8} | {'ATR保本门槛':<15} | {'保本止损价':<11} | {'状态'}"
    )
    divider = "-" * 106
    lines = [header, divider]
    for p in positions:
        sym = p["symbol"]
        side = normalize_position_side(p.get("side"))
        entry_val = float(p["entry_price"])
        curr_raw = p.get("current_price")
        curr_val = float(curr_raw) if curr_raw is not None else entry_val
        best_raw = p.get("highest_price") if side == "LONG" else p.get("lowest_price")
        best_val = float(best_raw) if best_raw is not None else entry_val
        entry = format_alert_price(entry_val)
        curr = format_alert_price(curr_val)
        best = format_alert_price(best_val)
        curr_best = f"{curr} / {best}"
        raw_pnl = p.get("pnl_pct")
        pnl = f"{float(raw_pnl):+.2f}%" if raw_pnl is not None else "--"
        act_raw = p.get("trailing_activation_pct")
        lock_raw = p.get("trailing_lock_pct")
        atr_rule = f"+{float(act_raw):.2f}%/+{float(lock_raw):.2f}%" if (act_raw is not None and lock_raw is not None) else "待计算"
        ts_raw = p.get("trailing_stop_price")
        ts_price = format_alert_price(float(ts_raw)) if ts_raw is not None else "--"
        status = p["status"]
        lines.append(
            f"{sym:<11} | {side:<5} | {entry:<10} | {curr_best:<18} | "
            f"{pnl:<8} | {atr_rule:<15} | {ts_price:<11} | {status}"
        )
    return "\n".join(lines)


def main() -> None:
    managed_handlers = configure_logging()
    try:
        parser = argparse.ArgumentParser(
            description="“主流趋势双向风控系统”守护进程 (五周期共振 / 15m多空突破 / 1h破线止损 / 1h ATR移动保本)"
        )
        parser.add_argument("--sync-binance", action="store_true", help="立即从币安合约拉取实盘活跃多空持仓并自动同步")
        parser.add_argument("--check-once", action="store_true", help="执行单次全量评测并输出汇总")
        parser.add_argument("--daemon", action="store_true", help="启动持续后台守护进程 (10s ATR保本 + 1m五周期共振 + 15m突破 + 1h止损)")
        parser.add_argument("--add-pos", nargs=2, metavar=("SYMBOL", "ENTRY_PRICE"), help="手动录入新持仓 (例如: --add-pos BTCUSDT 95000)")
        parser.add_argument("--side", choices=["LONG", "SHORT"], default=None, help="持仓方向 LONG 或 SHORT (与 --add-pos / --close-pos 配合)")
        parser.add_argument("--amount", type=float, default=0.0, help="持仓数量 (与 --add-pos 配合使用)")
        parser.add_argument("--list-pos", action="store_true", help="打印当前未平仓多空持仓清单与 ATR 保本状态")
        parser.add_argument("--close-pos", metavar="SYMBOL", help="平仓并归档指定持仓 (例如: --close-pos BTCUSDT --side SHORT)")
        parser.add_argument("--backfill-signals", action="store_true", help="从币安历史 K 线回算五周期共振开单信号写入 signal_events")
        parser.add_argument("--backfill-hours", type=int, default=48, help="回算历史小时数 (默认 48，配合 --backfill-signals)")
        parser.add_argument("--dry-run", action="store_true", help="强制以模拟/日志模式运行，不发送真实 Server酱 微信通知")

        args = parser.parse_args()
        cfg = load_config()
        db_path = Path(cfg["database_path"])

        if args.backfill_signals:
            res = backfill_five_tf_resonance_signals(
                db_path,
                watchlist=cfg.get("watchlist_symbols"),
                hours=args.backfill_hours,
            )
            print("\n================== 五周期共振历史信号回算报告 ==================")
            print(json.dumps(res, indent=2, ensure_ascii=False))
            print("================================================================\n")
            return

        if args.sync_binance:
            b_client = BinanceFuturesClient(
                cfg.get("binance_api_key", ""),
                cfg.get("binance_api_secret", ""),
            )
            if not b_client.is_configured():
                print("\n⚠️ 币安 API Key / Secret 未配置，系统运行于手动/离线模式。")
                print("如需启用币安实盘自动同步，请在 .env 或环境变量中配置 BINANCE_API_KEY 与 BINANCE_API_SECRET。\n")
                return

            store = PositionStore(db_path)
            res = bpc.sync_binance_positions(
                b_client,
                store,
                cfg.get("tradingview_layout_id", DEFAULT_TV_LAYOUT_ID),
                atr_cfg=cfg.get("atr_cfg"),
            )
            print("\n========================= 币安实盘多空持仓同步结果 =========================")
            print(f"• 同步状态: {'成功' if res['synced'] else '失败'} ({res['reason']})")
            count_label = "币安活跃持仓数" if res["synced"] else "保留的本地持仓数"
            print(f"• {count_label}: {res['active_count']}")
            print(f"• 新增同步标的: {', '.join(res['new_added']) if res['new_added'] else '无'}")
            print(f"• 自动归档平仓: {', '.join(res['auto_closed']) if res['auto_closed'] else '无'}")
            if res.get("active_positions"):
                print("-" * 76)
                print("币安实时活跃持仓列表 (LONG & SHORT):")
                for p in res["active_positions"]:
                    print(
                        f"  - {p['symbol']} [{p['side']}]: 均价 {p['entry_price']} | 数量 {p['amount']} | "
                        f"标记价 {p['mark_price']} | 未实现盈亏 {p['unrealized_pnl']} USDT ({p['leverage']}x)"
                    )
            print("============================================================================\n")
            return

        if args.add_pos:
            sym, price_str = args.add_pos
            try:
                entry_price = float(price_str)
            except ValueError:
                logger.error(f"无效的开仓价格: {price_str}")
                sys.exit(1)
            side = args.side or "LONG"
            store = PositionStore(db_path)
            store.add_position(sym, entry_price, amount=args.amount, side=side)
            print(f"✅ 持仓 {clean_symbol(sym)} [{side}] 录入成功！")
            return

        if args.close_pos:
            sym = args.close_pos
            store = PositionStore(db_path)
            res = store.close_position(sym, reason="MANUAL_CLOSE", side=args.side)
            if res:
                print(f"✅ 持仓 {clean_symbol(sym)} [{res['side']}] 已手动平仓并归档！")
            else:
                print(f"⚠️ 未找到 {clean_symbol(sym)} 的开仓记录。")
            return

        if args.list_pos:
            store = PositionStore(db_path)
            open_pos = store.get_open_positions()
            price_fetch_warning = ""
            if open_pos:
                try:
                    prices = fetch_ticker_prices([clean_symbol(p["symbol"]) for p in open_pos])
                except BinanceAPIError as e:
                    logger.warning(f"批量获取行情失败: {e}")
                    price_fetch_warning = f"⚠️ 实时行情拉取失败 ({e})，以下价格与盈亏为本地缓存快照，仅供参考。"
                    prices = {}
                for p in open_pos:
                    curr_p = prices.get(clean_symbol(p["symbol"]))
                    entry_val = float(p["entry_price"])
                    side = normalize_position_side(p.get("side"))
                    if curr_p is not None and curr_p > 0 and entry_val > 0:
                        dir_sign = 1.0 if side == "LONG" else -1.0
                        p["current_price"] = curr_p
                        p["pnl_pct"] = round(((curr_p - entry_val) * dir_sign / entry_val) * 100.0, 2)
            print("\n========================= 当前有效多空开仓清单 =========================")
            if price_fetch_warning:
                print(price_fetch_warning)
            print(format_positions_table(open_pos))
            print("========================================================================\n")
            return

        if args.check_once:
            notifier = ServerChanNotifier(cfg.get("serverchan_sendkey", ""), dry_run=args.dry_run)
            state_store = ResonanceStateStore(db_path)
            pos_store = PositionStore(db_path)
            res = run_evaluation_cycle(notifier, state_store, pos_store, cfg)
            print("\n================== 交易预警与风控单次评测报告 ==================")
            print(json.dumps(res, indent=2, ensure_ascii=False))
            print("================================================================\n")
            return

        if args.daemon:
            daemon = TradeAlertDaemon(cfg, dry_run=args.dry_run)
            daemon.start()
            return

        parser.print_help()
    finally:
        close_managed_handlers(managed_handlers)


if __name__ == "__main__":
    main()
