"""KRX trading calendar + 4-regime classifier + 16-month glide path + MDD overrides."""
from __future__ import annotations

from datetime import date

import pytest

from src.calendar_krx import (
    _krx_special_holidays,
    is_krx_trading_day,
    last_krx_trading_day,
    months_elapsed,
    next_krx_trading_day,
)
from src.engine.regime import classify_regime, get_glide_path
from tests import (
    START_DATE_ISO,
    isolate_environment,
    macro_snap,
    real_universe,
    real_risk_locks,
    risk_on_macros,
)

WEEKEND = "주말(토/일)"
YEAR_END = "연말 휴장일(KRX)"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    attempts = isolate_environment(monkeypatch, tmp_path)
    yield
    assert not attempts, f"live external call attempted: {attempts}"


@pytest.fixture
def universe():
    return real_universe()


@pytest.fixture
def locks():
    return real_risk_locks()


def _classify(run_date: date, macros, locks, universe, mdd_pct: float = 0.0):
    return classify_regime(run_date, macros, mdd_pct=mdd_pct, universe=universe, risk_locks=locks)


# ═════════════════════════════════════════════════════════════════════════════
# 1. KRX calendar
# ═════════════════════════════════════════════════════════════════════════════


class TestKrxCalendar:
    def test_normal_weekday_is_trading_day(self):
        # 2026-12-28 (Mon) — official Day 1 of the 16-month run
        assert date(2026, 12, 28).weekday() == 0
        assert is_krx_trading_day(date(2026, 12, 28)) == (True, "개장일")

    @pytest.mark.parametrize("d", [date(2026, 12, 26), date(2026, 12, 27), date(2027, 1, 2), date(2027, 1, 3)])
    def test_weekend_is_closed(self, d):
        assert d.weekday() >= 5
        assert is_krx_trading_day(d) == (False, WEEKEND)

    def test_christmas_2026_is_public_holiday(self):
        d = date(2026, 12, 25)  # Friday
        assert d.weekday() == 4
        is_open, reason = is_krx_trading_day(d)
        assert is_open is False
        assert reason.startswith("공휴일(")

    def test_new_year_2027_is_public_holiday(self):
        is_open, reason = is_krx_trading_day(date(2027, 1, 1))
        assert is_open is False
        assert reason.startswith("공휴일(")

    def test_year_end_closing_2026_12_31(self):
        d = date(2026, 12, 31)  # Thursday, not a statutory holiday → KRX-specific closure
        assert d.weekday() == 3
        assert is_krx_trading_day(d) == (False, YEAR_END)

    def test_labor_day_2027_05_01_is_closed(self):
        d = date(2027, 5, 1)
        # Registered as a KRX special closure regardless of weekday…
        assert d in _krx_special_holidays(2027)
        # …and 2027-05-01 is a Saturday, so the weekend rule reports it first.
        assert d.weekday() == 5
        assert is_krx_trading_day(d) == (False, WEEKEND)

    def test_labor_day_on_a_weekday_is_closed(self):
        d = date(2026, 5, 1)  # Friday
        assert d.weekday() == 4
        is_open, reason = is_krx_trading_day(d)
        assert is_open is False
        # holidays>=0.6x ships May 1 as a KR holiday; older versions fall back to the KRX special list.
        assert reason.startswith("공휴일(") or reason == "근로자의 날(KRX 휴장)"

    @pytest.mark.parametrize(
        "year, expected_close",
        [
            (2026, date(2026, 12, 31)),  # Thu
            (2027, date(2027, 12, 31)),  # Fri
            (2022, date(2022, 12, 30)),  # Dec 31 = Sat → Fri 30th (matches real KRX 2022 calendar)
            (2028, date(2028, 12, 29)),  # Dec 31 = Sun → Fri 29th
        ],
    )
    def test_year_end_closure_shifts_to_previous_friday_on_weekends(self, year, expected_close):
        assert expected_close in _krx_special_holidays(year)
        assert expected_close.weekday() <= 4
        assert is_krx_trading_day(expected_close) == (False, YEAR_END)

    @pytest.mark.parametrize("d", [date(2026, 12, 24), date(2026, 12, 29), date(2026, 12, 30), date(2027, 1, 4)])
    def test_regular_weekdays_around_holidays_are_open(self, d):
        assert is_krx_trading_day(d) == (True, "개장일")

    def test_last_trading_day_skips_christmas_and_weekend(self):
        # Sun 27 → Sat 26 → Fri 25 (Christmas) → Thu 24
        assert last_krx_trading_day(date(2026, 12, 27)) == date(2026, 12, 24)
        assert last_krx_trading_day(date(2026, 12, 28)) == date(2026, 12, 28)

    def test_next_trading_day_skips_year_end_new_year_and_weekend(self):
        # Wed 30 → Thu 31 (year-end) → Fri 1 (New Year) → Sat/Sun → Mon 4
        assert next_krx_trading_day(date(2026, 12, 30)) == date(2027, 1, 4)
        assert next_krx_trading_day(date(2026, 12, 24)) == date(2026, 12, 28)


