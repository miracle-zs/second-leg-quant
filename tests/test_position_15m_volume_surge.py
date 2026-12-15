#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for position-only 15m closed-candle volume surge notifications."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import alert_risk_checks as arc  # noqa: E402
import binance_client as bc  # noqa: E402
import config  # noqa: E402
import trade_alert_daemon as tad  # noqa: E402


def _make_closed_15m_bars(
    symbol: str,
    quote_volumes: list[float],
    *,
    last_open: float = 100.0,
    last_high: float = 101.0,
    last_low: float = 95.0,
    last_close: float = 98.0,
    current_bucket: int = 1_800_000_900,
) -> list[dict]:
    """Build strictly consecutive closed 15m bars ending at `current_bucket - 900`."""
    bars: list[dict] = []
    n = len(quote_volumes)
    for idx, qv in enumerate(quote_volumes):
        offset_bars = n - idx
        open_t = current_bucket - offset_bars * 900
        close_t = open_t + 899
        is_last = idx == n - 1
        o = last_open if is_last else 100.0
        h = last_high if is_last else 100.5
        l = last_low if is_last else 99.5
        c = last_close if is_last else 100.0
        bars.append(
            {
                "symbol": symbol,
                "interval": "15m",
                "open_time_ms": open_t * 1000,
                "close_time_ms": close_t * 1000 + 999,
                "open_time": open_t,
                "close_time": close_t,
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": qv / max(c, 1.0),
                "quote_volume": qv,
                "candle_time": config.get_beijing_time_str(open_t)[:16],
                "is_closed": True,
            }
        )
    return bars


