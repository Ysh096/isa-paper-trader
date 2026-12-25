from __future__ import annotations

from datetime import date, timedelta
from typing import Any
import json

from ..config import SCHEMAS_DIR, get_lessons_path
from ..db import Database, utc_now
from .llm_client import call_gemini_json
from .pipeline import load_lessons


def run_weekly_self_audit(audit_date: date, db: Database) -> dict[str, Any]:
    """
    매주 일요일 자동 복기(Post-Mortem):
    지난 4주 매매·Thesis·벤치마크 대비 알파를 점검하고 lessons.json을 업데이트한다.
    (하드 리스크 락 YAML은 절대 건드리지 않는다.)
    """
    iso_year, iso_week, _ = audit_date.isocalendar()
    week_id = f"{iso_year}-W{iso_week:02d}"
    since_28d = (audit_date - timedelta(days=28)).isoformat()
    since_7d = (audit_date - timedelta(days=7)).isoformat()

    trades = db.fetch_all(
        "SELECT * FROM trades WHERE trade_date >= ? ORDER BY trade_date DESC",
        (since_28d,),
    )
    theses = db.fetch_all(
        "SELECT * FROM theses WHERE entry_date >= ? OR status = 'active' ORDER BY entry_date DESC",
        (since_28d,),
    )
    nav_rows = db.fetch_all(
        "SELECT * FROM daily_nav WHERE nav_date >= ? ORDER BY nav_date ASC",
        (since_7d,),
    )
    regimes = db.fetch_all(
        "SELECT run_date, regime, vix, rationale FROM regime_history WHERE run_date >= ? ORDER BY run_date DESC",
        (since_7d,),
    )
    recent_decisions = db.fetch_all(
        "SELECT run_date, rejected_actions_json FROM decisions WHERE run_date >= ? ORDER BY id DESC LIMIT 15",
        (since_28d,),
    )
    rejected_summary: list[dict[str, Any]] = []
    for d in recent_decisions:
        try:
            for r in json.loads(d.get("rejected_actions_json") or "[]"):
                act = r.get("action", {})
                rejected_summary.append({"date": d["run_date"], "ticker": act.get("ticker"), "side": act.get("side"), "reason": r.get("reject_reason")})
        except Exception:
            continue

    closed_sells = [t for t in trades if t["side"] == "SELL"]
    wins = [t for t in closed_sells if float(t["realized_pnl"]) > 0]
    losses = [t for t in closed_sells if float(t["realized_pnl"]) < 0]
    win_rate = round(len(wins) / len(closed_sells) * 100.0, 1) if closed_sells else None

    avg_win_pct = None
    avg_loss_pct = None
    closed_theses = [th for th in theses if th["realized_return_pct"] is not None]
    w_th = [float(th["realized_return_pct"]) for th in closed_theses if float(th["realized_return_pct"]) > 0]
    l_th = [float(th["realized_return_pct"]) for th in closed_theses if float(th["realized_return_pct"]) < 0]
    if w_th:
        avg_win_pct = round(sum(w_th) / len(w_th), 2)
    if l_th:
        avg_loss_pct = round(sum(l_th) / len(l_th), 2)

    wk_ret = 0.0
    bm_wk_ret = 0.0
    if len(nav_rows) >= 2:
        first_n, last_n = nav_rows[0], nav_rows[-1]
        wk_ret = round((float(last_n["total_nav"]) - float(first_n["total_nav"])) / float(first_n["total_nav"]) * 100.0, 2)
        bm_wk_ret = round((float(last_n["benchmark_nav"]) - float(first_n["benchmark_nav"])) / float(first_n["benchmark_nav"]) * 100.0, 2)

    prev_lessons = load_lessons()
    prompt = f"""당신은 16개월 페이퍼 트레이딩 시스템의 독립 리스크·성과 감사관입니다.
주간 회고 기준: {week_id} ({audit_date.isoformat()})

목적:
- 지난 4주 매매와 Thesis의 적중/실패 원인을 냉정하게 분석하고, 다음 주 Gemini 포트폴리오 매니저가 참고할 간결한 교훈(lessons)을 정리하십시오.
- 단, 하드코딩 리스크 락(미수 금지, 레버리지 상한, 손절선, MDD 서킷브레이커)을 완화하자는 제안은 금지합니다.
- 거래가 아직 적거나 0건이라면 억지 교훈을 만들지 말고 "초기 관찰 구간"임을 명시하고 현재 레짐과 주도 섹터 관점의 준비 사항만 적으십시오.

[주간 수익률] 포트폴리오 {wk_ret:+.2f}% vs 벤치마크 {bm_wk_ret:+.2f}% (승률: {win_rate}%)
[최근 국면] {json.dumps(regimes, ensure_ascii=False)}
[최근 4주 거래] {json.dumps(trades[:30], ensure_ascii=False)}
[최근 Thesis] {json.dumps(theses[:20], ensure_ascii=False)}
[최근 리스크 락 차단 주문] {json.dumps(rejected_summary[:20], ensure_ascii=False)}
[기존 lessons.json] {json.dumps(prev_lessons, ensure_ascii=False)}

JSON 스키마에 맞춰 한국어로 정확히 응답하십시오.
"""
    res, errs = call_gemini_json(
        prompt,
        schema_path=SCHEMAS_DIR / "weekly_audit.schema.json",
        primary_model="gemini-4-neon-high",
        secondary_model="gemini-4-carbon-high",
        timeout_sec=150,
    )
    if res is None:
        audit_data = {
            "summary": f"{week_id} 자동 복기 LLM 호출 실패 — 기존 교훈 유지 (에러: {'; '.join(errs[:2])})",
            "working_signals": prev_lessons.get("working_signals", []),
            "failing_signals": prev_lessons.get("failing_signals", []),
            "tactical_adjustments": prev_lessons.get("tactical_adjustments", []),
            "sector_bias": prev_lessons.get("sector_bias", {}),
        }
        provider = "failed"
    else:
        audit_data = res.data
        provider = res.provider

    now = utc_now()
    lessons_payload = {
        "week_id": week_id,
        "updated_at": now,
        "summary": audit_data["summary"],
        "working_signals": audit_data.get("working_signals", [])[:5],
        "failing_signals": audit_data.get("failing_signals", [])[:5],
        "tactical_adjustments": audit_data.get("tactical_adjustments", [])[:5],
        "sector_bias": audit_data.get("sector_bias", {}),
    }
    get_lessons_path().write_text(json.dumps(lessons_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    db.execute(
        """
        INSERT OR REPLACE INTO weekly_audits (
            week_id, audit_date, trades_reviewed, win_rate_pct, avg_win_pct, avg_loss_pct,
            weekly_return_pct, benchmark_weekly_return_pct, summary, lessons_json, llm_provider, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            week_id,
            audit_date.isoformat(),
            len(trades),
            win_rate,
            avg_win_pct,
            avg_loss_pct,
            wk_ret,
            bm_wk_ret,
            audit_data["summary"],
            json.dumps(lessons_payload, ensure_ascii=False),
            provider,
            now,
        ),
    )
    return {
        "week_id": week_id,
        "provider": provider,
        "weekly_return_pct": wk_ret,
        "benchmark_weekly_return_pct": bm_wk_ret,
        "lessons": lessons_payload,
        "errors": errs,
    }
