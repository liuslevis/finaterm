"""通用模拟账户：逐个交易日增量记账，已写入的日期不再重算（多台电脑结果一致、git 合并干净）。

每个交易日 d 的顺序：
1. 现金按前一日 13 周国债利率计息（策略 CASH_YIELD=True 时）。
2. 入金：首日 CAPITAL + 策略 contribution(d)。
3. 开盘成交：上一交易日收盘产生的挂单 + 策略 on_open(d) 的订单，按 Open[d] 成交。
4. 收盘估值，更新时间加权收益 twr。
5. 策略 on_close(d) 产生下一开盘的挂单，并给出当日支持数据快照。

订单格式：{"symbol", "side": "buy"|"sell", 以及 "weight"（占当时净值）| "amount"（美元）| "shares"="all", "reason"}
"""
from __future__ import annotations

import csv
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

STATE = Path(__file__).resolve().parent / "state"
NAV_COLS = ["date", "cash", "holdings", "nav", "flow", "invested", "twr"]
TRADE_COLS = ["date", "signal_date", "symbol", "side", "shares", "price", "amount", "fee", "reason"]
DIV_COLS = ["date", "symbol", "shares", "per_share", "gross", "tax", "net"]


@dataclass
class Account:
    cash: float = 0.0
    holdings: dict[str, float] = field(default_factory=dict)
    invested: float = 0.0
    nav: float = 0.0
    twr: float = 1.0
    last_date: str | None = None
    pending: list[dict] = field(default_factory=list)
    income: float | None = None  # 累计税后分红，仅 DIVIDENDS 策略使用

    def shares(self, symbol: str) -> float:
        return self.holdings.get(symbol, 0.0)


def _append_csv(path: Path, cols: list[str], rows: list[dict]) -> None:
    if not rows:
        return
    new = not path.exists()
    with path.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore", lineterminator="\n")
        if new:
            w.writeheader()
        w.writerows(rows)


def _r(x: float, nd: int = 4) -> float:
    return round(float(x), nd)


def _fill(acct: Account, order: dict, day: str, open_px: float, fee_rate: float, fractional: bool) -> dict | None:
    sym, side = order["symbol"], order["side"]
    if side == "sell":
        shares = acct.shares(sym) if order.get("shares") == "all" else min(order["shares"], acct.shares(sym))
    elif "amount" in order:
        shares = order["amount"] / (open_px * (1 + fee_rate))
    else:
        shares = order["weight"] * acct.nav / open_px
    if side == "buy":
        shares = min(shares, acct.cash / (open_px * (1 + fee_rate)))
    shares = shares if fractional else math.floor(shares)
    shares = round(shares, 6)
    if shares <= 0:
        return None
    gross = shares * open_px
    fee = gross * fee_rate
    if side == "buy":
        acct.cash -= gross + fee
        acct.holdings[sym] = acct.shares(sym) + shares
    else:
        acct.cash += gross - fee
        left = acct.shares(sym) - shares
        acct.holdings = {k: v for k, v in {**acct.holdings, sym: left}.items() if v > 1e-9}
    return {"date": day, "signal_date": order.get("signal_date", day), "symbol": sym, "side": side,
            "shares": shares, "price": _r(open_px), "amount": _r(gross, 2), "fee": _r(fee, 2),
            "reason": order.get("reason", "")}


def _book_dividends(acct: Account, market, strategy, since: pd.Timestamp, day: pd.Timestamp, today: str) -> list[dict]:
    """除息日在 (since, day] 内的分红按开盘前持股计入现金（扣策略 DIV_TAX），拆股调整持股数。"""
    rows = []
    taxes = getattr(strategy, "DIV_TAX", {})
    for sym in sorted(acct.holdings):
        f = market[sym]
        win = f[(f.index > since) & (f.index <= day)]
        if "Stock Splits" in win:
            for ratio in win["Stock Splits"][win["Stock Splits"] > 0]:
                acct.holdings[sym] *= float(ratio)
        per_share = float(win["Dividends"].fillna(0).sum()) if "Dividends" in win else 0.0
        if per_share <= 0:
            continue
        shares = acct.holdings[sym]
        gross = shares * per_share
        tax = gross * taxes.get(sym, 0.0)
        acct.cash += gross - tax
        acct.income = (acct.income or 0.0) + gross - tax
        rows.append({"date": today, "symbol": sym, "shares": _r(shares, 6), "per_share": _r(per_share, 6),
                     "gross": _r(gross, 2), "tax": _r(tax, 2), "net": _r(gross - tax, 2)})
    return rows


