import unittest
import json
from threading import Event
from time import monotonic
from datetime import date
from types import SimpleNamespace

from market_quotes import quote_result
from unittest.mock import Mock, patch

import test_top5_freshness


class Top5DiagnosticsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_top5_freshness.Top5FreshnessTests.setUpClass()
        cls.client = test_top5_freshness.Top5FreshnessTests.app_module.app.test_client()

    def setUp(self):
        self.date = "2026-11-14"
        self.quotes = [
            {"symbol": str(code), "turnover": 200_000_000, "volume": 0, "market": "TWSE", "name": "測試"}
            for code in range(2300, 2305)
        ]
        self.enterContext(patch("market_scan.today_taipei", return_value=self.date))
        self.enterContext(patch("market_scan.MIN_TURNOVER", 100_000_000))
        self.enterContext(patch("market_scan.requests.get", side_effect=self.exchange_response))
        self.enterContext(patch("market_scan.get_completed_ai_learning_history", return_value=[]))
        self.enterContext(patch("market_scan.detect_market_regime", return_value={}))
        self.batch = self.enterContext(patch("market_scan._batch_download", return_value=None))
        self.expected = date(2026, 11, 13)
        self.enterContext(patch("market_scan.quote_session", return_value=(self.expected, "market_closed")))
        self.fallback = self.enterContext(patch("market_scan.recover_quote", side_effect=self.failed_quote))
        self.save = self.enterContext(patch("market_scan.save_market_top5"))
        self.save_history = self.enterContext(patch("market_scan.save_ai_recommend_history"))
        self.cache_save = self.enterContext(patch("market_scan.save_universe_cache"))
        self.cache_read = self.enterContext(patch("market_scan.get_universe_cache", return_value=None))
        self.run_start = self.enterContext(patch("app.start_top5_scan_run", return_value={"started": True}))
        self.run_finish = self.enterContext(patch("app.finish_top5_scan_run"))

    def failed_quote(self, ticker, expected, session, *args):
        return [quote_result("Yahoo Chart", expected, session, reason="empty")]

    def valid_quote(self, source):
        return {**quote_result(source, self.expected, "market_closed", reason="empty"),
                "valid": True, "reason": None, "trade_date": str(self.expected),
                "rows": [(100, 101, 99, 100, 1_000_000)] * 34}

    def exchange_response(self, url, **kwargs):
        response = Mock()
        if "twse.com.tw" in url:
            rows = [[q["symbol"], "測試", q["turnover"], 1000000] for q in self.quotes]
            rows.extend([["0050", "ETF", 200_000_000, 1000000], ["2400", "測試", 0, 0], rows[0]])
            response.json.return_value = {
                "date": self.expected.strftime("%Y%m%d"),
                "tables": [{"fields": ["證券代號", "證券名稱", "成交金額", "成交股數"], "data": rows}]
            }
        else:
            response.json.return_value = []
        return response

    def preview(self):
        response = self.client.get("/scan_top5?limit=30")
        self.assertEqual(response.status_code, 200)
        result = response.get_json()
        self.assertEqual(result["version"], test_top5_freshness.Top5FreshnessTests.app_module.VERSION)
        self.assertEqual(result["scan_date"], self.date)
        self.assertFalse(result["locked"])
        self.assertEqual(result["saved_count"], 0)
        self.save.assert_not_called()
        self.save_history.assert_not_called()
        self.cache_save.assert_not_called()
        self.run_start.assert_not_called()
        self.run_finish.assert_not_called()
        diagnostics = result["diagnostics"]
        universe = diagnostics["universe"]
        self.assertEqual(universe["raw_count"], 8)
        self.assertEqual(universe["non_common_or_malformed"], 1)
        self.assertEqual(universe["invalid_or_duplicate"], 1)
        self.assertEqual(universe["turnover_excluded"], 1)
        self.assertEqual(universe["count"], 5)
        self.assertEqual(
            sum(diagnostics["primary_exclusions"].values()) + result["eligible_count"],
            result["candidate_count"],
        )
        self.assertEqual(sum(diagnostics["decision_types"].values()), result["scored_count"])
        return result, diagnostics

    def test_no_quotes(self):
        result, diagnostics = self.preview()
        self.assertEqual(result["top5"], [])
        self.assertEqual(result["scored_count"], 0)
        self.assertEqual(diagnostics["quotes"], {
            "batch_success": 0, "batch_failure": 5,
            "fallback_success": 0, "fallback_failure": 5, "fallback_not_attempted": 0,
        })
        self.assertEqual(diagnostics["technical_data_insufficient_count"], 5)
        self.assertEqual(diagnostics["primary_exclusions"], {"no_quotes": 5})
        self.assertEqual(diagnostics["missing_quote_fields"]["close"], 5)

    def test_partial_eligible_with_overlapping_reasons(self):
        def recover(ticker, expected, session, *args):
            if ticker == "2303.TW":
                return [{**self.failed_quote(ticker, expected, session)[0], "trade_date": str(expected)}]
            if ticker == "2304.TW":
                return self.failed_quote(ticker, expected, session)
            return [self.valid_quote("TWSE")]

        self.fallback.side_effect = recover
        data = [
            {"symbol": "2300", "price": 100, "stop_loss": 90},
            {"symbol": "2301", "price": 100, "stop_loss": 0},
            {"symbol": "2302", "price": 0, "change_pct": -6, "five_pct": -12, "volume": 1},
            None,
            None,
        ]
        allowed = {"decision": "🟢 可分批布局", "rr": 1, "entry_low": 100, "entry_high": 100}
        excluded = {"decision": "等待", "rr": 0, "entry_low": 0}
        with (
            patch("stock._build_data_from_values", side_effect=data[:3]),
            patch("market_scan.learning_adjustment", return_value={"learned_score": 70}),
            patch("market_scan.trade_plan", side_effect=[allowed, excluded]),
            patch("market_scan.decision_narrative", return_value=""),
            patch("market_scan.apply_decision_engine", return_value={"final_score": 70}),
        ):
            result, diagnostics = self.preview()
        self.assertEqual([row["symbol"] for row in result["top5"]], ["2300"])
        self.assertEqual(result["excluded_count"], 1)
        self.assertEqual(result["eligible_count"], 1)
        self.assertEqual(diagnostics["quotes"]["fallback_success"], 3)
        self.assertEqual(diagnostics["quotes"]["fallback_failure"], 2)
        primary = {"decision": 1, "price": 1, "technical_data_insufficient": 1, "no_quotes": 1}
        self.assertEqual(diagnostics["primary_exclusions"], primary)
        self.assertEqual(diagnostics["all_exclusions"], {
            **primary, "rr": 1, "entry": 1, "stop_loss": 1,
            "daily_change": 1, "five_day_change": 1, "volume": 1,
        })
        self.assertEqual(diagnostics["missing_quote_fields"]["volume"], 1)

    def test_partial_batch_recovers_in_preview_and_official(self):
        self.batch.return_value = SimpleNamespace(empty=False, shape=(34, 5))
        self.fallback.side_effect = lambda ticker, expected, session, *args: (
            [self.valid_quote("TWSE")] if ticker == "2301.TW" else self.failed_quote(ticker, expected, session))
        with patch("market_scan.frame_quote", side_effect=lambda _, ticker, expected, session:
                   self.valid_quote("yfinance") if ticker == "2300.TW"
                   else quote_result("yfinance", expected, session, reason="invalid_ohlcv")):
            for route in ("/scan_top5", "/scan_top5_cron?force=1"):
                with self.subTest(route=route), patch("app.market_top5_status", return_value={"has_result": True}):
                    self.fallback.reset_mock()
                    with patch.dict("os.environ", {"TOP5_FORCE_SECRET": "fixture-token"}):
                        result = self.client.get(route, headers={"X-Top5-Force-Token": "fixture-token"}).get_json()
                    self.assertEqual({call.args[0] for call in self.fallback.call_args_list},
                                     {"2301.TW", "2302.TW", "2303.TW", "2304.TW"})
                    self.assertEqual(result["status"], "insufficient_data")
                    self.assertEqual(result["scored_count"], 2)
                    self.assertEqual(result["diagnostics"]["quotes"], {
                        "batch_success": 1, "batch_failure": 4, "fallback_success": 1,
                        "fallback_failure": 3, "fallback_not_attempted": 0,
                    })
                    self.assertEqual(result["diagnostics"]["quote_sources"], {"TWSE": 1, "yfinance": 1})
        self.save.assert_not_called()
        self.save_history.assert_not_called()

    def test_unauthorized_force_stops_before_lookup_or_scan(self):
        variants = (("", "", "1"), ("fixture-token", "", "1"),
                    ("fixture-token", "wrong-token", "yes"),
                    ("", "fixture-token", "true"), ("  ", "  ", "1"))
        with patch("app.market_top5_status") as lookup, patch("app.scan_market_top5") as scan:
            for configured, supplied, force in variants:
                with (self.subTest(force=force, configured=bool(configured)),
                      patch.dict("os.environ", {"TOP5_FORCE_SECRET": configured})):
                    for request in (self.client.get, self.client.post):
                        response = request(f"/scan_top5_cron?force={force}&token=fixture-token",
                                           headers={"X-Top5-Force-Token": supplied})
                        self.assertEqual(response.status_code, 403)
                        self.assertEqual(response.get_json(), {"status": "forbidden"})
            lookup.assert_not_called()
            scan.assert_not_called()

    def test_authorized_force_and_standard_cron(self):
        with (patch("app.market_top5_status", return_value={"has_result": False}),
              patch("app.scan_market_top5", return_value={"status": "ok"}) as scan):
            with patch.dict("os.environ", {"TOP5_FORCE_SECRET": ""}):
                response = self.client.get("/scan_top5_cron?limit=12")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()["mode"], "official")
                scan.assert_called_once_with(limit=12, save=True, force=False, scan_date=scan.call_args.kwargs["scan_date"])
            scan.reset_mock()
            with patch.dict("os.environ", {"TOP5_FORCE_SECRET": "fixture-token"}):
                response = self.client.post("/scan_top5_cron?force=true",
                                            headers={"X-Top5-Force-Token": "fixture-token"})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json()["mode"], "official_force")
                scan.assert_called_once_with(limit=60, save=True, force=True, scan_date=scan.call_args.kwargs["scan_date"])

    def test_fallback_is_bounded_in_both_modes(self):
        from market_scan import scan_market_top5

        with patch("market_scan.FALLBACK_LIMIT", 2):
            for save in (False, True):
                self.fallback.reset_mock()
                result = scan_market_top5(limit=30, save=save)
                self.assertEqual(self.fallback.call_count, 2)
                self.assertEqual(result["diagnostics"]["quotes"]["fallback_not_attempted"], 3)
                self.assertEqual(result["status"], "insufficient_data")
        self.save.assert_not_called()
        self.save_history.assert_not_called()

    def test_complete_zero_result_is_saved(self):
        from market_scan import scan_market_top5

        quotes = {"universe": {"source_fetch_status": {"twse": "ok", "tpex": "ok"},
                               "source_trade_dates": {"twse": str(self.expected), "tpex": str(self.expected)},
                               "source_valid_stock_counts": {"twse": 100, "tpex": 100}}}
        self.fallback.side_effect = lambda *args: [self.valid_quote("TWSE")]
        self.save.return_value = 0
        self.save_history.return_value = {"saved_count": 0}
        with (patch("market_scan._scan_universe", return_value=(self.quotes, quotes)),
              patch("market_scan._top5_entry_filter", return_value=(False, "test"))):
            result = scan_market_top5(limit=30, save=True)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["eligible_count"], 0)
        self.cache_save.assert_called_once()
        self.save.assert_called_once_with(self.date, [], force=False)
        self.save_history.assert_called_once_with(self.date, [], limit=5)

    def test_snapshot_write_failure_never_writes_history(self):
        from market_scan import scan_market_top5

        quotes = {"universe": {"source_fetch_status": {"twse": "ok", "tpex": "ok"},
                               "source_trade_dates": {"twse": str(self.expected), "tpex": str(self.expected)},
                               "source_valid_stock_counts": {"twse": 100, "tpex": 100}}}
        self.fallback.side_effect = lambda *args: [self.valid_quote("TWSE")]
        self.save.side_effect = RuntimeError("private database error")
        with patch("market_scan._scan_universe", return_value=(self.quotes, quotes)):
            result = scan_market_top5(limit=30, save=True, force=True)
        self.assertEqual(result["status"], "snapshot_write_error")
        self.assertEqual(result["diagnostics"]["snapshot_write_error"], "RuntimeError")
        self.assertFalse(result["diagnostics"]["snapshot_written"])
        self.assertEqual(result["top5"], [])
        self.assertTrue(self.save.call_args.kwargs["force"])
        self.save_history.assert_not_called()

    def test_quote_deadline_does_not_wait_for_running_worker(self):
        from market_scan import _load_scan_quotes

        started, release, stopped = Event(), Event(), Event()

        def blocked(*args):
            started.set()
            try:
                release.wait(2)
                return self.failed_quote(*args)
            finally:
                stopped.set()

        self.fallback.side_effect = blocked
        begin = monotonic()
        try:
            _, attempts, counts, _ = _load_scan_quotes(
                self.quotes[:1], self.expected, "completed", begin + 0.2)
            self.assertTrue(started.is_set())
            self.assertLess(monotonic() - begin, 1)
            self.assertEqual(counts["fallback_failure"], 1)
            self.assertEqual(attempts["2300.TW"][-1]["reason"], "deadline_exceeded")
        finally:
            release.set()
            stopped.wait(1)

    def test_tpex_universe_keeps_only_expected_day(self):
        from market_scan import fetch_tpex_quotes

        response = Mock()
        response.json.return_value = [
            {"Date": "1151116", "SecuritiesCompanyCode": "5274", "CompanyName": "信驊", "TransactionAmount": "123", "TradingShares": "100"},
            {"Date": "1151112", "SecuritiesCompanyCode": "6488", "CompanyName": "環球晶", "TransactionAmount": "123", "TradingShares": "100"},
            {"Date": "1151113", "SecuritiesCompanyCode": "5274", "CompanyName": "信驊", "TransactionAmount": "123", "TradingShares": "100"},
        ]
        status, dates = {}, {}
        with patch("market_scan.requests.get", return_value=response):
            result = fetch_tpex_quotes(source_status=status, expected=self.expected, source_dates=dates)
        self.assertEqual([row["symbol"] for row in result], ["5274"])
        self.assertEqual(status, {"tpex": "ok"})
        self.assertEqual(dates, {"tpex": "2026-11-13"})

    def test_source_failure_is_distinct_from_empty(self):
        empty_twse = Mock()
        empty_twse.json.return_value = {"stat": "OK", "date": "20261113", "tables": []}
        def fetch(url, **kwargs):
            if "twse" in url:
                return empty_twse
            raise TimeoutError("private details")

        with patch("market_scan.requests.get", side_effect=fetch):
            diagnostics = self.client.get("/scan_top5?limit=30").get_json()["diagnostics"]
        self.assertEqual(diagnostics["universe"]["raw_count"], 0)
        self.assertEqual(diagnostics["universe"]["source_fetch_status"], {"twse": "empty", "tpex": "error"})
        self.assertNotIn("private details", json.dumps(diagnostics))
