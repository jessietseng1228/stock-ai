import os
import re
import json
from datetime import datetime, timedelta, timezone
from typing import List, Optional
from supabase import create_client, Client
from supabase.lib.client_options import ClientOptions

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

if not SUPABASE_URL or not SUPABASE_KEY:
    raise RuntimeError("Missing SUPABASE_URL or SUPABASE_KEY")

supabase: Client = create_client(SUPABASE_URL, SUPABASE_KEY)
_scan_state = create_client(SUPABASE_URL, SUPABASE_KEY, options=ClientOptions(
    postgrest_client_timeout=2, auto_refresh_token=False, persist_session=False,
))


def get_universe_cache(expected_trade_date):
    rows = (_scan_state.table("top5_universe_cache").select("trade_date,complete,sources,candidates")
            .eq("complete", True).lte("trade_date", expected_trade_date)
            .order("trade_date", desc=True).limit(1).execute().data)
    return rows[0] if rows else None


def save_universe_cache(trade_date, candidates, sources):
    _scan_state.table("top5_universe_cache").upsert({
        "trade_date": trade_date, "captured_at": datetime.now(timezone.utc).isoformat(),
        "complete": True, "sources": sources, "candidates": candidates,
    }, on_conflict="trade_date").execute()


def start_top5_scan_run(run_id, scan_date, force):
    return _scan_state.rpc("start_top5_scan_run", {
        "p_run_id": run_id, "p_scan_date": scan_date, "p_force": force,
    }).execute().data


def finish_top5_scan_run(run_id, status, reason, elapsed_ms, expected_trade_date, sources):
    rows = (_scan_state.table("top5_scan_runs").update({
        "status": status, "reason": reason, "elapsed_ms": elapsed_ms,
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "expected_trade_date": expected_trade_date, "sources": sources,
    }).eq("run_id", run_id).eq("status", "running").execute().data)
    if not rows:
        raise RuntimeError("Scan run no longer active")


def get_top5_scan_run(scan_date):
    rows = (_scan_state.table("top5_scan_runs")
            .select("run_id,status,started_at,finished_at,expected_trade_date,elapsed_ms,reason,sources")
            .eq("scan_date", scan_date).order("started_at", desc=True)
            .order("run_id", desc=True).limit(1).execute().data)
    if not isinstance(rows, list) or not rows:
        return None
    row = rows[0]
    if row["status"] == "running" and datetime.now(timezone.utc) - datetime.fromisoformat(
            row["started_at"]) >= timedelta(minutes=5):
        return {**row, "status": "failed", "reason": "lease_expired"}
    return row


def normalize_stock_id(stock_id: str) -> str:
    """資料庫內統一存台股代號，例如 2330、0050、006208。"""
    s = (stock_id or "").strip().upper().replace(" ", "")
    if not s:
        return ""

    # 允許使用者輸入 2330.TW / 2330.TWO，但 DB 仍只存 2330
    s = s.replace(".TW", "").replace(".TWO", "")

    # 目前先只接受台股常見 4~6 碼數字，避免把「刪除股票」誤加入
    if re.fullmatch(r"\d{4,6}", s):
        return s
    return ""


def parse_stock_ids(text: str) -> List[str]:
    """支援：2330 2317、2330,2317、2330/2317、換行輸入。"""
    raw = (text or "").upper()
    parts = re.split(r"[\s,，、/／;；]+", raw)
    stock_ids: List[str] = []
    for p in parts:
        s = normalize_stock_id(p)
        if s and s not in stock_ids:
            stock_ids.append(s)
    return stock_ids


# v15 相容名稱：app.py 可用 parse_symbols / normalize_symbol

def normalize_symbol(symbol: str) -> str:
    return normalize_stock_id(symbol)


def parse_symbols(text: str) -> List[str]:
    return parse_stock_ids(text)


def get_all_user_ids() -> List[str]:
    """取得所有有自選股的 LINE user_id，供 Cron 推播。"""
    res = supabase.table("user_stocks").select("user_id").execute()
    rows = res.data or []
    return sorted({r["user_id"] for r in rows if r.get("user_id")})


