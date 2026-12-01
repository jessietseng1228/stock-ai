"""Validated daily, unadjusted Taiwan OHLCV in shares."""
from datetime import date, datetime, time, timedelta
import math
from time import monotonic

import requests

from overnight_risk import TAIPEI, TW_HOLIDAYS, _previous_trading_day, _trading_day

FIELDS = ("Open", "High", "Low", "Close", "Volume")
MIN_HISTORY = 34


def quote_session(now=None):
    now = (now or datetime.now(TAIPEI)).astimezone(TAIPEI)
    today = now.date()
    if today.year not in TW_HOLIDAYS:
        return None, "calendar_unavailable"
    if not _trading_day(today, TW_HOLIDAYS):
        return _previous_trading_day(today, TW_HOLIDAYS), "market_closed"
    if now.time() < time(13, 30):
        status = "pre_open" if now.time() < time(9) else "session_not_complete"
        return _previous_trading_day(today, TW_HOLIDAYS), status
    return today, "completed"


def failure_reason(exc):
    response = getattr(exc, "response", None)
    http = getattr(response, "status_code", None)
    return f"http_{http}" if http else type(exc).__name__


def quote_result(source, expected, session, rows=(), reason=None):
    result = {"source": source, "expected_trade_date": expected.isoformat() if expected else None,
              "trade_date": None, "session": session, "valid": False, "reason": reason}
    if reason:
        return result
    if expected is None:
        return {**result, "reason": "calendar_unavailable"}
    if not rows:
        return {**result, "reason": "empty"}
    dates = [day for day, _ in rows]
    result["trade_date"] = max(dates).isoformat()
    latest_allowed = expected
    if session in ("pre_open", "session_not_complete"):
        next_day = expected + timedelta(days=1)
        while not _trading_day(next_day, TW_HOLIDAYS) and next_day.year in TW_HOLIDAYS:
            next_day += timedelta(days=1)
        latest_allowed = next_day
    if len(set(dates)) != len(dates) or max(dates) > latest_allowed:
        return {**result, "reason": "invalid_trade_dates"}
    closed = []
    for day, values in sorted(rows):
        if day > expected:
            break
        # Yahoo may emit a zero-volume, carried-forward bar on an emergency closure.
        if (source in {"yfinance", "Yahoo Chart"} and closed and day.year in TW_HOLIDAYS
                and not _trading_day(day, TW_HOLIDAYS)
                and values[-1] == 0 and all(price == closed[-1][1][3] for price in values[:4])):
            continue
        closed.append((day, values))
    if not closed or closed[-1][0] != expected:
        return {**result, "reason": "source_delayed"}
    result["trade_date"] = expected.isoformat()
    if len(closed) < MIN_HISTORY:
        return {**result, "reason": "history_too_short"}
    validated = []
    for day, values in closed:
        if day.weekday() >= 5 or (day.year in TW_HOLIDAYS and not _trading_day(day, TW_HOLIDAYS)):
            return {**result, "reason": "invalid_trade_dates"}
        try:
            open_, high, low, close, volume = (float(str(v).replace(",", "")) for v in values)
            if not all(map(math.isfinite, (open_, high, low, close, volume))):
                raise ValueError
            if not 0 < low <= min(open_, close) <= max(open_, close) <= high or volume < 0 or not volume.is_integer():
                raise ValueError
        except (ValueError, TypeError):
            return {**result, "reason": "invalid_ohlcv"}
        validated.append((open_, high, low, close, int(volume)))
    cursor = expected
    for day, _ in reversed(closed):
        if cursor is None:
            break
        if day != cursor:
            return {**result, "reason": "missing_trade_dates"}
        cursor = _previous_trading_day(cursor, TW_HOLIDAYS)
    return {**result, "valid": True, "rows": validated, "history_count": len(validated)}


def frame_quote(frame, ticker, expected, session, source="yfinance"):
    try:
        if frame is None or frame.empty:
            return quote_result(source, expected, session, reason="empty")
        columns = frame.columns
        selected = []
        for field in FIELDS:
            matches = ([key for key in columns if field in key and ticker in key]
                       if columns.nlevels > 1 else [field] if field in columns else [])
            if len(matches) != 1:
                return quote_result(source, expected, session, reason="missing_ohlcv_fields")
            selected.extend(matches)
        rows = []
        for stamp, values in zip(frame.index, frame[selected].itertuples(index=False, name=None)):
            if not isinstance(stamp, datetime) or stamp != stamp:
                raise ValueError
            day = stamp.astimezone(TAIPEI).date() if stamp.tzinfo else stamp.date()
            rows.append((day, values))
        if all(all(value != value for value in values) for _, values in rows):
            return quote_result(source, expected, session, reason="empty")
        # Multi-ticker frames may pad before a listing or after the last available bar.
        while rows and all(value != value for value in rows[-1][1]):
            rows.pop()
        start = next((i for i, (_, row) in enumerate(rows) if any(v == v for v in row)), 0)
        return quote_result(source, expected, session, rows[start:])
    except (TypeError, ValueError, KeyError, AttributeError):
        return quote_result(source, expected, session, reason="invalid_frame")


