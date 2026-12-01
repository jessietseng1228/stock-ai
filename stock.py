import re
import time
import statistics
from typing import Dict, List, Optional, Tuple
import yfinance as yf

from market_quotes import (failure_reason, frame_quote, quote_metadata,
                           quote_result, quote_session, recover_quote)

from ai import ai_comment, score_stock, score_to_stars, trend_label, reason_lines, score_factors, factor_summary, technical_score, technical_summary, trade_plan, decision_narrative, SCORE_VERSION, TECH_VERSION

CACHE_SECONDS = 60 * 10
_CACHE: Dict[str, Tuple[float, Optional[Dict]]] = {}

STOCK_NAMES = {
    "0050": "元大台灣50",
    "0056": "元大高股息",
    "006208": "富邦台50",
    "00878": "國泰永續高股息",
    "00919": "群益台灣精選高息",
    "00929": "復華台灣科技優息",
    "2303": "聯電",
    "2317": "鴻海",
    "2330": "台積電",
    "2344": "華邦電",
    "2353": "宏碁",
    "2357": "華碩",
    "2382": "廣達",
    "2408": "南亞科",
    "2454": "聯發科",
    "2603": "長榮",
    "2609": "陽明",
    "2615": "萬海",
    "2881": "富邦金",
    "2882": "國泰金",
    "2884": "玉山金",
    "2885": "元大金",
    "2886": "兆豐金",
    "2891": "中信金",
    "2892": "第一金",
    "3008": "大立光",
    "3034": "聯詠",
    "3231": "緯創",
    "3661": "世芯-KY",
    "3711": "日月光投控",
    "4904": "遠傳",
    "5871": "中租-KY",
    "5880": "合庫金",
    "6505": "台塑化",
    "6669": "緯穎",
    "2379": "瑞昱",
    "2308": "台達電",
    "2327": "國巨",
    "3017": "奇鋐",
    "3443": "創意",
    "5274": "信驊",
    "6488": "環球晶",
    "2376": "技嘉",
    "2356": "英業達",
    "2345": "智邦",
    "2395": "研華",
    "2449": "京元電子",
    "2618": "長榮航",
    "2606": "裕民",
    "2610": "華航",
    "1216": "統一",
    "1301": "台塑",
    "1303": "南亞",
    "1326": "台化",
    "2002": "中鋼",
    "2207": "和泰車",
    "2301": "光寶科",
    "2412": "中華電",
    "3045": "台灣大",
    "8046": "南電",
    "8069": "元太",
    "8299": "群聯",
    "2360": "致茂",
    "6274": "台燿",
    "6239": "力成",
    "1519": "華城",
    "1605": "華新",
}

ALIASES = {
    "台灣50": "0050", "元大台灣50": "0050",
    "高股息": "0056", "元大高股息": "0056",
    "富邦台50": "006208",
    "國泰永續高股息": "00878", "878": "00878",
    "群益台灣精選高息": "00919", "919": "00919",
    "復華台灣科技優息": "00929", "929": "00929",
    "台積電": "2330", "tsmc": "2330", "台積": "2330",
    "聯電": "2303", "鴻海": "2317", "foxconn": "2317",
    "廣達": "2382", "聯發科": "2454", "mediatek": "2454",
    "緯創": "3231", "世芯": "3661", "世芯ky": "3661",
    "日月光": "3711", "日月光投控": "3711",
    "長榮": "2603", "陽明": "2609", "萬海": "2615",
    "富邦金": "2881", "國泰金": "2882", "玉山金": "2884",
    "元大金": "2885", "兆豐金": "2886", "中信金": "2891", "第一金": "2892",
}


