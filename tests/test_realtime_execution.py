"""장 마감 전(15:05 KST) 네이버 무지연 실시간 시세 병합 + 체결 직전 시세 재조회 검증."""
from __future__ import annotations

from datetime import date, datetime
import copy
import json

import pandas as pd
import pytest

import src.ai.pipeline as pipeline_mod
import src.collectors.market_prices as mp_mod
import src.collectors.orchestrator as orch_mod
import src.runner as runner_mod
from src.calendar_krx import KST
from src.collectors.fundamentals import build_hard_market_facts
from src.collectors.leader_radar import collect_leader_radar
from src.collectors.market_prices import (
    _merge_realtime_quote,
    collect_market_prices,
    fetch_naver_realtime_quotes,
    refresh_live_execution_prices,
)
from src.db import Database
from src.engine.ledger import PaperLedger
from src.web.app import _next_run_info
from tests import isolate_environment, real_universe, risk_on_macros
from tests.test_pipeline_e2e import (
    CATALYST_NEWS,
    ETF_PRICES,
    INVESTOR_ITEMS,
    RAW_NEWS,
    FakeGemini,
    _action,
    _etf_snapshots,
)

TRADING_DAY = date(2027, 1, 4)  # Monday


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    attempts = isolate_environment(monkeypatch, tmp_path)
    yield
    assert not attempts, f"live external call attempted: {attempts}"


@pytest.fixture
def db(tmp_path):
    return Database(tmp_path / "rt_trader.db")


# ═════════════════════════════════════════════════════════════════════════════
# 1. Naver polling API parsing & intraday merge
# ═════════════════════════════════════════════════════════════════════════════


class TestNaverRealtimeQuotes:
    def test_parses_batch_payload_and_skips_invalid(self, monkeypatch):
        payload = {
            "datas": [
                {
                    "itemCode": "360750",
                    "closePriceRaw": "24650",
                    "openPriceRaw": "24500",
                    "highPriceRaw": "24700",
                    "lowPriceRaw": "24480",
                    "accumulatedTradingVolumeRaw": "14200000",
                    "fluctuationsRatioRaw": "0.57",
                    "marketStatus": "OPEN",
                    "localTradedAt": "2027-01-04T15:05:12+09:00",
                },
                {
                    "itemCode": "133690",
                    "closePrice": "165,200",
                    "accumulatedTradingVolume": "1,234,567",
                    "fluctuationsRatio": "-0.12",
                    "marketStatus": "OPEN",
                    "localTradedAt": "2027-01-04T15:05:10+09:00",
                },
                {"itemCode": "000000", "closePriceRaw": "0"},  # invalid price
            ]
        }

        class FakeResp:
            status_code = 200

            def json(self):
                return payload

        called_urls: list[str] = []

        def fake_get(url, headers=None, timeout=None):
            called_urls.append(url)
            return FakeResp()

        monkeypatch.setattr(mp_mod.requests, "get", fake_get)
        quotes = fetch_naver_realtime_quotes(["360750", "133690", "360750"])

        assert len(called_urls) == 1
        assert called_urls[0].endswith("/360750,133690")
        assert set(quotes) == {"360750", "133690"}
        assert quotes["360750"]["price"] == 24650.0
        assert quotes["360750"]["volume"] == 14200000.0
        assert quotes["360750"]["data_date"] == "2027-01-04"
        assert quotes["360750"]["market_status"] == "OPEN"
        assert quotes["133690"]["price"] == 165200.0
        assert quotes["133690"]["volume"] == 1234567.0
        assert quotes["133690"]["change_1d_pct"] == -0.12

    def test_network_error_returns_empty_dict_safely(self, monkeypatch):
        def boom(*args, **kwargs):
            raise ConnectionError("network down")

        monkeypatch.setattr(mp_mod.requests, "get", boom)
        assert fetch_naver_realtime_quotes(["360750"]) == {}


