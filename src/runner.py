from __future__ import annotations

from contextlib import contextmanager
from datetime import date, timedelta
from typing import Any, Iterator
import fcntl
import json
import uuid

from .ai.llm_client import sanitize_secret_text
from .ai.pipeline import run_fact_extraction_stage, run_trade_decision_stage
from .ai.weekly_audit import run_weekly_self_audit
from .calendar_krx import is_krx_trading_day, today_kst
from .collectors.market_prices import refresh_live_execution_prices
from .collectors.orchestrator import collect_all_market_context
from .config import get_universe
from .db import Database, utc_now
from .engine.ledger import PaperLedger
from .engine.regime import classify_regime
from .engine.risk_guard import generate_mandatory_risk_actions, validate_and_filter_actions
from .reporting.markdown_report import write_daily_markdown_report, write_weekly_markdown_report
from .reporting.notifier import (
    format_daily_telegram_html,
    format_weekly_telegram_html,
    send_telegram_message,
)
from .reporting.pages_publisher import publish_to_github_pages


@contextmanager
def _exclusive_run_lock(db: Database) -> Iterator[None]:
    """동시 실행 방지용 OS 레벨 배타적 파일 락 (프로세스 종료/크래시 시 OS가 자동 해제)."""
    lock_path = db.path.parent / ".run.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("이미 다른 ai-paper-trader 실행이 진행 중입니다.") from exc
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _recent_cooldown_tickers(db: Database, run_date: date, trading_days: int = 5) -> set[str]:
    cur = run_date
    counted = 0
    while counted < trading_days:
        cur -= timedelta(days=1)
        if is_krx_trading_day(cur)[0]:
            counted += 1
    since = cur.isoformat()
    rows = db.fetch_all(
        """
        SELECT DISTINCT ticker FROM trades
        WHERE side = 'SELL'
          AND trigger_type IN ('stop_loss', 'trailing_stop', 'regime_cap', 'circuit_breaker')
          AND trade_date >= ? AND trade_date <= ?
        """,
        (since, run_date.isoformat()),
    )
    return {r["ticker"] for r in rows}


