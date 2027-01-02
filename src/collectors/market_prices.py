from __future__ import annotations

from datetime import date, timedelta
from typing import Any
import math
import re
import time

import numpy as np
import pandas as pd
import requests
import yfinance as yf

from ..config import get_universe

USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"


def _compute_rsi(series: pd.Series, period: int = 14) -> float | None:
    if len(series) < period + 1:
        return None
    delta = series.diff().dropna()
    gain = delta.clip(lower=0).rolling(period).mean()
    loss = (-delta.clip(upper=0)).rolling(period).mean()
    last_loss = float(loss.iloc[-1])
    last_gain = float(gain.iloc[-1])
    if math.isnan(last_gain) or math.isnan(last_loss):
        return None
    if last_loss == 0:
        return 100.0
    rs = last_gain / last_loss
    return round(100.0 - (100.0 / (1.0 + rs)), 2)


def _pct_change(series: pd.Series, lookback: int) -> float | None:
    if len(series) <= lookback:
        return None
    cur = float(series.iloc[-1])
    prev = float(series.iloc[-1 - lookback])
    if prev == 0 or math.isnan(cur) or math.isnan(prev):
        return None
    return round((cur - prev) / prev * 100.0, 2)


def _parse_number(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    s = str(val).strip().replace(",", "").replace("%", "")
    if not s:
        return None
    try:
        f = float(s)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def _naver_krx_price_fallback(code: str) -> float | None:
    """Yahoo Finance/폴링 API가 일시 실패할 때 네이버 금융 HTML에서 KRX ETF 현재가 폴백."""
    try:
        url = f"https://finance.naver.com/item/main.naver?code={code}"
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=8)
        if resp.status_code != 200:
            return None
        m = re.search(r'<p class="no_today">.*?<span class="blind">([0-9,]+)</span>', resp.text, re.S)
        if m:
            return float(m.group(1).replace(",", ""))
    except Exception:
        return None
    return None


def fetch_naver_realtime_quotes(codes: list[str], timeout: int = 8) -> dict[str, dict[str, Any]]:
    """
    네이버 금융 국내 실시간 폴링 API로 KRX ETF 무지연 현재가·거래량·체결시각을 단일 배치 조회한다.
    장중(09:00-15:30 KST)에도 15-20분 지연 없는 실시간가를 반환하며, 장 마감 후에는 당일 확정 종가를 반환한다.
    """
    uniq_codes = [c.strip() for c in dict.fromkeys(codes) if c and c.strip()]
    if not uniq_codes:
        return {}
    quotes: dict[str, dict[str, Any]] = {}
    url = f"https://polling.finance.naver.com/api/realtime/domestic/stock/{','.join(uniq_codes)}"
    try:
        resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
        if resp.status_code == 200:
            payload = resp.json()
            for item in payload.get("datas") or []:
                if not isinstance(item, dict):
                    continue
                code = str(item.get("itemCode") or item.get("symbolCode") or "").strip()
                price = _parse_number(item.get("closePriceRaw") or item.get("closePrice"))
                if not code or price is None or price <= 0:
                    continue
                traded_at = str(item.get("localTradedAt") or "").strip() or None
                data_date = traded_at[:10] if traded_at and re.match(r"^\d{4}-\d{2}-\d{2}", traded_at) else None
                quotes[code] = {
                    "code": code,
                    "price": round(price, 4),
                    "open": _parse_number(item.get("openPriceRaw") or item.get("openPrice")),
                    "high": _parse_number(item.get("highPriceRaw") or item.get("highPrice")),
                    "low": _parse_number(item.get("lowPriceRaw") or item.get("lowPrice")),
                    "volume": _parse_number(
                        item.get("accumulatedTradingVolumeRaw") or item.get("accumulatedTradingVolume")
                    ),
                    "change_1d_pct": _parse_number(item.get("fluctuationsRatioRaw") or item.get("fluctuationsRatio")),
                    "market_status": str(item.get("marketStatus") or "").strip().upper() or "UNKNOWN",
                    "traded_at": traded_at,
                    "data_date": data_date,
                }
    except Exception:
        pass
    return quotes


