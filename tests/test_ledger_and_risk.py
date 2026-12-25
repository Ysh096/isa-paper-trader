"""Hard risk locks (risk_guard) + PaperLedger accounting, on isolated tmp SQLite DBs."""
from __future__ import annotations

from datetime import date
import json
import random
import sqlite3

import pytest

from src.calendar_krx import is_krx_trading_day, next_krx_trading_day
from src.db import Database
from src.engine.ledger import PaperLedger
from src.engine.risk_guard import (
    DEFENSIVE_CATEGORIES,
    KR_SECTOR_CATEGORIES,
    ProposedAction,
    generate_mandatory_risk_actions,
    validate_and_filter_actions,
)
from tests import isolate_environment, make_regime, real_risk_locks, real_universe

RUN_DATE = date(2026, 12, 28)
INIT_CAP = 30_000_000.0
COMM = 0.00005
SLIP = 0.0008

PRICES: dict[str, float] = {
    "360750.KS": 20_000.0,  # US_CORE (S&P500)
    "133690.KS": 100_000.0,  # US_GROWTH
    "381170.KS": 15_000.0,  # US_BIGTECH
    "381180.KS": 12_000.0,  # US_SEMI
    "418660.KS": 25_000.0,  # US_LEVERAGED 2x
    "487230.KS": 11_000.0,  # US_AI_POWER
    "411060.KS": 18_000.0,  # COMMODITY_GOLD (defensive)
    "261220.KS": 14_000.0,  # COMMODITY_OIL
    "160580.KS": 9_000.0,  # COMMODITY_COPPER
    "453850.KS": 9_500.0,  # US_BOND (defensive)
    "459580.KS": 52_000.0,  # CASH_PARKING (defensive)
    "161510.KS": 13_000.0,  # KR_DIVIDEND
    "091160.KS": 40_000.0,  # KR_SECTOR
    "466920.KS": 16_000.0,  # KR_SECTOR
    "449450.KS": 13_500.0,  # KR_SECTOR
    "487240.KS": 12_500.0,  # KR_SECTOR
    "122630.KS": 20_000.0,  # KR_LEVERAGED 2x
    "252670.KS": 2_000.0,  # KR_INVERSE 2x
}
VALID_FACTS = {101, 102, 103}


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


@pytest.fixture
def etfs(universe):
    return {e["ticker"]: e for e in universe["etfs"]}


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "ledger_test.db")


@pytest.fixture
def ledger(db, universe):
    return PaperLedger(db, universe=universe)


# ── helpers ─────────────────────────────────────────────────────────────────


def pos(qty: int, avg: float, peak: float | None = None) -> dict:
    return {"quantity": qty, "avg_price": avg, "peak_price": peak if peak is not None else avg}


def nav_of(cash: float, positions: dict, prices: dict = PRICES) -> float:
    return cash + sum(int(p["quantity"]) * prices[t] for t, p in positions.items())


def buy(ticker, tw=None, amt=None, ev=(101, 102), conf=0.8, reason="test buy") -> ProposedAction:
    return ProposedAction(
        ticker=ticker,
        side="BUY",
        target_weight=tw,
        amount_krw=amt,
        reason=reason,
        evidence_ids=list(ev) if ev is not None else None,
        confidence=conf,
    )


def sell(ticker, tw=None, amt=None, trigger="ai_signal") -> ProposedAction:
    return ProposedAction(ticker=ticker, side="SELL", target_weight=tw, amount_krw=amt, reason="test sell", trigger_type=trigger)


def validate(
    proposed,
    cash,
    positions,
    regime=None,
    prices=PRICES,
    valid=VALID_FACTS,
    lockdown=None,
    universe=None,
    locks=None,
    cooldown=None,
    initial_deploy=None,
):
    return validate_and_filter_actions(
        run_date=RUN_DATE,
        proposed=proposed,
        cash=cash,
        positions=positions,
        prices=prices,
        regime=regime or make_regime("RISK_ON"),
        valid_fact_ids=set(valid),
        lockdown_until=lockdown,
        cooldown_tickers=cooldown,
        allow_initial_deploy=initial_deploy,
        universe=universe or real_universe(),
        risk_locks=locks or real_risk_locks(),
    )


def buy_cost(qty: int, price: float) -> float:
    gross = qty * price * (1 + SLIP)
    return gross * (1 + COMM)


def sell_proceeds(qty: int, price: float) -> float:
    gross = qty * price * (1 - SLIP)
    return gross * (1 - COMM)


def simulate_cash_after(approved: list[dict], cash: float, prices: dict = PRICES) -> float:
    for a in approved:
        p = prices[a["ticker"]]
        cash += sell_proceeds(a["quantity"], p) if a["side"] == "SELL" else -buy_cost(a["quantity"], p)
    return cash


def weight_after(approved, cash, positions, tickers, prices=PRICES) -> float:
    qty = {t: int(p["quantity"]) for t, p in positions.items()}
    for a in approved:
        qty[a["ticker"]] = qty.get(a["ticker"], 0) + (a["quantity"] if a["side"] == "BUY" else -a["quantity"])
    new_cash = simulate_cash_after(approved, cash, prices)
    nav = new_cash + sum(q * prices[t] for t, q in qty.items())
    return sum(q * prices[t] for t, q in qty.items() if t in tickers) / nav


def holdings_after(approved, positions) -> dict[str, int]:
    """Post-trade share counts; approved may contain SELLs (incl. auto_funding) and BUYs."""
    qty = {t: int(p["quantity"]) for t, p in positions.items()}
    for a in approved:
        qty[a["ticker"]] = qty.get(a["ticker"], 0) + (a["quantity"] if a["side"] == "BUY" else -a["quantity"])
    return qty


def reasons(rejected) -> list[str]:
    return [r["reject_reason"] for r in rejected]


def seed_ledger(ledger: PaperLedger, db: Database, cash: float, positions: dict, prices: dict = PRICES) -> None:
    ledger.ensure_initialized(prices)
    db.execute("UPDATE account_state SET cash = ? WHERE id = 1", (cash,))
    for t, p in positions.items():
        db.execute(
            "INSERT INTO positions (ticker, name, quantity, avg_price, peak_price, opened_date, last_updated) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (t, ledger.etfs[t]["name"], int(p["quantity"]), float(p["avg_price"]), float(p["peak_price"]), "2026-12-01", "2026-12-01"),
        )


# ═════════════════════════════════════════════════════════════════════════════
# 1. No-margin hard lock + 3% cash buffer
# ═════════════════════════════════════════════════════════════════════════════


