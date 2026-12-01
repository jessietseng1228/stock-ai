import json
import unittest
from datetime import date, datetime, timedelta
from time import monotonic
from unittest.mock import Mock, patch

import pandas as pd
import requests

import market_quotes as quotes
import overnight_risk as risk
import stock
from test_overnight_risk import tx_response, us_response
import test_top5_freshness


DAY = date(2026, 11, 16)


def session_dates(expected=DAY, count=40):
    days = [expected]
    while len(days) < count:
        days.append(risk._previous_trading_day(days[-1], risk.TW_HOLIDAYS))
    return list(reversed(days))


def frame():
    dates = pd.DatetimeIndex(session_dates(), tz="Asia/Taipei")
    return pd.DataFrame([(100, 103, 99, 101, 400_000)] * len(dates),
                        index=dates, columns=quotes.FIELDS, dtype=float)


def sample_quote():
    return quotes.frame_quote(frame(), "2330.TW", DAY, "completed")


class TaiwanQuoteTests(unittest.TestCase):
    def test_missing_values_cannot_shift_fields(self):
        data = frame()
        data.loc[data.index[-3], "Close"] = float("nan")
        data.loc[data.index[-2], "High"] = float("nan")
        result = quotes.frame_quote(data, "2330.TW", DAY, "completed")
        self.assertFalse(result["valid"])
        self.assertEqual(result["reason"], "invalid_ohlcv")
        self.assertIsNone(stock.build_valid_stock_data("2330.TW", result))

    def test_short_stale_duplicate_and_missing_dates(self):
        cases = [
            (frame().iloc[-3:], "history_too_short"),
            (frame().iloc[:-1], "source_delayed"),
            (pd.concat([frame(), frame().iloc[-1:]]), "invalid_trade_dates"),
            (frame().drop(frame().index[-4]), "missing_trade_dates"),
            (frame().reset_index(drop=True), "invalid_frame"),
        ]
        for data, reason in cases:
            with self.subTest(reason=reason):
                result = quotes.frame_quote(data, "2330.TW", DAY, "completed")
                self.assertFalse(result["valid"])
                self.assertEqual(result["reason"], reason)

    def test_batch_accepts_both_multiindex_orders_and_all_nan_is_empty(self):
        single = frame()
        combined = pd.concat({"2330.TW": single, "5274.TWO": single * float("nan")}, axis=1)
        for batch in (combined, combined.swaplevel(axis=1)):
            self.assertTrue(quotes.frame_quote(batch, "2330.TW", DAY, "completed")["valid"])
            self.assertEqual(quotes.frame_quote(batch, "5274.TWO", DAY, "completed")["reason"], "empty")

    def test_intraday_holiday_and_unexpected_future_bar(self):
        tz = risk.TAIPEI
        self.assertEqual(quotes.quote_session(datetime(2026, 11, 16, 11, tzinfo=tz)),
                         (date(2026, 11, 13), "session_not_complete"))
        self.assertEqual(quotes.quote_session(datetime(2026, 10, 23, 14, tzinfo=tz)),
                         (date(2026, 10, 22), "market_closed"))
        partial = quotes.frame_quote(frame(), "2330.TW", date(2026, 11, 13), "session_not_complete")
        self.assertTrue(partial["valid"])
        self.assertEqual(partial["trade_date"], "2026-11-13")
        self.assertFalse(quotes.frame_quote(frame(), "2330.TW", date(2026, 11, 13), "market_closed")["valid"])

    def test_holiday_carry_forward_is_removed(self):
        days = session_dates()
        gap = date(2026, 10, 23)
        data = [(day, (100, 103, 99, 101, 400_000)) for day in days]
        data.append((gap, (101, 101, 101, 101, 0)))
        result = quotes.quote_result("Yahoo Chart", DAY, "completed", data)
        self.assertTrue(result["valid"])
        self.assertEqual(result["history_count"], len(days))
        data[-1] = (gap, (101, 101, 101, 101, 1))
        self.assertFalse(quotes.quote_result("Yahoo Chart", DAY, "completed", data)["valid"])

    def test_stale_cache_and_failed_result_are_not_reused(self):
        stale = stock.build_valid_stock_data("2330.TW", sample_quote())
        expected = date(2026, 11, 17)
        with (patch.dict(stock._CACHE, {"2330.TW": (monotonic(), stale)}, clear=True),
              patch.object(stock, "quote_session", return_value=(expected, "completed")),
              patch.object(stock.yf, "Ticker", side_effect=RuntimeError),
              patch.object(stock, "recover_quote", return_value=[
                  quotes.quote_result("TWSE", expected, "completed", reason="http_503")
              ]) as recover):
            for _ in range(2):
                result = stock.get_stock_data("2330", include_failure=True)
                self.assertFalse(result["valid"])
                self.assertEqual(result["expected_trade_date"], "2026-11-17")
            self.assertEqual(recover.call_count, 4)
            self.assertEqual(stock._CACHE["2330.TW"][1]["trade_date"], str(DAY))

    def test_full_yahoo_failure_official_fallback_and_share_units(self):
        cases = (("2330.TW", "TWSE", "成交股數", 1),
                 ("0050.TW", "TWSE", "成交股數", 1),
                 ("5274.TWO", "TPEx", "成交張數", 1000),
                 ("00679B.TWO", "TPEx", "成交張數", 1000))
        for ticker, source, volume_label, multiplier in cases:
            def response(url, params, deadline):
                if "yahoo.com" in url:
                    raise requests.HTTPError(response=Mock(status_code=429))
                year_month = params["date"].replace("/", "")[:6]
                days = [day for day in session_dates() if day.strftime("%Y%m") == year_month]
                rows = [[f"{day.year - 1911}/{day:%m/%d}", "420", "100", "103", "99", "101"]
                        for day in days]
                fields = ["日 期", volume_label, "開盤", "最高", "最低", "收盤"]
                if source == "TWSE":
                    fields[2:] = [field + "價" for field in fields[2:]]
                    return {"fields": fields, "data": rows}
                return {"tables": [{"fields": fields, "data": rows}]}

            with (self.subTest(ticker=ticker),
                  patch.object(quotes, "get_json", side_effect=response)):
                yahoo, official = quotes.recover_quote(ticker, DAY, "completed", monotonic() + 10)
                self.assertEqual(yahoo["reason"], "http_429")
                self.assertEqual(official["source"], source)
                self.assertTrue(official["valid"])
                self.assertGreaterEqual(official["history_count"], quotes.MIN_HISTORY)
                self.assertEqual(official["rows"][-1][-1], 420 * multiplier)

    def test_yahoo_timestamp_and_length_mismatch(self):
        for stamps in ([0], [1794790800, 1794877200]):
            with (self.subTest(stamps=stamps), patch.object(quotes, "get_json", return_value={
                "chart": {"result": [{
                    "meta": {"exchangeTimezoneName": "Asia/Taipei", "symbol": "2330.TW"},
                    "timestamp": stamps,
                    "indicators": {"quote": [{field.lower(): [1] for field in quotes.FIELDS}]},
                }]}
            })):
                result = quotes.yahoo_quote("2330.TW", DAY, "completed", monotonic() + 1)
                self.assertFalse(result["valid"])

    def test_all_taiwan_sources_fail(self):
        with patch.object(quotes, "get_json", side_effect=requests.Timeout):
            attempts = quotes.recover_quote("2330.TW", DAY, "completed", monotonic() + 10)
        self.assertEqual([(item["source"], item["reason"]) for item in attempts],
                         [("Yahoo Chart", "Timeout"), ("TWSE", "Timeout")])


