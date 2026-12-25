from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import date
from typing import Any

from ..calendar_krx import months_elapsed
from ..config import get_risk_locks, get_universe


@dataclass
class RegimeAssessment:
    run_date: str
    regime: str  # RISK_ON | ROTATION | COMMODITY | RISK_OFF
    glide_month: int
    glide_label: str
    vix: float | None
    spx_above_ma20: bool
    spx_above_ma60: bool
    ndx_above_ma60: bool
    commodity_momentum: float
    max_leveraged_weight: float
    max_equity_weight: float
    min_defensive_weight: float
    allow_inverse: bool
    rationale: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def get_glide_path(run_date: date, start_date_iso: str, risk_locks: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    m = months_elapsed(start_date_iso, run_date)
    glide_list = risk_locks["glide_path"]
    for g in glide_list:
        if g["from_month"] <= m <= g["to_month"]:
            return m, g
    return m, glide_list[-1]


def classify_regime(
    run_date: date,
    macro_snapshots: dict[str, dict[str, Any]],
    mdd_pct: float = 0.0,
    universe: dict[str, Any] | None = None,
    risk_locks: dict[str, Any] | None = None,
) -> RegimeAssessment:
    """
    수치 기반 4대 시장 국면(Regime) 결정론적 판정 + 16개월 Glide Path + MDD 서킷브레이커 반영.
    """
    universe = universe or get_universe()
    risk_locks = risk_locks or get_risk_locks()

    spx = macro_snapshots.get("SP500", {})
    ndx = macro_snapshots.get("NASDAQ100", {})
    vix_snap = macro_snapshots.get("VIX", {})
    tnx = macro_snapshots.get("US10Y", {})
    wti = macro_snapshots.get("WTI", {})
    copper = macro_snapshots.get("COPPER", {})
    gold = macro_snapshots.get("GOLD", {})

    vix = vix_snap.get("close_price")
    vix_5d = vix_snap.get("change_5d_pct") or 0.0

    def _above(snap: dict[str, Any], ma_key: str) -> bool:
        c, ma = snap.get("close_price"), snap.get(ma_key)
        if c is None or ma is None:
            return True
        return float(c) >= float(ma)

    spx_above_ma20 = _above(spx, "ma20")
    spx_above_ma60 = _above(spx, "ma60")
    ndx_above_ma60 = _above(ndx, "ma60")
    spx_20d = float(spx.get("change_20d_pct") or 0.0)
    tnx_20d = float(tnx.get("change_20d_pct") or 0.0)

    comm_changes = [
        float(x.get("change_20d_pct"))
        for x in (wti, copper, gold)
        if x.get("change_20d_pct") is not None
    ]
    commodity_momentum = sum(comm_changes) / len(comm_changes) if comm_changes else 0.0

    reasons: list[str] = []
    if vix is not None:
        reasons.append(f"VIX {vix:.1f} (5D {vix_5d:+.1f}%)")
    reasons.append(f"S&P500 MA20 {'상회' if spx_above_ma20 else '하회'} / MA60 {'상회' if spx_above_ma60 else '하회'} (20D {spx_20d:+.1f}%)")
    reasons.append(f"NASDAQ100 MA60 {'상회' if ndx_above_ma60 else '하회'}")
    reasons.append(f"원자재(WTI·구리·금) 20D 평균 {commodity_momentum:+.1f}%")

    # 핵심 매크로 시세가 완전히 비어 있으면 안전 우선(Fail-Safe: RISK_OFF) 처리
    core_missing = spx.get("close_price") is None and ndx.get("close_price") is None
    if core_missing:
        regime = "RISK_OFF"
        reasons.append("판정: 핵심 지수 데이터 누락(Fail-Safe RISK_OFF) — 데이터 복구 전 레버리지 0% 방어")
    # 결정론적 4대 국면 분류
    # MA60 아래여도 MA20을 회복하며 VIX가 안정된 반등 구간은 RISK_OFF가 아닌 ROTATION(회복·순환매)으로 판정
    elif (
        (vix is not None and vix >= 25.0)
        or (vix is not None and vix >= 21.0 and vix_5d >= 20.0)
        or (not spx_above_ma60 and not ndx_above_ma60 and not spx_above_ma20)
        or spx_20d <= -5.0
    ):
        regime = "RISK_OFF"
        reasons.append("판정: 하락·충격 방어 국면(RISK_OFF) — 레버리지 0% 강제, 현금·CD파킹·금·국채 우선")
    elif commodity_momentum >= 5.0 and (tnx_20d >= 3.0 or not spx_above_ma20):
        regime = "COMMODITY"
        reasons.append("판정: 인플레·원자재 강세 국면(COMMODITY) — 원유·구리·금·방산·실물 비중 확대")
    elif spx_above_ma20 and spx_above_ma60 and ndx_above_ma60 and (vix is None or vix < 19.0):
        regime = "RISK_ON"
        reasons.append("판정: 상승 추세 국면(RISK_ON) — 미국 빅테크·반도체·주도 섹터 + 2x 레버리지 허용")
    else:
        regime = "ROTATION"
        reasons.append("판정: 박스권·섹터 순환 국면(ROTATION) — 레버리지 축소, 근본 업황 우위 섹터 선별")

    base = risk_locks["regime_limits"][regime]
    glide_month, glide = get_glide_path(run_date, universe["account"]["start_date"], risk_locks)

    max_lev = min(
        float(risk_locks["hard_locks"]["max_total_leveraged_weight"]),
        float(base["max_leveraged_weight"]) * float(glide["leveraged_cap_multiplier"]),
    )
    max_eq = float(base["max_equity_risk_weight"]) * float(glide["equity_cap_multiplier"])
    min_def = max(float(base["min_defensive_weight"]), round(1.0 - max_eq, 4))
    allow_inv = bool(base["allow_inverse"]) and glide_month <= 14

    # 포트폴리오 MDD 서킷브레이커 오버라이드
    cb = risk_locks["circuit_breaker"]
    if mdd_pct <= float(cb["mdd_lockdown_pct"]) * 100.0:
        max_lev = 0.0
        max_eq = min(max_eq, 0.50)
        min_def = max(min_def, 0.50)
        reasons.append(f"서킷브레이커 발동(MDD {mdd_pct:.1f}%): 레버리지 0% 강제")
    elif mdd_pct <= float(cb["mdd_warning_pct"]) * 100.0:
        max_lev = round(max_lev * 0.5, 4)
        reasons.append(f"MDD 경고({mdd_pct:.1f}%): 레버리지 한도 50% 축소")

    return RegimeAssessment(
        run_date=run_date.isoformat(),
        regime=regime,
        glide_month=glide_month,
        glide_label=glide["label"],
        vix=round(float(vix), 2) if vix is not None else None,
        spx_above_ma20=spx_above_ma20,
        spx_above_ma60=spx_above_ma60,
        ndx_above_ma60=ndx_above_ma60,
        commodity_momentum=round(commodity_momentum, 2),
        max_leveraged_weight=round(max_lev, 4),
        max_equity_weight=round(max_eq, 4),
        min_defensive_weight=round(min_def, 4),
        allow_inverse=allow_inv,
        rationale=" | ".join(reasons),
    )