def get_user_stocks(user_id: str) -> List[str]:
    res = (
        supabase.table("user_stocks")
        .select("stock_id")
        .eq("user_id", user_id)
        .order("stock_id")
        .execute()
    )
    rows = res.data or []
    return [r["stock_id"] for r in rows if r.get("stock_id")]


def add_user_stock(user_id: str, stock_id: str) -> bool:
    stock_id = normalize_stock_id(stock_id)
    if not stock_id:
        return False

    exists = (
        supabase.table("user_stocks")
        .select("id")
        .eq("user_id", user_id)
        .eq("stock_id", stock_id)
        .limit(1)
        .execute()
    )
    if exists.data:
        return True

    supabase.table("user_stocks").insert({"user_id": user_id, "stock_id": stock_id}).execute()
    return True


def add_user_stocks(user_id: str, stock_ids: List[str]) -> List[str]:
    added: List[str] = []
    for stock_id in stock_ids:
        s = normalize_stock_id(stock_id)
        if s and add_user_stock(user_id, s):
            added.append(s)
    return added


def delete_user_stock(user_id: str, stock_id: str) -> bool:
    stock_id = normalize_stock_id(stock_id)
    if not stock_id:
        return False

    supabase.table("user_stocks").delete().eq("user_id", user_id).eq("stock_id", stock_id).execute()
    return True


def delete_user_stocks(user_id: str, stock_ids: List[str]) -> List[str]:
    deleted: List[str] = []
    for stock_id in stock_ids:
        s = normalize_stock_id(stock_id)
        if s and delete_user_stock(user_id, s):
            deleted.append(s)
    return deleted


def delete_all_user_stocks(user_id: str) -> bool:
    if not user_id:
        return False
    supabase.table("user_stocks").delete().eq("user_id", user_id).execute()
    return True


def get_user_state(user_id: str) -> Optional[str]:
    res = (
        supabase.table("user_state")
        .select("state")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    if not res.data:
        return None
    return res.data[0].get("state")


def set_user_state(user_id: str, state: str) -> None:
    existing = (
        supabase.table("user_state")
        .select("id")
        .eq("user_id", user_id)
        .limit(1)
        .execute()
    )
    if existing.data:
        supabase.table("user_state").update({"state": state}).eq("user_id", user_id).execute()
    else:
        supabase.table("user_state").insert({"user_id": user_id, "state": state}).execute()


def clear_user_state(user_id: str) -> None:
    supabase.table("user_state").delete().eq("user_id", user_id).execute()



def _encode_v20_plan(data: dict) -> str:
    plan = data.get("trade_plan") or {}
    if not plan:
        return str(data.get("trend") or "")
    payload = {
        "v": "21.1",
        "quote": {key: data[key] for key in ("trade_date", "expected_trade_date", "source", "session", "valid") if key in data},
        "decision": plan.get("decision") or data.get("decision") or "",
        "confidence": int(plan.get("confidence", data.get("confidence", 0)) or 0),
        "pattern": plan.get("pattern") or data.get("pattern") or "",
        "entry_low": float(plan.get("entry_low", data.get("entry_low", 0)) or 0),
        "entry_high": float(plan.get("entry_high", data.get("entry_high", 0)) or 0),
        "target1": float(plan.get("target1", data.get("target1", 0)) or 0),
        "target2": float(plan.get("target2", data.get("target2", 0)) or 0),
        "rr": float(plan.get("rr", data.get("rr", 0)) or 0),
        "base_score": int(data.get("base_score", data.get("score", 0)) or 0),
        "learning_adjustment": float(data.get("learning_adjustment", 0) or 0),
        "learning_ready": bool(data.get("learning_ready", False)),
        "learning_mode": data.get("learning_mode") or "collecting",
        "shadow_adjustment": float(data.get("shadow_adjustment", 0) or 0),
        "shadow_score": int(data.get("shadow_score", data.get("base_score", data.get("score", 0))) or 0),
        "learning_sample_count": int(data.get("learning_sample_count", 0) or 0),
        "learning_version": data.get("learning_version") or "Dual Learning Engine v21.1",
        "market_regime": data.get("market_regime") or "UNKNOWN",
        "market_regime_reason": data.get("market_regime_reason") or "",
        "learned_score": int(data.get("learned_score", data.get("score", 0)) or 0),
        "final_score": int(data.get("final_score", data.get("score", 0)) or 0),
        "risk_points": int(data.get("risk_points", 0) or 0),
        "risk_penalty": int(data.get("risk_penalty", 0) or 0),
        "risk_level": data.get("risk_level") or "",
        "risk_reasons": data.get("risk_reasons") or [],
        "entry_quality_bonus": int(data.get("entry_quality_bonus", 0) or 0),
        "entry_quality_reasons": data.get("entry_quality_reasons") or [],
        "decision_engine_version": data.get("decision_engine_version") or "Decision Engine v20.7",
    }
    return "V20PLAN:" + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _decode_v20_plan(value) -> dict:
    text = str(value or "")
    if not text.startswith("V20PLAN:"):
        return {}
    try:
        payload = json.loads(text[len("V20PLAN:"):])
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}

