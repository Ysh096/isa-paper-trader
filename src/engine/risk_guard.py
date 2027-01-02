from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import date
from typing import Any

from ..calendar_krx import next_krx_trading_day
from ..config import get_risk_locks, get_universe
from .regime import RegimeAssessment

DEFENSIVE_CATEGORIES = {"CASH_PARKING", "US_BOND", "COMMODITY_GOLD"}
KR_SECTOR_CATEGORIES = {"KR_SECTOR", "KR_LEVERAGED"}
PARKING_TICKER = "459580.KS"


def _add_krx_trading_days(start: date, n: int) -> date:
    cur = start
    for _ in range(max(1, n)):
        cur = next_krx_trading_day(cur)
    return cur


@dataclass
class ProposedAction:
    ticker: str
    side: str  # BUY | SELL
    target_weight: float | None
    amount_krw: float | None
    reason: str
    thesis_summary: str = ""
    invalidation_condition: str = ""
    evidence_ids: list[int] | None = None
    confidence: float = 0.0
    trigger_type: str = "ai_signal"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _etf_map(universe: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {e["ticker"]: e for e in universe["etfs"]}


def generate_mandatory_risk_actions(
    run_date: date,
    positions: dict[str, dict[str, Any]],
    prices: dict[str, float],
    total_nav: float,
    mdd_pct: float,
    regime: RegimeAssessment,
    existing_lockdown_until: str | None = None,
    emergency_cut_active: bool = False,
    universe: dict[str, Any] | None = None,
    risk_locks: dict[str, Any] | None = None,
) -> tuple[list[ProposedAction], str | None, bool]:
    """
    AI 판단 이전에 하드코딩 리스크 락(손절 · 트레일링 스탑 · 국면 레버리지 0% · MDD 비상 감축)을 강제 생성.
    - 락다운(-13%): 최초 발동 시 정확히 5 KRX 거래일 고정 (매 실행마다 무한 연장 방지)
    - 비상 감축(-18%): 하락 에피소드당 1회만 발동 (위험자산 합산 <= 50% 목표), MDD가 -8% 이상 회복 시 재무장
    Returns (mandatory_sell_actions, new_lockdown_until_iso_or_None, next_emergency_cut_active).
    """
    universe = universe or get_universe()
    risk_locks = risk_locks or get_risk_locks()
    etfs = _etf_map(universe)
    sl = risk_locks["stop_loss"]
    cb = risk_locks["circuit_breaker"]

    mandatory: list[ProposedAction] = []
    sold_tickers: set[str] = set()
    new_lockdown_until: str | None = None
    next_emergency_active = emergency_cut_active

    # MDD가 -8% 이상 회복되면 비상 감축 플래그 재무장
    if mdd_pct > float(cb["mdd_warning_pct"]) * 100.0:
        next_emergency_active = False

    already_locked = bool(existing_lockdown_until and run_date.isoformat() <= existing_lockdown_until)
    if mdd_pct <= float(cb["mdd_lockdown_pct"]) * 100.0 and not already_locked:
        new_lockdown_until = _add_krx_trading_days(run_date, 5).isoformat()

    for ticker, pos in positions.items():
        qty = int(pos["quantity"])
        if qty <= 0 or ticker not in prices:
            continue
        meta = etfs.get(ticker, {})
        price = float(prices[ticker])
        avg = float(pos["avg_price"])
        peak = max(float(pos["peak_price"]), price)
        is_lev = float(meta.get("leverage", 1.0)) > 1.0
        is_inv = bool(meta.get("is_inverse", False))
        cat = meta.get("category", "")

        ret_from_avg = (price - avg) / avg if avg > 0 else 0.0
        peak_ret = (peak - avg) / avg if avg > 0 else 0.0
        dd_from_peak = (price - peak) / peak if peak > 0 else 0.0

        # 1) 하드 손절 (파킹 ETF 제외)
        if cat != "CASH_PARKING":
            stop_lim = float(sl["leveraged_etf_stop_pct"] if is_lev else sl["standard_etf_stop_pct"])
            if ret_from_avg <= stop_lim:
                mandatory.append(
                    ProposedAction(
                        ticker=ticker,
                        side="SELL",
                        target_weight=0.0,
                        amount_krw=qty * price,
                        reason=f"[하드 손절] 매수가 대비 {ret_from_avg*100:.1f}% (한도 {stop_lim*100:.1f}%)",
                        confidence=1.0,
                        trigger_type="stop_loss",
                    )
                )
                sold_tickers.add(ticker)
                continue

            # 2) 트레일링 스탑
            if peak_ret >= float(sl["trailing_stop_activate_pct"]):
                tr_lim = float(sl["leveraged_trailing_drawdown_pct"] if is_lev else sl["trailing_stop_drawdown_pct"])
                if dd_from_peak <= tr_lim:
                    mandatory.append(
                        ProposedAction(
                            ticker=ticker,
                            side="SELL",
                            target_weight=0.0,
                            amount_krw=qty * price,
                            reason=f"[트레일링 스탑] 고점 수익 +{peak_ret*100:.1f}% 후 고점 대비 {dd_from_peak*100:.1f}% 하락",
                            confidence=1.0,
                            trigger_type="trailing_stop",
                        )
                    )
                    sold_tickers.add(ticker)
                    continue

        # 3) RISK_OFF 또는 서킷브레이커로 레버리지 상한이 0%일 때 강제 청산
        if is_lev and not is_inv and regime.max_leveraged_weight <= 0.0:
            mandatory.append(
                ProposedAction(
                    ticker=ticker,
                    side="SELL",
                    target_weight=0.0,
                    amount_krw=qty * price,
                    reason=f"[국면/글라이드패스 레버리지 0% 강제] {regime.regime} ({regime.glide_label})",
                    confidence=1.0,
                    trigger_type="regime_cap",
                )
            )
            sold_tickers.add(ticker)
            continue

        # 4) 비-RISK_OFF 국면에서 인버스 ETF 보유 시 강제 청산
        if is_inv and not regime.allow_inverse:
            mandatory.append(
                ProposedAction(
                    ticker=ticker,
                    side="SELL",
                    target_weight=0.0,
                    amount_krw=qty * price,
                    reason=f"[인버스 금지 국면 청산] {regime.regime}에서 인버스 보유 불가",
                    confidence=1.0,
                    trigger_type="regime_cap",
                )
            )
            sold_tickers.add(ticker)
            continue

    # 5) MDD 비상 서킷브레이커 (-18%): 하락 에피소드당 1회만 위험자산 50% 강제 축소 (연쇄 반토막 방지)
    if mdd_pct <= float(cb["mdd_emergency_pct"]) * 100.0 and total_nav > 0 and not next_emergency_active:
        next_emergency_active = True
        for ticker, pos in positions.items():
            if ticker in sold_tickers or ticker not in prices:
                continue
            meta = etfs.get(ticker, {})
            if meta.get("category") in DEFENSIVE_CATEGORIES:
                continue
            val = int(pos["quantity"]) * float(prices[ticker])
            if val > 0:
                mandatory.append(
                    ProposedAction(
                        ticker=ticker,
                        side="SELL",
                        target_weight=round((val * 0.5) / total_nav, 4),
                        amount_krw=val * 0.5,
                        reason=f"[비상 서킷브레이커] 포트폴리오 MDD {mdd_pct:.1f}% 도달 → 위험자산 50% 강제 축소(1회)",
                        confidence=1.0,
                        trigger_type="circuit_breaker",
                    )
                )

    return mandatory, new_lockdown_until, next_emergency_active


def validate_and_filter_actions(
    run_date: date,
    proposed: list[ProposedAction],
    cash: float,
    positions: dict[str, dict[str, Any]],
    prices: dict[str, float],
    regime: RegimeAssessment,
    valid_fact_ids: set[int],
    fact_tiers: dict[int, str] | None = None,
    lockdown_until: str | None = None,
    cooldown_tickers: set[str] | None = None,
    allow_initial_deploy: bool | None = None,
    universe: dict[str, Any] | None = None,
    risk_locks: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    하드코딩 리스크 락을 통과한 주문만 승인(approved)하고, 위반 주문은 사유와 함께 거부(rejected).
    - SELL을 먼저 처리해 현금/비중을 확보한 뒤 BUY를 순차 검증
    - 손절/강제청산 종목은 당일 및 쿨다운 기간(5거래일) 재매수 원천 차단
    - 매수 현금이 부족하고 CD금리 파킹(459580.KS)을 보유 중이면 자동으로 필요 좌수만큼 매도해 자금 조달
    """
    universe = universe or get_universe()
    risk_locks = risk_locks or get_risk_locks()
    hl = risk_locks["hard_locks"]
    exclude_rhetoric = bool(hl.get("exclude_rhetoric_from_buy_evidence", True))
    min_hard_ev = int(hl.get("min_hard_evidence_for_buy", 1))
    etfs = _etf_map(universe)
    comm_rate = float(universe["account"]["commission_rate"])
    slip_rate = float(universe["account"]["slippage_rate"])
    cooldown_set = set(cooldown_tickers or set())

    sim_cash = float(cash)
    sim_qty: dict[str, int] = {t: int(p["quantity"]) for t, p in positions.items() if int(p["quantity"]) > 0}

    def calc_nav() -> float:
        return sim_cash + sum(q * float(prices.get(t, 0.0)) for t, q in sim_qty.items())

    initial_nav = calc_nav()
    if initial_nav <= 0:
        return [], [{"action": a.to_dict(), "reject_reason": "계좌 순자산 0 이하"} for a in proposed]

    is_lockdown = bool(lockdown_until and run_date.isoformat() <= lockdown_until)
    approved: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    ai_turnover = 0.0
    # Day 1 최초 구축(allow_initial_deploy=True 또는 미지정 시 전액 현금 상태)에서만 97% 허용, 이후 45% 엄격 제한
    if allow_initial_deploy is None:
        is_initial_deploy = len(sim_qty) == 0
    else:
        is_initial_deploy = bool(allow_initial_deploy)
    turnover_limit_ratio = 0.97 if is_initial_deploy else float(hl["max_daily_turnover_ratio"])
    max_turnover_krw = initial_nav * turnover_limit_ratio

    # SELL 먼저, BUY 나중 (긴급 리스크 청산 우선)
    ordered = sorted(
        proposed,
        key=lambda a: (0 if a.side == "SELL" and a.trigger_type != "ai_signal" else 1 if a.side == "SELL" else 2),
    )

    # 당일 강제 청산 종목도 즉시 쿨다운에 추가 (같은 날 재매수 차단)
    for act in ordered:
        if act.side.upper() == "SELL" and act.trigger_type in {"stop_loss", "trailing_stop", "regime_cap", "circuit_breaker"}:
            cooldown_set.add(act.ticker)

    for act in ordered:
        ticker = act.ticker
        side = act.side.upper()
        meta = etfs.get(ticker)
        if not meta:
            rejected.append({"action": act.to_dict(), "reject_reason": f"유니버스 외 종목 거부: {ticker}"})
            continue
        price = prices.get(ticker)
        if price is None or price <= 0:
            rejected.append({"action": act.to_dict(), "reject_reason": f"유효 시세 없음: {ticker}"})
            continue

        is_emergency = act.trigger_type != "ai_signal"
        cur_qty = sim_qty.get(ticker, 0)
        cur_nav = calc_nav()
        cat = meta["category"]
        is_lev = float(meta["leverage"]) > 1.0
        is_inv = bool(meta["is_inverse"])
        is_def = cat in DEFENSIVE_CATEGORIES

        if side == "SELL":
            if cur_qty <= 0:
                rejected.append({"action": act.to_dict(), "reject_reason": "미보유 종목 매도 요청"})
                continue
            # 정치 구두 발언(political_rhetoric)만 근거로 한 AI 패닉 매도 차단 (긴급 리스크 청산 및 파킹 매도는 예외)
            if (
                exclude_rhetoric
                and not is_emergency
                and cat != "CASH_PARKING"
                and fact_tiers is not None
                and act.evidence_ids
            ):
                cited_valid = {int(i) for i in act.evidence_ids if int(i) in valid_fact_ids}
                if cited_valid and all(fact_tiers.get(i, "hard_data") == "political_rhetoric" for i in cited_valid):
                    rejected.append(
                        {
                            "action": act.to_dict(),
                            "reject_reason": "정치 발언 노이즈 매도 차단: 구두 발언(political_rhetoric)만 근거로 매도 불가 (실측·발효 근거 필요)",
                        }
                    )
                    continue
            if act.target_weight is not None:
                target_val = max(0.0, float(act.target_weight) * cur_nav)
                sell_val = max(0.0, cur_qty * price - target_val)
            elif act.amount_krw is not None:
                sell_val = min(cur_qty * price, max(0.0, float(act.amount_krw)))
            else:
                sell_val = cur_qty * price

            if not is_emergency and sell_val < float(hl["min_trade_amount_krw"]) and act.target_weight != 0.0:
                rejected.append({"action": act.to_dict(), "reject_reason": f"최소 거래금액({int(hl['min_trade_amount_krw']):,}원) 미만"})
                continue

            exec_price = price * (1.0 - slip_rate)
            qty = cur_qty if act.target_weight == 0.0 else min(cur_qty, int(sell_val // price))
            if qty <= 0:
                rejected.append({"action": act.to_dict(), "reject_reason": "매도 수량 0주"})
                continue

            gross = qty * exec_price
            counts_turnover = (not is_emergency) and (cat != "CASH_PARKING")
            if counts_turnover and ai_turnover + gross > max_turnover_krw:
                rejected.append({"action": act.to_dict(), "reject_reason": f"일일 최대 회전율({int(turnover_limit_ratio*100)}%) 초과"})
                continue

            commission = gross * comm_rate
            sim_cash += gross - commission
            sim_qty[ticker] = cur_qty - qty
            if counts_turnover:
                ai_turnover += gross
            approved.append({**act.to_dict(), "quantity": qty, "estimated_amount_krw": round(gross, 0)})
            continue

        # ── BUY 검증 ──
        if side != "BUY":
            rejected.append({"action": act.to_dict(), "reject_reason": f"알 수 없는 주문 방향: {side}"})
            continue

        # 0) 손절·강제청산 쿨다운 체크 (당일 및 5거래일 재매수 차단)
        if ticker in cooldown_set and not is_def:
            rejected.append({"action": act.to_dict(), "reject_reason": "손절/강제청산 쿨다운(5거래일) 중 재매수 금지"})
            continue

        # 1) 락다운 체크 (방어자산 파킹/금/국채만 허용)
        if is_lockdown and not is_def:
            rejected.append({"action": act.to_dict(), "reject_reason": f"MDD 락다운 기간({lockdown_until}까지) 신규 위험자산 매수 금지"})
            continue

        # 2) 인버스 허용 여부
        if is_inv and not regime.allow_inverse:
            rejected.append({"action": act.to_dict(), "reject_reason": f"{regime.regime} 국면에서 인버스 ETF 매수 금지"})
            continue

        # 3) Fact-First 근거 게이트 (방어자산 파킹은 예외, 위험자산 매수는 중복 제거 후 검증된 팩트 2개 + 실측 hard_data 최소 1개 + 정치 구두 발언 제외 + 확신도 0.62 이상 필수)
        if not is_def:
            ev_ids = {int(i) for i in (act.evidence_ids or []) if int(i) in valid_fact_ids}
            min_ev = int(hl["min_evidence_count_for_buy"])
            if fact_tiers is not None and exclude_rhetoric:
                effective_ids = {i for i in ev_ids if fact_tiers.get(i, "hard_data") != "political_rhetoric"}
                if len(effective_ids) < min_ev:
                    reason_msg = (
                        f"정치 발언 노이즈 차단: 구두 발언 제외 유효 팩트 {len(effective_ids)}개 < 최소 {min_ev}개"
                        if len(ev_ids) >= min_ev
                        else f"근거 부족(Fact-First 락): 검증된 팩트 {len(effective_ids)}개 < 최소 {min_ev}개"
                    )
                    rejected.append({"action": act.to_dict(), "reject_reason": reason_msg})
                    continue
                hard_ids = {i for i in effective_ids if fact_tiers.get(i, "hard_data") == "hard_data"}
                if len(hard_ids) < min_hard_ev:
                    rejected.append(
                        {
                            "action": act.to_dict(),
                            "reject_reason": f"실측 근거 부족(Hard Data 락): 실측·업황 팩트 {len(hard_ids)}개 < 최소 {min_hard_ev}개",
                        }
                    )
                    continue
            elif len(ev_ids) < min_ev:
                rejected.append(
                    {
                        "action": act.to_dict(),
                        "reject_reason": f"근거 부족(Fact-First 락): 검증된 팩트 {len(ev_ids)}개 < 최소 {min_ev}개",
                    }
                )
                continue
            if float(act.confidence) < float(hl["min_confidence_for_buy"]):
                rejected.append(
                    {
                        "action": act.to_dict(),
                        "reject_reason": f"확신도 부족: {act.confidence:.2f} < 최소 {hl['min_confidence_for_buy']:.2f}",
                    }
                )
                continue

        # 4) 목표 금액 산출 & 비중 한도 클램핑
        cur_val = cur_qty * price
        if act.target_weight is not None:
            desired_val = max(0.0, float(act.target_weight) * cur_nav - cur_val)
        elif act.amount_krw is not None:
            desired_val = max(0.0, float(act.amount_krw))
        else:
            rejected.append({"action": act.to_dict(), "reject_reason": "목표 비중 또는 금액 미지정"})
            continue

        # 단일 종목 상한
        single_cap = float(meta["max_weight"])
        if is_lev and not is_inv:
            single_cap = min(single_cap, float(hl["max_single_leveraged_weight"]), regime.max_leveraged_weight)
        elif is_inv:
            single_cap = min(single_cap, float(hl["max_inverse_weight"]))
        elif cat not in {"US_CORE", "CASH_PARKING"}:
            single_cap = min(single_cap, float(hl["max_single_etf_weight"]))

        max_add_single = max(0.0, single_cap * cur_nav - cur_val)
        buy_budget = min(desired_val, max_add_single)

        # 레버리지 합산 상한
        if is_lev and not is_inv:
            cur_lev_val = sum(
                q * float(prices.get(t, 0.0))
                for t, q in sim_qty.items()
                if float(etfs.get(t, {}).get("leverage", 1.0)) > 1.0 and not bool(etfs.get(t, {}).get("is_inverse", False))
            )
            max_add_lev = max(0.0, regime.max_leveraged_weight * cur_nav - cur_lev_val)
            buy_budget = min(buy_budget, max_add_lev)

        # 한국 수출 섹터 합산 상한 (30%)
        if cat in KR_SECTOR_CATEGORIES:
            cur_kr_val = sum(
                q * float(prices.get(t, 0.0))
                for t, q in sim_qty.items()
                if etfs.get(t, {}).get("category") in KR_SECTOR_CATEGORIES
            )
            max_add_kr = max(0.0, float(hl["max_kr_sector_total_weight"]) * cur_nav - cur_kr_val)
            buy_budget = min(buy_budget, max_add_kr)

        # 위험자산 합산 상한 (국면 + 글라이드패스)
        if not is_def:
            cur_risk_val = sum(
                q * float(prices.get(t, 0.0))
                for t, q in sim_qty.items()
                if etfs.get(t, {}).get("category") not in DEFENSIVE_CATEGORIES
            )
            max_add_risk = max(0.0, regime.max_equity_weight * cur_nav - cur_risk_val)
            buy_budget = min(buy_budget, max_add_risk)

        # 일일 회전율 제한 (CD금리 파킹은 유휴 현금 대기 수단이므로 위험자산 회전율에서 제외)
        counts_turnover = cat != "CASH_PARKING"
        if counts_turnover:
            rem_turnover = max(0.0, max_turnover_krw - ai_turnover)
            buy_budget = min(buy_budget, rem_turnover)

        # 미수 원천 차단 + 최소 현금 버퍼 3% 강제
        # 현금이 부족하고 CD금리 파킹(459580.KS)을 보유 중이면 BUY가 실제 통과할 때만 필요 좌수 매도해 자금 조달
        min_cash_keep = cur_nav * float(hl["min_cash_buffer_ratio"])
        avail_cash = max(0.0, sim_cash - min_cash_keep)
        exec_price = price * (1.0 + slip_rate)
        needed_total = buy_budget * (1.0 + comm_rate)
        pending_funding_sell: dict[str, Any] | None = None
        pending_park_shares = 0
        pending_park_net = 0.0
        if ticker != PARKING_TICKER and needed_total > avail_cash and sim_qty.get(PARKING_TICKER, 0) > 0 and prices.get(PARKING_TICKER, 0) > 0:
            park_px = float(prices[PARKING_TICKER])
            park_exec = park_px * (1.0 - slip_rate)
            net_per_share = park_exec * (1.0 - comm_rate)
            shortfall = needed_total - avail_cash
            need_shares = min(sim_qty[PARKING_TICKER], int((shortfall + net_per_share - 1) // net_per_share))
            if need_shares > 0:
                p_gross = need_shares * park_exec
                p_comm = p_gross * comm_rate
                pending_park_shares = need_shares
                pending_park_net = p_gross - p_comm
                pending_funding_sell = {
                    **ProposedAction(
                        ticker=PARKING_TICKER,
                        side="SELL",
                        target_weight=None,
                        amount_krw=round(p_gross, 0),
                        reason=f"[자동 자금 조달] {meta['name']} 매수 재원 확보를 위한 CD금리 파킹 {need_shares}주 매도",
                        confidence=1.0,
                        trigger_type="auto_funding",
                    ).to_dict(),
                    "quantity": need_shares,
                    "estimated_amount_krw": round(p_gross, 0),
                }
                avail_cash = max(0.0, (sim_cash + pending_park_net) - min_cash_keep)

        max_spendable = avail_cash / (1.0 + comm_rate)
        buy_budget = min(buy_budget, max_spendable)

        if buy_budget < float(hl["min_trade_amount_krw"]):
            rejected.append(
                {
                    "action": act.to_dict(),
                    "reject_reason": f"한도/현금 적용 후 매수 가능액({int(buy_budget):,}원)이 최소 거래금액({int(hl['min_trade_amount_krw']):,}원) 미만",
                }
            )
            continue

        qty = int(buy_budget // exec_price)
        if qty <= 0:
            rejected.append({"action": act.to_dict(), "reject_reason": f"1주 매수가({int(exec_price):,}원) 대비 예산 부족"})
            continue

        gross = qty * exec_price
        commission = gross * comm_rate
        total_cost = gross + commission
        projected_cash = sim_cash + pending_park_net
        if total_cost > projected_cash:  # 절대 미수 불가 최종 이중 잠금
            rejected.append({"action": act.to_dict(), "reject_reason": "미수 방지 락: 가용 현금 초과"})
            continue

        if pending_funding_sell is not None and pending_park_shares > 0:
            sim_cash += pending_park_net
            sim_qty[PARKING_TICKER] -= pending_park_shares
            approved.append(pending_funding_sell)

        sim_cash -= total_cost
        sim_qty[ticker] = cur_qty + qty
        if counts_turnover:
            ai_turnover += gross
        approved.append({**act.to_dict(), "quantity": qty, "estimated_amount_krw": round(gross, 0)})

    return approved, rejected
