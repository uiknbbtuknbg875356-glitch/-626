#!/usr/bin/env python3
"""A股沪深月线MACD选股：只发布已完成月份的确认金叉。"""
import argparse
import json
import logging
import math
import re
import signal
import socket
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import baostock as bs
import baostock.common.contants as cons
import baostock.common.context as context
import baostock.util.socketutil as sockutil
import pandas as pd

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "docs" / "results.json"
UNIVERSE_CACHE = ROOT / "status" / "universe.json"
LOG = logging.getLogger("screen")
SH = ("600", "601", "603", "605", "688", "689")
SZ = ("000", "001", "002", "003", "300", "301")
MIN_UNIVERSE = 4000
BAOSTOCK_RECV_TIMEOUT = 25
UNIVERSE_DEADLINE = 180
BAR_DEADLINE = 45
LOGIN_DEADLINE = 25
SINA_PAGE_SIZE = 80
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; monthly-macd-scanner/1.0)",
    "Referer": "https://finance.sina.com.cn",
}


class BaoStockError(RuntimeError):
    def __init__(self, result):
        self.code = str(result.error_code)
        self.detail = str(result.error_msg)
        super().__init__(f"BaoStock: {self.code} {self.detail}")

    @property
    def retryable(self):
        return (self.code.startswith("100020") or self.code == "10001001"
                or any(x in self.detail for x in (
                    "网络", "连接", "超时", "未登录", "请先登录", "分页", "接收", "解码")))


class BaoStockTimeout(BaseException):
    """Escape the SDK's catch-all network handler, including an EOF receive loop."""


def with_deadline(operation, *args, seconds=35):
    # The scanner runs on the Linux Actions runner's main thread.
    if not hasattr(signal, "setitimer"):
        return operation(*args)

    def timed_out(_signum, _frame):
        raise BaoStockTimeout("BaoStock request timed out")

    previous = signal.signal(signal.SIGALRM, timed_out)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        return operation(*args)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def checked(result):
    if str(result.error_code) != "0":
        raise BaoStockError(result)
    return result


def rows(result):
    checked(result)
    out = []
    while result.next():
        out.append(dict(zip(result.fields, result.get_row_data())))
    checked(result)  # BaoStock can fail while advancing to a new page.
    per_page = int(getattr(result, "per_page_count", 0) or 0)
    last_page = getattr(result, "data", None) or []
    # next() returns False on a dropped page without always flipping error_code.
    if per_page and len(last_page) >= per_page:
        raise BaoStockError(type("R", (), {
            "error_code": "10002007",
            "error_msg": "分页中断，结果不完整",
        })())
    return out


def _decode_baostock_message(receive):
    if not receive:
        return None
    head_bytes = receive[0:cons.MESSAGE_HEADER_LENGTH]
    head_str = bytes.decode(head_bytes)
    head_arr = head_str.split(cons.MESSAGE_SPLIT)
    if len(head_arr) < 3:
        raise ValueError("BaoStock message header truncated")
    if head_arr[1] in cons.COMPRESSED_MESSAGE_TYPE_TUPLE:
        head_inner_length = int(head_arr[2])
        body = receive[cons.MESSAGE_HEADER_LENGTH:cons.MESSAGE_HEADER_LENGTH + head_inner_length]
        return head_str + bytes.decode(zlib.decompress(body))
    return bytes.decode(receive)


def hardened_send_msg(msg):
    """Replace BaoStock's recv loop, which busy-spins forever on a closed socket."""
    default_socket = getattr(context, "default_socket", None)
    if default_socket is None:
        print("you don't login.")
        return None
    try:
        default_socket.settimeout(BAOSTOCK_RECV_TIMEOUT)
        default_socket.sendall(bytes(msg + "\n", encoding="utf-8"))
        receive = b""
        deadline = time.monotonic() + max(BAOSTOCK_RECV_TIMEOUT * 3, 60)
        while True:
            if time.monotonic() > deadline:
                raise TimeoutError("BaoStock receive deadline exceeded")
            recv = default_socket.recv(8192)
            if not recv:
                raise ConnectionError("BaoStock server closed the connection")
            receive += recv
            if receive[-13:] == b"<![CDATA[]]>\n":
                break
        return _decode_baostock_message(receive)
    except Exception as ex:
        print(ex)
        print("接收数据异常，请稍后再试。")
        return None