def _merge_realtime_quote(df: pd.DataFrame | None, quote: dict[str, Any] | None) -> pd.DataFrame:
    """
    yfinance 과거 일봉 DataFrame에 네이버 무지연 실시간 시세를 병합한다.
    - quote 날짜가 마지막 일봉보다 최신이면 당일 행을 추가
    - quote 날짜가 마지막 일봉과 같으면 지연된 yfinance 장중가를 무지연 네이버가로 덮어씀
    - quote 날짜가 과거이면 기존 일봉을 유지
    """
    if not quote or not quote.get("price") or float(quote["price"]) <= 0:
        return df.copy() if df is not None else pd.DataFrame()

    price = float(quote["price"])
    q_date_str = quote.get("data_date")

    if df is None or df.empty or "Close" not in df.columns:
        idx_dt = pd.Timestamp(q_date_str) if q_date_str else pd.Timestamp.today().normalize()
        row: dict[str, Any] = {"Close": price}
        if quote.get("volume") is not None:
            row["Volume"] = float(quote["volume"])
        for col, qk in (("Open", "open"), ("High", "high"), ("Low", "low")):
            if quote.get(qk) is not None and float(quote[qk]) > 0:
                row[col] = float(quote[qk])
        return pd.DataFrame([row], index=pd.DatetimeIndex([idx_dt]))

    out = df.copy()
    if not q_date_str:
        return out
    try:
        q_date = date.fromisoformat(q_date_str)
    except ValueError:
        return out

    last_ts = out.index[-1]
    last_date = last_ts.date()
    if q_date < last_date:
        return out

    if q_date == last_date:
        out.loc[last_ts, "Close"] = price
        if quote.get("volume") is not None and float(quote["volume"]) > 0 and "Volume" in out.columns:
            out.loc[last_ts, "Volume"] = float(quote["volume"])
        for col, qk in (("Open", "open"), ("High", "high"), ("Low", "low")):
            if quote.get(qk) is not None and float(quote[qk]) > 0 and col in out.columns:
                out.loc[last_ts, col] = float(quote[qk])
        return out

    # q_date > last_date: 당일 실시간 행 추가
    row_data: dict[str, Any] = {col: np.nan for col in out.columns}
    row_data["Close"] = price
    if "Volume" in out.columns and quote.get("volume") is not None:
        row_data["Volume"] = float(quote["volume"])
    if "Dividends" in out.columns:
        row_data["Dividends"] = 0.0
    for col, qk in (("Open", "open"), ("High", "high"), ("Low", "low")):
        if col in out.columns and quote.get(qk) is not None and float(quote[qk]) > 0:
            row_data[col] = float(quote[qk])

    tz = getattr(out.index, "tz", None)
    new_ts = pd.Timestamp(q_date, tz=tz) if tz is not None else pd.Timestamp(q_date)
    new_df = pd.DataFrame([row_data], index=pd.DatetimeIndex([new_ts]))
    return pd.concat([out, new_df])


def refresh_live_execution_prices(
    base_prices: dict[str, float],
    universe: dict[str, Any] | None = None,
) -> tuple[dict[str, float], dict[str, Any]]:
    """
    AI 판단 완료 직후 실제 가상 체결 직전에 네이버 실시간 KRX ETF 시세를 재조회한다.
    판단 시점(15:05)과 체결 시점(15:08-15:10)을 분리해 미래참조 편향을 제거하고,
    부분 실패 시에는 base_prices를 안전 유지한다.
    """
    universe = universe or get_universe()
    etf_defs = universe["etfs"]
    codes = [e["code"] for e in etf_defs]
    quotes = fetch_naver_realtime_quotes(codes)

    refreshed = dict(base_prices)
    updated = 0
    max_drift_pct = 0.0
    traded_at: str | None = None
    market_status = "UNKNOWN"

    for e in etf_defs:
        q = quotes.get(e["code"])
        if not q or not q.get("price") or float(q["price"]) <= 0:
            continue
        new_p = float(q["price"])
        old_p = base_prices.get(e["ticker"])
        if old_p is not None and old_p > 0:
            drift = abs((new_p - old_p) / old_p) * 100.0
            if drift > max_drift_pct:
                max_drift_pct = drift
        refreshed[e["ticker"]] = new_p
        updated += 1
        if q.get("traded_at") and (traded_at is None or str(q["traded_at"]) > traded_at):
            traded_at = str(q["traded_at"])
        if q.get("market_status") and q["market_status"] != "UNKNOWN":
            market_status = str(q["market_status"])

    meta = {
        "refreshed_count": updated,
        "total_etfs": len(etf_defs),
        "max_drift_pct": round(max_drift_pct, 3),
        "market_status": market_status,
        "traded_at": traded_at,
        "skipped": False,
    }
    return refreshed, meta