class TestNoMarginAndCashBuffer:
    def test_buy_is_clamped_to_cash_above_3pct_buffer(self):
        positions = {"360750.KS": pos(1350, 20_000.0)}  # 27,000,000
        cash = 3_000_000.0
        nav = nav_of(cash, positions)
        approved, rejected = validate([buy("459580.KS", tw=0.50, ev=None)], cash, positions)
        assert not rejected and len(approved) == 1
        cash_after = simulate_cash_after(approved, cash)
        assert cash_after >= 0.03 * nav - 1e-6
        assert cash_after < 0.03 * nav + 52_000 * 1.01  # clamped tightly (≤ 1 share of slack)

    def test_buy_rejected_when_only_buffer_cash_left(self):
        positions = {"360750.KS": pos(1455, 20_000.0)}  # 29,100,000
        cash = 900_000.0  # exactly 3% of 30,000,000
        approved, rejected = validate([buy("459580.KS", tw=0.10, ev=None)], cash, positions)
        assert approved == []
        assert "최소 거래금액" in rejected[0]["reject_reason"]

    def test_buy_rejected_with_zero_or_negative_cash(self):
        positions = {"360750.KS": pos(1500, 20_000.0)}
        for cash in (0.0, -50_000.0):
            approved, rejected = validate([buy("459580.KS", tw=0.05, ev=None)], cash, positions)
            assert approved == []
            assert len(rejected) == 1

    def test_sequential_buys_share_one_cash_pool(self):
        positions = {"360750.KS": pos(1250, 20_000.0)}  # 25,000,000
        cash = 5_000_000.0
        nav = nav_of(cash, positions)
        proposals = [buy("459580.KS", tw=0.50, ev=None), buy("411060.KS", tw=0.30, ev=None), buy("453850.KS", tw=0.20, ev=None)]
        approved, rejected = validate(proposals, cash, positions)
        cash_after = simulate_cash_after(approved, cash)
        assert cash_after >= 0.03 * nav - 1e-6
        assert len(approved) >= 1 and len(rejected) >= 1  # first buy exhausts the spendable cash

    def test_sell_proceeds_fund_same_day_buys_without_margin(self):
        positions = {"133690.KS": pos(40, 100_000.0), "360750.KS": pos(500, 20_000.0)}  # 4M + 10M
        cash = 600_000.0  # far less than the buy below
        nav = nav_of(cash, positions)
        approved, _ = validate([buy("459580.KS", tw=0.20, ev=None), sell("133690.KS", tw=0.0)], cash, positions)
        assert [a["side"] for a in approved] == ["SELL", "BUY"]  # SELL processed first
        assert approved[1]["quantity"] * PRICES["459580.KS"] > cash  # the buy really used sale proceeds
        assert simulate_cash_after(approved, cash) >= 0.03 * nav * 0.99

    def test_randomised_never_negative_cash_and_buffer_kept(self):
        rng = random.Random(20261228)
        tickers = [t for t in PRICES if t != "252670.KS"]
        regimes = ["RISK_ON", "ROTATION", "COMMODITY", "RISK_OFF"]
        universe, locks = real_universe(), real_risk_locks()
        for _ in range(300):
            positions = {}
            for t in rng.sample(tickers, rng.randint(0, 4)):
                positions[t] = pos(rng.randint(1, 400), PRICES[t] * rng.uniform(0.8, 1.2))
            cash = rng.choice([0.0, 50_000.0, 900_000.0, rng.uniform(0, 30_000_000.0)])
            proposals = [
                buy(rng.choice(tickers), tw=round(rng.uniform(0.0, 0.85), 3), ev=(101, 102), conf=0.9)
                for _ in range(rng.randint(1, 6))
            ]
            approved, _ = validate(proposals, cash, positions, regime=make_regime(rng.choice(regimes)), universe=universe, locks=locks)
            # Proposals are BUY-only, so every approved SELL must be an auto_funding sale of CD parking
            # that is emitted immediately before the BUY it funds.
            for i, a in enumerate(approved):
                if a["side"] == "SELL":
                    assert (a["ticker"], a["trigger_type"]) == ("459580.KS", "auto_funding")
                    assert approved[i + 1]["side"] == "BUY" and approved[i + 1]["ticker"] != "459580.KS"
            cash_after = simulate_cash_after(approved, cash)  # SELL → +proceeds, BUY → −cost
            assert cash_after >= -1e-3
            qty_after = holdings_after(approved, positions)
            assert all(q >= 0 for q in qty_after.values())  # never sells more parking than held
            if approved:
                nav_after = cash_after + sum(q * PRICES[t] for t, q in qty_after.items())
                assert cash_after >= 0.03 * nav_after - 1e-3

    def test_ledger_execution_keeps_cash_non_negative(self, ledger, db):
        positions = {"360750.KS": pos(1250, 20_000.0)}
        cash = 5_000_000.0
        seed_ledger(ledger, db, cash, positions)
        approved, _ = validate([buy("459580.KS", tw=0.50, ev=None), buy("411060.KS", tw=0.30, ev=None)], cash, positions)
        ledger.execute_actions("run-x", RUN_DATE.isoformat(), approved, PRICES)
        state = db.fetch_one("SELECT * FROM account_state WHERE id = 1")
        nav = nav_of(state["cash"], ledger.get_positions())
        assert state["cash"] >= 0
        assert state["cash"] >= 0.03 * nav - 0.01

    def test_ledger_shrinks_an_overcommitted_buy_instead_of_going_negative(self, ledger, db):
        seed_ledger(ledger, db, 1_000_000.0, {})
        # bypass validator on purpose: 100 shares × 52,041.6 ≫ 1,000,000 cash
        executed = ledger.execute_actions(
            "run-x", RUN_DATE.isoformat(), [{"ticker": "459580.KS", "side": "BUY", "quantity": 100, "reason": "x"}], PRICES
        )
        state = db.fetch_one("SELECT cash FROM account_state WHERE id = 1")
        assert executed[0]["quantity"] == 19
        assert 0 <= state["cash"] < 52_041.6


# ═════════════════════════════════════════════════════════════════════════════
# 2. Fact-First evidence gate
# ═════════════════════════════════════════════════════════════════════════════


class TestFactFirstGate:
    CASH = 30_000_000.0

    @pytest.mark.parametrize(
        "ev",
        [pytest.param((), id="no-evidence"), pytest.param(None, id="evidence-None"), pytest.param((101,), id="one-fact"),
         pytest.param((101, 999), id="one-valid-one-unknown"), pytest.param((998, 999), id="two-unverified")],
    )
    def test_risk_buy_needs_two_verified_fact_ids(self, ev):
        approved, rejected = validate([buy("133690.KS", tw=0.10, ev=ev, conf=0.95)], self.CASH, {})
        assert approved == []
        assert "Fact-First" in rejected[0]["reject_reason"]

    def test_duplicate_fact_id_does_not_count_as_two_facts(self):
        """Citing the same verified fact twice is still ONE fact → must be rejected.

        BUG: src/engine/risk_guard.py:293 builds ``ev_ids`` as a list (no de-dup),
        so ``evidence_ids=[101, 101]`` satisfies ``len(ev_ids) >= 2``.
        """
        approved, rejected = validate([buy("133690.KS", tw=0.10, ev=(101, 101), conf=0.9)], self.CASH, {})
        assert approved == []
        assert "Fact-First" in rejected[0]["reject_reason"]

    @pytest.mark.parametrize("conf", [0.0, 0.5, 0.61, 0.6199])
    def test_low_confidence_rejected(self, conf):
        approved, rejected = validate([buy("133690.KS", tw=0.10, ev=(101, 102), conf=conf)], self.CASH, {})
        assert approved == []
        assert "확신도 부족" in rejected[0]["reject_reason"]

    @pytest.mark.parametrize("conf", [0.62, 0.75, 1.0])
    def test_two_facts_and_confidence_at_or_above_062_approved(self, conf):
        approved, rejected = validate([buy("133690.KS", tw=0.10, ev=(101, 103), conf=conf)], self.CASH, {})
        assert rejected == [] and approved[0]["ticker"] == "133690.KS"

    def test_cash_parking_allowed_without_evidence_or_confidence(self):
        approved, rejected = validate([buy("459580.KS", tw=0.30, ev=None, conf=0.0)], self.CASH, {})
        assert rejected == [] and approved[0]["ticker"] == "459580.KS"

    @pytest.mark.parametrize("ticker", ["411060.KS", "453850.KS"])
    def test_gold_and_treasury_are_defensive_and_exempt(self, ticker):
        approved, rejected = validate([buy(ticker, tw=0.10, ev=(), conf=0.0)], self.CASH, {})
        assert rejected == [] and len(approved) == 1

    def test_unknown_ticker_rejected(self):
        approved, rejected = validate([buy("005930.KS", tw=0.10)], self.CASH, {})
        assert approved == [] and "유니버스 외" in rejected[0]["reject_reason"]

    def test_missing_price_rejected(self):
        prices = {k: v for k, v in PRICES.items() if k != "133690.KS"}
        approved, rejected = validate([buy("133690.KS", tw=0.10)], self.CASH, {}, prices=prices)
        assert approved == [] and "유효 시세 없음" in rejected[0]["reject_reason"]

    def test_lockdown_blocks_risk_buys_but_allows_defensive_parking(self):
        approved, rejected = validate(
            [buy("133690.KS", tw=0.10), buy("459580.KS", tw=0.20, ev=None)], self.CASH, {}, lockdown="2027-01-04"
        )
        assert [a["ticker"] for a in approved] == ["459580.KS"]
        assert "락다운" in rejected[0]["reject_reason"]

    def test_expired_lockdown_no_longer_blocks(self):
        approved, _ = validate([buy("133690.KS", tw=0.10)], self.CASH, {}, lockdown="2026-12-27")
        assert len(approved) == 1


# ═════════════════════════════════════════════════════════════════════════════
# 3. Leverage / inverse / KR-sector caps
# ═════════════════════════════════════════════════════════════════════════════

LEVERAGED = {"418660.KS", "122630.KS"}
KR_SECTOR = {"091160.KS", "466920.KS", "449450.KS", "487240.KS", "122630.KS"}


