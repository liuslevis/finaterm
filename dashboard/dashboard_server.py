import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
import hmac
import html
import json
import math
import mimetypes
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import truststore

truststore.inject_into_ssl()

import akshare as ak


mimetypes.add_type("text/javascript", ".js")
mimetypes.add_type("application/manifest+json", ".webmanifest")

ROOT = Path(__file__).resolve().parent
INDEX = ROOT / "index.html"
FINANCE_ROOT = Path(os.getenv("FINANCE_DATA_ROOT", ROOT.parent))
FUTU_ROOT = Path(os.getenv("FUTU_OPEND_ROOT", FINANCE_ROOT / "FutuOpenD"))
USDATA_ROOT = Path(os.getenv("USDATA_ROOT", FINANCE_ROOT / "usdata"))
IS_WINDOWS = os.name == "nt"


def venv_python(root: Path) -> Path:
    """Interpreter inside a uv/venv directory, for Windows and POSIX layouts."""
    if IS_WINDOWS:
        return root / ".venv" / "Scripts" / "python.exe"
    return root / ".venv" / "bin" / "python"


FUTU_PYTHON = venv_python(FUTU_ROOT)
FUTU_KLINE = FUTU_ROOT / "skills" / "futuapi" / "scripts" / "quote" / "get_kline.py"
FUTU_APPDATA = FUTU_ROOT / ".venv" / ".futu-appdata"
USDATA_PYTHON = venv_python(USDATA_ROOT)
USDATA_BRIDGE = ROOT / "usdata_mcp_bridge.py"
SERVER_ID = "finance-dashboard-uv-v2"
SHUTDOWN_TOKEN = os.getenv("FINANCE_DASHBOARD_SHUTDOWN_TOKEN", "")
ALLOWED_HOSTS = {
    "query1.finance.yahoo.com",
    "economic-calendar.tradingview.com",
}
DEFAULT_HEADERS = {
    "Accept": "application/json,text/csv,text/plain,*/*",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) FinanceDashboard/2.0",
}
CACHE: dict[str, tuple[float, bytes, str]] = {}
CACHE_LOCK = threading.Lock()
SERVER_CACHE_TTL = 7 * 24 * 3600
# Crypto quotes are not part of the account's Futu permission set, so BTC-USD always
# comes from Yahoo Finance and is intentionally absent here.
FUTU_ASSETS = {
    "spy": ("US.SPY", "America/New_York"),
    "qqq": ("US.QQQ", "America/New_York"),
    "aapl": ("US.AAPL", "America/New_York"),
    "msft": ("US.MSFT", "America/New_York"),
    "nvda": ("US.NVDA", "America/New_York"),
    "tsla": ("US.TSLA", "America/New_York"),
    "meta": ("US.META", "America/New_York"),
    "amzn": ("US.AMZN", "America/New_York"),
    "ebay": ("US.EBAY", "America/New_York"),
    "googl": ("US.GOOGL", "America/New_York"),
    "soxl": ("US.SOXL", "America/New_York"),
    "soxx": ("US.SOXX", "America/New_York"),
    "intc": ("US.INTC", "America/New_York"),
    "hsi": ("HK.800000", "Asia/Hong_Kong"),
    "nikkei": ("JP..N225", "Asia/Tokyo"),
}
FUTU_RANGES = {
    "1d": (timedelta(days=10), "5m"),
    "1mo": (timedelta(days=40), "1d"),
    "6mo": (timedelta(days=190), "1d"),
    "1y": (timedelta(days=370), "1d"),
    "5y": (timedelta(days=365 * 5 + 5), "1d"),
    "10y": (timedelta(days=365 * 10 + 10), "1d"),
    "20y": (timedelta(days=365 * 20 + 20), "1d"),
}


def fetch_upstream(url: str) -> tuple[bytes, str]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS:
        raise ValueError("Data source is not allowed")

    now = time.monotonic()
    with CACHE_LOCK:
        cached = CACHE.get(url)
        if cached and now - cached[0] < SERVER_CACHE_TTL:
            return cached[1], cached[2]

    headers = dict(DEFAULT_HEADERS)
    if parsed.hostname == "economic-calendar.tradingview.com":
        headers["Origin"] = "https://www.tradingview.com"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=60) as response:
        body = response.read()
        content_type = response.headers.get_content_type()
        charset = response.headers.get_content_charset()
        if charset:
            content_type = f"{content_type}; charset={charset}"

    with CACHE_LOCK:
        CACHE[url] = (now, body, content_type)
    return body, content_type