def execute_daily_cycle(
    run_date: date | None = None,
    mode: str = "daily",          # daily | replay | dry_run
    as_of: date | None = None,
    db: Database | None = None,
    notify_telegram: bool = True,
    publish_pages: bool = False,
    skip_web_news: bool = False,
    force_trade_on_holiday: bool = False,
    force_rerun: bool = False,
) -> dict[str, Any]:
    """
    일일 전체 파이프라인 실행 (OS 배타 락 + 당일 중복 매매 방지 + 시세 무결성 게이트 + 후처리 격리).
    """
    run_date = run_date or today_kst()
    run_iso = run_date.isoformat()
    db = db or Database()
    ledger = PaperLedger(db)
    universe = get_universe()
    run_id = f"run-{run_iso.replace('-', '')}-{uuid.uuid4().hex[:6]}"
    is_open, holiday_reason = is_krx_trading_day(run_date)

    with _exclusive_run_lock(db):
        # 당일 중복 매매 방지 (이미 당일 체결이 존재하면 force_rerun 없이 재매매 차단)
        already_traded_today = bool(
            db.fetch_one("SELECT 1 FROM trades WHERE trade_date = ? LIMIT 1", (run_iso,))
        )
        can_execute_trades = (
            (is_open or force_trade_on_holiday)
            and mode != "dry_run"
            and (not already_traded_today or force_rerun)
        )

        db.execute(
            """
            INSERT INTO runs (run_id, run_date, mode, is_trading_day, holiday_reason, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'running', ?)
            """,
            (run_id, run_iso, mode, 1 if is_open else 0, holiday_reason, utc_now()),
        )

        all_errors: list[str] = []
        try:
            # 1) 데이터 수집
            context = collect_all_market_context(
                run_date=run_date,
                db=db,
                as_of=as_of,
                skip_web_news=skip_web_news,
            )
            all_errors.extend(context["errors"])
            prices = context["market"]["prices"]

            # 2) 계좌 초기화 & 시세 무결성 게이트 (네트워크 장애 시 가짜 NAV/가짜 손실 기록 원천 차단)
            state = ledger.ensure_initialized(prices)
            positions = ledger.get_positions()
            bm_tickers = set(universe["benchmark"]["weights"].keys())
            required_tickers = set(positions.keys()) | bm_tickers
            missing_req = sorted(t for t in required_tickers if t not in prices or prices[t] <= 0)
            if missing_req:
                err_msg = f"필수 시세 누락으로 매매 및 NAV 기록을 안전 중단합니다: {missing_req}"
                db.execute(
                    "UPDATE runs SET status = 'failed', summary = ?, error_text = ?, finished_at = ? WHERE run_id = ?",
                    (err_msg, err_msg, utc_now(), run_id),
                )
                if notify_telegram:
                    send_telegram_message(f"⚠️ <b>AI Paper Trader 시세 수집 실패 ({run_iso})</b>\n{err_msg}")
                return {
                    "run_id": run_id,
                    "run_date": run_iso,
                    "mode": mode,
                    "is_trading_day": is_open,
                    "holiday_reason": holiday_reason,
                    "status": "aborted_missing_prices",
                    "missing_tickers": missing_req,
                    "executed_trades": [],
                    "errors": all_errors + [err_msg],
                }

            # 2-1) 분배금 반영 (분배락 가격 하락과 같은 날 현금·벤치마크에 반영)
            new_distributions: list[dict[str, Any]] = []
            if mode != "dry_run":
                new_distributions = ledger.apply_distributions(context["market"].get("distributions") or [], run_iso)
                state = ledger.ensure_initialized(prices)

            pre_metrics = ledger.compute_portfolio_metrics(state, positions, prices)

            # 3) 4대 국면 판정 & DB 기록
            regime = classify_regime(
                run_date=run_date,
                macro_snapshots=context["market"]["macros"],
                mdd_pct=pre_metrics["mdd_pct"],
                universe=universe,
            )
            db.execute(
                """
                INSERT OR REPLACE INTO regime_history (
                    run_date, regime, glide_month, glide_label, vix,
                    spx_above_ma20, spx_above_ma60, ndx_above_ma60,
                    commodity_momentum, max_leveraged_weight, max_equity_weight,
                    allow_inverse, rationale, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_iso,
                    regime.regime,
                    regime.glide_month,
                    regime.glide_label,
                    regime.vix,
                    1 if regime.spx_above_ma20 else 0,
                    1 if regime.spx_above_ma60 else 0,
                    1 if regime.ndx_above_ma60 else 0,
                    regime.commodity_momentum,
                    regime.max_leveraged_weight,
                    regime.max_equity_weight,
                    1 if regime.allow_inverse else 0,
                    regime.rationale,
                    utc_now(),
                ),
            )

            # 4) 1단계 팩트 추출 (Gemini)
            fact_stage, fact_provider, fact_errs = run_fact_extraction_stage(run_date, context, db)
            all_errors.extend(fact_errs)

            # 5) 하드 리스크 강제 매도 점검 (비상 감축 1회 제어 + 5거래일 고정 락다운)
            mandatory_actions, new_lockdown, next_emg_active = generate_mandatory_risk_actions(
                run_date=run_date,
                positions=positions,
                prices=prices,
                total_nav=pre_metrics["total_nav"],
                mdd_pct=pre_metrics["mdd_pct"],
                regime=regime,
                existing_lockdown_until=state.get("lockdown_until"),
                emergency_cut_active=bool(state.get("emergency_cut_active") or 0),
                universe=universe,
            )

            cooldown_tickers = _recent_cooldown_tickers(db, run_date)
            eff_lockdown = new_lockdown or state.get("lockdown_until")

            # 6) 2단계 매매 결정 (Gemini)
            active_theses = ledger.get_active_theses()
            decision_data, ai_proposed, dec_provider, dec_errs = run_trade_decision_stage(
                run_date=run_date,
                regime=regime,
                portfolio_metrics=pre_metrics,
                positions=positions,
                active_theses=active_theses,
                mandatory_actions=mandatory_actions,
                context=context,
                leading_theme_summary=fact_stage.get("leading_theme_summary", ""),
                db=db,
                cooldown_tickers=cooldown_tickers,
                lockdown_until=eff_lockdown,
                universe=universe,
            )
            all_errors.extend(dec_errs)
            llm_provider = dec_provider if dec_provider != "failed" else fact_provider

            # 6-1) 체결 직전 실시간 시세 재조회 (15:05 판단 → 15:08-15:10 실측가 체결, 미래참조 편향 제거)
            exec_prices = dict(prices)
            price_refresh_meta: dict[str, Any] = {"refreshed_count": 0, "skipped": True}
            if can_execute_trades and as_of is None and bool(context["market"].get("is_live")):
                exec_prices, price_refresh_meta = refresh_live_execution_prices(prices, universe=universe)
                if price_refresh_meta.get("refreshed_count", 0) > 0:
                    exec_metrics = ledger.compute_portfolio_metrics(state, positions, exec_prices)
                    if exec_metrics["mdd_pct"] != pre_metrics["mdd_pct"]:
                        regime = classify_regime(
                            run_date=run_date,
                            macro_snapshots=context["market"]["macros"],
                            mdd_pct=exec_metrics["mdd_pct"],
                            universe=universe,
                        )
                        db.execute(
                            """
                            UPDATE regime_history
                            SET regime = ?, max_leveraged_weight = ?, max_equity_weight = ?,
                                allow_inverse = ?, rationale = ?
                            WHERE run_date = ?
                            """,
                            (
                                regime.regime,
                                regime.max_leveraged_weight,
                                regime.max_equity_weight,
                                1 if regime.allow_inverse else 0,
                                regime.rationale,
                                run_iso,
                            ),
                        )
                    mandatory_actions, new_lockdown_exec, next_emg_active = generate_mandatory_risk_actions(
                        run_date=run_date,
                        positions=positions,
                        prices=exec_prices,
                        total_nav=exec_metrics["total_nav"],
                        mdd_pct=exec_metrics["mdd_pct"],
                        regime=regime,
                        existing_lockdown_until=state.get("lockdown_until"),
                        emergency_cut_active=bool(state.get("emergency_cut_active") or 0),
                        universe=universe,
                    )
                    eff_lockdown = new_lockdown_exec or state.get("lockdown_until")
                    db.executemany(
                        "UPDATE market_snapshots SET close_price = ? WHERE run_date = ? AND symbol = ?",
                        [
                            (exec_prices[e["ticker"]], run_iso, e["ticker"])
                            for e in universe["etfs"]
                            if e["ticker"] in exec_prices
                        ],
                    )

            # 7) 하드 리스크 락 필터링
            valid_facts = db.fetch_all(
                "SELECT * FROM fundamental_facts WHERE run_date = ? AND verified = 1 ORDER BY id ASC",
                (run_iso,),
            )
            valid_fact_ids = {int(f["id"]) for f in valid_facts}
            fact_tiers = {int(f["id"]): str(f.get("fact_tier") or "hard_data") for f in valid_facts}

            mandatory_sell_tickers = {a.ticker for a in mandatory_actions}
            combined = list(mandatory_actions) + [
                a for a in ai_proposed if not (a.side == "SELL" and a.ticker in mandatory_sell_tickers)
            ]

            prior_trades_row = db.fetch_one("SELECT COUNT(*) AS cnt FROM trades")
            is_day1_initial = int((prior_trades_row or {}).get("cnt") or 0) == 0

            approved_actions, rejected_actions = validate_and_filter_actions(
                run_date=run_date,
                proposed=combined,
                cash=float(state["cash"]),
                positions=positions,
                prices=exec_prices,
                regime=regime,
                valid_fact_ids=valid_fact_ids,
                fact_tiers=fact_tiers,
                lockdown_until=eff_lockdown,
                cooldown_tickers=cooldown_tickers,
                allow_initial_deploy=is_day1_initial,
                universe=universe,
            )

            # 8) 개장일(및 당일 미체결)에만 실제 원장 체결
            executed_trades: list[dict[str, Any]] = []
            if can_execute_trades:
                executed_trades = ledger.execute_actions(
                    run_id=run_id,
                    trade_date=run_iso,
                    approved_actions=approved_actions,
                    prices=exec_prices,
                    lockdown_until=eff_lockdown,
                    emergency_cut_active=next_emg_active,
                )
            else:
                skip_reason = (
                    "당일 이미 체결 완료 (중복 매매 방지)"
                    if already_traded_today and not force_rerun
                    else f"KRX 휴장일({holiday_reason}) 주문 보류"
                    if not is_open
                    else "dry_run 모드 체결 생략"
                )
                if approved_actions:
                    for act in approved_actions:
                        rejected_actions.append({"action": act, "reject_reason": skip_reason})
                    approved_actions = []

            db.execute(
                """
                INSERT INTO decisions (
                    run_id, run_date, regime, market_diagnosis,
                    raw_decision_json, approved_actions_json, rejected_actions_json,
                    llm_provider, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    run_iso,
                    regime.regime,
                    decision_data.get("market_diagnosis", ""),
                    json.dumps(decision_data, ensure_ascii=False),
                    json.dumps(approved_actions, ensure_ascii=False),
                    json.dumps(rejected_actions, ensure_ascii=False),
                    llm_provider,
                    utc_now(),
                ),
            )

            # 9) 일일 시가평가(NAV) 기록
            nav = ledger.mark_to_market_and_record_nav(run_iso, exec_prices, regime.regime)
            nav["new_distributions"] = [d for d in new_distributions if d["gross_amount"] > 0]
            final_positions = ledger.get_positions()
            investor_signals = db.fetch_all(
                "SELECT * FROM investor_signals WHERE run_date = ? ORDER BY weight DESC",
                (run_iso,),
            )

            # 10) 후처리(리포트 · GitHub Pages · 텔레그램)를 각각 독립 격리해 하나가 실패해도 나머지가 정상 동작
            report_path_str = ""
            try:
                report_path = write_daily_markdown_report(
                    run_date=run_iso,
                    mode=mode,
                    is_trading_day=is_open,
                    holiday_reason=holiday_reason,
                    regime=regime.to_dict(),
                    nav=nav,
                    decision=decision_data,
                    executed_trades=executed_trades,
                    rejected_actions=rejected_actions,
                    positions=final_positions,
                    prices=exec_prices,
                    facts=valid_facts,
                    investor_signals=investor_signals,
                    leaders=context["radar"]["leaders"],
                    llm_provider=llm_provider,
                )
                report_path_str = str(report_path)
            except Exception as exc:
                all_errors.append(sanitize_secret_text(f"report_write_error:{exc}"))

            pages_ok, pages_msg = (False, "skipped")
            if mode == "daily" and publish_pages:
                try:
                    pages_ok, pages_msg = publish_to_github_pages(label=run_iso, db=db, push=True)
                except Exception as exc:
                    pages_ok, pages_msg = (False, sanitize_secret_text(f"pages_error:{exc}"))

            tg_ok, tg_msg = (False, "skipped")
            if notify_telegram:
                try:
                    html_msg = format_daily_telegram_html(
                        run_date=run_iso,
                        mode=mode,
                        is_trading_day=is_open,
                        holiday_reason=holiday_reason,
                        regime=regime.to_dict(),
                        nav=nav,
                        executed_trades=executed_trades,
                        rejected_actions=rejected_actions,
                        positions=final_positions,
                        prices=exec_prices,
                        market_diagnosis=decision_data.get("market_diagnosis", ""),
                        leaders=context["radar"]["leaders"],
                        llm_provider=llm_provider,
                    )
                    tg_ok, tg_msg = send_telegram_message(html_msg)
                except Exception as exc:
                    tg_ok, tg_msg = (False, sanitize_secret_text(f"telegram_error:{exc}"))

            status = "completed" if llm_provider != "failed" else "partial"
            safe_errors = [sanitize_secret_text(e) for e in all_errors[:10]]
            summary = sanitize_secret_text(
                f"{regime.regime} | NAV {int(nav['total_nav']):,}원 ({nav['cumulative_return_pct']:+.2f}%, "
                f"알파 {nav['alpha_pct']:+.2f}%p) | 체결 {len(executed_trades)}건 | Pages:{'OK' if pages_ok else pages_msg[:30]} | TG:{'OK' if tg_ok else tg_msg[:30]}"
            )
            db.execute(
                """
                UPDATE runs SET regime = ?, llm_provider = ?, status = ?, summary = ?,
                                error_text = ?, finished_at = ?
                WHERE run_id = ?
                """,
                (
                    regime.regime,
                    llm_provider,
                    status,
                    summary,
                    "; ".join(safe_errors) if safe_errors else None,
                    utc_now(),
                    run_id,
                ),
            )
            return {
                "run_id": run_id,
                "run_date": run_iso,
                "mode": mode,
                "is_trading_day": is_open,
                "holiday_reason": holiday_reason,
                "regime": regime.to_dict(),
                "llm_provider": llm_provider,
                "nav": nav,
                "executed_trades": executed_trades,
                "rejected_actions": rejected_actions,
                "positions": final_positions,
                "facts_count": len(valid_facts),
                "investor_signals_count": len(investor_signals),
                "report_path": report_path_str,
                "price_refresh": price_refresh_meta,
                "pages": {"ok": pages_ok, "message": sanitize_secret_text(pages_msg)},
                "telegram": {"ok": tg_ok, "message": sanitize_secret_text(tg_msg)},
                "errors": safe_errors,
            }
        except Exception as exc:
            safe_exc = sanitize_secret_text(str(exc))
            db.execute(
                "UPDATE runs SET status = 'failed', error_text = ?, finished_at = ? WHERE run_id = ?",
                (safe_exc, utc_now(), run_id),
            )
            if notify_telegram:
                try:
                    send_telegram_message(f"🚨 <b>AI Paper Trader 실행 오류 ({run_iso})</b>\n<code>{safe_exc[:400]}</code>")
                except Exception:
                    pass
            raise


def execute_weekly_cycle(
    audit_date: date | None = None,
    db: Database | None = None,
    notify_telegram: bool = True,
    publish_pages: bool = False,
) -> dict[str, Any]:
    audit_date = audit_date or today_kst()
    db = db or Database()
    audit = run_weekly_self_audit(audit_date, db)
    report_path = write_weekly_markdown_report(audit)
    pages_ok, pages_msg = (False, "skipped")
    if publish_pages:
        try:
            pages_ok, pages_msg = publish_to_github_pages(label=audit["week_id"], db=db, push=True)
        except Exception as exc:
            pages_ok, pages_msg = (False, sanitize_secret_text(f"pages_error:{exc}"))
    tg_ok, tg_msg = (False, "skipped")
    if notify_telegram:
        tg_ok, tg_msg = send_telegram_message(format_weekly_telegram_html(audit))
    return {
        **audit,
        "report_path": str(report_path),
        "pages": {"ok": pages_ok, "message": sanitize_secret_text(pages_msg)},
        "telegram": {"ok": tg_ok, "message": sanitize_secret_text(tg_msg)},
    }
