"""Read-only pre-open risk observation."""

import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, time, timedelta, timezone
from io import StringIO
from math import isfinite
import re
from threading import Lock
from time import monotonic
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup


TAIPEI = timezone(timedelta(hours=8), "Asia/Taipei")
NEW_YORK = ZoneInfo("America/New_York")
TAIFEX_URL = "https://www.taifex.com.tw/cht/3/futDailyMarketExcel?marketCode=1"
CBOE_SPX_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/SPX_History.csv"
NASDAQ_COMP_URL = "https://api.nasdaq.com/api/quote/COMP/historical"
FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"
SOURCES = {
    "tx": ("TAIFEX TX 盤後", "最近月單式合約，期交所盤後漲跌幅（同合約盤後開盤參考價）"),
    "sp500": ("FRED SP500 正規收盤", "相對前一美股交易日正規收盤"),
    "nasdaq": ("FRED NASDAQCOM 正規收盤", "相對前一美股交易日正規收盤"),
}
# TWSE、NYSE 和 Nasdaq 公告的全日休市，台股包含已公告的臨時停市。
TW_HOLIDAYS = {
    2026: "0101 0212 0213 0216 0217 0218 0219 0220 0227 0403 0406 0501 0619 0710 0925 0928 1009 1023 1026 1225",
    2027: "0101 0202 0203 0204 0205 0208 0209 0210 0301 0405 0406 0430 0609 0915 0928 1011 1025 1224 1231",
}
US_HOLIDAYS = {
    2026: "0101 0119 0216 0403 0525 0619 0703 0907 1126 1225",
    2027: "0101 0118 0215 0326 0531 0618 0705 0906 1125 1224",
}
US_EARLY_CLOSE = {date(2026, 11, 27), date(2026, 12, 24), date(2027, 11, 26)}
MEDIUM_DROP_PCT = 0.5
HIGH_DROP_PCT = 1.5
_CACHE_LOCK = Lock()
_cached = None


def _trading_day(day, holidays):
    return day.year in holidays and day.weekday() < 5 and day.strftime("%m%d") not in holidays[day.year].split()


def _previous_trading_day(day, holidays):
    day -= timedelta(days=1)
    while day.year in holidays:
        if _trading_day(day, holidays):
            return day
        day -= timedelta(days=1)
    return None


def _us_close(day):
    return datetime.combine(day, time(13 if day in US_EARLY_CLOSE else 16), NEW_YORK)


def _source(key, status="unavailable", **fields):
    name, basis = SOURCES[key]
    return {
        "source": name, "basis": basis, "status": status,
        "market_data_time": None, "value": None, "change_pct": None,
        "is_stale": status == "stale", **fields,
    }


def _number(text):
    try:
        value = float(text.strip().translate(str.maketrans("", "", ",%")))
        return value if isfinite(value) else None
    except (AttributeError, ValueError):
        return None


def _tx_change_pct(text):
    direction = {"▲": 1, "▼": -1}.get(text[:1])
    if direction is None:
        return _number(text)
    value = _number(text[1:])
    return direction * abs(value) if value is not None else None


