"""AI Paper Trader 웹 대시보드 (읽기 전용 FastAPI).

- GET /                      : 대시보드 SPA (static/index.html)
- GET /api/summary           : 계좌·KPI·국면·글라이드패스·포지션(Thesis·손절 거리 포함)·오늘의 결정·다음 실행 요약
- GET /api/nav               : daily_nav 전체 시계열 (nav_date ASC)
- GET /api/trades            : 최근 체결 100건 (id DESC)
- GET /api/decisions         : 최근 AI 판단 30건 (JSON 파싱)
- GET /api/facts?date=       : 검증된 근본 업황 팩트
- GET /api/investors?date=   : 유명 투자자 시그널
- GET /api/leaders?date=     : 주도주 레이더 + 해당일 시황 진단
- GET /api/lessons           : 현재 lessons.json + 주간 자가 복기 이력
- GET /api/reports           : 일일 마크다운 리포트 날짜 목록
- GET /api/reports/{date}    : 일일 마크다운 리포트 원문

DB가 비어 있는 Day 1(실행 이력 없음)에도 모든 엔드포인트는 200과 빈 값/기본값을 돌려준다.
runs.error_text / runs.summary 같은 내부 오류 정보는 응답에 절대 포함하지 않는다(정적 공개 대시보드 보호).
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Iterable
import json
import math
import os
import re
import sqlite3

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from ..calendar_krx import KST, is_krx_trading_day, months_elapsed, next_krx_trading_day, today_kst
from ..config import (
    REPORTS_DIR,
    get_fundamentals_config,
    get_investors_config,
    get_lessons_path,
    get_risk_locks,
    get_universe,
)
from ..db import Database
from ..engine.ledger import PaperLedger
from ..engine.risk_guard import DEFENSIVE_CATEGORIES, KR_SECTOR_CATEGORIES

STATIC_DIR = Path(__file__).resolve().parent / "static"
INDEX_HTML = STATIC_DIR / "index.html"
DAILY_REPORTS_DIR = REPORTS_DIR / "daily"
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
MAX_AVAILABLE_DATES = 180
WEEKDAY_KO = "월화수목금토일"
DEFAULT_DAILY_RUN_TIME_KST = "15:05"  # KRX 정규장 마감(15:30) 및 LP 호가 마감(15:20) 전 일일 사이클
MAX_TODAY_EVIDENCE = 3

# 공개 응답에 노출해도 되는 runs 컬럼 (error_text·summary 등 내부 진단 정보 제외)
SAFE_RUN_FIELDS: tuple[str, ...] = (
    "run_id",
    "run_date",
    "mode",
    "is_trading_day",
    "holiday_reason",
    "regime",
    "llm_provider",
    "status",
    "created_at",
    "finished_at",
)
SAFE_RUN_COLUMNS = ", ".join(SAFE_RUN_FIELDS)
FACT_PUBLIC_COLUMNS = (
    "id, run_date, sector, fact_tier, headline, metric_name, metric_value, direction, "
    "source_name, source_url, published_at"
)


# ─────────────────────────────────────────────────────────────
# JSON 응답: NaN/Inf가 섞여도 500이 나지 않도록 정리
# ─────────────────────────────────────────────────────────────
def _sanitize(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize(v) for v in obj]
    return obj


class SafeJSONResponse(JSONResponse):
    def render(self, content: Any) -> bytes:
        return json.dumps(
            _sanitize(content),
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")


app = FastAPI(
    title="AI Paper Trader Dashboard",
    description="중개형 ISA 3,000만 원 16개월 AI 모의투자 대시보드 (읽기 전용)",
    version="1.0.0",
    default_response_class=SafeJSONResponse,
)


@app.exception_handler(sqlite3.Error)
async def _sqlite_error_handler(_: Request, exc: sqlite3.Error) -> SafeJSONResponse:
    # DB 잠금·손상 등은 500 대신 503으로 알리고 UI가 재시도할 수 있게 한다.
    # 내부 경로·SQL이 섞일 수 있는 예외 원문(str(exc))은 응답에 싣지 않는다.
    return SafeJSONResponse(
        status_code=503,
        content={"error": "database_unavailable", "detail": "데이터베이스를 일시적으로 사용할 수 없습니다. 잠시 후 다시 시도하세요."},
    )


# ─────────────────────────────────────────────────────────────
# 공용 헬퍼
# ─────────────────────────────────────────────────────────────
@lru_cache(maxsize=1)
def get_db() -> Database:
    """스키마가 없으면 생성하므로 빈 DB(Day 1)에서도 모든 SELECT가 안전하다."""
    return Database()


def _load_cfg(loader: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        data = loader()
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _json_loads(text: Any, default: Any) -> Any:
    if text is None or text == "":
        return default
    if not isinstance(text, (str, bytes, bytearray)):
        return text
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _to_float(v: Any, default: float = 0.0) -> float:
    try:
        f = float(v)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _validate_date(value: str | None) -> str | None:
    if value is None or value.strip() == "":
        return None
    value = value.strip()
    if not DATE_RE.match(value):
        raise HTTPException(status_code=400, detail="date는 YYYY-MM-DD 형식이어야 합니다.")
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="존재하지 않는 날짜입니다.") from exc
    return value


def _latest_run_date(db: Database) -> str | None:
    row = db.fetch_one(
        "SELECT run_date FROM runs WHERE mode != 'weekly_audit' "
        "ORDER BY run_date DESC, created_at DESC LIMIT 1"
    )
    return row["run_date"] if row else None


def _available_dates(db: Database, table: str, where: str = "") -> list[str]:
    # table/where는 모듈 내부 상수만 전달된다 (사용자 입력 아님).
    sql = f"SELECT DISTINCT run_date FROM {table} {where} ORDER BY run_date DESC LIMIT {MAX_AVAILABLE_DATES}"
    return [r["run_date"] for r in db.fetch_all(sql)]


def _resolve_date(db: Database, requested: str | None, table: str, where: str = "") -> tuple[str | None, list[str]]:
    available = _available_dates(db, table, where)
    chosen = _validate_date(requested) or _latest_run_date(db) or (available[0] if available else None)
    return chosen, available


def _etf_map(universe: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["ticker"]: e for e in universe.get("etfs", []) if isinstance(e, dict) and "ticker" in e}


def _sector_labels() -> dict[str, str]:
    sectors = _load_cfg(get_fundamentals_config).get("sectors", {}) or {}
    return {k: (v or {}).get("label", k) for k, v in sectors.items() if isinstance(k, str)}


def _latest_snapshots(db: Database) -> dict[str, dict[str, Any]]:
    rows = db.fetch_all(
        """
        SELECT m.symbol, m.name, m.kind, m.close_price, m.change_1d_pct, m.change_5d_pct,
               m.change_20d_pct, m.run_date, m.data_date
        FROM market_snapshots m
        JOIN (
            SELECT symbol, MAX(run_date) AS max_date
            FROM market_snapshots
            WHERE close_price IS NOT NULL
            GROUP BY symbol
        ) x ON x.symbol = m.symbol AND x.max_date = m.run_date
        """
    )
    return {r["symbol"]: r for r in rows}


def _regime_row(row: dict[str, Any] | None, risk_locks: dict[str, Any]) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    for k in ("spx_above_ma20", "spx_above_ma60", "ndx_above_ma60", "allow_inverse"):
        if out.get(k) is not None:
            out[k] = bool(out[k])
    limits = (risk_locks.get("regime_limits") or {}).get(out.get("regime") or "", {}) or {}
    out["min_defensive_weight"] = limits.get("min_defensive_weight")
    return out


def _safe_run(row: dict[str, Any] | None) -> dict[str, Any] | None:
    """runs 행에서 허용 목록(SAFE_RUN_FIELDS)만 남긴다."""
    if not row:
        return None
    out = {k: row.get(k) for k in SAFE_RUN_FIELDS}
    if out["is_trading_day"] is not None:
        out["is_trading_day"] = bool(out["is_trading_day"])
    return out


def _int_ids(values: Iterable[Any] | None) -> list[int]:
    out: list[int] = []
    for v in values or []:
        if isinstance(v, bool):
            continue
        try:
            i = int(v)
        except (TypeError, ValueError):
            continue
        if i not in out:
            out.append(i)
    return out


def _facts_by_ids(db: Database, ids: Iterable[int], verified_only: bool = False) -> dict[int, dict[str, Any]]:
    id_list = sorted(set(ids))[:500]
    if not id_list:
        return {}
    placeholders = ",".join("?" for _ in id_list)
    where = " AND verified = 1" if verified_only else ""
    rows = db.fetch_all(
        f"SELECT {FACT_PUBLIC_COLUMNS} FROM fundamental_facts WHERE id IN ({placeholders}){where}",
        tuple(id_list),
    )
    return {int(f["id"]): f for f in rows}


# ─────────────────────────────────────────────────────────────
# 다음 자동 실행 시각 (KRX 개장일 기준)
# ─────────────────────────────────────────────────────────────
def _daily_run_time() -> tuple[int, int]:
    raw = os.getenv("DAILY_RUN_TIME_KST", DEFAULT_DAILY_RUN_TIME_KST) or DEFAULT_DAILY_RUN_TIME_KST
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", raw)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if 0 <= hh < 24 and 0 <= mm < 60:
            return hh, mm
    hh, mm = DEFAULT_DAILY_RUN_TIME_KST.split(":")
    return int(hh), int(mm)


def _next_run_info(now: datetime | None = None) -> dict[str, Any]:
    """오늘이 개장일이고 실행 시각 전이면 오늘, 아니면 다음 KRX 개장일의 실행 시각."""
    now_kst = (now or datetime.now(KST)).astimezone(KST)
    hh, mm = _daily_run_time()
    today = now_kst.date()
    if is_krx_trading_day(today)[0] and (now_kst.hour, now_kst.minute) < (hh, mm):
        run_day = today
    else:
        run_day = next_krx_trading_day(today)
    at = datetime(run_day.year, run_day.month, run_day.day, hh, mm, tzinfo=KST)
    return {
        "at": at.isoformat(timespec="seconds"),
        "display": f"{run_day.month:02d}/{run_day.day:02d}({WEEKDAY_KO[run_day.weekday()]}) {hh:02d}:{mm:02d} KST",
        "date": run_day.isoformat(),
        "is_today": run_day == today,
    }


# ─────────────────────────────────────────────────────────────
# 오늘의 결정 (최근 run_date의 판단·승인·체결 + 검증 근거)
# ─────────────────────────────────────────────────────────────
def _http_url(u: Any) -> str | None:
    s = str(u or "").strip()
    return s if re.match(r"^https?://", s, re.IGNORECASE) else None


def _public_fact(f: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": f.get("id"),
        "fact_tier": f.get("fact_tier") or "hard_data",
        "headline": f.get("headline"),
        "metric_name": f.get("metric_name"),
        "metric_value": f.get("metric_value"),
        "direction": f.get("direction"),
        "source_name": f.get("source_name"),
        "source_url": _http_url(f.get("source_url")),
        "published_at": f.get("published_at"),
    }


def _today_block(db: Database, etfs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    run_date = _latest_run_date(db)
    block: dict[str, Any] = {
        "status": "waiting",
        "run_date": run_date,
        "is_today": bool(run_date and run_date == today_kst().isoformat()),
        "run": None,
        "regime": None,
        "llm_provider": None,
        "has_decision": False,
        "market_diagnosis": None,
        "approved_actions": [],
        "approved_actions_count": 0,
        "rejected_actions_count": 0,
        "trades": [],
        "trades_count": 0,
    }
    if not run_date:
        return block

    run = _safe_run(
        db.fetch_one(
            f"SELECT {SAFE_RUN_COLUMNS} FROM runs WHERE run_date = ? AND mode != 'weekly_audit' "
            "ORDER BY created_at DESC LIMIT 1",
            (run_date,),
        )
    )
    dec = db.fetch_one(
        "SELECT run_id, run_date, regime, market_diagnosis, approved_actions_json, rejected_actions_json, "
        "llm_provider, created_at FROM decisions WHERE run_date = ? ORDER BY id DESC LIMIT 1",
        (run_date,),
    )
    approved_raw = _json_loads(dec["approved_actions_json"], []) if dec else []
    approved_raw = [a for a in approved_raw if isinstance(a, dict)] if isinstance(approved_raw, list) else []
    rejected_raw = _json_loads(dec["rejected_actions_json"], []) if dec else []
    rejected_count = len(rejected_raw) if isinstance(rejected_raw, list) else 0

    trades = db.fetch_all(
        "SELECT id, run_id, trade_date, ticker, name, side, quantity, exec_price, net_amount, "
        "realized_pnl, reason, trigger_type, thesis_id FROM trades WHERE trade_date = ? ORDER BY id ASC",
        (run_date,),
    )

    # 근거 팩트 ID: 같은 판단의 승인 주문(evidence_ids) 우선, 없으면 매수 Thesis(evidence_json)
    action_ev: dict[tuple[str, str], list[int]] = {}
    action_conf: dict[tuple[str, str], Any] = {}
    for a in approved_raw:
        key = (str(a.get("ticker") or ""), str(a.get("side") or "").upper())
        action_ev.setdefault(key, _int_ids(a.get("evidence_ids")))
        action_conf.setdefault(key, a.get("confidence"))
    thesis_ids = sorted({t["thesis_id"] for t in trades if t.get("thesis_id")})
    thesis_ev: dict[str, list[int]] = {}
    if thesis_ids:
        placeholders = ",".join("?" for _ in thesis_ids)
        for th in db.fetch_all(
            f"SELECT thesis_id, evidence_json FROM theses WHERE thesis_id IN ({placeholders})",
            tuple(thesis_ids),
        ):
            thesis_ev[th["thesis_id"]] = _int_ids(_json_loads(th.get("evidence_json"), []))

    def trade_ev_ids(t: dict[str, Any]) -> list[int]:
        key = (str(t.get("ticker") or ""), str(t.get("side") or "").upper())
        return action_ev.get(key) or thesis_ev.get(t.get("thesis_id") or "", [])

    all_ids: set[int] = set()
    for t in trades:
        all_ids.update(trade_ev_ids(t))
    for ids in action_ev.values():
        all_ids.update(ids)
    facts = _facts_by_ids(db, all_ids, verified_only=True)

    def evidence_for(ids: list[int]) -> list[dict[str, Any]]:
        return [_public_fact(facts[i]) for i in ids if i in facts][:MAX_TODAY_EVIDENCE]

    executed_keys: set[tuple[str, str]] = set()
    trade_items: list[dict[str, Any]] = []
    for t in trades:
        key = (str(t.get("ticker") or ""), str(t.get("side") or "").upper())
        executed_keys.add(key)
        ev = evidence_for(trade_ev_ids(t))
        trade_items.append(
            {
                "id": t["id"],
                "trade_date": t["trade_date"],
                "ticker": t["ticker"],
                "name": t["name"],
                "side": key[1],
                "quantity": t["quantity"],
                "exec_price": t["exec_price"],
                "net_amount": t["net_amount"],
                "realized_pnl": t["realized_pnl"],
                "reason": t["reason"],
                "trigger_type": t["trigger_type"],
                "thesis_id": t["thesis_id"],
                "confidence": action_conf.get(key),
                "evidence": ev,
                "evidence_headline": ev[0]["headline"] if ev else None,
                "evidence_url": ev[0]["source_url"] if ev else None,
            }
        )

    approved_items: list[dict[str, Any]] = []
    for a in approved_raw:
        ticker = str(a.get("ticker") or "")
        side = str(a.get("side") or "").upper()
        ev = evidence_for(_int_ids(a.get("evidence_ids")))
        approved_items.append(
            {
                "ticker": ticker,
                "name": (etfs.get(ticker) or {}).get("name", ticker),
                "side": side,
                "quantity": a.get("quantity"),
                "target_weight": a.get("target_weight"),
                "estimated_amount_krw": a.get("estimated_amount_krw"),
                "reason": a.get("reason"),
                "trigger_type": a.get("trigger_type") or "ai_signal",
                "confidence": a.get("confidence"),
                "executed": (ticker, side) in executed_keys,
                "evidence": ev,
                "evidence_headline": ev[0]["headline"] if ev else None,
                "evidence_url": ev[0]["source_url"] if ev else None,
            }
        )

    if trade_items:
        status = "traded"
    elif approved_items:
        status = "approved"
    elif dec:
        status = "hold"
    else:
        status = "no_decision"

    block.update(
        {
            "status": status,
            "run": run,
            "regime": (dec or {}).get("regime") or (run or {}).get("regime"),
            "llm_provider": (dec or {}).get("llm_provider") or (run or {}).get("llm_provider"),
            "has_decision": dec is not None,
            "market_diagnosis": (dec or {}).get("market_diagnosis"),
            "approved_actions": approved_items,
            "approved_actions_count": len(approved_items),
            "rejected_actions_count": rejected_count,
            "trades": trade_items,
            "trades_count": len(trade_items),
        }
    )
    return block


# ─────────────────────────────────────────────────────────────
# 16개월 글라이드패스
# ─────────────────────────────────────────────────────────────
def _glide_info(
    start_iso: str | None,
    end_iso: str | None,
    horizon_months: int,
    risk_locks: dict[str, Any],
    latest_regime: dict[str, Any] | None,
) -> dict[str, Any]:
    phases = [
        {
            "from_month": int(g.get("from_month", 0)),
            "to_month": int(g.get("to_month", 0)),
            "label": g.get("label", ""),
            "leveraged_cap_multiplier": g.get("leveraged_cap_multiplier"),
            "equity_cap_multiplier": g.get("equity_cap_multiplier"),
        }
        for g in (risk_locks.get("glide_path") or [])
        if isinstance(g, dict)
    ]
    today = today_kst()
    info: dict[str, Any] = {
        "today": today.isoformat(),
        "start_date": start_iso,
        "end_date": end_iso,
        "horizon_months": horizon_months,
        "status": "unknown",
        "current_month": 0,
        "progress_pct": 0.0,
        "elapsed_days": 0,
        "total_days": 0,
        "days_remaining": None,
        "days_to_start": None,
        "current_phase": phases[0] if phases else None,
        "phases": phases,
        "regime_glide_month": latest_regime.get("glide_month") if latest_regime else None,
        "regime_glide_label": latest_regime.get("glide_label") if latest_regime else None,
    }
    try:
        start = date.fromisoformat(str(start_iso))
        end = date.fromisoformat(str(end_iso))
    except (TypeError, ValueError):
        return info

    total_days = max(1, (end - start).days)
    info["total_days"] = total_days
    info["days_remaining"] = max(0, (end - today).days)
    if today < start:
        info["status"] = "pre_start"
        info["days_to_start"] = (start - today).days
        month = 0
        elapsed = 0
    elif today > end:
        info["status"] = "ended"
        month = horizon_months
        elapsed = total_days
    else:
        info["status"] = "active"
        month = min(horizon_months, months_elapsed(start.isoformat(), today))
        elapsed = (today - start).days

    info["current_month"] = month
    info["elapsed_days"] = elapsed
    info["progress_pct"] = round(min(100.0, max(0.0, elapsed / total_days * 100.0)), 2)
    if month >= 1:
        for p in phases:
            if p["from_month"] <= month <= p["to_month"]:
                info["current_phase"] = p
                break
        else:
            info["current_phase"] = phases[-1] if phases else None
    return info


# ─────────────────────────────────────────────────────────────
# 라우트: 페이지
# ─────────────────────────────────────────────────────────────
@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    if not INDEX_HTML.exists():
        raise HTTPException(status_code=404, detail="index.html이 없습니다.")
    return FileResponse(INDEX_HTML, media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


# ─────────────────────────────────────────────────────────────
# 라우트: 요약
# ─────────────────────────────────────────────────────────────
@app.get("/api/summary")
def api_summary() -> dict[str, Any]:
    db = get_db()
    universe = _load_cfg(get_universe)
    risk_locks = _load_cfg(get_risk_locks)
    acct_cfg = universe.get("account", {}) or {}
    etfs = _etf_map(universe)
    stop_cfg = risk_locks.get("stop_loss", {}) or {}
    hard_locks = risk_locks.get("hard_locks", {}) or {}

    # 1) 계좌 상태 (미초기화면 설정값 기반 기본값)
    state = db.fetch_one("SELECT * FROM account_state WHERE id = 1")
    initial_capital = _to_float(state["initial_capital"]) if state else _to_float(acct_cfg.get("initial_capital_krw"))
    cash = _to_float(state["cash"]) if state else initial_capital
    account = {
        "initialized": state is not None,
        "account_type": acct_cfg.get("type"),
        "currency": acct_cfg.get("currency", "KRW"),
        "initial_capital": initial_capital,
        "cash": cash,
        "peak_nav": _to_float(state["peak_nav"]) if state else initial_capital,
        "lockdown_until": state["lockdown_until"] if state else None,
        "start_date": (state or {}).get("start_date") or acct_cfg.get("start_date"),
        "end_date": (state or {}).get("end_date") or acct_cfg.get("end_date"),
        "realized_pnl_total": _to_float(state["realized_pnl_total"]) if state else 0.0,
        "distributions_total": _to_float(state.get("distributions_total")) if state else 0.0,
        "total_commission": _to_float(state["total_commission"]) if state else 0.0,
        "updated_at": state["updated_at"] if state else None,
        "isa_tax_free_limit_krw": acct_cfg.get("isa_tax_free_limit_krw"),
        "isa_excess_tax_rate": acct_cfg.get("isa_excess_tax_rate"),
    }

    latest_nav = db.fetch_one("SELECT * FROM daily_nav ORDER BY nav_date DESC LIMIT 1")
    latest_regime = _regime_row(
        db.fetch_one("SELECT * FROM regime_history ORDER BY run_date DESC LIMIT 1"), risk_locks
    )
    latest_decision = db.fetch_one(
        "SELECT id, run_id, run_date, regime, market_diagnosis, raw_decision_json, llm_provider, created_at "
        "FROM decisions ORDER BY id DESC LIMIT 1"
    )
    raw_decision = _json_loads(latest_decision["raw_decision_json"], {}) if latest_decision else {}
    if not isinstance(raw_decision, dict):
        raw_decision = {}
    thesis_reviews = {
        r.get("ticker"): r for r in (raw_decision.get("thesis_reviews") or []) if isinstance(r, dict)
    }

    # 2) 포지션 + 최신 시세 + 활성 Thesis
    snapshots = _latest_snapshots(db)
    pos_rows = db.fetch_all("SELECT * FROM positions WHERE quantity > 0 ORDER BY ticker")
    active_theses = db.fetch_all(
        "SELECT * FROM theses WHERE status = 'active' ORDER BY entry_date DESC, updated_at DESC"
    )
    thesis_by_ticker: dict[str, dict[str, Any]] = {}
    for th in active_theses:
        thesis_by_ticker.setdefault(th["ticker"], th)

    evidence_ids: set[int] = set()
    for th in thesis_by_ticker.values():
        evidence_ids.update(_int_ids(_json_loads(th.get("evidence_json"), [])))
    evidence_facts = _facts_by_ids(db, evidence_ids)

    prices: dict[str, float] = {}
    for sym, snap in snapshots.items():
        if snap.get("close_price") is not None:
            prices[sym] = _to_float(snap["close_price"])

    holdings_value = 0.0
    enriched: list[dict[str, Any]] = []
    for p in pos_rows:
        ticker = p["ticker"]
        qty = int(p["quantity"])
        avg = _to_float(p["avg_price"])
        peak = _to_float(p["peak_price"], avg)
        snap = snapshots.get(ticker)
        price = _to_float(snap["close_price"], avg) if snap and snap.get("close_price") is not None else avg
        mv = qty * price
        holdings_value += mv
        meta = etfs.get(ticker, {})
        leverage = _to_float(meta.get("leverage", 1.0), 1.0)
        is_lev = leverage > 1.0
        is_inverse = bool(meta.get("is_inverse", False))
        category = meta.get("category", "")

        stop_pct = _to_float(stop_cfg.get("leveraged_etf_stop_pct" if is_lev else "standard_etf_stop_pct"), 0.0)
        trail_act = _to_float(stop_cfg.get("trailing_stop_activate_pct"), 0.0)
        trail_dd = _to_float(stop_cfg.get("leveraged_trailing_drawdown_pct" if is_lev else "trailing_stop_drawdown_pct"), 0.0)
        peak_ret = (peak - avg) / avg if avg > 0 else 0.0
        is_parking = category == "CASH_PARKING"
        trailing_active = not is_parking and trail_act > 0 and peak_ret >= trail_act
        hard_stop_price = None if is_parking else round(avg * (1.0 + stop_pct), 2)
        trailing_stop_price = round(peak * (1.0 + trail_dd), 2) if trailing_active else None
        # 음수 = 현재가에서 손절선까지 남은 하락 여유(%), 0 이상 = 이미 손절선 도달
        stop_distance_pct = (
            round((hard_stop_price / price - 1.0) * 100.0, 2) if hard_stop_price and price > 0 else None
        )
        trailing_stop_distance_pct = (
            round((trailing_stop_price / price - 1.0) * 100.0, 2) if trailing_stop_price and price > 0 else None
        )

        th = thesis_by_ticker.get(ticker)
        thesis = None
        if th:
            ev_ids = [e for e in (_json_loads(th.get("evidence_json"), []) or []) if isinstance(e, (int, str))]
            thesis = {
                "thesis_id": th["thesis_id"],
                "entry_date": th["entry_date"],
                "entry_price": th["entry_price"],
                "thesis_summary": th["thesis_summary"],
                "invalidation_condition": th["invalidation_condition"],
                "confidence": th["confidence"],
                "evidence_ids": ev_ids,
                "evidence": [evidence_facts[int(e)] for e in ev_ids if str(e).isdigit() and int(e) in evidence_facts],
                "updated_at": th["updated_at"],
            }

        opened = p.get("opened_date")
        try:
            holding_days = max(0, (today_kst() - date.fromisoformat(str(opened))).days)
        except (TypeError, ValueError):
            holding_days = None

        enriched.append(
            {
                "ticker": ticker,
                "name": p["name"],
                "quantity": qty,
                "avg_price": round(avg, 2),
                "peak_price": round(peak, 2),
                "price": round(price, 2),
                "price_date": (snap or {}).get("run_date"),
                "price_is_stale": snap is None,
                "change_1d_pct": (snap or {}).get("change_1d_pct"),
                "market_value": round(mv, 2),
                "cost_basis": round(qty * avg, 2),
                "unrealized_pnl": round(qty * (price - avg), 2),
                "return_pct": round((price - avg) / avg * 100.0, 2) if avg > 0 else 0.0,
                "drawdown_from_peak_pct": round((price - peak) / peak * 100.0, 2) if peak > 0 else 0.0,
                "weight": 0.0,
                "opened_date": opened,
                "holding_days": holding_days,
                "category": category,
                "theme": meta.get("theme"),
                "region": meta.get("region"),
                "leverage": leverage,
                "is_inverse": is_inverse,
                "hard_stop_pct": None if is_parking else round(stop_pct * 100.0, 2),
                "hard_stop_price": hard_stop_price,
                "stop_distance_pct": stop_distance_pct,
                "trailing_active": trailing_active,
                "trailing_stop_price": trailing_stop_price,
                "trailing_stop_distance_pct": trailing_stop_distance_pct,
                "trailing_activate_pct": None if is_parking or trail_act <= 0 else round(trail_act * 100.0, 2),
                "trailing_activate_price": None if is_parking or trail_act <= 0 else round(avg * (1.0 + trail_act), 2),
                "thesis": thesis,
                "thesis_review": thesis_reviews.get(ticker),
            }
        )

    live_total = cash + holdings_value
    buckets = {"leveraged": 0.0, "defensive": 0.0, "kr_sector": 0.0, "core": 0.0, "cash": cash}
    for pos in enriched:
        pos["weight"] = round(pos["market_value"] / live_total, 4) if live_total > 0 else 0.0
        cat = pos["category"]
        if cat in DEFENSIVE_CATEGORIES:
            buckets["defensive"] += pos["market_value"]
        elif pos["leverage"] > 1.0 and not pos["is_inverse"]:
            buckets["leveraged"] += pos["market_value"]
        elif cat in KR_SECTOR_CATEGORIES:
            buckets["kr_sector"] += pos["market_value"]
        else:
            buckets["core"] += pos["market_value"]
    enriched.sort(key=lambda x: x["market_value"], reverse=True)
    allocation = {
        k: {"value": round(v, 2), "weight": round(v / live_total, 4) if live_total > 0 else 0.0}
        for k, v in buckets.items()
    }
    if live_total <= 0:
        allocation["cash"]["weight"] = 1.0

    # 3) KPI: 공식 일일 시가평가(daily_nav) 우선, 없으면 원장 실시간 계산, 그것도 없으면 초기 자본
    if latest_nav:
        kpi = dict(latest_nav)
        kpi["source"] = "daily_nav"
        kpi["as_of"] = latest_nav["nav_date"]
    elif state is not None:
        try:
            ledger = PaperLedger(db, universe)
            pos_map = {p["ticker"]: p for p in pos_rows}
            kpi = ledger.compute_portfolio_metrics(state, pos_map, prices)
            kpi["daily_return_pct"] = 0.0
        except Exception:
            kpi = {}
        kpi["source"] = "live"
        kpi["as_of"] = None
    else:
        kpi = {}
        kpi["source"] = "initial"
        kpi["as_of"] = None
    defaults = {
        "total_nav": live_total if live_total > 0 else initial_capital,
        "after_tax_nav": live_total if live_total > 0 else initial_capital,
        "estimated_isa_tax": 0.0,
        "cash": cash,
        "holdings_value": holdings_value,
        "daily_return_pct": 0.0,
        "cumulative_return_pct": 0.0,
        "benchmark_return_pct": 0.0,
        "alpha_pct": 0.0,
        "mdd_pct": 0.0,
        "leveraged_weight": allocation["leveraged"]["weight"],
        "defensive_weight": allocation["defensive"]["weight"] + allocation["cash"]["weight"],
        "kr_sector_weight": allocation["kr_sector"]["weight"],
    }
    for k, v in defaults.items():
        if kpi.get(k) is None:
            kpi[k] = v
    kpi["total_pnl"] = round(_to_float(kpi["total_nav"]) - initial_capital, 2)

    # 4) 기타 메타
    horizon = int(acct_cfg.get("horizon_months", 16) or 16)
    glide = _glide_info(account["start_date"], account["end_date"], horizon, risk_locks, latest_regime)
    latest_run = _safe_run(db.fetch_one(f"SELECT {SAFE_RUN_COLUMNS} FROM runs ORDER BY created_at DESC LIMIT 1"))
    next_run = _next_run_info()
    counts_row = db.fetch_one(
        """
        SELECT
            (SELECT COUNT(*) FROM trades) AS trades_total,
            (SELECT COUNT(*) FROM runs) AS runs_total,
            (SELECT COUNT(*) FROM daily_nav) AS nav_days,
            (SELECT COUNT(*) FROM theses WHERE status = 'active') AS active_theses
        """
    ) or {}
    benchmark = universe.get("benchmark", {}) or {}
    bench_weights = benchmark.get("weights", {}) or {}

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        # account_state 행은 첫 실행 전 초기화만으로도 생기므로 제외 (Day 1 배너 판정용)
        "has_data": bool(latest_run or latest_nav),
        "next_run_at": next_run["at"],
        "next_run_display": next_run["display"],
        "next_run": next_run,
        "today": _today_block(db, etfs),
        "account": account,
        "kpi": kpi,
        "latest_nav": latest_nav,
        "latest_regime": latest_regime,
        "latest_diagnosis": {
            "run_date": latest_decision["run_date"],
            "regime": latest_decision["regime"],
            "market_diagnosis": latest_decision["market_diagnosis"],
            "llm_provider": latest_decision["llm_provider"],
        } if latest_decision else None,
        "positions": enriched,
        "allocation": allocation,
        "limits": {
            "max_leveraged_weight": (latest_regime or {}).get("max_leveraged_weight", hard_locks.get("max_total_leveraged_weight")),
            "max_equity_weight": (latest_regime or {}).get("max_equity_weight"),
            "min_defensive_weight": (latest_regime or {}).get("min_defensive_weight"),
            "max_kr_sector_total_weight": hard_locks.get("max_kr_sector_total_weight"),
            "min_cash_buffer_ratio": hard_locks.get("min_cash_buffer_ratio"),
        },
        "active_theses_count": int(counts_row.get("active_theses") or 0),
        "counts": {
            "trades_total": int(counts_row.get("trades_total") or 0),
            "runs_total": int(counts_row.get("runs_total") or 0),
            "nav_days": int(counts_row.get("nav_days") or 0),
        },
        "latest_run": latest_run,
        "benchmark": {
            "name": benchmark.get("name", "벤치마크"),
            "weights": [
                {
                    "ticker": t,
                    "name": etfs.get(t, {}).get("name", t),
                    "weight": w,
                }
                for t, w in bench_weights.items()
            ],
        },
        "glide_path": glide,
        "universe": {
            t: {
                "name": e.get("name", t),
                "category": e.get("category"),
                "leverage": e.get("leverage", 1.0),
                "is_inverse": bool(e.get("is_inverse", False)),
            }
            for t, e in etfs.items()
        },
    }


# ─────────────────────────────────────────────────────────────
# 라우트: 시계열 · 체결 · 판단
# ─────────────────────────────────────────────────────────────
@app.get("/api/nav")
def api_nav() -> dict[str, Any]:
    db = get_db()
    universe = _load_cfg(get_universe)
    rows = db.fetch_all("SELECT * FROM daily_nav ORDER BY nav_date ASC")
    state = db.fetch_one("SELECT initial_capital FROM account_state WHERE id = 1")
    initial = _to_float(state["initial_capital"]) if state else _to_float((universe.get("account") or {}).get("initial_capital_krw"))
    return {
        "benchmark_name": (universe.get("benchmark") or {}).get("name", "벤치마크"),
        "initial_capital": initial,
        "count": len(rows),
        "items": rows,
    }


@app.get("/api/trades")
def api_trades() -> dict[str, Any]:
    rows = get_db().fetch_all("SELECT * FROM trades ORDER BY id DESC LIMIT 100")
    return {"count": len(rows), "items": rows}


@app.get("/api/decisions")
def api_decisions() -> dict[str, Any]:
    rows = get_db().fetch_all("SELECT * FROM decisions ORDER BY id DESC LIMIT 30")
    items: list[dict[str, Any]] = []
    for r in rows:
        raw = _json_loads(r.pop("raw_decision_json", None), {})
        approved = _json_loads(r.pop("approved_actions_json", None), [])
        rejected = _json_loads(r.pop("rejected_actions_json", None), [])
        r["raw_decision"] = raw if isinstance(raw, dict) else {}
        r["approved_actions"] = approved if isinstance(approved, list) else []
        r["rejected_actions"] = rejected if isinstance(rejected, list) else []
        items.append(r)
    return {"count": len(items), "items": items}


# ─────────────────────────────────────────────────────────────
# 라우트: 날짜별 리서치 데이터
# ─────────────────────────────────────────────────────────────
@app.get("/api/facts")
def api_facts(date_: str | None = Query(None, alias="date", description="YYYY-MM-DD")) -> dict[str, Any]:
    db = get_db()
    chosen, available = _resolve_date(db, date_, "fundamental_facts", "WHERE verified = 1")
    labels = _sector_labels()
    rows = (
        db.fetch_all(
            "SELECT * FROM fundamental_facts WHERE run_date = ? AND verified = 1 ORDER BY sector ASC, id ASC",
            (chosen,),
        )
        if chosen
        else []
    )
    counts: dict[str, int] = {}
    for r in rows:
        r["sector_label"] = labels.get(r["sector"], r["sector"])
        counts[r["sector"]] = counts.get(r["sector"], 0) + 1
    sector_keys = list(labels.keys()) + [k for k in counts if k not in labels]
    return {
        "date": chosen,
        "available_dates": available,
        "count": len(rows),
        "sectors": [{"key": k, "label": labels.get(k, k), "count": counts.get(k, 0)} for k in sector_keys],
        "items": rows,
    }


@app.get("/api/investors")
def api_investors(date_: str | None = Query(None, alias="date", description="YYYY-MM-DD")) -> dict[str, Any]:
    db = get_db()
    chosen, available = _resolve_date(db, date_, "investor_signals")
    profiles = {
        i.get("id"): {"role": i.get("role"), "focus": i.get("focus", []), "config_weight": i.get("weight")}
        for i in (_load_cfg(get_investors_config).get("investors") or [])
        if isinstance(i, dict)
    }
    labels = _sector_labels()
    rows = (
        db.fetch_all(
            "SELECT * FROM investor_signals WHERE run_date = ? ORDER BY weight DESC, id ASC",
            (chosen,),
        )
        if chosen
        else []
    )
    for r in rows:
        sectors = _json_loads(r.pop("sectors_json", None), [])
        sectors = sectors if isinstance(sectors, list) else []
        r["sectors"] = sectors
        r["sector_labels"] = [labels.get(s, s) for s in sectors if isinstance(s, str)]
        r["profile"] = profiles.get(r["investor_id"])
    return {"date": chosen, "available_dates": available, "count": len(rows), "items": rows}


@app.get("/api/leaders")
def api_leaders(date_: str | None = Query(None, alias="date", description="YYYY-MM-DD")) -> dict[str, Any]:
    db = get_db()
    risk_locks = _load_cfg(get_risk_locks)
    chosen, available = _resolve_date(db, date_, "leader_radar")
    rows = (
        db.fetch_all("SELECT * FROM leader_radar WHERE run_date = ? ORDER BY rank ASC, id ASC", (chosen,))
        if chosen
        else []
    )
    diagnosis = None
    if chosen:
        dec = db.fetch_one(
            "SELECT run_id, run_date, regime, market_diagnosis, raw_decision_json, llm_provider, created_at "
            "FROM decisions WHERE run_date = ? ORDER BY id DESC LIMIT 1",
            (chosen,),
        )
        regime = _regime_row(db.fetch_one("SELECT * FROM regime_history WHERE run_date = ?", (chosen,)), risk_locks)
        if dec or regime:
            raw = _json_loads(dec.pop("raw_decision_json", None), {}) if dec else {}
            raw = raw if isinstance(raw, dict) else {}
            diagnosis = {
                "run_date": chosen,
                "regime": (dec or {}).get("regime") or (regime or {}).get("regime"),
                "market_diagnosis": (dec or {}).get("market_diagnosis"),
                "llm_provider": (dec or {}).get("llm_provider"),
                "watch_list": raw.get("watch_list") or [],
                "thesis_reviews": raw.get("thesis_reviews") or [],
                "regime_detail": regime,
            }
    return {
        "date": chosen,
        "available_dates": available,
        "count": len(rows),
        "items": rows,
        "diagnosis": diagnosis,
    }


# ─────────────────────────────────────────────────────────────
# 라우트: 주간 자가 복기
# ─────────────────────────────────────────────────────────────
_EMPTY_LESSONS: dict[str, Any] = {
    "updated_at": None,
    "summary": None,
    "working_signals": [],
    "failing_signals": [],
    "tactical_adjustments": [],
    "sector_bias": {},
}


@app.get("/api/lessons")
def api_lessons() -> dict[str, Any]:
    db = get_db()
    path = get_lessons_path()
    current = dict(_EMPTY_LESSONS)
    exists = path.exists()
    if exists:
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                current.update(loaded)
        except (OSError, ValueError):
            exists = False
    history = db.fetch_all("SELECT * FROM weekly_audits ORDER BY audit_date DESC, id DESC LIMIT 52")
    for h in history:
        lessons = _json_loads(h.pop("lessons_json", None), {})
        h["lessons"] = lessons if isinstance(lessons, dict) else {}
    source = "file" if exists else "none"
    if not exists and history:
        # lessons.json이 없거나 깨졌으면 가장 최근 주간 복기 기록으로 대체
        current.update(history[0]["lessons"])
        current["summary"] = current.get("summary") or history[0].get("summary")
        current["week_id"] = current.get("week_id") or history[0].get("week_id")
        current["updated_at"] = current.get("updated_at") or history[0].get("created_at")
        source = "weekly_audits"
    return {
        "exists": exists,
        "source": source,
        "current": current,
        "sector_labels": _sector_labels(),
        "history": history,
    }


# ─────────────────────────────────────────────────────────────
# 라우트: 일일 마크다운 리포트
# ─────────────────────────────────────────────────────────────
@app.get("/api/reports")
def api_reports() -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    if DAILY_REPORTS_DIR.is_dir():
        for p in DAILY_REPORTS_DIR.glob("*.md"):
            if not DATE_RE.match(p.stem):
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            items.append(
                {
                    "date": p.stem,
                    "size_bytes": st.st_size,
                    "modified_at": datetime.fromtimestamp(st.st_mtime, timezone.utc).isoformat(timespec="seconds"),
                }
            )
    items.sort(key=lambda x: x["date"], reverse=True)
    return {"count": len(items), "dates": [i["date"] for i in items], "items": items}


@app.get("/api/reports/{report_date}")
def api_report_detail(report_date: str) -> dict[str, Any]:
    d = _validate_date(report_date)
    path = DAILY_REPORTS_DIR / f"{d}.md"
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"{d} 일일 리포트가 없습니다.")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HTTPException(status_code=503, detail="리포트 파일을 읽을 수 없습니다.") from exc
    return {"date": d, "path": f"reports/daily/{d}.md", "markdown": text}
