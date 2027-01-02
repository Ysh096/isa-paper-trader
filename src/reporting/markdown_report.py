from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import REPORTS_DIR, ensure_dirs


def write_daily_markdown_report(
    run_date: str,
    mode: str,
    is_trading_day: bool,
    holiday_reason: str,
    regime: dict[str, Any],
    nav: dict[str, Any],
    decision: dict[str, Any],
    executed_trades: list[dict[str, Any]],
    rejected_actions: list[dict[str, Any]],
    positions: dict[str, dict[str, Any]],
    prices: dict[str, float],
    facts: list[dict[str, Any]],
    investor_signals: list[dict[str, Any]],
    leaders: list[dict[str, Any]],
    llm_provider: str,
) -> Path:
    ensure_dirs()
    out_path = REPORTS_DIR / "daily" / f"{run_date}.md"

    lines: list[str] = [
        f"# AI Paper Trader 일일 리포트 — {run_date}",
        "",
        f"- **모드:** `{mode}` | **시장 상태:** {'KRX 개장일' if is_trading_day else f'휴장 ({holiday_reason})'}",
        f"- **시장 국면:** **{regime['regime']}** ({regime['glide_label']} · {regime['glide_month']}개월차)",
        f"- **국면 근거:** {regime['rationale']}",
        f"- **LLM 엔진:** `{llm_provider}`",
        "",
        "## 1. 계좌 & 벤치마크 성과 (중개형 ISA · 초기 3,000만 원)",
        "",
        "| 지표 | 수치 |",
        "| :--- | ---: |",
        f"| 총 평가자산 (세전) | **{int(nav['total_nav']):,}원** |",
        f"| 추정 ISA 세후 자산 | **{int(nav['after_tax_nav']):,}원** (추정세금 {int(nav['estimated_isa_tax']):,}원) |",
        f"| 보유 현금 | {int(nav['cash']):,}원 |",
        f"| 분배금 누계 (오늘 반영) | {int(nav.get('distributions_total', 0)):,}원 "
        f"({int(sum(d['gross_amount'] for d in nav.get('new_distributions', []))):+,}원) |",
        f"| 일간 / 누적 수익률 | **{nav.get('daily_return_pct', 0.0):+.2f}%** / **{nav['cumulative_return_pct']:+.2f}%** |",
        f"| 벤치마크 수익률 (S&P 70 + 고배당 30) | {nav['benchmark_return_pct']:+.2f}% |",
        f"| 벤치마크 대비 알파 | **{nav['alpha_pct']:+.2f}%p** |",
        f"| 최대낙폭 (MDD) | {nav['mdd_pct']:.2f}% |",
        f"| 비중 (레버리지 / 방어 / 韓섹터) | {nav['leveraged_weight']*100:.1f}% / {nav['defensive_weight']*100:.1f}% / {nav['kr_sector_weight']*100:.1f}% |",
        "",
        "## 2. 시황 인과 진단",
        "",
        decision.get("market_diagnosis", "요약 없음"),
        "",
        "## 3. 오늘 체결 내역",
        "",
    ]

    if executed_trades:
        lines.extend([
            "| 방향 | 종목 | 수량 | 체결가 | 거래금액 | 실현손익 | 트리거 | 근거 |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | :--- | :--- |",
        ])
        for tr in executed_trades:
            lines.append(
                f"| {tr['side']} | {tr['name']} (`{tr['ticker']}`) | {tr['quantity']:,} | {int(tr['exec_price']):,}원 | "
                f"{int(tr['gross_amount']):,}원 | {int(tr['realized_pnl']):+,}원 | `{tr['trigger_type']}` | {tr['reason']} |"
            )
    else:
        lines.append("- 오늘 신규 체결 없음.")

    if rejected_actions:
        lines.extend(["", "### 리스크 락 차단 내역", ""])
        for rej in rejected_actions:
            act = rej.get("action", {})
            lines.append(f"- `{act.get('ticker')}` {act.get('side')}: {rej.get('reject_reason')}")

    lines.extend(["", "## 4. 현재 보유 포지션", ""])
    if positions:
        total_nav = float(nav["total_nav"]) or 1.0
        lines.extend([
            "| 종목 | 수량 | 평균단가 | 현재가 | 평가금액 | 비중 | 수익률 |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for t, p in positions.items():
            cur_p = float(prices.get(t, p["avg_price"]))
            val = int(p["quantity"]) * cur_p
            w = val / total_nav * 100.0
            ret = (cur_p - float(p["avg_price"])) / float(p["avg_price"]) * 100.0
            lines.append(
                f"| {p['name']} (`{t}`) | {int(p['quantity']):,} | {int(p['avg_price']):,}원 | {int(cur_p):,}원 | "
                f"{int(val):,}원 | {w:.1f}% | {ret:+.2f}% |"
            )
    else:
        lines.append("- 현재 전액 현금 보유.")

    lines.extend(["", "## 5. 주도주 레이더 TOP 7", ""])
    if leaders:
        lines.extend([
            "| 순위 | 종목 | 테마 | 5D | 20D | RS점수 | 거래량비 |",
            "| ---: | :--- | :--- | ---: | ---: | ---: | ---: |",
        ])
        for l in leaders:
            lines.append(
                f"| {l['rank']} | {l['name']} (`{l['ticker']}`) | {l['theme']} | {l['change_5d_pct']:+.1f}% | "
                f"{l['change_20d_pct']:+.1f}% | {l['rs_score']:+.2f} | {l['volume_ratio']:.2f}x |"
            )

    lines.extend(["", "## 6. 검증된 근본 업황 팩트 (Fact-First)", ""])
    for f in facts:
        url = f.get("source_url") or ""
        src = f"[{f.get('source_name') or 'source'}]({url})" if url else (f.get("source_name") or "")
        tier = f.get("fact_tier") or "hard_data"
        lines.append(
            f"- `[#{f['id']}][{f['sector']}][{tier}][{f['direction']}]` **{f['headline']}** — {f.get('causal_impact', '')} ({src})"
        )

    if investor_signals:
        lines.extend(["", "## 7. 유명 투자자 · 매크로 리더 시그널", ""])
        for s in investor_signals:
            url = s.get("source_url") or ""
            src = f"[원문]({url})" if url else ""
            lines.append(f"- **{s['investor_name']}** (`{s['stance']}`): {s['summary']} {src}")

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path


def write_weekly_markdown_report(audit: dict[str, Any]) -> Path:
    ensure_dirs()
    out_path = REPORTS_DIR / "weekly" / f"{audit['week_id']}.md"
    lessons = audit["lessons"]
    lines = [
        f"# 주간 자가 복기 리포트 — {audit['week_id']}",
        "",
        f"- **주간 수익률:** {audit['weekly_return_pct']:+.2f}% vs 벤치마크 {audit['benchmark_weekly_return_pct']:+.2f}%",
        f"- **LLM 엔진:** `{audit['provider']}`",
        "",
        "## 요약",
        lessons.get("summary", ""),
        "",
        "## 잘 작동한 시그널",
        *[f"- {x}" for x in lessons.get("working_signals", [])],
        "",
        "## 개선/회피할 시그널",
        *[f"- {x}" for x in lessons.get("failing_signals", [])],
        "",
        "## 다음 주 전술 보정",
        *[f"- {x}" for x in lessons.get("tactical_adjustments", [])],
    ]
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return out_path
