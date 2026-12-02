from typing import Dict, List, Tuple
from stock import format_stock_analysis, quote_label, analyze_stock, get_stock_data, top5_candidates
from market_scan import today_taipei
from ai import ai_comment, factor_summary, technical_summary, trade_plan, SCORE_VERSION
from supabase_db import get_latest_ai_recommend_history, get_ai_performance_history, get_market_top5, get_market_top5_meta, get_top5_scan_run
from performance_analytics import build_performance_analytics
from overnight_risk import format_overnight_summary, get_overnight_risk

DISCLAIMER = "提醒：v20.8 採每日正式 Top5 快照；績效統計為歷史驗證，不保證未來獲利，也不是投資建議。"


def _arrow(data: Dict) -> str:
    return "▲" if data.get("change", 0) >= 0 else "▼"


def _fmt_pct(value: float) -> str:
    return f"{value:.2f}%"


def _watchlist_rows(symbols):
    return [(symbol, get_stock_data(symbol, include_failure=True))
            for symbol in symbols]


def _valid(data):
    return bool(data and data.get("valid", True))


def build_watchlist_report(symbols: List[str]) -> str:
    return _format_watchlist(_watchlist_rows(symbols))


def _format_watchlist(rows):
    if not rows:
        return "📋 目前自選清單是空的。\n請先點「➕ 加股票」加入股票代號。"

    lines = ["📋 自選清單", "────────────"]
    ok = 0
    for idx, (symbol, data) in enumerate(rows, 1):
        if _valid(data):
            ok += 1
            lines.append(f"{idx}. {data['title']}\n"
                         f"   {data['price']:.2f}｜{_arrow(data)}{data['change_pct']:.2f}%｜{data['stars']}\n"
                         f"   {quote_label(data)}")
        else:
            lines.append(f"{idx}. {symbol}｜{quote_label(data)}")
    lines.extend(["────────────", f"共 {len(rows)} 檔，成功取得 {ok} 檔資料"])
    return "\n".join(lines)


def build_watchlist_flex(symbols: List[str]) -> Tuple[str, Dict, str]:
    rows = _watchlist_rows(symbols)
    fallback = _format_watchlist(rows)
    contents = [_text("📋 自選清單", "xl", "bold")]
    contents.extend(
        _text(f"{data['title']}｜{data['price']:.2f}｜{_arrow(data)}{data['change_pct']:.2f}%｜{data['stars']}\n"
              f"{quote_label(data)}" if _valid(data) else f"{symbol}\n{quote_label(data)}")
        for symbol, data in rows
    )
    if not rows:
        contents = [_text(fallback)]
    flex = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": contents}}
    return "自選清單", flex, fallback


def build_morning_report(symbols: List[str]) -> str:
    return _format_morning_report(_watchlist_rows(symbols))


def _format_morning_report(rows):
    if not rows:
        return "☀️ 今日早報\n目前尚未加入自選股。\n請先點「➕ 加股票」。"

    lines = ["☀️ 股票 AI 今日早報", "────────────"]
    if not any(_valid(data) for _, data in rows):
        lines.append("目前自選股都查不到資料。")
    for symbol, data in rows:
        if not _valid(data):
            lines.append(f"\n{symbol}\n{quote_label(data)}")
            continue

        arrow = _arrow(data)
        lines.append(
            f"\n{data['title']}\n"
            f"{quote_label(data)}\n"
            f"AI 3.0：{data['score']} 分 {data['stars']}｜{(data.get('trade_plan') or trade_plan(data))['decision']}\n"
            f"價格：{data['price']:.2f}\n"
            f"漲跌：{arrow} {data['change']:.2f} ({data['change_pct']:.2f}%)\n"
            f"五日：{data['five_pct']:.2f}%\n"
            f"支撐/壓力：{data['support']:.2f} / {data['resistance']:.2f}\n"
            f"評語：{ai_comment(data)}"
        )

    lines.extend(["\n────────────", DISCLAIMER])
    return "\n".join(lines)