# v16.1：TOP5 可買使用的全市場候選池。
# 先放台灣高成交值/權值/AI/半導體/電子/金融/航運等常見熱門股，
# 之後 v17 可改成自動抓上市櫃成交值排行，再動態擴大掃描。
MARKET_CANDIDATES = [
    "2330", "2317", "2454", "2382", "3231", "6669", "3661", "3034", "3711", "2303",
    "2357", "2379", "2308", "2327", "3017", "3443", "5274", "6488", "2376", "2356",
    "2345", "2395", "3008", "2408", "2344", "2449", "2618", "2603", "2609", "2615",
    "2606", "2610", "2881", "2882", "2884", "2885", "2886", "2891", "2892", "5871",
    "5880", "1216", "1301", "1303", "1326", "2002", "2207", "2301", "2412", "3045",
    "4904", "6505", "8046", "8069", "8299", "2360", "6274", "6239", "1519", "1605",
]


def resolve_symbol(symbol: str) -> str:
    raw = (symbol or "").strip()
    key = raw.lower().replace(" ", "").replace("-", "")
    if key in ALIASES:
        return ALIASES[key]
    return raw


def normalize_symbol(symbol: str) -> str:
    s = resolve_symbol(symbol).strip().upper().replace(" ", "")
    if not s:
        return ""
    if re.fullmatch(r"\d{4,6}[A-Z]?\.TW(?:O)?", s):
        return s
    if re.fullmatch(r"\d{4,6}[A-Z]?", s):
        return f"{s}.TW"
    return s


def display_symbol(symbol: str) -> str:
    s = normalize_symbol(symbol)
    return re.sub(r"\.TW(?:O)?$", "", s)


def stock_name(symbol: str) -> str:
    code = display_symbol(symbol)
    return STOCK_NAMES.get(code, "")


def stock_title(symbol: str) -> str:
    code = display_symbol(symbol)
    name = stock_name(code)
    return f"{code} {name}" if name else code


def _ma(values: List[float], days: int) -> float:
    if not values:
        return 0
    part = values[-days:] if len(values) >= days else values
    return sum(part) / len(part)



def _ema(values: List[float], days: int) -> List[float]:
    """回傳與輸入等長的 EMA；資料不足時仍以首筆為起點。"""
    if not values:
        return []
    alpha = 2 / (days + 1)
    result = [float(values[0])]
    for value in values[1:]:
        result.append(alpha * float(value) + (1 - alpha) * result[-1])
    return result


def _rsi(values: List[float], days: int = 14) -> float:
    if len(values) <= days:
        return 50.0
    gains: List[float] = []
    losses: List[float] = []
    for i in range(1, len(values)):
        change = float(values[i]) - float(values[i - 1])
        gains.append(max(change, 0.0))
        losses.append(max(-change, 0.0))
    avg_gain = sum(gains[:days]) / days
    avg_loss = sum(losses[:days]) / days
    for i in range(days, len(gains)):
        avg_gain = ((avg_gain * (days - 1)) + gains[i]) / days
        avg_loss = ((avg_loss * (days - 1)) + losses[i]) / days
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def _macd(values: List[float]) -> Tuple[float, float, float]:
    if not values:
        return 0.0, 0.0, 0.0
    ema12 = _ema(values, 12)
    ema26 = _ema(values, 26)
    macd_line = [a - b for a, b in zip(ema12, ema26)]
    signal_line = _ema(macd_line, 9)
    macd = macd_line[-1]
    signal = signal_line[-1]
    return macd, signal, macd - signal


def _atr(highs: List[float], lows: List[float], closes: List[float], days: int = 14) -> float:
    count = min(len(highs), len(lows), len(closes))
    if count < 2:
        return 0.0
    highs, lows, closes = highs[-count:], lows[-count:], closes[-count:]
    true_ranges: List[float] = []
    for i in range(1, count):
        true_ranges.append(max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        ))
    if not true_ranges:
        return 0.0
    atr = sum(true_ranges[:days]) / min(days, len(true_ranges))
    for tr in true_ranges[days:]:
        atr = ((atr * (days - 1)) + tr) / days
    return atr


