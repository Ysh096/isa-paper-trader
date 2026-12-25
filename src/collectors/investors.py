from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
import os
import re

import feedparser
import requests

from ..config import get_investors_config
from .fundamentals import fetch_google_news_rss

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def _fetch_direct_rss(url: str, max_items: int = 2) -> list[dict[str, Any]]:
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=10)
        if resp.status_code != 200:
            return []
        feed = feedparser.parse(resp.content)
    except Exception:
        return []
    out: list[dict[str, Any]] = []
    for entry in feed.entries[:max_items]:
        title = re.sub(r"<[^>]+>", " ", entry.get("title", "")).strip()
        link = entry.get("link", "")
        summary = re.sub(r"<[^>]+>", " ", entry.get("summary", "")).strip()[:320]
        raw_dt = entry.get("published") or entry.get("updated") or ""
        try:
            pub = parsedate_to_datetime(raw_dt).astimezone(timezone.utc).isoformat(timespec="seconds")
        except Exception:
            pub = datetime.now(timezone.utc).date().isoformat()
        if title and link:
            out.append(
                {
                    "title": title,
                    "summary": summary,
                    "source_name": "DirectRSS",
                    "source_url": link,
                    "published_at": pub,
                }
            )
    return out


def _fetch_x_recent_tweets(handle: str, max_items: int = 3) -> list[dict[str, Any]]:
    """선택적 X API v2 어댑터 (환경변수 X_BEARER_TOKEN 있을 때만 동작)."""
    token = os.getenv("X_BEARER_TOKEN", "").strip()
    if not token or not handle:
        return []
    headers = {"Authorization": f"Bearer {token}"}
    try:
        u = requests.get(f"https://api.twitter.com/2/users/by/username/{handle}", headers=headers, timeout=8)
        if u.status_code != 200:
            return []
        uid = u.json().get("data", {}).get("id")
        if not uid:
            return []
        tw = requests.get(
            f"https://api.twitter.com/2/users/{uid}/tweets",
            headers=headers,
            params={"max_results": max(5, max_items), "tweet.fields": "created_at", "exclude": "retweets,replies"},
            timeout=8,
        )
        if tw.status_code != 200:
            return []
        out: list[dict[str, Any]] = []
        for t in tw.json().get("data", [])[:max_items]:
            tid = t["id"]
            text = t["text"].replace("\n", " ").strip()
            out.append(
                {
                    "title": f"@{handle}: {text[:140]}",
                    "summary": text[:360],
                    "source_name": f"X(@{handle})",
                    "source_url": f"https://x.com/{handle}/status/{tid}",
                    "published_at": t.get("created_at") or datetime.now(timezone.utc).isoformat(timespec="seconds"),
                }
            )
        return out
    except Exception:
        return []


def collect_investor_signals(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    유명 투자자·매크로 전략가·빅테크 리더의 최근 발언/트윗/13F/메모 수집.
    무료 공개 피드(RSS + Google News)를 기본으로, X_BEARER_TOKEN 설정 시 X 직결 자동 병합.
    """
    cfg = cfg or get_investors_config()
    raw_items: list[dict[str, Any]] = []
    errors: list[str] = []

    for inv in cfg.get("investors", []):
        inv_items: list[dict[str, Any]] = []
        seen: set[str] = set()

        # 1) 선택적 X API v2
        if inv.get("x_handle"):
            for it in _fetch_x_recent_tweets(inv["x_handle"], max_items=2):
                k = it["title"].lower()[:60]
                if k not in seen:
                    seen.add(k)
                    inv_items.append(it)

        # 2) 공식 RSS (예: Howard Marks Oaktree Memos)
        for rss_url in inv.get("rss_urls", []):
            for it in _fetch_direct_rss(rss_url, max_items=2):
                k = it["title"].lower()[:60]
                if k not in seen:
                    seen.add(k)
                    inv_items.append(it)

        # 3) Google News RSS (최근 7일 트윗/인터뷰/13F 보도)
        for q in inv.get("queries", []):
            for it in fetch_google_news_rss(q, lang="en", max_items=2):
                k = it["title"].lower()[:60]
                if k not in seen:
                    seen.add(k)
                    inv_items.append(it)

        if not inv_items:
            errors.append(f"investor_empty:{inv['id']}")

        for it in inv_items[:3]:
            raw_items.append(
                {
                    "investor_id": inv["id"],
                    "investor_name": inv["name"],
                    "role": inv["role"],
                    "weight": float(inv.get("weight", 0.8)),
                    "focus": inv.get("focus", []),
                    **it,
                }
            )

    return {"items": raw_items, "errors": errors}
