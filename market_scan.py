from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timezone, timedelta
from typing import Dict, List, Optional
import os
import re
import math
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout, wait
from threading import BoundedSemaphore, Lock
from time import monotonic

import requests
import yfinance as yf
from yfinance import shared as yf_shared

from stock import build_valid_stock_data, display_symbol
from market_quotes import (failure_reason, frame_quote, quote_metadata, quote_result,
                           quote_session, recover_quote)
from overnight_risk import TW_HOLIDAYS, _previous_trading_day, _trading_day
from supabase_db import (
    save_market_top5, get_market_top5, get_market_top5_meta,
    save_ai_recommend_history, get_completed_ai_learning_history,
    get_universe_cache, save_universe_cache
)
from ai import SCORE_VERSION, score_to_stars, trend_label, trade_plan, decision_narrative
from learning_engine import build_learning_profile, learning_adjustment, LEARNING_VERSION
from decision_engine import apply_decision_engine, DECISION_ENGINE_VERSION

TAIPEI_TZ = timezone(timedelta(hours=8))

# v17.4 Stable：單一 Cron、同步完成、批次抓價。
# 可由 Render Environment 調整，不必改程式。
DEFAULT_CANDIDATE_LIMIT = max(20, int(os.getenv("TOP5_CANDIDATE_LIMIT", "60")))
DEFAULT_STORE_COUNT = max(5, int(os.getenv("TOP5_STORE_COUNT", "20")))
MIN_TURNOVER = max(0, int(os.getenv("TOP5_MIN_TURNOVER", "100000000")))
YF_PERIOD = os.getenv("TOP5_YF_PERIOD", "3mo")
YF_TIMEOUT = max(1, min(4, int(os.getenv("TOP5_YF_TIMEOUT", "4"))))
CHART_WORKERS = 4
FALLBACK_LIMIT = 16
QUOTE_SECONDS = 24
BATCH_SECONDS = 12
SCAN_READ_SECONDS = 27
UNIVERSE_SECONDS = 8
UNIVERSE_CACHE_DAYS = 7
# A dated but truncated feed must not certify an entire market.
MIN_VALID_UNIVERSE_ROWS = 100
UNIVERSE_MARKETS = {"twse": "TWSE", "tpex": "TPEx"}
_UNIVERSE_POOLS = {key: ThreadPoolExecutor(max_workers=2) for key in ("twse", "tpex")}
_UNIVERSE_SLOTS = {key: BoundedSemaphore(2) for key in _UNIVERSE_POOLS}
_INPUT_POOL = ThreadPoolExecutor(max_workers=3)
_INPUT_SLOTS = BoundedSemaphore(3)
_BATCH_LOCK = Lock()
_QUOTE_POOL = ThreadPoolExecutor(max_workers=CHART_WORKERS + 1)
_QUOTE_SLOTS = BoundedSemaphore(CHART_WORKERS + 1)


TOP5_ALLOWED_DECISIONS = {"🟢 可分批布局", "🔵 突破確認後布局"}


def _top5_entry_filter(data: Dict, diagnostics: Optional[Dict] = None) -> tuple[bool, str]:
    """v20.6 Top5 硬門檻：只有目前具備進場條件的股票才可入選。"""
    plan = data.get("trade_plan") or {}
    decision = str(plan.get("decision") or data.get("decision") or "").strip()
    rr = float(plan.get("rr", data.get("rr", 0)) or 0)
    entry_low = float(plan.get("entry_low", data.get("entry_low", 0)) or 0)
    entry_high = float(plan.get("entry_high", data.get("entry_high", 0)) or 0)
    stop_loss = float(data.get("stop_loss", 0) or 0)

    reasons = [
        (decision not in TOP5_ALLOWED_DECISIONS, "decision", f"決策排除：{decision or '無明確進場決策'}"),
        (rr < 1.0, "rr", f"風險報酬比不足：{rr:.2f}"),
        (entry_low <= 0 or entry_high < entry_low, "entry", "買點區間無效"),
        (stop_loss <= 0 or stop_loss >= entry_low, "stop_loss", "停損位置無效"),
    ]
    if diagnostics is not None:
        diagnostics["decision_types"][decision or "無明確進場決策"] += 1
    if reason := _record_exclusions(diagnostics, reasons):
        return False, reason
    return True, "符合進場條件"


def _record_exclusions(diagnostics: Optional[Dict], checks: list) -> str:
    hits = [(key, message) for excluded, key, message in checks if excluded]
    if hits and diagnostics is not None:
        diagnostics["primary_exclusions"][hits[0][0]] += 1
        diagnostics["all_exclusions"].update(key for key, _ in hits)
    return hits[0][1] if hits else ""


def today_taipei() -> str:
    return datetime.now(TAIPEI_TZ).strftime("%Y-%m-%d")


def _to_number(value) -> float:
    text = str(value or "").replace(",", "").replace("--", "").strip()
    if not text:
        return 0.0
    try:
        return float(text)
    except Exception:
        return 0.0


def _is_common_stock(code: str, name: str = "") -> bool:
    code = str(code or "").strip()
    name = str(name or "").strip()
    if not re.fullmatch(r"\d{4}", code):
        return False
    bad_words = ["ETF", "ETN", "權證", "牛", "熊", "購", "售", "特", "受益", "指數"]
    return not any(word in name.upper() for word in bad_words)