def get_json(url, params, deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    response = requests.get(url, params=params, headers={"User-Agent": "Mozilla/5.0",
                            "Accept": "application/json"}, timeout=min(3, remaining))
    response.raise_for_status()
    return response.json()


def yahoo_quote(ticker, expected, session, deadline, period="3mo"):
    source = "Yahoo Chart"
    try:
        chart = get_json(f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
                         {"range": period, "interval": "1d"}, deadline)["chart"]
        if not chart.get("result"):
            error = (chart.get("error") or {}).get("code")
            return quote_result(source, expected, session, reason="chart_error" if error else "empty")
        result = chart["result"][0]
        if result["meta"]["exchangeTimezoneName"] != "Asia/Taipei" or result["meta"]["symbol"] != ticker:
            raise ValueError
        stamps = result["timestamp"]
        if not all(type(stamp) is int and stamp > 0 for stamp in stamps):
            raise ValueError("Invalid Yahoo timestamp")
        values = result["indicators"]["quote"][0]
        rows = [(datetime.fromtimestamp(stamp, TAIPEI).date(), fields)
                for stamp, *fields in zip(stamps, *(values[field.lower()] for field in FIELDS), strict=True)]
        return quote_result(source, expected, session, rows)
    except Exception as exc:
        return quote_result(source, expected, session, reason=failure_reason(exc))


def official_quote(ticker, expected, session, deadline):
    code, suffix = ticker.rsplit(".", 1)
    source = "TPEx" if suffix == "TWO" else "TWSE"
    if expected is None:
        return quote_result(source, expected, session, reason="calendar_unavailable")
    rows = []
    month = expected.replace(day=1)
    try:
        for _ in range(4):
            if source == "TWSE":
                payload = get_json("https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY",
                                   {"date": month.strftime("%Y%m%d"), "stockNo": code, "response": "json"}, deadline)
                records = payload.get("data")
                headers = payload.get("fields", [])
            else:
                payload = get_json("https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock",
                                   {"date": month.strftime("%Y/%m/%d"), "code": code, "response": "json"}, deadline)
                table = (payload.get("tables") or [{}])[0]
                records = table.get("data")
                headers = table.get("fields", [])
            if not records:
                if rows:
                    break
                month = (month - timedelta(days=1)).replace(day=1)
                continue
            headers = ["".join(label.split()) for label in headers]
            if source == "TPEx":
                volume_field = "成交股數" if "成交股數" in headers else "成交張數"
                column_names = ("日期", "開盤", "最高", "最低", "收盤", volume_field)
                volume_scale = 1000 if volume_field == "成交張數" else 1
            else:
                column_names = ("日期", "開盤價", "最高價", "最低價", "收盤價", "成交股數")
                volume_scale = 1
            positions = [headers.index(label) for label in column_names]
            for record in records:
                stamp, *ohlcv = [record[index] for index in positions]
                year, m, day = map(int, stamp.strip().split("/"))
                observed = date(year + 1911 if year < 1911 else year, m, day)
                if observed.replace(day=1) != month:
                    raise ValueError
                ohlcv[-1] = int(str(ohlcv[-1]).replace(",", "")) * volume_scale
                rows.append((observed, ohlcv))
            if sum(day <= expected for day, _ in rows) >= MIN_HISTORY:
                break
            month = (month - timedelta(days=1)).replace(day=1)
        return quote_result(source, expected, session, rows)
    except Exception as exc:
        return quote_result(source, expected, session, reason=failure_reason(exc))


def recover_quote(ticker, expected, session, deadline, period="3mo"):
    attempts = [yahoo_quote(ticker, expected, session, deadline, period)]
    if not attempts[0]["valid"] and monotonic() < deadline:
        attempts.append(official_quote(ticker, expected, session, deadline))
    return attempts


def quote_metadata(result):
    return {key: value for key, value in result.items() if key != "rows"}
