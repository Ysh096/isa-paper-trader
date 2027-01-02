from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
import json
import sqlite3

from .config import get_db_path

SCHEMA_SQL = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS account_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    initial_capital REAL NOT NULL,
    cash REAL NOT NULL,
    peak_nav REAL NOT NULL,
    lockdown_until TEXT,
    emergency_cut_active INTEGER NOT NULL DEFAULT 0,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    benchmark_units_json TEXT NOT NULL,
    realized_pnl_total REAL NOT NULL DEFAULT 0.0,
    total_commission REAL NOT NULL DEFAULT 0.0,
    distributions_total REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS positions (
    ticker TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    quantity INTEGER NOT NULL,
    avg_price REAL NOT NULL,
    peak_price REAL NOT NULL,
    opened_date TEXT NOT NULL,
    last_updated TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    run_date TEXT NOT NULL,
    mode TEXT NOT NULL,               -- daily | replay | dry_run | weekly_audit
    is_trading_day INTEGER NOT NULL,
    holiday_reason TEXT,
    regime TEXT,
    llm_provider TEXT,
    status TEXT NOT NULL,             -- running | completed | partial | failed
    summary TEXT,
    error_text TEXT,
    created_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE TABLE IF NOT EXISTS market_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date TEXT NOT NULL,
    symbol TEXT NOT NULL,
    name TEXT,
    kind TEXT NOT NULL,               -- etf | macro
    close_price REAL,
    change_1d_pct REAL,
    change_5d_pct REAL,
    change_20d_pct REAL,
    change_60d_pct REAL,
    ma20 REAL,
    ma60 REAL,
    rsi14 REAL,
    volume_ratio_20d REAL,
    rs_vs_spx_20d REAL,
    data_date TEXT,
    raw_json TEXT,
    UNIQUE(run_date, symbol)
);