class TestMergeRealtimeQuote:
    def _sample_df(self, tz: str | None = None) -> pd.DataFrame:
        idx = pd.to_datetime(["2026-12-28", "2026-12-29", "2026-12-30"])
        if tz:
            idx = idx.tz_localize(tz)
        return pd.DataFrame(
            {
                "Open": [24000.0, 24200.0, 24450.0],
                "High": [24300.0, 24500.0, 24590.0],
                "Low": [23900.0, 24100.0, 24435.0],
                "Close": [24200.0, 24525.0, 24510.0],
                "Volume": [10_000_000.0, 12_000_000.0, 15_000_000.0],
                "Dividends": [0.0, 0.0, 0.0],
            },
            index=idx,
        )

    @pytest.mark.parametrize("tz", [None, "Asia/Seoul", "UTC"])
    def test_appends_new_intraday_row_when_quote_is_newer(self, tz):
        df = self._sample_df(tz=tz)
        quote = {
            "price": 24755.0,
            "open": 24600.0,
            "high": 24800.0,
            "low": 24550.0,
            "volume": 13_500_000.0,
            "data_date": "2027-01-04",
        }
        merged = _merge_realtime_quote(df, quote)
        assert len(merged) == 4
        assert str(merged.index[-1].date()) == "2027-01-04"
        assert float(merged["Close"].iloc[-1]) == 24755.0
        assert float(merged["Volume"].iloc[-1]) == 13_500_000.0
        assert float(merged["Dividends"].iloc[-1]) == 0.0

    def test_overwrites_same_day_delayed_bar_with_realtime_price(self):
        df = self._sample_df()
        quote = {"price": 24999.0, "volume": 18_000_000.0, "data_date": "2026-12-30"}
        merged = _merge_realtime_quote(df, quote)
        assert len(merged) == 3
        assert float(merged["Close"].iloc[-1]) == 24999.0
        assert float(merged["Volume"].iloc[-1]) == 18_000_000.0

    def test_ignores_older_quote(self):
        df = self._sample_df()
        quote = {"price": 19999.0, "data_date": "2026-12-29"}
        merged = _merge_realtime_quote(df, quote)
        assert len(merged) == 3
        assert float(merged["Close"].iloc[-1]) == 24510.0

    def test_builds_single_row_df_when_yfinance_missing(self):
        quote = {"price": 24600.0, "volume": 5_000_000.0, "data_date": "2027-01-04"}
        merged = _merge_realtime_quote(None, quote)
        assert len(merged) == 1
        assert float(merged["Close"].iloc[-1]) == 24600.0
        assert str(merged.index[-1].date()) == "2027-01-04"


class TestCollectAndRefreshPrices:
    def test_as_of_replay_never_calls_naver_realtime(self, monkeypatch):
        universe = {
            "etfs": [
                {
                    "ticker": "360750.KS",
                    "code": "360750",
                    "name": "TIGER 미국S&P500",
                    "category": "US_CORE",
                    "theme": "us_broad",
                    "region": "US",
                    "leverage": 1.0,
                    "is_inverse": False,
                }
            ],
            "macro_symbols": {},
        }
        hist = pd.DataFrame(
            {"Close": [24000.0, 24510.0], "Volume": [10_000_000.0, 12_000_000.0], "Dividends": [0.0, 0.0]},
            index=pd.to_datetime(["2026-12-29", "2026-12-30"]),
        )
        monkeypatch.setattr(mp_mod.yf, "download", lambda *a, **kw: hist)

        def fail_if_called(*args, **kwargs):
            raise AssertionError("as_of replay must not call live Naver quotes")

        monkeypatch.setattr(mp_mod, "fetch_naver_realtime_quotes", fail_if_called)
        res = collect_market_prices(as_of=date(2026, 12, 30), universe=universe)
        assert res["is_live"] is False
        assert res["prices"]["360750.KS"] == 24510.0

    def test_live_mode_merges_naver_realtime_into_yfinance_history(self, monkeypatch):
        universe = {
            "etfs": [
                {
                    "ticker": "360750.KS",
                    "code": "360750",
                    "name": "TIGER 미국S&P500",
                    "category": "US_CORE",
                    "theme": "us_broad",
                    "region": "US",
                    "leverage": 1.0,
                    "is_inverse": False,
                }
            ],
            "macro_symbols": {},
        }
        hist = pd.DataFrame(
            {"Close": [24000.0, 24500.0], "Volume": [10_000_000.0, 12_000_000.0], "Dividends": [0.0, 0.0]},
            index=pd.to_datetime(["2026-12-29", "2026-12-30"]),
        )
        monkeypatch.setattr(mp_mod.yf, "download", lambda *a, **kw: hist)
        monkeypatch.setattr(
            mp_mod,
            "fetch_naver_realtime_quotes",
            lambda codes: {
                "360750": {
                    "code": "360750",
                    "price": 24990.0,
                    "volume": 15_000_000.0,
                    "change_1d_pct": 2.0,
                    "market_status": "OPEN",
                    "traded_at": "2027-01-04T15:05:03+09:00",
                    "data_date": "2027-01-04",
                }
            },
        )
        res = collect_market_prices(as_of=None, universe=universe)
        assert res["is_live"] is True
        assert res["realtime_quotes_count"] == 1
        snap = res["etfs"]["360750.KS"]
        assert snap["close_price"] == 24990.0
        assert snap["change_1d_pct"] == 2.0
        assert snap["data_date"] == "2027-01-04"
        assert snap["price_source"] == "naver_realtime"

    def test_refresh_live_execution_prices_preserves_fallback_and_tracks_drift(self, monkeypatch):
        universe = real_universe()
        base = dict(ETF_PRICES)
        monkeypatch.setattr(
            mp_mod,
            "fetch_naver_realtime_quotes",
            lambda codes: {
                "360750": {
                    "price": 20_400.0,  # +2.0% drift
                    "market_status": "OPEN",
                    "traded_at": "2027-01-04T15:09:15+09:00",
                }
            },
        )
        refreshed, meta = refresh_live_execution_prices(base, universe=universe)
        assert refreshed["360750.KS"] == 20_400.0
        assert refreshed["133690.KS"] == base["133690.KS"]  # untouched fallback
        assert meta["refreshed_count"] == 1
        assert meta["max_drift_pct"] == pytest.approx(2.0)
        assert meta["market_status"] == "OPEN"