class TestExposureCaps:
    def test_universe_categories_match_guard_constants(self, etfs):
        assert {t for t, e in etfs.items() if e["leverage"] > 1 and not e["is_inverse"]} == LEVERAGED
        assert {t for t, e in etfs.items() if e["category"] in KR_SECTOR_CATEGORIES} == KR_SECTOR
        assert {e["category"] for e in etfs.values()} >= DEFENSIVE_CATEGORIES

    def test_single_leveraged_etf_capped_at_25pct(self):
        approved, _ = validate([buy("418660.KS", tw=0.40)], 30_000_000.0, {})
        assert weight_after(approved, 30_000_000.0, {}, {"418660.KS"}) <= 0.25 + 1e-9
        assert weight_after(approved, 30_000_000.0, {}, {"418660.KS"}) > 0.24

    def test_total_leverage_capped_at_35pct_in_risk_on(self):
        positions = {"418660.KS": pos(300, 25_000.0)}  # 7,500,000 = 25%
        cash = 22_500_000.0
        approved, rejected = validate([buy("122630.KS", tw=0.15)], cash, positions, regime=make_regime("RISK_ON"))
        assert rejected == []
        w = weight_after(approved, cash, positions, LEVERAGED)
        assert 0.34 < w <= 0.35 + 1e-9
        assert approved[0]["quantity"] * PRICES["122630.KS"] <= 0.10 * nav_of(cash, positions) + 1e-6

    def test_leverage_fully_used_then_rejected(self):
        positions = {"418660.KS": pos(300, 25_000.0), "122630.KS": pos(150, 20_000.0)}  # 35%
        cash = 30_000_000.0 - 10_500_000.0
        approved, rejected = validate([buy("418660.KS", tw=0.25), buy("122630.KS", tw=0.15)], cash, positions)
        assert approved == [] and len(rejected) == 2

    def test_leverage_zero_in_risk_off(self):
        approved, rejected = validate([buy("418660.KS", tw=0.10), buy("122630.KS", tw=0.10)], 30_000_000.0, {}, regime=make_regime("RISK_OFF"))
        assert approved == [] and len(rejected) == 2

    @pytest.mark.parametrize("regime", ["RISK_ON", "ROTATION", "COMMODITY"])
    def test_inverse_rejected_outside_risk_off(self, regime):
        approved, rejected = validate([buy("252670.KS", tw=0.10, conf=0.99)], 30_000_000.0, {}, regime=make_regime(regime))
        assert approved == []
        assert "인버스 ETF 매수 금지" in rejected[0]["reject_reason"]

    def test_inverse_allowed_in_risk_off_and_capped_at_15pct(self):
        approved, rejected = validate([buy("252670.KS", tw=0.40)], 30_000_000.0, {}, regime=make_regime("RISK_OFF"))
        assert rejected == []
        assert weight_after(approved, 30_000_000.0, {}, {"252670.KS"}) <= 0.15 + 1e-9

    def test_inverse_in_risk_off_still_needs_facts(self):
        approved, rejected = validate([buy("252670.KS", tw=0.10, ev=(101,))], 30_000_000.0, {}, regime=make_regime("RISK_OFF"))
        assert approved == [] and "Fact-First" in rejected[0]["reject_reason"]

    def test_kr_sector_total_capped_at_30pct(self):
        positions = {"091160.KS": pos(150, 40_000.0)}  # 6,000,000 = 20%
        cash = 24_000_000.0
        approved, rejected = validate([buy("466920.KS", tw=0.20)], cash, positions)
        assert rejected == []
        w = weight_after(approved, cash, positions, KR_SECTOR)
        assert 0.29 < w <= 0.30 + 1e-9

    def test_kr_sector_full_then_rejected(self):
        positions = {"091160.KS": pos(150, 40_000.0), "466920.KS": pos(187, 16_000.0)}  # 6.0M + 2.992M
        cash = 30_000_000.0 - 8_992_000.0
        approved, rejected = validate([buy("449450.KS", tw=0.10), buy("487240.KS", tw=0.10)], cash, positions)
        total_after = weight_after(approved, cash, positions, KR_SECTOR)
        assert total_after <= 0.30 + 1e-9
        assert len(rejected) >= 1

    def test_kr_leveraged_counts_toward_kr_cap(self):
        positions = {"091160.KS": pos(150, 40_000.0), "466920.KS": pos(225, 16_000.0)}  # 6.0M + 3.6M = 32%
        cash = 30_000_000.0 - 9_600_000.0
        approved, rejected = validate([buy("122630.KS", tw=0.10)], cash, positions)
        assert approved == [] and len(rejected) == 1

    def test_risk_off_equity_cap_limits_risk_assets(self):
        approved, _ = validate(
            [buy("360750.KS", tw=0.45), buy("133690.KS", tw=0.35)], 30_000_000.0, {}, regime=make_regime("RISK_OFF")
        )
        risky = {t for t in PRICES} - {"459580.KS", "411060.KS", "453850.KS"}
        assert weight_after(approved, 30_000_000.0, {}, risky) <= 0.35 + 1e-9

    # any existing holdings → not the Day-1 initial deploy → the regular 45% daily AI turnover lock applies
    TURNOVER_POS = {"360750.KS": pos(300, 20_000.0)}  # 6,000,000 = 20% of 30M
    TURNOVER_CASH = 24_000_000.0

    def test_daily_ai_turnover_capped_at_45pct(self):
        approved, rejected = validate(
            [buy("133690.KS", tw=0.30), buy("381170.KS", tw=0.30), buy("381180.KS", tw=0.30)],
            self.TURNOVER_CASH,
            self.TURNOVER_POS,
        )
        gross = sum(a["quantity"] * PRICES[a["ticker"]] * (1 + SLIP) for a in approved)
        assert gross <= 0.45 * 30_000_000.0 + 1e-6
        assert gross > 0.44 * 30_000_000.0
        assert [r["action"]["ticker"] for r in rejected] == ["381180.KS"]

    def test_cash_parking_buys_do_not_consume_turnover(self):
        approved, rejected = validate(
            [buy("133690.KS", tw=0.30), buy("381170.KS", tw=0.15), buy("459580.KS", tw=0.30, ev=None)],
            self.TURNOVER_CASH,
            self.TURNOVER_POS,
        )
        assert rejected == []
        risk_gross = sum(a["quantity"] * PRICES[a["ticker"]] * (1 + SLIP) for a in approved if a["ticker"] != "459580.KS")
        parking = next(a for a in approved if a["ticker"] == "459580.KS")
        assert risk_gross <= 0.45 * 30_000_000.0 + 1e-6
        assert parking["quantity"] * PRICES["459580.KS"] > 0.45 * 30_000_000.0 - risk_gross

    def test_initial_deploy_from_cash_may_exceed_45pct_but_keeps_buffer(self):
        # all-cash and allow_initial_deploy unspecified → one-shot Day-1 allocation up to 97% is allowed
        approved, rejected = validate(
            [buy("360750.KS", tw=0.45), buy("133690.KS", tw=0.30), buy("381170.KS", tw=0.15)], 30_000_000.0, {}
        )
        assert rejected == []
        gross = sum(a["quantity"] * PRICES[a["ticker"]] * (1 + SLIP) for a in approved)
        assert 0.45 * 30_000_000.0 < gross <= 0.97 * 30_000_000.0
        assert simulate_cash_after(approved, 30_000_000.0) >= 0.03 * 30_000_000.0 * 0.99


# ═════════════════════════════════════════════════════════════════════════════
# 4. Mandatory stop-loss / trailing stop / MDD emergency
# ═════════════════════════════════════════════════════════════════════════════


def mandatory(positions, prices=PRICES, mdd=0.0, regime=None, total_nav=None, run_date=RUN_DATE, lockdown=None, emg_active=False):
    """Returns the 3-tuple (mandatory_actions, new_lockdown_until, next_emergency_cut_active)."""
    return generate_mandatory_risk_actions(
        run_date=run_date,
        positions=positions,
        prices=prices,
        total_nav=total_nav if total_nav is not None else nav_of(0.0, positions, prices) + 10_000_000,
        mdd_pct=mdd,
        regime=regime or make_regime("RISK_ON"),
        existing_lockdown_until=lockdown,
        emergency_cut_active=emg_active,
        universe=real_universe(),
        risk_locks=real_risk_locks(),
    )


def with_price(ticker, price):
    return {**PRICES, ticker: price}