def _fetch_tx(day, previous, now):
    if previous is None or now < datetime.combine(previous + timedelta(days=1), time(5), TAIPEI):
        return _source("tx", detail="session_not_complete")
    response = requests.get(TAIFEX_URL, timeout=4)
    response.raise_for_status()
    page = BeautifulSoup(response.content, "html.parser", from_encoding="utf-8")
    text = page.get_text(" ", strip=True)
    attribution = re.search(r"日期[：:]\s*(\d{4}/\d{2}/\d{2})", text)
    session = re.search(r"(\d{4}/\d{2}/\d{2})\s+15:00\s*[~～]\s*次日\s*05:00\s+盤後交易時段行情表", text)
    if not attribution or not session:
        return _source("tx", detail="night_session_unverified")
    trade_date = date.fromisoformat(attribution[1].replace("/", "-"))
    start = date.fromisoformat(session[1].replace("/", "-"))
    close = datetime.combine(start + timedelta(days=1), time(5), TAIPEI)
    timestamp = {"market_data_time": close.isoformat(), "trade_date": trade_date.isoformat(),
                 "expected_trade_date": day.isoformat(), "session_start_date": start.isoformat()}
    if trade_date > day or close > now:
        return _source("tx", detail="session_not_complete")
    if trade_date != day or start != previous:
        return _source("tx", "stale", detail="session_date_mismatch", **timestamp)

    contracts = {}
    caption = page.find(string=re.compile("盤後交易時段行情表"))
    table = caption.find_next("table") if caption else None
    if table is None:
        return _source("tx", detail="night_table_missing", **timestamp)
    for row in table.select("tr"):
        cells = [cell.get_text(strip=True) for cell in row.find_all("td", recursive=False)]
        if (len(cells) == 15 and cells[0] == "TX"
                and re.fullmatch(r"\d{4}(?:0[1-9]|1[0-2])", cells[1])
                and cells[1] >= trade_date.strftime("%Y%m")):
            if cells[1] in contracts:
                return _source("tx", detail="duplicate_contract", **timestamp)
            contracts[cells[1]] = cells
    if not contracts:
        return _source("tx", detail="contract_missing", **timestamp)
    contract = min(contracts)
    cells = contracts[contract]
    open_, high, low, value, volume = map(_number, (*cells[2:6], cells[8]))
    points, change = map(_tx_change_pct, (cells[6], cells[7]))
    if (None in (open_, high, low, value, volume, points, change)
            or not 0 < low <= min(open_, value) <= max(open_, value) <= high
            or volume <= 0 or not volume.is_integer() or cells[9] != "-"):
        return _source("tx", detail="night_close_missing", contract=contract, **timestamp)
    reference = value - points
    if (reference <= 0 or abs(points / reference * 100 - change) > 0.0051
            or (points < 0 < change) or (change < 0 < points)):
        return _source("tx", detail="night_change_mismatch", contract=contract, **timestamp)
    return _source("tx", "ok", contract=contract, value=value, change_pct=change,
                   change_points=points, reference_value=reference, volume=volume, **timestamp)


def _fetch_us(day, previous, now):
    opening = datetime.combine(day, time(9), TAIPEI)
    expected = _previous_trading_day(opening.astimezone(NEW_YORK).date() + timedelta(days=1), US_HOLIDAYS)
    keys = {"sp500": "SP500", "nasdaq": "NASDAQCOM"}
    dates = {
        "expected_trade_date": expected.isoformat() if expected else None,
        "latest_available_trade_date": None,
    }
    if expected is None or previous is None:
        return {key: _source(key, detail="calendar_unavailable", **dates) for key in keys}
    if _us_close(expected) > min(now, opening):
        return {key: _source(key, detail="session_not_complete", **dates) for key in keys}
    prior = _previous_trading_day(expected, US_HOLIDAYS)
    if prior is None:
        return {key: _source(key, detail="calendar_unavailable", **dates) for key in keys}

    if _us_close(expected) < datetime.combine(previous, time(15), TAIPEI):
        results = _fetch_fred(expected, prior, dates)
        return {key: {**item, "status": "stale", "is_stale": True, "detail": "market_closed",
                      "value": None, "change_pct": None} for key, item in results.items()}
    results = _fetch_fred(expected, prior, dates)
    missing = [key for key, result in results.items() if result["status"] != "ok"]
    if missing:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {key: pool.submit(_fetch_us_backup, key, expected, prior, dates) for key in missing}
            for key, future in futures.items():
                backup = future.result()
                if backup["status"] == "ok":
                    backup["primary_detail"] = results[key]["detail"]
                    results[key] = backup
                else:
                    results[key]["backup"] = backup
    return results


