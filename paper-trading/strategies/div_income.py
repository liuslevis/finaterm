"""长期收息组合（人民币计价）：A 股国有大行 50% · 港股 20% · SCHD 30%。

首日开盘按目标权重一次性买入；除息日按开盘前持股入账税后分红（A 股长期持有免税、港股通 20%、美股 10%），
现金满 REINVEST_MIN 后在下一开盘买入最低配的标的；每年第一个交易日收盘出信号，次日开盘再平衡回目标权重。
价格不复权、按当日汇率换算人民币；整股成交（未按每手股数取整）；分红按除息日入账（实际派息日更晚）。
"""
from __future__ import annotations

import math

import pandas as pd

ID = "div-income"
NAME = "长期收息组合"
DESC = "A股国有大行50% · 港股中移动/建行/工行20% · SCHD 30% · 税后分红再投资 · 每年初再平衡（人民币计价）"
START = "2026-09-10"
CAPITAL = 1_000_000
CURRENCY = "¥"
CALENDAR = "SCHD"
FEE = 0.001
FRACTIONAL = False
CASH_YIELD = False
DIVIDENDS = True
REINVEST_MIN = 5_000

BANK = 0.50 / 6
WEIGHTS = {
    "601398.SS": BANK, "601939.SS": BANK, "601288.SS": BANK,
    "601988.SS": BANK, "601328.SS": BANK, "601658.SS": BANK,
    "0941.HK": 0.10, "0939.HK": 0.05, "1398.HK": 0.05,
    "SCHD": 0.30,
}
NAMES = {
    "601398.SS": "工商银行", "601939.SS": "建设银行", "601288.SS": "农业银行", "601988.SS": "中国银行",
    "601328.SS": "交通银行", "601658.SS": "邮储银行", "0941.HK": "中国移动", "0939.HK": "建设银行H",
    "1398.HK": "工商银行H", "SCHD": "SCHD",
}
GROUPS = {"a_banks": [s for s in WEIGHTS if s.endswith(".SS")],
          "hk": [s for s in WEIGHTS if s.endswith(".HK")], "us": ["SCHD"]}
FX = {"0941.HK": "HKDCNY=X", "0939.HK": "HKDCNY=X", "1398.HK": "HKDCNY=X", "SCHD": "CNY=X"}
DIV_TAX = {"0941.HK": 0.20, "0939.HK": 0.20, "1398.HK": 0.20, "SCHD": 0.10}
UNADJUSTED = list(WEIGHTS)
DATA = list(WEIGHTS) + ["^IRX"]
NEED_GPR = False

SUPPORT = [
    {"key": "nav", "label": "组合市值", "fmt": "usd"},
    {"key": "income", "label": "累计税后分红", "fmt": "usd"},
    {"key": "income_pct", "label": "累计分红 / 本金", "fmt": "pct2"},
    {"key": "ttm_yield", "label": "组合税后股息率（持仓 × 近12月每股分红）", "fmt": "pct2"},
    {"key": "w_a_banks", "label": "A股大行占比（目标 50%）", "fmt": "pct1"},
    {"key": "w_hk", "label": "港股占比（目标 20%）", "fmt": "pct1"},
    {"key": "w_us", "label": "SCHD 占比（目标 30%）", "fmt": "pct1"},
    {"key": "cash", "label": "现金", "fmt": "usd"},
    {"key": "next_rebalance", "label": "下次再平衡", "fmt": "text"},
]


def prepare(market) -> dict:
    return {"frames": {s: market[s] for s in WEIGHTS}, "calendar": market[CALENDAR].index}


def contribution(day) -> float:
    return 0.0


def on_open(day, ctx, acct) -> list[dict]:
    if acct.last_date is not None:
        return []
    return [{"symbol": s, "side": "buy", "amount": CAPITAL * w, "reason": f"建仓 {NAMES[s]} {w:.1%}"}
            for s, w in WEIGHTS.items()]


def _close(ctx, sym, day) -> float:
    return float(ctx["frames"][sym].Close.loc[:day].iloc[-1])


def _rebalance(values: dict, nav: float, closes: dict) -> list[dict]:
    sells, buys = [], []
    for s, w in WEIGHTS.items():
        diff = w * nav - values[s]
        if diff < 0:
            shares = math.floor(-diff / closes[s])
            if shares > 0:
                sells.append({"symbol": s, "side": "sell", "shares": shares, "reason": f"年度再平衡 {NAMES[s]} 回 {w:.1%}"})
        elif diff > 0:
            buys.append({"symbol": s, "side": "buy", "amount": diff, "reason": f"年度再平衡 {NAMES[s]} 回 {w:.1%}"})
    return sells + buys


def _reinvest(values: dict, nav: float, cash: float) -> list[dict]:
    gaps = {s: max(0.0, w * nav - values[s]) for s, w in WEIGHTS.items()}
    total = sum(gaps.values())
    alloc = {s: g / total for s, g in gaps.items()} if total > 0 else dict(WEIGHTS)
    return [{"symbol": s, "side": "buy", "amount": cash * a, "reason": f"分红再投资 {NAMES[s]}"}
            for s, a in sorted(alloc.items(), key=lambda kv: -kv[1]) if a > 0]


def on_close(day, ctx, acct):
    closes = {s: _close(ctx, s, day) for s in WEIGHTS}
    values = {s: acct.shares(s) * closes[s] for s in WEIGHTS}
    nav = acct.nav
    cal = ctx["calendar"]
    prev = cal[cal < day]
    new_year = bool(acct.holdings) and len(prev) > 0 and prev[-1].year < day.year
    orders = []
    if not acct.pending:
        if new_year:
            orders = _rebalance(values, nav, closes)
        elif acct.cash >= REINVEST_MIN:
            orders = _reinvest(values, nav, acct.cash)

    ttm = 0.0
    for s in WEIGHTS:
        f = ctx["frames"][s]
        div = f.Dividends[(f.index > day - pd.Timedelta(days=365)) & (f.index <= day)].fillna(0).sum()
        ttm += acct.shares(s) * float(div) * (1 - DIV_TAX.get(s, 0.0))
    group_w = {k: sum(values[s] for s in syms) / nav if nav else None for k, syms in GROUPS.items()}
    return orders, {
        "nav": round(nav, 2), "income": round(acct.income or 0.0, 2),
        "income_pct": round((acct.income or 0.0) / CAPITAL, 5),
        "ttm_yield": round(ttm / nav, 5) if nav else None,
        "w_a_banks": round(group_w["a_banks"], 4) if nav else None,
        "w_hk": round(group_w["hk"], 4) if nav else None,
        "w_us": round(group_w["us"], 4) if nav else None,
        "cash": round(acct.cash, 2),
        "next_rebalance": f"{day.year + 1}-01 首个交易日收盘",
    }
