#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Comprehensive regression tests for v4.0 Major Trend Bidirectional & ATR Risk System."""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import account_dashboard_api as ada  # noqa: E402
import alert_notifier as an  # noqa: E402
import alert_risk_checks as arc  # noqa: E402
import binance_client as bc  # noqa: E402
import binance_position_client as bpc  # noqa: E402
import config  # noqa: E402
import daily_review_cli as drc  # noqa: E402
import db_store  # noqa: E402
import quant_metrics as qm  # noqa: E402
import scan_second_leg_pool as ssp  # noqa: E402
import trade_alert_daemon as tad  # noqa: E402
import trade_enrichment as te  # noqa: E402
import tv_trendline_engine as tve  # noqa: E402


def _make_ohlc_bars(
    closes: list[float],
    *,
    spread_pct: float = 0.006,
    wick_mult: float = 0.2,
    start_ts: int = 1_795_000_000,
    step_sec: int = 3600,
) -> list[dict[str, float | int | bool | str]]:
    bars = []
    for idx, c in enumerate(closes):
        prev_c = closes[idx - 1] if idx > 0 else c
        open_p = prev_c
        body_hi = max(open_p, c)
        body_lo = min(open_p, c)
        half_rng = max(c * spread_pct * 0.5, abs(c - open_p) * 0.5)
        wick = half_rng * wick_mult
        high_p = max(body_hi + wick, body_lo + c * spread_pct)
        low_p = min(body_lo - wick, body_hi - c * spread_pct)
        open_t = start_ts + idx * step_sec
        bars.append({
            "open_time": open_t,
            "close_time": open_t + step_sec - 1,
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close": c,
            "volume": 1000.0,
            "is_closed": True,
        })
    return bars


class TestWatchlistAndAtrConfig(unittest.TestCase):
    def test_default_watchlist_and_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            empty_env = Path(td) / ".empty_env"
            empty_env.write_text("", encoding="utf-8")
            with patch.dict("os.environ", {"WATCHLIST_SYMBOLS": ""}):
                default_syms = config.get_watchlist_symbols(env_path=empty_env)
            self.assertEqual(default_syms, ["BTCUSDT", "ETHUSDT", "ZECUSDT"])

            env_file = Path(td) / ".env"
            env_file.write_text("WATCHLIST_SYMBOLS=btc, ETHUSDT, zec, BTCUSDT\n", encoding="utf-8")
            with patch.dict("os.environ", {}, clear=False):
                with patch.dict("os.environ", {"WATCHLIST_SYMBOLS": ""}):
                    syms = config.get_watchlist_symbols(env_path=env_file)
            self.assertEqual(syms, ["BTCUSDT", "ETHUSDT", "ZECUSDT"])

    def test_atr_trailing_params_scaling_and_clamps(self) -> None:
        # BTC (~0.6% 1h ATR) -> +1.80% / +0.36%
        self.assertEqual(config.compute_atr_trailing_params(0.6), (1.8, 0.36))
        # ETH (~0.8% 1h ATR) -> +2.40% / +0.48%
        self.assertEqual(config.compute_atr_trailing_params(0.8), (2.4, 0.48))
        # ZEC (~1.6% 1h ATR) -> +4.80% / +0.96%
        self.assertEqual(config.compute_atr_trailing_params(1.6), (4.8, 0.96))
        # Ultra calm -> floor 1.5% / 0.3%
        self.assertEqual(config.compute_atr_trailing_params(0.2), (1.5, 0.3))
        # Extreme vol -> ceiling 8.0% / 2.0%
        self.assertEqual(config.compute_atr_trailing_params(4.0), (8.0, 2.0))
        with self.assertRaises(ValueError):
            config.compute_atr_trailing_params(0.0)


