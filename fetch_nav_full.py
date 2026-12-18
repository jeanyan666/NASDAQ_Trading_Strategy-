"""
Fetch FULL Eastmoney official NAV history using pageSize=20 (Eastmoney API max pageSize).
Uses small thread pool (max_workers=6) so all 6 ETFs complete in ~10 seconds.
"""
import os
import time
import requests
import pandas as pd
from concurrent.futures import ThreadPoolExecutor, as_completed

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
    "Referer": "https://fundf10.eastmoney.com/",
}
URL = "https://api.fund.eastmoney.com/f10/lsjz"


def fetch_page(session, fund_code, page_idx):
    for attempt in range(3):
        try:
            r = session.get(URL, params={"fundCode": fund_code, "pageIndex": page_idx, "pageSize": 20}, headers=HEADERS, timeout=15)
            data = r.json()
            return data.get("Data", {}).get("LSJZList", [])
        except Exception:
            time.sleep(0.3 * (attempt + 1))
    return []


def fetch_full_nav(fund_code):
    session = requests.Session()
    r1 = session.get(URL, params={"fundCode": fund_code, "pageIndex": 1, "pageSize": 20}, headers=HEADERS, timeout=15).json()
    total = r1.get("TotalCount", 0)
    pages = (total + 19) // 20
    rows = []
    for item in r1.get("Data", {}).get("LSJZList", []):
        if item.get("DWJZ"):
            rows.append((item["FSRQ"], float(item["DWJZ"]), float(item["LJJZ"]) if item.get("LJJZ") else None))

    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(fetch_page, session, fund_code, p) for p in range(2, pages + 1)]
        for f in as_completed(futs):
            for item in f.result():
                if item.get("DWJZ"):
                    rows.append((item["FSRQ"], float(item["DWJZ"]), float(item["LJJZ"]) if item.get("LJJZ") else None))

    df = pd.DataFrame(rows, columns=["date", "nav", "acc_nav"]).drop_duplicates("date").sort_values("date").reset_index(drop=True)
    out = os.path.join(DATA_DIR, f"nav_{fund_code}.csv")
    df.to_csv(out, index=False)
    print(f"[NAV {fund_code}] Saved {len(df)}/{total} rows ({df['date'].iloc[0]} -> {df['date'].iloc[-1]})")


if __name__ == "__main__":
    for fc in ["513100", "159941", "513300", "513110", "159632", "159509"]:
        fetch_full_nav(fc)
    print("ALL FULL NAVS FETCHED.")