def run_strategy(strategy, market) -> int:
    """处理该策略所有尚未入账的已收盘交易日，返回新增天数。"""
    folder = STATE / strategy.ID
    folder.mkdir(parents=True, exist_ok=True)
    acct_path = folder / "account.json"
    acct = Account(**json.loads(acct_path.read_text())) if acct_path.exists() else Account()
    # 收息策略：用不复权价格自行记分红；挂单遇到该标的休市则顺延，而不是丢弃
    income = getattr(strategy, "DIVIDENDS", False)
    if income and acct.income is None:
        acct.income = 0.0

    cal = market[strategy.CALENDAR]
    days = cal.index[cal.index >= pd.Timestamp(strategy.START)]
    if acct.last_date:
        days = days[days > pd.Timestamp(acct.last_date)]
    if len(days) == 0:
        _write_meta(strategy, folder)
        return 0

    ctx = strategy.prepare(market)
    irx = market["^IRX"].Close.reindex(cal.index).ffill() / 100 / 252
    nav_rows, trade_rows, sig_rows, div_rows = [], [], [], []
    for d in days:
        day = d.date().isoformat()
        first = acct.last_date is None
        prev_nav = acct.nav
        if strategy.CASH_YIELD and not first and acct.cash > 0:
            prev = irx.loc[:d].iloc[:-1]
            acct.cash *= 1 + (prev.iloc[-1] if len(prev) and pd.notna(prev.iloc[-1]) else 0)
        if income and not first:
            div_rows += _book_dividends(acct, market, strategy, pd.Timestamp(acct.last_date), d, day)
        flow = (strategy.CAPITAL if first else 0) + strategy.contribution(d)
        acct.cash += flow
        acct.invested += flow

        orders = acct.pending + strategy.on_open(d, ctx, acct)
        unfilled = []
        for o in orders:
            px = market[o["symbol"]].Open.get(d)
            if px is None or pd.isna(px):
                if income:
                    unfilled.append({**o, "signal_date": o.get("signal_date", day)})
                continue
            t = _fill(acct, o, day, float(px), strategy.FEE, strategy.FRACTIONAL)
            if t:
                trade_rows.append(t)

        value = sum(sh * float(market[s].Close.loc[:d].iloc[-1]) for s, sh in acct.holdings.items())
        acct.nav = acct.cash + value
        base = prev_nav + flow
        acct.twr *= acct.nav / base if base > 0 else 1
        acct.last_date = day

        acct.pending = unfilled
        pending, support = strategy.on_close(d, ctx, acct)
        acct.pending = unfilled + [{**o, "signal_date": day} for o in pending]
        nav_rows.append({"date": day, "cash": _r(acct.cash, 2),
                         "holdings": ";".join(f"{k}={_r(v, 6)}" for k, v in sorted(acct.holdings.items())),
                         "nav": _r(acct.nav, 2), "flow": _r(flow, 2), "invested": _r(acct.invested, 2),
                         "twr": _r(acct.twr, 6)})
        sig_rows.append({"date": day, **support})

    _append_csv(folder / "nav.csv", NAV_COLS, nav_rows)
    _append_csv(folder / "trades.csv", TRADE_COLS, trade_rows)
    _append_csv(folder / "signals.csv", ["date"] + [f["key"] for f in strategy.SUPPORT], sig_rows)
    _append_csv(folder / "dividends.csv", DIV_COLS, div_rows)
    acct.cash, acct.nav, acct.invested = _r(acct.cash, 6), _r(acct.nav, 6), _r(acct.invested, 6)
    state = {k: v for k, v in acct.__dict__.items() if not (k == "income" and v is None)}
    if acct.income is not None:
        state["income"] = _r(acct.income, 6)
    acct_path.write_text(json.dumps(state, ensure_ascii=False, indent=1) + "\n")
    _write_meta(strategy, folder)
    return len(days)


def _write_meta(strategy, folder: Path) -> None:
    meta = {"id": strategy.ID, "name": strategy.NAME, "desc": strategy.DESC, "start": strategy.START,
            "capital": strategy.CAPITAL, "support": strategy.SUPPORT}
    if getattr(strategy, "CURRENCY", None):
        meta["currency"] = strategy.CURRENCY
    text = json.dumps(meta, ensure_ascii=False, indent=1) + "\n"
    path = folder / "meta.json"
    if not path.exists() or path.read_text(encoding="utf-8") != text:
        path.write_text(text, encoding="utf-8")