def _ma_slope_pct(values: List[float], days: int, lookback: int = 5) -> float:
    """比較目前均線與 lookback 個交易日前均線，換算每日平均百分比斜率。"""
    if len(values) < days + lookback:
        return 0.0
    current = _ma(values, days)
    previous = _ma(values[:-lookback], days)
    if previous == 0:
        return 0.0
    return ((current - previous) / previous * 100) / lookback


def _build_data_from_values(yf_symbol: str, closes: List[float], volumes: Optional[List[int]] = None, highs: Optional[List[float]] = None, lows: Optional[List[float]] = None) -> Optional[Dict]:
    if not closes or not len(closes) == len(volumes or []) == len(highs or []) == len(lows or []):
        return None

    price = float(closes[-1])
    prev = float(closes[-2]) if len(closes) >= 2 else price
    five_ago = float(closes[-6]) if len(closes) >= 6 else float(closes[0])

    change = price - prev
    change_pct = (change / prev * 100) if prev else 0
    five_pct = ((price - five_ago) / five_ago * 100) if five_ago else 0

    volumes = volumes or []
    volumes = [int(v or 0) for v in volumes]
    volume = volumes[-1] if volumes else 0
    prior_volumes = volumes[-6:-1] if len(volumes) >= 2 else []
    avg_volume = int(sum(prior_volumes) / len(prior_volumes)) if prior_volumes else 0
    volume_ratio = (volume / avg_volume) if avg_volume else 0

    returns = []
    for i in range(max(1, len(closes) - 20), len(closes)):
        previous = closes[i - 1]
        if previous:
            returns.append((closes[i] - previous) / previous * 100)
    volatility = statistics.pstdev(returns) if len(returns) >= 2 else 0

    recent_20 = closes[-20:] if len(closes) >= 20 else closes
    high_20 = max(recent_20) if recent_20 else price
    low_20 = min(recent_20) if recent_20 else price
    position_20d = ((price - low_20) / (high_20 - low_20) * 100) if high_20 > low_20 else 50

    ma5 = _ma(closes, 5)
    ma10 = _ma(closes, 10)
    ma20 = _ma(closes, 20)
    ma5_slope_pct = _ma_slope_pct(closes, 5)
    ma10_slope_pct = _ma_slope_pct(closes, 10)
    ma20_slope_pct = _ma_slope_pct(closes, 20)
    rsi14 = _rsi(closes, 14)
    macd, macd_signal, macd_hist = _macd(closes)
    atr14 = _atr(highs, lows, closes, 14)
    atr_pct = (atr14 / price * 100) if price else 0
    support = min(closes[-10:]) if len(closes) >= 10 else min(closes)
    resistance = max(closes[-10:]) if len(closes) >= 10 else max(closes)
    stop_loss = support * 0.98 if support else price * 0.95

    code = display_symbol(yf_symbol)
    data = {
        "symbol": code,
        "name": stock_name(code),
        "title": stock_title(code),
        "yf_symbol": yf_symbol,
        "price": price,
        "change": change,
        "change_pct": change_pct,
        "five_pct": five_pct,
        "volume": volume,
        "avg_volume": avg_volume,
        "volume_ratio": volume_ratio,
        "volatility": volatility,
        "high_20": high_20,
        "low_20": low_20,
        "position_20d": position_20d,
        "ma5": ma5,
        "ma10": ma10,
        "ma20": ma20,
        "ma5_slope_pct": ma5_slope_pct,
        "ma10_slope_pct": ma10_slope_pct,
        "ma20_slope_pct": ma20_slope_pct,
        "rsi14": rsi14,
        "macd": macd,
        "macd_signal": macd_signal,
        "macd_hist": macd_hist,
        "atr14": atr14,
        "atr_pct": atr_pct,
        "technical_version": TECH_VERSION,
        "support": support,
        "resistance": resistance,
        "stop_loss": stop_loss,
    }
    data["technical_scores"] = technical_score(data)
    data["factor_scores"] = score_factors(data)
    data["score"] = score_stock(data)
    data["score_version"] = SCORE_VERSION
    data["factor_summary"] = factor_summary(data)
    data["technical_summary"] = technical_summary(data)
    data["stars"] = score_to_stars(data["score"])
    data["trend"] = trend_label(data["score"])
    data["reasons"] = reason_lines(data)
    data["trade_plan"] = trade_plan(data)
    data.update(data["trade_plan"])
    data["decision_narrative"] = decision_narrative(data)
    return data