# ═════════════════════════════════════════════════════════════════════════════
# 2. E2E post-decision price refresh (15:05 decision → 15:09 execution)
# ═════════════════════════════════════════════════════════════════════════════


def _install_live_cycle(db, monkeypatch, decision_prices, exec_prices, decision_fn):
    def fake_market(as_of=None, universe=None):
        etfs = _etf_snapshots(real_universe(), decision_prices)
        return {
            "etfs": etfs,
            "macros": risk_on_macros(),
            "prices": {t: s["close_price"] for t, s in etfs.items()},
            "distributions": [],
            "is_live": as_of is None,
            "realtime_quotes_count": len(etfs) if as_of is None else 0,
            "errors": [],
        }

    refresh_calls: list[dict[str, float]] = []

    def fake_refresh(base_prices, universe=None):
        refresh_calls.append(dict(base_prices))
        merged = {**base_prices, **exec_prices}
        return merged, {
            "refreshed_count": len(exec_prices),
            "total_etfs": len(base_prices),
            "max_drift_pct": 2.5,
            "market_status": "OPEN",
            "traded_at": "2027-01-04T15:09:05+09:00",
            "skipped": False,
        }

    monkeypatch.setattr(orch_mod, "collect_market_prices", fake_market)
    monkeypatch.setattr(
        orch_mod,
        "collect_sector_fundamentals",
        lambda macros, cfg=None: {
            "hard_facts": build_hard_market_facts(macros),
            "raw_news": copy.deepcopy(RAW_NEWS),
            "errors": [],
        },
    )
    monkeypatch.setattr(
        orch_mod,
        "collect_investor_signals",
        lambda cfg=None: {"items": copy.deepcopy(INVESTOR_ITEMS), "errors": []},
    )
    monkeypatch.setattr(
        orch_mod,
        "collect_leader_radar",
        lambda etfs, cfg=None: {
            **collect_leader_radar(etfs, {"leader_radar_queries": []}),
            "catalyst_news": copy.deepcopy(CATALYST_NEWS),
        },
    )
    monkeypatch.setattr(runner_mod, "refresh_live_execution_prices", fake_refresh)
    monkeypatch.setattr(runner_mod, "send_telegram_message", lambda html, *a, **kw: (True, "ok"))

    llm = FakeGemini(db=db, decision_fn=decision_fn)
    monkeypatch.setattr(pipeline_mod, "call_gemini_json", llm)
    return llm, refresh_calls