class TestHardStops:
    @pytest.mark.parametrize("price", [9_250.0, 9_200.0, 8_000.0])  # -7.5% (boundary), -8%, -20%
    def test_standard_etf_hard_stop_at_minus_7_5pct(self, price):
        acts, lock, _ = mandatory({"381180.KS": pos(100, 10_000.0)}, with_price("381180.KS", price))
        assert len(acts) == 1 and lock is None
        a = acts[0]
        assert (a.side, a.trigger_type, a.target_weight) == ("SELL", "stop_loss", 0.0)
        assert "하드 손절" in a.reason

    @pytest.mark.parametrize("price", [9_300.0, 9_900.0, 10_500.0])
    def test_standard_etf_no_stop_above_threshold(self, price):
        acts, _, _ = mandatory({"381180.KS": pos(100, 10_000.0)}, with_price("381180.KS", price))
        assert acts == []

    def test_leveraged_etf_uses_wider_minus_10pct_stop(self):
        acts, _, _ = mandatory({"418660.KS": pos(100, 10_000.0)}, with_price("418660.KS", 9_200.0))  # -8%
        assert acts == []
        acts, _, _ = mandatory({"418660.KS": pos(100, 10_000.0)}, with_price("418660.KS", 9_000.0))  # -10%
        assert [a.trigger_type for a in acts] == ["stop_loss"]

    def test_cash_parking_is_exempt_from_stops(self):
        acts, _, _ = mandatory({"459580.KS": pos(100, 60_000.0, peak=80_000.0)}, with_price("459580.KS", 50_000.0))
        assert acts == []

    def test_trailing_stop_after_12pct_gain_and_6pct_pullback(self):
        # avg 10,000 → peak 11,300 (+13%) → now 10,600 (−6.2% from peak, still +6% vs cost)
        acts, _, _ = mandatory({"381180.KS": pos(100, 10_000.0, peak=11_300.0)}, with_price("381180.KS", 10_600.0))
        assert [a.trigger_type for a in acts] == ["trailing_stop"]
        assert acts[0].target_weight == 0.0

    def test_trailing_not_armed_below_12pct_peak_gain(self):
        acts, _, _ = mandatory({"381180.KS": pos(100, 10_000.0, peak=11_100.0)}, with_price("381180.KS", 10_400.0))
        assert acts == []

    def test_trailing_armed_but_pullback_too_small(self):
        acts, _, _ = mandatory({"381180.KS": pos(100, 10_000.0, peak=11_300.0)}, with_price("381180.KS", 10_700.0))
        assert acts == []

    def test_current_price_above_stored_peak_never_trails(self):
        acts, _, _ = mandatory({"381180.KS": pos(100, 10_000.0, peak=11_000.0)}, with_price("381180.KS", 12_500.0))
        assert acts == []

    def test_leveraged_trailing_uses_minus_8pct(self):
        p = {"418660.KS": pos(100, 10_000.0, peak=11_300.0)}
        assert mandatory(p, with_price("418660.KS", 10_600.0))[0] == []  # −6.2% only
        acts, _, _ = mandatory(p, with_price("418660.KS", 10_350.0))  # −8.4%
        assert [a.trigger_type for a in acts] == ["trailing_stop"]

    def test_risk_off_force_liquidates_leveraged(self):
        acts, _, _ = mandatory({"418660.KS": pos(100, 25_000.0)}, regime=make_regime("RISK_OFF"))
        assert [(a.ticker, a.trigger_type) for a in acts] == [("418660.KS", "regime_cap")]

    def test_inverse_held_outside_risk_off_is_liquidated(self):
        acts, _, _ = mandatory({"252670.KS": pos(1000, 2_000.0)}, regime=make_regime("RISK_ON"))
        assert [(a.ticker, a.trigger_type) for a in acts] == [("252670.KS", "regime_cap")]
        acts, _, _ = mandatory({"252670.KS": pos(1000, 2_000.0)}, regime=make_regime("RISK_OFF"))
        assert acts == []

    def test_one_action_per_ticker_stop_loss_wins(self):
        acts, _, _ = mandatory({"418660.KS": pos(100, 30_000.0)}, regime=make_regime("RISK_OFF"))  # −16.7% AND lev=0
        assert [a.trigger_type for a in acts] == ["stop_loss"]


class TestMddCircuitBreaker:
    POSITIONS = {
        "360750.KS": pos(600, 20_000.0),  # US_CORE 12.0M (risk)
        "133690.KS": pos(30, 100_000.0),  # US_GROWTH 3.0M (risk)
        "411060.KS": pos(200, 18_000.0),  # gold 3.6M (defensive)
        "459580.KS": pos(50, 52_000.0),  # parking 2.6M (defensive)
        "418660.KS": pos(100, 25_000.0),  # 2x 2.5M (lev)
    }

    def _cb_regime(self):
        return make_regime("RISK_ON", max_leveraged_weight=0.0, max_equity_weight=0.5, min_defensive_weight=0.5)

    def test_emergency_trims_risk_assets_50pct_and_spares_defensive(self):
        nav = nav_of(1_000_000.0, self.POSITIONS)
        acts, lock, _ = mandatory(self.POSITIONS, mdd=-18.0, regime=self._cb_regime(), total_nav=nav)
        by = {a.ticker: a for a in acts}
        assert lock == "2027-01-06"  # 5 KRX trading days (skips 12-31 year-end & 01-01)
        assert by["418660.KS"].trigger_type == "regime_cap"  # leveraged fully closed first
        for t in ("360750.KS", "133690.KS"):
            assert by[t].trigger_type == "circuit_breaker"
            assert by[t].amount_krw == pytest.approx(0.5 * self.POSITIONS[t]["quantity"] * PRICES[t])
        assert "411060.KS" not in by and "459580.KS" not in by
        assert sum(1 for a in acts if a.ticker == "418660.KS") == 1

    def test_emergency_trim_executes_through_validator_and_ledger(self, ledger, db):
        cash = 1_000_000.0
        nav = nav_of(cash, self.POSITIONS)
        seed_ledger(ledger, db, cash, self.POSITIONS)
        acts, lock, _ = mandatory(self.POSITIONS, mdd=-19.0, regime=self._cb_regime(), total_nav=nav)
        approved, rejected = validate(acts, cash, self.POSITIONS, regime=self._cb_regime(), lockdown=lock)
        assert rejected == []
        ledger.execute_actions("run-cb", RUN_DATE.isoformat(), approved, PRICES, lockdown_until=lock)
        after = ledger.get_positions()
        assert "418660.KS" not in after
        assert after["360750.KS"]["quantity"] in (300, 301)
        assert after["133690.KS"]["quantity"] in (15, 16)
        assert after["411060.KS"]["quantity"] == 200 and after["459580.KS"]["quantity"] == 50
        assert db.fetch_one("SELECT lockdown_until FROM account_state")["lockdown_until"] == "2027-01-06"

    def test_lockdown_without_emergency_between_13_and_18(self):
        acts, lock, _ = mandatory(self.POSITIONS, mdd=-13.0, regime=self._cb_regime())
        assert lock == "2027-01-06"
        assert all(a.trigger_type != "circuit_breaker" for a in acts)

    @pytest.mark.parametrize("mdd", [0.0, -12.99, -17.99])
    def test_no_emergency_trim_above_minus_18(self, mdd):
        acts, _, _ = mandatory(self.POSITIONS, mdd=mdd)
        assert all(a.trigger_type != "circuit_breaker" for a in acts)

    def test_emergency_sells_bypass_turnover_and_min_trade(self):
        positions = {"360750.KS": pos(1500, 25_000.0)}  # 100% of NAV, deep loss → stop-loss
        acts, _, _ = mandatory(positions)
        approved, rejected = validate(acts, 0.0, positions)
        assert rejected == [] and approved[0]["quantity"] == 1500

    def test_ai_sell_below_min_trade_rejected_but_full_exit_allowed(self):
        positions = {"160580.KS": pos(30, 9_000.0)}  # 270,000 position
        cash = 1_000_000.0
        _, rej = validate([sell("160580.KS", amt=100_000.0)], cash, positions)
        assert "최소 거래금액" in rej[0]["reject_reason"]
        ok, _ = validate([sell("160580.KS", tw=0.0)], cash, positions)
        assert ok[0]["quantity"] == 30

    def test_selling_unheld_ticker_rejected(self):
        _, rej = validate([sell("360750.KS", tw=0.0)], 1_000_000.0, {})
        assert "미보유" in rej[0]["reject_reason"]


# ═════════════════════════════════════════════════════════════════════════════
# 5. PaperLedger: execution, ISA tax, benchmark alpha
# ═════════════════════════════════════════════════════════════════════════════

BM_PRICES = {"360750.KS": 20_000.0, "161510.KS": 10_000.0}


