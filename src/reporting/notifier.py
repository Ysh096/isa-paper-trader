from __future__ import annotations

from html import escape
from datetime import datetime, timezone
from typing import Any
import os
import time
import uuid

import requests

from ..ai.llm_client import sanitize_secret_text
from ..config import LOGS_DIR
from .pages_publisher import get_public_dashboard_url

TELEGRAM_MAX_LEN = 3900


def _safe_cut_index(text: str, limit: int) -> int:
    """HTML 태그(<...>)나 엔티티(&...;) 중간을 자르지 않는 안전한 분할 위치 계산."""
    if len(text) <= limit:
        return len(text)
    cut = limit
    # 공백 경계 우선 탐색 (최대 200자 뒤로)
    space_idx = text.rfind(" ", max(1, limit - 200), limit + 1)
    if space_idx > 0:
        cut = space_idx
    # 열려 있는 HTML 태그 내부라면 '<' 직전으로 이동
    last_lt = text.rfind("<", 0, cut)
    last_gt = text.rfind(">", 0, cut)
    if last_lt > last_gt and last_lt > 0:
        cut = last_lt
    # 열려 있는 HTML 엔티티(&...;) 내부라면 '&' 직전으로 이동
    last_amp = text.rfind("&", max(0, cut - 16), cut)
    last_semi = text.rfind(";", max(0, cut - 16), cut)
    if last_amp > last_semi and last_amp > 0:
        cut = last_amp
    return max(1, cut)


def _split_chunks(text: str, limit: int = TELEGRAM_MAX_LEN) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    cur: list[str] = []
    cur_len = 0

    def flush() -> None:
        nonlocal cur, cur_len
        if cur:
            chunks.append("".join(cur))
            cur, cur_len = [], 0

    for line in text.splitlines(keepends=True):
        if len(line) > limit:
            flush()
            rem = line
            while len(rem) > limit:
                idx = _safe_cut_index(rem, limit)
                chunks.append(rem[:idx])
                rem = rem[idx:].lstrip(" ")
            if rem:
                cur.append(rem)
                cur_len = len(rem)
            continue
        if cur_len + len(line) > limit and cur:
            flush()
        cur.append(line)
        cur_len += len(line)
    flush()
    return chunks


def _save_unsent(html_text: str, reason: str) -> None:
    try:
        unsent_dir = LOGS_DIR / "unsent"
        unsent_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        uid = uuid.uuid4().hex[:6]
        (unsent_dir / f"telegram-{ts}-{uid}.html").write_text(
            f"<!-- failed: {sanitize_secret_text(reason)} -->\n{html_text}",
            encoding="utf-8",
        )
    except Exception:
        pass


def send_telegram_message(html_text: str, retries: int = 3) -> tuple[bool, str]:
    """텔레그램 봇(.env: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID)으로 HTML 메시지 발송 (지수 백오프 3회 재시도 + 실패 시 logs/unsent 저장)."""
    enabled = os.getenv("TELEGRAM_ENABLED", "true").lower()
    if enabled in {"0", "false", "no", "off"}:
        return False, "TELEGRAM_ENABLED=false"

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return False, "TELEGRAM_BOT_TOKEN 또는 TELEGRAM_CHAT_ID 미설정"

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    chunks = _split_chunks(html_text)
    for idx, chunk in enumerate(chunks, start=1):
        last_err = ""
        sent = False
        for attempt in range(1, max(1, retries) + 1):
            try:
                resp = requests.post(
                    url,
                    json={
                        "chat_id": chat_id,
                        "text": chunk,
                        "parse_mode": "HTML",
                        "disable_web_page_preview": True,
                    },
                    timeout=15,
                )
                if resp.status_code == 200 and resp.json().get("ok"):
                    sent = True
                    break
                last_err = sanitize_secret_text(f"Telegram HTTP {resp.status_code} (chunk {idx}): {resp.text[:200]}")
            except Exception as exc:
                last_err = sanitize_secret_text(f"Telegram exception (chunk {idx}): {exc}")
            if attempt < retries:
                time.sleep(2 * attempt)
        if not sent:
            _save_unsent(html_text, last_err)
            return False, last_err
    return True, f"Telegram sent ({len(chunks)} msg)"


