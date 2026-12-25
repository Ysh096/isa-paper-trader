from __future__ import annotations

from pathlib import Path
from typing import Any
import os
import yaml
from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_DIR = ROOT_DIR / "config"
DATA_DIR = ROOT_DIR / "data"
REPORTS_DIR = ROOT_DIR / "reports"
LOGS_DIR = ROOT_DIR / "logs"
SCHEMAS_DIR = Path(__file__).resolve().parent / "ai" / "schemas"

load_dotenv(ROOT_DIR / ".env")


def ensure_dirs() -> None:
    for d in (
        DATA_DIR,
        DATA_DIR / "raw_cache",
        REPORTS_DIR / "daily",
        REPORTS_DIR / "weekly",
        LOGS_DIR,
    ):
        d.mkdir(parents=True, exist_ok=True)


def load_yaml(name: str) -> dict[str, Any]:
    path = CONFIG_DIR / name
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def get_universe() -> dict[str, Any]:
    return load_yaml("universe.yaml")


def get_risk_locks() -> dict[str, Any]:
    return load_yaml("risk_locks.yaml")


def get_fundamentals_config() -> dict[str, Any]:
    return load_yaml("fundamentals.yaml")


def get_investors_config() -> dict[str, Any]:
    return load_yaml("investors.yaml")


def get_db_path() -> Path:
    ensure_dirs()
    custom = os.getenv("TRADER_DB_PATH")
    return Path(custom) if custom else DATA_DIR / "trader.db"


def get_lessons_path() -> Path:
    ensure_dirs()
    return DATA_DIR / "lessons.json"
