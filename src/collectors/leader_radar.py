from __future__ import annotations

from typing import Any
import re

from ..config import get_fundamentals_config
from .fundamentals import fetch_google_news_rss

EXCLUDED_FROM_LEADERS = {"CASH_PARKING", "KR_INVERSE"}


def collect_leader_radar(
    etf_snapshots: dict[str, dict[str, Any]],
    cfg: dict[str, Any] | None = None,
    top_n: int = 7,
) -> dict[str, Any]:
    """
    시장 주도주·관심 섹터 자동 레이더:
    1) 유니버스 내 ETF의 5D/20D 수익률 + S&P500 대비 상대강도(RS) + 거래량 급증을 합산해 주도 섹터 랭킹 산출
    2) 실시간 '시장 주도주/상승 촉매/ETF 자금 유입' 뉴스를 수집해 왜 주목받는지 맥락 제공
    """
    cfg = cfg or get_fundamentals_config()
    scored: list[dict[str, Any]] = []

    for ticker, snap in etf_snapshots.items():
        if snap.get("category") in EXCLUDED_FROM_LEADERS:
            continue
        c5 = float(snap.get("change_5d_pct") or 0.0)
        c20 = float(snap.get("change_20d_pct") or 0.0)
        rs = float(snap.get("rs_vs_spx_20d") or 0.0)
        vol = float(snap.get("volume_ratio_20d") or 1.0)
        vol_bonus = min(3.0, max(0.0, (vol - 1.2) * 2.0))
        # 2x 레버리지는 변동성 보정 (원본 추세 비교를 위해 수익률 가중치 0.65 보정)
        lev = float(snap.get("leverage") or 1.0)
        adj = 0.65 if lev > 1.0 else 1.0
        rs_score = round((0.45 * c20 + 0.30 * c5 + 0.25 * rs) * adj + vol_bonus, 2)
        scored.append(
            {
                "ticker": ticker,
                "name": snap["name"],
                "theme": snap.get("theme", ""),
                "category": snap.get("category", ""),
                "change_5d_pct": c5,
                "change_20d_pct": c20,
                "rs_vs_spx_20d": rs,
                "volume_ratio": vol,
                "rs_score": rs_score,
            }
        )

    scored.sort(key=lambda x: x["rs_score"], reverse=True)
    top_leaders = scored[:top_n]
    laggards = list(reversed(scored[-4:])) if len(scored) >= 4 else []

    catalyst_news: list[dict[str, Any]] = []
    seen: set[str] = set()
    for q in cfg.get("leader_radar_queries", []):
        lang = "ko" if re.search(r"[가-힣]", q) else "en"
        for it in fetch_google_news_rss(q, lang=lang, max_items=4):
            k = it["title"].lower()[:60]
            if k not in seen:
                seen.add(k)
                catalyst_news.append(it)

    for idx, row in enumerate(top_leaders, start=1):
        row["rank"] = idx
        row["catalyst_summary"] = (
            f"20D {row['change_20d_pct']:+.1f}% · 5D {row['change_5d_pct']:+.1f}% · "
            f"S&P대비 RS {row['rs_vs_spx_20d']:+.1f}%p · 거래량비 {row['volume_ratio']:.2f}x"
        )

    return {
        "leaders": top_leaders,
        "laggards": laggards,
        "catalyst_news": catalyst_news[:10],
    }