class TestPaperLedger:
    def test_initialization_and_benchmark_units(self, ledger, db):
        state = ledger.ensure_initialized(BM_PRICES)
        assert state["initial_capital"] == state["cash"] == state["peak_nav"] == INIT_CAP
        assert state["start_date"] == "2026-12-28" and state["end_date"] == "2028-04-28"
        units = json.loads(state["benchmark_units_json"])
        assert units == pytest.approx({"360750.KS": 1050.0, "161510.KS": 900.0})  # 70% / 30% of 30M
        # idempotent
        ledger.ensure_initialized({"360750.KS": 1.0, "161510.KS": 1.0})
        assert json.loads(db.fetch_one("SELECT benchmark_units_json FROM account_state")["benchmark_units_json"]) == units

    def test_benchmark_units_filled_once_prices_arrive(self, ledger):
        assert json.loads(ledger.ensure_initialized({})["benchmark_units_json"]) == {}
        state = ledger.ensure_initialized(BM_PRICES)
        assert json.loads(state["benchmark_units_json"]) == pytest.approx({"360750.KS": 1050.0, "161510.KS": 900.0})

    def test_buy_applies_slippage_and_commission(self, ledger, db):
        ledger.ensure_initialized(BM_PRICES)
        act = {"ticker": "381180.KS", "side": "BUY", "quantity": 100, "reason": "AI capex", "evidence_ids": [101, 102], "confidence": 0.8}
        [tr] = ledger.execute_actions("run-1", "2026-12-28", [act], {**BM_PRICES, "381180.KS": 10_000.0})
        assert tr["exec_price"] == pytest.approx(10_008.0)  # +0.08% slippage
        assert tr["gross_amount"] == pytest.approx(1_000_800.0)
        assert tr["commission"] == pytest.approx(50.04)  # 0.005%
        assert tr["net_amount"] == pytest.approx(1_000_850.04)
        state = db.fetch_one("SELECT * FROM account_state")
        assert state["cash"] == pytest.approx(INIT_CAP - 1_000_850.04)
        assert state["total_commission"] == pytest.approx(50.04)
        p = ledger.get_positions()["381180.KS"]
        # avg cost basis = (gross + buy commission) / qty = 1,000,850.04 / 100
        assert (p["quantity"], p["avg_price"], p["peak_price"]) == (100, pytest.approx(10_008.5004, abs=0.01), pytest.approx(10_000.0))
        th = db.fetch_one("SELECT * FROM theses WHERE ticker = '381180.KS'")
        assert th["status"] == "active" and json.loads(th["evidence_json"]) == [101, 102]
        assert db.fetch_one("SELECT COUNT(*) c FROM trades")["c"] == 1

    def test_add_on_buy_uses_weighted_average_cost(self, ledger):
        ledger.ensure_initialized(BM_PRICES)
        mk = lambda q: {"ticker": "381180.KS", "side": "BUY", "quantity": q, "reason": "r"}  # noqa: E731
        ledger.execute_actions("r1", "2026-12-28", [mk(100)], {"381180.KS": 10_000.0})
        ledger.execute_actions("r2", "2026-12-29", [mk(100)], {"381180.KS": 12_000.0})
        p = ledger.get_positions()["381180.KS"]
        assert p["quantity"] == 200
        # both legs carry their 0.005% buy commission in the cost basis
        assert p["avg_price"] == pytest.approx((10_008.0 + 12_009.6) / 2 * (1 + COMM), abs=0.01)
        assert p["peak_price"] == pytest.approx(12_000.0)

    def test_partial_then_full_sell_realized_pnl_and_thesis_close(self, ledger, db):
        ledger.ensure_initialized(BM_PRICES)
        ledger.execute_actions("r1", "2026-12-28", [{"ticker": "381180.KS", "side": "BUY", "quantity": 100, "reason": "r"}], {"381180.KS": 10_000.0})
        [s1] = ledger.execute_actions("r2", "2026-12-29", [{"ticker": "381180.KS", "side": "SELL", "quantity": 40, "reason": "trim"}], {"381180.KS": 11_000.0})
        exec_p = 11_000.0 * (1 - SLIP)
        comm = 40 * exec_p * COMM
        avg_cost = round(10_008.0 * (1 + COMM), 2)  # stored avg_price incl. buy commission
        assert s1["exec_price"] == pytest.approx(10_991.2)
        assert s1["realized_pnl"] == pytest.approx((exec_p - avg_cost) * 40 - comm, abs=0.01)
        assert ledger.get_positions()["381180.KS"]["quantity"] == 60
        assert db.fetch_one("SELECT status FROM theses")["status"] == "active"
        [s2] = ledger.execute_actions(
            "r3", "2026-12-30", [{"ticker": "381180.KS", "side": "SELL", "quantity": 999, "reason": "exit", "trigger_type": "trailing_stop"}], {"381180.KS": 11_000.0}
        )
        assert s2["quantity"] == 60  # clamped to held quantity
        assert ledger.get_positions() == {}
        th = db.fetch_one("SELECT * FROM theses")
        assert th["status"] == "closed" and th["closed_date"] == "2026-12-30"
        state = db.fetch_one("SELECT * FROM account_state")
        assert state["realized_pnl_total"] == pytest.approx(s1["realized_pnl"] + s2["realized_pnl"], abs=0.02)

    def test_stop_loss_exit_marks_thesis_invalidated(self, ledger, db):
        ledger.ensure_initialized(BM_PRICES)
        ledger.execute_actions("r1", "2026-12-28", [{"ticker": "381180.KS", "side": "BUY", "quantity": 10, "reason": "r"}], {"381180.KS": 10_000.0})
        ledger.execute_actions(
            "r2", "2026-12-29", [{"ticker": "381180.KS", "side": "SELL", "quantity": 10, "reason": "stop", "trigger_type": "stop_loss"}], {"381180.KS": 9_000.0}
        )
        th = db.fetch_one("SELECT * FROM theses")
        assert th["status"] == "invalidated" and th["realized_return_pct"] < -10
        assert db.fetch_one("SELECT trigger_type FROM trades WHERE side='SELL'")["trigger_type"] == "stop_loss"

    def test_sell_of_unheld_or_unpriced_ticker_is_skipped(self, ledger, db):
        ledger.ensure_initialized(BM_PRICES)
        out = ledger.execute_actions(
            "r", "2026-12-28",
            [{"ticker": "381180.KS", "side": "SELL", "quantity": 5, "reason": "x"}, {"ticker": "133690.KS", "side": "BUY", "quantity": 5, "reason": "x"}],
            {"381180.KS": 10_000.0},
        )
        assert out == [] and db.fetch_one("SELECT cash FROM account_state")["cash"] == INIT_CAP

    # ── ISA tax ──
    def _state(self, ledger, realized=0.0, cash=INIT_CAP):
        st = dict(ledger.ensure_initialized(BM_PRICES))
        st["realized_pnl_total"] = realized
        st["cash"] = cash
        return st

    @pytest.mark.parametrize(
        "realized, unrealized, expected_tax",
        [
            pytest.param(1_500_000.0, 0.0, 0.0, id="under-2M-tax-free"),
            pytest.param(2_000_000.0, 0.0, 0.0, id="exactly-2M"),
            pytest.param(3_000_000.0, 0.0, 99_000.0, id="1M-excess-x-9.9pct"),
            pytest.param(3_000_000.0, -1_500_000.0, 0.0, id="loss-offset-unrealized"),
            pytest.param(-1_000_000.0, 4_000_000.0, 99_000.0, id="loss-offset-realized"),
            pytest.param(-500_000.0, -200_000.0, 0.0, id="net-loss-no-negative-tax"),
        ],
    )
    def test_isa_tax_estimate(self, ledger, realized, unrealized, expected_tax):
        st = self._state(ledger, realized=realized, cash=20_000_000.0)
        positions = {"381180.KS": {"quantity": 1000, "avg_price": 10_000.0, "peak_price": 10_000.0}}
        prices = {**BM_PRICES, "381180.KS": 10_000.0 + unrealized / 1000}
        m = ledger.compute_portfolio_metrics(st, positions, prices)
        assert m["unrealized_pnl"] == pytest.approx(unrealized)
        assert m["estimated_isa_tax"] == pytest.approx(expected_tax)
        assert m["after_tax_nav"] == pytest.approx(m["total_nav"] - expected_tax)

    # ── Benchmark & alpha ──
    def test_benchmark_return_and_alpha(self, ledger):
        st = self._state(ledger, cash=31_500_000.0)  # portfolio +5.0% (all cash)
        m = ledger.compute_portfolio_metrics(st, {}, {"360750.KS": 22_000.0, "161510.KS": 10_500.0})
        # BM = 1050×22,000 + 900×10,500 = 32,550,000 → +8.5%
        assert m["benchmark_nav"] == pytest.approx(32_550_000.0)
        assert m["benchmark_return_pct"] == pytest.approx(8.5)
        assert m["cumulative_return_pct"] == pytest.approx(5.0)
        assert m["alpha_pct"] == pytest.approx(-3.5)

    def test_benchmark_falls_back_to_initial_capital_without_prices(self, ledger):
        m = ledger.compute_portfolio_metrics(self._state(ledger), {}, {})
        assert m["benchmark_nav"] == INIT_CAP and m["benchmark_return_pct"] == 0.0

    def test_exposure_weights(self, ledger):
        st = self._state(ledger, cash=10_000_000.0)
        positions = {
            "418660.KS": {"quantity": 200, "avg_price": 25_000.0, "peak_price": 25_000.0},  # 5M lev
            "091160.KS": {"quantity": 100, "avg_price": 40_000.0, "peak_price": 40_000.0},  # 4M KR
            "459580.KS": {"quantity": 20, "avg_price": 50_000.0, "peak_price": 50_000.0},  # 1M def (+cash)
        }
        m = ledger.compute_portfolio_metrics(st, positions, {**BM_PRICES, "418660.KS": 25_000.0, "091160.KS": 40_000.0, "459580.KS": 50_000.0})
        assert m["total_nav"] == pytest.approx(20_000_000.0)
        assert m["leveraged_weight"] == pytest.approx(0.25)
        assert m["kr_sector_weight"] == pytest.approx(0.20)
        assert m["defensive_weight"] == pytest.approx(0.55)

    # ── Mark-to-market ──
    def test_mark_to_market_records_nav_peak_and_mdd(self, ledger, db):
        ledger.ensure_initialized(BM_PRICES)
        ledger.execute_actions("r1", "2026-12-28", [{"ticker": "381180.KS", "side": "BUY", "quantity": 1000, "reason": "r"}], {**BM_PRICES, "381180.KS": 10_000.0})
        m1 = ledger.mark_to_market_and_record_nav("2026-12-28", {**BM_PRICES, "381180.KS": 12_000.0}, "RISK_ON")
        assert ledger.get_positions()["381180.KS"]["peak_price"] == pytest.approx(12_000.0)
        assert db.fetch_one("SELECT peak_nav FROM account_state")["peak_nav"] == pytest.approx(m1["total_nav"])
        m2 = ledger.mark_to_market_and_record_nav("2026-12-29", {**BM_PRICES, "381180.KS": 9_000.0}, "ROTATION")
        assert m2["mdd_pct"] == pytest.approx((m2["total_nav"] - m1["total_nav"]) / m1["total_nav"] * 100, abs=0.01)
        assert m2["daily_return_pct"] == pytest.approx((m2["total_nav"] - m1["total_nav"]) / m1["total_nav"] * 100, abs=0.01)
        rows = db.fetch_all("SELECT * FROM daily_nav ORDER BY nav_date")
        assert [r["nav_date"] for r in rows] == ["2026-12-28", "2026-12-29"]
        assert rows[1]["regime"] == "ROTATION"
        assert rows[0]["total_nav"] == pytest.approx(rows[0]["cash"] + rows[0]["holdings_value"])
        # re-running the same day replaces (no duplicates)
        ledger.mark_to_market_and_record_nav("2026-12-29", {**BM_PRICES, "381180.KS": 9_000.0}, "ROTATION")
        assert db.fetch_one("SELECT COUNT(*) c FROM daily_nav")["c"] == 2

    def test_full_cycle_validate_then_execute_matches_simulation(self, ledger, db):
        ledger.ensure_initialized(PRICES)
        approved, _ = validate([buy("360750.KS", tw=0.20), buy("459580.KS", tw=0.15, ev=None)], INIT_CAP, {})
        executed = ledger.execute_actions("r", RUN_DATE.isoformat(), approved, PRICES)
        assert [(t["ticker"], t["quantity"]) for t in executed] == [(a["ticker"], a["quantity"]) for a in approved]
        assert db.fetch_one("SELECT cash FROM account_state")["cash"] == pytest.approx(simulate_cash_after(approved, INIT_CAP), abs=0.02)