class TestIndicatorsAndWatchlistScanner(unittest.TestCase):
    def test_wilder_atr_adx_er_and_regime(self) -> None:
        uptrend_closes = [100.0 + i * 0.8 for i in range(80)]
        up_bars = _make_ohlc_bars(uptrend_closes, spread_pct=0.008, wick_mult=0.1)
        atr = ssp.calc_wilder_atr(up_bars, period=14)
        adx = ssp.calc_adx(up_bars, period=14)
        er = ssp.calc_efficiency_ratio(uptrend_closes, period=20)
        wick = ssp.calc_wick_ratio(up_bars, lookback=12)
        trend_dir, ema5, ema10, spread = ssp.evaluate_timeframe_trend(up_bars)

        self.assertIsNotNone(atr)
        assert atr is not None
        self.assertGreater(atr, 0.0)
        self.assertIsNotNone(adx)
        assert adx is not None
        self.assertGreater(adx, 25.0)
        self.assertEqual(er, 1.0)
        self.assertIsNotNone(wick)
        self.assertEqual(trend_dir, "BULL")
        self.assertGreater(ema5, ema10)
        self.assertGreater(spread, 0.0)
        self.assertEqual(ssp.classify_market_regime("BULL", "BULL", adx, er), ("TREND_LONG", "LONG"))

        downtrend_closes = [200.0 - i * 0.9 for i in range(80)]
        down_bars = _make_ohlc_bars(downtrend_closes, spread_pct=0.008, wick_mult=0.1)
        down_dir, _, _, _ = ssp.evaluate_timeframe_trend(down_bars)
        self.assertEqual(down_dir, "BEAR")
        self.assertEqual(ssp.classify_market_regime("BEAR", "BEAR", 32.0, 0.8), ("TREND_SHORT", "SHORT"))
        self.assertEqual(ssp.classify_market_regime("BEAR", "BULL", 25.0, 0.4), ("PULLBACK_LONG", "LONG"))
        self.assertEqual(ssp.classify_market_regime("BULL", "BEAR", 25.0, 0.4), ("PULLBACK_SHORT", "SHORT"))
        self.assertEqual(ssp.classify_market_regime("NEUTRAL", "NEUTRAL", 12.0, 0.1), ("RANGE", "NEUTRAL"))

    def test_scan_pool_runs_without_cmc_api_key(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "watchlist.sqlite3"
            server_ms = 1_795_500_000_000

            def _klines_rows(closes: list[float], step_ms: int) -> list[list[object]]:
                rows = []
                n = len(closes)
                for i, c in enumerate(closes):
                    close_ms = server_ms - (n - i) * step_ms
                    open_ms = close_ms - step_ms + 1
                    hi = c * 1.005
                    lo = c * 0.995
                    rows.append([open_ms, str(c), str(hi), str(lo), str(c), "100.0", close_ms, "1000.0", 5])
                return rows

            btc_up = [90000.0 + i * 200.0 for i in range(90)]
            eth_down = [3500.0 - i * 10.0 for i in range(90)]
            zec_flat = [40.0 + (0.2 if i % 2 == 0 else -0.2) for i in range(90)]

            def fake_request_json(url: str, **kwargs: object) -> object:
                if "coinmarketcap" in url:
                    raise AssertionError("Watchlist scanner must NOT call CoinMarketCap API")
                if url.endswith("/fapi/v1/time"):
                    return {"serverTime": server_ms}
                if url.endswith("/fapi/v1/exchangeInfo"):
                    return {
                        "symbols": [
                            {"symbol": s, "status": "TRADING", "contractType": "PERPETUAL"}
                            for s in ("BTCUSDT", "ETHUSDT", "ZECUSDT")
                        ]
                    }
                if url.endswith("/fapi/v1/ticker/24hr"):
                    return [
                        {"symbol": "BTCUSDT", "lastPrice": "107800", "highPrice": "108000", "lowPrice": "105000", "priceChangePercent": "2.4", "quoteVolume": "15000000000"},
                        {"symbol": "ETHUSDT", "lastPrice": "2610", "highPrice": "2700", "lowPrice": "2600", "priceChangePercent": "-3.1", "quoteVolume": "8000000000"},
                        {"symbol": "ZECUSDT", "lastPrice": "40.0", "highPrice": "41.0", "lowPrice": "39.0", "priceChangePercent": "0.1", "quoteVolume": "150000000"},
                    ]
                if url.endswith("/fapi/v1/premiumIndex"):
                    return [
                        {"symbol": "BTCUSDT", "lastFundingRate": "0.0001"},
                        {"symbol": "ETHUSDT", "lastFundingRate": "-0.00015"},
                        {"symbol": "ZECUSDT", "lastFundingRate": "0.00005"},
                    ]
                if url.endswith("/fapi/v1/fundingInfo"):
                    return [{"symbol": "ZECUSDT", "fundingIntervalHours": 4}]
                if "/fapi/v1/openInterest?" in url:
                    return {"openInterest": "10000"}
                if "/fapi/v1/klines?" in url:
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
                    sym = qs["symbol"][0]
                    iv = qs["interval"][0]
                    step = {"15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}[iv]
                    series = {"BTCUSDT": btc_up, "ETHUSDT": eth_down, "ZECUSDT": zec_flat}[sym]
                    return _klines_rows(series, step)
                raise AssertionError(f"Unexpected URL: {url}")

            with patch.object(ssp.HttpClient, "request_json", side_effect=fake_request_json), patch.object(
                bc.http_client, "request_json", side_effect=fake_request_json
            ):
                records = ssp.scan_pool(database=db_path, symbols=["BTCUSDT", "ETHUSDT", "ZECUSDT"])

            self.assertEqual([r["symbol"] for r in records], ["BTCUSDT", "ETHUSDT", "ZECUSDT"])
            by_sym = {r["symbol"]: r for r in records}
            self.assertEqual(by_sym["BTCUSDT"]["regime"], "TREND_LONG")
            self.assertEqual(by_sym["ETHUSDT"]["regime"], "TREND_SHORT")
            self.assertEqual(by_sym["ZECUSDT"]["regime"], "RANGE")
            self.assertGreater(by_sym["BTCUSDT"]["atr_1h_pct"], 0)
            self.assertGreater(by_sym["BTCUSDT"]["atr_activation_pct"], by_sym["BTCUSDT"]["atr_lock_pct"])


class TestBidirectionalTrendlinesAndDaemon(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="major_trend_test_"))
        self.db_path = self.tmp_dir / "test.sqlite3"
        self.notifier = an.ServerChanNotifier(sendkey="", dry_run=True)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def test_15m_long_breakout_and_short_breakdown(self) -> None:
        now_t = 1_795_500_000
        # Descending 15m line -> LONG breakout
        desc_line = {
            "id": "L_DESC",
            "interval": "15",
            "p1": 100000.0,
            "t1": now_t - 7200,
            "p2": 98000.0,
            "t2": now_t - 3600,
            "server_update_time": now_t - 600,
        }
        res_now = tve.calculate_log_resistance(100000.0, now_t - 7200, 98000.0, now_t - 3600, now_t)
        res_prev = tve.calculate_log_resistance(100000.0, now_t - 7200, 98000.0, now_t - 3600, now_t - 900)
        long_candle = {
            "open_time": now_t,
            "close_time": now_t + 899,
            "close": res_now * 1.005,
            "prev_candle": {"open_time": now_t - 900, "close_time": now_t - 1, "close": res_prev * 0.995},
        }
        long_res = tve.check_symbol_breakout("BTCUSDT", desc_line, candle=long_candle, direction="AUTO")
        self.assertTrue(long_res["is_breakout"])
        self.assertEqual(long_res["direction"], "LONG")

        # Ascending 15m line -> SHORT breakdown
        asc_line = {
            "id": "L_ASC",
            "interval": "15",
            "p1": 3000.0,
            "t1": now_t - 7200,
            "p2": 3100.0,
            "t2": now_t - 3600,
            "server_update_time": now_t - 600,
        }
        sup_now = tve.calculate_log_resistance(3000.0, now_t - 7200, 3100.0, now_t - 3600, now_t)
        sup_prev = tve.calculate_log_resistance(3000.0, now_t - 7200, 3100.0, now_t - 3600, now_t - 900)
        short_candle = {
            "open_time": now_t,
            "close_time": now_t + 899,
            "close": sup_now * 0.994,
            "prev_candle": {"open_time": now_t - 900, "close_time": now_t - 1, "close": sup_prev * 1.003},
        }
        short_res = tve.check_symbol_breakout("ETHUSDT", asc_line, candle=short_candle, direction="AUTO")
        self.assertTrue(short_res["is_breakout"])
        self.assertEqual(short_res["direction"], "SHORT")
        self.assertGreater(short_res["pct"], 0.0)

        # Feature 2 deduplicates within the same 15m candle AND allows re-triggering if price
        # recovers back inside the same trendline and later breaks out cleanly a second time.
        state_store = tad.ResonanceStateStore(self.db_path)
        t0 = ((now_t // 900) + 1) * 900
        asc_rebreak = {
            "id": "L_REBREAK",
            "interval": "15",
            "p1": 3000.0,
            "t1": t0 - 7200,
            "p2": 3100.0,
            "t2": t0 - 3600,
            "server_update_time": t0 - 600,
        }
        s0_prev = tve.calculate_log_resistance(3000.0, t0 - 7200, 3100.0, t0 - 3600, t0 - 900)
        s0_now = tve.calculate_log_resistance(3000.0, t0 - 7200, 3100.0, t0 - 3600, t0)
        c_break1 = {
            "open_time": t0,
            "close_time": t0 + 899,
            "close": s0_now * 0.992,
            "candle_time": "2026-12-09 10:15",
            "prev_candle": {"open_time": t0 - 900, "close_time": t0 - 1, "close": s0_prev * 1.004},
        }
        with patch.object(tve, "get_layout_drawings", return_value={"ETHUSDT": [asc_rebreak]}), patch.object(
            arc, "get_closed_15m_candle", return_value=c_break1
        ), patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            bo1 = arc.check_feature_2_breakout(self.notifier, state_store, watchlist=["ETHUSDT"], current_bucket=t0 + 900)
            bo1_dup = arc.check_feature_2_breakout(self.notifier, state_store, watchlist=["ETHUSDT"], current_bucket=t0 + 900)
        self.assertEqual(len(bo1), 1)
        self.assertEqual(bo1_dup, [])
        self.assertEqual(mock_send.call_count, 1)

        # Next candle t0+900 stays below line -> strict crossover fails (0 alerts).
        s1_now = tve.calculate_log_resistance(3000.0, t0 - 7200, 3100.0, t0 - 3600, t0 + 900)
        c_cont = {
            "open_time": t0 + 900,
            "close_time": t0 + 1799,
            "close": s1_now * 0.985,
            "candle_time": "2026-12-09 10:30",
            "prev_candle": {"open_time": t0, "close_time": t0 + 899, "close": s0_now * 0.992},
        }
        with patch.object(tve, "get_layout_drawings", return_value={"ETHUSDT": [asc_rebreak]}), patch.object(
            arc, "get_closed_15m_candle", return_value=c_cont
        ), patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            bo_cont = arc.check_feature_2_breakout(self.notifier, state_store, watchlist=["ETHUSDT"], current_bucket=t0 + 1800)
        self.assertEqual(bo_cont, [])
        mock_send.assert_not_called()

        # Price recovers back above line on t0+1800, then breaks down AGAIN on t0+2700 -> fires on same line ID!
        s2_prev = tve.calculate_log_resistance(3000.0, t0 - 7200, 3100.0, t0 - 3600, t0 + 1800)
        s3_now = tve.calculate_log_resistance(3000.0, t0 - 7200, 3100.0, t0 - 3600, t0 + 2700)
        c_break2 = {
            "open_time": t0 + 2700,
            "close_time": t0 + 3599,
            "close": s3_now * 0.993,
            "candle_time": "2026-12-09 11:00",
            "prev_candle": {"open_time": t0 + 1800, "close_time": t0 + 2699, "close": s2_prev * 1.005},
        }
        with patch.object(tve, "get_layout_drawings", return_value={"ETHUSDT": [asc_rebreak]}), patch.object(
            arc, "get_closed_15m_candle", return_value=c_break2
        ), patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            bo2 = arc.check_feature_2_breakout(self.notifier, state_store, watchlist=["ETHUSDT"], current_bucket=t0 + 3600)
        self.assertEqual(len(bo2), 1)
        self.assertEqual(bo2[0]["trendline_id"], "L_REBREAK")
        self.assertEqual(mock_send.call_count, 1)

    def test_1h_trendline_priority_over_15m_fallback_and_short_stop_loss(self) -> None:
        now_t = 1_795_500_000
        line_15m = {"id": "L15", "interval": "15", "p1": 3000.0, "t1": now_t - 7200, "p2": 3100.0, "t2": now_t - 3600, "server_update_time": now_t - 60}
        line_1h = {"id": "L60", "interval": "60", "p1": 3200.0, "t1": now_t - 14400, "p2": 3150.0, "t2": now_t - 3600, "server_update_time": now_t - 120}

        picked = bpc.select_best_position_trendline([line_15m, line_1h], current_time=now_t, side="SHORT")
        self.assertIsNotNone(picked)
        assert picked is not None
        self.assertEqual(picked["id"], "L60")

        # Fallback to 15m when no 1h line exists
        fallback = bpc.select_best_position_trendline([line_15m], current_time=now_t, side="SHORT")
        self.assertIsNotNone(fallback)
        assert fallback is not None
        self.assertEqual(fallback["id"], "L15")

        # Feature 3 triggers SHORT stop loss when 1h close > 1h resistance line
        pos_store = tad.PositionStore(self.db_path)
        pos_store.add_position("ETHUSDT", 3100.0, amount=2.0, side="SHORT", trendline=line_1h)
        bucket_1h = (now_t // 3600) * 3600
        candle_open = bucket_1h - 3600
        res_1h = tve.calculate_log_resistance(3200.0, now_t - 14400, 3150.0, now_t - 3600, candle_open)
        candle_1h = {
            "open_time": candle_open,
            "close_time": bucket_1h - 1,
            "close": res_1h * 1.01,
        }
        with patch.object(arc, "get_closed_15m_candle", return_value=candle_1h), patch.object(
            self.notifier, "send_alert", return_value=True
        ) as mock_send:
            alerts = arc.check_feature_3_stop_loss(
                self.notifier, pos_store, current_bucket=bucket_1h
            )
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["side"], "SHORT")
        self.assertIn("平空止损", mock_send.call_args[0][0])

    def test_hedge_mode_coexistence_and_atr_dynamic_trailing_long_short(self) -> None:
        pos_store = tad.PositionStore(self.db_path)
        # Simultaneous LONG and SHORT on BTCUSDT
        pos_store.add_position(
            "BTCUSDT", 100000.0, amount=0.1, side="LONG",
            entry_atr_1h=600.0, entry_atr_1h_pct=0.6,
            trailing_activation_pct=1.8, trailing_lock_pct=0.36, trailing_mode="ATR",
        )
        pos_store.add_position(
            "BTCUSDT", 100000.0, amount=0.1, side="SHORT",
            entry_atr_1h=600.0, entry_atr_1h_pct=0.6,
            trailing_activation_pct=1.8, trailing_lock_pct=0.36, trailing_mode="ATR",
        )
        self.assertEqual(len(pos_store.get_open_positions()), 2)

        # Price rallies +2.0% -> LONG activates (+1.8% threshold), locks at 100360; SHORT does NOT activate
        with patch.object(self.notifier, "send_alert", return_value=True):
            ev1 = arc.check_feature_4_trailing_stops(
                self.notifier, pos_store, price_cache={"BTCUSDT": 102000.0}
            )
        self.assertEqual(len(ev1), 1)
        self.assertEqual(ev1[0]["type"], "TRAILING_ACTIVATED")
        self.assertEqual(ev1[0]["pos"]["side"], "LONG")
        self.assertAlmostEqual(ev1[0]["pos"]["trailing_stop_price"], 100360.0, places=2)

        # Price drops to 98000 (-2.0% from 100k): LONG hits lock exit (<= 100360), SHORT activates (<= 98200) and locks at 99640
        with patch.object(self.notifier, "send_alert", return_value=True):
            ev2 = arc.check_feature_4_trailing_stops(
                self.notifier, pos_store, price_cache={"BTCUSDT": 98000.0}
            )
        types_sides = {(e["type"], e["pos"]["side"]) for e in ev2}
        self.assertIn(("PROFIT_LOCK_EXIT", "LONG"), types_sides)
        self.assertIn(("TRAILING_ACTIVATED", "SHORT"), types_sides)

        # Price bounces to 99700 (>= 99640) -> SHORT hits profit lock exit!
        with patch.object(self.notifier, "send_alert", return_value=True):
            ev3 = arc.check_feature_4_trailing_stops(
                self.notifier, pos_store, price_cache={"BTCUSDT": 99700.0}
            )
        self.assertEqual(len(ev3), 1)
        self.assertEqual(ev3[0]["type"], "PROFIT_LOCK_EXIT")
        self.assertEqual(ev3[0]["pos"]["side"], "SHORT")
        self.assertAlmostEqual(ev3[0]["pos"]["realized_pnl_pct"], 0.3, places=2)

    def test_daemon_dual_bucket_separates_15m_entry_from_1h_risk(self) -> None:
        cfg = {
            "database_path": str(self.db_path),
            "watchlist_symbols": ["BTCUSDT", "ETHUSDT", "ZECUSDT"],
            "tradingview_layout_id": "ig0LuDL8",
            "atr_cfg": config.get_atr_trailing_config(),
        }
        pos_store = tad.PositionStore(self.db_path)
        pos_store.add_position("ETHUSDT", 1500.0, amount=1.0, side="SHORT")
        daemon = tad.TradeAlertDaemon(cfg, dry_run=True)
        # Timestamp at 12:15:20 -> first tick runs 1h misalignment once; 12:30:20 runs 15m again, NOT 1h!
        # 1h trendline stop-loss notifications must NOT be triggered by the daemon.
        t_12_15 = 1_795_500_000 - (1_795_500_000 % 3600) + 920  # HH:15:20
        t_12_30 = t_12_15 + 900  # HH:30:20
        with patch.object(tad, "check_feature_1_resonance", return_value=[]), patch.object(
            tad, "check_feature_2_breakout", return_value=[]
        ) as mock_f2, patch.object(
            tad, "check_feature_3_15m_reentry_warning", return_value=[]
        ), patch.object(
            tad, "check_position_trend_misalignment", return_value=[]
        ) as mock_misalign, patch.object(
            tad, "check_feature_3_stop_loss", return_value=[]
        ) as mock_sl, patch.object(
            tad, "fetch_ticker_prices", return_value={}
        ), patch.object(
            tad, "check_feature_4_trailing_stops", return_value=[]
        ), patch.object(
            tad, "check_position_15m_ema10_pullback", return_value=[]
        ):
            daemon.run_iteration(now=t_12_15)
            self.assertEqual(mock_f2.call_count, 1)
            self.assertEqual([c.args[2] for c in mock_misalign.call_args_list], ["15m", "1h"])
            mock_sl.assert_not_called()

            daemon.run_iteration(now=t_12_30)
            self.assertEqual(mock_f2.call_count, 2)
            self.assertEqual([c.args[2] for c in mock_misalign.call_args_list], ["15m", "1h", "15m"])
            mock_sl.assert_not_called()

    def test_binance_sync_includes_short_and_locks_atr(self) -> None:
        client = MagicMock(spec=bc.BinanceFuturesClient)
        client.is_configured.return_value = True
        client.get_active_positions.return_value = [
            {
                "symbol": "ETHUSDT",
                "side": "SHORT",
                "amount": 1.5,
                "signed_amount": -1.5,
                "entry_price": 3200.0,
                "mark_price": 3180.0,
                "unrealized_pnl": 30.0,
                "leverage": 5,
                "position_side": "SHORT",
            }
        ]
        pos_store = tad.PositionStore(self.db_path)
        res = bpc.sync_binance_positions(
            client,
            pos_store,
            load_drawings=lambda _lid: {},
            atr_fetcher=lambda _sym: (25.6, 0.8),
        )
        self.assertTrue(res["synced"])
        client.get_active_positions.assert_called_once_with(include_short=True)
        positions = pos_store.get_open_positions()
        self.assertEqual(len(positions), 1)
        self.assertEqual(positions[0]["side"], "SHORT")
        self.assertEqual(positions[0]["entry_atr_1h_pct"], 0.8)
        self.assertEqual(positions[0]["trailing_activation_pct"], 2.4)
        self.assertEqual(positions[0]["trailing_lock_pct"], 0.48)

        # Verify trade_enrichment marks SHORT as risk_monitored=True with ATR metadata
        enriched = te.merge_active_positions(client.get_active_positions.return_value, positions)
        self.assertEqual(len(enriched), 1)
        self.assertTrue(enriched[0]["risk_monitored"])
        self.assertEqual(enriched[0]["trailing_activation_pct"], 2.4)
        self.assertEqual(enriched[0]["trailing_lock_pct"], 0.48)

    def test_binance_sync_tracks_last_entry_price_across_scale_in_and_partial_tp(self) -> None:
        client = MagicMock()
        client.is_configured.return_value = True
        pos_store = tad.PositionStore(self.db_path)

        # 1. Initial open: 0.1 BTC @ 47700 -> last_entry_price == 47700
        client.get_active_positions.return_value = [
            {
                "symbol": "BTCUSDT",
                "side": "LONG",
                "amount": 0.1,
                "signed_amount": 0.1,
                "entry_price": 47700.0,
                "mark_price": 47800.0,
                "unrealized_pnl": 10.0,
                "leverage": 10,
                "position_side": "LONG",
            }
        ]
        bpc.sync_binance_positions(
            client, pos_store, load_drawings=lambda _lid: {}, atr_fetcher=lambda _sym: (500.0, 1.0)
        )
        p1 = pos_store.get_open_positions()[0]
        self.assertAlmostEqual(p1["last_entry_price"], 47700.0, places=6)

        # 2. Scale-in (+0.1 @ 48100 -> total 0.2, blended 47900) -> last_entry_price becomes 48100
        client.get_active_positions.return_value = [
            {
                "symbol": "BTCUSDT",
                "side": "LONG",
                "amount": 0.2,
                "signed_amount": 0.2,
                "entry_price": 47900.0,
                "mark_price": 48150.0,
                "unrealized_pnl": 50.0,
                "leverage": 10,
                "position_side": "LONG",
            }
        ]
        bpc.sync_binance_positions(
            client, pos_store, load_drawings=lambda _lid: {}, atr_fetcher=lambda _sym: (500.0, 1.0)
        )
        p2 = pos_store.get_open_positions()[0]
        self.assertAlmostEqual(p2["entry_price"], 47900.0, places=6)
        self.assertAlmostEqual(p2["last_entry_price"], 48100.0, places=6)

        # 3. Partial take-profit (0.2 -> 0.1, entry_price 47900) -> last_entry_price must remain 48100!
        client.get_active_positions.return_value = [
            {
                "symbol": "BTCUSDT",
                "side": "LONG",
                "amount": 0.1,
                "signed_amount": 0.1,
                "entry_price": 47900.0,
                "mark_price": 48300.0,
                "unrealized_pnl": 40.0,
                "leverage": 10,
                "position_side": "LONG",
            }
        ]
        bpc.sync_binance_positions(
            client, pos_store, load_drawings=lambda _lid: {}, atr_fetcher=lambda _sym: (500.0, 1.0)
        )
        p3 = pos_store.get_open_positions()[0]
        self.assertEqual(p3["amount"], 0.1)
        self.assertAlmostEqual(p3["last_entry_price"], 48100.0, places=6)

    def test_position_trendline_defense_side_filter_and_drag_refresh(self) -> None:
        now_t = 1_796_520_000
        # Old steep descending 15m line projecting far below SHORT entry ($827.56) -> ~$716
        stale_short_line = {
            "id": "znL1Da",
            "interval": "15",
            "p1": 985.0,
            "t1": now_t - 97_200,
            "p2": 840.31,
            "t2": now_t - 48_600,
            "server_update_time": now_t - 40_000,
        }
        # Updated/dragged same-ID line projecting above SHORT entry (~$856)
        updated_short_line = {
            "id": "znL1Da",
            "interval": "15",
            "p1": 985.0,
            "t1": now_t - 97_200,
            "p2": 868.0,
            "t2": now_t - 9_000,
            "server_update_time": now_t - 60,
        }

        # 1. Must reject stale line far below SHORT entry price
        rejected = bpc.select_best_position_trendline(
            [stale_short_line], current_time=now_t, side="SHORT", reference_price=827.56
        )
        self.assertIsNone(rejected)

        # 2. Must accept updated line sitting above SHORT entry price
        accepted = bpc.select_best_position_trendline(
            [updated_short_line], current_time=now_t, side="SHORT", reference_price=827.56
        )
        self.assertIsNotNone(accepted)
        assert accepted is not None
        self.assertEqual(accepted["p2"], 868.0)

        # 3. Existing open position with stale coordinates + stop_loss_notified=True
        #    must adopt dragged coordinates and auto-reset stop_loss_notified when now safe
        pos_store = tad.PositionStore(self.db_path)
        pos_store.add_position("ZECUSDT", 827.56, amount=6.045, side="SHORT", trendline=stale_short_line)
        with pos_store.transaction():
            pos_store.get_open_positions()[0]["stop_loss_notified"] = True
            pos_store.save()

        client = MagicMock(spec=bc.BinanceFuturesClient)
        client.is_configured.return_value = True
        client.get_active_positions.return_value = [
            {
                "symbol": "ZECUSDT",
                "side": "SHORT",
                "amount": 6.045,
                "signed_amount": -6.045,
                "entry_price": 827.56,
                "mark_price": 824.60,
                "unrealized_pnl": 17.89,
                "leverage": 20,
                "position_side": "SHORT",
            }
        ]
        with patch.object(bpc.time, "time", return_value=now_t):
            bpc.sync_binance_positions(
                client,
                pos_store,
                load_drawings=lambda _lid: {"ZECUSDT": [updated_short_line]},
                atr_fetcher=lambda _sym: (38.9, 4.7),
            )
        synced_pos = pos_store.get_open_positions()[0]
        self.assertEqual(synced_pos["trendline"]["p2"], 868.0)
        self.assertFalse(synced_pos["stop_loss_notified"])

        # 4. Feature 3 stop loss with candle close $824.60 against refreshed ~$856 line must NOT alert
        bucket_1h = (now_t // 3600) * 3600
        candle_1h = {"open_time": bucket_1h - 3600, "close_time": bucket_1h - 1, "close": 824.60}
        with patch.object(arc, "get_closed_15m_candle", return_value=candle_1h), patch.object(
            tve, "get_layout_drawings", return_value={"ZECUSDT": [updated_short_line]}
        ), patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            alerts = arc.check_feature_3_stop_loss(self.notifier, pos_store, current_bucket=bucket_1h)
        self.assertEqual(alerts, [])
        mock_send.assert_not_called()

    def test_five_tf_resonance_long_short_edge_trigger_no_cooldown_and_no_1d(self) -> None:
        state_store = tad.ResonanceStateStore(self.db_path)
        # Simulate migrated legacy DB where old `initialized=True` is set, but `five_tf_initialized` is False.
        with state_store.transaction():
            state_store.data["initialized"] = True
            state_store.save()

        step_map = {"4h": 14400, "1h": 3600, "15m": 900, "5m": 300, "1m": 60}
        bull_closes = [100.0 + i * 1.2 for i in range(40)]
        bear_closes = [200.0 - i * 1.2 for i in range(40)]
        flat_closes = [150.0] * 40
        series_by_dir = {"BULL": bull_closes, "BEAR": bear_closes, "NEUTRAL": flat_closes}

        current_dirs: dict[str, dict[str, str]] = {
            "BTCUSDT": {"4h": "BULL", "1h": "BULL", "15m": "BULL", "5m": "BULL", "1m": "BULL"},
            "ETHUSDT": {"4h": "BEAR", "1h": "BEAR", "15m": "BEAR", "5m": "BEAR", "1m": "NEUTRAL"},
        }
        fetched_intervals: list[str] = []
        base_ts = 1_796_540_400.0  # Exact hour boundary

        def make_fetcher(now_val: float):
            def _fetch(sym: str, iv: str, _limit: int) -> list[dict[str, float | int | bool | str]]:
                if iv == "1d":
                    raise AssertionError("1d timeframe must NEVER be queried for 5-TF resonance alerts")
                fetched_intervals.append(iv)
                step = step_map[iv]
                bucket = int(now_val // step) * step
                closes = series_by_dir[current_dirs[sym][iv]]
                start_ts = bucket - len(closes) * step
                return _make_ohlc_bars(closes, start_ts=start_ts, step_sec=step)
            return _fetch

        # 1. Cold start: BTCUSDT is already 5-TF BULL, ETHUSDT is NONE -> must record baseline silently (0 alerts)
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            cold_alerts = arc.check_feature_1_resonance(
                self.notifier,
                state_store,
                watchlist=["BTCUSDT", "ETHUSDT"],
                now_ts=base_ts + 10,
                candle_fetcher=make_fetcher(base_ts + 10),
                cold_start=True,
            )
        self.assertEqual(cold_alerts, [])
        mock_send.assert_not_called()
        self.assertNotIn("1d", fetched_intervals)
        self.assertTrue(state_store.data["five_tf_initialized"])
        self.assertEqual(state_store.data["five_tf_resonance_state"], {"BTCUSDT": "LONG", "ETHUSDT": "NONE"})

        # 2. Minute 2 (+70s, no open positions yet): ETHUSDT 1m turns BEAR -> silent DB record, NO ServerChan push!
        current_dirs["ETHUSDT"]["1m"] = "BEAR"
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            alerts_m2 = arc.check_feature_1_resonance(
                self.notifier,
                state_store,
                watchlist=["BTCUSDT", "ETHUSDT"],
                now_ts=base_ts + 70,
                candle_fetcher=make_fetcher(base_ts + 70),
                open_positions=[],
            )
        self.assertEqual(alerts_m2, [])
        mock_send.assert_not_called()
        self.assertEqual(state_store.data["five_tf_resonance_state"]["ETHUSDT"], "SHORT")

        # 2b. Opposite-side (ETHUSDT LONG) & different-symbol (ZECUSDT SHORT) open position -> still silent!
        current_dirs["ETHUSDT"]["1m"] = "NEUTRAL"
        arc.check_feature_1_resonance(
            self.notifier,
            state_store,
            watchlist=["BTCUSDT", "ETHUSDT"],
            now_ts=base_ts + 130,
            candle_fetcher=make_fetcher(base_ts + 130),
            open_positions=[{"symbol": "ETHUSDT", "side": "LONG"}],
        )
        current_dirs["ETHUSDT"]["1m"] = "BEAR"
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            alerts_m2b = arc.check_feature_1_resonance(
                self.notifier,
                state_store,
                watchlist=["BTCUSDT", "ETHUSDT"],
                now_ts=base_ts + 190,
                candle_fetcher=make_fetcher(base_ts + 190),
                open_positions=[
                    {"symbol": "ETHUSDT", "side": "LONG"},
                    {"symbol": "ZECUSDT", "side": "SHORT"},
                ],
            )
        self.assertEqual(alerts_m2b, [])
        mock_send.assert_not_called()

        # 2c. Matching same-symbol & same-side open position (ETHUSDT SHORT in PositionStore DB): pushes & records!
        pos_store = tad.PositionStore(self.db_path)
        pos_store.add_position("ETHUSDT", 1900.0, amount=1.0, side="SHORT")
        current_dirs["ETHUSDT"]["1m"] = "NEUTRAL"
        arc.check_feature_1_resonance(
            self.notifier,
            state_store,
            watchlist=["BTCUSDT", "ETHUSDT"],
            now_ts=base_ts + 250,
            candle_fetcher=make_fetcher(base_ts + 250),
        )
        current_dirs["ETHUSDT"]["1m"] = "BEAR"
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            alerts_m2c = arc.check_feature_1_resonance(
                self.notifier,
                state_store,
                watchlist=["BTCUSDT", "ETHUSDT"],
                now_ts=base_ts + 310,
                candle_fetcher=make_fetcher(base_ts + 310),
            )
        self.assertEqual(len(alerts_m2c), 1)
        self.assertEqual(alerts_m2c[0]["symbol"], "ETHUSDT")
        self.assertEqual(alerts_m2c[0]["direction"], "SHORT")
        self.assertIn("ETH空", mock_send.call_args[0][0])
        self.assertIn("五周期共振", mock_send.call_args[0][0])

        # 3. Minute 7 (+370s): BTCUSDT 1m breaks to NEUTRAL -> state becomes NONE (no alert)
        current_dirs["BTCUSDT"]["1m"] = "NEUTRAL"
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            alerts_m3 = arc.check_feature_1_resonance(
                self.notifier,
                state_store,
                watchlist=["BTCUSDT", "ETHUSDT"],
                now_ts=base_ts + 370,
                candle_fetcher=make_fetcher(base_ts + 370),
            )
        self.assertEqual(alerts_m3, [])
        mock_send.assert_not_called()
        self.assertEqual(state_store.data["five_tf_resonance_state"]["BTCUSDT"], "NONE")

        # 4. Minute 8 (+430s): BTCUSDT 1m flips back to BULL with matching BTCUSDT LONG open position -> zero cooldown!
        #    First verify < 1% profit since last_entry_price suppresses alert (still records signal_events & state),
        #    then simulate send_alert failure (must NOT advance state), then succeed on retry when profit >= 1%.
        pos_store.add_position("BTCUSDT", 140.0, amount=0.05, side="LONG", last_entry_price=146.0)
        current_dirs["BTCUSDT"]["1m"] = "BULL"
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            alerts_sub_1pct = arc.check_feature_1_resonance(
                self.notifier,
                state_store,
                watchlist=["BTCUSDT", "ETHUSDT"],
                now_ts=base_ts + 430,
                candle_fetcher=make_fetcher(base_ts + 430),
            )
        self.assertEqual(alerts_sub_1pct, [])
        mock_send.assert_not_called()
        self.assertEqual(state_store.data["five_tf_resonance_state"]["BTCUSDT"], "LONG")

        # Break BTCUSDT back to NONE, update last_entry_price so +4.86% >= 1%, then re-enter BULL
        current_dirs["BTCUSDT"]["1m"] = "NEUTRAL"
        arc.check_feature_1_resonance(
            self.notifier,
            state_store,
            watchlist=["BTCUSDT", "ETHUSDT"],
            now_ts=base_ts + 490,
            candle_fetcher=make_fetcher(base_ts + 490),
        )
        pos_store.add_position("BTCUSDT", 140.0, amount=0.05, side="LONG", last_entry_price=140.0)
        current_dirs["BTCUSDT"]["1m"] = "BULL"
        f1_status: dict[str, object] = {}
        with patch.object(self.notifier, "send_alert", return_value=False):
            alerts_fail = arc.check_feature_1_resonance(
                self.notifier,
                state_store,
                watchlist=["BTCUSDT", "ETHUSDT"],
                now_ts=base_ts + 550,
                candle_fetcher=make_fetcher(base_ts + 550),
                status=f1_status,
            )
        self.assertEqual(alerts_fail, [])
        self.assertTrue(f1_status.get("had_error"))
        self.assertEqual(state_store.data["five_tf_resonance_state"]["BTCUSDT"], "NONE")

        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            alerts_m4 = arc.check_feature_1_resonance(
                self.notifier,
                state_store,
                watchlist=["BTCUSDT", "ETHUSDT"],
                now_ts=base_ts + 610,
                candle_fetcher=make_fetcher(base_ts + 610),
            )
        self.assertEqual(len(alerts_m4), 1)
        self.assertEqual(alerts_m4[0]["symbol"], "BTCUSDT")
        self.assertEqual(alerts_m4[0]["direction"], "LONG")
        self.assertIn("BTC多", mock_send.call_args[0][0])
        self.assertIn("五周期共振", mock_send.call_args[0][0])

        # Verify ALL 5 edge-triggered 5-TF resonance events (both silent & pushed) were recorded to SQLite signal_events
        saved_sigs = db_store.load_signal_events(self.db_path)
        self.assertEqual(
            [(s["symbol"], s["direction"], s["signal_type"]) for s in saved_sigs],
            [
                ("ETHUSDT", "SHORT", "FIVE_TF_RESONANCE"),
                ("ETHUSDT", "SHORT", "FIVE_TF_RESONANCE"),
                ("ETHUSDT", "SHORT", "FIVE_TF_RESONANCE"),
                ("BTCUSDT", "LONG", "FIVE_TF_RESONANCE"),
                ("BTCUSDT", "LONG", "FIVE_TF_RESONANCE"),
            ],
        )

    def test_backfill_five_tf_resonance_signals_replay_and_idempotency(self) -> None:
        # Simulate pre-existing schema v1 SQLite database without signal_events table
        with db_store.transaction(self.db_path) as conn:
            conn.execute("DROP TABLE IF EXISTS signal_events")
            conn.execute("PRAGMA user_version = 1")

        now_sec = 1_796_544_000
        step_map = {"4h": 14400, "1h": 3600, "15m": 900, "5m": 300, "1m": 60}

        def fake_range_fetcher(sym: str, iv: str, start_ms: int, end_ms: int, _limit: int):
            step = step_map[iv]
            start_s = (start_ms // 1000 // step) * step
            end_s = (end_ms // 1000 // step) * step
            n_bars = max(0, (end_s - start_s) // step)
            if iv != "1m":
                # Higher TFs steadily trending UP (all BULL)
                closes = [100.0 + i * 0.5 for i in range(n_bars)]
            else:
                # 1m: first half flat (NEUTRAL), then surges up (BULL -> triggers LONG #1),
                # then dips/flattens (NEUTRAL), then surges higher (BULL -> triggers LONG #2)
                closes = []
                price = 100.0
                mid_start = max(65, n_bars - 90)
                for i in range(n_bars):
                    if i < mid_start:
                        price = 100.0
                    elif i < mid_start + 25:
                        price += 0.6
                    elif i < mid_start + 55:
                        price = 115.0  # flattens EMA5/EMA10 -> NEUTRAL
                    else:
                        price += 0.8   # breaks higher -> 2nd LONG signal at higher price!
                    closes.append(price)
            return _make_ohlc_bars(closes, start_ts=start_s, step_sec=step)

        res1 = arc.backfill_five_tf_resonance_signals(
            self.db_path, watchlist=["BTCUSDT"], hours=2, now_ts=now_sec, candle_fetcher=fake_range_fetcher
        )
        self.assertGreaterEqual(res1["total_found"], 2)
        self.assertEqual(res1["total_inserted"], res1["total_found"])

        loaded = db_store.load_signal_events(self.db_path, symbol="BTCUSDT")
        self.assertEqual(len(loaded), res1["total_found"])
        self.assertTrue(all(s["direction"] == "LONG" for s in loaded))
        self.assertGreater(loaded[-1]["price"], loaded[0]["price"], "2nd LONG signal should occur at a higher price")

        # Repeat backfill must be 100% idempotent (0 new inserts)
        res2 = arc.backfill_five_tf_resonance_signals(
            self.db_path, watchlist=["BTCUSDT"], hours=2, now_ts=now_sec, candle_fetcher=fake_range_fetcher
        )
        self.assertEqual(res2["total_inserted"], 0)
        self.assertEqual(len(db_store.load_signal_events(self.db_path, symbol="BTCUSDT")), len(loaded))

    def test_five_tf_resonance_bucket_cache_snapshots_and_error_isolation(self) -> None:
        state_store = tad.ResonanceStateStore(self.db_path)
        step_map = {"4h": 14400, "1h": 3600, "15m": 900, "5m": 300, "1m": 60}
        bull_closes = [100.0 + i * 1.2 for i in range(40)]
        bear_closes = [200.0 - i * 1.2 for i in range(40)]
        series_by_dir = {"BULL": bull_closes, "BEAR": bear_closes}

        # BTCUSDT disagrees at 1h (4h=BULL, 1h=BEAR) -> state NONE, but still records live 5m/1m snapshot for UI!
        # ZECUSDT aligns across all 5 TFs -> fires LONG and caches 4h/1h/15m/5m across consecutive minutes inside same 5m bucket.
        dirs = {
            "BTCUSDT": {"4h": "BULL", "1h": "BEAR", "15m": "BULL", "5m": "BULL", "1m": "BEAR"},
            "ZECUSDT": {"4h": "BULL", "1h": "BULL", "15m": "BULL", "5m": "BULL", "1m": "BULL"},
        }
        calls: list[tuple[str, str]] = []
        tf_cache: dict[tuple[str, str], dict[str, object]] = {}
        base_ts = 1_796_540_400.0  # Exact 4h/1h/15m/5m/1m alignment

        def make_fetcher(now_val: float, *, fail_zec: bool = False):
            def _fetch(sym: str, iv: str, _limit: int):
                calls.append((sym, iv))
                if fail_zec and sym == "ZECUSDT":
                    raise bc.BinanceAPIError("transient error", code="NETWORK_ERROR")
                step = step_map[iv]
                bucket = int(now_val // step) * step
                closes = series_by_dir[dirs[sym][iv]]
                return _make_ohlc_bars(closes, start_ts=bucket - len(closes) * step, step_sec=step)
            return _fetch

        with patch.object(self.notifier, "send_alert", return_value=True):
            alerts1 = arc.check_feature_1_resonance(
                self.notifier,
                state_store,
                watchlist=["BTCUSDT", "ZECUSDT"],
                now_ts=base_ts + 10,
                tf_trend_cache=tf_cache,
                candle_fetcher=make_fetcher(base_ts + 10),
                cold_start=False,
                open_positions=[{"symbol": "ZECUSDT", "side": "LONG", "entry_price": 140.0}],
            )
        self.assertEqual([a["symbol"] for a in alerts1], ["ZECUSDT"])
        snaps = state_store.data["five_tf_snapshots"]
        self.assertEqual(snaps["BTCUSDT"]["state"], "NONE")
        self.assertEqual(snaps["BTCUSDT"]["trend_5m"], "BULL")
        self.assertEqual(snaps["BTCUSDT"]["trend_1m"], "BEAR")
        self.assertEqual(snaps["ZECUSDT"]["state"], "LONG")
        self.assertEqual(snaps["ZECUSDT"]["trend_1m"], "BULL")

        # Next minute (+70s, still inside same 5m/15m/1h/4h bucket): ONLY 1m should be fetched for each symbol!
        calls.clear()
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            alerts2 = arc.check_feature_1_resonance(
                self.notifier,
                state_store,
                watchlist=["BTCUSDT", "ZECUSDT"],
                now_ts=base_ts + 70,
                tf_trend_cache=tf_cache,
                candle_fetcher=make_fetcher(base_ts + 70),
                cold_start=False,
            )
        self.assertEqual(alerts2, [])
        mock_send.assert_not_called()
        self.assertEqual(calls, [("BTCUSDT", "1m"), ("ZECUSDT", "1m")])

        # Transient API error on ZECUSDT must preserve persisted "LONG" state (no false NONE reset!)
        err_status: dict[str, object] = {}
        arc.check_feature_1_resonance(
            self.notifier,
            state_store,
            watchlist=["BTCUSDT", "ZECUSDT"],
            now_ts=base_ts + 130,
            tf_trend_cache=tf_cache,
            candle_fetcher=make_fetcher(base_ts + 130, fail_zec=True),
            status=err_status,
        )
        self.assertTrue(err_status.get("had_error"))
        self.assertEqual(state_store.data["five_tf_resonance_state"]["ZECUSDT"], "LONG")

    def test_daemon_1m_cadence_runs_feature_1_once_per_minute(self) -> None:
        cfg = {
            "database_path": str(self.db_path),
            "watchlist_symbols": ["BTCUSDT", "ETHUSDT", "ZECUSDT"],
            "tradingview_layout_id": "ig0LuDL8",
            "atr_cfg": config.get_atr_trailing_config(),
        }
        daemon = tad.TradeAlertDaemon(cfg, dry_run=True)
        base_1m = 1_796_540_400.0 + 180.0  # HH:03:00 (not 15m/1h boundary)

        with patch.object(tad, "check_feature_1_resonance", return_value=[]) as mock_f1, patch.object(
            tad, "check_feature_2_breakout", return_value=[]
        ), patch.object(tad, "check_feature_3_stop_loss", return_value=[]), patch.object(
            tad, "check_feature_4_trailing_stops", return_value=[]
        ):
            # At HH:03:04 (< 6s) -> skip 1m check
            daemon.run_iteration(now=base_1m + 4)
            self.assertEqual(mock_f1.call_count, 0)

            # At HH:03:08 (>= 6s) -> runs once for HH:03
            daemon.run_iteration(now=base_1m + 8)
            self.assertEqual(mock_f1.call_count, 1)

            # At HH:03:20 (same 1m bucket) -> does NOT re-run
            daemon.run_iteration(now=base_1m + 20)
            self.assertEqual(mock_f1.call_count, 1)

            # At HH:04:08 (next 1m bucket) -> runs again
            daemon.run_iteration(now=base_1m + 68)
            self.assertEqual(mock_f1.call_count, 2)

    def test_position_trend_misalignment_15m_warning_1h_exit_and_recovery_reset(self) -> None:
        pos_store = tad.PositionStore(self.db_path)
        pos_store.add_position("ZECUSDT", 825.0, amount=5.0, side="SHORT")

        bull_closes = [800.0 + i * 1.5 for i in range(40)]
        bear_closes = [860.0 - i * 1.5 for i in range(40)]
        flat_closes = [825.0] * 40
        series = {"BULL": bull_closes, "BEAR": bear_closes, "NEUTRAL": flat_closes}
        cur_dir = {"15m": "BEAR", "1h": "BEAR"}
        base_ts = 1_796_544_000.0

        def make_fetcher(now_val: float):
            def _fetch(_sym: str, iv: str, _lim: int):
                step = 900 if iv == "15m" else 3600
                bucket = int(now_val // step) * step
                closes = series[cur_dir[iv]]
                return _make_ohlc_bars(closes, start_ts=bucket - len(closes) * step, step_sec=step)
            return _fetch

        # 1. Aligned (15m & 1h BEAR for SHORT) -> 0 alerts, arms both intervals
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res0 = arc.check_position_trend_misalignment(
                self.notifier, pos_store, "15m", now_ts=base_ts + 20, candle_fetcher=make_fetcher(base_ts + 20)
            )
            res0_1h = arc.check_position_trend_misalignment(
                self.notifier, pos_store, "1h", now_ts=base_ts + 20, candle_fetcher=make_fetcher(base_ts + 20)
            )
        self.assertEqual(res0, [])
        self.assertEqual(res0_1h, [])
        mock_send.assert_not_called()

        # 2. 15m turns NEUTRAL -> fires 15m warning once
        cur_dir["15m"] = "NEUTRAL"
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res1 = arc.check_position_trend_misalignment(
                self.notifier, pos_store, "15m", now_ts=base_ts + 920, candle_fetcher=make_fetcher(base_ts + 920)
            )
        self.assertEqual(len(res1), 1)
        self.assertIn("ZEC空 15m转中性", mock_send.call_args[0][0])

        # 3. Still misaligned next 15m (BULL) -> does NOT double-alert
        cur_dir["15m"] = "BULL"
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res2 = arc.check_position_trend_misalignment(
                self.notifier, pos_store, "15m", now_ts=base_ts + 1820, candle_fetcher=make_fetcher(base_ts + 1820)
            )
        self.assertEqual(res2, [])
        mock_send.assert_not_called()

        # 4. Recovers to BEAR -> resets flag silently; breaking again later re-alerts!
        cur_dir["15m"] = "BEAR"
        arc.check_position_trend_misalignment(
            self.notifier, pos_store, "15m", now_ts=base_ts + 2720, candle_fetcher=make_fetcher(base_ts + 2720)
        )
        self.assertFalse(pos_store.get_open_positions()[0].get("trend_15m_misaligned_notified"))

        cur_dir["15m"] = "BULL"
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res3 = arc.check_position_trend_misalignment(
                self.notifier, pos_store, "15m", now_ts=base_ts + 3620, candle_fetcher=make_fetcher(base_ts + 3620)
            )
        self.assertEqual(len(res3), 1)

        # 5. 1h turns NEUTRAL -> fires strong 1h exit alert
        cur_dir["1h"] = "NEUTRAL"
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res_1h = arc.check_position_trend_misalignment(
                self.notifier, pos_store, "1h", now_ts=base_ts + 3620, candle_fetcher=make_fetcher(base_ts + 3620)
            )
        self.assertEqual(len(res_1h), 1)
        self.assertIn("ZEC空 1h转中性离场", mock_send.call_args[0][0])

    def test_position_trend_misalignment_requires_prior_alignment(self) -> None:
        pos_store = tad.PositionStore(self.db_path)
        base_ts = 1_796_544_000.0
        # 1. Opened when 15m/1h were NEUTRAL -> must NOT alert while still unaligned (NEUTRAL or opposite)
        pos_store.add_position(
            "BTCUSDT",
            47624.0,
            amount=0.1,
            side="SHORT",
            entry_time=config.get_beijing_time_str(base_ts - 200),
        )
        flat_closes = [47650.0] * 40
        bull_closes = [47000.0 + i * 20.0 for i in range(40)]
        bear_closes = [48000.0 - i * 20.0 for i in range(40)]
        series = {"NEUTRAL": flat_closes, "BULL": bull_closes, "BEAR": bear_closes}
        cur_dir = {"15m": "NEUTRAL", "1h": "BULL"}

        def make_fetcher(now_val: float):
            def _fetch(_sym: str, iv: str, _lim: int):
                step = 900 if iv == "15m" else 3600
                bucket = int(now_val // step) * step
                closes = series[cur_dir[iv]]
                return _make_ohlc_bars(closes, start_ts=bucket - len(closes) * step, step_sec=step)
            return _fetch

        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res_n = arc.check_position_trend_misalignment(
                self.notifier, pos_store, "15m", now_ts=base_ts + 20, candle_fetcher=make_fetcher(base_ts + 20)
            )
            res_1h_b = arc.check_position_trend_misalignment(
                self.notifier, pos_store, "1h", now_ts=base_ts + 20, candle_fetcher=make_fetcher(base_ts + 20)
            )
            cur_dir["15m"] = "BULL"
            res_b = arc.check_position_trend_misalignment(
                self.notifier, pos_store, "15m", now_ts=base_ts + 920, candle_fetcher=make_fetcher(base_ts + 920)
            )
        self.assertEqual(res_n, [])
        self.assertEqual(res_1h_b, [])
        self.assertEqual(res_b, [])
        mock_send.assert_not_called()
        btc_pos = [p for p in pos_store.get_open_positions() if p["symbol"] == "BTCUSDT"][0]
        self.assertFalse(btc_pos.get("trend_15m_aligned_seen", False))

        # 2. Once BTCUSDT reaches BEAR alignment, breaking back to NEUTRAL WILL alert
        cur_dir["15m"] = "BEAR"
        arc.check_position_trend_misalignment(
            self.notifier, pos_store, "15m", now_ts=base_ts + 1820, candle_fetcher=make_fetcher(base_ts + 1820)
        )
        btc_pos = [p for p in pos_store.get_open_positions() if p["symbol"] == "BTCUSDT"][0]
        self.assertTrue(btc_pos.get("trend_15m_aligned_seen"))

        cur_dir["15m"] = "NEUTRAL"
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res_break = arc.check_position_trend_misalignment(
                self.notifier, pos_store, "15m", now_ts=base_ts + 2720, candle_fetcher=make_fetcher(base_ts + 2720)
            )
        self.assertEqual(len(res_break), 1)
        self.assertIn("BTC空 15m转中性", mock_send.call_args[0][0])

        # 3. Position opened when entry closed bar (close_time <= entry_ts) WAS BEAR, then broke on first check -> alerts!
        pos_store.add_position(
            "ETHUSDT",
            1460.0,
            amount=1.0,
            side="SHORT",
            entry_time=config.get_beijing_time_str(base_ts - 200),
        )
        # 39 declining BEAR bars + final bounce bar closing at base_ts - 1 (NEUTRAL/BULL)
        eth_closes = [1500.0 - i * 1.5 for i in range(39)] + [1510.0]
        eth_bars = _make_ohlc_bars(eth_closes, start_ts=int(base_ts) - len(eth_closes) * 900, step_sec=900)

        def fetch_eth_or_btc(sym: str, iv: str, lim: int):
            if sym == "ETHUSDT":
                return eth_bars
            return make_fetcher(base_ts + 20)(sym, iv, lim)

        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res_entry_aligned = arc.check_position_trend_misalignment(
                self.notifier, pos_store, "15m", now_ts=base_ts + 20, candle_fetcher=fetch_eth_or_btc
            )
        self.assertEqual([ev["symbol"] for ev in res_entry_aligned], ["ETHUSDT"])
        mock_send.assert_called_once()

    def test_position_15m_reentry_warning_strict_crossover_and_no_false_positive(self) -> None:
        now_t = 1_796_544_000
        bucket_15m = (now_t // 900) * 900
        open_t = bucket_15m - 900
        prev_open_t = open_t - 900

        # Descending defense line projecting ~856; unrelated ascending line below projecting ~760
        desc_line = {
            "id": "DESC1", "interval": "15",
            "p1": 900.0, "t1": open_t - 36000, "p2": 856.0, "t2": open_t,
            "server_update_time": open_t - 60,
        }
        asc_below = {
            "id": "ASC_LOW", "interval": "15",
            "p1": 720.0, "t1": open_t - 36000, "p2": 760.0, "t2": open_t,
            "server_update_time": open_t - 30,
        }

        pos_store = tad.PositionStore(self.db_path)
        pos_store.add_position("ZECUSDT", 827.0, amount=5.0, side="SHORT", trendline=desc_line)

        # 1. Price stays at 824 -> 826 (both above unrelated asc_below=760, both below desc_line=856): MUST NOT false-alert!
        safe_candle = {
            "open_time": open_t, "close_time": bucket_15m - 1, "close": 826.0,
            "prev_candle": {"open_time": prev_open_t, "close_time": open_t - 1, "close": 824.0},
        }
        with patch.object(tve, "get_layout_drawings", return_value={"ZECUSDT": [desc_line, asc_below]}), patch.object(
            arc, "get_closed_15m_candle", return_value=safe_candle
        ), patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            warns_safe = arc.check_feature_3_15m_reentry_warning(self.notifier, pos_store, current_bucket=bucket_15m)
        self.assertEqual(warns_safe, [])
        mock_send.assert_not_called()

        # 2. Strict crossover back above desc_line (prev 852 <= line_prev, close 862 > line_now=856) -> fires 15m warning!
        breach_candle = {
            "open_time": open_t, "close_time": bucket_15m - 1, "close": 862.0,
            "prev_candle": {"open_time": prev_open_t, "close_time": open_t - 1, "close": 852.0},
        }
        with patch.object(tve, "get_layout_drawings", return_value={"ZECUSDT": [desc_line, asc_below]}), patch.object(
            arc, "get_closed_15m_candle", return_value=breach_candle
        ), patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            warns_hit = arc.check_feature_3_15m_reentry_warning(self.notifier, pos_store, current_bucket=bucket_15m)
        self.assertEqual(len(warns_hit), 1)
        self.assertEqual(warns_hit[0]["trendline_id"], "DESC1")
        self.assertIn("ZEC空 15m破线平空止损", mock_send.call_args[0][0])
        self.assertIn("市价平空止损", mock_send.call_args[0][1])

        # 3. Same 15m candle re-run -> deduplicated!
        with patch.object(tve, "get_layout_drawings", return_value={"ZECUSDT": [desc_line, asc_below]}), patch.object(
            arc, "get_closed_15m_candle", return_value=breach_candle
        ), patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            warns_dup = arc.check_feature_3_15m_reentry_warning(self.notifier, pos_store, current_bucket=bucket_15m)
        self.assertEqual(warns_dup, [])
        mock_send.assert_not_called()

    def test_position_15m_ema10_pullback_long_short_cooldown_and_guards(self) -> None:
        base_ts = 1_796_544_000.0
        bucket_15m = int(base_ts // 900) * 900
        pos_store = tad.PositionStore(self.db_path)
        pos_store.add_position("BTCUSDT", 47000.0, amount=0.2, side="LONG")
        pos_store.add_position("ETHUSDT", 1560.0, amount=2.0, side="SHORT")

        bull_bars = _make_ohlc_bars(
            [47000.0 + i * 40.0 for i in range(30)],
            start_ts=bucket_15m - 30 * 900,
            step_sec=900,
        )
        bear_bars = _make_ohlc_bars(
            [1620.0 - i * 4.0 for i in range(30)],
            start_ts=bucket_15m - 30 * 900,
            step_sec=900,
        )
        _, btc_ema5, btc_ema10, _ = ssp.evaluate_timeframe_trend(bull_bars, fast=5, slow=10)
        _, eth_ema5, eth_ema10, _ = ssp.evaluate_timeframe_trend(bear_bars, fast=5, slow=10)
        assert btc_ema5 is not None and btc_ema10 is not None
        assert eth_ema5 is not None and eth_ema10 is not None

        def _fetch(sym: str, iv: str, lim: int):
            self.assertEqual(iv, "15m")
            return bull_bars if sym == "BTCUSDT" else bear_bars

        tf_cache: dict[tuple[str, str], dict] = {}

        # 1. Above EMA10 for LONG / below EMA10 for SHORT -> no pullback alert yet
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res_away = arc.check_position_15m_ema10_pullback(
                self.notifier,
                pos_store,
                now_ts=base_ts + 30.0,
                tf_trend_cache=tf_cache,
                price_cache={"BTCUSDT": btc_ema10 * 1.015, "ETHUSDT": eth_ema10 * 0.985},
                candle_fetcher=_fetch,
            )
        self.assertEqual(res_away, [])
        mock_send.assert_not_called()

        # 2. Intrabar touch into live EMA10 -> BOTH LONG and SHORT trigger immediately using cached 15m base
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res_hit = arc.check_position_15m_ema10_pullback(
                self.notifier,
                pos_store,
                now_ts=base_ts + 40.0,
                tf_trend_cache=tf_cache,
                price_cache={"BTCUSDT": btc_ema10, "ETHUSDT": eth_ema10},
                candle_fetcher=lambda *_args: self.fail("Expected tf_trend_cache hit inside same 15m bucket"),
            )
        self.assertEqual(len(res_hit), 2)
        by_sym = {ev["symbol"]: ev for ev in res_hit}
        self.assertEqual(by_sym["BTCUSDT"]["side"], "LONG")
        self.assertEqual(by_sym["BTCUSDT"]["pullback_count"], 1)
        self.assertEqual(by_sym["ETHUSDT"]["side"], "SHORT")
        self.assertEqual(by_sym["ETHUSDT"]["pullback_count"], 1)
        self.assertTrue(all("EMA10加仓" in call[0][0] for call in mock_send.call_args_list))

        # 3. Same bucket or < 30m next bucket -> cooldown suppresses duplicate alerts
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res_cool = arc.check_position_15m_ema10_pullback(
                self.notifier,
                pos_store,
                now_ts=base_ts + 930.0,
                tf_trend_cache=tf_cache,
                price_cache={"BTCUSDT": btc_ema10, "ETHUSDT": eth_ema10},
                candle_fetcher=_fetch,
            )
        self.assertEqual(res_cool, [])
        mock_send.assert_not_called()

        # 4. After >= 30m: overshoot (> 1% past EMA10) is ignored; exact re-touch fires 2nd alert when eligible
        overshoot_ts = base_ts + 1830.0
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res_deep = arc.check_position_15m_ema10_pullback(
                self.notifier,
                pos_store,
                now_ts=overshoot_ts,
                tf_trend_cache={},
                price_cache={"BTCUSDT": btc_ema10 * 0.985, "ETHUSDT": eth_ema10 * 1.015},
                candle_fetcher=_fetch,
            )
        self.assertEqual(res_deep, [])
        mock_send.assert_not_called()

        # Mark BTCUSDT as stop_loss_notified -> only ETHUSDT SHORT fires 2nd pullback alert
        with pos_store.transaction():
            for p in pos_store.get_open_positions():
                if p["symbol"] == "BTCUSDT":
                    p["stop_loss_notified"] = True
            pos_store.save()
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res_second = arc.check_position_15m_ema10_pullback(
                self.notifier,
                pos_store,
                now_ts=overshoot_ts,
                tf_trend_cache={},
                price_cache={"BTCUSDT": btc_ema10, "ETHUSDT": eth_ema10},
                candle_fetcher=_fetch,
            )
        self.assertEqual(len(res_second), 1)
        self.assertEqual(res_second[0]["symbol"], "ETHUSDT")
        self.assertEqual(res_second[0]["pullback_count"], 2)

        # 5. If scaled in recently so profit since last_entry_price < 1% (even though blended entry_price >= 1%), suppress alert!
        later_ts = base_ts + 3700.0
        with pos_store.transaction():
            for p in pos_store.get_open_positions():
                if p["symbol"] == "ETHUSDT":
                    p["last_entry_price"] = eth_ema10 * 1.005  # Only +0.5% profit from last add-in (< +1.0%)
            pos_store.save()
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res_sub_1pct = arc.check_position_15m_ema10_pullback(
                self.notifier,
                pos_store,
                now_ts=later_ts,
                tf_trend_cache={},
                price_cache={"BTCUSDT": btc_ema10, "ETHUSDT": eth_ema10},
                candle_fetcher=_fetch,
            )
        self.assertEqual(res_sub_1pct, [])
        mock_send.assert_not_called()

    def test_position_1m_ema_cross_take_profit_arms_triggers_and_resets(self) -> None:
        base_ts = 1_796_544_000
        pos_store = tad.PositionStore(self.db_path)
        pos_store.add_position("BTCUSDT", 50000.0, amount=0.2, side="SHORT")
        pos_store.add_position("ETHUSDT", 1450.0, amount=2.0, side="LONG")

        # Mark BTC SHORT armed at base_ts + 20, leave ETH LONG disarmed initially
        with pos_store.transaction():
            for p in pos_store.get_open_positions():
                if p["symbol"] == "BTCUSDT":
                    p["ema_1m_cross_watch"] = True
                    p["ema_1m_cross_watch_since"] = base_ts + 20
            pos_store.save()

        # 1. Pre-cross (both last bars still bearish: 50500 down to 49000) -> NO alert, switch stays armed
        bear_closes = [50500.0 - i * 40.0 for i in range(25)]
        bear_bars = _make_ohlc_bars(bear_closes, start_ts=base_ts - 24 * 60, step_sec=60)
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res_hold = arc.check_position_1m_ema_cross_take_profit(
                self.notifier,
                pos_store,
                now_ts=float(base_ts + 66),
                candle_fetcher=lambda _s, _iv, _lim: bear_bars,
            )
        self.assertEqual(res_hold, [])
        mock_send.assert_not_called()
        btc_now = next(p for p in pos_store.get_open_positions() if p["symbol"] == "BTCUSDT")
        self.assertTrue(btc_now["ema_1m_cross_watch"])

        # 2. Golden cross (EMA5 crosses > EMA10 on bar closed BEFORE watch_since) -> ignored
        flat_then_up = [50000.0] * 20 + [49900.0, 49850.0, 49820.0, 49810.0, 50300.0]
        stale_bars = _make_ohlc_bars(flat_then_up, start_ts=base_ts - 25 * 60, step_sec=60)
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_send:
            res_stale = arc.check_position_1m_ema_cross_take_profit(
                self.notifier,
                pos_store,
                now_ts=float(base_ts + 66),
                candle_fetcher=lambda _s, _iv, _lim: stale_bars,
            )
        self.assertEqual(res_stale, [])
        mock_send.assert_not_called()

        # 3. Fresh golden cross closed AFTER since (base_ts + 60 - 1) -> fires alert & auto-resets switch!
        fresh_bars = _make_ohlc_bars(flat_then_up, start_ts=base_ts - 24 * 60, step_sec=60)
        s_fresh = ssp.evaluate_timeframe_trend_series(fresh_bars, fast=5, slow=10)
        self.assertLessEqual(s_fresh[-2][1], s_fresh[-2][2])
        self.assertGreater(s_fresh[-1][1], s_fresh[-1][2])

        # First simulate send failure -> keeps watch armed & sets had_error
        err_status: dict = {}
        with patch.object(self.notifier, "send_alert", return_value=False) as mock_fail:
            res_fail = arc.check_position_1m_ema_cross_take_profit(
                self.notifier,
                pos_store,
                now_ts=float(base_ts + 66),
                candle_fetcher=lambda _s, _iv, _lim: fresh_bars,
                status=err_status,
            )
        self.assertEqual(res_fail, [])
        self.assertEqual(mock_fail.call_count, 1)
        self.assertTrue(err_status.get("had_error"))
        self.assertTrue(next(p for p in pos_store.get_open_positions() if p["symbol"] == "BTCUSDT")["ema_1m_cross_watch"])

        # Now send succeeds -> fires 1 alert & resets ema_1m_cross_watch=False
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_ok:
            res_hit = arc.check_position_1m_ema_cross_take_profit(
                self.notifier,
                pos_store,
                now_ts=float(base_ts + 66),
                candle_fetcher=lambda _s, _iv, _lim: fresh_bars,
            )
        self.assertEqual(len(res_hit), 1)
        self.assertEqual(res_hit[0]["symbol"], "BTCUSDT")
        self.assertEqual(res_hit[0]["side"], "SHORT")
        self.assertIn("BTC空 1m金叉平空止盈", mock_ok.call_args[0][0])
        self.assertIn("止盈开关已自动复位", mock_ok.call_args[0][1])
        btc_after = next(p for p in pos_store.get_open_positions() if p["symbol"] == "BTCUSDT")
        self.assertFalse(btc_after["ema_1m_cross_watch"])
        self.assertEqual(btc_after["ema_1m_cross_triggered_at"], fresh_bars[-1]["close_time"])

        # Re-run on next tick -> disarmed so zero duplicate alerts
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_none:
            self.assertEqual(
                arc.check_position_1m_ema_cross_take_profit(
                    self.notifier,
                    pos_store,
                    now_ts=float(base_ts + 126),
                    candle_fetcher=lambda _s, _iv, _lim: fresh_bars,
                ),
                [],
            )
        mock_none.assert_not_called()

        # 4. Arm ETH LONG -> death cross (EMA5 < EMA10) triggers LONG take-profit alert
        with pos_store.transaction():
            for p in pos_store.get_open_positions():
                if p["symbol"] == "ETHUSDT":
                    p["ema_1m_cross_watch"] = True
                    p["ema_1m_cross_watch_since"] = base_ts + 10
            pos_store.save()
        up_then_down = [1450.0] * 20 + [1460.0, 1465.0, 1468.0, 1469.0, 1430.0]
        death_bars = _make_ohlc_bars(up_then_down, start_ts=base_ts - 24 * 60, step_sec=60)
        with patch.object(self.notifier, "send_alert", return_value=True) as mock_eth:
            res_eth = arc.check_position_1m_ema_cross_take_profit(
                self.notifier,
                pos_store,
                now_ts=float(base_ts + 66),
                candle_fetcher=lambda _s, _iv, _lim: death_bars,
            )
        self.assertEqual(len(res_eth), 1)
        self.assertEqual(res_eth[0]["symbol"], "ETHUSDT")
        self.assertEqual(res_eth[0]["side"], "LONG")
        self.assertIn("ETH多 1m死叉平多止盈", mock_eth.call_args[0][0])


class TestV4FrontendCockpitAndAccountVM(unittest.TestCase):
    def test_drawdown_never_exceeds_100pct_after_deposit_and_loss(self) -> None:
        curve = [
            {"timestamp": 1000, "equity": 477.91, "raw_equity": 477.91},
            {"timestamp": 2000, "equity": 740.13, "raw_equity": 740.13},
            {"timestamp": 3000, "equity": 84.97, "raw_equity": 84.97},
            {"timestamp": 4000, "equity": 184.97, "raw_equity": 184.97},
        ]
        # +513 USDT deposited before timestamp 3000 while losing peak profit + deposit, then -200 withdrawn before 4000
        qm._recompute_curve_drawdowns(
            curve,
            initial_equity=477.91,
            effective_transfers=[(2500, 513.0), (3500, -200.0)],
        )
        self.assertAlmostEqual(curve[1]["net_invested"], 477.91, places=2)
        self.assertAlmostEqual(curve[2]["net_invested"], 990.91, places=2)
        self.assertAlmostEqual(curve[3]["net_invested"], 790.91, places=2)
        self.assertAlmostEqual(curve[2]["drawdown_usd"], 1168.16, places=2)
        self.assertLessEqual(curve[2]["drawdown_pct"], 100.0)
        self.assertAlmostEqual(curve[2]["drawdown_pct"], 93.22, places=2)

    def test_drawings_summary_payload_parses_latest_15m_and_1h_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_path = Path(td) / "tradingview_drawings_ig0LuDL8.json"
            empty_res = ada._build_drawings_summary_payload(cache_path, "ig0LuDL8", now_ts=1_795_500_000)
            self.assertEqual(empty_res["drawings"], {})
            self.assertIsNone(empty_res["updated_at"])

            now_t = 1_795_500_000
            cache_path.write_text(
                json.dumps(
                    {
                        "layout_id": "ig0LuDL8",
                        "updated_at": "2026-12-06 00:10:00",
                        "drawings_by_symbol": {
                            "BTCUSDT": [
                                {"id": "L15_OLD", "interval": "15", "t1": now_t - 720000, "p1": 50000, "t2": now_t - 500000, "p2": 49000, "server_update_time": now_t - 400000},
                                {"id": "L15_NEW", "interval": "15", "t1": now_t - 7200, "p1": 45000, "t2": now_t - 1800, "p2": 44000, "server_update_time": now_t - 100},
                                {"id": "L1D_1", "interval": "1D", "t1": now_t - 86400 * 30, "p1": 60000, "t2": now_t - 86400 * 10, "p2": 52000, "server_update_time": now_t - 86400 * 5},
                                {"id": "L60_1", "interval": "60", "t1": now_t - 86400 * 14, "p1": 43000, "t2": now_t - 86400 * 10, "p2": 43500, "server_update_time": now_t - 200},
                            ],
                        },
                    }
                ),
                encoding="utf-8",
            )
            res = ada._build_drawings_summary_payload(cache_path, "ig0LuDL8", now_ts=now_t)
            btc = res["drawings"]["BTCUSDT"]
            self.assertEqual(btc["count_15m"], 3)
            self.assertEqual(btc["count_1h"], 1)
            self.assertEqual(btc["line_15m"]["id"], "L15_NEW")
            self.assertEqual(btc["line_15m"]["slope"], "DESC")
            self.assertEqual([ln["id"] for ln in btc["lines_15m"]], ["L15_NEW", "L15_OLD", "L1D_1"])
            self.assertEqual(btc["line_1h"]["id"], "L60_1")
            self.assertEqual(btc["line_1h"]["slope"], "ASC")
            self.assertEqual([ln["id"] for ln in btc["lines_1h"]], ["L60_1"])

    def test_daily_reviews_db_cli_validation_and_http_api(self) -> None:
        from http.server import ThreadingHTTPServer
        import threading
        import urllib.error
        import urllib.request

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "review_test.sqlite3"
            report_payload = {
                "daily_pnl": [
                    {
                        "date": "2026-12-06",
                        "realized_pnl": -580.49,
                        "fee": 60.49,
                        "funding_fee": 0.87,
                        "net_pnl": -640.11,
                        "trades_count": 11,
                        "wins": 1,
                        "losses": 10,
                        "breakeven": 0,
                        "capital_base": 1217.43,
                        "return_pct": -52.58,
                    }
                ],
                "trade_history": [
                    {"symbol": "ZECUSDT", "side": "SHORT", "closed_at": "2026-12-06 00:40:29"},
                    {"symbol": "ETHUSDT", "side": "SHORT", "closed_at": "2026-12-06 09:18:59"},
                ],
            }
            db_store.publish_report(db_path, report_payload)
            with db_store.transaction(db_path) as conn:
                conn.execute(
                    "INSERT INTO trade_fills (symbol, trade_id, timestamp, payload) VALUES (?, ?, ?, ?)",
                    ("ZECUSDT", "F1", 1796518800000, json.dumps({"orderId": 1001})),
                )
                conn.execute(
                    "INSERT INTO trade_fills (symbol, trade_id, timestamp, payload) VALUES (?, ?, ?, ?)",
                    ("ZECUSDT", "F2", 1796518801000, json.dumps({"orderId": 1001})),
                )
                conn.execute(
                    "INSERT INTO trade_fills (symbol, trade_id, timestamp, payload) VALUES (?, ?, ?, ?)",
                    ("ETHUSDT", "F3", 1796522400000, json.dumps({"orderId": 1002})),
                )
            db_store.record_signal_events(
                db_path,
                [
                    {
                        "symbol": "ETHUSDT",
                        "direction": "SHORT",
                        "signal_type": "FIVE_TF_RESONANCE",
                        "price": 1350.0,
                        "timestamp": 1796518800,
                        "triggered_at": "2026-12-06T09:00:00+08:00",
                    },
                    {
                        "symbol": "ZECUSDT",
                        "direction": "SHORT",
                        "signal_type": "BREAKOUT_15M",
                        "price": 805.0,
                        "timestamp": 1796522400,
                        "triggered_at": "2026-12-06T10:00:00+08:00",
                    },
                ],
            )

            sample_review = {
                "review_date": "2026-12-06",
                "scores": {
                    "entry_signal": {"label": "入场信号匹配度", "score": 16, "note": "仅顺大空开单，但多次无 15m 破位密集追空"},
                    "risk_discipline": {"label": "风控与止损执行", "score": 14, "note": "亏损后频繁补空反手，缺少硬止损冷却"},
                    "atr_management": {"label": "持仓与 ATR 保本", "score": 12, "note": "首单盈利 352U 后未守住利润窗口"},
                    "position_sizing": {"label": "仓位与交易频次", "score": 8, "note": "单日 11 笔交易且手续费高达 60.49U"},
                },
                "summary": "大方向看空判断正确且首单大赚，但平仓后短时间内高密度追空 10 笔连损。",
                "highlights": ["顺应 1h/4h 空头方向，隔夜 ZEC 空单兑现 +352.45U"],
                "mistakes": ["ZEC 止盈后仅隔 25 分钟在非破位区重仓追空导致快速回撤"],
                "trade_notes": [
                    {
                        "order_no": "ORD-051",
                        "symbol": "ZECUSDT",
                        "side": "SHORT",
                        "entry_time": "2026-12-05 21:52:03",
                        "closed_at": "2026-12-06 00:40:29",
                        "entry_price": 796.13,
                        "exit_price": 764.37,
                        "net_pnl": 352.45,
                        "pnl_pct": 3.99,
                        "tag": "顺势主波段",
                        "verdict": "GOOD",
                        "comment": "精准吃到主力空头腿，成功落袋",
                    }
                ],
                "action_items": ["单日同方向连亏 2 笔后强制暂停 1 小时"],
            }
            saved = drc.save_daily_review_from_payload(db_path, sample_review)
            self.assertEqual(saved["total_score"], 50)
            self.assertEqual(saved["grade"], "D")
            self.assertEqual(saved["metrics"]["orders_count"], 2)
            self.assertEqual(saved["metrics"]["trades_count"], 11)
            self.assertEqual(saved["metrics"]["win_rate_pct"], 9.1)
            self.assertEqual(saved["metrics"]["signals_total"], 2)
            self.assertEqual(saved["metrics"]["signals_breakout_15m"], 1)
            self.assertEqual(saved["metrics"]["signals_five_tf"], 1)

            # Invalid score exceeding max must crash loudly
            bad_review = json.loads(json.dumps(sample_review))
            bad_review["scores"]["entry_signal"]["score"] = 35
            with self.assertRaises(ValueError):
                db_store.upsert_daily_review(db_path, bad_review)

            # Verify live HTTP routes /review.html & /api/reviews
            handler_cls = ada.create_handler(db_path)
            server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                html_resp = urllib.request.urlopen(f"http://127.0.0.1:{port}/review.html").read().decode("utf-8")
                self.assertIn("每日交易复盘", html_resp)
                self.assertIn("review-date-list", html_resp)

                api_data = json.loads(
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/reviews?limit=30").read().decode("utf-8")
                )
                self.assertEqual(api_data["stats"]["count"], 1)
                self.assertEqual(api_data["stats"]["latest_score"], 50)
                self.assertEqual(api_data["stats"]["latest_grade"], "D")
                self.assertEqual(len(api_data["score_trend"]), 1)
                self.assertEqual(api_data["reviews"][0]["review_date"], "2026-12-06")

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/reviews?limit=999")
                self.assertEqual(ctx.exception.code, 400)
            finally:
                server.shutdown()
                server.server_close()

    def test_v4_html_shells_and_js_runtime_in_node(self) -> None:
        index_html = (ROOT_DIR / "web" / "index.html").read_text(encoding="utf-8")
        account_html = (ROOT_DIR / "web" / "account.html").read_text(encoding="utf-8")
        playbook_html = (ROOT_DIR / "web" / "playbook.html").read_text(encoding="utf-8")
        review_html = (ROOT_DIR / "web" / "review.html").read_text(encoding="utf-8")
        for page_name, html_text in (
            ("index.html", index_html),
            ("account.html", account_html),
            ("playbook.html", playbook_html),
            ("review.html", review_html),
        ):
            self.assertIn('href="review.html"', html_text, f"{page_name} must include 每日复盘 navigation tab")
        self.assertIn("review-trend-chart", review_html)
        self.assertIn("review-detail-panel", review_html)

        self.assertIn("主流趋势双向风控系统", index_html)
        self.assertIn("watchlist-cockpit-grid", index_html)
        self.assertIn("watchlist-positions-summary", index_html)
        self.assertNotIn("candidates-table", index_html, "Redundant 50-coin table must be removed from 3-coin cockpit")
        self.assertNotIn("watchlist-summary-bar", index_html, "Redundant 5-button filter strip must be removed")
        self.assertNotIn("tv-drawer", index_html, "Redundant quick-reference drawer must be removed from cockpit header")
        self.assertIn("ATR 移动保本", account_html)
        self.assertIn("1h 破线止损", account_html)
        self.assertIn("history-attribution-strip", account_html)
        self.assertLess(
            account_html.index('id="active-positions-panel"'),
            account_html.index('id="chart-equity-curve"'),
            "Active positions panel must appear above historical analytics charts",
        )
        self.assertIn("3.0×ATR", playbook_html)
        self.assertIn("四种开单信号", playbook_html)
        self.assertIn("做多 ①", playbook_html)
        self.assertIn("做空 ①", playbook_html)
        self.assertIn("做多 ②", playbook_html)
        self.assertIn("做空 ②", playbook_html)
        self.assertIn("怎么风控", playbook_html)
        self.assertIn("EMA10", playbook_html)
        self.assertNotIn("ADX", playbook_html, "Obsolete ADX filter copy must be removed from playbook")

        node_script = r"""
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const assert = require('assert');

const webDir = process.argv[1];
const makeEl = () => ({
  value: '',
  textContent: '',
  innerHTML: '',
  title: '',
  className: '',
  hidden: false,
  open: false,
  href: '',
  style: {},
  attrs: {},
  classList: {
    _set: new Set(),
    add(...xs) { xs.forEach(x => this._set.add(x)); },
    remove(...xs) { xs.forEach(x => this._set.delete(x)); },
    toggle(x, force) { if (force === undefined) { this._set.has(x) ? this._set.delete(x) : this._set.add(x); } else if (force) { this._set.add(x); } else { this._set.delete(x); } },
    contains(x) { return this._set.has(x); },
  },
  querySelector() { return null; },
  querySelectorAll() { return []; },
  setAttribute(k, v) { this.attrs[k] = String(v); },
  getAttribute(k) { return this.attrs[k] || ''; },
  removeAttribute(k) { delete this.attrs[k]; },
  addEventListener() {},
  showModal() { this.open = true; },
  close() { this.open = false; },
  getContext() { return null; },
});

const elMap = new Map();
const getEl = (id) => {
  if (!elMap.has(id)) elMap.set(id, makeEl());
  return elMap.get(id);
};

const fetchedUrls = [];
const sandbox = {
  window: {},
  document: {
    getElementById: getEl,
    querySelectorAll: () => [],
    createDocumentFragment: () => ({ appendChild() {} }),
  },
  fetch: (url) => {
    fetchedUrls.push(String(url));
    return Promise.resolve({
      ok: true,
      status: 200,
      headers: { get: () => null },
      text: () => Promise.resolve('[]'),
    });
  },
  AbortController,
  DOMException,
  Promise,
  console,
  setTimeout,
  clearTimeout,
  Intl,
  Number,
  Math,
  Date,
  Map,
  Set,
  WeakMap,
  Object,
  Array,
  String,
  Boolean,
  JSON,
  encodeURIComponent,
};
sandbox.window = sandbox;
sandbox.global = sandbox;
vm.createContext(sandbox);

for (const f of ['common.js', 'kline-modal.js', 'signal-charts.js', 'candidates-render.js', 'account-tables.js', 'review.js']) {
  vm.runInContext(fs.readFileSync(path.join(webDir, f), 'utf8'), sandbox, { filename: f });
}
sandbox.SecondLegCommon.setTvLayoutId('ig0LuDL8');

// 1. Test candidates-render.js cockpit & filtering
const R = sandbox.SecondLegCandidatesRender;
const sample = [
  {
    symbol: 'BTCUSDT', price: 100000, high_24h: 101000, low_24h: 98000, price_chg_24h: 2.1,
    volume_24h_usd: 15e9, open_interest_usd: 8e9, funding_interval_hours: 8, funding_rate_pct: 0.01, funding_rate_4h_pct: 0.005,
    trend_15m: 'BULL', trend_1h: 'BULL', trend_4h: 'BULL', trend_1d: 'BULL',
    atr_1h_pct: 0.6, atr_activation_pct: 1.8, atr_lock_pct: 0.36, adx_1h: 28.4, er_1h: 0.55, smoothness_score: 76,
    regime: 'TREND_LONG', regime_duration_hours: 4, regime_entry_time: '12-05 18:00',
  },
  {
    symbol: 'ETHUSDT', price: 3200, high_24h: 3300, low_24h: 3150, price_chg_24h: -1.8,
    volume_24h_usd: 8e9, open_interest_usd: 4e9, funding_interval_hours: 8, funding_rate_pct: -0.01, funding_rate_4h_pct: -0.005,
    trend_15m: 'BEAR', trend_1h: 'BEAR', trend_4h: 'BEAR', trend_1d: 'NEUTRAL',
    atr_1h_pct: 0.8, atr_activation_pct: 2.4, atr_lock_pct: 0.48, adx_1h: 24.1, er_1h: 0.48, smoothness_score: 68,
    regime: 'TREND_SHORT', regime_duration_hours: 2, regime_entry_time: '12-05 20:00',
  },
  {
    symbol: 'ZECUSDT', price: 42.5, high_24h: 44.0, low_24h: 41.0, price_chg_24h: 0.3,
    volume_24h_usd: 1.8e8, open_interest_usd: 9e7, funding_interval_hours: 4, funding_rate_pct: 0.004, funding_rate_4h_pct: 0.004,
    trend_15m: 'NEUTRAL', trend_1h: 'NEUTRAL', trend_4h: 'NEUTRAL', trend_1d: 'NEUTRAL',
    atr_1h_pct: 1.6, atr_activation_pct: 4.8, atr_lock_pct: 0.96, adx_1h: 13.0, er_1h: 0.14, smoothness_score: 25,
    regime: 'RANGE', regime_duration_hours: 9, regime_entry_time: '12-05 13:00',
  },
];
sample.forEach(c => R.classifyCandidate(c));
assert.strictEqual(sample[0].is_trend_long, true);
assert.strictEqual(sample[1].is_trend_short, true);
assert.strictEqual(sample[2].is_range, true);

const cockpitEl = makeEl();
const positions = [
  {
    symbol: 'ETHUSDT', side: 'SHORT', risk_monitored: true,
    entry_price: 3200, mark_price: 3140, lowest_price: 3136, amount: 2, notional: 6280, leverage: 5,
    unrealized_pnl: 120, pnl_pct: 1.88, roe_pct: 9.4, liquidation_price: 3800,
    entry_atr_1h_pct: 0.8, trailing_activation_pct: 2.4, trailing_lock_pct: 0.48,
    trailing_stop_triggered: false, stop_loss_notified: false,
    trendline_id: 'L60', trendline_label: 'TL#L60',
    trendline: { id: 'L60', interval: '60', t1: 1795400000, p1: 3260, t2: 1795490000, p2: 3220 },
  },
];
const posMap = new Map([['ETHUSDT', positions]]);
const nowMs = 1795500000000;
const btcDrawings = {
  line_15m: { id: 'D15_ASC', interval: '15', slope: 'ASC', t1: 1795490000, p1: 97000, t2: 1795500000, p2: 98500, server_update_time: 1795500000 },
  lines_15m: [
    { id: 'D15_ASC', interval: '15', slope: 'ASC', t1: 1795490000, p1: 97000, t2: 1795500000, p2: 98500, server_update_time: 1795500000 },
    { id: 'D15_DESC', interval: '15', slope: 'DESC', t1: 1795490000, p1: 102000, t2: 1795500000, p2: 101000, server_update_time: 1795499000 },
  ],
  line_1h: { id: 'D60', interval: '60', slope: 'ASC', t1: 1795460000, p1: 98000, t2: 1795500000, p2: 99000, server_update_time: 1795499500 },
  lines_1h: [
    { id: 'D60', interval: '60', slope: 'ASC', t1: 1795460000, p1: 98000, t2: 1795500000, p2: 99000, server_update_time: 1795499500 },
  ],
  count_15m: 2,
  count_1h: 1,
};
const drawMap = new Map([['BTCUSDT', btcDrawings]]);
const resMap = new Map([
  ['BTCUSDT', { state: 'LONG', trend_4h: 'BULL', trend_1h: 'BULL', trend_15m: 'BULL', trend_5m: 'BULL', trend_1m: 'BULL', spread_1m: 0.08, spread_5m: 0.14 }],
]);
R.renderCockpitCards(cockpitEl, sample, posMap, drawMap, nowMs, resMap);
assert.ok(cockpitEl.innerHTML.includes('BTC'));
assert.ok(cockpitEl.innerHTML.includes('1m↑') && cockpitEl.innerHTML.includes('5m↑') && cockpitEl.innerHTML.includes('1d↑'), 'Expected live 1m/5m and reference 1d trend pills on BTC card');
assert.ok(cockpitEl.innerHTML.includes('5周期多共振'), 'Expected 5-TF resonance highlight badge on BTC card');
assert.ok(cockpitEl.innerHTML.includes('+1.8%→+0.4%'), 'Expected ATR breakeven preview retained on cockpit card');
assert.ok(!cockpitEl.innerHTML.includes('ADX') && !cockpitEl.innerHTML.includes('资费') && !cockpitEl.innerHTML.includes('cockpit-pos-bar') && !cockpitEl.innerHTML.includes('流畅多头'), 'Noise metrics and legacy regime labels must not clutter slimmed cockpit cards');
assert.ok(cockpitEl.innerHTML.includes('TV 1h'));
assert.ok(cockpitEl.innerHTML.includes('15m 下降线'), 'Expected 15m descending TV drawing chip on BTC card');
assert.ok(cockpitEl.innerHTML.includes('15m 上升线'), 'Expected 15m ascending TV drawing chip on BTC card simultaneously');
assert.ok(cockpitEl.innerHTML.includes('1h 上升线'), 'Expected 1h TV drawing chip on BTC card');
assert.ok(cockpitEl.innerHTML.includes('15m 未画线'), 'Expected unsynced placeholder on ETH/ZEC cards');
assert.ok(cockpitEl.innerHTML.includes('1h风控图'), 'Expected embedded position strip with 1h风控图 in ETH cockpit card');
assert.ok(cockpitEl.innerHTML.includes('@ $3200.00') && cockpitEl.innerHTML.includes('峰值'), 'Expected entry price & peak gain label in cockpit position strip');
assert.ok(cockpitEl.innerHTML.includes('1h巡检'), 'Expected 1h defense badge in cockpit position strip');
assert.ok(cockpitEl.innerHTML.includes('btn-toggle-1m-tp-watch') && cockpitEl.innerHTML.includes('1m止盈'), 'Expected 1m take-profit toggle pill on cockpit position strip');

const watchActiveEl = makeEl();
R.renderCockpitCards(watchActiveEl, sample, posMap, drawMap, nowMs, resMap, {
  'ETHUSDT:SHORT': { symbol: 'ETHUSDT', side: 'SHORT', enabled: true, triggered_at: null },
});
assert.ok(watchActiveEl.innerHTML.includes('1m止盈中') && watchActiveEl.innerHTML.includes('aria-pressed="true"'), 'Expected active 1m止盈中 toggle state when watchMap enabled');

// Verify cockpit summary badge & live price flash + live multi-trendline distance update
const summaryEl = makeEl();
R.renderWatchlistPositionSummary(summaryEl, positions);
assert.ok(summaryEl.innerHTML.includes('1 持仓') && summaryEl.innerHTML.includes('ETH'));
R.renderWatchlistPositionSummary(summaryEl, []);
assert.ok(summaryEl.innerHTML.includes('当前空仓'));

const flashPriceEl = makeEl();
const dist15DescEl = makeEl();
const dist15AscEl = makeEl();
const fakeCard = {
  querySelector: (sel) => {
    if (sel === '.cockpit-price') return flashPriceEl;
    if (sel === '.cockpit-tl-dist[data-tl-interval="15m"][data-tl-id="D15_DESC"]') return dist15DescEl;
    if (sel === '.cockpit-tl-dist[data-tl-interval="15m"][data-tl-id="D15_ASC"]') return dist15AscEl;
    return null;
  },
};
const fakeContainer = { querySelector: () => fakeCard };
R.syncCockpitCardPrice(fakeContainer, sample[0], {
  animatePrice: true, prevPrice: 99000, prefersReducedMotion: false, drawings: btcDrawings, nowMs,
});
assert.strictEqual(flashPriceEl.classList.contains('price-flash-up'), true, 'Expected price-flash-up on cockpit card price increase');
assert.strictEqual(dist15DescEl.textContent, '距 +1.0%', 'Expected live 15m descending trendline distance update');
assert.strictEqual(dist15AscEl.textContent, '距 -1.5%', 'Expected live 15m ascending trendline distance update');
const crossedCardHtml = makeEl();
const zecCrossed = new Map([['ZECUSDT', { line_15m: { id: 'Z15', interval: '15', slope: 'DESC', t1: 1795490000, p1: 42, t2: 1795500000, p2: 40 }, line_1h: null }]]);
R.renderCockpitCards(crossedCardHtml, [sample[2]], null, zecCrossed, nowMs);
assert.ok(crossedCardHtml.innerHTML.includes('已穿 +5.9%'), 'Expected 已穿 label when price broke above descending line');

// 2. Test kline-modal.js flat trendline overlay (position & multi-line candidate), ATR target price, v4.0 HUD, and single-fetch initialInterval
const KM = sandbox.SecondLegKlineModal;
const tl1h = KM.extractTrendlineOverlay({ type: 'position', position: positions[0] }, '1h');
assert.ok(tl1h && tl1h.is1h === true && tl1h.intervalLabel === '1h防守线' && tl1h.p1 === 3260 && tl1h.p2 === 3220, 'Expected flat 1h trendline to parse');
const candTls15 = KM.extractTrendlineOverlays({ type: 'candidate', candidate: sample[0], drawings: btcDrawings }, '15m');
assert.strictEqual(candTls15.length, 2, 'Expected both 15m ascending and descending lines for candidate overlay');
assert.ok(candTls15.some(t => t.intervalLabel === '15m上升线') && candTls15.some(t => t.intervalLabel === '15m下降线'), 'Expected distinct 15m slope labels');
const candTl1h = KM.extractTrendlineOverlay({ type: 'candidate', candidate: sample[0], drawings: btcDrawings }, '1h');
assert.ok(candTl1h && candTl1h.is1h === true && candTl1h.intervalLabel === '1h上升线', 'Expected candidate 1h line to parse');
const tl15m = KM.extractTrendlineOverlay({
  type: 'position',
  position: { trendline: { id: 'L15', interval: '15', t1: 1795400000, p1: 100, t2: 1795403600, p2: 102 } },
}, '15m');
assert.ok(tl15m && tl15m.is1h === false && tl15m.intervalLabel === '15m兜底线', 'Expected flat 15m trendline to parse');
assert.strictEqual(Number(KM.computePositionActivationPrice(positions[0]).toFixed(2)), 3123.2, 'Expected SHORT ATR activation price');

fetchedUrls.length = 0;
KM.open('BTCUSDT', 'BINANCE:BTCUSDT.P', null, { type: 'candidate', candidate: sample[0], drawings: btcDrawings }, { interval: '1h' });
assert.strictEqual(KM.getCurrentInterval(), '1h');
assert.strictEqual(fetchedUrls.length, 1, 'Expected single fetch when opening modal with initialInterval=1h');
assert.ok(fetchedUrls[0].includes('interval=1h'), 'Expected direct 1h klines fetch');
const candHud = getEl('modal-hud-context').innerHTML;
assert.ok(candHud.includes('流畅多头') && candHud.includes('1h ATR 0.60%') && candHud.includes('ADX 28.4') && candHud.includes('TV 15m线×2 / 1h线'), 'Expected v4.0 candidate HUD with multi-line TV drawings badge');
assert.ok(!candHud.includes('市值') && !candHud.includes('换手'), 'Must not show v3.5 micro-cap HUD fields');

KM.open('ETHUSDT', 'BINANCE:ETHUSDT.P', null, { type: 'position', position: positions[0] }, { interval: '1h' });
const posHud = getEl('modal-hud-context').innerHTML;
assert.ok(posHud.includes('SHORT') && posHud.includes('保本触发') && posHud.includes('1h ATR 0.80%'), 'Expected v4.0 position HUD with ATR trigger');

fetchedUrls.length = 0;
KM.open('BTCUSDT', 'BINANCE:BTCUSDT.P', null, { type: 'candidate', candidate: sample[0], drawings: btcDrawings }, { interval: '5m' });
assert.strictEqual(KM.getCurrentInterval(), '5m');
assert.ok(fetchedUrls[0].includes('interval=5m'), 'Expected direct 5m klines fetch when opening 5m modal');

// 2b. Test K-line modal signal-to-bar mapping & SignalCharts trend continuation analysis
const mockBars = [
  { time: 1796540400000 },
  { time: 1796541300000 },
  { time: 1796542200000 },
];
const mockSigs = [
  { symbol: 'BTCUSDT', direction: 'LONG', signal_type: 'FIVE_TF_RESONANCE', price: 90000, timestamp: 1796540500 },
  { symbol: 'BTCUSDT', direction: 'LONG', signal_type: 'BREAKOUT_15M', price: 91200, timestamp: 1796541500 },
  { symbol: 'BTCUSDT', direction: 'SHORT', signal_type: 'FIVE_TF_RESONANCE', price: 91000, timestamp: 1796542300 },
];
const mappedBars = KM.mapSignalsToVisibleBars(mockBars, mockSigs);
assert.strictEqual(mappedBars.get(0).length, 1);
assert.strictEqual(mappedBars.get(1)[0].signal_type, 'BREAKOUT_15M');
assert.strictEqual(mappedBars.get(2)[0].direction, 'SHORT');

const SC = sandbox.SecondLegSignalCharts;
const longTrend = SC.analyzeSignalTrend(mockSigs.slice(0, 2));
assert.strictEqual(longTrend.badgeText, '做多新高 ↑');
assert.strictEqual(longTrend.longCount, 2);
assert.ok(longTrend.longSeries[1].deltaPct > 1.3);

const shortTrend = SC.analyzeSignalTrend([
  { symbol: 'ZECUSDT', direction: 'SHORT', signal_type: 'FIVE_TF_RESONANCE', price: 850, timestamp: 1796540500 },
  { symbol: 'ZECUSDT', direction: 'SHORT', signal_type: 'FIVE_TF_RESONANCE', price: 820, timestamp: 1796542300 },
]);
assert.strictEqual(shortTrend.badgeText, '做空新低 ↓');
assert.strictEqual(shortTrend.shortCount, 2);

// Bounce sequence (1270 -> 1315 -> 1310) must NOT falsely claim 做空新低 ↓
const shortBounce = SC.analyzeSignalTrend([
  { symbol: 'ETHUSDT', direction: 'SHORT', signal_type: 'FIVE_TF_RESONANCE', price: 1270, timestamp: 1796540000 },
  { symbol: 'ETHUSDT', direction: 'SHORT', signal_type: 'FIVE_TF_RESONANCE', price: 1315, timestamp: 1796541000 },
  { symbol: 'ETHUSDT', direction: 'SHORT', signal_type: 'FIVE_TF_RESONANCE', price: 1310, timestamp: 1796542000 },
]);
assert.strictEqual(shortBounce.badgeText, '做空钝化');
assert.strictEqual(SC.formatCompactAxisPrice(55000), '$55,000');
assert.strictEqual(SC.formatRelativeAge(1796540000000, 1796540000000 + 12 * 3600 * 1000), '12h前');

const sigGridEl = makeEl();
SC.renderSignalSeriesGrid(
  sigGridEl,
  ['BTCUSDT', 'ZECUSDT'],
  new Map([['BTCUSDT', mockSigs.slice(0, 2)], ['ZECUSDT', []]]),
  { sideFilter: 'ALL', hours: 48, nowMs: 1796541500000 + 180000 }
);
assert.ok(sigGridEl.innerHTML.includes('做多新高 ↑') && sigGridEl.innerHTML.includes('3m前') && sigGridEl.innerHTML.includes('近 48h 暂无信号') && sigGridEl.innerHTML.includes('btn-signal-open-kline'), 'Expected signal series cards, age tag, clickable title & empty state');

// 2c. Verify signal-charts prevents Chart.js right-border clipping and does not paint opaque badges over datasets
const createdCharts = [];
sandbox.Chart = function MockChart(_ctx, config) {
  createdCharts.push(config);
  this.destroy = () => {};
};
const canvasMock = makeEl();
canvasMock.getContext = () => ({});
const sigGridWithCanvas = makeEl();
sigGridWithCanvas.querySelector = () => canvasMock;
const refNowMs = 1796541500000 + 120000;
SC.renderSignalSeriesGrid(
  sigGridWithCanvas,
  ['BTCUSDT'],
  new Map([['BTCUSDT', mockSigs]]),
  { sideFilter: 'ALL', hours: 48, pricesBySym: new Map([['BTCUSDT', 91250]]), nowMs: refNowMs }
);
assert.strictEqual(createdCharts.length, 1, 'Expected Chart instance created for BTCUSDT');
const cfg = createdCharts[0];
assert.ok(cfg.data.datasets.every((ds) => ds.clip === false), 'Signal datasets must disable chartArea clipping so latest signals are never sliced in half');
assert.ok(cfg.options.scales.x.max > refNowMs, 'X-axis max must include right breathing padding beyond nowMs');
const builtAxis = { ticks: [] };
cfg.options.scales.x.afterBuildTicks(builtAxis);
assert.strictEqual(builtAxis.ticks.length, 3);
assert.strictEqual(builtAxis.ticks[2].value, refNowMs, 'Rightmost X tick must anchor at nowMs ("现在")');
const livePlugin = cfg.plugins.find((p) => p && p.id === 'livePriceLine');
assert.ok(livePlugin && typeof livePlugin.beforeDatasetsDraw === 'function' && typeof livePlugin.afterDraw === 'function' && !livePlugin.afterDatasetsDraw, 'Live price line must draw behind datasets and place price badge on right Y-axis outside chartArea');
sandbox.Chart = undefined;

// 3. Test account-tables.js bidirectional SHORT monitoring, missing-ATR transparency, 1h chart chip & clickable attribution
const T = sandbox.SecondLegAccountTables;
const positionsWithMissingAtr = [
  positions[0],
  {
    symbol: 'ZECUSDT', side: 'LONG', risk_monitored: true,
    entry_price: 42.0, mark_price: 42.5, highest_price: 42.6, amount: 10, notional: 425, leverage: 3,
    unrealized_pnl: 5, pnl_pct: 1.19, roe_pct: 3.57, liquidation_price: 30,
    trailing_activation_pct: null, trailing_lock_pct: null,
    trailing_stop_triggered: false, stop_loss_notified: false,
  },
];
T.renderActivePositions(positionsWithMissingAtr, getEl);
assert.strictEqual(getEl('short-position-warning').classList.contains('hidden'), true);
const posHtml = getEl('active-positions-tbody').innerHTML;
assert.ok(posHtml.includes('+2.0% / +2.4%'), 'Expected dynamic SHORT ATR progress bar (+2.0% / +2.4%), got: ' + posHtml);
assert.ok(posHtml.includes('1h 巡检中'), 'Expected 1h monitoring badge');
assert.ok(posHtml.includes('data-interval="1h"') && posHtml.includes('>1h图<'), 'Expected 1h图 chip on active positions');
assert.ok(posHtml.includes('btn-toggle-1m-tp-watch') && posHtml.includes('1m止盈'), 'Expected 1m take-profit toggle button on active positions row');
T.renderActivePositions(positionsWithMissingAtr, getEl, { 'ETHUSDT:SHORT': { symbol: 'ETHUSDT', side: 'SHORT', enabled: true } });
assert.ok(getEl('active-positions-tbody').innerHTML.includes('1m止盈中'), 'Expected active 1m止盈中 label on account positions row when watchMap enabled');
assert.ok(posHtml.includes('ATR 待同步'), 'Expected explicit ATR 待同步 badge when ATR params missing');
assert.ok(!posHtml.includes('+3.0%'), 'Must NOT fabricate 3.0% fallback when ATR params are null');

T.updateKpis({
  total_equity: 1104.0,
  initial_capital: 477.91,
  net_external_transfers: 1313.0,
  total_return_pct: -38.36,
  available_margin: 845.65,
  position_margin: 0,
  net_realized_pnl: -1389.56,
  total_fee: 101.35,
  total_funding_fee: 671.57,
  total_unrealized_pnl: 0,
  open_trades: 0,
  win_rate_pct: 27.4,
  win_count: 14,
  loss_count: 37,
  breakeven_count: 0,
  closed_trades: 51,
  profit_factor: 0.62,
  avg_win: 162.18,
  avg_loss: 98.92,
  max_drawdown_pct: 93.22,
  max_drawdown_usd: 1168.16,
  sharpe_ratio: -2.19,
  sortino_ratio: -3.41,
  max_consecutive_wins: 4,
  max_consecutive_losses: 10,
  avg_hold_duration_str: '5h',
}, getEl);
assert.strictEqual(getEl('kpi-initial-capital').textContent, '净投入: $1,791', 'Expected net invested label when transfers exist');

const accountData = {
  trade_history: [
    { symbol: 'ACEUSDT', side: 'LONG', net_pnl: 10, pnl_pct: 1, outcome: 'WIN', closed_ts: 700, closed_at: '2026-12-01 12:00' },
    { symbol: 'ACEUSDT', side: 'LONG', net_pnl: -20, pnl_pct: -2, outcome: 'LOSS', closed_ts: 600, closed_at: '2026-12-01 11:00' },
    { symbol: 'AKEUSDT', side: 'LONG', net_pnl: -30, pnl_pct: -3, outcome: 'LOSS', closed_ts: 500, closed_at: '2026-12-01 10:00' },
    { symbol: 'AKEUSDT', side: 'LONG', net_pnl: -40, pnl_pct: -4, outcome: 'LOSS', closed_ts: 400, closed_at: '2026-12-01 09:00' },
    { symbol: 'INITUSDT', side: 'LONG', net_pnl: 50, pnl_pct: 5, outcome: 'WIN', closed_ts: 350, closed_at: '2026-12-01 08:00' },
    { symbol: 'IDOLUSDT', side: 'LONG', net_pnl: -60, pnl_pct: -6, outcome: 'LOSS', closed_ts: 300, closed_at: '2026-12-01 07:00' },
    { symbol: 'MMTUSDT', side: 'LONG', net_pnl: -70, pnl_pct: -7, outcome: 'LOSS', closed_ts: 250, closed_at: '2026-12-01 06:00' },
    { symbol: 'BTCUSDT', side: 'LONG', net_pnl: 250, pnl_pct: 2.5, outcome: 'WIN', closed_ts: 200, closed_at: '2026-12-05 12:00' },
    { symbol: 'ZECUSDT', side: 'SHORT', net_pnl: 180, pnl_pct: 1.9, outcome: 'WIN', closed_ts: 100, closed_at: '2026-12-05 10:00' },
  ],
};
T.renderHistoryTable(accountData, { column: 'closed_ts', asc: false }, 1, { getEl });
const attrHtml = getEl('history-attribution-strip').innerHTML;
assert.ok(attrHtml.includes('class="attr-filter-chip"') && attrHtml.includes('data-filter-type="side"') && attrHtml.includes('data-filter-type="symbol"'), 'Expected clickable attribution filter chips');
assert.ok(attrHtml.includes('LONG') && attrHtml.includes('SHORT'));
assert.ok(attrHtml.includes('BTC') && attrHtml.includes('ZEC'), 'Core watchlist symbols BTC & ZEC must be prioritized before old altcoins');
assert.ok(attrHtml.indexOf('ZEC') < attrHtml.indexOf('ACE'), 'ZEC must appear before ACE in attribution chips');

// Test core-coin filter toggle scopes both rows AND attribution strip
getEl('btn-history-watchlist-only').setAttribute('aria-pressed', 'true');
T.renderHistoryTable(accountData, { column: 'closed_ts', asc: false }, 1, { getEl });
assert.strictEqual(T.getLastHistoryPageRows().length, 2, 'Core-coin filter should isolate BTC & ZEC trades');
const coreAttrHtml = getEl('history-attribution-strip').innerHTML;
assert.ok(coreAttrHtml.includes('核心币归因') && coreAttrHtml.includes('BTC') && coreAttrHtml.includes('ZEC'), 'Core attribution strip should show core coins');
assert.ok(!coreAttrHtml.includes('ACE'), 'Core attribution strip must exclude non-watchlist altcoins when toggle is on');
getEl('btn-history-watchlist-only').setAttribute('aria-pressed', 'false');

// 4. Test review.js daily review dashboard rendering, grade badges, low-score filtering & clickable symbol links
const RV = sandbox.SecondLegReview;
RV.applyPayload({
  updated_at: '2026-12-08T01:05:00+08:00',
  stats: { count: 2, avg_score: 68.5, latest_score: 85, latest_grade: 'A', latest_date: '2026-12-07' },
  score_trend: [
    { review_date: '2026-12-06', total_score: 52, grade: 'D', net_pnl: -640.11 },
    { review_date: '2026-12-07', total_score: 85, grade: 'A', net_pnl: 145.5 },
  ],
  reviews: [
    {
      review_date: '2026-12-07',
      total_score: 85,
      grade: 'A',
      updated_at: '2026-12-08T01:05:00+08:00',
      scores: {
        entry_signal: { label: '入场信号匹配度', score: 26, max: 30, note: '严格等待 15m 实体破位' },
        risk_discipline: { label: '风控与止损执行', score: 25, max: 30, note: '破 1h 防守线果断离场' },
        atr_management: { label: '持仓与 ATR 保本', score: 17, max: 20, note: '按保本线稳步锁定利润' },
        position_sizing: { label: '仓位与交易频次', score: 17, max: 20, note: '频率明显下降' },
      },
      metrics: { net_pnl: 145.5, realized_pnl: 158.0, fee: 12.5, trades_count: 3, wins: 2, losses: 1, win_rate_pct: 66.7, signals_total: 12, signals_breakout_15m: 2, signals_five_tf: 10 },
      summary: '今日严守 15m 破位纪律，整体收益与净值稳定回升。',
      highlights: ['开仓前先画好 1h 防守线'],
      mistakes: ['午盘一笔小试探略早'],
      trade_notes: [
        { order_no: 'ORD-062', symbol: 'BTCUSDT', side: 'LONG', entry_time: '2026-12-07 23:00:00', closed_at: '2026-12-07 23:55:00', entry_price: 46500, exit_price: 47000, net_pnl: 145.5, pnl_pct: 1.07, tag: '15m突破', verdict: 'GOOD', comment: '突破后顺利吃肉' },
      ],
      action_items: ['继续保持只跟高信噪比信号'],
    },
    {
      review_date: '2026-12-06',
      total_score: 52,
      grade: 'D',
      updated_at: '2026-12-07T10:00:00+08:00',
      scores: {
        entry_signal: { label: '入场信号匹配度', score: 16, max: 30, note: '追空过多' },
        risk_discipline: { label: '风控与止损执行', score: 14, max: 30, note: '止损后反复重入' },
        atr_management: { label: '持仓与 ATR 保本', score: 12, max: 20, note: '利润回吐' },
        position_sizing: { label: '仓位与交易频次', score: 10, max: 20, note: '单日11笔过度交易' },
      },
      metrics: { net_pnl: -640.11, realized_pnl: -580.49, fee: 60.49, trades_count: 11, wins: 1, losses: 10, win_rate_pct: 9.1 },
      summary: '大方向正确但过度频繁追空磨损净值。',
      highlights: ['隔夜 ZEC 空单盈利'],
      mistakes: ['连损期间情绪化补单'],
      trade_notes: [],
      action_items: ['连损两单强制冷静'],
    },
  ],
});
assert.strictEqual(getEl('kpi-review-count').textContent, '2 天');
assert.strictEqual(getEl('kpi-avg-score').textContent, '68.5');
assert.ok(getEl('kpi-pass-summary').innerHTML.includes('达标 1') && getEl('kpi-pass-summary').innerHTML.includes('低分 1'));
assert.ok(getEl('review-date-list').innerHTML.includes('2026-12-07') && getEl('review-date-list').innerHTML.includes('2026-12-06'));
assert.ok(getEl('review-detail-panel').innerHTML.includes('ORD-062') && getEl('review-detail-panel').innerHTML.includes('btn-review-kline') && getEl('review-detail-panel').innerHTML.includes('明日纪律执行清单') && getEl('review-detail-panel').innerHTML.includes('85'));
RV.setLowScoreFilter(true);
assert.ok(getEl('review-date-list').innerHTML.includes('2026-12-06') && !getEl('review-date-list').innerHTML.includes('2026-12-07'), 'Low-score filter must keep only <70 review days');
console.log('NODE_VM_OK');
"""
        proc = subprocess.run(
            ["node", "-e", node_script, str(ROOT_DIR / "web")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"Node VM check failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
        self.assertIn("NODE_VM_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