def build_valid_stock_data(ticker, result):
    if not result["valid"]:
        return None
    _, highs, lows, closes, volumes = map(list, zip(*result["rows"]))
    return {**_build_data_from_values(ticker, closes, volumes, highs, lows),
            **quote_metadata(result)}


def get_stock_data(symbol: str, force_refresh: bool = False, *, include_failure=False) -> Optional[Dict]:
    ticker = normalize_symbol(symbol)
    expected, session = quote_session()
    expected_iso = expected.isoformat() if expected else None
    for candidate in (ticker, re.sub(r"\.TW$", ".TWO", ticker)):
        cached = _CACHE.get(candidate)
        if (not force_refresh and cached and cached[1].get("valid")
                and time.monotonic() - cached[0] <= CACHE_SECONDS
                and cached[1]["trade_date"] == expected_iso):
            return {**cached[1], "session": session}

    attempts = []
    deadline = time.monotonic() + 12
    tickers = [ticker]
    if ticker.endswith(".TW"):
        tickers.append(re.sub(r"\.TW$", ".TWO", ticker))
    if expected and re.fullmatch(r"\d{4,6}[A-Z]?\.TW(?:O)?", ticker):
        for candidate in tickers:
            if time.monotonic() >= deadline:
                break
            try:
                history = yf.Ticker(candidate).history(period="3mo", interval="1d",
                    auto_adjust=False, timeout=3, raise_errors=True)
                primary = frame_quote(history, candidate, expected, session)
            except Exception as exc:
                primary = quote_result("yfinance", expected, session, reason=failure_reason(exc))
            tried = [primary] if primary["valid"] else [
                primary, *recover_quote(candidate, expected, session, deadline)]
            attempts.extend(map(quote_metadata, tried))
            data = build_valid_stock_data(candidate, tried[-1])
            if data:
                data["quote_attempts"] = attempts
                _CACHE[candidate] = (time.monotonic(), data)
                return data
    if not include_failure:
        return None
    latest = max(attempts, key=lambda item: item["trade_date"] or "", default=None)
    return {**(latest or quote_result(None, expected, session, reason="quote_unavailable")),
            "quote_attempts": attempts}


def quote_label(data):
    data = data or {}
    session_label = {"market_closed": "休市", "session_not_complete": "盤中，使用前一收盤",
                     "pre_open": "開盤前", "calendar_unavailable": "交易日曆未涵蓋"}
    status = session_label.get(data.get("session"))
    reason = data.get("reason")
    if reason or not data:
        if data.get("session") == "session_not_complete":
            status = "盤中未收盤"
        failure = "資料延遲" if reason == "source_delayed" else "資料不足／取數失敗"
        status = f"{status}｜{failure}" if status else failure
    actual = data.get("trade_date") or "未知"
    source = data.get("source") or "未知來源"
    expected = data.get("expected_trade_date")
    fields = [f"行情 {actual}", source]
    if expected and actual != expected:
        fields.append(f"預期 {expected}")
    if status:
        fields.append(status)
    return "｜".join(fields)


def analyze_stock(symbol: str) -> str:
    return format_stock_analysis(symbol, get_stock_data(symbol, include_failure=True))