def build_top5_report(symbols: List[str] = None) -> str:
    scan_date, top5, message = _today_top5()
    return _format_top5_report(scan_date, top5) if top5 else message


def _today_top5() -> Tuple[str, List[Dict], str]:
    scan_date = today_taipei()
    top5 = get_market_top5(scan_date, limit=5)
    if top5:
        return scan_date, top5, ""

    status = get_market_top5_meta(scan_date)
    if status.get("error") or status.get("count"):
        message = "⚠️ 暫時無法讀取今日 Top5，請稍後再試。"
    elif status.get("has_result"):
        message = f"📭 今日無符合進場條件標的｜掃描日期 {scan_date}"
    else:
        try:
            run = get_top5_scan_run(scan_date)
        except Exception:
            message = "⚠️ 暫時無法讀取今日 Top5 掃描紀錄，請稍後再試。"
        else:
            messages = {
                "running": "⏳ 今日 Top5 掃描執行中。",
                "insufficient_data": "⚠️ 今日 Top5 已執行，行情資料不足。",
                "write_failed": "⚠️ 今日 Top5 已執行，快照寫入失敗。",
                "failed": "⚠️ 今日 Top5 掃描執行失敗。",
                "published": "⚠️ 今日 Top5 已執行，暫時無法讀取快照。",
                "zero_eligible": "⚠️ 今日 Top5 已執行，暫時無法讀取快照。",
                "already_locked": "⚠️ 今日 Top5 已鎖定，暫時無法讀取快照。",
            }
            message = (messages.get(run["status"], "⚠️ 無法確認今日 Top5 掃描狀態。") if run
                       else "⏳ 今日 Top5 尚未完成掃描。")
    return scan_date, top5, message


def _format_top5_report(scan_date: str, top5: List[Dict]) -> str:
    lines = [f"🔥 今日 TOP5可買｜掃描日期 {scan_date}", "────────────"]
    for idx, data in enumerate(top5, 1):
        arrow = _arrow(data)
        reasons = "、".join(data.get("reasons", []))
        lines.append(
            f"{idx}. {data['title']}\n"
            f"   Final：{data.get('final_score', data['score'])} 分 {data['stars']}｜{(data.get('trade_plan') or trade_plan(data))['decision']}\n"
            f"   {data['price']:.2f}｜{arrow}{data['change_pct']:.2f}%｜5日 {data['five_pct']:.2f}%\n"
            f"   理由：{reasons}"
        )

    lines.append("\n提醒：Top5 由 v20.6 Entry Filter + v20.7 Decision Engine 產生，不使用自選清單。")
    lines.append(DISCLAIMER)
    return "\n".join(lines)



def _history_return_text(value) -> str:
    if value is None:
        return "等待中"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "等待中"
    sign = "+" if number > 0 else ""
    return f"{sign}{number:.2f}%"


def build_ai_history_report() -> str:
    rows = get_latest_ai_recommend_history(limit=5)
    if not rows:
        return "📚 AI推薦歷史\n目前尚無歷史資料，請先執行 /scan_top5。"

    scan_date = str(rows[0].get("scan_date") or "")
    lines = [f"📚 AI推薦歷史｜{scan_date}", "────────────"]
    for row in rows:
        symbol = str(row.get("symbol") or "")
        name = str(row.get("name") or "")
        title = f"{symbol} {name}".strip()
        lines.append(
            f"{int(row.get('rank') or 0)}. {title}｜AI {int(row.get('ai_score') or 0)}\n"
            f"   推薦價：{float(row.get('entry_price') or 0):.2f}\n"
            f"   Day+1：{_history_return_text(row.get('day1_return'))}\n"
            f"   Day+5：{_history_return_text(row.get('day5_return'))}"
        )
    lines.append("────────────")
    lines.append("Day+1、Day+5 依實際交易日計算。")
    lines.append(DISCLAIMER)
    return "\n".join(lines)


