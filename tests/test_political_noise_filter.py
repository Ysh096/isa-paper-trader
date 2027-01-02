"""3등급 팩트 분류(hard_data / enacted_policy / political_rhetoric) 및 정치 노이즈 차단 테스트."""
from __future__ import annotations

from datetime import date
import copy
import json
import sqlite3

import pytest

import src.ai.pipeline as pipeline_mod
import src.collectors.orchestrator as orch_mod
import src.runner as runner_mod
from src.ai.pipeline import run_fact_extraction_stage, run_trade_decision_stage
from src.collectors.fundamentals import build_hard_market_facts
from src.collectors.leader_radar import collect_leader_radar
from src.db import Database
from src.engine.ledger import PaperLedger
from src.engine.risk_guard import ProposedAction, validate_and_filter_actions
from tests import isolate_environment, make_regime, real_risk_locks, real_universe, risk_on_macros
from tests.test_pipeline_e2e import (
    CATALYST_NEWS,
    ETF_PRICES,
    INVESTOR_ITEMS,
    RAW_NEWS,
    URL_CATALYST,
    URL_DRAM,
    URL_MSFT,
    URL_TSMC,
    FakeGemini,
    _action,
    _context,
    _etf_snapshots,
    _fact,
)

RUN_DATE = date(2027, 1, 4)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    attempts = isolate_environment(monkeypatch, tmp_path)
    yield
    assert not attempts, f"live external call attempted: {attempts}"


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "noise_filter.db")


# ═════════════════════════════════════════════════════════════════════════════
# 1. DB migration & fact_tier extraction
# ═════════════════════════════════════════════════════════════════════════════


