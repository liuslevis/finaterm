"""A-share bank dividend DCA backtest.

Annual DCA (first trading day of each year, buy at close) into the top-N banks of a
category, held forever. Dividends are either withdrawn as cash ("cash", the 吃股息 case)
or reinvested at the ex-date close ("reinvest"). Bonus/transfer shares and rights issues
(subscribed with extra contributed cash) are applied on their ex-dates.

Run:  python backtest.py        (data cached under raw/, refreshed when older than 1 day)
"""
from __future__ import annotations

import sys
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
RAW = HERE / "raw"
OUT = HERE / "output"

ANNUAL_AMOUNT = 10_000.0
FEE_RATE = 0.00025  # buy commission; no stamp duty since nothing is sold
RF = 0.02
START_YEARS = list(range(2015, 2026))
TOP_NS = [4, 6]
DATA_START = "20140101"

# Universes ordered by approximate present-day total market cap (static rank).
CATEGORIES: dict[str, list[tuple[str, str]]] = {
    "国有大行": [
        ("601398", "工商银行"), ("601288", "农业银行"), ("601939", "建设银行"),
        ("601988", "中国银行"), ("601658", "邮储银行"), ("601328", "交通银行"),
    ],
    "股份制": [
        ("600036", "招商银行"), ("601166", "兴业银行"), ("601998", "中信银行"),
        ("600000", "浦发银行"), ("000001", "平安银行"), ("600016", "民生银行"),
        ("601818", "光大银行"), ("600015", "华夏银行"), ("601916", "浙商银行"),
    ],
    "头部城商行": [
        ("600919", "江苏银行"), ("002142", "宁波银行"), ("601169", "北京银行"),
        ("601229", "上海银行"), ("601009", "南京银行"), ("600926", "杭州银行"),
        ("601838", "成都银行"), ("601577", "长沙银行"),
    ],
}
NAMES = {c: n for u in CATEGORIES.values() for c, n in u}


# ---------------------------------------------------------------- data
def _sina_symbol(code: str) -> str:
    return ("sh" if code.startswith("6") else "sz") + code


def _cached(path: Path, fetch, max_age_s: float = 86400) -> pd.DataFrame:
    if path.exists() and time.time() - path.stat().st_mtime < max_age_s:
        return pd.read_csv(path, dtype={"code": str})
    last_err = None
    for attempt in range(3):
        try:
            df = fetch()
            break
        except Exception as e:  # network flakiness
            last_err = e
            time.sleep(2 * (attempt + 1))
    else:
        if path.exists():
            print(f"  ! refresh failed ({last_err}); using stale {path.name}", file=sys.stderr)
            return pd.read_csv(path, dtype={"code": str})
        raise RuntimeError(f"fetch failed for {path.name}: {last_err}")
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(path, index=False)
    return df


def load_prices(code: str) -> pd.Series:
    import akshare as ak

    def fetch():
        end = pd.Timestamp.today().strftime("%Y%m%d")
        df = ak.stock_zh_a_daily(symbol=_sina_symbol(code), start_date=DATA_START, end_date=end, adjust="")
        return df[["date", "close"]]

    df = _cached(RAW / f"{code}_price.csv", fetch)
    return pd.Series(df["close"].values, index=pd.to_datetime(df["date"]), name=code).sort_index()


def load_dividends(code: str) -> pd.DataFrame:
    """Implemented cash dividends / bonus shares: columns ex_date, cash10, bonus10 (per 10 shares)."""
    import akshare as ak

    def fetch():
        d = ak.stock_history_dividend_detail(symbol=code, indicator="分红")
        # columns by position: 公告日期, 送股, 转增, 派息, 进度, 除权除息日, 股权登记日, 红股上市日
        out = pd.DataFrame({
            "ex_date": pd.to_datetime(d.iloc[:, 5], errors="coerce"),
            "bonus10": pd.to_numeric(d.iloc[:, 1], errors="coerce").fillna(0)
                       + pd.to_numeric(d.iloc[:, 2], errors="coerce").fillna(0),
            "cash10": pd.to_numeric(d.iloc[:, 3], errors="coerce").fillna(0),
            "status": d.iloc[:, 4].astype(str),
        })
        out = out[(out["status"] == "实施") & out["ex_date"].notna()]
        return out.drop(columns="status")

    df = _cached(RAW / f"{code}_div.csv", fetch)
    df["ex_date"] = pd.to_datetime(df["ex_date"])
    return df[(df["cash10"] > 0) | (df["bonus10"] > 0)].sort_values("ex_date").reset_index(drop=True)