# =========================
# v17 market TOP5 results
# =========================

EMPTY_TOP5_SYMBOL = "__EMPTY__"


def save_market_top5(scan_date: str, rows: list, *, force: bool = False) -> Optional[int]:
    """Replace one date atomically. None means another scan already published it."""
    payload = []
    for rank, data in enumerate(rows or [], 1):
        symbol = normalize_stock_id(str(data.get("symbol", "")))
        if not symbol:
            continue
        payload.append({
            "scan_date": scan_date,
            "rank": rank,
            "symbol": symbol,
            "name": data.get("name") or "",
            "score": int(data.get("score", 0) or 0),
            "stars": data.get("stars") or "",
            "trend": _encode_v20_plan(data),
            "price": float(data.get("price", 0) or 0),
            "change_pct": float(data.get("change_pct", 0) or 0),
            "five_pct": float(data.get("five_pct", 0) or 0),
            "support": float(data.get("support", 0) or 0),
            "resistance": float(data.get("resistance", 0) or 0),
            "stop_loss": float(data.get("stop_loss", 0) or 0),
            "turnover": float(data.get("turnover", 0) or 0),
            "reasons": data.get("reasons") or [],
        })

    result = supabase.rpc("replace_market_top5_snapshot", {
        "p_scan_date": scan_date,
        "p_rows": payload,
        "p_force": force,
    }).execute().data
    return int(result["saved_count"]) if result["applied"] else None


def get_market_top5(scan_date: str, limit: int = 5) -> list:
    try:
        res = (
            supabase.table("market_top5_results")
            .select("*")
            .eq("scan_date", scan_date)
            .neq("symbol", EMPTY_TOP5_SYMBOL)
            .order("rank")
            .limit(limit)
            .execute()
        )
    except Exception:
        return []

    rows = []
    for r in res.data or []:
        raw_symbol = str(r.get("symbol", ""))
        if raw_symbol == EMPTY_TOP5_SYMBOL:
            continue
        symbol = normalize_stock_id(raw_symbol)
        title = f"{symbol} {r.get('name')}" if r.get("name") else symbol
        plan = _decode_v20_plan(r.get("trend"))
        rows.append({
            **(plan.get("quote") or {}),
            "symbol": symbol,
            "name": r.get("name") or "",
            "title": title,
            "score": int(r.get("score", 0) or 0),
            "stars": r.get("stars") or "",
            "trend": plan.get("decision") or r.get("trend") or "",
            "decision": plan.get("decision") or "",
            "confidence": int(plan.get("confidence", 0) or 0),
            "pattern": plan.get("pattern") or "",
            "entry_low": float(plan.get("entry_low", 0) or 0),
            "entry_high": float(plan.get("entry_high", 0) or 0),
            "target1": float(plan.get("target1", 0) or 0),
            "target2": float(plan.get("target2", 0) or 0),
            "rr": float(plan.get("rr", 0) or 0),
            "trade_plan": plan,
            "base_score": int(plan.get("base_score", r.get("score", 0)) or 0),
            "learning_adjustment": float(plan.get("learning_adjustment", 0) or 0),
            "learning_ready": bool(plan.get("learning_ready", False)),
            "learning_sample_count": int(plan.get("learning_sample_count", 0) or 0),
            "learning_version": plan.get("learning_version") or "",
            "learned_score": int(plan.get("learned_score", r.get("score", 0)) or 0),
            "final_score": int(plan.get("final_score", r.get("score", 0)) or 0),
            "risk_points": int(plan.get("risk_points", 0) or 0),
            "risk_penalty": int(plan.get("risk_penalty", 0) or 0),
            "risk_level": plan.get("risk_level") or "",
            "risk_reasons": plan.get("risk_reasons") or [],
            "entry_quality_bonus": int(plan.get("entry_quality_bonus", 0) or 0),
            "entry_quality_reasons": plan.get("entry_quality_reasons") or [],
            "decision_engine_version": plan.get("decision_engine_version") or "",
            "price": float(r.get("price", 0) or 0),
            "change": 0,
            "change_pct": float(r.get("change_pct", 0) or 0),
            "five_pct": float(r.get("five_pct", 0) or 0),
            "support": float(r.get("support", 0) or 0),
            "resistance": float(r.get("resistance", 0) or 0),
            "stop_loss": float(r.get("stop_loss", 0) or 0),
            "turnover": float(r.get("turnover", 0) or 0),
            "reasons": r.get("reasons") or [],
            "scan_date": scan_date,
        })
    return rows