class TestPostDecisionExecutionRefresh:
    def test_decides_at_1505_price_and_executes_at_1509_price(self, db, monkeypatch):
        decision_prices = dict(ETF_PRICES)  # 360750.KS = 20,000
        exec_prices = {"360750.KS": 20_777.0}  # moved +3.885% while LLM analyzed

        llm, refresh_calls = _install_live_cycle(
            db,
            monkeypatch,
            decision_prices,
            exec_prices,
            decision_fn=lambda ev: {
                "market_diagnosis": "실시간 체결 테스트",
                "thesis_reviews": [],
                "watch_list": [],
                "actions": [_action("360750.KS", 0.20, ev[:2], 0.80)],
            },
        )
        res = runner_mod.execute_daily_cycle(run_date=TRADING_DAY, db=db, notify_telegram=True)

        assert len(refresh_calls) == 1
        assert res["price_refresh"]["refreshed_count"] == 1
        # LLM saw the 15:05 decision price (20,000), not the future 15:09 price (20,777)
        dec_prompt = llm.calls[1]["prompt"]
        assert '"ticker": "360750.KS"' in dec_prompt
        assert '"close": 20000.0' in dec_prompt and "20777.0" not in dec_prompt

        # Trade executed at 15:09 price (20,777 * 1.0008 slippage)
        [tr] = res["executed_trades"]
        assert tr["ticker"] == "360750.KS"
        assert tr["market_price"] == pytest.approx(20_777.0)
        assert tr["exec_price"] == pytest.approx(20_777.0 * 1.0008)

        # market_snapshots synced to execution price so dashboard & daily_nav agree
        snap = db.fetch_one(
            "SELECT close_price FROM market_snapshots WHERE run_date = ? AND symbol = '360750.KS'",
            (TRADING_DAY.isoformat(),),
        )
        assert snap["close_price"] == pytest.approx(20_777.0)

    def test_intraday_drop_during_llm_triggers_mandatory_stop_loss(self, db, monkeypatch):
        # Held at avg 20,000: at 15:05 it is 18,600 (-7.0%, safe), at 15:09 it drops to 18,400 (-8.0%, hard stop!)
        ledger = PaperLedger(db)
        ledger.ensure_initialized(ETF_PRICES)
        ledger.execute_actions(
            "seed",
            "2026-12-30",
            [{"ticker": "360750.KS", "side": "BUY", "quantity": 200, "reason": "seed"}],
            {**ETF_PRICES, "360750.KS": 20_000.0},
        )
        decision_prices = {**ETF_PRICES, "360750.KS": 18_600.0}
        exec_prices = {"360750.KS": 18_400.0}

        _install_live_cycle(
            db,
            monkeypatch,
            decision_prices,
            exec_prices,
            decision_fn=lambda ev: {"market_diagnosis": "관망", "thesis_reviews": [], "watch_list": [], "actions": []},
        )
        res = runner_mod.execute_daily_cycle(run_date=TRADING_DAY, db=db, notify_telegram=False)

        assert [(t["ticker"], t["side"], t["trigger_type"], t["market_price"]) for t in res["executed_trades"]] == [
            ("360750.KS", "SELL", "stop_loss", 18_400.0)
        ]
        assert ledger.get_positions() == {}

    def test_dry_run_skips_execution_price_refresh(self, db, monkeypatch):
        _, refresh_calls = _install_live_cycle(
            db,
            monkeypatch,
            dict(ETF_PRICES),
            {"360750.KS": 20_500.0},
            decision_fn=lambda ev: {
                "market_diagnosis": "드라이런",
                "thesis_reviews": [],
                "watch_list": [],
                "actions": [_action("360750.KS", 0.20, ev[:2], 0.80)],
            },
        )
        res = runner_mod.execute_daily_cycle(run_date=TRADING_DAY, mode="dry_run", db=db, notify_telegram=False)
        assert refresh_calls == []
        assert res["price_refresh"]["skipped"] is True


class TestDefaultScheduleTime:
    def test_next_run_defaults_to_1505_kst(self, monkeypatch):
        monkeypatch.delenv("DAILY_RUN_TIME_KST", raising=False)
        before = _next_run_info(datetime(2027, 1, 4, 14, 50, tzinfo=KST))
        assert before["display"] == "01/04(월) 15:05 KST"
        assert before["is_today"] is True

        after = _next_run_info(datetime(2027, 1, 4, 15, 6, tzinfo=KST))
        assert after["display"] == "01/05(화) 15:05 KST"
        assert after["is_today"] is False
