import unittest
from datetime import date, timedelta
from threading import Event
from time import monotonic
from unittest.mock import Mock, patch

import requests

import test_top5_freshness


DAY = date(2026, 12, 2)
RUN_ID = "61ca6e69-ccf1-4d4e-9765-a300438a046f"


class UniverseReliabilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_top5_freshness.Top5FreshnessTests.setUpClass()
        cls.client = test_top5_freshness.Top5FreshnessTests.app_module.app.test_client()

    def test_two_hung_sources_have_one_bounded_deadline(self):
        import market_scan as market

        release = Event()
        tw, tp = Event(), Event()

        def delayed(entered):
            def fetch(*args, **kwargs):
                entered.set()
                release.wait(2)
                return []
            return fetch

        diagnostics = {}
        started = monotonic()
        try:
            with (patch.object(market, "fetch_twse_quotes", side_effect=delayed(tw)),
                  patch.object(market, "fetch_tpex_quotes", side_effect=delayed(tp))):
                self.assertEqual(market.get_market_universe(diagnostics, DAY, deadline=started + 0.2), [])
                self.assertTrue(tw.is_set() and tp.is_set())
                self.assertLess(monotonic() - started, 1)
        finally:
            release.set()
        self.assertEqual(diagnostics["universe"]["source_fetch_status"],
                         {"twse": "deadline_exceeded", "tpex": "deadline_exceeded"})

    def test_success_is_retained_after_other_source_retries_and_fails(self):
        import market_scan as market

        response = Mock()
        response.json.return_value = {"date": "20261202", "tables": [{
            "fields": ["證券代號", "證券名稱", "成交金額"], "data": [["2330", "測試", "200000000"]]
        }]}

        def fetch(url, **kwargs):
            if "tpex" in url:
                raise requests.ReadTimeout("upstream detail")
            return response

        diagnostics = {}
        with patch.object(market.requests, "get", side_effect=fetch):
            rows = market.get_market_universe(diagnostics, DAY)
        self.assertEqual([row["symbol"] for row in rows], ["2330"])
        info = diagnostics["universe"]
        self.assertFalse(info["complete_live"])
        self.assertEqual(info["source_trade_dates"], {"twse": str(DAY), "tpex": None})
        self.assertEqual([a["reason"] for a in info["source_attempts"]["tpex"]],
                         ["ReadTimeout", "ReadTimeout"])
        self.assertNotIn("upstream detail", str(info))

    def test_cache_age_and_no_historical_turnover_in_backup(self):
        import market_scan as market

        cache = {"complete": True, "sources": {"twse": "2026-11-30", "tpex": "2026-11-30"},
                 "candidates": [{"symbol": "5274", "name": "測試", "market": "TPEx",
                                 "turnover": 999, "volume": 999, "close": 99}]}
        for age in (0, 7, 8, -1):
            with self.subTest(age=age):
                cache["trade_date"] = str(DAY - timedelta(days=age))
                rows, info = market._cached_candidates(cache, DAY, [], {"tpex"})
                self.assertEqual(info["usable"], 0 <= age <= 7)
                if info["usable"]:
                    self.assertEqual((rows[0]["volume"], rows[0]["turnover"]), (0, 0))
                    self.assertNotIn("close", rows[0])
                    self.assertEqual(rows[0]["universe_trade_date"], cache["trade_date"])
                else:
                    self.assertEqual(rows, [])

    def test_cached_membership_can_only_feed_preview(self):
        import market_scan as market

        provenance = {"universe": {"source_fetch_status": {"twse": "error", "tpex": "error"},
                                   "complete_live": False}}
        cache = {"complete": True, "trade_date": str(DAY), "candidates": [
            {"market": "TWSE", "symbol": "2330", "name": "測試", "turnover": 200000000}]}
        with (patch.object(market, "quote_session", return_value=(DAY, "completed")),
              patch.object(market, "_scan_universe", return_value=([], provenance)),
              patch.object(market, "get_universe_cache", return_value=cache),
              patch.object(market, "get_completed_ai_learning_history", return_value=[]),
              patch.object(market, "detect_market_regime", return_value={}),
              patch.object(market, "_batch_download", return_value=None),
              patch.object(market, "recover_quote", return_value=[]),
              patch.object(market, "save_universe_cache") as cache_save,
              patch.object(market, "save_market_top5") as publish):
            official = market.scan_market_top5(save=True)
            preview = market.scan_market_top5(save=False)
        self.assertEqual(official["candidate_count"], 0)
        self.assertEqual(preview["candidate_count"], 1)
        self.assertEqual(preview["status"], "insufficient_data")
        self.assertEqual(official["status"], "insufficient_data")
        cache_save.assert_not_called()
        publish.assert_not_called()

    def test_idempotent_official_replay_and_write_failure(self):
        route = "/scan_top5_cron?force=1"
        headers = {"Idempotency-Key": RUN_ID, "X-Top5-Force-Token": "fixture"}
        result = {"status": "snapshot_write_error", "scan_date": str(DAY),
                  "diagnostics": {"expected_trade_date": str(DAY), "snapshot_write_error": "APIError"}}
        with (patch.dict("os.environ", {"TOP5_FORCE_SECRET": "fixture"}),
              patch("app.market_top5_status", return_value={"scan_date": str(DAY), "has_result": False}),
              patch("app.start_top5_scan_run", side_effect=[
                  {"started": True}, {"started": False, "status": "write_failed", "run_id": RUN_ID}]) as start,
              patch("app.scan_market_top5", return_value=result) as scan,
              patch("app.finish_top5_scan_run") as finish):
            for _ in range(2):
                response = self.client.get(route, headers=headers).get_json()
                self.assertEqual(response["run_id"], RUN_ID)
                self.assertEqual(response["run_status"], "write_failed")
        self.assertEqual(start.call_count, 2)
        scan.assert_called_once()
        self.assertEqual(finish.call_args.args[:3], (RUN_ID, "write_failed", "APIError"))

    def test_line_status_uses_journal_if_snapshot_is_absent(self):
        import report

        with (patch.object(report, "get_market_top5", return_value=[]),
              patch.object(report, "get_market_top5_meta", return_value={"has_result": False})):
            for status, label in (("insufficient_data", "行情資料不足"), ("running", "執行中"),
                                  ("write_failed", "快照寫入失敗"), ("failed", "執行失敗")):
                with self.subTest(status=status), patch.object(report, "get_top5_scan_run",
                                                              return_value={"status": status}):
                    self.assertIn(label, report.build_top5_report())
                    self.assertIn(label, report.build_top5_flex()[2])
