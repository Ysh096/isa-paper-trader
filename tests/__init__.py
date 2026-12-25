"""Shared helpers for the ai-paper-trader test-suite.

Every helper here is side-effect free on import. The isolation helpers
(`isolate_environment`) must be called from an autouse fixture in each test
module so that:

* no test ever opens ``data/trader.db`` (``TRADER_DB_PATH`` points at tmp_path),
* no test writes into the repo's ``data/``, ``reports/`` or ``logs/`` directories,
* no test can reach a live LLM (agy / Gemini REST / claude CLI), Telegram,
  Yahoo Finance or Google News — such calls raise ``LiveCallBlocked`` and are
  recorded so the fixture can fail the test even if the caller swallowed it.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any
import copy

import pytest

from src.config import load_yaml
from src.engine.regime import RegimeAssessment

START_DATE_ISO = "2026-12-28"

# ── Real configuration snapshots ─────────────────────────────────────────────


def real_universe() -> dict[str, Any]:
    return copy.deepcopy(load_yaml("universe.yaml"))


def real_risk_locks() -> dict[str, Any]:
    return copy.deepcopy(load_yaml("risk_locks.yaml"))


# ── Regime fixtures ─────────────────────────────────────────────────────────

# Expected month-1 (glide multiplier 1.0) limits straight from config/risk_locks.yaml
REGIME_PRESETS: dict[str, dict[str, Any]] = {
    "RISK_ON": dict(max_leveraged_weight=0.35, max_equity_weight=0.95, min_defensive_weight=0.05, allow_inverse=False),
    "ROTATION": dict(max_leveraged_weight=0.15, max_equity_weight=0.78, min_defensive_weight=0.22, allow_inverse=False),
    "COMMODITY": dict(max_leveraged_weight=0.15, max_equity_weight=0.75, min_defensive_weight=0.25, allow_inverse=False),
    "RISK_OFF": dict(max_leveraged_weight=0.0, max_equity_weight=0.35, min_defensive_weight=0.65, allow_inverse=True),
}


def make_regime(regime: str = "RISK_ON", **overrides: Any) -> RegimeAssessment:
    """Build a RegimeAssessment directly (no config / classifier involved)."""
    params: dict[str, Any] = dict(
        run_date=START_DATE_ISO,
        regime=regime,
        glide_month=1,
        glide_label="공격·수익 추구기 (1-12개월차)",
        vix=15.0,
        spx_above_ma20=True,
        spx_above_ma60=True,
        ndx_above_ma60=True,
        commodity_momentum=0.0,
        rationale=f"test-regime {regime}",
        **REGIME_PRESETS[regime],
    )
    params.update(overrides)
    return RegimeAssessment(**params)


def macro_snap(
    close: float | None,
    ma20: float | None = None,
    ma60: float | None = None,
    d1: float | None = 0.0,
    d5: float | None = 0.0,
    d20: float | None = 0.0,
    symbol: str = "SYM",
    name: str = "macro",
) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "name": name,
        "kind": "macro",
        "close_price": close,
        "change_1d_pct": d1,
        "change_5d_pct": d5,
        "change_20d_pct": d20,
        "change_60d_pct": 0.0,
        "ma20": ma20,
        "ma60": ma60,
        "rsi14": 55.0,
        "volume_ratio_20d": 1.0,
        "rs_vs_spx_20d": None,
        "data_date": "2026-12-24",
        "macro_key": name,
    }


def risk_on_macros() -> dict[str, dict[str, Any]]:
    """S&P500 / NASDAQ100 above MA20 & MA60, calm VIX, flat commodities → RISK_ON."""
    return {
        "SP500": macro_snap(6000.0, ma20=5900.0, ma60=5800.0, d1=0.4, d5=1.2, d20=3.0, symbol="^GSPC", name="SP500"),
        "NASDAQ100": macro_snap(21000.0, ma20=20500.0, ma60=20000.0, d1=0.6, d5=1.8, d20=4.0, symbol="^NDX", name="NASDAQ100"),
        "VIX": macro_snap(14.0, d1=-1.0, d5=-2.0, d20=-5.0, symbol="^VIX", name="VIX"),
        "US10Y": macro_snap(4.1, d1=0.0, d5=0.2, d20=0.5, symbol="^TNX", name="US10Y"),
        "WTI": macro_snap(70.0, d1=0.1, d5=0.5, d20=1.0, symbol="CL=F", name="WTI"),
        "COPPER": macro_snap(4.5, d1=0.1, d5=0.4, d20=1.0, symbol="HG=F", name="COPPER"),
        "GOLD": macro_snap(2600.0, d1=0.1, d5=0.3, d20=1.0, symbol="GC=F", name="GOLD"),
    }


# ── Isolation / live-call guards ────────────────────────────────────────────


class LiveCallBlocked(RuntimeError):
    """Raised when code under test tries to reach a live external service."""


def isolate_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Hard-block all live I/O and redirect every on-disk artefact into tmp_path.

    Returns a list that records every blocked live-call attempt (callers assert
    it is empty at teardown, so swallowed exceptions cannot hide a live call).
    """
    import subprocess

    import requests
    import yfinance

    import src.ai.pipeline as pipeline_mod
    import src.collectors.orchestrator as orchestrator_mod
    import src.reporting.markdown_report as md_mod
    import src.reporting.notifier as notifier_mod

    attempts: list[str] = []

    def _guard(name: str):
        def _blocked(*args: Any, **kwargs: Any) -> Any:
            attempts.append(name)
            raise LiveCallBlocked(f"{name} is blocked inside the test-suite")

        return _blocked

    monkeypatch.setattr(requests, "get", _guard("requests.get"))
    monkeypatch.setattr(requests, "post", _guard("requests.post"))
    monkeypatch.setattr(subprocess, "run", _guard("subprocess.run (agy/claude CLI)"))
    monkeypatch.setattr(yfinance, "download", _guard("yfinance.download"))
    monkeypatch.setattr(yfinance, "Ticker", _guard("yfinance.Ticker"))

    # Secrets loaded from .env by src.config must never be usable from tests.
    for key in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "GEMINI_API_KEY", "X_BEARER_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("TELEGRAM_ENABLED", "false")
    monkeypatch.setenv("ALLOW_CLAUDE_FALLBACK", "false")
    monkeypatch.setenv("TRADER_DB_PATH", str(tmp_path / "guard_default_trader.db"))

    # Filesystem side effects → tmp_path
    data_dir = tmp_path / "data"
    reports_dir = tmp_path / "reports"
    for d in (data_dir / "raw_cache", reports_dir / "daily", reports_dir / "weekly"):
        d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(md_mod, "REPORTS_DIR", reports_dir)
    monkeypatch.setattr(md_mod, "ensure_dirs", lambda: None)
    monkeypatch.setattr(orchestrator_mod, "DATA_DIR", data_dir)
    monkeypatch.setattr(orchestrator_mod, "ensure_dirs", lambda: None)
    monkeypatch.setattr(pipeline_mod, "get_lessons_path", lambda: data_dir / "lessons.json")
    # failed Telegram sends are archived to LOGS_DIR/unsent → keep them inside tmp_path
    monkeypatch.setattr(notifier_mod, "LOGS_DIR", tmp_path / "logs")
    return attempts