# ═════════════════════════════════════════════════════════════════════════════
# 6. Audit regressions — fixed 5-day lockdown & one-shot emergency cut
# ═════════════════════════════════════════════════════════════════════════════


def _krx_days_between(start: date, end_inclusive: date) -> int:
    """Number of KRX trading days d with start < d <= end_inclusive."""
    n, d = 0, start
    while d < end_inclusive:
        d = next_krx_trading_day(d)
        if d <= end_inclusive:
            n += 1
    return n


class TestLockdownFixedFiveTradingDays:
    POSITIONS = TestMddCircuitBreaker.POSITIONS

    @pytest.mark.parametrize(
        "run_date, expected",
        [
            (date(2026, 12, 28), "2027-01-06"),  # Mon; 12-31 year-end + 01-01 closed
            (date(2027, 1, 7), "2027-01-14"),  # Thu; spans a weekend
            (date(2027, 1, 8), "2027-01-15"),  # Fri
        ],
    )
    def test_first_trigger_locks_exactly_5_krx_trading_days(self, run_date, expected):
        _, lock, _ = mandatory(self.POSITIONS, mdd=-13.0, run_date=run_date)
        assert lock == expected
        assert _krx_days_between(run_date, date.fromisoformat(lock)) == 5
        assert is_krx_trading_day(date.fromisoformat(lock))[0]

    @pytest.mark.parametrize("mdd", [-13.0, -15.0, -18.0, -30.0])
    def test_existing_lockdown_is_not_rolled_forward(self, mdd):
        # Day-1 lock until 2027-01-06; still deep in drawdown on later days → must NOT extend.
        for later in (date(2026, 12, 29), date(2027, 1, 4), date(2027, 1, 6)):  # incl. the last locked day
            _, lock, _ = mandatory(self.POSITIONS, mdd=mdd, run_date=later, lockdown="2027-01-06")
            assert lock is None

    def test_rolling_simulation_lock_end_date_never_moves(self):
        first_day = date(2026, 12, 28)
        _, lock, _ = mandatory(self.POSITIONS, mdd=-14.0, run_date=first_day)
        stored = lock
        d = first_day
        while d < date.fromisoformat(stored):
            d = next_krx_trading_day(d)
            _, new_lock, _ = mandatory(self.POSITIONS, mdd=-14.0, run_date=d, lockdown=stored)
            if d.isoformat() <= stored:
                assert new_lock is None
            stored = new_lock or stored  # same precedence as runner.eff_lockdown
        assert stored == "2027-01-06"

    def test_new_lockdown_after_previous_expired(self):
        _, lock, _ = mandatory(self.POSITIONS, mdd=-14.0, run_date=date(2027, 1, 7), lockdown="2027-01-06")
        assert lock == "2027-01-14"

    @pytest.mark.parametrize("mdd", [0.0, -8.0, -12.99])
    def test_no_lockdown_above_minus_13(self, mdd):
        _, lock, _ = mandatory(self.POSITIONS, mdd=mdd)
        assert lock is None

    def test_validator_lockdown_is_inclusive_of_last_day(self):
        cash = 30_000_000.0
        _, rej = validate_and_filter_actions(
            run_date=date(2027, 1, 6), proposed=[buy("133690.KS", tw=0.10)], cash=cash, positions={}, prices=PRICES,
            regime=make_regime("RISK_ON"), valid_fact_ids=VALID_FACTS, lockdown_until="2027-01-06",
            universe=real_universe(), risk_locks=real_risk_locks(),
        )
        assert "락다운" in rej[0]["reject_reason"]
        ok, _ = validate_and_filter_actions(
            run_date=date(2027, 1, 7), proposed=[buy("133690.KS", tw=0.10)], cash=cash, positions={}, prices=PRICES,
            regime=make_regime("RISK_ON"), valid_fact_ids=VALID_FACTS, lockdown_until="2027-01-06",
            universe=real_universe(), risk_locks=real_risk_locks(),
        )
        assert len(ok) == 1


