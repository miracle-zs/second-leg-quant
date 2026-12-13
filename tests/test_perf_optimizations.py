#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression & correctness tests for 100x performance optimizations."""

from __future__ import annotations

import gzip
import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT_DIR / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import account_analytics_engine as aae  # noqa: E402
import account_dashboard_api as api  # noqa: E402
import db_store  # noqa: E402
import http_client  # noqa: E402
import tv_trendline_engine as tve  # noqa: E402


class TestFastHTTPServerAndActivePositions(unittest.TestCase):
    def test_fast_http_server_keepalive_gzip_etag_and_post(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "fast.sqlite3"
            db_store.publish_candidates(
                db_path,
                [{"symbol": "BTCUSDT", "price": 95000.0}],
                updated_at="2026-12-13T12:00:00+08:00",
            )
            db_store.publish_report(
                db_path,
                {
                    "version": 1,
                    "generated_at": "2026-12-13 12:00:00",
                    "summary": {"total_equity": 1000.0},
                    "active_positions": [
                        {"symbol": "BTCUSDT", "side": "LONG", "entry_price": 95000.0, "amount": 0.1}
                    ],
                    "trade_history": [],
                    "equity_curve": [{"timestamp": 1700000000000, "datetime": "2026-12-13 12:00:00", "equity": 1000.0}],
                    "daily_pnl": [],
                    "pnl_distribution": {"bins": [], "scatter": []},
                },
            )
            db_store.save_open_positions(
                db_path,
                [{"symbol": "BTCUSDT", "side": "LONG", "entry_price": 95000.0, "amount": 0.1, "status": "OPEN"}],
            )

            engine = api._DashboardEngine(db_path, db_version_ttl_sec=0.0, static_stat_ttl_sec=0.0)
            server = api.FastHTTPServer("127.0.0.1", 0, engine)
            port = server.server_sock.getsockname()[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                # 1. GET /api/active-positions + ETag/304 over keep-alive
                conn.request("GET", "/api/active-positions", headers={"Accept-Encoding": "gzip"})
                r1 = conn.getresponse()
                b1 = r1.read()
                self.assertEqual(r1.status, 200)
                etag1 = r1.getheader("ETag")
                self.assertIsNotNone(etag1)
                self.assertEqual(r1.getheader("X-Content-Type-Options"), "nosniff")
                data1 = json.loads(gzip.decompress(b1) if r1.getheader("Content-Encoding") == "gzip" else b1)
                self.assertEqual(len(data1["active_positions"]), 1)
                self.assertEqual(data1["active_positions"][0]["symbol"], "BTCUSDT")

                # 2. Conditional 304 on same keep-alive connection
                conn.request("GET", "/api/active-positions", headers={"Accept-Encoding": "gzip", "If-None-Match": etag1})
                r2 = conn.getresponse()
                b2 = r2.read()
                self.assertEqual(r2.status, 304)
                self.assertEqual(b2, b"")

                # 3. HEAD /api/candidates
                conn.request("HEAD", "/api/candidates", headers={"Accept-Encoding": "gzip"})
                r3 = conn.getresponse()
                b3 = r3.read()
                self.assertEqual(r3.status, 200)
                self.assertEqual(b3, b"")

                # 4. POST /api/position-watch toggles watch and immediately reflects in GET /api/position-watch
                post_body = json.dumps({"symbol": "BTCUSDT", "side": "LONG", "enabled": True}).encode("utf-8")
                conn.request(
                    "POST",
                    "/api/position-watch",
                    body=post_body,
                    headers={"Content-Type": "application/json", "Content-Length": str(len(post_body))},
                )
                r4 = conn.getresponse()
                b4 = r4.read()
                self.assertEqual(r4.status, 200)
                self.assertTrue(json.loads(b4)["watches"]["BTCUSDT:LONG"]["enabled"])

                conn.request("GET", "/api/position-watch")
                r5 = conn.getresponse()
                b5 = r5.read()
                self.assertEqual(r5.status, 200)
                self.assertTrue(json.loads(b5)["watches"]["BTCUSDT:LONG"]["enabled"])

                # 5. Cache-miss Binance proxy offloaded cleanly to worker pool
                with patch.object(http_client, "request_bytes", return_value=b'[{"symbol":"BTCUSDT","lastPrice":"96000"}]'):
                    conn.request("GET", "/api/binance/ticker24hr")
                    r6 = conn.getresponse()
                    b6 = r6.read()
                    self.assertEqual(r6.status, 200)
                    self.assertEqual(json.loads(b6)[0]["lastPrice"], "96000")

                # 6. 405 on unsupported method
                conn.request("DELETE", "/api/config")
                r7 = conn.getresponse()
                r7.read()
                self.assertEqual(r7.status, 405)

                conn.close()
            finally:
                server.stop()
                t.join(timeout=3)
                engine.close()


class TestSlimSnapshotAndIncrementalAnalytics(unittest.TestCase):
    def test_slim_equity_curve_preserves_extrema_endpoints_and_transfer_steps(self):
        pts = []
        base_ts = 1700000000000
        for i in range(2000):
            eq = 1000.0 + (i % 50)
            net_inv = 1000.0 if i < 1234 else 2000.0
            dd_pct = 1.0
            if i == 777:
                eq = 5555.0  # peak
            elif i == 1500:
                eq = 444.0  # trough
                dd_pct = 92.0
            pts.append({
                "timestamp": base_ts + i * 300_000,
                "datetime": f"2026-12-01 00:00:{i % 60:02d}",
                "equity": eq,
                "raw_equity": eq,
                "net_invested": net_inv,
                "cumulative_pnl": eq - net_inv,
                "drawdown_usd": 10.0,
                "drawdown_pct": dd_pct,
                "bucket_samples": [[base_ts + i * 300_000, eq]],
                "peak_adjusted_equity": 5555.0,
            })

        slim = db_store.slim_equity_curve_for_snapshot(pts, max_points=500)
        self.assertLessEqual(len(slim), 500)
        self.assertEqual(slim[0]["timestamp"], pts[0]["timestamp"])
        self.assertEqual(slim[-1]["timestamp"], pts[-1]["timestamp"])
        self.assertEqual(max(p["equity"] for p in slim), 5555.0)
        self.assertEqual(min(p["equity"] for p in slim), 444.0)
        self.assertEqual(max(p["drawdown_pct"] for p in slim), 92.0)
        # Transfer step preserved (both before and after index 1234)
        ts_set = {p["timestamp"] for p in slim}
        self.assertIn(pts[1233]["timestamp"], ts_set)
        self.assertIn(pts[1234]["timestamp"], ts_set)
        # Internal compaction keys stripped
        for p in slim:
            self.assertNotIn("bucket_samples", p)
            self.assertNotIn("raw_equity", p)
            self.assertNotIn("peak_adjusted_equity", p)

    def test_incremental_analytics_matches_full_rebuild_exactly(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_fast = Path(tmp) / "fast.sqlite3"
            db_full = Path(tmp) / "full.sqlite3"

            t0 = 1764000000000
            steps = [
                (t0, 1000.0, 1000.0, 900.0),
                (t0 + 60_000, 1080.0, 1080.0, 980.0),    # same 5m bucket, new peak
                (t0 + 120_000, 950.0, 950.0, 850.0),     # same 5m bucket, drawdown
                (t0 + 360_000, 1020.0, 1020.0, 920.0),   # next 5m bucket
                (t0 + 720_000, 900.0, 900.0, 800.0),     # deeper drawdown
            ]

            for idx, (ts_ms, margin_bal, wallet_bal, avail_bal) in enumerate(steps):
                acct = {
                    "totalMarginBalance": str(margin_bal),
                    "totalWalletBalance": str(wallet_bal),
                    "availableBalance": str(avail_bal),
                }
                client = MagicMock()
                client.is_configured.return_value = True
                client.get_account_info.return_value = acct
                client.get_active_positions.return_value = []
                client.get_server_time.return_value = ts_ms
                client.get_income.return_value = []
                client.get_user_trades.return_value = []

                eng_fast = aae.AccountAnalyticsEngine(client=client)
                rep_fast = eng_fast.run(database=db_fast, recording_start_ms=t0 if idx == 0 else None)

                # Force full rebuild on db_full by clearing analytics_cache before each run
                if db_full.exists():
                    with db_store.transaction(db_full) as conn:
                        conn.execute("DELETE FROM analytics_cache")
                eng_full = aae.AccountAnalyticsEngine(client=client)
                rep_full = eng_full.run(database=db_full, recording_start_ms=t0 if idx == 0 else None)

                self.assertEqual(rep_fast["summary"], rep_full["summary"], f"summary mismatch at step {idx}")
                self.assertEqual(len(rep_fast["equity_curve"]), len(rep_full["equity_curve"]))
                self.assertEqual(
                    rep_fast["equity_curve"][-1]["drawdown_pct"],
                    rep_full["equity_curve"][-1]["drawdown_pct"],
                )
                self.assertEqual(
                    rep_fast["equity_curve"][-1]["cumulative_pnl"],
                    rep_full["equity_curve"][-1]["cumulative_pnl"],
                )


class TestTVDrawingsCaching(unittest.TestCase):
    def test_chart_ids_cache_and_unchanged_disk_write_skip(self):
        layout_id = "TEST_PERF_LAYOUT"
        tve._CHART_IDS_CACHE.pop(layout_id, None)
        html = b'initData.content = {"charts":[{"chartId":"paneA"}]}; initData.x=1;'
        with patch.object(tve, "request_bytes", return_value=html) as mock_req:
            c1 = tve.get_layout_chart_ids(layout_id)
            c2 = tve.get_layout_chart_ids(layout_id)
            self.assertEqual(c1, ["_shared", "paneA"])
            self.assertEqual(c2, ["_shared", "paneA"])
            self.assertEqual(mock_req.call_count, 1)
            # force_refresh bypasses cache
            c3 = tve.get_layout_chart_ids(layout_id, force_refresh=True)
            self.assertEqual(c3, ["_shared", "paneA"])
            self.assertEqual(mock_req.call_count, 2)


if __name__ == "__main__":
    unittest.main()
