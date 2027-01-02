from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote_plus
import re

import feedparser
import requests

from ..config import get_fundamentals_config

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def _clean_html(text: str) -> str:
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", text).strip()


def _parse_pub_date(entry: Any) -> str:
    raw = entry.get("published") or entry.get("updated") or ""
    if not raw:
        return datetime.now(timezone.utc).date().isoformat()
    try:
        dt = parsedate_to_datetime(raw)
        return dt.astimezone(timezone.utc).isoformat(timespec="seconds")
    except Exception:
        return str(raw)[:32]


def fetch_google_news_rss(query: str, lang: str = "en", max_items: int = 5, window_days: int = 7) -> list[dict[str, Any]]:
    """Google News RSS에서 최근 N일 내 실제 기사 헤드라인 · 출처 · URL 수집 (비어 있으면 14일로 자동 폴백)."""
    def _do_fetch(days: int) -> list[dict[str, Any]]:
        q = f"{query} when:{days}d"
        if lang == "ko":
            hl, gl, ceid = "ko", "KR", "KR:ko"
        else:
            hl, gl, ceid = "en-US", "US", "US:en"
        url = f"https://news.google.com/rss/search?q={quote_plus(q)}&hl={hl}&gl={gl}&ceid={ceid}"
        try:
            resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=10)
            if resp.status_code != 200:
                return []
            feed = feedparser.parse(resp.content)
        except Exception:
            return []

        items: list[dict[str, Any]] = []
        for entry in feed.entries[:max_items]:
            title = _clean_html(entry.get("title", ""))
            link = entry.get("link", "")
            source = ""
            if isinstance(entry.get("source"), dict):
                source = entry["source"].get("title", "")
            if not source and " - " in title:
                parts = title.rsplit(" - ", 1)
                title, source = parts[0].strip(), parts[1].strip()
            summary = _clean_html(entry.get("summary", ""))
            if not title or not link:
                continue
            items.append(
                {
                    "title": title,
                    "summary": summary[:360],
                    "source_name": source or "GoogleNews",
                    "source_url": link,
                    "published_at": _parse_pub_date(entry),
                }
            )
        return items

    res = _do_fetch(window_days)
    if not res and window_days < 14:
        res = _do_fetch(14)
    return res


def fetch_fred_macro_facts() -> list[dict[str, Any]]:
    """
    연준 FRED 공개 CSV(API 키 불필요)에서 공식 거시·신용 지표 직접 수집:
    - T10Y2Y: 미국 장단기 금리차 (10Y - 2Y)
    - BAMLH0A0HYM2: 미국 하이일드 신용스프레드 (시스템 리스크 선행지표)
    - DFF: 미국 실효 연방기금금리
    """
    series = [
        ("T10Y2Y", "미국 장단기 금리차(10Y-2Y, %p)", "장단기 금리차 확대/역전은 경기 사이클 핵심 선행지표"),
        ("BAMLH0A0HYM2", "미국 하이일드 신용스프레드(%p)", "하이일드 스프레드 4.5%p 이상 급등은 신용 경색·하락장 경고"),
        ("DFF", "미국 실효 기준금리(Fed Funds, %)", "연준 통화정책 기준금리 실측치"),
    ]
    out: list[dict[str, Any]] = []
    for sid, label, desc in series:
        url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}"
        try:
            # FRED는 브라우저를 위장한 User-Agent 요청을 응답 없이 타임아웃시키므로 requests 기본 UA를 사용한다.
            resp = requests.get(url, timeout=10)
            if resp.status_code != 200:
                continue
            rows = [r.split(",") for r in resp.text.strip().splitlines()[1:] if "," in r and "." not in r.split(",")[1] or ("," in r and r.split(",")[1] not in ("", "."))]
            valid = [(d, float(v)) for d, v in rows if v not in ("", ".")]
            if len(valid) < 2:
                continue
            last_d, last_v = valid[-1]
            prev_d, prev_v = valid[-6] if len(valid) >= 6 else valid[-2]
            diff = last_v - prev_v
            direction = "neutral"
            if sid == "BAMLH0A0HYM2":
                direction = "bearish" if last_v >= 4.5 or diff >= 0.4 else "bullish" if last_v <= 3.5 else "neutral"
            elif sid == "T10Y2Y":
                direction = "bearish" if last_v < 0 else "bullish"
            out.append(
                {
                    "sector": "macro_us",
                    "headline": f"[FRED 공식] {label}: {last_v:.2f} (최근 5영업일 변화 {diff:+.2f})",
                    "metric_name": label,
                    "metric_value": f"{last_v:.2f} ({last_d} 기준, 5D {diff:+.2f})",
                    "direction": direction,
                    "causal_impact": desc,
                    "source_name": "Federal Reserve (FRED)",
                    "source_url": f"https://fred.stlouisfed.org/series/{sid}",
                    "published_at": last_d,
                    "fact_tier": "hard_data",
                    "verified": 1,
                }
            )
        except Exception:
            continue
    return out


