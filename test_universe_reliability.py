import unittest
from datetime import date, datetime, timedelta, timezone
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
            "fields": ["證券代號", "證券名稱", "成交金額", "成交股數"], "data": [["2330", "測試", "200000000", "1000000"]]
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
                cache["sources"] = dict.fromkeys(("twse", "tpex"), cache["trade_date"])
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
        cache = {"complete": True, "trade_date": str(DAY), "sources": dict.fromkeys(("twse", "tpex"), str(DAY)), "candidates": [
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


    def test_market_completeness_rejects_stale_date_small_count_and_bad_final_retry(self):
        import market_scan as market

        def source(key, rows, actual=DAY, transient=False):
            def request(counts, status, expected, dates, *, source_errors, timeout):
                if transient and not calls:
                    calls.append(True)
                    source_errors[key] = "ReadTimeout"
                    return []
                status[key] = "ok"
                dates[key] = str(actual)
                counts[key] = len(rows)
                return rows

            calls = []
            return request

        def rows(key):
            start = 1000 if key == "twse" else 2000
            return [{"symbol": str(start + index), "name": "測試", "market": market.UNIVERSE_MARKETS[key],
                     "turnover": 200_000_000, "volume": 100} for index in range(market.MIN_VALID_UNIVERSE_ROWS)]

        twse, tpex = rows("twse"), rows("tpex")
        for other, actual, transient, complete in (
            (tpex, DAY, True, True),
            (tpex, DAY - timedelta(days=1), False, False),
            (tpex[:1] * len(tpex), DAY, False, False),
            ([{**tpex[0], "volume": "NaN"}], DAY, True, False),
        ):
            with (self.subTest(actual=actual, transient=transient, complete=complete),
                  patch.object(market, "fetch_twse_quotes", side_effect=source("twse", twse)),
                  patch.object(market, "fetch_tpex_quotes", side_effect=source("tpex", other, actual, transient))):
                diagnostics = {}
                market.get_market_universe(diagnostics, DAY)
                info = diagnostics["universe"]
                self.assertEqual(info["complete_live"], complete)
                if transient:
                    self.assertEqual(info["source_attempts"]["tpex"][0]["reason"], "ReadTimeout")

    def test_real_parsers_reject_malformed_and_noncommon_payloads(self):
        import market_scan as market

        for twse_rows, tpex_rows, outcome in (
            ([["0050", "ETF", 100, 10]],
             [{"Date": "1151202", "SecuritiesCompanyCode": "0050", "CompanyName": "ETF"}],
             "no_common_stocks"),
            ([["2330", "測試", 100]],
             [{"Date": "1151202", "SecuritiesCompanyCode": "5274", "CompanyName": "測試",
               "TransactionAmount": "100", "TradingShares": "NaN"}],
             "invalid_response"),
        ):
            def fetch(url, **kwargs):
                if "twse" in url:
                    payload = {"date": "20261202", "tables": [{
                        "fields": ["證券代號", "證券名稱", "成交金額", "成交股數"], "data": twse_rows,
                    }]}
                else:
                    payload = tpex_rows
                response = Mock()
                response.json.return_value = payload
                return response

            with self.subTest(outcome=outcome), patch.object(market.requests, "get", side_effect=fetch):
                diagnostics = {}
                self.assertEqual(market.get_market_universe(diagnostics, DAY), [])
            info = diagnostics["universe"]
            self.assertEqual(info["source_fetch_status"], dict.fromkeys(("twse", "tpex"), outcome))
            self.assertEqual(info["source_valid_stock_counts"], {"twse": 0, "tpex": 0})
            self.assertFalse(info["complete_live"])

    def test_quote_failure_can_write_verified_membership_but_not_snapshot(self):
        import market_scan as market

        def source(key, start):
            def fetch(counts, status, expected, dates, **kwargs):
                status[key] = "ok"
                dates[key] = str(DAY)
                counts[key] = market.MIN_VALID_UNIVERSE_ROWS
                return [{"symbol": str(start + n), "name": "測試", "market": market.UNIVERSE_MARKETS[key],
                         "turnover": 200_000_000, "volume": 100}
                        for n in range(market.MIN_VALID_UNIVERSE_ROWS)]

            return fetch

        with (patch.object(market, "quote_session", return_value=(DAY, "completed")),
              patch.object(market, "fetch_twse_quotes", side_effect=source("twse", 1000)),
              patch.object(market, "fetch_tpex_quotes", side_effect=source("tpex", 2000)),
              patch.object(market, "get_completed_ai_learning_history", return_value=[]),
              patch.object(market, "detect_market_regime", return_value={}),
              patch.object(market, "_batch_download", return_value=None),
              patch.object(market, "recover_quote", return_value=[]),
              patch.object(market, "save_universe_cache") as cache,
              patch.object(market, "save_market_top5") as publish,
              patch.object(market, "save_ai_recommend_history") as history):
            result = market.scan_market_top5(limit=5)
        cache.assert_called_once()
        trade_date, rows, source_dates = cache.call_args.args
        self.assertEqual(trade_date, str(DAY))
        self.assertEqual(source_dates, dict.fromkeys(("twse", "tpex"), str(DAY)))
        self.assertEqual(len(rows), market.MIN_VALID_UNIVERSE_ROWS * 2)
        self.assertTrue(all(set(row) == {"symbol", "name", "market"} for row in rows))
        self.assertTrue(result["diagnostics"]["universe"]["cache_written"])
        self.assertFalse(result["diagnostics"]["snapshot_written"])
        self.assertEqual(result["status"], "insufficient_data")
        publish.assert_not_called()
        history.assert_not_called()

    def test_existing_snapshot_cron_skips_run_and_line_uses_snapshot(self):
        import report

        with (patch("app.market_top5_status", return_value={"scan_date": str(DAY), "has_result": True}),
              patch("app.get_market_top5", return_value=[]),
              patch("app.start_top5_scan_run") as start,
              patch("app.scan_market_top5") as scan,
              patch.object(report, "get_market_top5", return_value=[]),
              patch.object(report, "get_market_top5_meta", return_value={"has_result": True}),
              patch.object(report, "get_top5_scan_run") as journal):
            result = self.client.get("/scan_top5_cron").get_json()
            self.assertTrue(result["locked"])
            self.assertIsNone(result["run_id"])
            self.assertIn("今日無符合進場條件標的", report.build_top5_flex()[2])
        start.assert_not_called()
        scan.assert_not_called()
        journal.assert_not_called()

    def test_expired_run_is_visible_as_failed_without_database_write(self):
        import supabase_db

        oldest = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat()
        with patch.object(supabase_db, "_scan_state") as db:
            query = db.table.return_value
            query.select.return_value.eq.return_value.order.return_value.order.return_value.limit.return_value.execute.return_value.data = [
                {"run_id": RUN_ID, "status": "running", "started_at": oldest}
            ]
            run = supabase_db.get_top5_scan_run(str(DAY))
            self.assertEqual((run["status"], run["reason"]), ("failed", "lease_expired"))
            query.update.assert_not_called()


    def test_large_market_feeds_tolerate_isolated_bad_rows_and_cache_only_valid_symbols(self):
        import market_scan as market

        fields = ["證券代號", "證券名稱", "成交金額", "成交股數"]
        twse = [[str(n), "測試", 200_000_000, 100] for n in range(1000, 2088)]
        twse += [[], ["", "小計"], ["2999", "測試", "NaN", 100]]
        tpex = [{"Date": "1151202", "SecuritiesCompanyCode": str(n), "CompanyName": "測試",
                 "TransactionAmount": 200_000_000, "TradingShares": 100} for n in range(3000, 3886)]
        tpex += [{"SecuritiesCompanyCode": "0050", "CompanyName": "ETF", "Date": "broken"},
                 {"SecuritiesCompanyCode": "3999", "CompanyName": "測試", "Date": "broken"}]

        def fetch(url, **kwargs):
            response = Mock()
            response.json.return_value = (
                {"date": "20261202", "tables": [{"fields": fields, "data": twse}]}
                if "twse" in url else tpex)
            return response

        with (patch.object(market.requests, "get", side_effect=fetch),
              patch.object(market, "quote_session", return_value=(DAY, "completed")),
              patch.object(market, "get_completed_ai_learning_history", return_value=[]),
              patch.object(market, "detect_market_regime", return_value={}),
              patch.object(market, "_batch_download", return_value=None),
              patch.object(market, "recover_quote", return_value=[]),
              patch.object(market, "save_universe_cache") as cache):
            result = market.scan_market_top5(limit=5)
        info = result["diagnostics"]["universe"]
        self.assertTrue(info["complete_live"])
        self.assertEqual(info["source_valid_stock_counts"], {"twse": 1088, "tpex": 886})
        for key, reason in (("twse", "invalid_required_fields"), ("tpex", "invalid_trade_date")):
            self.assertEqual(info["source_attempts"][key][0]["invalid_row_count"], 1)
            self.assertEqual(info["source_attempts"][key][0]["invalid_sample_reason"], reason)
        cache.assert_called_once()
        symbols = {row["symbol"] for row in cache.call_args.args[1]}
        self.assertEqual(len(symbols), 300)
        self.assertTrue({"2999", "3999", "0050"}.isdisjoint(symbols))

    def test_market_parser_rejects_truncation_schema_date_and_high_invalid_ratio(self):
        import market_scan as market

        fields = ["證券代號", "證券名稱", "成交金額", "成交股數"]
        valid = [[str(n), "測試", 200_000_000, 100] for n in range(1000, 1100)]
        tpex = [{"Date": "1151202", "SecuritiesCompanyCode": str(n), "CompanyName": "測試",
                 "TransactionAmount": 200_000_000, "TradingShares": 100} for n in range(2000, 2100)]
        for columns, data, trade_date, status, count in (
            (fields, valid[:99], "20261202", "ok", 99),
            (fields[:-1], valid, "20261202", "invalid_response", 0),
            (fields, valid, "20261201", "stale", 0),
            (fields, valid + [["1100", "測試", "NaN", 100], ["1101", "測試", 100, "NaN"]],
             "20261202", "invalid_response", 100),
        ):
            def fetch(url, **kwargs):
                response = Mock()
                response.json.return_value = (
                    {"date": trade_date, "tables": [{"fields": columns, "data": data}]}
                    if "twse" in url else tpex)
                return response

            with self.subTest(status=status, count=count), patch.object(market.requests, "get", side_effect=fetch):
                diagnostics = {}
                market.get_market_universe(diagnostics, DAY)
                info = diagnostics["universe"]
                self.assertFalse(info["complete_live"])
                self.assertEqual(info["source_fetch_status"], {"twse": status, "tpex": "ok"})
                self.assertEqual(info["source_valid_stock_counts"], {"twse": count, "tpex": 100})