def extract_json_object(output: str) -> dict:
    for line in reversed(output.splitlines()):
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    raise RuntimeError("Data source did not return JSON")


def cached_json(key: str, loader) -> bytes:
    now = time.monotonic()
    with CACHE_LOCK:
        cached = CACHE.get(key)
        if cached and now - cached[0] < SERVER_CACHE_TTL:
            return cached[1]
    body = json.dumps(loader(), ensure_ascii=False).encode("utf-8")
    with CACHE_LOCK:
        CACHE[key] = (now, body, "application/json; charset=utf-8")
    return body


def clear_cache() -> int:
    with CACHE_LOCK:
        cleared = len(CACHE)
        CACHE.clear()
    return cleared


def fetch_futu(asset_key: str, range_key: str) -> dict:
    if asset_key not in FUTU_ASSETS or range_key not in FUTU_RANGES:
        raise ValueError("Unsupported Futu asset or range")
    if not FUTU_PYTHON.is_file() or not FUTU_KLINE.is_file():
        raise RuntimeError(
            f"FutuOpenD client environment is not installed; run `uv sync` in {FUTU_ROOT}"
        )

    code, timezone_name = FUTU_ASSETS[asset_key]
    duration, ktype = FUTU_RANGES[range_key]
    end = datetime.now()
    start = end - duration
    command = [
        str(FUTU_PYTHON),
        str(FUTU_KLINE),
        code,
        "--ktype",
        ktype,
        "--start",
        start.date().isoformat(),
        "--end",
        end.date().isoformat(),
        "--num",
        "1000",
        "--max-page",
        "5",
        "--json",
    ]
    result = subprocess.run(
        command,
        cwd=FUTU_ROOT,
        env={**os.environ, "APPDATA": str(FUTU_APPDATA)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )
    payload = extract_json_object(result.stdout)
    if result.returncode or payload.get("error"):
        raise RuntimeError(payload.get("error") or "FutuOpenD request failed")

    timezone = ZoneInfo(timezone_name)
    rows = []
    for row in payload.get("data", []):
        local_time = datetime.strptime(row["time"], "%Y-%m-%d %H:%M:%S")
        rows.append(
            {
                "time": int(local_time.replace(tzinfo=timezone).timestamp() * 1000),
                "open": row.get("open"),
                "high": row.get("high"),
                "low": row.get("low"),
                "close": row.get("close"),
                "volume": row.get("volume"),
            }
        )
    if not rows:
        raise RuntimeError(f"FutuOpenD returned no data for {code}")
    return {"provider": "futu-opend", "asset": asset_key, "code": code, "rows": rows}


def fetch_usdata() -> dict:
    if not USDATA_PYTHON.is_file() or not USDATA_BRIDGE.is_file():
        raise RuntimeError(
            f"usdata MCP client environment is not installed; run `uv sync` in {USDATA_ROOT}"
        )
    result = subprocess.run(
        [
            str(USDATA_PYTHON),
            str(USDATA_BRIDGE),
            "--server-root",
            str(USDATA_ROOT),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        check=False,
    )
    payload = extract_json_object(result.stdout)
    if result.returncode or payload.get("error"):
        raise RuntimeError(payload.get("error") or "usdata MCP request failed")
    return payload


AKSHARE_INDEX_SYMBOLS = {"sh000300"}
AKSHARE_RANGE_DAYS = {
    "1d": 10,
    "1mo": 40,
    "6mo": 190,
    "1y": 370,
    "5y": 365 * 5 + 5,
    "10y": 365 * 10 + 10,
    "20y": 365 * 20 + 20,
}


def fetch_akshare_index(symbol: str, range_key: str) -> dict:
    if symbol not in AKSHARE_INDEX_SYMBOLS or range_key not in AKSHARE_RANGE_DAYS:
        raise ValueError("Unsupported AKShare index or range")

    end = datetime.now()
    start = end - timedelta(days=AKSHARE_RANGE_DAYS[range_key])
    frame = ak.stock_zh_index_daily_tx(
        symbol=symbol,
        start_date=start.strftime("%Y%m%d"),
        end_date=end.strftime("%Y%m%d"),
    )
    timezone = ZoneInfo("Asia/Shanghai")
    rows = [
        {
            "time": int(
                datetime.combine(item.date, datetime.min.time())
                .replace(tzinfo=timezone)
                .timestamp()
                * 1000
            ),
            "open": float(item.open),
            "close": float(item.close),
            "high": float(item.high),
            "low": float(item.low),
            "volume": float(item.amount),
        }
        for item in frame.itertuples(index=False)
    ]
    if not rows:
        raise RuntimeError(f"AKShare returned no data for {symbol}")
    return {"provider": "akshare", "symbol": symbol, "rows": rows}


IPO_YEARS = 5
HK_IPO_ROW = re.compile(
    r'hk/(\d{5})\.html">\1</a>.*?hk/\1\.html">([^<]*)</a>.*?'
    r"<span>([^<]*)</span>.*?<span>([^<]*)</span>.*?<span>([^<]*)</span>.*?"
    r"<span>([^<]*)</span>.*?<span>(\d{4}-\d{2}-\d{2})</span>",
    re.S,
)


def ipo_cutoff() -> date:
    return date.today() - timedelta(days=365 * IPO_YEARS + 2)


def ipo_row(day: date, code: str, name: str, amount: float | None) -> dict:
    return {
        "date": day.isoformat(),
        "code": code,
        "name": name,
        "amount": None if amount is None or math.isnan(amount) else round(amount, 4),
        "upcoming": day > date.today(),
    }


def parse_cn_amount(text: str) -> float | None:
    """'30.59亿' / '8664.83万' -> 亿."""
    match = re.fullmatch(r"\s*([\d.]+)\s*(亿|万)?\s*", text or "")
    if not match:
        return None
    value = float(match.group(1))
    return value if match.group(2) == "亿" else value / 1e4 if match.group(2) == "万" else value / 1e8


def fetch_ipo_a() -> list[dict]:
    import pandas as pd

    frame = ak.stock_xgsglb_em(symbol="全部股票")
    listed = pd.to_datetime(frame["上市日期"], errors="coerce")
    applied = pd.to_datetime(frame["申购日期"], errors="coerce")
    days = listed.fillna(applied)
    amounts = pd.to_numeric(frame["发行总数"], errors="coerce") * pd.to_numeric(
        frame["发行价格"], errors="coerce"
    ) / 1e4
    rows = []
    for day, code, name, amount, is_listed in zip(
        days, frame["股票代码"], frame["股票简称"], amounts, listed.notna()
    ):
        if pd.isna(day) or day.date() < ipo_cutoff():
            continue
        row = ipo_row(day.date(), str(code), str(name), float(amount))
        row["upcoming"] = row["upcoming"] or not is_listed
        rows.append(row)
    return rows


def fetch_ipo_hk() -> list[dict]:
    rows = []
    cutoff = ipo_cutoff()
    for page in range(1, 80):
        suffix = "" if page == 1 else f"_{page}"
        request = urllib.request.Request(
            f"https://hk.eastmoney.com/ipolist{suffix}.html", headers=DEFAULT_HEADERS
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            text = response.read().decode("utf-8", errors="replace")
        matches = HK_IPO_ROW.findall(text)
        if not matches:
            break
        for code, name, _price, _shares, funds, _offer, listed in matches:
            day = date.fromisoformat(listed)
            if day >= cutoff:
                rows.append(ipo_row(day, code, html.unescape(name), parse_cn_amount(funds)))
        if date.fromisoformat(matches[-1][-1]) < cutoff:
            break
    if not rows:
        raise RuntimeError("Eastmoney HK IPO list returned no rows")
    return rows


def fetch_nasdaq_ipo_month(month: str) -> dict:
    request = urllib.request.Request(
        f"https://api.nasdaq.com/api/ipo/calendar?date={month}",
        headers={**DEFAULT_HEADERS, "Accept": "application/json"},
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.loads(response.read()).get("data") or {}
        except (urllib.error.URLError, TimeoutError, socket.timeout):
            if attempt == 2:
                raise
            time.sleep(1 + attempt)
    return {}


def fetch_ipo_us() -> list[dict]:
    cutoff = ipo_cutoff()
    today = date.today()
    months = []
    year, month = cutoff.year, cutoff.month
    end = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
    while (year, month) <= end:
        months.append(f"{year}-{month:02d}")
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    with ThreadPoolExecutor(max_workers=6) as pool:
        payloads = list(pool.map(fetch_nasdaq_ipo_month, months))

    deals: dict[str, dict] = {}
    for data in payloads:
        tables = [
            (data.get("priced") or {}).get("rows"),
            ((data.get("upcoming") or {}).get("upcomingTable") or {}).get("rows"),
        ]
        for row in (item for table in tables for item in table or []):
            raw_day = row.get("pricedDate") or row.get("expectedPriceDate")
            try:
                day = datetime.strptime(raw_day or "", "%m/%d/%Y").date()
            except ValueError:
                continue
            if day < cutoff:
                continue
            dollars = re.sub(r"[^\d.]", "", row.get("dollarValueOfSharesOffered") or "")
            key = row.get("dealID") or f"{row.get('companyName')}:{raw_day}"
            deals[key] = ipo_row(
                day,
                row.get("proposedTickerSymbol") or "",
                row.get("companyName") or "",
                float(dollars) / 1e8 if dollars else None,
            )
    return list(deals.values())


IPO_MARKETS = {
    "a": ("CNY", "akshare / 东方财富", fetch_ipo_a),
    "hk": ("HKD", "东方财富港股", fetch_ipo_hk),
    "us": ("USD", "Nasdaq", fetch_ipo_us),
}


def fetch_ipo(market: str) -> dict:
    if market not in IPO_MARKETS:
        raise ValueError("Unsupported IPO market")
    currency, source, loader = IPO_MARKETS[market]
    rows = sorted(loader(), key=lambda row: row["date"])
    return {"market": market, "currency": currency, "unit": "亿", "source": source, "rows": rows}


A_SUPPLY_DEMAND_PANEL = ROOT / "tab" / "a-supply-demand" / "panel.json"


def fetch_a_supply_demand() -> dict:
    # 面板由 tab/a-supply-demand/build_panel.py 生成（服务启动时自动刷新），这里只读结果
    if not A_SUPPLY_DEMAND_PANEL.exists():
        raise FileNotFoundError("panel.json 不存在，正在后台生成，请稍后点「清除缓存」重试")
    return json.loads(A_SUPPLY_DEMAND_PANEL.read_text(encoding="utf-8"))


US_SUPPLY_DEMAND_PANEL = ROOT / "tab" / "us-supply-demand" / "panel.json"


def fetch_us_supply_demand() -> dict:
    # 面板由 tab/us-supply-demand/build_panel.py 生成（服务启动时自动刷新），设计见同目录 SKILL.md
    if not US_SUPPLY_DEMAND_PANEL.exists():
        raise FileNotFoundError("panel.json 不存在，正在后台生成，请稍后点「清除缓存」重试")
    return json.loads(US_SUPPLY_DEMAND_PANEL.read_text(encoding="utf-8"))


A_ETF_SHARE_PANEL = ROOT / "tab" / "a-etf-share" / "panel.json"


def fetch_a_etf_share() -> dict:
    # 面板由 tab/a-etf-share/build_panel.py 生成（服务启动时自动刷新），设计见同目录 SKILL.md
    if not A_ETF_SHARE_PANEL.exists():
        raise FileNotFoundError("panel.json 不存在，正在后台生成，请稍后点「清除缓存」重试")
    return json.loads(A_ETF_SHARE_PANEL.read_text(encoding="utf-8"))


PANEL_TABS = ("a-etf-share", "us-supply-demand", "a-supply-demand")  # 有离线面板的 tab，快的在前


def refresh_tab_panels() -> None:
    """服务启动时依次运行各 tab 的 build_panel.py；脚本自行判断是否需要下载，已是最新则秒退。"""
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    for name in PANEL_TABS:
        tab = ROOT / "tab" / name
        started = time.monotonic()
        with (tab / "build.log").open("w", encoding="utf-8") as log:
            result = subprocess.run([sys.executable, str(tab / "build_panel.py")], cwd=ROOT, env=env,
                                    stdout=log, stderr=subprocess.STDOUT)
        status = "ok" if result.returncode == 0 else f"FAILED, see tab/{name}/build.log"
        print(f"[panel refresh] {name}: {status} ({time.monotonic() - started:.0f}s)", flush=True)


PAPER_ROOT = Path(os.getenv("PAPER_TRADING_ROOT", FINANCE_ROOT / "paper-trading"))
PAPER_STATE = PAPER_ROOT / "state"
PAPER_INTERVAL = 2 * 3600


def read_csv_rows(path: Path) -> list[dict]:
    import csv

    if not path.exists():
        return []
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def read_json_file(path: Path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return default


def fetch_paper_trading() -> dict:
    # 账本由 paper-trading/run_daily.py 生成（本服务每 2 小时调用），这里只读 git 跟踪的 state/ 文件
    ids = read_json_file(PAPER_STATE / "strategies.json")
    if not ids:
        raise FileNotFoundError("模拟盘尚未运行，正在后台生成，请稍后点「清除缓存」重试")
    strategies = []
    for sid in ids:
        folder = PAPER_STATE / sid
        meta = read_json_file(folder / "meta.json")
        if not meta:
            continue
        signals = read_csv_rows(folder / "signals.csv")
        strategies.append({
            **meta,
            "nav": read_csv_rows(folder / "nav.csv"),
            "trades": read_csv_rows(folder / "trades.csv"),
            "account": read_json_file(folder / "account.json", {}),
            "latest": signals[-1] if signals else {},
        })
    series: dict[str, list] = {}
    for row in read_csv_rows(PAPER_STATE / "benchmarks.csv"):
        series.setdefault(row["symbol"], []).append([row["date"], float(row["close"])])
    return {
        "strategies": strategies,
        "benchmarks": {"labels": read_json_file(PAPER_STATE / "benchmarks.json", {}), "series": series},
        "run": read_json_file(PAPER_ROOT / ".cache" / "last_run.json", {}),
    }


def run_paper_trading() -> None:
    command = ["uv", "run", "--project", str(PAPER_ROOT), "python", str(PAPER_ROOT / "run_daily.py")]
    if os.getenv("PAPER_TRADING_GIT", "1") != "0":
        command.append("--git")
    (PAPER_ROOT / ".cache").mkdir(exist_ok=True)
    started = time.monotonic()
    with (PAPER_ROOT / ".cache" / "run.log").open("w", encoding="utf-8") as log:
        result = subprocess.run(command, cwd=PAPER_ROOT, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                                stdout=log, stderr=subprocess.STDOUT, timeout=900)
    status = "ok" if result.returncode == 0 else "FAILED, see paper-trading/.cache/run.log"
    print(f"[paper-trading] {status} ({time.monotonic() - started:.0f}s)", flush=True)


def paper_trading_loop() -> None:
    """模拟盘任务幂等：只处理新收盘的交易日，所以固定间隔重跑即可，无需对齐收盘时间。"""
    if not (PAPER_ROOT / "run_daily.py").exists():
        return
    while True:
        try:
            run_paper_trading()
        except Exception as error:
            print(f"[paper-trading] FAILED: {error}", flush=True)
        time.sleep(PAPER_INTERVAL)


MARKETS_SELECTION_FILE = ROOT / "tab" / "markets" / "selection.json"
MARKETS_SELECTION_FIELDS = ("tickers", "macroIndicators")
MARKETS_SELECTION_LOCK = threading.Lock()


def read_markets_selection() -> dict:
    try:
        data = json.loads(MARKETS_SELECTION_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def update_markets_selection(patch: object) -> dict:
    if not isinstance(patch, dict) or not patch:
        raise ValueError("selection must be a non-empty object")
    clean = {}
    for field, value in patch.items():
        if field not in MARKETS_SELECTION_FIELDS:
            raise ValueError(f"unknown field: {field}")
        if (
            not isinstance(value, list)
            or len(value) > 200
            or not all(isinstance(item, str) and 0 < len(item) <= 200 for item in value)
        ):
            raise ValueError(f"{field} must be a list of strings")
        clean[field] = list(dict.fromkeys(value))
    with MARKETS_SELECTION_LOCK:
        data = {**read_markets_selection(), **clean}
        data = {field: data[field] for field in MARKETS_SELECTION_FIELDS if field in data}
        MARKETS_SELECTION_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = MARKETS_SELECTION_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(MARKETS_SELECTION_FILE)
    return data


class DashboardHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format_string: str, *args: object) -> None:
        return

    def send_body(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache_control: str = "no-store",
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_DELETE(self) -> None:
        request = urllib.parse.urlparse(self.path)
        if request.path != "/api/cache":
            self.send_json_error(404, "Not Found")
            return
        cleared = clear_cache()
        body = json.dumps({"cleared": cleared}, ensure_ascii=False).encode("utf-8")
        self.send_body(200, body, "application/json; charset=utf-8")

    def do_PUT(self) -> None:
        request = urllib.parse.urlparse(self.path)
        if request.path != "/api/markets-selection":
            self.send_json_error(404, "Not Found")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 64_000:
                raise ValueError("invalid body size")
            data = update_markets_selection(json.loads(self.rfile.read(length)))
        except ValueError as error:
            self.send_json_error(400, str(error))
            return
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_body(200, body, "application/json; charset=utf-8")

    def do_POST(self) -> None:
        request = urllib.parse.urlparse(self.path)
        if request.path != "/__finance_dashboard_shutdown":
            self.send_json_error(404, "Not Found")
            return
        token = (urllib.parse.parse_qs(request.query).get("token") or [""])[0]
        if not SHUTDOWN_TOKEN or not hmac.compare_digest(token, SHUTDOWN_TOKEN):
            self.send_json_error(403, "Forbidden")
            return
        self.send_body(200, b"shutting down", "text/plain; charset=utf-8")
        threading.Thread(target=self.server.shutdown, daemon=True).start()

    def do_GET(self) -> None:
        request = urllib.parse.urlparse(self.path)
        if request.path == "/__finance_dashboard_health":
            self.send_body(200, SERVER_ID.encode(), "text/plain; charset=utf-8")
            return

        if request.path == "/api/proxy":
            self.handle_proxy(request)
            return

        if request.path == "/api/futu":
            self.handle_futu(request)
            return

        if request.path == "/api/akshare":
            self.handle_akshare(request)
            return

        if request.path == "/api/usdata":
            self.handle_usdata()
            return

        if request.path == "/api/ipo":
            self.handle_ipo(request)
            return

        if request.path == "/api/markets-selection":
            body = json.dumps(read_markets_selection(), ensure_ascii=False).encode("utf-8")
            self.send_body(200, body, "application/json; charset=utf-8")
            return

        if request.path == "/api/a-supply-demand":
            try:
                body = json.dumps(fetch_a_supply_demand(), ensure_ascii=False).encode("utf-8")
                self.send_body(200, body, "application/json; charset=utf-8")
            except Exception as error:
                self.send_json_error(502, f"A股供需面板不可用：{error}")
            return

        if request.path == "/api/us-supply-demand":
            try:
                body = json.dumps(fetch_us_supply_demand(), ensure_ascii=False).encode("utf-8")
                self.send_body(200, body, "application/json; charset=utf-8")
            except Exception as error:
                self.send_json_error(502, f"美股供需面板不可用：{error}")
            return

        if request.path == "/api/a-etf-share":
            try:
                body = json.dumps(fetch_a_etf_share(), ensure_ascii=False).encode("utf-8")
                self.send_body(200, body, "application/json; charset=utf-8")
            except Exception as error:
                self.send_json_error(502, f"国家队ETF占比面板不可用：{error}")
            return

        if request.path == "/api/paper-trading":
            try:
                body = json.dumps(fetch_paper_trading(), ensure_ascii=False).encode("utf-8")
                self.send_body(200, body, "application/json; charset=utf-8")
            except Exception as error:
                self.send_json_error(502, f"模拟盘数据不可用：{error}")
            return

        if request.path in ("/", "/index.html"):
            if not INDEX.exists():
                self.send_body(404, b"index.html not found", "text/plain; charset=utf-8")
                return
            self.send_body(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            return

        if request.path == "/favicon.ico":
            self.send_body(204, b"", "image/x-icon")
            return

        candidate = (ROOT / request.path.lstrip("/")).resolve()
        if ROOT not in candidate.parents or not candidate.is_file():
            self.send_body(404, b"Not Found", "text/plain; charset=utf-8")
            return
        content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        self.send_body(200, candidate.read_bytes(), content_type)

    def handle_proxy(self, request: urllib.parse.ParseResult) -> None:
        values = urllib.parse.parse_qs(request.query)
        target = (values.get("url") or [""])[0]
        if not target:
            self.send_json_error(400, "Missing url parameter")
            return
        try:
            body, content_type = fetch_upstream(target)
            self.send_body(200, body, content_type)
        except ValueError as error:
            self.send_json_error(403, str(error))
        except urllib.error.HTTPError as error:
            self.send_json_error(502, f"Upstream HTTP {error.code}")
        except (urllib.error.URLError, TimeoutError, socket.timeout) as error:
            self.send_json_error(504, f"Upstream unavailable: {error}")
        except Exception as error:
            self.send_json_error(502, f"Proxy error: {error}")

    def handle_futu(self, request: urllib.parse.ParseResult) -> None:
        values = urllib.parse.parse_qs(request.query)
        asset = (values.get("asset") or [""])[0]
        range_key = (values.get("range") or [""])[0]
        try:
            body = cached_json(
                f"futu:{asset}:{range_key}",
                lambda: fetch_futu(asset, range_key),
            )
            self.send_body(200, body, "application/json; charset=utf-8")
        except ValueError as error:
            self.send_json_error(400, str(error))
        except subprocess.TimeoutExpired:
            self.send_json_error(504, "FutuOpenD request timed out")
        except Exception as error:
            self.send_json_error(502, f"FutuOpenD unavailable: {error}")

    def handle_akshare(self, request: urllib.parse.ParseResult) -> None:
        values = urllib.parse.parse_qs(request.query)
        symbol = (values.get("symbol") or [""])[0]
        range_key = (values.get("range") or [""])[0]
        try:
            body = cached_json(
                f"akshare:index:{symbol}:{range_key}",
                lambda: fetch_akshare_index(symbol, range_key),
            )
            self.send_body(200, body, "application/json; charset=utf-8")
        except ValueError as error:
            self.send_json_error(400, str(error))
        except (urllib.error.URLError, TimeoutError, socket.timeout):
            self.send_json_error(504, "AKShare data source timed out")
        except Exception as error:
            self.send_json_error(502, f"AKShare unavailable: {error}")

    def handle_usdata(self) -> None:
        try:
            body = cached_json("usdata:mcp:dashboard-series", fetch_usdata)
            self.send_body(200, body, "application/json; charset=utf-8")
        except subprocess.TimeoutExpired:
            self.send_json_error(504, "usdata MCP request timed out")
        except Exception as error:
            self.send_json_error(502, f"usdata MCP unavailable: {error}")

    def handle_ipo(self, request: urllib.parse.ParseResult) -> None:
        market = (urllib.parse.parse_qs(request.query).get("market") or [""])[0]
        try:
            body = cached_json(f"ipo:{market}", lambda: fetch_ipo(market))
            self.send_body(200, body, "application/json; charset=utf-8")
        except ValueError as error:
            self.send_json_error(400, str(error))
        except (urllib.error.URLError, TimeoutError, socket.timeout):
            self.send_json_error(504, "IPO data source timed out")
        except Exception as error:
            self.send_json_error(502, f"IPO data unavailable: {error}")

    def send_json_error(self, status: int, message: str) -> None:
        body = json.dumps({"error": message}, ensure_ascii=False).encode("utf-8")
        self.send_body(status, body, "application/json; charset=utf-8")


def is_dashboard_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/__finance_dashboard_health", timeout=0.5
        ) as response:
            return response.read().decode() == SERVER_ID
    except Exception:
        return False


def find_or_create_server(
    start_port: int, host: str = "127.0.0.1"
) -> tuple[ThreadingHTTPServer | None, int]:
    for port in range(start_port, start_port + 21):
        if is_dashboard_running(port):
            return None, port
        try:
            server = ThreadingHTTPServer((host, port), DashboardHandler)
            server.daemon_threads = True
            return server, server.server_port
        except OSError:
            continue
    raise RuntimeError("No free local port found in the configured range")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run the local finance dashboard")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    if not INDEX.exists():
        raise SystemExit(f"Missing dashboard file: {INDEX}")

    server, port = find_or_create_server(args.port, args.host)
    url = f"http://127.0.0.1:{port}/"
    if not args.no_browser:
        webbrowser.open(url)
    if server is None:
        return 0

    print(f"Finance dashboard: {url}", flush=True)
    threading.Thread(target=refresh_tab_panels, daemon=True).start()
    threading.Thread(target=paper_trading_loop, daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