def format_daily_telegram_html(
    run_date: str,
    mode: str,
    is_trading_day: bool,
    holiday_reason: str,
    regime: dict[str, Any],
    nav: dict[str, Any],
    executed_trades: list[dict[str, Any]],
    rejected_actions: list[dict[str, Any]],
    positions: dict[str, dict[str, Any]],
    prices: dict[str, float],
    market_diagnosis: str,
    leaders: list[dict[str, Any]],
    llm_provider: str,
) -> str:
    tag = "[리허설]" if mode in {"replay", "dry_run"} else "[일일 리포트]"
    day_badge = "개장일" if is_trading_day else f"휴장 ({holiday_reason})"
    lines: list[str] = [
        f"<b>📊 AI 페이퍼 트레이더 {escape(tag)} {escape(run_date)}</b>",
        f"상태: <b>{escape(day_badge)}</b> | 국면: <b>{escape(regime['regime'])}</b> ({escape(regime['glide_label'])})",
        f"엔진: <code>{escape(llm_provider)}</code>",
        "",
        "<b>💰 계좌 현황 (ISA 3,000만 기준)</b>",
        f"• 총 평가자산: <b>{int(nav['total_nav']):,}원</b> (세후 추정 {int(nav['after_tax_nav']):,}원)",
        f"• 일간/누적: <b>{nav.get('daily_return_pct', 0.0):+.2f}%</b> / <b>{nav['cumulative_return_pct']:+.2f}%</b> (MDD {nav['mdd_pct']:.2f}%)",
        f"• 벤치마크 대비 알파: <b>{nav['alpha_pct']:+.2f}%p</b> (BM {nav['benchmark_return_pct']:+.2f}%)",
        f"• 비중: 현금 {int(nav['cash']):,}원 | 레버리지 {nav['leveraged_weight']*100:.1f}% | 방어 {nav['defensive_weight']*100:.1f}% | 韓섹터 {nav['kr_sector_weight']*100:.1f}%",
        "",
        "<b>🧭 시황 진단 (근본 원인 기반)</b>",
        escape(market_diagnosis or "요약 없음"),
        "",
    ]

    new_dists = nav.get("new_distributions") or []
    if new_dists:
        lines.append(f"<b>💵 분배금 반영: +{int(sum(d['gross_amount'] for d in new_dists)):,}원</b>")
        for d in new_dists:
            lines.append(
                f"• {escape(d['name'])} {d['quantity']:,}주 × {d['amount_per_unit']:,.0f}원 (분배락 {escape(d['ex_date'])})"
            )
        lines.append("")

    if executed_trades:
        lines.append(f"<b>⚡ 오늘 체결 ({len(executed_trades)}건)</b>")
        for tr in executed_trades:
            icon = "🟢 매수" if tr["side"] == "BUY" else "🔴 매도"
            pnl_str = f" | 실현손익 {int(tr['realized_pnl']):+,}원" if tr["side"] == "SELL" else ""
            lines.append(
                f"• {icon} <b>{escape(tr['name'])}</b> {tr['quantity']:,}주 @ {int(tr['exec_price']):,}원 "
                f"({int(tr['gross_amount']):,}원{pnl_str})\n  └ {escape(tr['reason'][:140])}"
            )
        lines.append("")
    else:
        no_trade_msg = "휴장일로 신규 주문 보류" if not is_trading_day else "신규 체결 없음 (기존 포지션/현금 유지)"
        lines.append(f"<b>⚡ 오늘 체결:</b> {escape(no_trade_msg)}\n")

    if rejected_actions:
        lines.append(f"<b>🛡 리스크 락 차단 ({len(rejected_actions)}건)</b>")
        for rej in rejected_actions[:4]:
            act = rej.get("action", {})
            lines.append(f"• {escape(str(act.get('ticker')))} {escape(str(act.get('side')))}: {escape(str(rej.get('reject_reason')))}")
        lines.append("")

    if positions:
        total_nav = float(nav["total_nav"]) or 1.0
        lines.append(f"<b>📦 보유 포지션 ({len(positions)}종목)</b>")
        for t, p in positions.items():
            cur_p = float(prices.get(t, p["avg_price"]))
            val = int(p["quantity"]) * cur_p
            w = val / total_nav * 100.0
            ret = (cur_p - float(p["avg_price"])) / float(p["avg_price"]) * 100.0
            lines.append(f"• {escape(p['name'])} ({w:.1f}%) : {ret:+.2f}% ({int(val):,}원)")
        lines.append("")

    if leaders:
        top3 = ", ".join(f"{l['name']}({l['change_20d_pct']:+.1f}%)" for l in leaders[:3])
        lines.append(f"<b>🔥 주도주 레이더 TOP 3:</b> {escape(top3)}")

    pub_url = get_public_dashboard_url()
    if pub_url:
        lines.append(f'\n🌐 <a href="{escape(pub_url)}">웹 대시보드 열기</a>')

    return "\n".join(lines).strip()


def format_weekly_telegram_html(audit: dict[str, Any]) -> str:
    lessons = audit["lessons"]
    lines = [
        f"<b>🧭 AI 페이퍼 트레이더 주간 자가 복기 ({escape(audit['week_id'])})</b>",
        f"주간 수익률: <b>{audit['weekly_return_pct']:+.2f}%</b> vs 벤치마크 <b>{audit['benchmark_weekly_return_pct']:+.2f}%</b>",
        f"엔진: <code>{escape(audit['provider'])}</code>",
        "",
        "<b>📝 복기 요약</b>",
        escape(lessons.get("summary", "")),
        "",
    ]
    if lessons.get("working_signals"):
        lines.append("<b>✅ 잘 먹힌 시그널</b>")
        for s in lessons["working_signals"]:
            lines.append(f"• {escape(s)}")
        lines.append("")
    if lessons.get("failing_signals"):
        lines.append("<b>⚠️ 개선 필요 / 실패 시그널</b>")
        for s in lessons["failing_signals"]:
            lines.append(f"• {escape(s)}")
        lines.append("")
    if lessons.get("tactical_adjustments"):
        lines.append("<b>🔧 다음 주 전술 보정</b>")
        for s in lessons["tactical_adjustments"]:
            lines.append(f"• {escape(s)}")

    pub_url = get_public_dashboard_url()
    if pub_url:
        lines.append(f'\n🌐 <a href="{escape(pub_url)}">웹 대시보드 열기</a>')
    return "\n".join(lines).strip()