def format_stock_analysis(symbol, data):
    if not data or not data.get("valid", True):
        return f"查不到 {symbol} 的有效股價資料。\n{quote_label(data)}"

    arrow = "▲" if data["change"] >= 0 else "▼"
    reasons = "\n".join([f"✔ {r}" for r in data.get("reasons", [])])
    return (
        f"📈 個股分析：{data['title']}\n"
        f"────────────\n"
        f"{quote_label(data)}\n"
        f"價格：{data['price']:.2f}\n"
        f"漲跌：{arrow} {data['change']:.2f} ({data['change_pct']:.2f}%)\n"
        f"五日：{data['five_pct']:.2f}%\n"
        f"MA5 / MA10 / MA20：{data['ma5']:.2f} / {data['ma10']:.2f} / {data['ma20']:.2f}\n"
        f"均線斜率(每日)：{data['ma5_slope_pct']:.2f}% / {data['ma10_slope_pct']:.2f}% / {data['ma20_slope_pct']:.2f}%\n"
        f"RSI14：{data['rsi14']:.1f}\n"
        f"MACD / Signal / Hist：{data['macd']:.2f} / {data['macd_signal']:.2f} / {data['macd_hist']:.2f}\n"
        f"ATR14：{data['atr14']:.2f}（{data['atr_pct']:.2f}%）\n"
        f"支撐：{data['support']:.2f}\n"
        f"壓力：{data['resistance']:.2f}\n"
        f"型態：{data.get('pattern', '震盪整理')}\n"
        f"決策：{data.get('decision', '⚪ 持續觀察')}\n"
        f"Confidence：{data.get('confidence', 0)}%（訊號一致度）\n"
        f"建議買點：{data.get('entry_low', 0):.2f}～{data.get('entry_high', 0):.2f}\n"
        f"停損參考：{data['stop_loss']:.2f}\n"
        f"第一目標：{data.get('target1', 0):.2f}｜第二目標：{data.get('target2', 0):.2f}\n"
        f"風險報酬比：1：{data.get('rr', 0):.2f}\n"
        f"AI評分：{data['score']} 分 {data['stars']}（{data.get('score_version', SCORE_VERSION)}）\n"
        f"因子：{data.get('factor_summary', factor_summary(data))}\n"
        f"\nAI理由：\n{reasons}\n"
        f"\nAI分析：\n{ai_comment(data)}\n"
        f"\n提醒：這是量價模型分析，不是投資建議。"
    )


def _is_top5_eligible(data: Dict) -> bool:
    """TOP5 可買的基本過濾：避免把流動性太低或短線過弱的股票排進來。"""
    if not data:
        return False

    price = data.get("price", 0) or 0
    volume = data.get("volume", 0) or 0
    change_pct = data.get("change_pct", 0) or 0
    five_pct = data.get("five_pct", 0) or 0

    if price <= 0:
        return False
    if volume and volume < 300_000:
        return False
    if change_pct <= -6:
        return False
    if five_pct <= -12:
        return False

    plan = data.get("trade_plan") or trade_plan(data)
    decision = str(plan.get("decision") or "").strip()
    if decision not in {"🟢 可分批布局", "🔵 突破確認後布局"}:
        return False
    if float(plan.get("rr", 0) or 0) < 1.0:
        return False
    return True


def top5_candidates(symbols: Optional[List[str]] = None) -> List[Dict]:
    """
    TOP5 可買：v16.1 起改為「市場候選池」綜合評分，不再使用自選股。
    symbols 參數保留是為了相容舊的呼叫方式，但實際不採用使用者自選清單。
    """
    rows = []
    seen = set()

    for symbol in MARKET_CANDIDATES:
        code = display_symbol(symbol)
        if code in seen:
            continue
        seen.add(code)

        data = get_stock_data(code, force_refresh=True)
        if data and _is_top5_eligible(data):
            rows.append(data)

    return sorted(rows, key=lambda x: x.get("score", 0), reverse=True)[:5]