class TestMonthsElapsed:
    """months_elapsed = int(elapsed_days // 30.4375) + 1 (average-month length, NOT calendar months)."""

    @pytest.mark.parametrize(
        "current, expected",
        [
            (date(2026, 12, 28), 1),  # day 0
            (date(2026, 12, 31), 1),
            (date(2027, 1, 4), 1),  # day 7 — calendar-month logic used to say 2
            (date(2027, 1, 27), 1),  # day 30 (last day of month 1)
            (date(2027, 1, 28), 2),  # day 31 ≥ 30.4375
            (date(2027, 11, 30), 12),  # calendar-month logic used to say 12 too
            (date(2027, 12, 1), 12),  # calendar-month logic used to say 13
            (date(2027, 12, 28), 12),  # day 365 < 365.25
            (date(2027, 12, 29), 13),  # day 366
            (date(2028, 2, 27), 14),  # day 426
            (date(2028, 2, 28), 15),  # day 427 ≥ 426.125
            (date(2028, 4, 27), 16),  # day 486
            (date(2028, 4, 28), 17),  # day 487 = 16 × 30.4375 → account end_date is month 17
        ],
    )
    def test_elapsed_days_month_index(self, current, expected):
        assert months_elapsed(START_DATE_ISO, current) == expected

    def test_matches_elapsed_days_formula_over_whole_horizon(self):
        start = date.fromisoformat(START_DATE_ISO)
        for offset in range(0, 520):
            current = date.fromordinal(start.toordinal() + offset)
            assert months_elapsed(START_DATE_ISO, current) == int(offset // 30.4375) + 1

    def test_is_monotonic_and_never_skips_a_month(self):
        start = date.fromisoformat(START_DATE_ISO)
        prev = 1
        for offset in range(0, 488):  # day 0 … day 487 (account end_date 2028-04-28)
            m = months_elapsed(START_DATE_ISO, date.fromordinal(start.toordinal() + offset))
            assert m in (prev, prev + 1)
            prev = m
        assert prev == 17

    def test_dates_before_start_are_clamped_to_month_1(self):
        assert months_elapsed(START_DATE_ISO, date(2026, 12, 26)) == 1
        assert months_elapsed(START_DATE_ISO, date(2026, 6, 1)) == 1


# ═════════════════════════════════════════════════════════════════════════════
# 2. Configuration contract (regression guard for a bug found during QA)
# ═════════════════════════════════════════════════════════════════════════════


def test_regime_engine_runs_on_real_risk_locks_config():
    """classify_regime() with the production config (no injected risk_locks).

    Regression guard: src/engine/regime.py:117 originally read
    ``base["max_equity_weight"]`` while config/risk_locks.yaml names the key
    ``max_equity_risk_weight`` → KeyError on *every* daily run.
    """
    ra = classify_regime(date(2026, 12, 28), risk_on_macros())
    assert ra.regime == "RISK_ON"
    assert ra.max_equity_weight == pytest.approx(0.95)


def test_every_regime_limits_block_has_required_keys():
    """Documents the schema the regime engine needs from risk_locks.yaml."""
    locks = real_risk_locks()
    for name in ("RISK_ON", "ROTATION", "COMMODITY", "RISK_OFF"):
        block = locks["regime_limits"][name]
        for key in ("max_equity_risk_weight", "max_leveraged_weight", "min_defensive_weight", "allow_inverse"):
            assert key in block, f"{name} missing {key}"


# ═════════════════════════════════════════════════════════════════════════════
# 3. Four-regime deterministic classifier
# ═════════════════════════════════════════════════════════════════════════════

D1 = date(2026, 12, 28)  # glide month 1 → multipliers 1.0


def _rotation_macros():
    m = risk_on_macros()
    # S&P below MA20 but still above MA60, VIX elevated but < 22 → no RISK_ON, no RISK_OFF
    m["SP500"] = macro_snap(5880.0, ma20=5900.0, ma60=5800.0, d20=-1.0, symbol="^GSPC", name="SP500")
    m["VIX"] = macro_snap(20.5, d5=3.0, symbol="^VIX", name="VIX")
    return m


def _commodity_macros():
    m = risk_on_macros()
    m["VIX"] = macro_snap(18.0, d5=1.0, symbol="^VIX", name="VIX")
    m["US10Y"] = macro_snap(4.6, d20=4.0, symbol="^TNX", name="US10Y")  # yields +4% / 20D
    m["WTI"] = macro_snap(85.0, d20=9.0, symbol="CL=F", name="WTI")
    m["COPPER"] = macro_snap(5.2, d20=6.0, symbol="HG=F", name="COPPER")
    m["GOLD"] = macro_snap(2800.0, d20=3.0, symbol="GC=F", name="GOLD")  # avg = +6.0%
    return m


def _risk_off_macros():
    m = risk_on_macros()
    m["VIX"] = macro_snap(28.0, d5=35.0, symbol="^VIX", name="VIX")
    return m


class TestFourRegimes:
    def test_risk_on(self, locks, universe):
        ra = _classify(D1, risk_on_macros(), locks, universe)
        assert ra.regime == "RISK_ON"
        assert ra.max_leveraged_weight == pytest.approx(0.35)
        assert ra.max_equity_weight == pytest.approx(0.95)
        assert ra.min_defensive_weight == pytest.approx(0.05)
        assert ra.allow_inverse is False
        assert ra.glide_month == 1
        assert ra.spx_above_ma20 and ra.spx_above_ma60 and ra.ndx_above_ma60
        assert "RISK_ON" in ra.rationale

    def test_rotation(self, locks, universe):
        ra = _classify(D1, _rotation_macros(), locks, universe)
        assert ra.regime == "ROTATION"
        assert ra.spx_above_ma20 is False and ra.spx_above_ma60 is True
        assert ra.max_leveraged_weight == pytest.approx(0.15)
        assert ra.max_equity_weight == pytest.approx(0.78)
        assert ra.min_defensive_weight == pytest.approx(0.22)
        assert ra.allow_inverse is False

    def test_commodity(self, locks, universe):
        ra = _classify(D1, _commodity_macros(), locks, universe)
        assert ra.regime == "COMMODITY"
        assert ra.commodity_momentum == pytest.approx(6.0)
        assert ra.max_leveraged_weight == pytest.approx(0.15)
        assert ra.max_equity_weight == pytest.approx(0.75)
        assert ra.min_defensive_weight == pytest.approx(0.25)
        assert ra.allow_inverse is False

    def test_commodity_also_triggers_when_spx_breaks_ma20(self, locks, universe):
        m = _commodity_macros()
        m["US10Y"] = macro_snap(4.1, d20=0.5, symbol="^TNX", name="US10Y")  # yields calm
        m["SP500"] = macro_snap(5880.0, ma20=5900.0, ma60=5800.0, d20=-1.0, symbol="^GSPC", name="SP500")
        assert _classify(D1, m, locks, universe).regime == "COMMODITY"

    def test_commodity_momentum_below_5pct_is_not_commodity(self, locks, universe):
        m = _commodity_macros()
        m["WTI"] = macro_snap(85.0, d20=4.0, symbol="CL=F", name="WTI")  # avg (4+6+3)/3 = 4.33
        assert _classify(D1, m, locks, universe).regime != "COMMODITY"

    def test_risk_off(self, locks, universe):
        ra = _classify(D1, _risk_off_macros(), locks, universe)
        assert ra.regime == "RISK_OFF"
        assert ra.max_leveraged_weight == 0.0
        assert ra.max_equity_weight == pytest.approx(0.35)
        assert ra.min_defensive_weight == pytest.approx(0.65)
        assert ra.allow_inverse is True

    @pytest.mark.parametrize(
        "patch",
        [
            pytest.param({"VIX": macro_snap(25.0, d5=0.0, name="VIX")}, id="vix>=25"),
            pytest.param({"VIX": macro_snap(21.0, d5=20.0, name="VIX")}, id="vix>=21-and-5d-spike>=20%"),
            pytest.param(
                {
                    "SP500": macro_snap(5700.0, ma20=5900.0, ma60=5800.0, d20=-2.0, name="SP500"),
                    "NASDAQ100": macro_snap(19500.0, ma20=20500.0, ma60=20000.0, name="NASDAQ100"),
                },
                id="spx-below-ma20-and-spx-ndx-below-ma60",
            ),
            pytest.param({"SP500": macro_snap(6000.0, ma20=5900.0, ma60=5800.0, d20=-5.0, name="SP500")}, id="spx-20d<=-5%"),
        ],
    )
    def test_each_risk_off_trigger(self, patch, locks, universe):
        m = risk_on_macros()
        m.update(patch)
        assert _classify(D1, m, locks, universe).regime == "RISK_OFF"

    @pytest.mark.parametrize(
        "patch",
        [
            pytest.param({"VIX": macro_snap(24.9, d5=19.9, name="VIX")}, id="vix<25-spike<20%"),
            pytest.param({"VIX": macro_snap(20.9, d5=40.0, name="VIX")}, id="spike-but-vix<21"),
            pytest.param({"SP500": macro_snap(6000.0, ma20=5900.0, ma60=5800.0, d20=-4.99, name="SP500")}, id="spx-20d>-5%"),
        ],
    )
    def test_just_inside_risk_off_boundaries_is_not_risk_off(self, patch, locks, universe):
        m = risk_on_macros()
        m.update(patch)
        assert _classify(D1, m, locks, universe).regime != "RISK_OFF"

    def test_rebound_above_ma20_while_below_ma60_is_rotation_not_risk_off(self, locks, universe):
        m = risk_on_macros()
        m["SP500"] = macro_snap(5750.0, ma20=5700.0, ma60=5800.0, d20=1.0, name="SP500")
        m["NASDAQ100"] = macro_snap(19500.0, ma20=19400.0, ma60=20000.0, name="NASDAQ100")
        ra = _classify(D1, m, locks, universe)
        assert (ra.spx_above_ma20, ra.spx_above_ma60, ra.ndx_above_ma60) == (True, False, False)
        assert ra.regime == "ROTATION"

    def test_risk_off_takes_precedence_over_commodity(self, locks, universe):
        m = _commodity_macros()
        m["VIX"] = macro_snap(30.0, d5=10.0, name="VIX")
        assert _classify(D1, m, locks, universe).regime == "RISK_OFF"

    def test_vix_exactly_19_is_not_risk_on(self, locks, universe):
        m = risk_on_macros()
        m["VIX"] = macro_snap(19.0, d5=0.0, name="VIX")
        assert _classify(D1, m, locks, universe).regime == "ROTATION"

    def test_only_one_index_below_ma60_is_not_risk_off(self, locks, universe):
        m = risk_on_macros()
        m["NASDAQ100"] = macro_snap(19500.0, ma20=20500.0, ma60=20000.0, name="NASDAQ100")
        assert _classify(D1, m, locks, universe).regime == "ROTATION"

    def test_hard_leverage_cap_never_exceeded(self, locks, universe):
        hard = float(locks["hard_locks"]["max_total_leveraged_weight"])
        for m in (risk_on_macros(), _rotation_macros(), _commodity_macros(), _risk_off_macros()):
            assert _classify(D1, m, locks, universe).max_leveraged_weight <= hard


# ═════════════════════════════════════════════════════════════════════════════
# 4. 16-month glide path
# ═════════════════════════════════════════════════════════════════════════════

GLIDE_CASES = [
    # (run_date, month, label-fragment, lev_cap (RISK_ON), equity_cap (RISK_ON))
    # month = int(elapsed_days // 30.4375) + 1 from 2026-12-28
    (date(2026, 12, 28), 1, "1-12", 0.35, 0.95),
    (date(2027, 6, 14), 6, "1-12", 0.35, 0.95),
    (date(2027, 12, 28), 12, "1-12", 0.35, 0.95),  # last day of month 12 (day 365)
    (date(2027, 12, 29), 13, "13-14", 0.175, 0.8075),  # first day of month 13 (day 366)
    (date(2028, 2, 27), 14, "13-14", 0.175, 0.8075),  # last day of month 14 (day 426)
    (date(2028, 2, 28), 15, "15-16", 0.0, 0.57),  # first day of month 15 (day 427)
    (date(2028, 4, 27), 16, "15-16", 0.0, 0.57),  # last day of month 16 (day 486)
]


class TestGlidePath:
    @pytest.mark.parametrize("run_date, month, label, lev, eq", GLIDE_CASES)
    def test_get_glide_path_band(self, run_date, month, label, lev, eq, locks):
        m, band = get_glide_path(run_date, START_DATE_ISO, locks)
        assert m == month
        assert label in band["label"]

    @pytest.mark.parametrize("run_date, month, label, lev, eq", GLIDE_CASES)
    def test_risk_on_caps_follow_glide_path(self, run_date, month, label, lev, eq, locks, universe):
        ra = _classify(run_date, risk_on_macros(), locks, universe)
        assert ra.regime == "RISK_ON"
        assert ra.glide_month == month
        assert label in ra.glide_label
        assert ra.max_leveraged_weight == pytest.approx(lev)
        assert ra.max_equity_weight == pytest.approx(eq)
        assert ra.min_defensive_weight == pytest.approx(max(0.05, 1.0 - eq))

    @pytest.mark.parametrize("run_date", [date(2028, 2, 28), date(2028, 3, 15), date(2028, 4, 27)])
    @pytest.mark.parametrize("macros_fn", [risk_on_macros, _rotation_macros, _commodity_macros, _risk_off_macros])
    def test_months_15_16_force_zero_leverage_in_every_regime(self, run_date, macros_fn, locks, universe):
        assert _classify(run_date, macros_fn(), locks, universe).max_leveraged_weight == 0.0

    def test_after_month_16_falls_back_to_most_defensive_band(self, locks, universe):
        # account end_date 2028-04-28 is elapsed-day month 17 → must not re-open leverage
        ra = _classify(date(2028, 4, 28), risk_on_macros(), locks, universe)
        assert ra.glide_month == 17
        assert "15-16" in ra.glide_label
        assert ra.max_leveraged_weight == 0.0
        assert ra.max_equity_weight == pytest.approx(0.57)

    def test_rotation_month_13_combines_regime_and_glide(self, locks, universe):
        ra = _classify(date(2028, 1, 10), _rotation_macros(), locks, universe)  # month 13
        assert ra.regime == "ROTATION"
        assert ra.max_leveraged_weight == pytest.approx(0.075)
        assert ra.max_equity_weight == pytest.approx(0.663)
        assert ra.min_defensive_weight == pytest.approx(0.337)

    @pytest.mark.parametrize(
        "run_date, allowed",
        [(date(2026, 12, 28), True), (date(2028, 2, 27), True), (date(2028, 2, 28), False), (date(2028, 4, 27), False)],
    )
    def test_inverse_only_allowed_in_risk_off_up_to_month_14(self, run_date, allowed, locks, universe):
        assert _classify(run_date, _risk_off_macros(), locks, universe).allow_inverse is allowed
        assert _classify(run_date, risk_on_macros(), locks, universe).allow_inverse is False


# ═════════════════════════════════════════════════════════════════════════════
# 5. Portfolio-MDD circuit-breaker overrides
# ═════════════════════════════════════════════════════════════════════════════


class TestMddOverrides:
    @pytest.mark.parametrize("mdd", [0.0, -5.0, -7.99])
    def test_no_override_above_warning(self, mdd, locks, universe):
        ra = _classify(D1, risk_on_macros(), locks, universe, mdd_pct=mdd)
        assert ra.max_leveraged_weight == pytest.approx(0.35)
        assert ra.max_equity_weight == pytest.approx(0.95)
        assert "MDD" not in ra.rationale

    @pytest.mark.parametrize("mdd", [-8.0, -10.0, -12.99])
    def test_warning_halves_leverage_cap(self, mdd, locks, universe):
        ra = _classify(D1, risk_on_macros(), locks, universe, mdd_pct=mdd)
        assert ra.regime == "RISK_ON"
        assert ra.max_leveraged_weight == pytest.approx(0.175)
        assert ra.max_equity_weight == pytest.approx(0.95)  # equity cap untouched by warning
        assert "MDD 경고" in ra.rationale

    @pytest.mark.parametrize("mdd", [-13.0, -15.0, -18.0, -25.0])
    def test_lockdown_zeroes_leverage_and_caps_equity(self, mdd, locks, universe):
        ra = _classify(D1, risk_on_macros(), locks, universe, mdd_pct=mdd)
        assert ra.max_leveraged_weight == 0.0
        assert ra.max_equity_weight == pytest.approx(0.50)
        assert ra.min_defensive_weight == pytest.approx(0.50)
        assert "서킷브레이커" in ra.rationale

    def test_warning_stacks_with_glide_path(self, locks, universe):
        ra = _classify(date(2028, 1, 10), risk_on_macros(), locks, universe, mdd_pct=-9.0)  # month 13
        assert ra.max_leveraged_weight == pytest.approx(0.0875)  # 0.35 × 0.5 (glide) × 0.5 (warning)

    def test_lockdown_never_loosens_a_tighter_regime(self, locks, universe):
        ra = _classify(D1, _risk_off_macros(), locks, universe, mdd_pct=-14.0)
        assert ra.regime == "RISK_OFF"
        assert ra.max_equity_weight == pytest.approx(0.35)  # min(0.35, 0.50)
        assert ra.min_defensive_weight == pytest.approx(0.65)  # max(0.65, 0.50)
        assert ra.max_leveraged_weight == 0.0
