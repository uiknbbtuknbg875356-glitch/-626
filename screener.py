#!/usr/bin/env python3
"""A股沪深月线MACD选股：只发布已完成月份的确认金叉。"""
import argparse
import json
import logging
import math
import re
import signal
import time
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import baostock as bs
import pandas as pd

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "docs" / "results.json"
LOG = logging.getLogger("screen")
SH = ("600", "601", "603", "605", "688", "689")
SZ = ("000", "001", "002", "003", "300", "301")

class BaoStockError(RuntimeError):
    def __init__(self, result):
        self.code = str(result.error_code)
        self.detail = str(result.error_msg)
        super().__init__(f"BaoStock: {self.code} {self.detail}")

    @property
    def retryable(self):
        return (self.code.startswith("100020") or self.code == "10001001"
                or any(x in self.detail for x in ("网络", "连接", "超时", "未登录", "请先登录")))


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
    return out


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

    def call(self, operation, *args):
        for attempt in range(4):
            try:
                if not self.connected:
                    checked(with_deadline(bs.login))
                    self.connected = True
                return with_deadline(operation, *args)
            except (OSError, BaoStockError, BaoStockTimeout) as exc:
                if isinstance(exc, BaoStockError) and not exc.retryable:
                    raise
                self.close()
                if attempt == 3:
                    raise RuntimeError("BaoStock 多次重连仍失败，保留上一份报告") from exc
                LOG.warning("BaoStock 连接异常，准备重连 (%s/3): %s", attempt + 1, exc)
                time.sleep(2 ** attempt)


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

def universe():
    u = [
        {"code": r["code"], "name": r["code_name"]}
        for r in rows(bs.query_stock_basic())
        if r.get("type") == "1" and r.get("status") == "1"
        and is_a_share(r.get("code", ""))
        and available_name(r.get("code_name", ""))
    ]
    if len(u) < 100:
        raise RuntimeError(f"证券池不足：{len(u)}，终止发布")
    return sorted(u, key=lambda x: x["code"])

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
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    target_month = last_completed_month(now)
    session = MarketSession()
    try:
        stocklist = session.call(universe)
        total = len(stocklist)
        if max_stocks:
            stocklist = stocklist[:max_stocks]
        matches, failures = [], []
        request_count = data_count = fresh_count = 0
        for k, stock in enumerate(stocklist, 1):
            try:
                bars = session.call(monthly_bars, stock["code"], now)
            except BaoStockError as exc:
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
        return {
            "generated_at_china": now.strftime("%Y-%m-%d %H:%M:%S"),
            "effective_date": now.strftime("%Y-%m-%d"),
            "scope": "沪深A股（不含北交所），剔除ST及退市名称",
            "indicator": "月MACD(10,22,8)，最近3个已完成月线确认金叉且DIF>DEA",
            "macd_parameters": {"fast": 10, "slow": 22, "signal": 8},
            "price_adjustment": "BaoStock前复权；与其他软件可能有差异",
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