def install_baostock_socket_hardening():
    if getattr(sockutil, "_hardened", False):
        return
    original_connect = sockutil.SocketUtil.connect

    def connect(self, api_key):
        original_connect(self, api_key)
        default_socket = getattr(context, "default_socket", None)
        if default_socket is not None:
            try:
                default_socket.settimeout(BAOSTOCK_RECV_TIMEOUT)
                default_socket.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            except OSError:
                LOG.debug("Unable to set BaoStock socket options", exc_info=True)

    sockutil.SocketUtil.connect = connect
    sockutil.send_msg = hardened_send_msg
    sockutil._hardened = True


class MarketSession:
    def __init__(self):
        self.connected = False

    def close(self):
        if self.connected:
            self.connected = False
            try:
                with_deadline(bs.logout, seconds=3)
            except (OSError, BaoStockError, BaoStockTimeout, ValueError, IndexError):
                LOG.debug("Error closing BaoStock session", exc_info=True)
            default_socket = getattr(context, "default_socket", None)
            if default_socket is not None:
                try:
                    default_socket.close()
                except OSError:
                    pass
                try:
                    delattr(context, "default_socket")
                except Exception:
                    pass

    def call(self, operation, *args, seconds=35, attempts=4):
        for attempt in range(attempts):
            try:
                if not self.connected:
                    checked(with_deadline(bs.login, seconds=LOGIN_DEADLINE))
                    self.connected = True
                return with_deadline(operation, *args, seconds=seconds)
            except (OSError, BaoStockError, BaoStockTimeout) as exc:
                if isinstance(exc, BaoStockError) and not exc.retryable:
                    raise
                self.close()
                if attempt == attempts - 1:
                    raise RuntimeError("BaoStock 多次重连仍失败，保留上一份报告") from exc
                LOG.warning("BaoStock 连接异常，准备重连 (%s/%s): %s", attempt + 1, attempts - 1, exc)
                time.sleep(min(8, 2 ** attempt))


def last_completed_month(now):
    return (now.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")

def is_a_share(code):
    if re.fullmatch(r"sh\.\d{6}", code):
        return code[3:].startswith(SH)
    if re.fullmatch(r"sz\.\d{6}", code):
        return code[3:].startswith(SZ)
    return False

def available_name(name):
    s = name.strip().upper().replace(" ", "")
    return bool(s) and not s.startswith(("ST", "*ST")) and "退" not in s

def normalize_universe(rows_in):
    seen = {}
    for row in rows_in:
        code = str(row.get("code", "")).strip()
        name = str(row.get("name", "")).strip()
        if is_a_share(code) and available_name(name):
            seen[code] = {"code": code, "name": name}
    return sorted(seen.values(), key=lambda x: x["code"])

def require_universe(stocklist, source):
    if len(stocklist) < MIN_UNIVERSE:
        raise RuntimeError(f"{source} 证券池不足：{len(stocklist)}，终止发布")
    return stocklist

def baostock_universe():
    raw = rows(bs.query_stock_basic())
    stocklist = normalize_universe(
        {"code": r.get("code", ""), "name": r.get("code_name", "")}
        for r in raw
        if r.get("type") == "1" and r.get("status") == "1"
    )
    return require_universe(stocklist, "BaoStock")

def http_json(url, timeout=20):
    request = urllib.request.Request(url, headers=HTTP_HEADERS)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))

