from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any
import json

from ..config import DATA_DIR, ensure_dirs
from ..db import Database, utc_now
from .fundamentals import collect_sector_fundamentals
from .investors import collect_investor_signals
from .leader_radar import collect_leader_radar
from .market_prices import collect_market_prices


def collect_all_market_context(
    run_date: date,
    db: Database,
    as_of: date | None = None,
    skip_web_news: bool = False,
) -> dict[str, Any]:
    """
    전 수집기 실행 → DB 영속화 → AI 파이프라인에 넘길 구조화된 컨텍스트 반환.
    부분 실패가 발생해도 치명적이지 않으면 계속 진행하고 errors에 기록한다.
    """
    ensure_dirs()
    run_iso = run_date.isoformat()
    now = utc_now()

    market = collect_market_prices(as_of=as_of)

    if skip_web_news:
        fundamentals = {"hard_facts": collect_sector_fundamentals(market["macros"], {"sectors": {}})["hard_facts"], "raw_news": {}, "errors": []}
        investors = {"items": [], "errors": []}
        radar = collect_leader_radar(market["etfs"], {"leader_radar_queries": []})
    else:
        with ThreadPoolExecutor(max_workers=3) as ex:
            f_fund = ex.submit(collect_sector_fundamentals, market["macros"])
            f_inv = ex.submit(collect_investor_signals)
            f_rad = ex.submit(collect_leader_radar, market["etfs"])
            fundamentals = f_fund.result()
            investors = f_inv.result()
            radar = f_rad.result()

    # 1) market_snapshots 저장
    snap_rows: list[tuple[Any, ...]] = []
    for s in list(market["etfs"].values()) + list(market["macros"].values()):
        snap_rows.append(
            (
                run_iso,
                s["symbol"],
                s["name"],
                s["kind"],
                s["close_price"],
                s["change_1d_pct"],
                s["change_5d_pct"],
                s["change_20d_pct"],
                s["change_60d_pct"],
                s["ma20"],
                s["ma60"],
                s["rsi14"],
                s["volume_ratio_20d"],
                s["rs_vs_spx_20d"],
                s["data_date"],
                json.dumps(s, ensure_ascii=False),
            )
        )
    db.executemany(
        """
        INSERT OR REPLACE INTO market_snapshots (
            run_date, symbol, name, kind, close_price,
            change_1d_pct, change_5d_pct, change_20d_pct, change_60d_pct,
            ma20, ma60, rsi14, volume_ratio_20d, rs_vs_spx_20d, data_date, raw_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        snap_rows,
    )

    # 2) 실측 하드 팩트 저장 (run_date 중복 방지를 위해 당일 기존 레코드 교체)
    db.execute("DELETE FROM fundamental_facts WHERE run_date = ?", (run_iso,))
    hard_fact_rows = [
        (
            run_iso,
            f["sector"],
            f["headline"],
            f["metric_name"],
            f["metric_value"],
            f["direction"],
            f["causal_impact"],
            f["source_name"],
            f["source_url"],
            f["published_at"],
            f.get("fact_tier", "hard_data"),
            1,
            now,
        )
        for f in fundamentals["hard_facts"]
    ]
    db.executemany(
        """
        INSERT INTO fundamental_facts (
            run_date, sector, headline, metric_name, metric_value, direction,
            causal_impact, source_name, source_url, published_at, fact_tier, verified, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        hard_fact_rows,
    )

    # 3) leader_radar 저장
    db.execute("DELETE FROM leader_radar WHERE run_date = ?", (run_iso,))
    radar_rows = [
        (
            run_iso,
            r["rank"],
            r["ticker"],
            r["name"],
            r["theme"],
            r["change_5d_pct"],
            r["change_20d_pct"],
            r["rs_score"],
            r["volume_ratio"],
            r["catalyst_summary"],
            now,
        )
        for r in radar["leaders"]
    ]
    db.executemany(
        """
        INSERT INTO leader_radar (
            run_date, rank, ticker, name, theme, change_5d_pct, change_20d_pct,
            rs_score, volume_ratio, catalyst_summary, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        radar_rows,
    )

    # raw cache 저장 (디버깅·감사 추적용)
    cache_path = DATA_DIR / "raw_cache" / f"{run_iso}.json"
    payload = {
        "run_date": run_iso,
        "as_of": as_of.isoformat() if as_of else None,
        "market": market,
        "fundamentals": fundamentals,
        "investors": investors,
        "radar": radar,
        "errors": market["errors"] + fundamentals["errors"] + investors["errors"],
    }
    cache_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return payload