class TestPosition15mVolumeSurge(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "test.sqlite3"
        self.pos_store = tad.PositionStore(self.db_path)
        self.notifier = MagicMock()
        self.notifier.send_alert.return_value = True

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_no_positions_skips_fetching_and_alerts(self) -> None:
        fetcher = MagicMock()
        res = arc.check_position_15m_volume_surge(
            self.notifier,
            self.pos_store,
            candle_fetcher=fetcher,
        )
        self.assertEqual(res, [])
        fetcher.assert_not_called()
        self.notifier.send_alert.assert_not_called()

    def test_threshold_boundary_2_99x_vs_3_00x(self) -> None:
        bucket = 1_800_000_900
        self.pos_store.add_position("BTCUSDT", 100.0, side="SHORT")

        # Prev 4 avg = 10M; latest = 29.9M => 2.99x (below 3.0x)
        bars_below = _make_closed_15m_bars(
            "BTCUSDT",
            [10_000_000, 10_000_000, 10_000_000, 10_000_000, 29_900_000],
            last_open=100.0,
            last_high=100.5,
            last_low=96.0,
            last_close=98.0,
            current_bucket=bucket,
        )
        res_below = arc.check_position_15m_volume_surge(
            self.notifier,
            self.pos_store,
            vol_mult=3.0,
            lookback=4,
            current_bucket=bucket,
            candle_fetcher=lambda s, iv, lim: bars_below,
        )
        self.assertEqual(res_below, [])
        self.notifier.send_alert.assert_not_called()

        # Latest = 30.0M => 3.00x (triggers)
        bars_hit = _make_closed_15m_bars(
            "BTCUSDT",
            [10_000_000, 10_000_000, 10_000_000, 10_000_000, 30_000_000],
            last_open=100.0,
            last_high=100.0,
            last_low=95.0,
            last_close=98.0,
            current_bucket=bucket,
        )
        res_hit = arc.check_position_15m_volume_surge(
            self.notifier,
            self.pos_store,
            vol_mult=3.0,
            lookback=4,
            current_bucket=bucket,
            candle_fetcher=lambda s, iv, lim: bars_hit,
        )
        self.assertEqual(len(res_hit), 1)
        ev = res_hit[0]
        self.assertEqual(ev["symbol"], "BTCUSDT")
        self.assertEqual(ev["side"], "SHORT")
        self.assertEqual(ev["direction"], "DOWN")
        self.assertEqual(ev["vol_ratio"], 3.0)
        self.assertEqual(ev["pnl_pct"], 2.0)
        self.assertEqual(ev["wick_pct"], 60.0)  # (98 - 95) / (100 - 95)

        title, desp = self.notifier.send_alert.call_args[0]
        self.assertIn("BTC空", title)
        self.assertIn("15m下跌放量", title)
        self.assertIn("3.0x", title)
        self.assertIn("前4均", desp)
        self.assertIn("下影 `60%`", desp)

    def test_dedup_same_candle_and_retriggers_next_candle(self) -> None:
        bucket_1 = 1_800_000_900
        self.pos_store.add_position("ETHUSDT", 2000.0, side="LONG")
        bars_1 = _make_closed_15m_bars(
            "ETHUSDT",
            [5_000_000, 5_000_000, 5_000_000, 5_000_000, 20_000_000],
            last_open=2000.0,
            last_high=2060.0,
            last_low=1995.0,
            last_close=2040.0,
            current_bucket=bucket_1,
        )
        res1 = arc.check_position_15m_volume_surge(
            self.notifier,
            self.pos_store,
            current_bucket=bucket_1,
            candle_fetcher=lambda s, iv, lim: bars_1,
        )
        self.assertEqual(len(res1), 1)
        self.assertEqual(res1[0]["direction"], "UP")
        title, desp = self.notifier.send_alert.call_args[0]
        self.assertIn("ETH多", title)
        self.assertIn("15m上涨放量", title)
        self.assertIn("上影", desp)

        # Re-evaluating same 15m candle must not send duplicate notification
        res1_dup = arc.check_position_15m_volume_surge(
            self.notifier,
            self.pos_store,
            current_bucket=bucket_1,
            candle_fetcher=lambda s, iv, lim: bars_1,
        )
        self.assertEqual(res1_dup, [])
        self.assertEqual(self.notifier.send_alert.call_count, 1)

        # Next 15m candle also surging triggers again
        bucket_2 = bucket_1 + 900
        bars_2 = _make_closed_15m_bars(
            "ETHUSDT",
            [5_000_000, 5_000_000, 5_000_000, 5_000_000, 18_000_000],
            last_open=2040.0,
            last_high=2080.0,
            last_low=2030.0,
            last_close=2070.0,
            current_bucket=bucket_2,
        )
        res2 = arc.check_position_15m_volume_surge(
            self.notifier,
            self.pos_store,
            current_bucket=bucket_2,
            candle_fetcher=lambda s, iv, lim: bars_2,
        )
        self.assertEqual(len(res2), 1)
        self.assertEqual(self.notifier.send_alert.call_count, 2)

    def test_stale_candle_marks_had_error_for_retry(self) -> None:
        bucket = 1_800_000_900
        self.pos_store.add_position("ZECUSDT", 50.0, side="LONG")
        # Bars end one bucket too early (Binance hasn't published latest closed bar yet)
        stale_bars = _make_closed_15m_bars(
            "ZECUSDT",
            [1_000_000, 1_000_000, 1_000_000, 1_000_000, 5_000_000],
            current_bucket=bucket - 900,
        )
        status: dict = {}
        res = arc.check_position_15m_volume_surge(
            self.notifier,
            self.pos_store,
            current_bucket=bucket,
            candle_fetcher=lambda s, iv, lim: stale_bars,
            status=status,
        )
        self.assertEqual(res, [])
        self.assertTrue(status.get("had_error"))
        self.notifier.send_alert.assert_not_called()

    def test_reuses_tf_trend_cache_bars_without_extra_network_call(self) -> None:
        bucket = 1_800_000_900
        self.pos_store.add_position("BTCUSDT", 65000.0, side="SHORT")
        bars = _make_closed_15m_bars(
            "BTCUSDT",
            [10_000_000, 10_000_000, 10_000_000, 10_000_000, 35_000_000],
            last_open=64500.0,
            last_high=64600.0,
            last_low=63800.0,
            last_close=64000.0,
            current_bucket=bucket,
        )
        tf_cache = {("BTCUSDT", "15m"): {"bucket": bucket, "bars": bars}}
        with patch.object(arc, "get_closed_candles", side_effect=AssertionError("Should not call network")):
            res = arc.check_position_15m_volume_surge(
                self.notifier,
                self.pos_store,
                current_bucket=bucket,
                tf_trend_cache=tf_cache,
            )
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["vol_ratio"], 3.5)

    def test_parse_candle_row_includes_quote_volume(self) -> None:
        row = [1795200000000, "100.0", "105.0", "98.0", "102.0", "250.5", 1795200899999, "25551.0", 42]
        candle = bc._parse_candle_row("BTCUSDT", "15m", row)
        self.assertEqual(candle["volume"], 250.5)
        self.assertEqual(candle["quote_volume"], 25551.0)

    def test_config_defaults_and_env_override(self) -> None:
        env_file = Path(self._tmp.name) / ".env"
        env_file.write_text("", encoding="utf-8")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VOL_SURGE_15M_MULT", None)
            os.environ.pop("VOL_SURGE_15M_LOOKBACK", None)
            cfg = config.get_vol_surge_15m_config(env_path=env_file)
            self.assertEqual(cfg, {"mult": 3.0, "lookback": 4})

        env_file.write_text("VOL_SURGE_15M_MULT=3.5\nVOL_SURGE_15M_LOOKBACK=6\n", encoding="utf-8")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("VOL_SURGE_15M_MULT", None)
            os.environ.pop("VOL_SURGE_15M_LOOKBACK", None)
            cfg = config.get_vol_surge_15m_config(env_path=env_file)
            self.assertEqual(cfg, {"mult": 3.5, "lookback": 6})

        env_file.write_text("VOL_SURGE_15M_MULT=0\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            config.get_vol_surge_15m_config(env_path=env_file)


if __name__ == "__main__":
    unittest.main()