def sina_universe():
    stocklist = []
    page = 1
    while page <= 120:
        url = (
            "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/"
            f"Market_Center.getHQNodeData?page={page}&num={SINA_PAGE_SIZE}"
            "&sort=symbol&asc=1&node=hs_a"
        )
        last_error = None
        chunk = None
        for attempt in range(4):
            try:
                chunk = http_json(url)
                last_error = None
                break
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
                last_error = exc
                time.sleep(1 + attempt)
        if last_error:
            raise RuntimeError(f"新浪证券池请求失败: {last_error}") from last_error
        if not chunk:
            break
        for row in chunk:
            symbol = str(row.get("symbol", "")).strip().lower()
            if len(symbol) < 8:
                continue
            stocklist.append({"code": f"{symbol[:2]}.{symbol[2:]}", "name": row.get("name", "")})
        if len(chunk) < SINA_PAGE_SIZE:
            break
        page += 1
    return require_universe(normalize_universe(stocklist), "Sina")

def load_cached_universe():
    if not UNIVERSE_CACHE.exists():
        raise RuntimeError("没有可用的证券池缓存")
    payload = json.loads(UNIVERSE_CACHE.read_text(encoding="utf-8"))
    stocklist = normalize_universe(payload.get("stocks") or [])
    return require_universe(stocklist, "缓存")

def save_universe_cache(stocklist, source):
    UNIVERSE_CACHE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "saved_at_china": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S"),
        "source": source,
        "count": len(stocklist),
        "stocks": stocklist,
    }
    tmp = UNIVERSE_CACHE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(UNIVERSE_CACHE)

def resolve_universe(session=None):
    if session is not None:
        try:
            stocklist = session.call(baostock_universe, seconds=UNIVERSE_DEADLINE, attempts=5)
            LOG.info("Universe from BaoStock: %s", len(stocklist))
            return stocklist, "BaoStock"
        except Exception as exc:
            LOG.warning("BaoStock universe failed, trying fallback: %s", exc)
    try:
        stocklist = sina_universe()
        LOG.info("Universe from Sina: %s", len(stocklist))
        return stocklist, "Sina"
    except Exception as exc:
        LOG.warning("Sina universe failed, trying cache: %s", exc)
    stocklist = load_cached_universe()
    LOG.info("Universe from cache: %s", len(stocklist))
    return stocklist, "cache"

def universe(session=None):
    stocklist, _source = resolve_universe(session)
    return stocklist

def monthly_bars(code, now):
    rs = bs.query_history_k_data_plus(
        code, "date,code,close,volume,amount",
        start_date="2016-01-01", end_date=now.strftime("%Y-%m-%d"),
        frequency="m", adjustflag="2")
    bars = []
    month = now.strftime("%Y-%m")
    for r in rows(rs):
        if r.get("date", "")[:7] >= month:
            continue  # 正在进行的月份不能被判作确认金叉
        try:
            c = float(r["close"])
            if math.isfinite(c) and c > 0:
                bars.append({"date": r["date"], "close": c})
        except (TypeError, ValueError, KeyError):
            continue
    return sorted(bars, key=lambda bar: bar["date"])

def macd_signal(bars):
    if len(bars) < 40:
        return None
    close = pd.Series([x["close"] for x in bars], dtype="float64")
    dif = close.ewm(span=10, adjust=False).mean() - close.ewm(span=22, adjust=False).mean()
    dea = dif.ewm(span=8, adjust=False).mean()
    crosses = [i for i in range(1, len(close))
               if dif.iloc[i-1] <= dea.iloc[i-1] and dif.iloc[i] > dea.iloc[i]]
    if not crosses:
        return None
    i = crosses[-1]
    age = len(close) - 1 - i
    if age > 2 or dif.iloc[-1] <= dea.iloc[-1]:
        return None
    recent = close.tail(36)
    low, high, last = float(recent.min()), float(recent.max()), float(close.iloc[-1])
    position = (last - low)/(high-low) if high > low else 0.5
    ret = 100 * (last / float(close.iloc[-13]) - 1)
    below = bool(dif.iloc[i] <= 0)
    score = 25 + (25 if below else 0) + (20 if position <= 0.35 else 10 if position <= 0.6 else 0) + (15 if ret <= 40 else 0) + (15-5*age)
    return {
        "cross_month": bars[i]["date"][:7],
        "last_bar_month": bars[-1]["date"][:7],
        "months_since_cross": age,
        "close": round(last, 3),
        "dif": round(float(dif.iloc[-1]), 5),
        "dea": round(float(dea.iloc[-1]), 5),
        "macd_histogram": round(float(2 * (dif.iloc[-1] - dea.iloc[-1])), 5),
        "cross_below_zero": below,
        "range36_position_pct": round(position * 100, 1),
        "return12_pct": round(ret, 1),
        "technical_score": score,
    }