def _is_korean(text: str) -> bool:
    return bool(re.search(r"[가-힣]", text))


def build_hard_market_facts(macro_snapshots: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """
    시장에서 직접 측정된 100% 하드 팩트(수치 기반)를 생성해 LLM 추측 여지를 없앤다.
    """
    mapping = [
        ("macro_us", "SP500", "S&P500 지수"),
        ("macro_us", "NASDAQ100", "나스닥100 지수"),
        ("macro_us", "VIX", "VIX 변동성 지수"),
        ("macro_us", "US10Y", "미국 10년물 국채금리(%)"),
        ("macro_us", "DXY", "달러인덱스(DXY)"),
        ("macro_us", "USDKRW", "원/달러 환율"),
        ("semiconductor", "SOX", "필라델피아 반도체지수(SOX)"),
        ("semiconductor", "MU", "마이크론(MU · 메모리 업황 프록시)"),
        ("semiconductor", "TSM", "TSMC(파운드리/AI 칩 업황 프록시)"),
        ("bigtech_ai", "NVDA", "엔비디아(NVDA · AI GPU 수요 프록시)"),
        ("bigtech_ai", "MSFT", "마이크로소프트(MSFT · 클라우드/AI)"),
        ("bigtech_ai", "META", "메타(META · AI CAPEX)"),
        ("bigtech_ai", "GOOGL", "알파벳(GOOGL · AI/클라우드)"),
        ("commodities", "WTI", "WTI 원유 선물(USD/배럴)"),
        ("commodities", "COPPER", "구리 선물(HG=F)"),
        ("commodities", "GOLD", "금 선물(GC=F)"),
        ("commodities", "NATGAS", "천연가스 선물(NG=F)"),
        ("shipbuilding", "BDRY", "발틱건화물운임지수 ETF(BDRY · 해운/조선 프록시)"),
        ("power_energy", "GRID", "글로벌 전력망·인프라 ETF(GRID)"),
        ("defense_geopolitics", "ITA", "미국 방산·항공우주 ETF(ITA)"),
    ]
    facts: list[dict[str, Any]] = []
    for sector, key, label in mapping:
        snap = macro_snapshots.get(key)
        if not snap or snap.get("close_price") is None:
            continue
        c = snap["close_price"]
        d1 = snap.get("change_1d_pct")
        d5 = snap.get("change_5d_pct")
        d20 = snap.get("change_20d_pct")
        metric_val = f"{c:,.2f} (1D {d1:+.2f}%, 5D {d5:+.2f}%, 20D {d20:+.2f}%)" if all(v is not None for v in (d1, d5, d20)) else f"{c:,.2f}"
        # VIX/US10Y 급등은 주식 관점에서 bearish
        if key in {"VIX", "US10Y", "DXY"}:
            direction = "bearish" if (d5 or 0) > 4.0 else "bullish" if (d5 or 0) < -4.0 else "neutral"
        else:
            direction = "bullish" if (d20 or 0) >= 3.0 else "bearish" if (d20 or 0) <= -3.0 else "neutral"
        sym = snap["symbol"]
        facts.append(
            {
                "sector": sector,
                "headline": f"[실측 시세] {label}: {metric_val}",
                "metric_name": label,
                "metric_value": metric_val,
                "direction": direction,
                "causal_impact": f"{snap.get('data_date')} 종가 기준 실측 지표 (MA20={snap.get('ma20')}, MA60={snap.get('ma60')})",
                "source_name": "Yahoo Finance",
                "source_url": f"https://finance.yahoo.com/quote/{quote_plus(sym)}",
                "published_at": snap.get("data_date") or datetime.now(timezone.utc).date().isoformat(),
                "fact_tier": "hard_data",
                "verified": 1,
            }
        )
    return facts


def collect_sector_fundamentals(
    macro_snapshots: dict[str, dict[str, Any]],
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """전 섹터 근본 업황 뉴스 + 실측 시세 팩트를 수집."""
    cfg = cfg or get_fundamentals_config()
    raw_news: dict[str, list[dict[str, Any]]] = {}
    errors: list[str] = []

    for sector_id, sec in cfg["sectors"].items():
        seen_titles: set[str] = set()
        items: list[dict[str, Any]] = []
        for q in sec.get("rss_queries", []):
            lang = "ko" if _is_korean(q) else "en"
            fetched = fetch_google_news_rss(q, lang=lang, max_items=4)
            if not fetched:
                errors.append(f"rss_empty:{sector_id}:{q[:24]}")
            for it in fetched:
                key = it["title"].lower()[:60]
                if key in seen_titles:
                    continue
                seen_titles.add(key)
                it["sector"] = sector_id
                it["sector_label"] = sec["label"]
                items.append(it)
        raw_news[sector_id] = items[:8]

    hard_facts = build_hard_market_facts(macro_snapshots)
    if cfg.get("sectors"):
        hard_facts.extend(fetch_fred_macro_facts())
    return {
        "hard_facts": hard_facts,
        "raw_news": raw_news,
        "errors": errors,
    }