def get_latest_market_top5(limit: int = 5) -> list:
    """取得最近一次成功掃描結果，供跨日、週末與休市日使用。"""
    try:
        date_res = (
            supabase.table("market_top5_results")
            .select("scan_date")
            .neq("symbol", EMPTY_TOP5_SYMBOL)
            .order("scan_date", desc=True)
            .limit(1)
            .execute()
        )
    except Exception:
        return []

    if not date_res.data:
        return []

    latest_date = str(date_res.data[0].get("scan_date") or "")
    if not latest_date:
        return []
    return get_market_top5(latest_date, limit=limit)

def get_market_top5_meta(scan_date: str) -> dict:
    try:
        res = (
            supabase.table("market_top5_results")
            .select("symbol")
            .eq("scan_date", scan_date)
            .execute()
        )
        rows = res.data or []
        return {
            "has_result": bool(rows),
            "count": sum(row.get("symbol") != EMPTY_TOP5_SYMBOL for row in rows),
        }
    except Exception as e:
        return {"has_result": False, "count": 0, "error": str(e)}

# =========================
# v18.1 AI recommendation performance history
# =========================

def save_ai_recommend_history(scan_date: str, rows: list, limit: int = 5) -> dict:
    """保存實際展示的 Top5。相同 scan_date + symbol 使用 upsert，不重複新增。"""
    payload = []
    for rank, data in enumerate((rows or [])[:max(1, limit)], 1):
        symbol = normalize_stock_id(str(data.get("symbol", "")))
        if not symbol:
            continue
        factors = data.get("factor_scores") or {}
        payload.append({
            "scan_date": scan_date,
            "symbol": symbol,
            "name": data.get("name") or "",
            "market": data.get("market") or "TWSE",
            "rank": rank,
            "score_version": data.get("score_version") or "AI Score 3.0",
            "ai_score": int(data.get("score", 0) or 0),
            "trend_score": int(factors.get("trend", 0) or 0),
            "momentum_score": int(factors.get("momentum", 0) or 0),
            "volume_score": int(factors.get("volume", 0) or 0),
            "risk_score": int(factors.get("risk", 0) or 0),
            "position_score": int(factors.get("position", 0) or 0),
            "entry_price": float(data.get("price", 0) or 0),
            "base_score": int(data.get("base_score", data.get("score", 0)) or 0),
            "confidence": int(data.get("confidence", (data.get("trade_plan") or {}).get("confidence", 0)) or 0),
            "rr": float(data.get("rr", (data.get("trade_plan") or {}).get("rr", 0)) or 0),
            "pattern": data.get("pattern") or (data.get("trade_plan") or {}).get("pattern") or "",
            "decision": data.get("decision") or (data.get("trade_plan") or {}).get("decision") or "",
            "technical_score": int(factors.get("technical", 0) or 0),
            "learning_adjustment": float(data.get("learning_adjustment", 0) or 0),
            "learning_version": data.get("learning_version") or "Dual Learning Engine v21.1",
            "market_regime": data.get("market_regime") or "UNKNOWN",
            "market_regime_reason": data.get("market_regime_reason") or "",
        })

    if not payload:
        return {"saved_count": 0}

    try:
        res = (
            supabase.table("ai_recommend_history")
            .upsert(payload, on_conflict="scan_date,symbol")
            .execute()
        )
        return {"saved_count": len(res.data or payload)}
    except Exception as exc:
        # v21.0 migration 尚未執行時，先移除 Regime 欄位，保留 v20.5 learning 欄位。
        v20_payload = [
            {k: v for k, v in row.items() if k not in {"market_regime", "market_regime_reason"}}
            for row in payload
        ]
        try:
            res = (
                supabase.table("ai_recommend_history")
                .upsert(v20_payload, on_conflict="scan_date,symbol")
                .execute()
            )
            return {
                "saved_count": len(res.data or v20_payload),
                "warning": "v21.0 market regime columns missing; run sql/260830_v21_0_sample_guard_regime.sql",
            }
        except Exception:
            # 若連 v20.5 learning SQL 都尚未執行，退回 v18.1 基本欄位。
            legacy_keys = {
                "scan_date", "symbol", "name", "market", "rank", "score_version",
                "ai_score", "trend_score", "momentum_score", "volume_score",
                "risk_score", "position_score", "entry_price"
            }
            legacy_payload = [{k: v for k, v in row.items() if k in legacy_keys} for row in payload]
            try:
                res = (
                    supabase.table("ai_recommend_history")
                    .upsert(legacy_payload, on_conflict="scan_date,symbol")
                    .execute()
                )
                return {
                    "saved_count": len(res.data or legacy_payload),
                    "warning": "learning columns missing; run v20.5 and v21.0 SQL migrations",
                }
            except Exception:
                return {"saved_count": 0, "error": str(exc)}



