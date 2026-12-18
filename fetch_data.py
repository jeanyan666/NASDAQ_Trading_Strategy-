"""
Fetch and cache historical data for Nasdaq-100 strategy research:
1. FRED NASDAQ100 daily index (1986-2026, ~40 years)
2. US QQQ daily OHLCV (Tencent qfq 2011-2026)
3. A-share Nasdaq ETFs daily OHLCV (Tencent qfq & raw non-adjusted for exact NAV/premium comparison!)
   - 513100 国泰纳指ETF (2013-2026)
   - 159941 广发纳指ETF (2015-2026)
   - 513300 华夏纳指ETF (2020-2026)
   - 513110 华泰柏瑞纳指ETF (2022-2026)
   - 159632 华安纳指ETF (2022-2026)
   - 159509 景顺纳指科技ETF (2023-2026)
4. Official daily NAV (单位净值 & 累计净值) from Eastmoney for all A-share ETFs above.
"""

import os
import time
import json
import requests
import pandas as pd

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(DATA_DIR, exist_ok=True)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}


def fetch_fred_ndx():
    out = os.path.join(DATA_DIR, "fred_ndx.csv")
    if os.path.exists(out) and os.path.getsize(out) > 1000:
        print(f"  Cached {out}, skipping.")
        return
    print("Fetching FRED NASDAQ100...")
    r = requests.get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=NASDAQ100", timeout=30)
    r.raise_for_status()
    rows = []
    for line in r.text.strip().splitlines()[1:]:
        parts = line.split(",")
        if len(parts) == 2 and parts[1] not in ("", "."):
            rows.append((parts[0], float(parts[1])))
    df = pd.DataFrame(rows, columns=["date", "close"]).drop_duplicates("date").sort_values("date")
    df.to_csv(out, index=False)
    print(f"  Saved {out}: {len(df)} rows ({df['date'].iloc[0]} -> {df['date'].iloc[-1]})")


def fetch_tencent_us(code="usQQQ.OQ", filename="us_qqq.csv", start_year=2011, end_year=2026):
    out = os.path.join(DATA_DIR, filename)
    if os.path.exists(out) and os.path.getsize(out) > 1000:
        print(f"  Cached {out}, skipping.")
        return
    print(f"Fetching Tencent US {code}...")
    all_rows = []
    for y in range(start_year, end_year + 1, 2):
        y2 = min(y + 1, end_year)
        url = f"https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param={code},day,{y}-01-01,{y2}-12-31,640,qfq"
        r = requests.get(url, headers=HEADERS, timeout=20)
        d = r.json().get("data", {}).get(code, {})
        rows = d.get("qfqday") or d.get("day") or []
        for row in rows:
            # [date, open, close, high, low, volume, ...]
            all_rows.append((row[0], float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])))
        time.sleep(0.15)
    df = pd.DataFrame(all_rows, columns=["date", "open", "close", "high", "low", "volume"])
    df = df.drop_duplicates("date").sort_values("date").reset_index(drop=True)
    df.to_csv(out, index=False)
    print(f"  Saved {out}: {len(df)} rows ({df['date'].iloc[0]} -> {df['date'].iloc[-1]})")


def fetch_tencent_ashare(code, fq="qfq", start_year=2013, end_year=2026):
    """Fetch A-share ETF daily OHLCV. fq='qfq' for return calc, fq='' for raw price (to match raw unit NAV)."""
    tag = fq if fq else "raw"
    out = os.path.join(DATA_DIR, f"{code}_{tag}.csv")
    if os.path.exists(out) and os.path.getsize(out) > 1000:
        print(f"  Cached {out}, skipping.")
        return
    print(f"Fetching Tencent A-share {code} ({tag})...")
    all_rows = []
    for y in range(start_year, end_year + 1, 2):
        y2 = min(y + 1, end_year)
        if fq:
            url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,{y}-01-01,{y2}-12-31,640,{fq}"
        else:
            url = f"https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param={code},day,{y}-01-01,{y2}-12-31,640"
        r = requests.get(url, headers=HEADERS, timeout=20)
        d = r.json().get("data", {}).get(code, {})
        rows = (d.get(f"{fq}day") if fq else d.get("day")) or d.get("day") or d.get("qfqday") or []
        for row in rows:
            all_rows.append((row[0], float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])))
        time.sleep(0.15)
    df = pd.DataFrame(all_rows, columns=["date", "open", "close", "high", "low", "volume"])
    df = df.drop_duplicates("date").sort_values("date").reset_index(drop=True)
    df.to_csv(out, index=False)
    print(f"  Saved {out}: {len(df)} rows ({df['date'].iloc[0]} -> {df['date'].iloc[-1]})")


def fetch_eastmoney_nav(fund_code):
    out = os.path.join(DATA_DIR, f"nav_{fund_code}.csv")
    if os.path.exists(out) and os.path.getsize(out) > 1000:
        print(f"  Cached {out}, skipping.")
        return
    print(f"Fetching Eastmoney NAV {fund_code}...")
    url = "https://api.fund.eastmoney.com/f10/lsjz"
    headers = {**HEADERS, "Referer": "https://fundf10.eastmoney.com/"}
    page_size = 200
    r1 = requests.get(url, params={"fundCode": fund_code, "pageIndex": 1, "pageSize": page_size}, headers=headers, timeout=20).json()
    total = r1.get("TotalCount", 0)
    pages = (total + page_size - 1) // page_size
    rows = []
    for p in range(1, pages + 1):
        data = r1 if p == 1 else requests.get(url, params={"fundCode": fund_code, "pageIndex": p, "pageSize": page_size}, headers=headers, timeout=20).json()
        for item in data.get("Data", {}).get("LSJZList", []):
            dwjz = item.get("DWJZ")
            ljjz = item.get("LJJZ")
            if dwjz:
                rows.append((item["FSRQ"], float(dwjz), float(ljjz) if ljjz else None))
        time.sleep(0.1)
    df = pd.DataFrame(rows, columns=["date", "nav", "acc_nav"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)
    df.to_csv(out, index=False)
    print(f"  Saved {out}: {len(df)} rows ({df['date'].iloc[0]} -> {df['date'].iloc[-1]})")


if __name__ == "__main__":
    fetch_fred_ndx()
    fetch_tencent_us("usQQQ.OQ", "us_qqq.csv", 2011, 2026)

    ashare_etfs = [
        ("sh513100", "513100", 2013),
        ("sz159941", "159941", 2015),
        ("sh513300", "513300", 2020),
        ("sh513110", "513110", 2022),
        ("sz159632", "159632", 2022),
        ("sz159509", "159509", 2023),
    ]
    for code, fund_code, sy in ashare_etfs:
        fetch_tencent_ashare(code, fq="qfq", start_year=sy, end_year=2026)
        fetch_tencent_ashare(code, fq="", start_year=sy, end_year=2026)
        fetch_eastmoney_nav(fund_code)
    print("ALL DATA FETCHED SUCCESSFULLY.")