CREATE TABLE IF NOT EXISTS fundamental_facts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date TEXT NOT NULL,
    sector TEXT NOT NULL,
    headline TEXT NOT NULL,
    metric_name TEXT,
    metric_value TEXT,
    direction TEXT,                   -- bullish | bearish | neutral
    causal_impact TEXT,
    source_name TEXT,
    source_url TEXT,
    published_at TEXT,
    fact_tier TEXT NOT NULL DEFAULT 'hard_data', -- hard_data | enacted_policy | political_rhetoric
    verified INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS investor_signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date TEXT NOT NULL,
    investor_id TEXT NOT NULL,
    investor_name TEXT NOT NULL,
    stance TEXT,                      -- bullish | bearish | cautious | neutral
    summary TEXT NOT NULL,
    sectors_json TEXT,
    source_title TEXT,
    source_url TEXT,
    published_at TEXT,
    weight REAL NOT NULL DEFAULT 0.8,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS leader_radar (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_date TEXT NOT NULL,
    rank INTEGER NOT NULL,
    ticker TEXT NOT NULL,
    name TEXT NOT NULL,
    theme TEXT,
    change_5d_pct REAL,
    change_20d_pct REAL,
    rs_score REAL,
    volume_ratio REAL,
    catalyst_summary TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS regime_history (
    run_date TEXT PRIMARY KEY,
    regime TEXT NOT NULL,
    glide_month INTEGER NOT NULL,
    glide_label TEXT NOT NULL,
    vix REAL,
    spx_above_ma20 INTEGER,
    spx_above_ma60 INTEGER,
    ndx_above_ma60 INTEGER,
    commodity_momentum REAL,
    max_leveraged_weight REAL NOT NULL,
    max_equity_weight REAL NOT NULL,
    allow_inverse INTEGER NOT NULL,
    rationale TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS theses (
    thesis_id TEXT PRIMARY KEY,
    ticker TEXT NOT NULL,
    name TEXT NOT NULL,
    status TEXT NOT NULL,             -- active | invalidated | closed
    entry_date TEXT NOT NULL,
    entry_price REAL NOT NULL,
    thesis_summary TEXT NOT NULL,
    invalidation_condition TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    confidence REAL NOT NULL,
    closed_date TEXT,
    exit_price REAL,
    realized_return_pct REAL,
    audit_note TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    run_date TEXT NOT NULL,
    regime TEXT NOT NULL,
    market_diagnosis TEXT NOT NULL,
    raw_decision_json TEXT NOT NULL,
    approved_actions_json TEXT NOT NULL,
    rejected_actions_json TEXT NOT NULL,
    llm_provider TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    trade_date TEXT NOT NULL,
    ticker TEXT NOT NULL,
    name TEXT NOT NULL,
    side TEXT NOT NULL,               -- BUY | SELL
    quantity INTEGER NOT NULL,
    market_price REAL NOT NULL,
    exec_price REAL NOT NULL,
    gross_amount REAL NOT NULL,
    commission REAL NOT NULL,
    net_amount REAL NOT NULL,
    realized_pnl REAL NOT NULL DEFAULT 0.0,
    reason TEXT NOT NULL,
    trigger_type TEXT NOT NULL,       -- ai_signal | stop_loss | trailing_stop | circuit_breaker | regime_cap
    thesis_id TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS distributions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticker TEXT NOT NULL,
    name TEXT NOT NULL,
    ex_date TEXT NOT NULL,            -- 분배락일
    amount_per_unit REAL NOT NULL,
    close_price REAL NOT NULL,        -- 분배락일 종가 (벤치마크 재투자 단가)
    quantity INTEGER NOT NULL,        -- 분배락 전일까지 보유한 수량
    gross_amount REAL NOT NULL,
    benchmark_units_added REAL NOT NULL DEFAULT 0.0,
    created_at TEXT NOT NULL,
    UNIQUE(ticker, ex_date)
);

CREATE TABLE IF NOT EXISTS daily_nav (
    nav_date TEXT PRIMARY KEY,
    cash REAL NOT NULL,
    holdings_value REAL NOT NULL,
    total_nav REAL NOT NULL,
    after_tax_nav REAL NOT NULL,
    estimated_isa_tax REAL NOT NULL,
    daily_return_pct REAL NOT NULL,
    cumulative_return_pct REAL NOT NULL,
    mdd_pct REAL NOT NULL,
    benchmark_nav REAL NOT NULL,
    benchmark_return_pct REAL NOT NULL,
    alpha_pct REAL NOT NULL,
    leveraged_weight REAL NOT NULL,
    defensive_weight REAL NOT NULL,
    kr_sector_weight REAL NOT NULL,
    regime TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS weekly_audits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    week_id TEXT UNIQUE NOT NULL,
    audit_date TEXT NOT NULL,
    trades_reviewed INTEGER NOT NULL,
    win_rate_pct REAL,
    avg_win_pct REAL,
    avg_loss_pct REAL,
    weekly_return_pct REAL,
    benchmark_weekly_return_pct REAL,
    summary TEXT NOT NULL,
    lessons_json TEXT NOT NULL,
    llm_provider TEXT,
    created_at TEXT NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or get_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=15000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # 기존 DB에 emergency_cut_active 컬럼이 없으면 안전 마이그레이션
            cols = {r[1] for r in conn.execute("PRAGMA table_info(account_state)").fetchall()}
            if cols and "emergency_cut_active" not in cols:
                conn.execute("ALTER TABLE account_state ADD COLUMN emergency_cut_active INTEGER NOT NULL DEFAULT 0")
            if cols and "distributions_total" not in cols:
                conn.execute("ALTER TABLE account_state ADD COLUMN distributions_total REAL NOT NULL DEFAULT 0.0")
            ff_cols = {r[1] for r in conn.execute("PRAGMA table_info(fundamental_facts)").fetchall()}
            if ff_cols and "fact_tier" not in ff_cols:
                conn.execute("ALTER TABLE fundamental_facts ADD COLUMN fact_tier TEXT NOT NULL DEFAULT 'hard_data'")

    def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row is not None else None

    def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        with self.connect() as conn:
            conn.execute(sql, params)

    def executemany(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        with self.connect() as conn:
            conn.executemany(sql, rows)

    def reset_all_paper_data(self) -> None:
        """리허설/테스트 후 Day 1 공식 시작 전 원장/이력만 깨끗이 초기화."""
        tables = [
            "account_state",
            "positions",
            "runs",
            "market_snapshots",
            "fundamental_facts",
            "investor_signals",
            "leader_radar",
            "regime_history",
            "theses",
            "decisions",
            "trades",
            "distributions",
            "daily_nav",
            "weekly_audits",
        ]
        with self.connect() as conn:
            for t in tables:
                conn.execute(f"DELETE FROM {t}")

    def upsert_json_setting(self, key: str, value: Any) -> None:
        _ = (key, json.dumps(value, ensure_ascii=False))