def _extract_ohlcv_for_symbol(raw: pd.DataFrame, symbol: str, multi: bool) -> pd.DataFrame:
    if raw is None or raw.empty:
        return pd.DataFrame()
    if multi:
        if symbol not in raw.columns.get_level_values(0):
            return pd.DataFrame()
        df = raw[symbol].copy()
    else:
        df = raw.copy()
    if "Close" not in df.columns:
        return pd.DataFrame()
    df = df.dropna(subset=["Close"])
    return df


def _summarize_series(df: pd.DataFrame, symbol: str, name: str, kind: str) -> dict[str, Any] | None:
    if df.empty or "Close" not in df.columns:
        return None
    close = df["Close"].astype(float).dropna()
    if close.empty:
        return None
    last_price = round(float(close.iloc[-1]), 4)
    data_date = str(close.index[-1].date())
    ma20 = round(float(close.rolling(20).mean().iloc[-1]), 4) if len(close) >= 20 else None
    ma60 = round(float(close.rolling(60).mean().iloc[-1]), 4) if len(close) >= 60 else None
    vol_ratio = None
    if "Volume" in df.columns:
        vol = df["Volume"].astype(float).dropna()
        if len(vol) >= 21:
            avg20 = float(vol.iloc[-21:-1].mean())
            if avg20 > 0:
                vol_ratio = round(float(vol.iloc[-1]) / avg20, 2)

    return {
        "symbol": symbol,
        "name": name,
        "kind": kind,
        "close_price": last_price,
        "change_1d_pct": _pct_change(close, 1),
        "change_5d_pct": _pct_change(close, 5),
        "change_20d_pct": _pct_change(close, 20),
        "change_60d_pct": _pct_change(close, 60),
        "ma20": ma20,
        "ma60": ma60,
        "rsi14": _compute_rsi(close, 14),
        "volume_ratio_20d": vol_ratio,
        "rs_vs_spx_20d": None,
        "data_date": data_date,
    }


def _extract_distributions(df: pd.DataFrame, ticker: str, name: str) -> tuple[list[dict[str, Any]], list[str]]:
    """일봉의 Dividends 열에서 분배락일·주당 분배금 추출 (종가의 30% 이상은 데이터 오류로 보고 제외)."""
    out: list[dict[str, Any]] = []
    errors: list[str] = []
    if "Dividends" not in df.columns:
        return out, errors
    for idx, row in df[df["Dividends"].fillna(0.0) > 0].iterrows():
        amount, close = float(row["Dividends"]), float(row["Close"])
        ex_date = str(idx.date())
        if close <= 0 or amount >= close * 0.3:
            errors.append(f"distribution_suspect:{ticker}:{ex_date}:{amount}")
            continue
        out.append({"ticker": ticker, "name": name, "ex_date": ex_date, "amount_per_unit": amount, "close_price": close})
    return out, errors