def load_rights(code: str) -> pd.DataFrame:
    """Rights issues: columns ex_date, ratio10 (shares per 10), price."""
    import akshare as ak

    def fetch():
        d = ak.stock_history_dividend_detail(symbol=code, indicator="配股")
        if d is None or d.empty:
            return pd.DataFrame(columns=["ex_date", "ratio10", "price"])
        # columns by position: 公告日期, 配股方案, 配股价格, 基准股本, 除权日, 股权登记日, ...
        out = pd.DataFrame({
            "ex_date": pd.to_datetime(d.iloc[:, 4], errors="coerce"),
            "ratio10": pd.to_numeric(d.iloc[:, 1], errors="coerce"),
            "price": pd.to_numeric(d.iloc[:, 2], errors="coerce"),
        })
        return out.dropna()

    df = _cached(RAW / f"{code}_rights.csv", fetch)
    df["ex_date"] = pd.to_datetime(df["ex_date"])
    return df.sort_values("ex_date").reset_index(drop=True)


def load_benchmark() -> tuple[pd.Series, str]:
    """CSI 300 total-return index (H00300) if available, else the price index."""
    import akshare as ak

    end = pd.Timestamp.today().strftime("%Y%m%d")
    try:
        df = _cached(RAW / "H00300.csv", lambda: ak.stock_zh_index_hist_csindex(
            symbol="H00300", start_date=DATA_START, end_date=end)[["日期", "收盘"]].set_axis(["date", "close"], axis=1))
        if len(df) > 1000:
            return pd.Series(df["close"].values, index=pd.to_datetime(df["date"])).sort_index(), "沪深300全收益"
    except Exception as e:
        print(f"  ! H00300 unavailable ({e}); falling back to price index", file=sys.stderr)
    df = _cached(RAW / "000300.csv", lambda: ak.stock_zh_index_daily(symbol="sh000300")[["date", "close"]])
    return pd.Series(df["close"].values, index=pd.to_datetime(df["date"])).sort_index(), "沪深300价格"


# ---------------------------------------------------------------- simulation
@dataclass
class Market:
    calendar: pd.DatetimeIndex
    close: pd.DataFrame          # forward-filled unadjusted close, NaN before listing
    listed: pd.DataFrame         # bool, actually traded on/before that day
    events: dict                 # date -> list[(code, kind, a, b)]
    ttm_cash: pd.DataFrame       # trailing 365d cash dividend per share


def build_market(codes: list[str], prices: dict, divs: dict, rights: dict, calendar: pd.DatetimeIndex) -> Market:
    close = pd.DataFrame({c: prices[c] for c in codes}).reindex(calendar)
    listed = close.notna().cummax()
    close = close.ffill()

    def snap(d):  # ex-dates falling on non-trading days apply on the next trading day
        if d < calendar[0]:
            return None
        i = calendar.searchsorted(d)
        return calendar[i] if i < len(calendar) else None

    events: dict = {}
    ttm = pd.DataFrame(0.0, index=calendar, columns=codes)
    for c in codes:
        per_share = pd.Series(0.0, index=calendar)
        for r in divs[c].itertuples():
            d = snap(r.ex_date)
            if d is None:
                continue
            events.setdefault(d, []).append((c, "div", r.cash10 / 10, r.bonus10 / 10))
            per_share[d] += r.cash10 / 10
        for r in rights[c].itertuples():
            d = snap(r.ex_date)
            if d is not None:
                events.setdefault(d, []).append((c, "rights", r.ratio10 / 10, r.price))
        ttm[c] = per_share.rolling("365D").sum()
    return Market(calendar, close, listed, events, ttm)


def select(market: Market, universe: list[str], day, n: int, rank: str) -> list[str]:
    avail = [c for c in universe if market.listed.at[day, c]]
    if rank == "mcap":  # static rank: top-n names, buy those already listed
        return [c for c in universe[:n] if c in avail]
    yld = {c: market.ttm_cash.at[day, c] / market.close.at[day, c] for c in avail}
    return sorted(avail, key=lambda c: -yld[c])[:n]