def _market_amount(value):
    """Validate the numeric fields used for candidate ranking and volume."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(str(value).replace(",", "").strip())
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 and number.is_integer() else None


def _live_universe_complete(meta, expected):
    if expected is None:
        return False
    statuses = meta.get("source_fetch_status", {})
    dates = meta.get("source_trade_dates", {})
    counts = meta.get("source_valid_stock_counts", {})
    return all(statuses.get(key) == "ok" and dates.get(key) == expected.isoformat()
               and counts.get(key, 0) >= MIN_VALID_UNIVERSE_ROWS for key in UNIVERSE_MARKETS)


def _record_invalid_market_row(diagnostics, reason):
    diagnostics["invalid_row_count"] = diagnostics.get("invalid_row_count", 0) + 1
    diagnostics.setdefault("invalid_sample_reason", reason)


def _too_many_invalid_market_rows(valid_count, invalid_count):
    # At most 1% of identifiable common-stock rows may be invalid.
    return invalid_count * 100 > valid_count + invalid_count


def _finish_market_rows(key, rows, status, errors, invalid, schema_error=False):
    if errors is not None:
        errors.update(invalid)
    if status is not None and (schema_error or _too_many_invalid_market_rows(
            len({row["symbol"] for row in rows}), invalid.get("invalid_row_count", 0))):
        status[key] = "invalid_response"
    if schema_error and errors is not None:
        errors[key] = "missing_required_fields"


def fetch_twse_quotes(raw_counts: Optional[Counter] = None, source_status: Optional[Dict] = None,
                      expected=None, source_dates=None, *, source_errors=None, timeout=3) -> List[Dict]:
    if source_status is not None:
        source_status["twse"] = "error"
    url = "https://www.twse.com.tw/exchangeReport/MI_INDEX"
    params = {"response": "json", "type": "ALLBUT0999"}
    if expected:
        params["date"] = expected.strftime("%Y%m%d")
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        response = requests.get(url, params=params, headers=headers, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        if source_errors is not None:
            source_errors["twse"] = failure_reason(exc)
        return []

    if not isinstance(payload, dict):
        return []
    if str(payload.get("stat", "")).strip() == "很抱歉，沒有符合條件的資料!":
        if source_status is not None:
            source_status["twse"] = "empty"
        return []
    actual = _exchange_trade_date(payload.get("date"))
    if source_dates is not None:
        source_dates["twse"] = actual.isoformat() if actual else None
    if expected and actual != expected:
        if source_status is not None:
            source_status["twse"] = "stale" if actual else "date_unverified"
        return []
    tables = payload.get("tables")
    if not isinstance(tables, list):
        return []
    if source_status is not None:
        source_status["twse"] = "empty" if not tables else "error"
    rows: List[Dict] = []
    invalid = {}
    schema_error = False
    for table in tables:
        if not isinstance(table, dict):
            continue
        fields = table.get("fields") or []
        data_rows = table.get("data") or []
        if not isinstance(fields, list) or not {"證券代號", "證券名稱"}.issubset(fields):
            continue
        if not {"成交金額", "成交股數"}.issubset(fields) or not isinstance(data_rows, list):
            schema_error = True
            continue
        if source_status is not None and source_status["twse"] != "ok":
            source_status["twse"] = "ok" if data_rows else "empty"
        if raw_counts is not None:
            raw_counts["twse"] += len(data_rows)
        idx_code, idx_name, idx_value, idx_volume = (
            fields.index(field) for field in ("證券代號", "證券名稱", "成交金額", "成交股數")
        )
        for row in data_rows:
            if not isinstance(row, list) or len(row) <= idx_code:
                continue
            code = str(row[idx_code] or "").strip()
            name = str(row[idx_name] or "").strip() if len(row) > idx_name else ""
            if not _is_common_stock(code, name):
                continue
            turnover = _market_amount(row[idx_value]) if len(row) > idx_value else None
            volume = _market_amount(row[idx_volume]) if len(row) > idx_volume else None
            if not name or turnover is None or volume is None:
                _record_invalid_market_row(invalid, "invalid_required_fields")
                continue
            rows.append({"symbol": code, "name": name, "market": "TWSE",
                         "turnover": turnover, "volume": volume})
    _finish_market_rows("twse", rows, source_status, source_errors, invalid, schema_error)
    return rows


def _exchange_trade_date(value):
    raw = str(value or "")
    if not re.fullmatch(r"\d{7,8}", raw):
        return None
    try:
        year = int(raw[:-4]) + (1911 if len(raw) == 7 else 0)
        return date(year, int(raw[-4:-2]), int(raw[-2:]))
    except ValueError:
        return None


def fetch_tpex_quotes(raw_counts: Optional[Counter] = None, source_status: Optional[Dict] = None,
                      expected=None, source_dates=None, *, source_errors=None, timeout=3) -> List[Dict]:
    if source_status is not None:
        source_status["tpex"] = "error"
    url = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
    headers = {"User-Agent": "Mozilla/5.0"}
    try:
        response = requests.get(url, headers=headers, timeout=timeout)
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError) as exc:
        if source_errors is not None:
            source_errors["tpex"] = failure_reason(exc)
        return []

    if not isinstance(payload, list):
        return []
    invalid = {}
    if expected and payload:
        by_date = {}
        for item in payload:
            if isinstance(item, dict):
                observed = _exchange_trade_date(item.get("Date"))
                if observed and observed <= expected:
                    by_date.setdefault(observed, []).append(item)
                elif observed is None and _is_common_stock(
                        item.get("SecuritiesCompanyCode") or item.get("代號"),
                        item.get("CompanyName") or item.get("名稱")):
                    _record_invalid_market_row(invalid, "invalid_trade_date")
        actual = max(by_date, default=None)
        if source_dates is not None:
            source_dates["tpex"] = actual.isoformat() if actual else None
        if actual != expected:
            if source_errors is not None:
                source_errors.update(invalid)
            if source_status is not None:
                source_status["tpex"] = "stale" if actual else "date_unverified"
            return []
        payload = by_date[expected]
    if source_status is not None:
        source_status["tpex"] = "ok" if payload else "empty"
    if raw_counts is not None:
        raw_counts["tpex"] += len(payload)
    rows: List[Dict] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        code = str(item.get("SecuritiesCompanyCode") or item.get("代號") or "").strip()
        name = str(item.get("CompanyName") or item.get("名稱") or "").strip()
        if not _is_common_stock(code, name):
            continue
        turnover = _market_amount(item.get("TransactionAmount", item.get("成交金額")))
        volume = _market_amount(item.get("TradingShares", item.get("成交股數")))
        if not name or turnover is None or volume is None:
            _record_invalid_market_row(invalid, "invalid_required_fields")
            continue
        rows.append({"symbol": code, "name": name, "market": "TPEx",
                     "turnover": turnover, "volume": volume})
    _finish_market_rows("tpex", rows, source_status, source_errors, invalid)
    return rows


def _fetch_universe_source(key, fetch, expected, deadline, attempts):
    for _ in range(2):
        started = monotonic()
        remaining = deadline - started
        if remaining <= 0:
            break
        counts, status, dates, errors = Counter(), {}, {}, {}
        rows = fetch(counts, status, expected, dates, source_errors=errors,
                     timeout=(min(2, remaining / 2), min(3, remaining / 2)))
        outcome = status.get(key, "error")
        if outcome == "ok" and not rows:
            outcome = "no_common_stocks"
        reason = errors.get(key) or (None if outcome == "ok" else outcome)
        attempts.append({"status": outcome, "reason": reason, "trade_date": dates.get(key),
                         "elapsed_seconds": round(monotonic()-started, 3),
                         "invalid_row_count": errors.get("invalid_row_count", 0),
                         "invalid_sample_reason": errors.get("invalid_sample_reason")})
        if reason not in {"Timeout", "ConnectTimeout", "ReadTimeout", "ConnectionError",
                          "http_429", "http_500", "http_502", "http_503", "http_504"}:
            break
    if not attempts:
        return [], 0, "deadline_exceeded", None
    return rows, counts[key], outcome, dates.get(key)


def get_market_universe(diagnostics: Optional[Dict] = None, expected=None, *, deadline=None) -> List[Dict]:
    started = monotonic()
    deadline = min(deadline or started + UNIVERSE_SECONDS, started + UNIVERSE_SECONDS)
    raw_counts, source_status, source_dates = Counter(), {}, {}
    attempts = {"twse": [], "tpex": []}
    sources = {"twse": fetch_twse_quotes, "tpex": fetch_tpex_quotes}
    jobs = {
        key: _submit_job(_UNIVERSE_POOLS[key], _UNIVERSE_SLOTS[key], _fetch_universe_source,
                         key, fetch, expected, deadline, attempts[key])
        for key, fetch in sources.items()
    }
    wait([job for job in jobs.values() if job], timeout=max(0, deadline - monotonic()))
    rows = []
    source_elapsed = {}
    valid_counts = dict.fromkeys(UNIVERSE_MARKETS, 0)
    for key, job in jobs.items():
        source_dates[key] = None
        source_elapsed[key] = round(monotonic() - started, 3) if job else 0
        if not job or not job.done():
            source_status[key] = "deadline_exceeded" if job else "worker_busy"
            if job:
                job.cancel()
            continue
        try:
            found, raw_counts[key], source_status[key], source_dates[key] = job.result()
            valid = []
            for row in found:
                if (not isinstance(row, dict) or row.get("market") != UNIVERSE_MARKETS[key]
                        or not row.get("name") or not _is_common_stock(row.get("symbol"), row["name"])):
                    continue
                turnover = _market_amount(row.get("turnover"))
                volume = _market_amount(row.get("volume"))
                if turnover is not None and volume is not None:
                    valid.append({**row, "turnover": turnover, "volume": volume})
            if len(valid) != len(found):
                source_status[key] = "invalid_response"
            valid_counts[key] = len({row["symbol"] for row in valid})
            rows.extend(valid)
            source_elapsed[key] = round(sum(a["elapsed_seconds"] for a in attempts[key]), 3)
        except Exception as exc:
            source_status[key] = "error"
            attempts[key].append({"status": "error", "reason": failure_reason(exc)})
    counts = Counter(invalid_or_duplicate=0, turnover_excluded=0)
    seen = set()
    clean: List[Dict] = []
    for row in rows:
        code = display_symbol(row.get("symbol", ""))
        if not code or code in seen:
            counts["invalid_or_duplicate"] += 1
            continue
        if row.get("turnover", 0) < MIN_TURNOVER:
            counts["turnover_excluded"] += 1
            continue
        seen.add(code)
        row["symbol"] = code
        clean.append(row)
    if diagnostics is not None:
        raw_count = sum(raw_counts.values())
        diagnostics["universe"] = {
            "raw_count": raw_count,
            "non_common_or_malformed": raw_count - len(rows),
            **counts,
            "count": len(clean),
            "min_turnover": MIN_TURNOVER,
            "source_fetch_status": source_status,
            "source_trade_dates": source_dates,
            "source_attempts": {key: list(items) for key, items in attempts.items()},
            "source_elapsed_seconds": source_elapsed,
            "elapsed_seconds": round(monotonic() - started, 3),
            "source_valid_stock_counts": valid_counts,
            "minimum_valid_stocks_per_market": MIN_VALID_UNIVERSE_ROWS,
        }
        diagnostics["universe"]["complete_live"] = _live_universe_complete(diagnostics["universe"], expected)
    return sorted(clean, key=lambda item: item.get("turnover", 0), reverse=True)


def _yf_ticker(row: Dict) -> str:
    """上市使用 .TW，上櫃使用 .TWO。"""
    suffix = ".TWO" if str(row.get("market", "")).upper() == "TPEX" else ".TW"
    return f"{row['symbol']}{suffix}"


def _scan_universe(expected, deadline):
    diagnostics = {}
    return get_market_universe(diagnostics, expected, deadline=deadline), diagnostics


def _cached_candidates(cache, expected, current, missing):
    """Older membership is only a preview input. Historical turnover stays in the cache."""
    if not expected or not cache or cache.get("complete") is not True:
        return [], None
    try:
        trade_day = date.fromisoformat(cache["trade_date"])
    except (ValueError, KeyError, TypeError):
        return [], None
    age = (expected - trade_day).days
    meta = {"trade_date": trade_day.isoformat(), "age_days": age,
            "expires_after_trade_date": (trade_day + timedelta(days=UNIVERSE_CACHE_DAYS)).isoformat(),
            "sources": cache.get("sources"), "count": 0, "usable": 0 <= age <= UNIVERSE_CACHE_DAYS}
    if cache.get("sources") != dict.fromkeys(UNIVERSE_MARKETS, trade_day.isoformat()):
        return [], {**meta, "usable": False, "reason": "source_date_mismatch"}
    if not meta["usable"]:
        return [], meta
    seen = {row["symbol"] for row in current}
    rows = []
    for row in cache.get("candidates", []):
        if not isinstance(row, dict) or not row.get("name") or not _is_common_stock(row.get("symbol"), row["name"]):
            continue
        if row.get("market") not in UNIVERSE_MARKETS.values() or row["market"].lower() not in missing or row["symbol"] in seen:
            continue
        seen.add(row["symbol"])
        rows.append({"symbol": row["symbol"], "name": row["name"], "market": row["market"],
                     "turnover": 0, "volume": 0, "universe_origin": "cache",
                     "universe_trade_date": trade_day.isoformat()})
    return rows, {**meta, "count": len(rows)}



def _submit_job(pool, slots, fn, *args):
    if not slots.acquire(blocking=False):
        return None
    try:
        future = pool.submit(fn, *args)
    except BaseException:
        slots.release()
        raise
    future.add_done_callback(lambda _: slots.release())
    return future


def _batch_download(candidates):
    # yfinance 0.2.x keeps shared batch state. Prevent overlapping downloads.
    with _BATCH_LOCK:
        frame = yf.download(
            tickers=[_yf_ticker(row) for row in candidates], period=YF_PERIOD,
            interval="1d", group_by="ticker", auto_adjust=False, progress=False,
            threads=CHART_WORKERS, timeout=YF_TIMEOUT,
        )
        # The pinned yfinance version logs and suppresses per-ticker failures.
        if frame is not None:
            frame.attrs["quote_errors"] = {}
            for ticker, raw in yf_shared._ERRORS.copy().items():
                exception = re.match(r"([A-Za-z_][A-Za-z_0-9]*)\(", raw)
                http = re.search(r"HTTP(?: Error)?\s+(\d{3})\b", raw, flags=re.I)
                frame.attrs["quote_errors"][ticker] = (
                    f"http_{http[1]}" if http else exception[1] if exception else "download_error")
        return frame


def _load_scan_quotes(candidates, expected, session, deadline):
    started = monotonic()
    deadline = min(deadline, started + QUOTE_SECONDS)
    tickers = [_yf_ticker(row) for row in candidates]
    batch = None
    batch_error = None
    future = _submit_job(_QUOTE_POOL, _QUOTE_SLOTS, _batch_download, candidates) if candidates and expected else None
    if future:
        try:
            batch = future.result(timeout=min(BATCH_SECONDS, max(0, deadline - monotonic())))
        except Exception as exc:
            batch_error = failure_reason(exc)
            future.cancel()
    elif tickers:
        batch_error = "worker_busy" if expected else "calendar_unavailable"
    per_ticker_errors = getattr(batch, "attrs", {}).get("quote_errors", {})
    attempts = {
        ticker: [quote_result("yfinance", expected, session, reason=batch_error or per_ticker_errors[ticker])
                 if batch_error or ticker in per_ticker_errors else frame_quote(batch, ticker, expected, session)]
        for ticker in tickers
    }
    missing = [ticker for ticker in tickers if not attempts[ticker][0]["valid"]]
    recovered = set()
    attempted = set()
    if expected:
        for offset in range(0, min(FALLBACK_LIMIT, len(missing)), CHART_WORKERS):
            if monotonic() >= deadline:
                break
            workers = {}
            for ticker in missing[offset:min(offset + CHART_WORKERS, FALLBACK_LIMIT)]:
                future = _submit_job(_QUOTE_POOL, _QUOTE_SLOTS, recover_quote,
                                     ticker, expected, session, deadline, YF_PERIOD)
                if future:
                    workers[future] = ticker
                    attempted.add(ticker)
            done, pending = wait(workers, timeout=max(0, deadline - monotonic()))
            for future in done:
                ticker = workers[future]
                try:
                    attempts[ticker].extend(future.result())
                except Exception as exc:
                    attempts[ticker].append(quote_result("fallback", expected, session, reason=failure_reason(exc)))
                if attempts[ticker][-1]["valid"]:
                    recovered.add(ticker)
            for future in pending:
                future.cancel()
                attempts[workers[future]].append(quote_result(
                    "fallback", expected, session, reason="deadline_exceeded"))
    counts = Counter(batch_success=len(tickers) - len(missing), batch_failure=len(missing),
                     fallback_success=len(recovered), fallback_failure=len(attempted - recovered),
                     fallback_not_attempted=len(missing) - len(attempted))
    return batch, attempts, counts, round(monotonic() - started, 3)


def _extract_yf_taiex_history(frame) -> tuple[List[float], List[str]]:
    """Return aligned TAIEX close/date lists from yfinance output."""
    if frame is None or getattr(frame, "empty", True):
        return [], []
    try:
        closes_series = None
        columns = getattr(frame, "columns", None)
        if getattr(columns, "nlevels", 1) > 1:
            for key in [("Close", "^TWII"), ("^TWII", "Close")]:
                try:
                    closes_series = frame[key]
                    break
                except Exception:
                    pass
        else:
            try:
                closes_series = frame["Close"]
            except Exception:
                closes_series = None
        if closes_series is None:
            return [], []
        values, dates = [], []
        for idx, value in closes_series.items():
            try:
                value = float(value)
                if not math.isfinite(value) or value <= 0:
                    continue
                dt = idx.to_pydatetime() if hasattr(idx, "to_pydatetime") else idx
                if not isinstance(dt, datetime):
                    return [], []
                if dt.tzinfo:
                    dt = dt.astimezone(TAIPEI_TZ)
                date_text = dt.date().isoformat()
                values.append(value)
                dates.append(date_text)
            except Exception:
                continue
        return values, dates
    except Exception:
        return [], []


def _month_starts_back(months: int = 6) -> List[datetime]:
    now = datetime.now(TAIPEI_TZ)
    year, month = now.year, now.month
    out = []
    for offset in range(max(1, months)):
        m = month - offset
        y = year
        while m <= 0:
            m += 12
            y -= 1
        out.append(datetime(y, m, 1, tzinfo=TAIPEI_TZ))
    return out


def _roc_date_to_iso(value: str) -> str:
    """TWSE history uses ROC dates such as 115/08/28."""
    text = str(value or "").strip()
    parts = re.split(r"[/.-]", text)
    if len(parts) != 3:
        return text
    try:
        year, month, day = (int(x) for x in parts)
        if year < 1911:
            year += 1911
        return f"{year:04d}-{month:02d}-{day:02d}"
    except Exception:
        return text


def _fetch_taiex_from_twse(months: int = 6) -> tuple[List[float], List[str], str]:
    """Official TWSE monthly TAIEX history fallback when Yahoo returns no data."""
    rows_by_date: Dict[str, float] = {}
    errors: List[str] = []
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; StockAI/21.0.1)",
        "Accept": "application/json,text/plain,*/*",
    }
    for month_start in _month_starts_back(months):
        date_param = month_start.strftime("%Y%m01")
        url = "https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST"
        try:
            resp = requests.get(
                url,
                params={"date": date_param, "response": "json"},
                headers=headers,
                timeout=min(YF_TIMEOUT, 3),
            )
            resp.raise_for_status()
            payload = resp.json()
            fields = [str(x) for x in (payload.get("fields") or [])]
            data = payload.get("data") or []
            # Standard fields: 日期 / 開盤指數 / 最高指數 / 最低指數 / 收盤指數
            close_idx = next((i for i, name in enumerate(fields) if "收盤" in name), 4 if len(fields) > 4 else -1)
            date_idx = next((i for i, name in enumerate(fields) if "日期" in name), 0)
            if close_idx < 0:
                errors.append(f"{date_param}:close-field-missing")
                continue
            for row in data:
                try:
                    iso_date = _roc_date_to_iso(row[date_idx])
                    close = _to_number(row[close_idx])
                    if iso_date and close > 0:
                        rows_by_date[iso_date] = close
                except Exception:
                    continue
        except Exception as exc:
            errors.append(f"{date_param}:{type(exc).__name__}")
    dates = sorted(rows_by_date)
    closes = [rows_by_date[d] for d in dates]
    return closes, dates, ";".join(errors[-3:])


def _closed_taiex(closes, dates, expected):
    by_day = {}
    try:
        for close, stamp in zip(closes, dates, strict=True):
            day = date.fromisoformat(stamp)
            if expected is None or day > expected or day.weekday() >= 5:
                continue
            if day.year in TW_HOLIDAYS and not _trading_day(day, TW_HOLIDAYS):
                continue
            if day in by_day or not math.isfinite(close) or close <= 0:
                return [], []
            by_day[day] = close
    except (ValueError, TypeError):
        return [], []
    days = sorted(by_day)
    return [by_day[day] for day in days], [day.isoformat() for day in days]


def _taiex_ready(dates, expected):
    if not expected or len(dates) < 60 or dates[-1] != expected.isoformat():
        return False
    cursor = expected
    for stamp in reversed(dates[-60:]):
        if cursor is None:
            break
        if stamp != cursor.isoformat():
            return False
        cursor = _previous_trading_day(cursor, TW_HOLIDAYS)
    return True


def detect_market_regime(expected=None) -> Dict:
    """TAIEX regime on completed trading sessions."""
    if expected is None:
        expected, _ = quote_session()
    closes: List[float] = []
    dates: List[str] = []
    source = ""
    source_notes: List[str] = []

    # 1) Existing Yahoo batch path.
    try:
        if not _BATCH_LOCK.acquire(blocking=False):
            raise FutureTimeout
        try:
            frame = yf.download(
                tickers="^TWII", period="1y", interval="1d", auto_adjust=False,
                progress=False, threads=False, timeout=min(YF_TIMEOUT, 3),
            )
        finally:
            _BATCH_LOCK.release()
        closes, dates = _closed_taiex(*_extract_yf_taiex_history(frame), expected)
        if closes:
            source = "yfinance.download"
        else:
            source_notes.append("yfinance.download=0")
    except Exception as exc:
        source_notes.append(f"yfinance.download={type(exc).__name__}")

    # 2) Yahoo's alternate history path. Some Render/Yahoo combinations fail only on download().
    if not _taiex_ready(dates, expected):
        try:
            frame = yf.Ticker("^TWII").history(period="1y", interval="1d", auto_adjust=False, timeout=3)
            alt_closes, alt_dates = _closed_taiex(*_extract_yf_taiex_history(frame), expected)
            if _taiex_ready(alt_dates, expected) or (alt_dates[-1:] >= dates[-1:] and len(alt_closes) > len(closes)):
                closes, dates = alt_closes, alt_dates
                source = "yfinance.Ticker.history"
            if not alt_closes:
                source_notes.append("Ticker.history=0")
        except Exception as exc:
            source_notes.append(f"Ticker.history={type(exc).__name__}")

    # 3) Official TWSE monthly history. This also naturally handles weekends/holidays by
    #    ending on the latest available trading date rather than requiring today's date.
    if not _taiex_ready(dates, expected):
        twse_closes, twse_dates, twse_error = _fetch_taiex_from_twse(months=6)
        twse_closes, twse_dates = _closed_taiex(twse_closes, twse_dates, expected)
        if _taiex_ready(twse_dates, expected) or (twse_dates[-1:] >= dates[-1:] and len(twse_closes) > len(closes)):
            closes, dates = twse_closes, twse_dates
            source = "TWSE.MI_5MINS_HIST"
        if twse_error:
            source_notes.append(f"TWSE:{twse_error}")

    if not _taiex_ready(dates, expected):
        return {
            "regime": "UNKNOWN",
            "reason": f"TAIEX資料不足或未更新({len(closes)}日)",
            "expected_trade_date": expected.isoformat() if expected else None,
            "close": round(float(closes[-1]), 2) if closes else 0,
            "market_data_date": dates[-1] if dates else None,
            "source": source or "NONE",
            "source_notes": source_notes,
        }

    close = float(closes[-1])
    ma20 = sum(closes[-20:]) / 20
    ma60 = sum(closes[-60:]) / 60
    ret5 = (close / closes[-6] - 1) * 100 if len(closes) >= 6 and closes[-6] else 0.0
    if close > ma20 > ma60 and ret5 > -1.0:
        regime = "BULL"
    elif close < ma20 < ma60 and ret5 < 1.0:
        regime = "BEAR"
    else:
        regime = "NEUTRAL"

    market_data_date = dates[-1] if dates else None
    reason = (
        f"TAIEX {close:.2f} / MA20 {ma20:.2f} / MA60 {ma60:.2f} / "
        f"5D {ret5:+.2f}% / 資料日 {market_data_date or 'N/A'}"
    )
    return {
        "regime": regime,
        "reason": reason,
        "close": round(close, 2),
        "ma20": round(ma20, 2),
        "ma60": round(ma60, 2),
        "return_5d": round(ret5, 3),
        "market_data_date": market_data_date,
        "source": source or "UNKNOWN",
        "history_days": len(closes),
        "source_notes": source_notes,
    }

def scan_market_top5(limit: int = DEFAULT_CANDIDATE_LIMIT, save: bool = True, *, force: bool = False,
                     scan_date: str = None) -> Dict:
    """從高成交值候選池批次抓歷史行情，產生 Top5。"""
    scan_date = scan_date or today_taipei()
    requested_limit = max(5, min(int(limit or DEFAULT_CANDIDATE_LIMIT), 150))
    diagnostics = {
        "primary_exclusions": Counter(),
        "all_exclusions": Counter(),
        "decision_types": Counter(),
    }
    expected, session = quote_session()
    deadline = monotonic() + SCAN_READ_SECONDS
    learning_future = _submit_job(_INPUT_POOL, _INPUT_SLOTS, get_completed_ai_learning_history, 2000)
    regime_future = _submit_job(_INPUT_POOL, _INPUT_SLOTS, detect_market_regime, expected)
    input_errors = {}

    def read_input(future, key, default, timeout_at):
        if future is None:
            input_errors[key] = "worker_busy"
            return default
        try:
            return future.result(timeout=max(0, timeout_at - monotonic()))
        except Exception as exc:
            future.cancel()
            input_errors[key] = failure_reason(exc)
            return default

    universe, universe_info = _scan_universe(expected, deadline)
    diagnostics.update(universe_info)
    universe_meta = diagnostics["universe"]
    source_status = universe_meta["source_fetch_status"]
    live_complete = _live_universe_complete(universe_meta, expected)
    universe_meta["complete_live"] = live_complete
    universe_meta["cache_written"] = False
    if live_complete and universe and save:
        try:
            # Keep sufficient depth for either market without increasing the scan limit.
            cache_rows = [{key: row[key] for key in ("symbol", "name", "market")} for market in UNIVERSE_MARKETS.values()
                          for row in [item for item in universe if item["market"] == market][:150]]
            save_universe_cache(expected.isoformat(), cache_rows, universe_meta["source_trade_dates"])
            universe_meta["cache_written"] = True
        except Exception as exc:
            universe_meta["cache_write_error"] = failure_reason(exc)
    elif not live_complete and expected:
        try:
            cache = get_universe_cache(expected.isoformat())
            backup, cache_meta = _cached_candidates(
                cache, expected, universe, {key for key in UNIVERSE_MARKETS if source_status.get(key) != "ok"
                 or universe_meta.get("source_trade_dates", {}).get(key) != expected.isoformat()
                 or universe_meta.get("source_valid_stock_counts", {}).get(key, 0) < MIN_VALID_UNIVERSE_ROWS})
            universe_meta["cache"] = cache_meta
            if not save:
                universe.extend(backup)
        except Exception as exc:
            universe_meta["cache_read_error"] = failure_reason(exc)
    candidates = universe[:requested_limit]
    rows: List[Dict] = []
    batch, attempts, quotes, quote_elapsed = _load_scan_quotes(candidates, expected, session, deadline)
    learning_rows = read_input(learning_future, "learning_history", [], deadline)
    learning_profile = build_learning_profile(learning_rows)
    regime_info = read_input(regime_future, "market_regime", {}, deadline)
    batch_is_empty = not quotes["batch_success"]
    missing_fields = Counter()
    source_counts = Counter()
    failed_count = 0

    for quote in candidates:
        code = quote["symbol"]
        ticker = _yf_ticker(quote)
        result = attempts[ticker][-1]
        data = build_valid_stock_data(ticker, result)
        if not data:
            failed_count += 1
            reason = ("technical_data_insufficient" if any(item["trade_date"] for item in attempts[ticker])
                      else "no_quotes")
            _record_exclusions(diagnostics, [(True, reason, reason)])
            if reason == "no_quotes":
                missing_fields.update(("open", "high", "low", "close", "volume"))
            continue
        source_counts[result["source"]] += 1

        price = float(data.get("price", 0) or 0)
        change_pct = float(data.get("change_pct", 0) or 0)
        five_pct = float(data.get("five_pct", 0) or 0)
        effective_volume = float(data.get("volume", 0) or quote.get("volume", 0) or 0)

        if _record_exclusions(diagnostics, [
            (price <= 0, "price", "price"),
            (change_pct <= -6, "daily_change", "daily_change"),
            (five_pct <= -12, "five_day_change", "five_day_change"),
            (bool(effective_volume) and effective_volume < 300_000, "volume", "volume"),
        ]):
            continue

        data["name"] = quote.get("name") or data.get("name", "")
        data["title"] = f"{code} {data['name']}" if data.get("name") else code
        data["market"] = quote.get("market", "")
        data["turnover"] = quote.get("turnover", 0)
        data["universe_origin"] = quote.get("universe_origin", "live")
        data["universe_trade_date"] = quote.get("universe_trade_date", expected.isoformat() if expected else None)
        data["scan_date"] = scan_date
        data["market_regime"] = regime_info.get("regime", "UNKNOWN")
        data["market_regime_reason"] = regime_info.get("reason", "")

        # v21.1：Dual Learning Engine（Decision + Factor）先做 Shadow；雙 Gate 通過才套用正式校正。
        learning = learning_adjustment(data, learning_profile)
        data.update(learning)
        data["score"] = learning["learned_score"]
        data["stars"] = score_to_stars(data["score"])
        data["trend"] = trend_label(data["score"])
        data["trade_plan"] = trade_plan(data)
        data.update(data["trade_plan"])
        data["decision_narrative"] = decision_narrative(data)
        decision_result = apply_decision_engine(data)
        data.update(decision_result)
        data["score"] = decision_result["final_score"]
        data["stars"] = score_to_stars(data["score"])
        data["trend"] = trend_label(data["score"])
        eligible, filter_reason = _top5_entry_filter(data, diagnostics)
        data["top5_eligible"] = eligible
        data["top5_filter_reason"] = filter_reason
        rows.append(data)

    rows.sort(key=lambda item: (item.get("final_score", item.get("score", 0)), item.get("turnover", 0)), reverse=True)
    eligible_rows = [item for item in rows if item.get("top5_eligible")]
    excluded_rows = [item for item in rows if not item.get("top5_eligible")]
    stored_rows = eligible_rows[:DEFAULT_STORE_COUNT]
    complete = not failed_count and not input_errors and live_complete
    # Publish only a complete scan. A partial result can still be inspected in preview.
    publish = save and complete and session != "session_not_complete"
    saved_count = 0
    status = "ok" if complete and (not save or publish) else "insufficient_data"
    write_error = None
    if publish:
        try:
            saved_count = save_market_top5(scan_date, stored_rows, force=force)
        except Exception as exc:
            status = "snapshot_write_error"
            write_error = failure_reason(exc)
        else:
            if saved_count is None:
                status = "already_locked"
                stored_rows = get_market_top5(scan_date, limit=5)
    snapshot_written = publish and status == "ok"
    history_result = (save_ai_recommend_history(scan_date, stored_rows, limit=5)
                      if snapshot_written else {"saved_count": 0})
    diagnostics.update({
        "candidate_count": len(candidates),
        "outside_candidate_limit": len(universe) - len(candidates),
        "quotes": quotes,
        "quote_elapsed_seconds": quote_elapsed,
        "scan_input_errors": input_errors,
        "quote_sources": source_counts,
        "quote_attempts": {ticker: list(map(quote_metadata, tried)) for ticker, tried in attempts.items()},
        "expected_trade_date": expected.isoformat() if expected else None,
        "quote_session": session,
        "snapshot_written": snapshot_written,
        "snapshot_write_error": write_error,
        "missing_quote_fields": missing_fields,
        "technical_data_insufficient_count": (
            diagnostics["primary_exclusions"]["no_quotes"]
            + diagnostics["primary_exclusions"]["technical_data_insufficient"]
        ),
        "scored_count": len(rows),
        "eligible_count": len(eligible_rows),
    })

    return {
        "status": status,
        "scan_date": scan_date,
        "diagnostics": diagnostics,
        "universe_count": len(universe),
        "candidate_count": len(candidates),
        "scored_count": len(rows),
        "eligible_count": len(stored_rows) if status == "already_locked" else len(eligible_rows),
        "excluded_count": len(excluded_rows),
        "saved_count": saved_count or 0,
        "history_saved_count": history_result.get("saved_count", 0),
        "history_error": history_result.get("error"),
        "history_warning": history_result.get("warning"),
        "learning_version": LEARNING_VERSION,
        "learning_ready": learning_profile.get("ready", False),
        "learning_sample_count": (learning_profile.get("overall") or {}).get("count", 0),
        "learning_min_samples": learning_profile.get("auto_apply_min_samples"),
        "learning_shadow_min_samples": learning_profile.get("shadow_min_samples"),
        "learning_mode": learning_profile.get("mode"),
        "learning_guard": learning_profile.get("learning_guard"),
        "dual_learning_gate": learning_profile.get("dual_learning_gate"),
        "decision_learning": learning_profile.get("decision_learning"),
        "factor_learning": learning_profile.get("factor_learning"),
        "duplicate_excluded_count": learning_profile.get("duplicate_excluded_count", 0),
        "market_regime": regime_info.get("regime", "UNKNOWN"),
        "market_regime_reason": regime_info.get("reason", ""),
        "market_regime_meta": regime_info,
        "decision_engine_version": DECISION_ENGINE_VERSION,
        "batch_empty": batch_is_empty,
        "fallback_count": quotes["fallback_success"],
        "score_version": SCORE_VERSION,
        "batch_rows": int(getattr(batch, "shape", (0, 0))[0]) if batch is not None else 0,
        "batch_columns": int(getattr(batch, "shape", (0, 0))[1]) if batch is not None else 0,
        "top5": stored_rows[:5] if not save or status in {"ok", "already_locked"} else [],
        "excluded_preview": [
            {
                "symbol": item.get("symbol"),
                "score": item.get("score"),
                "final_score": item.get("final_score"),
                "risk_level": item.get("risk_level"),
                "decision": (item.get("trade_plan") or {}).get("decision"),
                "reason": item.get("top5_filter_reason"),
            }
            for item in excluded_rows[:10]
        ],
    }


def get_saved_or_scan_top5(auto_scan: bool = False) -> List[Dict]:
    scan_date = today_taipei()
    rows = get_market_top5(scan_date, limit=5)
    if rows:
        return rows

    # v21.1.1：今日查詢只使用當日快照；完成標記也會鎖住自動掃描。
    if auto_scan:
        today_meta = get_market_top5_meta(scan_date)
        if today_meta.get("has_result") or today_meta.get("error"):
            return []
        result = scan_market_top5(save=True)
        return result.get("top5", [])
    return []


def market_top5_status() -> Dict:
    scan_date = today_taipei()
    meta = get_market_top5_meta(scan_date)
    return {"scan_date": scan_date, **meta}