def collect_market_prices(
    as_of: date | None = None,
    universe: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    전 유니버스 ETF + 글로벌 매크로/업황 프록시 시세 및 기술 지표 수집.
    as_of가 지정되면 해당 날짜 이하(<= as_of) 데이터만 사용해 미래 데이터 누수를 방지한다.
    """
    universe = universe or get_universe()
    etf_defs = universe["etfs"]
    macro_defs: dict[str, str] = universe["macro_symbols"]

    etf_tickers = [e["ticker"] for e in etf_defs]
    macro_tickers = list(macro_defs.values())
    all_tickers = list(dict.fromkeys(etf_tickers + macro_tickers))

    end_dt = (as_of + timedelta(days=1)) if as_of else (date.today() + timedelta(days=2))
    start_dt = (as_of or date.today()) - timedelta(days=160)

    # SQLite tz-cache lock 방지를 위해 threads=False + 청크 다운로드
    frames: dict[str, pd.DataFrame] = {}
    chunk_size = 15
    for i in range(0, len(all_tickers), chunk_size):
        chunk = all_tickers[i : i + chunk_size]
        try:
            raw = yf.download(
                chunk,
                start=start_dt.isoformat(),
                end=end_dt.isoformat(),
                group_by="ticker",
                progress=False,
                auto_adjust=False,
                actions=True,
                threads=False,
            )
            multi = isinstance(raw.columns, pd.MultiIndex)
            for sym in chunk:
                sub = _extract_ohlcv_for_symbol(raw, sym, multi)
                if not sub.empty:
                    if as_of is not None:
                        sub = sub[sub.index.date <= as_of]
                    if not sub.empty:
                        frames[sym] = sub
        except Exception:
            pass

    # 누락된 심볼은 개별 재시도
    missing = [s for s in all_tickers if s not in frames]
    for sym in missing:
        for _ in range(2):
            try:
                hist = yf.Ticker(sym).history(
                    start=start_dt.isoformat(),
                    end=end_dt.isoformat(),
                    auto_adjust=False,
                )
                if hist is not None and not hist.empty:
                    if as_of is not None:
                        hist = hist[hist.index.date <= as_of]
                    if not hist.empty:
                        frames[sym] = hist
                        break
            except Exception:
                time.sleep(0.4)

    etf_snapshots: dict[str, dict[str, Any]] = {}
    macro_snapshots: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    # 매크로 스냅샷 (논리 키 예: SP500, VIX, WTI 로 매핑)
    for key, sym in macro_defs.items():
        df = frames.get(sym)
        snap = _summarize_series(df, sym, key, "macro") if df is not None else None
        if snap:
            snap["macro_key"] = key
            macro_snapshots[key] = snap
        else:
            errors.append(f"macro_missing:{key}({sym})")

    spx_20d = macro_snapshots.get("SP500", {}).get("change_20d_pct")

    # 실시간 모드(as_of=None)에서는 네이버 무지연 실시간 KRX ETF 시세를 우선 배치 조회해
    # 장중(예: 15:05 KST) yfinance 지연/누락 없이 정확한 당일 가격·지표를 산출한다.
    is_live = as_of is None
    rt_quotes = fetch_naver_realtime_quotes([e["code"] for e in etf_defs]) if is_live else {}

    # ETF 스냅샷 & 분배금
    distributions: list[dict[str, Any]] = []
    for e in etf_defs:
        ticker = e["ticker"]
        raw_df = frames.get(ticker)
        if raw_df is not None:
            dists, dist_errs = _extract_distributions(raw_df, ticker, e["name"])
            distributions.extend(dists)
            errors.extend(dist_errs)

        rt_q = rt_quotes.get(e["code"])
        merged_df = _merge_realtime_quote(raw_df, rt_q) if (is_live and rt_q) else raw_df
        snap = _summarize_series(merged_df, ticker, e["name"], "etf") if merged_df is not None else None
        if snap is not None and rt_q:
            if snap.get("change_1d_pct") is None and rt_q.get("change_1d_pct") is not None:
                snap["change_1d_pct"] = rt_q["change_1d_pct"]
            snap["price_source"] = "naver_realtime"
            snap["market_status"] = rt_q.get("market_status")
            snap["traded_at"] = rt_q.get("traded_at")

        if snap is None and is_live:
            fb_price = _naver_krx_price_fallback(e["code"])
            if fb_price is not None:
                snap = {
                    "symbol": ticker,
                    "name": e["name"],
                    "kind": "etf",
                    "close_price": fb_price,
                    "change_1d_pct": None,
                    "change_5d_pct": None,
                    "change_20d_pct": None,
                    "change_60d_pct": None,
                    "ma20": None,
                    "ma60": None,
                    "rsi14": None,
                    "volume_ratio_20d": None,
                    "rs_vs_spx_20d": None,
                    "data_date": date.today().isoformat(),
                    "price_source": "naver_html_fallback",
                }
        if snap:
            if spx_20d is not None and snap.get("change_20d_pct") is not None:
                snap["rs_vs_spx_20d"] = round(float(snap["change_20d_pct"]) - float(spx_20d), 2)
            snap["category"] = e["category"]
            snap["theme"] = e["theme"]
            snap["region"] = e["region"]
            snap["leverage"] = e["leverage"]
            snap["is_inverse"] = e["is_inverse"]
            etf_snapshots[ticker] = snap
        else:
            errors.append(f"etf_missing:{ticker}")

    prices = {t: float(s["close_price"]) for t, s in etf_snapshots.items() if s.get("close_price") is not None}
    return {
        "etfs": etf_snapshots,
        "macros": macro_snapshots,
        "prices": prices,
        "distributions": distributions,
        "is_live": is_live,
        "realtime_quotes_count": len(rt_quotes),
        "errors": errors,
    }
