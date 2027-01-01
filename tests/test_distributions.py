"""분배금 반영: 권리 수량, 중복 방지, 소급 정정, 벤치마크 재투자, 세금."""
from __future__ import annotations

import sqlite3

import pandas as pd
import pytest

from src.collectors.market_prices import _extract_distributions
from src.db import Database
from src.engine.ledger import PaperLedger
from tests import isolate_environment, real_universe

SPX, DIV, CD = "360750.KS", "161510.KS", "459580.KS"
D1, D2, D3 = "2026-12-28", "2026-12-29", "2026-12-30"
P1 = {SPX: 20_000.0, DIV: 10_000.0, CD: 1_000_000.0}
P2 = {SPX: 20_000.0, DIV: 9_900.0, CD: 997_000.0}
P3 = {SPX: 20_200.0, DIV: 9_950.0, CD: 997_100.0}


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    attempts = isolate_environment(monkeypatch, tmp_path)
    yield
    assert not attempts


def dist(ticker, ex, amount, close):
    return {"ticker": ticker, "name": ticker, "ex_date": ex, "amount_per_unit": amount, "close_price": close}


DISTS = [dist(CD, D2, 3_000.0, 997_000.0), dist(DIV, D2, 100.0, 9_900.0)]


def make(tmp_path, name="a.db"):
    db = Database(tmp_path / name)
    return db, PaperLedger(db, universe=real_universe())


def order(side, ticker, qty):
    return {"ticker": ticker, "side": side, "quantity": qty, "reason": "t"}


def day(db, ledger, d, prices, dists=(), actions=()):
    db.executemany(
        "INSERT OR REPLACE INTO market_snapshots (run_date, symbol, kind, close_price) VALUES (?, ?, 'etf', ?)",
        [(d, t, p) for t, p in prices.items()],
    )
    ledger.ensure_initialized(prices)
    applied = ledger.apply_distributions(list(dists), d)
    ledger.execute_actions(f"r-{d}", d, list(actions), prices)
    return applied, ledger.mark_to_market_and_record_nav(d, prices, "ROTATION")


def test_ex_date_drop_is_offset_for_account_and_benchmark(tmp_path):
    db, ledger = make(tmp_path)
    _, n1 = day(db, ledger, D1, P1, actions=[order("BUY", CD, 5)])
    applied, n2 = day(db, ledger, D2, P2, DISTS)
    assert {a["ticker"]: a["gross_amount"] for a in applied} == {CD: 15_000.0, DIV: 0.0}
    assert n2["total_nav"] == pytest.approx(n1["total_nav"], abs=0.02)
    assert n2["benchmark_nav"] == pytest.approx(30_000_000.0, abs=0.02)
    assert n2["distributions_total"] == 15_000.0


def test_same_distribution_is_applied_once(tmp_path):
    db, ledger = make(tmp_path)
    day(db, ledger, D1, P1, actions=[order("BUY", CD, 5)])
    day(db, ledger, D2, P2, DISTS)
    before = db.fetch_one("SELECT * FROM account_state")
    assert ledger.apply_distributions(DISTS, D3) == []
    assert db.fetch_one("SELECT * FROM account_state") == before


def test_entitlement_uses_quantity_held_before_ex_date(tmp_path):
    db, ledger = make(tmp_path)
    day(db, ledger, D1, P1, actions=[order("BUY", CD, 5)])
    # 분배락일 당일 매수분은 권리가 없고, 당일 매도분은 권리가 있다
    day(db, ledger, D2, P2, actions=[order("SELL", CD, 5), order("BUY", SPX, 100)])
    applied = ledger.apply_distributions(DISTS + [dist(SPX, D2, 50.0, 20_000.0)], D3)
    assert {a["ticker"]: a["quantity"] for a in applied} == {CD: 5, DIV: 0, SPX: 0}


def test_ignores_first_day_and_future_ex_dates(tmp_path):
    db, ledger = make(tmp_path)
    assert ledger.apply_distributions([dist(CD, D1, 3_000.0, 1e6)], D1) == []
    day(db, ledger, D1, P1, actions=[order("BUY", CD, 5)])
    assert ledger.apply_distributions([dist(DIV, D1, 100.0, 1e4), dist(CD, D3, 3_000.0, 1e6)], D2) == []


def test_late_distribution_restates_history_like_on_time(tmp_path):
    results = []
    for name, late in (("ontime.db", False), ("late.db", True)):
        db, ledger = make(tmp_path, name)
        day(db, ledger, D1, P1, actions=[order("BUY", CD, 20), order("BUY", SPX, 200)])
        day(db, ledger, D2, P2, () if late else DISTS)
        day(db, ledger, D3, P3, () if late else DISTS)
        if late:
            assert len(ledger.apply_distributions(DISTS, D3)) == 2
        rows = db.fetch_all("SELECT * FROM daily_nav ORDER BY nav_date")
        state = db.fetch_one("SELECT cash, peak_nav, distributions_total FROM account_state")
        results.append((rows, state))
    (r1, s1), (r2, s2) = results
    assert s1 == pytest.approx(s2, abs=0.02)
    for a, b in zip(r1, r2, strict=True):
        for k in a.keys() - {"created_at", "nav_date", "regime"}:
            tol = 0.0002 if k.endswith("_weight") else 0.02
            assert a[k] == pytest.approx(b[k], abs=tol), (a["nav_date"], k)


def test_distributions_count_as_isa_profit(tmp_path):
    db, ledger = make(tmp_path)
    state = {**ledger.ensure_initialized(P1), "cash": 33_000_000.0, "distributions_total": 3_000_000.0}
    assert ledger.compute_portfolio_metrics(state, {}, P1)["estimated_isa_tax"] == pytest.approx(99_000.0)


def test_migrates_existing_database(tmp_path):
    db, ledger = make(tmp_path)
    ledger.ensure_initialized(P1)
    with sqlite3.connect(db.path) as c:
        c.execute("ALTER TABLE account_state DROP COLUMN distributions_total")
        c.execute("DROP TABLE distributions")
    row = Database(db.path).fetch_one("SELECT * FROM account_state")
    assert row["distributions_total"] == 0.0 and row["cash"] == 30_000_000.0


def test_extract_distributions_rejects_implausible_amounts():
    df = pd.DataFrame(
        {"Close": [100.0, 100.0, 100.0], "Dividends": [0.0, 2.0, 90.0]},
        index=pd.to_datetime([D1, D2, D3]),
    )
    out, errs = _extract_distributions(df, CD, "cd")
    assert [(d["ex_date"], d["amount_per_unit"]) for d in out] == [(D2, 2.0)]
    assert errs == [f"distribution_suspect:{CD}:{D3}:90.0"]