def simulate(market: Market, universe: list[str], start_year: int, n: int, rank: str, mode: str) -> dict:
    cal = market.calendar[market.calendar >= pd.Timestamp(f"{start_year}-01-01")]
    buy_days = set(pd.Series(cal, index=cal).groupby(cal.year).first())
    px = market.close.loc[cal]
    shares = dict.fromkeys(universe, 0.0)
    values, inflows, divs_out = [], [], []
    flows = []  # (date, amount) investor perspective: contributions negative
    holdings_log = []
    for day in cal:
        contrib, div_cash = 0.0, 0.0
        for code, kind, a, b in market.events.get(day, []):
            if code not in shares or shares[code] <= 0:
                continue
            if kind == "div":
                cash = shares[code] * a
                shares[code] *= 1 + b
                if mode == "reinvest":
                    shares[code] += cash * (1 - FEE_RATE) / px.at[day, code]
                else:
                    div_cash += cash
            else:  # rights issue: subscribe fully with new money
                new = shares[code] * a
                contrib += new * b
                shares[code] += new
        if day in buy_days:
            picks = select(market, universe, day, n, rank)
            if picks:
                each = ANNUAL_AMOUNT / len(picks)
                for c in picks:
                    shares[c] += each * (1 - FEE_RATE) / px.at[day, c]
                contrib += ANNUAL_AMOUNT
                holdings_log.append((day.year, ",".join(NAMES[c] for c in picks)))
        v = sum(s * px.at[day, c] for c, s in shares.items() if s)
        values.append(v)
        inflows.append(contrib)
        divs_out.append(div_cash)
        if contrib:
            flows.append((day, -contrib))
        if div_cash:
            flows.append((day, div_cash))
    s = pd.DataFrame({"value": values, "contrib": inflows, "div": divs_out}, index=cal)
    return {"series": s, "flows": flows, "picks": holdings_log}


def simulate_benchmark(index: pd.Series, start_year: int) -> dict:
    idx = index[index.index >= pd.Timestamp(f"{start_year}-01-01")]
    buy_days = set(pd.Series(idx.index, index=idx.index).groupby(idx.index.year).first())
    units, rows, flows = 0.0, [], []
    for day, p in idx.items():
        c = 0.0
        if day in buy_days:
            units += ANNUAL_AMOUNT * (1 - FEE_RATE) / p
            c = ANNUAL_AMOUNT
            flows.append((day, -c))
        rows.append((units * p, c, 0.0))
    s = pd.DataFrame(rows, columns=["value", "contrib", "div"], index=idx.index)
    return {"series": s, "flows": flows, "picks": []}


# ---------------------------------------------------------------- metrics
def xirr(flows: list[tuple]) -> float:
    if not flows:
        return float("nan")
    t0 = flows[0][0]
    t = np.array([(d - t0).days / 365.25 for d, _ in flows])
    a = np.array([x for _, x in flows])

    def npv(r):
        return float(np.sum(a / (1 + r) ** t))

    lo, hi = -0.99, 10.0
    if npv(lo) * npv(hi) > 0:
        return float("nan")
    for _ in range(200):
        mid = (lo + hi) / 2
        if npv(lo) * npv(mid) <= 0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2


def twr_nav(s: pd.DataFrame) -> pd.Series:
    prev = s["value"].shift(1)
    r = (s["value"] + s["div"] - s["contrib"]) / prev - 1
    r[prev <= 0] = 0.0
    return (1 + r.fillna(0)).cumprod()


def max_drawdown(nav: pd.Series) -> tuple[float, pd.Timestamp, int]:
    peak = nav.cummax()
    dd = nav / peak - 1
    trough = dd.idxmin()
    # longest underwater spell in calendar days (still underwater at end counts too)
    under = dd < -1e-9
    longest, start = 0, None
    for d, u in under.items():
        if u and start is None:
            start = d
        elif not u and start is not None:
            longest = max(longest, (d - start).days)
            start = None
    if start is not None:
        longest = max(longest, (nav.index[-1] - start).days)
    return float(dd.min()), trough, longest


