from __future__ import annotations

from typing import Any
import json
import uuid

from ..config import get_universe
from ..db import Database, utc_now
from .risk_guard import DEFENSIVE_CATEGORIES, KR_SECTOR_CATEGORIES


class PaperLedger:
    """중개형 ISA(3,000만 원) 가상 원장 및 벤치마크(S&P500 70% + PLUS 고배당주 30%) 추적기."""

    def __init__(self, db: Database, universe: dict[str, Any] | None = None) -> None:
        self.db = db
        self.universe = universe or get_universe()
        self.acct_cfg = self.universe["account"]
        self.etfs = {e["ticker"]: e for e in self.universe["etfs"]}

    def ensure_initialized(self, benchmark_prices: dict[str, float] | None = None) -> dict[str, Any]:
        state = self.db.fetch_one("SELECT * FROM account_state WHERE id = 1")
        if state is not None:
            # 벤치마크 유닛이 아직 미초기화이고 가격이 들어왔으면 초기화
            bm_units = json.loads(state["benchmark_units_json"])
            if not bm_units and benchmark_prices:
                bm_units = self._build_benchmark_units(float(state["initial_capital"]), benchmark_prices)
                if bm_units:
                    self.db.execute(
                        "UPDATE account_state SET benchmark_units_json = ?, updated_at = ? WHERE id = 1",
                        (json.dumps(bm_units), utc_now()),
                    )
                    state["benchmark_units_json"] = json.dumps(bm_units)
            return state

        init_cap = float(self.acct_cfg["initial_capital_krw"])
        bm_units = self._build_benchmark_units(init_cap, benchmark_prices or {})
        now = utc_now()
        self.db.execute(
            """
            INSERT INTO account_state (
                id, initial_capital, cash, peak_nav, lockdown_until,
                start_date, end_date, benchmark_units_json,
                realized_pnl_total, total_commission, updated_at
            ) VALUES (1, ?, ?, ?, NULL, ?, ?, ?, 0.0, 0.0, ?)
            """,
            (
                init_cap,
                init_cap,
                init_cap,
                self.acct_cfg["start_date"],
                self.acct_cfg["end_date"],
                json.dumps(bm_units),
                now,
            ),
        )
        return self.db.fetch_one("SELECT * FROM account_state WHERE id = 1")  # type: ignore[return-value]

    def _build_benchmark_units(self, capital: float, prices: dict[str, float]) -> dict[str, float]:
        weights = self.universe["benchmark"]["weights"]
        if not all(t in prices and prices[t] > 0 for t in weights):
            return {}
        return {t: (capital * float(w)) / float(prices[t]) for t, w in weights.items()}

    def get_positions(self) -> dict[str, dict[str, Any]]:
        rows = self.db.fetch_all("SELECT * FROM positions WHERE quantity > 0")
        return {r["ticker"]: r for r in rows}

    def get_active_theses(self) -> list[dict[str, Any]]:
        return self.db.fetch_all("SELECT * FROM theses WHERE status = 'active' ORDER BY entry_date DESC")

    def compute_portfolio_metrics(
        self,
        state: dict[str, Any],
        positions: dict[str, dict[str, Any]],
        prices: dict[str, float],
    ) -> dict[str, Any]:
        cash = float(state["cash"])
        holdings_val = 0.0
        cost_basis = 0.0
        lev_val = 0.0
        def_val = cash
        kr_val = 0.0

        for t, pos in positions.items():
            qty = int(pos["quantity"])
            p = float(prices.get(t, pos["avg_price"]))
            val = qty * p
            holdings_val += val
            cost_basis += qty * float(pos["avg_price"])
            meta = self.etfs.get(t, {})
            if float(meta.get("leverage", 1.0)) > 1.0 and not bool(meta.get("is_inverse", False)):
                lev_val += val
            if meta.get("category") in DEFENSIVE_CATEGORIES:
                def_val += val
            if meta.get("category") in KR_SECTOR_CATEGORIES:
                kr_val += val

        total_nav = cash + holdings_val
        unrealized_pnl = holdings_val - cost_basis
        distributions_total = float(state.get("distributions_total") or 0.0)
        cumulative_net_profit = float(state["realized_pnl_total"]) + unrealized_pnl + distributions_total
        tax_free = float(self.acct_cfg["isa_tax_free_limit_krw"])
        tax_rate = float(self.acct_cfg["isa_excess_tax_rate"])
        est_tax = max(0.0, cumulative_net_profit - tax_free) * tax_rate
        after_tax_nav = total_nav - est_tax

        peak_nav = max(float(state["peak_nav"]), total_nav)
        mdd_pct = ((total_nav - peak_nav) / peak_nav * 100.0) if peak_nav > 0 else 0.0

        init_cap = float(state["initial_capital"])
        cum_ret_pct = (total_nav - init_cap) / init_cap * 100.0 if init_cap > 0 else 0.0

        bm_units = json.loads(state["benchmark_units_json"])
        if bm_units and all(t in prices for t in bm_units):
            bm_nav = sum(float(u) * float(prices[t]) for t, u in bm_units.items())
        else:
            bm_nav = init_cap
        bm_ret_pct = (bm_nav - init_cap) / init_cap * 100.0 if init_cap > 0 else 0.0

        return {
            "cash": round(cash, 2),
            "holdings_value": round(holdings_val, 2),
            "total_nav": round(total_nav, 2),
            "after_tax_nav": round(after_tax_nav, 2),
            "estimated_isa_tax": round(est_tax, 2),
            "unrealized_pnl": round(unrealized_pnl, 2),
            "distributions_total": round(distributions_total, 2),
            "peak_nav": round(peak_nav, 2),
            "mdd_pct": round(mdd_pct, 2),
            "cumulative_return_pct": round(cum_ret_pct, 2),
            "benchmark_nav": round(bm_nav, 2),
            "benchmark_return_pct": round(bm_ret_pct, 2),
            "alpha_pct": round(cum_ret_pct - bm_ret_pct, 2),
            "leveraged_weight": round(lev_val / total_nav, 4) if total_nav > 0 else 0.0,
            "defensive_weight": round(def_val / total_nav, 4) if total_nav > 0 else 0.0,
            "kr_sector_weight": round(kr_val / total_nav, 4) if total_nav > 0 else 0.0,
        }

    def apply_distributions(self, distributions: list[dict[str, Any]], run_date: str) -> list[dict[str, Any]]:
        """
        분배금을 분배락일 기준으로 반영하고, 이번에 새로 반영된 내역을 반환한다.
        - 계좌: 분배락일 전일까지 보유한 수량 × 주당 분배금을 현금 입금
          (실제 지급은 며칠 뒤지만, 분배락으로 떨어진 가격과 같은 날 맞춰 NAV 왜곡을 막는다)
        - 벤치마크: 분배락일 종가로 재투자 (총수익 기준)
        - (ticker, ex_date)당 1회만 반영하며, 늦게 수집된 분배금은 이미 기록된 daily_nav도 소급 정정한다.
        """
        applied: list[dict[str, Any]] = []
        now = utc_now()
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            state = conn.execute("SELECT * FROM account_state WHERE id = 1").fetchone()
            first_nav = conn.execute("SELECT MIN(nav_date) FROM daily_nav").fetchone()[0]
            if state is None or first_nav is None:
                return applied
            bm_units = json.loads(state["benchmark_units_json"])

            for d in sorted(distributions, key=lambda x: (x["ex_date"], x["ticker"])):
                ticker, ex_date = d["ticker"], d["ex_date"]
                if not first_nav < ex_date <= run_date:
                    continue
                if conn.execute(
                    "SELECT 1 FROM distributions WHERE ticker = ? AND ex_date = ?", (ticker, ex_date)
                ).fetchone():
                    continue
                qty = int(
                    conn.execute(
                        """
                        SELECT COALESCE(SUM(CASE side WHEN 'BUY' THEN quantity ELSE -quantity END), 0)
                        FROM trades WHERE ticker = ? AND trade_date < ?
                        """,
                        (ticker, ex_date),
                    ).fetchone()[0]
                )
                per_unit, close = float(d["amount_per_unit"]), float(d["close_price"])
                units_added = float(bm_units.get(ticker, 0.0)) * per_unit / close
                if qty <= 0 and units_added <= 0:
                    continue
                gross = round(max(qty, 0) * per_unit, 2)
                if units_added > 0:
                    bm_units[ticker] = float(bm_units[ticker]) + units_added
                row = {
                    "ticker": ticker,
                    "name": d["name"],
                    "ex_date": ex_date,
                    "amount_per_unit": per_unit,
                    "close_price": close,
                    "quantity": max(qty, 0),
                    "gross_amount": gross,
                    "benchmark_units_added": units_added,
                }
                conn.execute(
                    """
                    INSERT INTO distributions (
                        ticker, name, ex_date, amount_per_unit, close_price,
                        quantity, gross_amount, benchmark_units_added, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (*row.values(), now),
                )
                applied.append(row)

            if not applied:
                return applied
            total = sum(r["gross_amount"] for r in applied)
            peak = self._restate_nav_history(conn, applied, float(state["initial_capital"]))
            conn.execute(
                """
                UPDATE account_state
                SET cash = ROUND(cash + ?, 2), distributions_total = ROUND(distributions_total + ?, 2),
                    benchmark_units_json = ?, peak_nav = MAX(peak_nav, ?), updated_at = ?
                WHERE id = 1
                """,
                (total, total, json.dumps(bm_units), peak, now),
            )
        return applied

    def _restate_nav_history(self, conn: Any, applied: list[dict[str, Any]], init_cap: float) -> float:
        """새로 반영된 분배금의 분배락일 이후 daily_nav 행을 정정하고 전체 기간 고점 NAV를 반환."""
        tax_free = float(self.acct_cfg["isa_tax_free_limit_krw"])
        tax_rate = float(self.acct_cfg["isa_excess_tax_rate"])
        first_ex = min(r["ex_date"] for r in applied)
        peak = prev_nav = init_cap
        for n in conn.execute("SELECT * FROM daily_nav ORDER BY nav_date").fetchall():
            nav_date, old_nav, nav = n["nav_date"], float(n["total_nav"]), float(n["total_nav"])
            if nav_date >= first_ex:
                due = [r for r in applied if r["ex_date"] <= nav_date]
                credit = sum(r["gross_amount"] for r in due)
                nav = round(old_nav + credit, 2)
                bm_nav = float(n["benchmark_nav"])
                for r in due:
                    if r["benchmark_units_added"] <= 0:
                        continue
                    snap = conn.execute(
                        "SELECT close_price FROM market_snapshots WHERE run_date = ? AND symbol = ?",
                        (nav_date, r["ticker"]),
                    ).fetchone()
                    price = float(snap["close_price"]) if snap and snap["close_price"] else r["close_price"]
                    bm_nav += r["benchmark_units_added"] * price
                tax = max(0.0, nav - init_cap - tax_free) * tax_rate
                cum = round((nav - init_cap) / init_cap * 100.0, 2)
                bm_ret = round((bm_nav - init_cap) / init_cap * 100.0, 2)
                top = max(peak, nav)
                conn.execute(
                    """
                    UPDATE daily_nav SET cash = ?, total_nav = ?, after_tax_nav = ?, estimated_isa_tax = ?,
                        daily_return_pct = ?, cumulative_return_pct = ?, mdd_pct = ?,
                        benchmark_nav = ?, benchmark_return_pct = ?, alpha_pct = ?,
                        leveraged_weight = ?, defensive_weight = ?, kr_sector_weight = ?
                    WHERE nav_date = ?
                    """,
                    (
                        round(float(n["cash"]) + credit, 2), nav, round(nav - tax, 2), round(tax, 2),
                        round((nav - prev_nav) / prev_nav * 100.0, 2), cum, round((nav - top) / top * 100.0, 2),
                        round(bm_nav, 2), bm_ret, round(cum - bm_ret, 2),
                        round(float(n["leveraged_weight"]) * old_nav / nav, 4),
                        round((float(n["defensive_weight"]) * old_nav + credit) / nav, 4),
                        round(float(n["kr_sector_weight"]) * old_nav / nav, 4),
                        nav_date,
                    ),
                )
            peak = max(peak, nav)
            prev_nav = nav
        return peak

    def execute_actions(
        self,
        run_id: str,
        trade_date: str,
        approved_actions: list[dict[str, Any]],
        prices: dict[str, float],
        lockdown_until: str | None = None,
        emergency_cut_active: bool | None = None,
    ) -> list[dict[str, Any]]:
        state = self.ensure_initialized(prices)
        positions = self.get_positions()
        cash = float(state["cash"])
        realized_total = float(state["realized_pnl_total"])
        total_comm = float(state["total_commission"])
        comm_rate = float(self.acct_cfg["commission_rate"])
        slip_rate = float(self.acct_cfg["slippage_rate"])
        executed: list[dict[str, Any]] = []
        now = utc_now()

        for act in approved_actions:
            ticker = act["ticker"]
            side = act["side"].upper()
            qty = int(act["quantity"])
            if qty <= 0 or ticker not in prices:
                continue
            mkt_price = float(prices[ticker])
            meta = self.etfs[ticker]
            name = meta["name"]

            if side == "SELL":
                pos = positions.get(ticker)
                if not pos or int(pos["quantity"]) <= 0:
                    continue
                qty = min(qty, int(pos["quantity"]))
                exec_price = mkt_price * (1.0 - slip_rate)
                gross = qty * exec_price
                commission = gross * comm_rate
                net = gross - commission
                avg_price = float(pos["avg_price"])
                realized_pnl = (exec_price - avg_price) * qty - commission

                cash += net
                realized_total += realized_pnl
                total_comm += commission

                rem_qty = int(pos["quantity"]) - qty
                if rem_qty <= 0:
                    self.db.execute("DELETE FROM positions WHERE ticker = ?", (ticker,))
                    positions.pop(ticker, None)
                    # 활성 Thesis 종료 기록
                    ret_pct = (exec_price - avg_price) / avg_price * 100.0 if avg_price > 0 else 0.0
                    new_status = "invalidated" if act.get("trigger_type") in {"stop_loss", "circuit_breaker"} else "closed"
                    self.db.execute(
                        """
                        UPDATE theses SET status = ?, closed_date = ?, exit_price = ?,
                               realized_return_pct = ?, updated_at = ?
                        WHERE ticker = ? AND status = 'active'
                        """,
                        (new_status, trade_date, exec_price, round(ret_pct, 2), now, ticker),
                    )
                else:
                    self.db.execute(
                        "UPDATE positions SET quantity = ?, last_updated = ? WHERE ticker = ?",
                        (rem_qty, trade_date, ticker),
                    )
                    pos["quantity"] = rem_qty

                trade_row = {
                    "run_id": run_id,
                    "trade_date": trade_date,
                    "ticker": ticker,
                    "name": name,
                    "side": "SELL",
                    "quantity": qty,
                    "market_price": round(mkt_price, 2),
                    "exec_price": round(exec_price, 2),
                    "gross_amount": round(gross, 2),
                    "commission": round(commission, 2),
                    "net_amount": round(net, 2),
                    "realized_pnl": round(realized_pnl, 2),
                    "reason": act["reason"],
                    "trigger_type": act.get("trigger_type", "ai_signal"),
                    "thesis_id": None,
                }
                self._insert_trade(trade_row, now)
                executed.append(trade_row)

            elif side == "BUY":
                exec_price = mkt_price * (1.0 + slip_rate)
                gross = qty * exec_price
                commission = gross * comm_rate
                total_cost = gross + commission
                if total_cost > cash:
                    # 혹시 모를 부동소수 오차로 현금 초과 시 1주 단위 조정
                    qty = int((cash / (1.0 + comm_rate)) // exec_price)
                    if qty <= 0:
                        continue
                    gross = qty * exec_price
                    commission = gross * comm_rate
                    total_cost = gross + commission

                cash -= total_cost
                total_comm += commission
                pos = positions.get(ticker)
                eff_unit_cost = total_cost / qty  # 매수 수수료를 원가(평균단가)에 정확히 반영
                if pos:
                    old_qty = int(pos["quantity"])
                    old_avg = float(pos["avg_price"])
                    new_qty = old_qty + qty
                    new_avg = ((old_qty * old_avg) + total_cost) / new_qty
                    new_peak = max(float(pos["peak_price"]), mkt_price)
                    self.db.execute(
                        """
                        UPDATE positions SET quantity = ?, avg_price = ?, peak_price = ?, last_updated = ?
                        WHERE ticker = ?
                        """,
                        (new_qty, round(new_avg, 2), round(new_peak, 2), trade_date, ticker),
                    )
                    pos["quantity"] = new_qty
                    pos["avg_price"] = new_avg
                    pos["peak_price"] = new_peak
                else:
                    self.db.execute(
                        """
                        INSERT INTO positions (ticker, name, quantity, avg_price, peak_price, opened_date, last_updated)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (ticker, name, qty, round(eff_unit_cost, 2), round(mkt_price, 2), trade_date, trade_date),
                    )
                    positions[ticker] = {
                        "ticker": ticker,
                        "name": name,
                        "quantity": qty,
                        "avg_price": eff_unit_cost,
                        "peak_price": mkt_price,
                        "opened_date": trade_date,
                    }

                thesis_id = f"th-{trade_date.replace('-', '')}-{uuid.uuid4().hex[:6]}"
                self.db.execute(
                    """
                    INSERT INTO theses (
                        thesis_id, ticker, name, status, entry_date, entry_price,
                        thesis_summary, invalidation_condition, evidence_json, confidence, updated_at
                    ) VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        thesis_id,
                        ticker,
                        name,
                        trade_date,
                        round(exec_price, 2),
                        act.get("thesis_summary") or act["reason"],
                        act.get("invalidation_condition") or "매수 근거 훼손 또는 하드 손절 도달",
                        json.dumps(act.get("evidence_ids") or [], ensure_ascii=False),
                        float(act.get("confidence") or 0.7),
                        now,
                    ),
                )

                trade_row = {
                    "run_id": run_id,
                    "trade_date": trade_date,
                    "ticker": ticker,
                    "name": name,
                    "side": "BUY",
                    "quantity": qty,
                    "market_price": round(mkt_price, 2),
                    "exec_price": round(exec_price, 2),
                    "gross_amount": round(gross, 2),
                    "commission": round(commission, 2),
                    "net_amount": round(total_cost, 2),
                    "realized_pnl": 0.0,
                    "reason": act["reason"],
                    "trigger_type": act.get("trigger_type", "ai_signal"),
                    "thesis_id": thesis_id,
                }
                self._insert_trade(trade_row, now)
                executed.append(trade_row)

        # 계좌 상태 업데이트
        eff_lockdown = lockdown_until or state["lockdown_until"]
        eff_emg = int(emergency_cut_active) if emergency_cut_active is not None else int(state.get("emergency_cut_active") or 0)
        self.db.execute(
            """
            UPDATE account_state
            SET cash = ?, realized_pnl_total = ?, total_commission = ?,
                lockdown_until = ?, emergency_cut_active = ?, updated_at = ?
            WHERE id = 1
            """,
            (round(cash, 2), round(realized_total, 2), round(total_comm, 2), eff_lockdown, eff_emg, now),
        )
        return executed

    def _insert_trade(self, tr: dict[str, Any], now: str) -> None:
        self.db.execute(
            """
            INSERT INTO trades (
                run_id, trade_date, ticker, name, side, quantity,
                market_price, exec_price, gross_amount, commission, net_amount,
                realized_pnl, reason, trigger_type, thesis_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tr["run_id"], tr["trade_date"], tr["ticker"], tr["name"], tr["side"], tr["quantity"],
                tr["market_price"], tr["exec_price"], tr["gross_amount"], tr["commission"], tr["net_amount"],
                tr["realized_pnl"], tr["reason"], tr["trigger_type"], tr["thesis_id"], now,
            ),
        )

    def mark_to_market_and_record_nav(
        self,
        nav_date: str,
        prices: dict[str, float],
        regime_name: str,
    ) -> dict[str, Any]:
        state = self.ensure_initialized(prices)
        positions = self.get_positions()
        now = utc_now()

        # 보유 종목 고점(peak_price) 갱신
        for t, pos in positions.items():
            if t in prices and float(prices[t]) > float(pos["peak_price"]):
                self.db.execute(
                    "UPDATE positions SET peak_price = ?, last_updated = ? WHERE ticker = ?",
                    (round(float(prices[t]), 2), nav_date, t),
                )
                pos["peak_price"] = float(prices[t])

        metrics = self.compute_portfolio_metrics(state, positions, prices)
        prev = self.db.fetch_one(
            "SELECT total_nav FROM daily_nav WHERE nav_date < ? ORDER BY nav_date DESC LIMIT 1",
            (nav_date,),
        )
        prev_nav = float(prev["total_nav"]) if prev else float(state["initial_capital"])
        daily_ret = (metrics["total_nav"] - prev_nav) / prev_nav * 100.0 if prev_nav > 0 else 0.0

        self.db.execute(
            "UPDATE account_state SET peak_nav = ?, updated_at = ? WHERE id = 1",
            (metrics["peak_nav"], now),
        )
        self.db.execute(
            """
            INSERT OR REPLACE INTO daily_nav (
                nav_date, cash, holdings_value, total_nav, after_tax_nav, estimated_isa_tax,
                daily_return_pct, cumulative_return_pct, mdd_pct,
                benchmark_nav, benchmark_return_pct, alpha_pct,
                leveraged_weight, defensive_weight, kr_sector_weight, regime, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                nav_date,
                metrics["cash"],
                metrics["holdings_value"],
                metrics["total_nav"],
                metrics["after_tax_nav"],
                metrics["estimated_isa_tax"],
                round(daily_ret, 2),
                metrics["cumulative_return_pct"],
                metrics["mdd_pct"],
                metrics["benchmark_nav"],
                metrics["benchmark_return_pct"],
                metrics["alpha_pct"],
                metrics["leveraged_weight"],
                metrics["defensive_weight"],
                metrics["kr_sector_weight"],
                regime_name,
                now,
            ),
        )
        metrics["daily_return_pct"] = round(daily_ret, 2)
        return metrics