class OvernightFallbackTests(unittest.TestCase):
    def test_fred_delayed_recovers_from_independent_regular_closes(self):
        now = datetime(2026, 11, 30, 8, tzinfo=risk.TAIPEI)
        recent = us_response("2026-11-24,100,100\n2026-11-25,101,101")
        spx = Mock(text="DATE,SPX\n11/25/2026,100\n11/27/2026,98\n")
        comp = Mock()
        comp.json.return_value = {
            "status": {"rCode": 200}, "data": {"symbol": "COMP", "tradesTable": {"rows": [
                {"date": "11/27/2026", "close": "104"}, {"date": "11/25/2026", "close": "100"},
            ]}},
        }
        sources = {risk.FRED_URL: recent, risk.CBOE_SPX_URL: spx, risk.NASDAQ_COMP_URL: comp}
        with patch.object(risk.requests, "get", side_effect=lambda url, **_: sources[url]):
            result = risk._fetch_us(now.date(), date(2026, 11, 27), now)
        self.assertEqual(result["sp500"]["change_pct"], -2)
        self.assertEqual(result["nasdaq"]["change_pct"], 4)
        self.assertTrue(all(item["status"] == "ok" for item in result.values()))
        self.assertTrue(all(item["primary_detail"] == "source_delayed" for item in result.values()))
        self.assertEqual(result["nasdaq"]["market_data_time"], "2026-11-27T13:00:00-05:00")
        self.assertIn("Cboe", result["sp500"]["source"])

    def test_backup_rejects_prior_date_gap_and_wrong_index(self):
        expected = date(2026, 11, 27)
        prior = date(2026, 11, 25)
        dates = {"expected_trade_date": str(expected), "latest_available_trade_date": None}
        with patch.object(risk.requests, "get", return_value=Mock(text="DATE,SPX\n11/26/2026,100\n11/27/2026,98\n")):
            self.assertEqual(risk._fetch_us_backup("sp500", expected, prior, dates)["detail"], "previous_close_missing")
        response = Mock()
        response.json.return_value = {"status": {"rCode": 200}, "data": {"symbol": "NQ"}}
        with patch.object(risk.requests, "get", return_value=response):
            self.assertEqual(risk._fetch_us_backup("nasdaq", expected, prior, dates)["detail"], "invalid_response")
        self.assertFalse(risk._trading_day(date(2027, 1, 1), risk.US_HOLIDAYS))

    def test_taifex_rejects_inconsistent_raw_points(self):
        now = datetime(2026, 11, 16, 8, tzinfo=risk.TAIPEI)
        response = tx_response()
        response.content = response.content.replace(b"<td>-40</td>", b"<td>40</td>")
        with patch.object(risk.requests, "get", return_value=response):
            result = risk._fetch_tx(DAY, date(2026, 11, 13), now)
        self.assertEqual(result["detail"], "night_change_mismatch")
        self.assertIsNone(result["change_pct"])


class ReportAndPerformanceRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_top5_freshness.Top5FreshnessTests.setUpClass()

    def test_text_flex_provenance_and_single_fetch(self):
        import report

        data = stock.build_valid_stock_data("2330.TW", sample_quote())
        with patch.object(report, "get_stock_data", return_value=data) as fetch:
            for build, args in (
                (report.build_watchlist_flex, (["2330"],)),
                (report.build_single_flex, ("2330",)),
                (report.build_morning_flex, (["2330"], "risk")),
            ):
                fetch.reset_mock()
                _, flex, fallback = build(*args)
                for representation in (json.dumps(flex, ensure_ascii=False), fallback):
                    self.assertIn(str(DAY), representation)
                    self.assertIn("yfinance", representation)
                fetch.assert_called_once()

    def test_day1_and_day5_keep_existing_indexing(self):
        import performance_tracker as tracker

        pending = [{"id": 7, "symbol": "5274", "market": "TPEx", "scan_date": str(DAY), "entry_price": 100}]
        closes = [{"date": str(date(2026, 11, day)), "price": price}
                  for day, price in zip((17, 18, 19, 20, 23), (101, 102, 103, 104, 105))]
        with (patch.object(tracker, "get_pending_ai_performance", return_value=pending),
              patch.object(tracker, "_trading_closes_after", return_value=closes) as fetch,
              patch.object(tracker, "update_ai_performance", return_value=True) as save):
            result = tracker.update_recommendation_performance()
        fetch.assert_called_once_with("5274.TWO", str(DAY))
        self.assertEqual(result["updated_rows"], 1)
        self.assertEqual(save.call_args.args[1]["day1_return"], 1)
        self.assertEqual(save.call_args.args[1]["day5_return"], 5)