def metrics(res: dict) -> dict:
    s = res["series"]
    end = s.index[-1]
    invested = s["contrib"].sum()
    divs = s["div"].sum()
    final = s["value"].iloc[-1]
    nav = twr_nav(s)
    yrs = (end - s.index[0]).days / 365.25
    daily = nav.pct_change().dropna()
    vol = daily.std() * np.sqrt(244)
    cagr = nav.iloc[-1] ** (1 / yrs) - 1 if yrs > 0 else float("nan")
    downside = daily[daily < 0].std() * np.sqrt(244)
    mdd, trough, under_days = max_drawdown(nav)
    total_days = (end - s.index[0]).days
    cum_in = s["contrib"].cumsum()
    pnl_ratio = (s["value"] + s["div"].cumsum()) / cum_in - 1  # account P&L vs cost incl. cash dividends taken
    yearly = nav.groupby(nav.index.year).last()
    yearly_ret = yearly / yearly.shift(1).fillna(1.0) - 1
    div_by_year = s["div"].groupby(s.index.year).sum()
    inv_by_year = cum_in.groupby(cum_in.index.year).last()
    # yield on cost: dividends paid in a year / cumulative principal at year end (cash mode only)
    yoc = (div_by_year / inv_by_year).replace(0, np.nan)
    flows = res["flows"] + [(end, final)]
    return {
        "invested": invested,
        "final_value": final,
        "cash_dividends": divs,
        "profit": final + divs - invested,
        "moic": (final + divs) / invested,
        "xirr": xirr(flows),
        "twr_cagr": cagr,
        "vol": vol,
        "sharpe": (cagr - RF) / vol if vol else np.nan,
        "sortino": (cagr - RF) / downside if downside else np.nan,
        "max_dd": mdd,
        "max_dd_date": trough.date(),
        "longest_underwater_days": under_days,
        "longest_underwater_pct": under_days / total_days if total_days > 0 else 0.0,
        "calmar": cagr / -mdd if mdd < 0 else np.nan,
        "worst_pnl_vs_cost": float(pnl_ratio.min()),
        "worst_year": float(yearly_ret.min()),
        "pct_years_positive": float((yearly_ret > 0).mean()),
        "avg_yoc": float(yoc.iloc[1:-1].mean()) if len(yoc) > 2 else float(yoc.mean()),
        "_yearly": yearly_ret,
        "_nav": nav,
    }


# ---------------------------------------------------------------- report
def pct(x, d=1):
    return "" if pd.isna(x) else f"{x * 100:.{d}f}%"


def pivot_md(df: pd.DataFrame, col: str, fmt) -> str:
    p = df.pivot_table(index="start", columns="strategy", values=col, aggfunc="first")
    order = [c for c in df["strategy"].drop_duplicates() if c in p.columns]
    p = p[order]
    head = "| 起始 | " + " | ".join(order) + " |\n|---|" + "---|" * len(order) + "\n"
    body = "".join(f"| {i} | " + " | ".join(fmt(v) for v in row) + " |\n" for i, row in p.iterrows())
    return head + body


