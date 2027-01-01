from __future__ import annotations

from datetime import date, timedelta
from typing import Any
import math

import pandas as pd
import yfinance as yf

from ..config import get_risk_locks, get_universe
from .regime import classify_regime
from .risk_guard import DEFENSIVE_CATEGORIES


def run_deterministic_backtest(
    months: int = 12,
    rebalance_every_n_days: int = 5,
    end_date: date | None = None,
) -> dict[str, Any]:
    """
    과거 N개월 실제 KRX ETF + 글로벌 매크로 시세로
    4대 국면 전환 + 주도주 상대강도(RS) 선별 + 하드코딩 리스크 락(손절·트레일링·레버리지 상한·한섹터 상한·수수료·슬리피지)을
    결정론적으로 워크포워드 백테스트하고, ISA 벤치마크(S&P500 70% + PLUS 고배당주 30%)와 비교한다.
    """
    universe = get_universe()
    risk_locks = get_risk_locks()
    etf_defs = universe["etfs"]
    etf_map = {e["ticker"]: e for e in etf_defs}
    macro_defs = universe["macro_symbols"]
    acct = universe["account"]

    end_dt = end_date or date.today()
    start_dt = end_dt - timedelta(days=months * 31 + 110)

    all_syms = list(dict.fromkeys([e["ticker"] for e in etf_defs] + list(macro_defs.values())))
    closes = pd.DataFrame()
    dividends = pd.DataFrame()
    for i in range(0, len(all_syms), 15):
        chunk = all_syms[i : i + 15]
        raw = yf.download(
            chunk,
            start=start_dt.isoformat(),
            end=(end_dt + timedelta(days=1)).isoformat(),
            progress=False,
            auto_adjust=False,
            actions=True,
            threads=False,
        )
        sub = raw["Close"] if isinstance(raw.columns, pd.MultiIndex) else raw[["Close"]].rename(columns={"Close": chunk[0]})
        closes = pd.concat([closes, sub], axis=1)
        div = raw["Dividends"] if isinstance(raw.columns, pd.MultiIndex) else raw[["Dividends"]].rename(columns={"Dividends": chunk[0]})
        dividends = pd.concat([dividends, div], axis=1)

    closes = closes.loc[:, ~closes.columns.duplicated()].sort_index().ffill()
    dividends = dividends.loc[:, ~dividends.columns.duplicated()].reindex(closes.index).fillna(0.0)
    sim_start = pd.Timestamp(end_dt - timedelta(days=months * 30))
    krx_days = closes.index[(closes.index >= sim_start) & closes["360750.KS"].notna() & closes["161510.KS"].notna()]
    if len(krx_days) < 20:
        raise RuntimeError("백테스트에 충분한 KRX 거래일 데이터가 없습니다.")

    init_cap = float(acct["initial_capital_krw"])
    comm = float(acct["commission_rate"])
    slip = float(acct["slippage_rate"])
    sl = risk_locks["stop_loss"]

    cash = init_cap
    pos: dict[str, dict[str, float]] = {}  # ticker -> {qty, avg, peak}
    peak_nav = init_cap
    max_mdd = 0.0
    trade_count = 0
    stop_hits = 0
    regime_counts: dict[str, int] = {}

    bm_w = universe["benchmark"]["weights"]
    d0 = krx_days[0]
    bm_units = {t: (init_cap * float(w)) / float(closes.loc[d0, t]) for t, w in bm_w.items()}
    bm_peak = init_cap
    bm_max_mdd = 0.0

    equity_curve: list[dict[str, Any]] = []

    def _macro_snap_at(dt: pd.Timestamp) -> dict[str, dict[str, Any]]:
        hist = closes.loc[:dt]
        out: dict[str, dict[str, Any]] = {}
        for k, sym in macro_defs.items():
            if sym not in hist.columns:
                continue
            s = hist[sym].dropna()
            if len(s) < 21:
                continue
            c = float(s.iloc[-1])
            d5 = (c - float(s.iloc[-6])) / float(s.iloc[-6]) * 100.0 if len(s) >= 6 else 0.0
            d20 = (c - float(s.iloc[-21])) / float(s.iloc[-21]) * 100.0
            ma20 = float(s.rolling(20).mean().iloc[-1])
            ma60 = float(s.rolling(60).mean().iloc[-1]) if len(s) >= 60 else ma20
            out[k] = {"close_price": c, "change_5d_pct": d5, "change_20d_pct": d20, "ma20": ma20, "ma60": ma60}
        return out

    for step_idx, dt in enumerate(krx_days):
        row = closes.loc[dt]
        prices = {t: float(row[t]) for t in etf_map if t in row.index and not math.isnan(float(row[t]))}

        # 분배금: 전일까지 보유한 수량은 현금 입금, 벤치마크는 당일 종가로 재투자
        if step_idx > 0:
            for t, p in pos.items():
                cash += p["qty"] * float(dividends.at[dt, t])
            for t in bm_units:
                bm_units[t] *= 1.0 + float(dividends.at[dt, t]) / prices[t]

        # 고점 갱신 및 NAV 산출
        for t, p in pos.items():
            if t in prices and prices[t] > p["peak"]:
                p["peak"] = prices[t]
        nav = cash + sum(p["qty"] * prices.get(t, p["avg"]) for t, p in pos.items())
        peak_nav = max(peak_nav, nav)
        mdd_pct = (nav - peak_nav) / peak_nav * 100.0
        max_mdd = min(max_mdd, mdd_pct)

        bm_nav = sum(u * prices[t] for t, u in bm_units.items())
        bm_peak = max(bm_peak, bm_nav)
        bm_mdd = (bm_nav - bm_peak) / bm_peak * 100.0
        bm_max_mdd = min(bm_max_mdd, bm_mdd)

        macros = _macro_snap_at(dt)
        reg = classify_regime(dt.date(), macros, mdd_pct=mdd_pct, universe=universe, risk_locks=risk_locks)
        regime_counts[reg.regime] = regime_counts.get(reg.regime, 0) + 1

        # 1) 매일 하드 손절 · 트레일링 스탑 · 국면 레버리지 0% 강제 집행
        for t in list(pos.keys()):
            if t not in prices:
                continue
            meta = etf_map[t]
            if meta["category"] == "CASH_PARKING":
                continue
            p = pos[t]
            px = prices[t]
            is_lev = float(meta["leverage"]) > 1.0
            ret = (px - p["avg"]) / p["avg"]
            pk_ret = (p["peak"] - p["avg"]) / p["avg"]
            dd_pk = (px - p["peak"]) / p["peak"]
            stop_lim = float(sl["leveraged_etf_stop_pct"] if is_lev else sl["standard_etf_stop_pct"])
            tr_lim = float(sl["leveraged_trailing_drawdown_pct"] if is_lev else sl["trailing_stop_drawdown_pct"])

            must_sell = (
                ret <= stop_lim
                or (pk_ret >= float(sl["trailing_stop_activate_pct"]) and dd_pk <= tr_lim)
                or (is_lev and reg.max_leveraged_weight <= 0.0)
            )
            if must_sell:
                exec_p = px * (1.0 - slip)
                gross = p["qty"] * exec_p
                cash += gross * (1.0 - comm)
                del pos[t]
                trade_count += 1
                stop_hits += 1

        # 2) 주간 리밸런싱 (주도주 RS 상위 + 국면별 방어/공격 배분)
        if step_idx % rebalance_every_n_days == 0:
            hist = closes.loc[:dt]
            spx_20 = macros.get("SP500", {}).get("change_20d_pct", 0.0)
            scored = []
            for e in etf_defs:
                t = e["ticker"]
                if t not in prices or e["category"] in {"CASH_PARKING", "KR_INVERSE"}:
                    continue
                s = hist[t].dropna()
                if len(s) < 21:
                    continue
                c20 = (float(s.iloc[-1]) - float(s.iloc[-21])) / float(s.iloc[-21]) * 100.0
                c5 = (float(s.iloc[-1]) - float(s.iloc[-6])) / float(s.iloc[-6]) * 100.0
                adj = 0.65 if float(e["leverage"]) > 1.0 else 1.0
                score = (0.5 * c20 + 0.3 * c5 + 0.2 * (c20 - spx_20)) * adj
                scored.append((score, t, e))
            scored.sort(reverse=True)

            target_w: dict[str, float] = {}
            if reg.regime == "RISK_OFF":
                target_w["459580.KS"] = 0.55
                target_w["411060.KS"] = 0.20
                target_w["453850.KS"] = 0.15
            else:
                eq_budget = min(0.92, reg.max_equity_weight)
                lev_used = 0.0
                kr_used = 0.0
                chosen = []
                for sc, t, e in scored:
                    if sc <= 0:
                        continue
                    if e["category"] in DEFENSIVE_CATEGORIES:
                        continue
                    is_lev = float(e["leverage"]) > 1.0
                    if is_lev and lev_used >= reg.max_leveraged_weight:
                        continue
                    if e["category"] in {"KR_SECTOR", "KR_LEVERAGED"} and kr_used >= 0.25:
                        continue
                    chosen.append((t, e))
                    if len(chosen) >= 4:
                        break
                if chosen:
                    per_w = eq_budget / len(chosen)
                    for t, e in chosen:
                        w = min(per_w, float(e["max_weight"]))
                        if float(e["leverage"]) > 1.0:
                            w = min(w, max(0.0, reg.max_leveraged_weight - lev_used))
                            lev_used += w
                        if e["category"] in {"KR_SECTOR", "KR_LEVERAGED"}:
                            w = min(w, max(0.0, 0.28 - kr_used))
                            kr_used += w
                        if w >= 0.05:
                            target_w[t] = round(w, 3)
                rem = max(0.0, 0.96 - sum(target_w.values()))
                if rem >= 0.10:
                    target_w["459580.KS"] = round(rem * 0.7, 3)
                    target_w["411060.KS"] = round(rem * 0.3, 3)

            # 매도 먼저
            cur_nav = cash + sum(p["qty"] * prices.get(t, p["avg"]) for t, p in pos.items())
            for t in list(pos.keys()):
                tw = target_w.get(t, 0.0)
                cur_val = pos[t]["qty"] * prices[t]
                diff = cur_val - tw * cur_nav
                if diff > 500_000 or tw == 0.0:
                    qty = pos[t]["qty"] if tw == 0.0 else min(pos[t]["qty"], int(diff // prices[t]))
                    if qty > 0:
                        gross = qty * prices[t] * (1.0 - slip)
                        cash += gross * (1.0 - comm)
                        pos[t]["qty"] -= qty
                        if pos[t]["qty"] <= 0:
                            del pos[t]
                        trade_count += 1
            # 매수
            cur_nav = cash + sum(p["qty"] * prices.get(t, p["avg"]) for t, p in pos.items())
            for t, tw in target_w.items():
                if t not in prices:
                    continue
                cur_val = pos[t]["qty"] * prices[t] if t in pos else 0.0
                need = tw * cur_nav - cur_val
                avail = max(0.0, cash - cur_nav * 0.03)
                budget = min(need, avail / (1.0 + comm))
                if budget >= 500_000:
                    exec_p = prices[t] * (1.0 + slip)
                    qty = int(budget // exec_p)
                    if qty > 0:
                        cost = qty * exec_p * (1.0 + comm)
                        if cost <= cash:
                            cash -= cost
                            if t in pos:
                                nq = pos[t]["qty"] + qty
                                pos[t]["avg"] = (pos[t]["qty"] * pos[t]["avg"] + qty * exec_p) / nq
                                pos[t]["qty"] = nq
                            else:
                                pos[t] = {"qty": qty, "avg": exec_p, "peak": prices[t]}
                            trade_count += 1

        final_nav = cash + sum(p["qty"] * prices.get(t, p["avg"]) for t, p in pos.items())
        equity_curve.append(
            {
                "date": str(dt.date()),
                "nav": round(final_nav, 0),
                "ret_pct": round((final_nav - init_cap) / init_cap * 100.0, 2),
                "bm_ret_pct": round((bm_nav - init_cap) / init_cap * 100.0, 2),
                "regime": reg.regime,
            }
        )

    last = equity_curve[-1]
    return {
        "period": f"{equity_curve[0]['date']} -> {last['date']}",
        "trading_days": len(equity_curve),
        "initial_capital_krw": int(init_cap),
        "final_nav_krw": int(last["nav"]),
        "strategy_return_pct": last["ret_pct"],
        "benchmark_return_pct": last["bm_ret_pct"],
        "alpha_pct": round(last["ret_pct"] - last["bm_ret_pct"], 2),
        "strategy_max_mdd_pct": round(max_mdd, 2),
        "benchmark_max_mdd_pct": round(bm_max_mdd, 2),
        "trade_count": trade_count,
        "stop_loss_or_regime_exits": stop_hits,
        "regime_distribution_days": regime_counts,
    }