def scan(max_stocks=0, delay=0.0):
    install_baostock_socket_hardening()
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    target_month = last_completed_month(now)
    session = MarketSession()
    try:
        stocklist, universe_source = resolve_universe(session)
        total = len(stocklist)
        if max_stocks:
            stocklist = stocklist[:max_stocks]
        elif total >= MIN_UNIVERSE:
            save_universe_cache(stocklist, universe_source)
        matches, failures = [], []
        request_count = data_count = fresh_count = 0
        for k, stock in enumerate(stocklist, 1):
            if k > 1 and (k - 1) % 250 == 0:
                session.close()
            try:
                bars = session.call(monthly_bars, stock["code"], now, seconds=BAR_DEADLINE, attempts=5)
            except (BaoStockError, RuntimeError) as exc:
                failures.append({"code": stock["code"], "error": str(exc)[:150]})
                if len(failures) <= 10:
                    LOG.warning("Query failed for %s: %s", stock["code"], exc)
            else:
                request_count += 1
                if len(bars) >= 40:
                    data_count += 1
                    if bars[-1]["date"][:7] == target_month:
                        fresh_count += 1
                        result = macd_signal(bars)
                        if result:
                            matches.append({**stock, "symbol": stock["code"][3:], **result})
            if k % 100 == 0:
                LOG.info("Processed %s/%s, matches %s, errors %s", k, len(stocklist), len(matches), len(failures))
            if delay:
                time.sleep(delay)
        minimum = max(1, (len(stocklist) * 80 + 99) // 100)
        if data_count < minimum:
            raise RuntimeError(f"数据覆盖不足 {data_count}/{len(stocklist)}，拒绝发布")
        if fresh_count < minimum:
            raise RuntimeError(
                f"{target_month} 完整月线覆盖不足 {fresh_count}/{len(stocklist)}"
                f"（40根以上历史 {data_count}），拒绝发布"
            )
        matches.sort(key=lambda x: (-x["technical_score"], x["months_since_cross"], x["code"]))
        source_note = "BaoStock前复权；与其他软件可能有差异"
        if universe_source != "BaoStock":
            source_note += f"；证券池来自{universe_source}"
        return {
            "generated_at_china": now.strftime("%Y-%m-%d %H:%M:%S"),
            "effective_date": now.strftime("%Y-%m-%d"),
            "scope": "沪深A股（不含北交所），剔除ST及退市名称",
            "indicator": "月MACD(10,22,8)，最近3个已完成月线确认金叉且DIF>DEA",
            "macd_parameters": {"fast": 10, "slow": 22, "signal": 8},
            "price_adjustment": source_note,
            "universe_source": universe_source,
            "is_full_market_run": max_stocks == 0,
            "universe_size": total,
            "stock_count_scanned": len(stocklist),
            "monthly_data_count": data_count,
            "successful_requests": request_count,
            "last_completed_month": target_month,
            "current_month_data_count": fresh_count,
            "failed_count": len(failures),
            "failed_sample": failures[:25],
            "count": len(matches),
            "stocks": matches,
            "warnings": ["仅技术面观察排序，未筛盈利、估值、国资背景、社保持仓。", "不能把金叉当作买入建议。"],
        }
    finally:
        session.close()

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--max-stocks", type=int, default=0)
    parser.add_argument("--delay", type=float, default=0)
    args = parser.parse_args()
    if args.max_stocks < 0 or args.delay < 0:
        parser.error("max-stocks和delay必须非负")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    report = scan(args.max_stocks, args.delay)
    output = OUT if args.max_stocks == 0 else ROOT / "sample-results.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(output)
    LOG.info("Saved %s matches: %s", report["count"], output)

if __name__ == "__main__":
    main()