def main() -> None:
    OUT.mkdir(exist_ok=True)
    codes = [c for u in CATEGORIES.values() for c, _ in u]
    print("loading data ...")
    prices, divs, rights = {}, {}, {}
    for c in codes:
        prices[c], divs[c], rights[c] = load_prices(c), load_dividends(c), load_rights(c)
    bench, bench_name = load_benchmark()
    calendar = bench.index[bench.index >= pd.Timestamp(DATA_START)]  # 2014 kept as TTM-yield warmup
    last = min(calendar[-1], min(p.index[-1] for p in prices.values()))
    calendar = calendar[calendar <= last]
    market = build_market(codes, prices, divs, rights, calendar)

    sanity_check(market, prices)

    rows, yearly_rows, picks_rows = [], [], []
    for cat, uni in CATEGORIES.items():
        ucodes = [c for c, _ in uni]
        for rank in ["mcap", "yield"]:
            for n in TOP_NS:
                strat = f"{cat}-{'市值' if rank == 'mcap' else '股息率'}Top{n}"
                for y in START_YEARS:
                    for mode in ["cash", "reinvest"]:
                        res = simulate(market, ucodes, y, n, rank, mode)
                        m = metrics(res)
                        rows.append({"category": cat, "rank": rank, "top_n": n, "start": y,
                                     "mode": mode, "strategy": strat, **m})
                        if mode == "cash":
                            for yr, r in m["_yearly"].items():
                                yearly_rows.append({"strategy": strat, "start": y, "year": yr, "twr": r})
                            if y == START_YEARS[0]:
                                picks_rows += [{"strategy": strat, "year": yr, "picks": p} for yr, p in res["picks"]]
    for y in START_YEARS:
        m = metrics(simulate_benchmark(bench.loc[calendar], y))
        for mode in ["cash", "reinvest"]:
            rows.append({"category": "基准", "rank": "-", "top_n": 0, "start": y, "mode": mode,
                         "strategy": bench_name, **m})
        for yr, r in m["_yearly"].items():
            yearly_rows.append({"strategy": bench_name, "start": y, "year": yr, "twr": r})

    df = pd.DataFrame(rows)
    public = df.drop(columns=[c for c in df.columns if c.startswith("_")])
    public.to_csv(OUT / "summary.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(yearly_rows).to_csv(OUT / "yearly_returns.csv", index=False, encoding="utf-8-sig")
    pd.DataFrame(picks_rows).to_csv(OUT / "picks.csv", index=False, encoding="utf-8-sig")
    write_report(df, calendar, bench_name, pd.DataFrame(picks_rows))
    print(f"done -> {OUT}")


def sanity_check(market: Market, prices: dict) -> None:
    """Reinvest-mode single-stock total return should track Sina hfq (back-adjusted) prices."""
    import akshare as ak

    code = "601398"
    try:
        hfq = _cached(RAW / f"{code}_hfq.csv", lambda: ak.stock_zh_a_daily(
            symbol=_sina_symbol(code), start_date=DATA_START,
            end_date=pd.Timestamp.today().strftime("%Y%m%d"), adjust="hfq")[["date", "close"]])
    except Exception as e:
        print(f"  ! sanity check skipped: {e}")
        return
    h = pd.Series(hfq["close"].values, index=pd.to_datetime(hfq["date"])).reindex(market.calendar).ffill()
    res = simulate(market, [code], 2015, 1, "mcap", "reinvest")
    s = res["series"]
    s = s[s.index.year == 2015]  # single contribution, so value ratio == total return
    ours = s["value"].iloc[-1] / (ANNUAL_AMOUNT * (1 - FEE_RATE))
    ref = h.loc[s.index[-1]] / h.loc[s.index[0]]
    print(f"sanity {code} 2015 total return: ours={ours - 1:.4f} hfq={ref - 1:.4f}")


def write_report(df: pd.DataFrame, calendar, bench_name: str, picks: pd.DataFrame) -> None:
    cash = df[df["mode"] == "cash"]
    rein = df[df["mode"] == "reinvest"]
    L = []
    L.append("# A股银行股息定投回测\n")
    L.append(f"数据区间 {calendar[calendar.year >= START_YEARS[0]][0].date()} ~ {calendar[-1].date()}；每年首个交易日收盘买入 {ANNUAL_AMOUNT:,.0f} 元，"
             f"等权分到当年入选的 N 只，持有到期末不卖出；佣金 {FEE_RATE:.3%}。基准：同节奏定投 {bench_name}。\n")
    L.append("- **市值TopN**：按当前总市值静态排名取前 N（未上市的跳过，存在前视偏差）。")
    L.append("- **股息率TopN**：每次买入日按过去 365 天已实施派息 / 当日股价排名取前 N（无前视）。国有大行只有 6 家，Top6 两种排名相同。")
    L.append("- **cash（吃股息）**：分红到账即取出作为现金收入；**reinvest**：除息日收盘再投入同一股票。")
    L.append("- 送转股、配股（全额认购，认购款计入投入本金）在除权日处理。持股>1年股息免税，长期持有下税负≈0。\n")

    def section(title, data, col, fmt):
        L.append(f"### {title}\n")
        L.append(pivot_md(data, col, fmt))

    L.append("## 一、吃股息模式（分红取现）\n")
    section("XIRR（资金加权年化，含已取出的股息）", cash, "xirr", pct)
    section("TWR CAGR（时间加权年化，剔除定投资金进出影响）", cash, "twr_cagr", pct)
    section("最大回撤（时间加权净值）", cash, "max_dd", pct)
    section("最差浮亏（(市值+累计已收股息)/累计本金-1 的最小值）", cash, "worst_pnl_vs_cost", pct)
    section("年均股息/成本（当年收到股息 ÷ 年末累计本金，不含首尾年）", cash, "avg_yoc", lambda v: pct(v, 2))
    section("累计股息 / 累计本金", cash.assign(dr=cash["cash_dividends"] / cash["invested"]), "dr", pct)
    section("夏普（rf=2%）", cash, "sharpe", lambda v: "" if pd.isna(v) else f"{v:.2f}")
    section("最长水下期占比（最长连续水下日历天数 ÷ 回测总日历天数）",
            cash, "longest_underwater_pct", pct)

    L.append("## 二、股息再投资模式\n")
    section("XIRR", rein, "xirr", pct)
    section("TWR CAGR", rein, "twr_cagr", pct)
    section("最大回撤", rein, "max_dd", pct)
    section("MOIC（期末市值/累计本金）", rein, "moic", lambda v: f"{v:.2f}x")

    L.append("## 三、2015 起投 · 完整指标（吃股息）\n")
    cols = ["strategy", "invested", "final_value", "cash_dividends", "profit", "xirr", "twr_cagr", "vol",
            "sharpe", "sortino", "max_dd", "max_dd_date", "calmar", "worst_pnl_vs_cost", "worst_year",
            "pct_years_positive", "avg_yoc"]
    t = cash[cash["start"] == 2015][cols]
    L.append("| " + " | ".join(cols) + " |\n|" + "---|" * len(cols))
    for r in t.itertuples(index=False):
        vals = []
        for c, v in zip(cols, r):
            if c in ("invested", "final_value", "cash_dividends", "profit"):
                vals.append(f"{v:,.0f}")
            elif c in ("sharpe", "sortino", "calmar"):
                vals.append("" if pd.isna(v) else f"{v:.2f}")
            elif c in ("strategy", "max_dd_date"):
                vals.append(str(v))
            else:
                vals.append(pct(v))
        L.append("| " + " | ".join(vals) + " |")
    L.append("")

    def rank_table(data, prefix=""):
        g = data.groupby("strategy").agg(xirr=("xirr", "mean"), twr=("twr_cagr", "mean"), max_dd=("max_dd", "mean"),
                                         worst_pnl=("worst_pnl_vs_cost", "mean"), yoc=("avg_yoc", "mean"),
                                         calmar=("calmar", "mean")).sort_values("calmar", ascending=False)
        hdr = ["XIRR", "TWR CAGR", "最大回撤", "最差浮亏", "股息/成本", "Calmar"]
        L.append("| 策略 | " + " | ".join(prefix + h for h in hdr) + " |\n|---|" + "---|" * len(hdr))
        for s_, r in g.iterrows():
            cal_ = "" if pd.isna(r.calmar) else f"{r.calmar:.2f}"
            L.append(f"| {s_} | {pct(r.xirr)} | {pct(r.twr)} | {pct(r.max_dd)} | {pct(r.worst_pnl)} | {pct(r.yoc, 2)} | {cal_} |")
        L.append("")

    L.append("## 四、低回撤 + 高股息综合排名（吃股息，全部起投年份取平均）\n")
    rank_table(cash, "平均")
    for y in (2015, 2020, 2024):
        L.append(f"### {y} 起投至今（吃股息）\n")
        rank_table(cash[cash["start"] == y])

    robust = cash[cash["strategy"] == "国有大行-股息率Top4"]
    oldest = robust.loc[robust["start"].idxmin()]
    L.append("## 五、结论（避免过拟合）\n")
    L.append(
        "**稳健首选：国有大行-股息率Top4（吃股息）。** "
        "该策略每年只使用买入日前 365 天已实施派息和当日价格选股，没有使用未来信息；"
        f"全部起投年份平均 XIRR 为 {pct(robust['xirr'].mean())}，平均 TWR CAGR 为 "
        f"{pct(robust['twr_cagr'].mean())}，平均最大回撤为 {pct(robust['max_dd'].mean())}。"
    )
    L.append(
        f"最长样本（{int(oldest['start'])} 起投）XIRR 为 {pct(oldest['xirr'])}，"
        f"最大回撤为 {pct(oldest['max_dd'])}。若更重视分散和减少选股参数，可选择"
        "**国有大行Top6**，以略低收益换取覆盖全部国有大行。"
    )
    L.append(
        "不把国有大行-市值Top4作为主结论：当前实现使用现今大致市值的静态排序回测历史，"
        "存在前视和幸存者偏差。所有起投年份也共享同一段历史，不能视为相互独立的样本；"
        "结果尚未经过真正样本外验证，且近期银行股强势可能抬高收益。\n"
    )

    L.append("## 六、股息率TopN 每年入选（2015 起投）\n")
    for s_, grp in picks[picks["strategy"].str.contains("股息率")].groupby("strategy", sort=False):
        L.append(f"**{s_}**: " + "；".join(f"{y}: {p}" for y, p in zip(grp["year"], grp["picks"])) + "\n")

    (OUT / "REPORT.md").write_text("\n".join(L), encoding="utf-8")


if __name__ == "__main__":
    main()