def _fetch_fred(expected, prior, dates):
    keys = {"sp500": "SP500", "nasdaq": "NASDAQCOM"}
    try:
        response = requests.get(FRED_URL, params={
            "id": "SP500,NASDAQCOM", "cosd": (prior - timedelta(days=14)).isoformat(),
            "coed": expected.isoformat(),
        }, timeout=4)
        response.raise_for_status()
    except requests.RequestException as exc:
        http = getattr(getattr(exc, "response", None), "status_code", None)
        return {key: _source(key, detail="network_error", http_status=http, **dates) for key in keys}
    observations = {}
    try:
        reader = csv.DictReader(StringIO(response.text))
        if not reader.fieldnames or "observation_date" not in reader.fieldnames:
            raise ValueError("Missing date column")
        for row in reader:
            observed = date.fromisoformat(row["observation_date"])
            if observed in observations:
                raise ValueError("Duplicate FRED date")
            if observed <= expected:
                observations[observed] = row
    except (ValueError, TypeError, KeyError, csv.Error):
        return {key: _source(key, detail="invalid_response", **dates) for key in keys}

    results = {}
    for key, column in keys.items():
        if column not in reader.fieldnames:
            results[key] = _source(key, detail="column_missing", **dates)
            continue
        latest = max((d for d, row in observations.items()
                      if _trading_day(d, US_HOLIDAYS) and (_number(row.get(column)) or 0) > 0), default=None)
        if latest is None:
            results[key] = _source(key, detail="close_missing", **dates)
            continue
        close = _us_close(latest)
        timestamp = {
            **dates, "latest_available_trade_date": latest.isoformat(),
            "market_data_time": close.isoformat(), "trade_date": latest.isoformat(),
        }
        if latest != expected:
            results[key] = _source(key, "stale", detail="source_delayed", **timestamp)
            continue
        base = _number(observations.get(prior, {}).get(column))
        value = _number(observations[latest][column])
        results[key] = (
            _source(key, "ok", value=value, previous_close=base, previous_trade_date=prior.isoformat(),
                    change_pct=round((value / base - 1) * 100, 3), **timestamp)
            if base and base > 0 else _source(key, detail="previous_close_missing", **timestamp)
        )
    return results


def _fetch_us_backup(key, expected, prior, dates):
    """Use daily cash index closes, including the provider's previous close."""
    name = {"sp500": "Cboe SPX 正規收盤", "nasdaq": "Nasdaq Composite 正規收盤"}[key]
    source = _source(key, source=name, **dates)
    try:
        if key == "sp500":
            response = requests.get(CBOE_SPX_URL, timeout=4)
            response.raise_for_status()
            rows = ((row["DATE"], row["SPX"]) for row in csv.DictReader(StringIO(response.text)))
            date_format = "%m/%d/%Y"
        else:
            response = requests.get(NASDAQ_COMP_URL, params={
                "assetclass": "index", "fromdate": (prior - timedelta(days=4)).isoformat(),
                "todate": (expected + timedelta(days=1)).isoformat(),
            }, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36",
                        "Accept": "application/json,text/plain,*/*", "Origin": "https://www.nasdaq.com"}, timeout=4)
            response.raise_for_status()
            payload = response.json()
            if payload["status"]["rCode"] != 200 or payload["data"]["symbol"] != "COMP":
                raise ValueError("Unexpected Nasdaq response")
            rows = ((row["date"], row["close"]) for row in payload["data"]["tradesTable"]["rows"])
            date_format = "%m/%d/%Y"

        observations = {}
        for raw_date, raw_close in rows:
            day = datetime.strptime(raw_date, date_format).date()
            if day not in (expected, prior):
                continue
            close = _number(raw_close)
            if day in observations or not close or close <= 0:
                raise ValueError("Invalid cash close")
            observations[day] = close
    except requests.RequestException as exc:
        http = getattr(getattr(exc, "response", None), "status_code", None)
        return {**source, "detail": "network_error", "http_status": http}
    except (ValueError, TypeError, KeyError, AttributeError, csv.Error):
        return {**source, "detail": "invalid_response"}
    latest = max(observations, default=None)
    if latest:
        source.update(latest_available_trade_date=latest.isoformat(), trade_date=latest.isoformat(),
                      market_data_time=_us_close(latest).isoformat())
    if expected not in observations or prior not in observations:
        return {**source, "detail": "close_missing" if expected not in observations else "previous_close_missing"}
    value, base = observations[expected], observations[prior]
    return {**source, "status": "ok", "value": value, "previous_close": base,
            "previous_trade_date": prior.isoformat(), "change_pct": round((value / base - 1) * 100, 3)}


def _usable_source(item):
    change = item.get("change_pct")
    return item.get("status") == "ok" and not item.get("is_stale", False) and (
        isinstance(change, (int, float)) and isfinite(change)
    )


def assess_risk(sources, medium_drop=MEDIUM_DROP_PCT, high_drop=HIGH_DROP_PCT):
    """下跌幅度使用百分點。以有效當期資料揭露已知風險。"""
    if not 0 < medium_drop < high_drop or not isfinite(high_drop):
        raise ValueError("Expected 0 < medium_drop < high_drop")
    missing = [item["source"] for item in sources.values() if not _usable_source(item)]
    declines = [item for item in sources.values()
                if _usable_source(item) and item["change_pct"] <= -medium_drop]
    reasons = [f"{item['source']} {item['change_pct']:+.2f}%" for item in declines]
    reasons.extend(f"{name}缺少當期已完成行情" for name in missing)
    if len(declines) >= 2 or any(item["change_pct"] <= -high_drop for item in declines):
        return "高", reasons
    if declines:
        return "中", reasons
    if missing:
        return "資料不足", reasons
    return "低", ["各來源跌幅未達觀測門檻"]