class TestEmergencyCutOncePerEpisode:
    POSITIONS = TestMddCircuitBreaker.POSITIONS

    def _cb_regime(self):
        return make_regime("RISK_ON", max_leveraged_weight=0.0, max_equity_weight=0.5, min_defensive_weight=0.5)

    @staticmethod
    def _cb(acts):
        return [a for a in acts if a.trigger_type == "circuit_breaker"]

    def test_first_breach_fires_and_sets_flag(self):
        nav = nav_of(1_000_000.0, self.POSITIONS)
        acts, _, emg = mandatory(self.POSITIONS, mdd=-18.0, regime=self._cb_regime(), total_nav=nav, emg_active=False)
        assert {a.ticker for a in self._cb(acts)} == {"360750.KS", "133690.KS"}
        assert emg is True

    @pytest.mark.parametrize("mdd", [-18.0, -20.0, -25.0, -40.0])
    def test_does_not_halve_again_while_flag_active(self, mdd):
        nav = nav_of(1_000_000.0, self.POSITIONS)
        acts, _, emg = mandatory(self.POSITIONS, mdd=mdd, regime=self._cb_regime(), total_nav=nav, emg_active=True)
        assert self._cb(acts) == []
        assert emg is True  # still inside the same drawdown episode

    def test_other_hard_locks_still_enforced_while_flag_active(self):
        positions = {**self.POSITIONS, "381180.KS": pos(100, 15_000.0)}  # −20% → hard stop
        nav = nav_of(1_000_000.0, positions)
        acts, _, _ = mandatory(positions, mdd=-22.0, regime=self._cb_regime(), total_nav=nav, emg_active=True)
        by = {a.ticker: a.trigger_type for a in acts}
        assert by == {"381180.KS": "stop_loss", "418660.KS": "regime_cap"}

    @pytest.mark.parametrize("mdd, rearmed", [(-17.99, False), (-12.0, False), (-8.0, False), (-7.99, True), (-2.0, True), (0.0, True)])
    def test_flag_rearms_only_after_recovery_above_minus_8(self, mdd, rearmed):
        _, _, emg = mandatory(self.POSITIONS, mdd=mdd, emg_active=True)
        assert emg is (not rearmed)

    def test_flag_stays_false_without_breach(self):
        for mdd in (0.0, -10.0, -17.99):
            assert mandatory(self.POSITIONS, mdd=mdd, emg_active=False)[2] is False

    def test_rearmed_flag_allows_a_new_episode_to_fire(self):
        nav = nav_of(1_000_000.0, self.POSITIONS)
        _, _, emg = mandatory(self.POSITIONS, mdd=-5.0, emg_active=True)  # recovery
        assert emg is False
        acts, _, emg = mandatory(self.POSITIONS, mdd=-19.0, regime=self._cb_regime(), total_nav=nav, emg_active=emg)
        assert self._cb(acts) and emg is True

    def test_multi_day_ledger_episode_halves_exactly_once(self, ledger, db):
        cash = 1_000_000.0
        seed_ledger(ledger, db, cash, self.POSITIONS)
        regime = self._cb_regime()

        def run_day(day: date, mdd: float):
            state = db.fetch_one("SELECT * FROM account_state WHERE id = 1")
            positions = ledger.get_positions()
            nav = nav_of(state["cash"], positions)
            acts, lock, emg = generate_mandatory_risk_actions(
                run_date=day, positions=positions, prices=PRICES, total_nav=nav, mdd_pct=mdd, regime=regime,
                existing_lockdown_until=state["lockdown_until"], emergency_cut_active=bool(state["emergency_cut_active"]),
                universe=real_universe(), risk_locks=real_risk_locks(),
            )
            eff_lock = lock or state["lockdown_until"]
            approved, rejected = validate_and_filter_actions(
                run_date=day, proposed=acts, cash=state["cash"], positions=positions, prices=PRICES, regime=regime,
                valid_fact_ids=set(), lockdown_until=eff_lock, universe=real_universe(), risk_locks=real_risk_locks(),
            )
            assert rejected == []
            ledger.execute_actions(f"run-{day}", day.isoformat(), approved, PRICES, lockdown_until=eff_lock, emergency_cut_active=emg)
            return acts

        day1 = run_day(date(2026, 12, 28), -19.0)
        assert self._cb(day1)
        assert db.fetch_one("SELECT emergency_cut_active FROM account_state")["emergency_cut_active"] == 1
        after1 = {t: p["quantity"] for t, p in ledger.get_positions().items()}
        assert after1["360750.KS"] in (300, 301) and after1["133690.KS"] in (15, 16)

        # Day 2 & 3: drawdown deepens — no ratchet (no second 50% cut)
        for day, mdd in ((date(2026, 12, 29), -21.0), (date(2026, 12, 30), -24.0)):
            assert self._cb(run_day(day, mdd)) == []
            assert {t: p["quantity"] for t, p in ledger.get_positions().items()} == after1
            assert db.fetch_one("SELECT emergency_cut_active FROM account_state")["emergency_cut_active"] == 1

        # Recovery above −8% re-arms; a fresh −18% episode fires again
        assert run_day(date(2027, 1, 4), -6.0) == []
        assert db.fetch_one("SELECT emergency_cut_active FROM account_state")["emergency_cut_active"] == 0
        assert self._cb(run_day(date(2027, 1, 5), -18.5))
        assert ledger.get_positions()["360750.KS"]["quantity"] < after1["360750.KS"]


# ═════════════════════════════════════════════════════════════════════════════
# 7. Audit regressions — cooldown, initial deploy, auto funding, cost basis
# ═════════════════════════════════════════════════════════════════════════════


class TestCooldownBlocksRebuy:
    CASH = 30_000_000.0

    def test_cooldown_ticker_buy_rejected_others_approved(self):
        approved, rejected = validate(
            [buy("381180.KS", tw=0.10), buy("133690.KS", tw=0.10)], self.CASH, {}, cooldown={"381180.KS"}
        )
        assert [a["ticker"] for a in approved] == ["133690.KS"]
        assert rejected[0]["action"]["ticker"] == "381180.KS" and "쿨다운" in rejected[0]["reject_reason"]

    @pytest.mark.parametrize("trigger", ["stop_loss", "trailing_stop", "regime_cap", "circuit_breaker"])
    def test_same_day_forced_exit_blocks_rebuy_without_explicit_cooldown(self, trigger):
        positions = {"381180.KS": pos(100, 15_000.0)}
        cash = 10_000_000.0
        approved, rejected = validate(
            [buy("381180.KS", tw=0.10), sell("381180.KS", tw=0.0, trigger=trigger)], cash, positions, cooldown=None
        )
        assert [(a["side"], a["ticker"]) for a in approved] == [("SELL", "381180.KS")]
        assert "쿨다운" in rejected[0]["reject_reason"]

    def test_ai_signal_sell_does_not_start_a_cooldown(self):
        positions = {"381180.KS": pos(100, 12_000.0)}
        approved, rejected = validate([sell("381180.KS", tw=0.0), buy("381180.KS", tw=0.10)], 10_000_000.0, positions)
        assert rejected == [] and [a["side"] for a in approved] == ["SELL", "BUY"]

    @pytest.mark.parametrize("ticker", ["459580.KS", "411060.KS", "453850.KS"])
    def test_defensive_assets_are_exempt_from_cooldown(self, ticker):
        approved, rejected = validate([buy(ticker, tw=0.10, ev=None)], self.CASH, {}, cooldown={ticker})
        assert rejected == [] and approved[0]["ticker"] == ticker

    def test_mandatory_stop_then_ai_rebuy_end_to_end(self):
        positions = {"381180.KS": pos(100, 15_000.0)}  # −20% → hard stop
        acts, _, _ = mandatory(positions)
        approved, rejected = validate(acts + [buy("381180.KS", tw=0.10, conf=0.99)], 5_000_000.0, positions)
        assert [(a["side"], a["trigger_type"]) for a in approved] == [("SELL", "stop_loss")]
        assert "쿨다운" in rejected[0]["reject_reason"]