def test_migrates_existing_fundamental_facts_without_fact_tier(tmp_path):
    db_path = tmp_path / "legacy.db"
    db = Database(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute("ALTER TABLE fundamental_facts DROP COLUMN fact_tier")
        conn.execute(
            """
            INSERT INTO fundamental_facts (run_date, sector, headline, verified, created_at)
            VALUES ('2026-12-28', 'macro_us', 'legacy fact', 1, '2026-12-28T00:00:00Z')
            """
        )
    migrated = Database(db_path)
    row = migrated.fetch_one("SELECT fact_tier FROM fundamental_facts WHERE headline = 'legacy fact'")
    assert row is not None and row["fact_tier"] == "hard_data"


def test_fact_extraction_persists_three_tiers_and_downgrades_invalid(db, monkeypatch):
    resp = {
        "leading_theme_summary": "업황과 정치 노이즈 혼재",
        "extracted_facts": [
            {**_fact(URL_DRAM, "D램 계약가 +18%"), "fact_tier": "hard_data"},
            {**_fact(URL_TSMC, "미 대중 반도체 수출통제 행정명령 오늘 발효"), "fact_tier": "enacted_policy"},
            {**_fact(URL_MSFT, "트럼프 관세 100% 가능성 시사 발언", "macro_us"), "fact_tier": "political_rhetoric"},
            {**_fact(URL_CATALYST, "알 수 없는 등급 테스트", "macro_us"), "fact_tier": "rumor_xyz"},
        ],
        "investor_signals": [],
    }
    monkeypatch.setattr(pipeline_mod, "call_gemini_json", FakeGemini(fact_response=resp))
    out, _, _ = run_fact_extraction_stage(RUN_DATE, _context(), db)

    by_url = {r["source_url"]: r["fact_tier"] for r in db.fetch_all("SELECT source_url, fact_tier FROM fundamental_facts")}
    assert by_url == {
        URL_DRAM: "hard_data",
        URL_TSMC: "enacted_policy",
        URL_MSFT: "political_rhetoric",
        URL_CATALYST: "political_rhetoric",  # unknown tier safely downgraded
    }
    assert len(out["extracted_facts"]) == 4


# ═════════════════════════════════════════════════════════════════════════════
# 2. Risk guard hard locks for political_rhetoric
# ═════════════════════════════════════════════════════════════════════════════


FACT_TIERS = {
    1: "hard_data",
    2: "hard_data",
    3: "enacted_policy",
    4: "enacted_policy",
    5: "political_rhetoric",
    6: "political_rhetoric",
}
VALID_IDS = set(FACT_TIERS.keys())


def _buy(ticker: str, ev: list[int], tw: float = 0.15) -> ProposedAction:
    return ProposedAction(
        ticker=ticker, side="BUY", target_weight=tw, amount_krw=None,
        reason="test", evidence_ids=ev, confidence=0.80, trigger_type="ai_signal",
    )


def _sell(ticker: str, ev: list[int] | None, trigger: str = "ai_signal") -> ProposedAction:
    return ProposedAction(
        ticker=ticker, side="SELL", target_weight=0.0, amount_krw=None,
        reason="test sell", evidence_ids=ev, confidence=0.80, trigger_type=trigger,
    )


class TestPoliticalNoiseRiskLocks:
    def _validate(self, actions, positions=None, cash=30_000_000.0):
        return validate_and_filter_actions(
            run_date=RUN_DATE,
            proposed=actions,
            cash=cash,
            positions=positions or {},
            prices=ETF_PRICES,
            regime=make_regime("RISK_ON"),
            valid_fact_ids=VALID_IDS,
            fact_tiers=FACT_TIERS,
            universe=real_universe(),
            risk_locks=real_risk_locks(),
        )

    def test_buy_with_only_political_rhetoric_is_rejected(self):
        approved, rejected = self._validate([_buy("360750.KS", [5, 6])])
        assert approved == []
        assert "정치 발언 노이즈 차단" in rejected[0]["reject_reason"]

    def test_buy_with_one_hard_and_one_rhetoric_is_rejected(self):
        approved, rejected = self._validate([_buy("360750.KS", [1, 5])])
        assert approved == []
        assert "정치 발언 노이즈 차단" in rejected[0]["reject_reason"]

    def test_buy_with_only_enacted_policy_and_zero_hard_data_is_rejected(self):
        approved, rejected = self._validate([_buy("360750.KS", [3, 4])])
        assert approved == []
        assert "Hard Data 락" in rejected[0]["reject_reason"]

    def test_buy_with_hard_data_plus_enacted_policy_is_approved(self):
        approved, rejected = self._validate([_buy("360750.KS", [1, 3])])
        assert rejected == [] and approved[0]["ticker"] == "360750.KS"

    def test_buy_with_two_hard_data_plus_extra_rhetoric_is_approved(self):
        approved, rejected = self._validate([_buy("360750.KS", [1, 2, 5])])
        assert rejected == [] and approved[0]["ticker"] == "360750.KS"

    def test_ai_panic_sell_citing_only_political_rhetoric_is_blocked(self):
        positions = {"360750.KS": {"quantity": 200, "avg_price": 20_000.0, "peak_price": 20_000.0}}
        approved, rejected = self._validate([_sell("360750.KS", [5, 6])], positions=positions, cash=26_000_000.0)
        assert approved == []
        assert "정치 발언 노이즈 매도 차단" in rejected[0]["reject_reason"]

    def test_ai_sell_citing_rhetoric_and_hard_data_is_allowed(self):
        positions = {"360750.KS": {"quantity": 200, "avg_price": 20_000.0, "peak_price": 20_000.0}}
        approved, rejected = self._validate([_sell("360750.KS", [5, 1])], positions=positions, cash=26_000_000.0)
        assert rejected == [] and approved[0]["side"] == "SELL"

    def test_mandatory_stop_loss_sell_never_blocked_by_rhetoric_filter(self):
        positions = {"360750.KS": {"quantity": 200, "avg_price": 22_000.0, "peak_price": 22_000.0}}
        approved, rejected = self._validate([_sell("360750.KS", [5], trigger="stop_loss")], positions=positions, cash=25_600_000.0)
        assert rejected == [] and approved[0]["trigger_type"] == "stop_loss"


# ═════════════════════════════════════════════════════════════════════════════
# 3. Multi-day diagnosis context & full daily cycle integration
# ═════════════════════════════════════════════════════════════════════════════


def test_decision_prompt_includes_recent_4_days_diagnoses_and_fact_tiers(db, monkeypatch):
    # Seed 5 past decisions (including a duplicate day) + 1 future day
    rows = [
        ("r1", "2026-12-28", "ROTATION", "12-28 진단: 트럼프 관세 50% 위협 보도"),
        ("r2", "2026-12-29", "ROTATION", "12-29 구버전"),
        ("r3", "2026-12-29", "ROTATION", "12-29 진단: 관세 위협 하루 만에 유예"),
        ("r4", "2026-12-30", "ROTATION", "12-30 진단: 전력망 수주 확대"),
        ("r5", "2026-12-31", "ROTATION", "12-31 진단: 연말 휴장 관망"),
        ("r6", "2027-01-01", "ROTATION", "01-01 진단: 신정 휴장"),
        ("r7", "2027-01-04", "ROTATION", "당일 중복 제외되어야 함"),
    ]
    for rid, rd, reg, diag in rows:
        db.execute(
            """
            INSERT INTO decisions (run_id, run_date, regime, market_diagnosis,
                raw_decision_json, approved_actions_json, rejected_actions_json, llm_provider, created_at)
            VALUES (?, ?, ?, ?, '{}', '[]', '[]', 'test', '2027-01-01T00:00:00Z')
            """,
            (rid, rd, reg, diag),
        )

    resp = {
        "leading_theme_summary": "요약",
        "extracted_facts": [
            {**_fact(URL_DRAM, "D램 계약가 +18%"), "fact_tier": "hard_data"},
            {**_fact(URL_MSFT, "트럼프 관세 발언", "macro_us"), "fact_tier": "political_rhetoric"},
        ],
        "investor_signals": [],
    }
    monkeypatch.setattr(pipeline_mod, "call_gemini_json", FakeGemini(db=db, fact_response=resp))
    run_fact_extraction_stage(RUN_DATE, _context(), db)

    fake = FakeGemini(db=db, decision_fn=lambda ev: {"market_diagnosis": "ok", "thesis_reviews": [], "actions": [], "watch_list": []})
    monkeypatch.setattr(pipeline_mod, "call_gemini_json", fake)
    ctx = {"market": {"etfs": {}, "prices": dict(ETF_PRICES), "macros": risk_on_macros()}, "radar": {"leaders": []}}
    metrics = {"total_nav": 30_000_000.0, "cash": 30_000_000.0, "leveraged_weight": 0.0, "kr_sector_weight": 0.0}
    run_trade_decision_stage(RUN_DATE, make_regime("RISK_ON"), metrics, {}, [], [], ctx, "summary", db, universe=real_universe())

    prompt = fake.calls[0]["prompt"]
    assert "political_rhetoric" in prompt
    assert "01-01 진단" in prompt and "12-29 진단: 관세 위협 하루 만에 유예" in prompt
    assert "12-29 구버전" not in prompt
    assert "12-28 진단" not in prompt  # capped at most recent 4 distinct days
    assert "당일 중복 제외되어야 함" not in prompt


def test_e2e_daily_cycle_blocks_rhetoric_only_buy_and_panic_sell(db, monkeypatch):
    # Pre-seed S&P500 holding
    ledger = PaperLedger(db)
    ledger.ensure_initialized(ETF_PRICES)
    ledger.execute_actions(
        "seed", "2026-12-30",
        [{"ticker": "360750.KS", "side": "BUY", "quantity": 200, "reason": "seed"}],
        ETF_PRICES,
    )

    monkeypatch.setattr(
        orch_mod,
        "collect_market_prices",
        lambda as_of=None, universe=None: {
            "etfs": _etf_snapshots(real_universe(), ETF_PRICES),
            "macros": risk_on_macros(),
            "prices": dict(ETF_PRICES),
            "distributions": [],
            "is_live": False,
            "errors": [],
        },
    )
    monkeypatch.setattr(
        orch_mod,
        "collect_sector_fundamentals",
        lambda macros, cfg=None: {
            "hard_facts": build_hard_market_facts(macros),
            "raw_news": copy.deepcopy(RAW_NEWS),
            "errors": [],
        },
    )
    monkeypatch.setattr(orch_mod, "collect_investor_signals", lambda cfg=None: {"items": copy.deepcopy(INVESTOR_ITEMS), "errors": []})
    monkeypatch.setattr(
        orch_mod,
        "collect_leader_radar",
        lambda etfs, cfg=None: {**collect_leader_radar(etfs, {"leader_radar_queries": []}), "catalyst_news": copy.deepcopy(CATALYST_NEWS)},
    )
    monkeypatch.setattr(runner_mod, "send_telegram_message", lambda html, *a, **kw: (True, "ok"))

    fact_resp = {
        "leading_theme_summary": "정치 발언 vs 실측 업황",
        "extracted_facts": [
            {**_fact(URL_DRAM, "D램 계약가 +18%"), "fact_tier": "hard_data"},
            {**_fact(URL_TSMC, "미 반도체법 보조금 집행 확정"), "fact_tier": "enacted_policy"},
            {**_fact(URL_MSFT, "트럼프 관세 검토 발언", "macro_us"), "fact_tier": "political_rhetoric"},
            {**_fact(URL_CATALYST, "트럼프 이란 발언 번복", "macro_us"), "fact_tier": "political_rhetoric"},
        ],
        "investor_signals": [],
    }

    def decision_fn(_news_ids):
        facts = db.fetch_all("SELECT id, fact_tier, source_url FROM fundamental_facts WHERE run_date = ?", (RUN_DATE.isoformat(),))
        rhet = [f["id"] for f in facts if f["fact_tier"] == "political_rhetoric"]
        hard = [f["id"] for f in facts if f["source_url"] == URL_DRAM]
        enacted = [f["id"] for f in facts if f["source_url"] == URL_TSMC]
        return {
            "market_diagnosis": "정치 발언 테스트",
            "thesis_reviews": [],
            "watch_list": [],
            "actions": [
                # Blocked panic sell (rhetoric only)
                {"ticker": "360750.KS", "side": "SELL", "target_weight": 0.0, "reason": "트럼프 발언 우려", "thesis_summary": "x", "invalidation_condition": "x", "evidence_ids": rhet, "confidence": 0.9},
                # Blocked buy (rhetoric only)
                _action("133690.KS", 0.15, rhet, 0.90),
                # Approved buy (hard_data + enacted_policy)
                _action("381180.KS", 0.15, hard + enacted, 0.85),
            ],
        }

    monkeypatch.setattr(pipeline_mod, "call_gemini_json", FakeGemini(db=db, fact_response=fact_resp, decision_fn=decision_fn))
    res = runner_mod.execute_daily_cycle(run_date=RUN_DATE, db=db, notify_telegram=False)

    assert [(t["ticker"], t["side"]) for t in res["executed_trades"]] == [("381180.KS", "BUY")]
    rej_map = {(r["action"]["ticker"], r["action"]["side"]): r["reject_reason"] for r in res["rejected_actions"]}
    assert "정치 발언 노이즈 매도 차단" in rej_map[("360750.KS", "SELL")]
    assert "정치 발언 노이즈 차단" in rej_map[("133690.KS", "BUY")]
    assert "360750.KS" in res["positions"]  # S&P500 was protected from panic sell!