def get_completed_ai_learning_history(limit: int = 1000) -> list:
    """取得已完成 Day+5 的歷史資料，供 Learning Engine 統計。"""
    try:
        res = (
            supabase.table("ai_recommend_history")
            .select("*")
            .not_.is_("day5_return", "null")
            .order("scan_date", desc=True)
            .limit(max(1, min(limit, 5000)))
            .execute()
        )
        return res.data or []
    except Exception:
        return []

def get_pending_ai_performance(limit: int = 100) -> list:
    """讀取尚未完成 Day+1 或 Day+5 的紀錄。"""
    try:
        res = (
            supabase.table("ai_recommend_history")
            .select("*")
            .or_("day1_price.is.null,day5_price.is.null")
            .order("scan_date")
            .limit(max(1, min(limit, 500)))
            .execute()
        )
        return res.data or []
    except Exception:
        return []


def update_ai_performance(row_id: int, values: dict) -> bool:
    if not row_id or not values:
        return False
    try:
        supabase.table("ai_recommend_history").update(values).eq("id", row_id).execute()
        return True
    except Exception:
        return False



def get_ai_performance_history(limit: int = 2000) -> list:
    """取得 Top5 歷史績效資料，供 v20.8 Performance Analytics 使用。"""
    try:
        res = (
            supabase.table("ai_recommend_history")
            .select("*")
            .order("scan_date", desc=True)
            .limit(max(1, min(limit, 5000)))
            .execute()
        )
        return res.data or []
    except Exception:
        return []

def get_latest_ai_recommend_history(limit: int = 5) -> list:
    """取得最近一次 Top5 推薦歷史，供 LINE「AI歷史」查詢。"""
    try:
        date_res = (
            supabase.table("ai_recommend_history")
            .select("scan_date")
            .order("scan_date", desc=True)
            .limit(1)
            .execute()
        )
        if not date_res.data:
            return []

        latest_date = str(date_res.data[0].get("scan_date") or "")
        if not latest_date:
            return []

        res = (
            supabase.table("ai_recommend_history")
            .select("*")
            .eq("scan_date", latest_date)
            .order("rank")
            .limit(max(1, min(limit, 20)))
            .execute()
        )
        return res.data or []
    except Exception:
        return []