def build_ai_history_flex() -> Tuple[str, Dict, str]:
    fallback = build_ai_history_report()
    rows = get_latest_ai_recommend_history(limit=5)
    if not rows:
        return "AI推薦歷史", {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": [_text(fallback)]}}, fallback

    scan_date = str(rows[0].get("scan_date") or "")
    contents = [
        _text("📚 AI推薦歷史", "xl", "bold"),
        _text(f"最近一次掃描：{scan_date}", "xs", color="#666666"),
    ]
    for row in rows:
        symbol = str(row.get("symbol") or "")
        name = str(row.get("name") or "")
        title = f"{int(row.get('rank') or 0)}. {symbol} {name}".strip()
        contents.append({
            "type": "box",
            "layout": "vertical",
            "spacing": "xs",
            "margin": "md",
            "paddingAll": "12px",
            "backgroundColor": "#F7F7F7",
            "cornerRadius": "10px",
            "contents": [
                _text(title, "md", "bold"),
                _text(f"AI 3.0：{int(row.get('ai_score') or 0)}分｜推薦價 {float(row.get('entry_price') or 0):.2f}", "sm"),
                _text(f"Day+1：{_history_return_text(row.get('day1_return'))}｜Day+5：{_history_return_text(row.get('day5_return'))}", "sm", "bold"),
                _button("分析", f"action=analyze_symbol&symbol={symbol}"),
            ],
        })
    contents.append(_text("Day+1、Day+5 依實際交易日計算。", "xs", color="#666666"))
    contents.append(_text(DISCLAIMER, "xs", color="#888888"))
    flex = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": contents}}
    return "AI推薦歷史", flex, fallback


def build_single_analysis(symbol: str) -> str:
    return analyze_stock(symbol)


def _text(contents: str, size: str = "sm", weight: str = "regular", color: str = "#222222", wrap: bool = True) -> Dict:
    return {"type": "text", "text": str(contents), "size": size, "weight": weight, "color": color, "wrap": wrap}


def _button(label: str, data: str) -> Dict:
    return {
        "type": "button",
        "style": "secondary",
        "height": "sm",
        "action": {"type": "postback", "label": label[:20], "data": data, "displayText": label},
    }


def _stock_box(data: Dict, rank: int = 0) -> Dict:
    title = f"{rank}. {data['title']}" if rank else data["title"]
    arrow = _arrow(data)
    plan = data.get("trade_plan") or trade_plan(data)
    return {
        "type": "box",
        "layout": "vertical",
        "spacing": "xs",
        "margin": "md",
        "paddingAll": "12px",
        "backgroundColor": "#F7F7F7",
        "cornerRadius": "10px",
        "contents": [
            _text(title, "md", "bold"),
            *([_text(quote_label(data), "xs", color="#666666")] if data.get("trade_date") else []),
            _text(f"Final {int(data.get('final_score', data['score']) or 0)}分 {data['stars']}｜{plan['decision']}", "sm", "bold"),
            _text(
                f"AI {int(data.get('base_score', data.get('learned_score', data['score'])) or 0)}｜學習 {float(data.get('learning_adjustment', 0) or 0):+g}｜進場 +{int(data.get('entry_quality_bonus', 0) or 0)}｜風險 -{int(data.get('risk_penalty', 0) or 0)}",
                "xs", color="#555555"
            ),
            _text(
                f"風險 {data.get('risk_level', '未評估')}｜信心 {plan['confidence']}%｜型態 {plan['pattern']}",
                "xs", color="#555555"
            ),
            _text(f"{data['price']:.2f}｜{arrow}{data['change_pct']:.2f}%｜5日 {data['five_pct']:.2f}%"),
            _text(f"買點 {plan['entry_low']:.2f}～{plan['entry_high']:.2f}｜停損 {data.get('stop_loss', 0):.2f}", "xs", color="#555555"),
            _text(f"目標 {plan['target1']:.2f}｜RR 1：{plan['rr']:.2f}", "xs", color="#555555"),
            _button("分析", f"action=analyze_symbol&symbol={data['symbol']}"),
        ],
    }


def morning_risk_summary() -> str:
    try:
        return format_overnight_summary(get_overnight_risk())
    except Exception:
        return "隔夜市場風險｜資料不足\n開盤風險觀測｜非買賣訊號"


def build_morning_flex(symbols: List[str], risk_summary: str = None) -> Tuple[str, Dict, str]:
    summary = morning_risk_summary() if risk_summary is None else risk_summary
    quotes = _watchlist_rows(symbols)
    title, _, body = _format_morning_report(quotes).partition("\n")
    fallback = f"{title}\n{summary}\n\n{body}"
    rows = [_stock_box(data) if _valid(data) else _text(f"{symbol}｜{quote_label(data)}")
            for symbol, data in quotes[:10]]

    if not rows:
        return "股票 AI 今日早報", {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": [_text(fallback)]}}, fallback

    contents = [
        _text("☀️ 股票 AI 今日早報", "xl", "bold"),
        _text(summary, "xs", color="#555555"),
        _text("自選股量價快速掃描", "xs", color="#666666"),
    ] + rows + [_text(DISCLAIMER, "xs", color="#888888")]

    flex = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": contents}}
    return "股票 AI 今日早報", flex, fallback


def build_top5_flex(symbols: List[str] = None) -> Tuple[str, Dict, str]:
    scan_date, top5, message = _today_top5()
    if not top5:
        return message, {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": [_text(message)]}}, message

    fallback = _format_top5_report(scan_date, top5)
    contents = [
        _text("🔥 今日 TOP5可買", "xl", "bold"),
        _text(f"全市場成交值篩選＋AI Score 3.0＋Decision Engine v20.7.2｜掃描日期 {scan_date}", "xs", color="#666666"),
    ]
    for idx, data in enumerate(top5, 1):
        contents.append(_stock_box(data, idx))
    contents.append(_text(DISCLAIMER, "xs", color="#888888"))
    flex = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": contents}}
    return "今日 TOP5", flex, fallback


def build_single_flex(symbol: str) -> Tuple[str, Dict, str]:
    data = get_stock_data(symbol, include_failure=True)
    fallback = format_stock_analysis(symbol, data)
    if not _valid(data):
        return "個股分析", {"type": "bubble", "body": {"type": "box", "layout": "vertical", "contents": [_text(fallback)]}}, fallback

    arrow = _arrow(data)
    reasons = data.get("reasons", []) or ["資料不足"]
    plan = data.get("trade_plan") or trade_plan(data)
    contents = [
        _text(f"📈 {data['title']}", "xl", "bold"),
        _text(quote_label(data), "xs", color="#666666"),
        _text(f"{data['price']:.2f}｜{arrow}{data['change']:.2f} ({data['change_pct']:.2f}%)", "md", "bold"),
        _text(f"AI 3.0：{data['score']}分 {data['stars']}｜{plan['decision']}", "sm", "bold"),
        _text("Decision + Learning Engine v21.0｜Dedup・Guard・Regime Shadow", "xs", color="#666666"),
        _text(f"型態：{plan['pattern']}｜Confidence：{plan['confidence']}%", "xs", color="#555555"),
        _text(data.get("factor_summary") or factor_summary(data), "xs", color="#555555"),
        _text(data.get("technical_summary") or technical_summary(data), "xs", color="#555555"),
        _text(f"五日：{data['five_pct']:.2f}%"),
        _text(f"MA5/10/20：{data['ma5']:.2f} / {data['ma10']:.2f} / {data['ma20']:.2f}"),
        _text(f"斜率5/10/20：{data.get('ma5_slope_pct', 0):.2f}% / {data.get('ma10_slope_pct', 0):.2f}% / {data.get('ma20_slope_pct', 0):.2f}%", "xs"),
        _text(f"RSI14：{data.get('rsi14', 0):.1f}｜ATR14：{data.get('atr14', 0):.2f} ({data.get('atr_pct', 0):.1f}%)", "xs"),
        _text(f"MACD：{data.get('macd', 0):.2f}｜Signal：{data.get('macd_signal', 0):.2f}｜Hist：{data.get('macd_hist', 0):.2f}", "xs"),
        _text(f"支撐：{data['support']:.2f}｜壓力：{data['resistance']:.2f}"),
        _text(f"建議買點：{plan['entry_low']:.2f}～{plan['entry_high']:.2f}"),
        _text(f"停損參考：{data['stop_loss']:.2f}"),
        _text(f"第一目標：{plan['target1']:.2f}｜第二目標：{plan['target2']:.2f}"),
        _text(f"風險報酬比：1：{plan['rr']:.2f}"),
        _text("AI理由", "sm", "bold"),
    ]
    contents += [_text(f"✔ {r}", "xs", color="#555555") for r in reasons[:3]]
    contents += [_text(ai_comment(data), "xs", color="#555555"), _text(DISCLAIMER, "xs", color="#888888")]
    flex = {"type": "bubble", "body": {"type": "box", "layout": "vertical", "spacing": "sm", "contents": contents}}
    return f"個股分析 {data['symbol']}", flex, fallback


def build_performance_report(limit: int = 2000) -> str:
    rows = get_ai_performance_history(limit=limit)
    a = build_performance_analytics(rows)
    cur, hist, clean = a["current_strategy"], a["all_history"], a["clean_learning"]
    d1, d5 = cur["day1"], cur["day5"]
    lines = [
        "📊 AI Top5 績效驗證｜v21.0", "────────────",
        "【現行策略樣本】",
        f"正式樣本：{cur['total_count']} 筆",
        f"Day+1：{d1['count']} 筆｜勝率 {d1['win_rate']:.1f}%｜均報酬 {d1['avg_return']:+.2f}%",
        f"Day+5：{d5['count']} 筆｜勝率 {d5['win_rate']:.1f}%｜均報酬 {d5['avg_return']:+.2f}%",
        "", "【歷史全部樣本｜僅供參考】",
        f"歷史推薦：{hist['total_count']} 筆",
        f"Day+5：{hist['day5']['count']} 筆｜勝率 {hist['day5']['win_rate']:.1f}%｜均報酬 {hist['day5']['avg_return']:+.2f}%",
        f"Legacy 排除：{a['legacy_count']} 筆",
        "", f"【Clean Learning Sample】{clean['total_count']} 筆",
    ]
    buckets = cur.get("score_buckets") or {}
    if buckets:
        lines.append("現行策略 Base Score → Day+5：")
        for key in ["90+","85-89","80-84","75-79","<75"]:
            st=buckets.get(key)
            if st and st.get("count"):
                lines.append(f"• {key}：{st['count']}筆｜勝率 {st['win_rate']:.1f}%｜均報酬 {st['avg_return']:+.2f}%")
    worst=cur.get("worst_cases") or []
    if worst:
        lines.extend(["", "近期現行策略失敗案例："])
        for r in worst[:3]:
            title=f"{r.get('symbol')} {r.get('name') or ''}".strip()
            lines.append(f"• {r.get('scan_date')} {title}｜Base {r.get('base_score')}｜Day+5 {r.get('day5_return'):+.2f}%")
    lines.extend(["", "⚠️ Legacy 資料不納入 Learning Engine 權重調整。",
                  "v21.0 採 Dedup + Learning Guard；即使 Clean Sample ≥30，未通過資料分散與有效訊號門檻仍維持 Shadow。", "────────────",
                  "提醒：績效統計為歷史驗證，不保證未來獲利，也不是投資建議。"] )
    return "\n".join(lines)