def collect_overnight_risk(now):
    now = now.astimezone(TAIPEI)
    day = now.date()
    is_trading_day = _trading_day(day, TW_HOLIDAYS)
    if is_trading_day:
        previous = _previous_trading_day(day, TW_HOLIDAYS)
        # 兩個獨立來源並行，個別失敗照常呈現其他行情。
        with ThreadPoolExecutor(max_workers=2) as pool:
            tx = pool.submit(_fetch_tx, day, previous, now)
            us = pool.submit(_fetch_us, day, previous, now)
            sources = {}
            for future, keys in ((tx, ("tx",)), (us, ("sp500", "nasdaq"))):
                try:
                    result = future.result()
                    sources.update({"tx": result} if keys == ("tx",) else result)
                except (requests.RequestException, ValueError, KeyError, TypeError):
                    sources.update({key: _source(key, detail="source_error") for key in keys})
        level, reasons = assess_risk(sources)
    else:
        detail = "market_closed" if day.year in TW_HOLIDAYS else "calendar_unavailable"
        sources = {key: _source(key, detail=detail) for key in SOURCES}
        level, reasons = "資料不足", ["台股休市" if detail == "market_closed" else "台股交易日曆未涵蓋此日期"]
    return {
        "as_of": {"taipei_time": now.isoformat(timespec="seconds"),
                  "trade_date": day.isoformat() if is_trading_day else None},
        "sources": sources, "risk_level": level, "risk_reasons": reasons, "mode": "shadow",
        "data_completeness": "complete" if all(_usable_source(item) for item in sources.values()) else "incomplete",
    }


def get_overnight_risk():
    global _cached
    with _CACHE_LOCK:
        now = datetime.now(TAIPEI)
        stamp = monotonic()
        # 同一程序一分鐘內共享結果；跨日及收盤邊界重新查詢。
        bucket = (now.date(), now.hour, now.minute)
        if _cached is None or _cached[0] != bucket or stamp - _cached[1] >= 60:
            _cached = (bucket, stamp, collect_overnight_risk(now))
        return _cached[2]


def format_overnight_summary(risk):
    labels = {"tx": "台指期夜盤", "sp500": "S&P 500", "nasdaq": "Nasdaq"}
    incomplete = risk.get("data_completeness") == "incomplete"
    level = risk["risk_level"]
    heading = {"高": "已知高風險", "中": "已知部分風險"}.get(level, level) if incomplete else level
    lines = [f"隔夜市場風險｜{heading}"]
    if incomplete:
        us_missing = any(risk["sources"][key]["status"] != "ok" for key in ("sp500", "nasdaq"))
        lines.append("美股資料不完整" if us_missing else "資料不完整")
    for key, item in risk["sources"].items():
        market_time = item["market_data_time"]
        suffix = datetime.fromisoformat(market_time).astimezone(TAIPEI).strftime("（%m/%d %H:%M 台北）") if market_time else ""
        if key in ("sp500", "nasdaq") and (item["is_stale"] or item.get("detail") == "source_delayed"):
            latest = item.get("latest_available_trade_date")
            expected = item.get("expected_trade_date")
            latest_label = f"{date.fromisoformat(latest):%m/%d}（美東）" if latest else "未知"
            expected_label = f"{date.fromisoformat(expected):%m/%d}（美東）" if expected else "未知"
            suffix = f"\n最後有效資料交易日：{latest_label}｜預期交易日：{expected_label}"
        details = {
            "source_delayed": "資料延遲／待更新", "market_closed": "休市／無本期收盤",
            "network_error": "連線失敗", "source_error": "來源錯誤",
            "session_not_complete": "時段未完成",
        }
        change = f"{item['change_pct']:+.2f}%" if item["status"] == "ok" else details.get(
            item.get("detail"), "資料過期" if item["is_stale"] else "不可用"
        )
        contract = f" TX{item['contract']}" if item.get("contract") else ""
        provider = item["source"].split(" ", 1)[0]
        lines.append(f"{labels[key]}{contract} {change}{suffix}｜{provider}")
    lines.append("開盤風險觀測｜非買賣訊號")
    return "\n".join(lines)