class TestInitialDeployGate:
    PROPOSALS = staticmethod(lambda: [buy("360750.KS", tw=0.45), buy("133690.KS", tw=0.30), buy("381170.KS", tw=0.15)])

    def _gross(self, approved):
        return sum(a["quantity"] * PRICES[a["ticker"]] * (1 + SLIP) for a in approved if a["ticker"] != "459580.KS")

    def test_all_cash_but_not_day1_is_limited_to_45pct(self):
        # e.g. fully liquidated after a stop-out: trades already exist → allow_initial_deploy=False
        approved, rejected = validate(self.PROPOSALS(), INIT_CAP, {}, initial_deploy=False)
        assert 0.44 * INIT_CAP < self._gross(approved) <= 0.45 * INIT_CAP + 1e-6
        assert [r["action"]["ticker"] for r in rejected] == ["133690.KS", "381170.KS"]  # turnover budget exhausted

    def test_day1_explicit_initial_deploy_allows_up_to_97pct(self):
        approved, rejected = validate(self.PROPOSALS(), INIT_CAP, {}, initial_deploy=True)
        assert rejected == []
        assert 0.45 * INIT_CAP < self._gross(approved) <= 0.97 * INIT_CAP

    def test_explicit_flag_overrides_holdings_heuristic(self):
        positions = {"459580.KS": pos(10, 52_000.0)}  # 520k parking held, yet still Day 1
        cash = INIT_CAP - 520_000.0
        approved, _ = validate(self.PROPOSALS(), cash, positions, initial_deploy=True)
        assert self._gross(approved) > 0.45 * INIT_CAP
        approved, _ = validate(self.PROPOSALS(), cash, positions, initial_deploy=None)  # heuristic: holdings → not initial
        assert self._gross(approved) <= 0.45 * INIT_CAP + 1e-6


class TestAutoFundingFromCdParking:
    POSITIONS = {"459580.KS": pos(200, 52_000.0), "360750.KS": pos(500, 20_000.0)}  # 10.4M parking + 10M core
    CASH = 100_000.0

    def test_buy_is_funded_by_selling_just_enough_parking(self):
        nav = nav_of(self.CASH, self.POSITIONS)
        approved, rejected = validate([buy("133690.KS", tw=0.10)], self.CASH, self.POSITIONS)
        assert rejected == []
        assert [(a["side"], a["ticker"], a["trigger_type"]) for a in approved] == [
            ("SELL", "459580.KS", "auto_funding"),
            ("BUY", "133690.KS", "ai_signal"),
        ]
        fund, buy_ = approved
        assert 0 < fund["quantity"] < 200
        assert buy_["quantity"] * PRICES["133690.KS"] > self.CASH  # really needed the funding
        cash_after = simulate_cash_after(approved, self.CASH)
        assert cash_after >= 0.03 * nav - 1e-6
        # minimal: one fewer parking share would leave less than the buy cost above the buffer… within one share
        assert cash_after - 0.03 * nav < sell_proceeds(1, PRICES["459580.KS"]) + buy_cost(1, PRICES["133690.KS"])

    def test_rejected_buy_never_sells_parking(self):
        approved, rejected = validate([buy("133690.KS", tw=0.10, ev=(101,))], self.CASH, self.POSITIONS)  # Fact-First fail
        assert approved == [] and "Fact-First" in rejected[0]["reject_reason"]

    def test_buying_parking_itself_never_self_funds(self):
        approved, rejected = validate([buy("459580.KS", tw=0.60, ev=None)], self.CASH, self.POSITIONS)
        assert all(a["side"] == "BUY" for a in approved)
        assert not any(a.get("trigger_type") == "auto_funding" for a in approved)

    def test_no_parking_held_means_no_funding_sell(self):
        positions = {"360750.KS": pos(1495, 20_000.0)}
        approved, rejected = validate([buy("133690.KS", tw=0.10)], self.CASH, positions)
        assert approved == [] and "최소 거래금액" in rejected[0]["reject_reason"]

    def test_parking_sale_does_not_consume_ai_turnover(self):
        positions = {"459580.KS": pos(500, 52_000.0), "360750.KS": pos(200, 20_000.0)}  # 26M + 4M
        nav = nav_of(0.0, positions)
        approved, rejected = validate([buy("133690.KS", tw=0.30), buy("381170.KS", tw=0.10)], 0.0, positions)
        assert rejected == []
        fund_gross = sum(a["estimated_amount_krw"] for a in approved if a["trigger_type"] == "auto_funding")
        risk_gross = sum(a["quantity"] * PRICES[a["ticker"]] * (1 + SLIP) for a in approved if a["side"] == "BUY")
        assert risk_gross <= 0.45 * nav + 1e-6
        assert fund_gross + risk_gross > 0.45 * nav  # would breach 45% if the parking sales were counted

    def test_ledger_executes_funding_pair_without_negative_cash(self, ledger, db):
        seed_ledger(ledger, db, self.CASH, self.POSITIONS)
        approved, _ = validate([buy("133690.KS", tw=0.10), buy("381170.KS", tw=0.10)], self.CASH, self.POSITIONS)
        assert sum(a.get("trigger_type") == "auto_funding" for a in approved) == 2
        executed = ledger.execute_actions("run-af", RUN_DATE.isoformat(), approved, PRICES)
        assert [(t["side"], t["ticker"], t["quantity"]) for t in executed] == [(a["side"], a["ticker"], a["quantity"]) for a in approved]
        state = db.fetch_one("SELECT cash FROM account_state")
        assert state["cash"] >= 0
        assert state["cash"] == pytest.approx(simulate_cash_after(approved, self.CASH), abs=1.0)
        assert state["cash"] >= 0.03 * nav_of(state["cash"], ledger.get_positions()) - 1.0


class TestCommissionInclusiveCostBasis:
    def test_round_trip_realized_pnl_equals_cash_delta(self, ledger, db):
        ledger.ensure_initialized(BM_PRICES)
        ledger.execute_actions("r1", "2026-12-28", [{"ticker": "381180.KS", "side": "BUY", "quantity": 100, "reason": "r"}], {"381180.KS": 10_000.0})
        ledger.execute_actions("r2", "2026-12-29", [{"ticker": "381180.KS", "side": "SELL", "quantity": 100, "reason": "x"}], {"381180.KS": 10_000.0})
        state = db.fetch_one("SELECT * FROM account_state")
        # buy commission is no longer silently lost: realized P&L == every won lost to slippage + both commissions
        assert state["realized_pnl_total"] == pytest.approx(state["cash"] - INIT_CAP, abs=0.1)
        assert state["realized_pnl_total"] < -(100 * 10_000.0 * SLIP * 2)  # more negative than slippage alone

    def test_new_position_avg_is_total_cost_over_qty(self, ledger, db):
        ledger.ensure_initialized(BM_PRICES)
        [tr] = ledger.execute_actions("r", "2026-12-28", [{"ticker": "133690.KS", "side": "BUY", "quantity": 7, "reason": "r"}], {"133690.KS": 100_000.0})
        assert ledger.get_positions()["133690.KS"]["avg_price"] == pytest.approx(tr["net_amount"] / 7, abs=0.01)
        assert ledger.get_positions()["133690.KS"]["avg_price"] > tr["exec_price"]


class TestEmergencyFlagPersistence:
    def test_execute_actions_persists_flag_and_none_keeps_previous(self, ledger, db):
        ledger.ensure_initialized(BM_PRICES)
        flag = lambda: db.fetch_one("SELECT emergency_cut_active FROM account_state")["emergency_cut_active"]  # noqa: E731
        assert flag() == 0
        ledger.execute_actions("a", "2026-12-28", [], BM_PRICES, emergency_cut_active=True)
        assert flag() == 1
        ledger.execute_actions("b", "2026-12-29", [], BM_PRICES)  # None → unchanged
        assert flag() == 1
        ledger.execute_actions("c", "2026-12-30", [], BM_PRICES, emergency_cut_active=False)
        assert flag() == 0

    def test_legacy_db_without_column_is_migrated(self, tmp_path):
        path = tmp_path / "legacy.db"
        with sqlite3.connect(path) as conn:
            conn.execute(
                """CREATE TABLE account_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1), initial_capital REAL NOT NULL, cash REAL NOT NULL,
                    peak_nav REAL NOT NULL, lockdown_until TEXT, start_date TEXT NOT NULL, end_date TEXT NOT NULL,
                    benchmark_units_json TEXT NOT NULL, realized_pnl_total REAL NOT NULL DEFAULT 0.0,
                    total_commission REAL NOT NULL DEFAULT 0.0, updated_at TEXT NOT NULL)"""
            )
            conn.execute(
                "INSERT INTO account_state VALUES (1, 30000000, 1234.5, 30000000, NULL, '2026-12-28', '2028-04-28', '{}', 0, 0, 'x')"
            )
        legacy_db = Database(path)
        row = legacy_db.fetch_one("SELECT cash, emergency_cut_active FROM account_state WHERE id = 1")
        assert row == {"cash": 1234.5, "emergency_cut_active": 0}
        Database(path)  # idempotent re-open must not try to add the column twice
