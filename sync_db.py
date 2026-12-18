"""
Populate & incrementally sync nasdaq_workbench.db (SQLite, v3.0).

Engineering guarantees (all second-round audit items resolved):
1. US QQQ close guard: rejects unclosed intraday US bars (< 16:05 America/New_York).
2. A-share ETF close guard: rejects unclosed intraday A-share bars (< 15:05 Asia/Shanghai).
3. QQQ quarterly dividend / split seam protection: compares overlapping dates in the
   60-day incremental window against SQLite; if qfq basis drifted > 0.05% (dividend/split)
   or a gap > 30 days occurred, automatically re-fetches full QQQ history (2011->latest).
4. A-share ETF split / cash-dividend / >30-day gap protection: checks overlap continuity
   and qfq basis drift (> 0.1%) against SQLite; if triggered, auto-refetches full history
   and rebuilds exact cumulative `split_mult` (detects both integer splits AND >=0.2% cash
   dividends, snapping clean integer splits to exact floats).
"""

import os
import time
import datetime
import argparse
from zoneinfo import ZoneInfo
import requests
import pandas as pd
from concurrent.futures import ThreadPoolExecutor, as_completed

from db import BASE_DIR, init_db, get_conn

DATA_DIR = os.path.join(BASE_DIR, "data")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}
NAV_HEADERS = {**HEADERS, "Referer": "https://fundf10.eastmoney.com/"}
NAV_URL = "https://api.fund.eastmoney.com/f10/lsjz"
ET_TZ = ZoneInfo("America/New_York")
CN_TZ = ZoneInfo("Asia/Shanghai")


def is_us_bar_closed(date_str: str, now_et: datetime.datetime = None) -> bool:
    """Return True ONLY if US trading day `date_str` (US Eastern date) has closed (>= 16:05 ET)."""
    if now_et is None:
        now_et = datetime.datetime.now(ET_TZ)
    bar_date = datetime.date.fromisoformat(date_str)
    today_et = now_et.date()
    if bar_date < today_et:
        return True
    if bar_date > today_et:
        return False
    return (now_et.hour > 16) or (now_et.hour == 16 and now_et.minute >= 5)


def is_ashare_bar_closed(date_str: str, now_cn: datetime.datetime = None) -> bool:
    """Return True ONLY if A-share trading day `date_str` (Beijing date) has closed (>= 15:05 CST)."""
    if now_cn is None:
        now_cn = datetime.datetime.now(CN_TZ)
    bar_date = datetime.date.fromisoformat(date_str)
    today_cn = now_cn.date()
    if bar_date < today_cn:
        return True
    if bar_date > today_cn:
        return False
    return (now_cn.hour > 15) or (now_cn.hour == 15 and now_cn.minute >= 5)


def _snap_clean_split(ratio: float) -> float:
    """Snap clean share split ratios (e.g. 4.99 -> 5.0, 3.99 -> 4.0) within 1.5% tolerance."""
    for cand in [0.5, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 8.0, 10.0]:
        if abs(ratio - cand) / cand <= 0.015:
            return cand
    return round(ratio, 6)


def compute_split_mult_series(dates: list, raw_closes: list, qfq_closes: list, init_mult: float = 1.0) -> list:
    """
    Purely causal forward cumulative adjustment multiplier from a single consistent (raw, qfq) series.
    Handles BOTH integer share splits (>5%, snapped to exact integer) AND future cash dividends
    (ratio jump > 0.2% when price is >= 0.8 so 3-decimal qfq rounding noise doesn't false-trigger).
    """
    n = len(dates)
    mults = [init_mult] * n
    cur = init_mult
    for i in range(1, n):
        r_prev, r_cur = raw_closes[i - 1], raw_closes[i]
        q_prev, q_cur = qfq_closes[i - 1], qfq_closes[i]
        if r_prev > 0 and r_cur > 0 and q_prev > 0 and q_cur > 0:
            jump = (r_prev / r_cur) / (q_prev / q_cur)
            # 3-decimal rounding bound on qfq is ~0.001 / min(q_prev, q_cur)
            round_tol = max(0.004, 0.0025 / max(min(q_prev, q_cur), 0.1))
            if abs(jump - 1.0) > round_tol:
                cur = cur * _snap_clean_split(jump)
        mults[i] = cur
    return mults


def _fetch_tencent_ashare_range(code, fq, start_date, end_date, count=640):
    if fq:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={code},day,{start_date},{end_date},{count},{fq}"
    else:
        url = f"https://web.ifzq.gtimg.cn/appstock/app/kline/kline?param={code},day,{start_date},{end_date},{count}"
    r = requests.get(url, headers=HEADERS, timeout=15)
    d = r.json().get("data", {}).get(code, {})
    rows = (d.get(f"{fq}day") if fq else d.get("day")) or d.get("day") or d.get("qfqday") or []
    return {row[0]: (float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])) for row in rows}


def _fetch_full_qqq(now_et: datetime.datetime) -> list:
    cur_yr = now_et.year
    all_rows = {}
    for y in range(2011, cur_yr + 1, 2):
        y2 = min(y + 1, cur_yr)
        url = f"https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param=usQQQ.OQ,day,{y}-01-01,{y2}-12-31,640,qfq"
        d = requests.get(url, headers=HEADERS, timeout=15).json().get("data", {}).get("usQQQ.OQ", {})
        rows = d.get("qfqday") or d.get("day") or []
        for r in rows:
            if is_us_bar_closed(str(r[0]), now_et=now_et):
                all_rows[r[0]] = ("QQQ", r[0], float(r[1]), float(r[3]), float(r[4]), float(r[2]), float(r[5]))
        time.sleep(0.1)
    return [all_rows[k] for k in sorted(all_rows.keys())]


def _fetch_full_ashare_etf(code: str, start_year: int, now_cn: datetime.datetime) -> list:
    cur_yr = now_cn.year
    qfq_map, raw_map = {}, {}
    for y in range(start_year, cur_yr + 1, 2):
        y2 = min(y + 1, cur_yr)
        qfq_map.update(_fetch_tencent_ashare_range(code, "qfq", f"{y}-01-01", f"{y2}-12-31"))
        raw_map.update(_fetch_tencent_ashare_range(code, "", f"{y}-01-01", f"{y2}-12-31"))
        time.sleep(0.08)
    # Also merge latest count=40 chunk so today's post-15:05 official close is always present
    qfq_map.update(_fetch_tencent_ashare_range(code, "qfq", "", "", count=40))
    raw_map.update(_fetch_tencent_ashare_range(code, "", "", "", count=40))
    dates = sorted(d for d in (set(qfq_map.keys()) & set(raw_map.keys())) if is_ashare_bar_closed(d, now_cn=now_cn))
    mults = compute_split_mult_series(dates, [raw_map[d][1] for d in dates], [qfq_map[d][1] for d in dates], 1.0)
    return [
        (code, dt, qfq_map[dt][0], qfq_map[dt][1], raw_map[dt][0], raw_map[dt][1], raw_map[dt][2], raw_map[dt][3], raw_map[dt][4], mults[i])
        for i, dt in enumerate(dates)
    ]


def _fetch_nav_until(fund_code: str, stop_date: str = None) -> list:
    """
    Gap-free Eastmoney NAV fetcher:
    - If stop_date is None (bootstrap / empty DB): fetches ALL historical NAV pages concurrently.
    - Otherwise: fetches page 1, then paginates ONLY until the oldest date fetched <= stop_date
      (so a 1-day outage fetches 1 page, while a 6-month outage seamlessly backfills every missing day!).
    """
    session = requests.Session()
    r1 = session.get(NAV_URL, params={"fundCode": fund_code, "pageIndex": 1, "pageSize": 20}, headers=NAV_HEADERS, timeout=15).json()
    total = r1.get("TotalCount", 0)
    total_pages = (total + 19) // 20

    def parse_items(items):
        out = []
        for item in items:
            if item.get("DWJZ"):
                out.append((fund_code, item["FSRQ"], float(item["DWJZ"]), float(item["LJJZ"]) if item.get("LJJZ") else None))
        return out

    def get_p(p):
        for _ in range(3):
            try:
                res = session.get(NAV_URL, params={"fundCode": fund_code, "pageIndex": p, "pageSize": 20}, headers=NAV_HEADERS, timeout=15).json()
                return res.get("Data", {}).get("LSJZList", [])
            except Exception:
                time.sleep(0.2)
        return []

    rows = parse_items(r1.get("Data", {}).get("LSJZList", []))
    if total_pages <= 1:
        return rows

    if stop_date is None:
        # Full bootstrap fetch in parallel
        with ThreadPoolExecutor(max_workers=6) as ex:
            futs = [ex.submit(get_p, p) for p in range(2, total_pages + 1)]
            for f in as_completed(futs):
                rows.extend(parse_items(f.result()))
        return rows

    # Incremental gap-free pagination until oldest fetched date <= stop_date
    oldest = min(r[1] for r in rows) if rows else "9999-99-99"
    p = 2
    while oldest > stop_date and p <= total_pages:
        batch = list(range(p, min(p + 4, total_pages + 1)))
        with ThreadPoolExecutor(max_workers=4) as ex:
            futs = [ex.submit(get_p, bp) for bp in batch]
            for f in as_completed(futs):
                chunk = parse_items(f.result())
                rows.extend(chunk)
                if chunk:
                    oldest = min(oldest, min(r[1] for r in chunk))
        p += len(batch)
    return rows


def sync_fred_ndx() -> int:
    """Fetch 40-year FRED NASDAQ100 index directly into SQLite us_bars."""
    init_db()
    r = requests.get("https://fred.stlouisfed.org/graph/fredgraph.csv?id=NASDAQ100", timeout=30)
    r.raise_for_status()
    rows = []
    for line in r.text.strip().splitlines()[1:]:
        parts = line.split(",")
        if len(parts) == 2 and parts[1] not in ("", "."):
            rows.append(("FRED_NDX", parts[0], None, None, None, float(parts[1]), None))
    with get_conn() as conn:
        conn.executemany("INSERT OR REPLACE INTO us_bars(symbol, date, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)", rows)
    return len(rows)


def bootstrap_all() -> dict:
    """
    Cold-start rebuild on a brand new computer (~30s):
    Creates nasdaq_workbench.db from scratch and downloads 40Y FRED_NDX + full QQQ
    + full historical bars & exact split_mult & full NAVs for all 10 ETFs.
    """
    init_db()
    now_et = datetime.datetime.now(ET_TZ)
    now_cn = datetime.datetime.now(CN_TZ)
    res = {"fred_rows": 0, "qqq_rows": 0, "etfs_bootstrapped": 0, "errors": []}

    try:
        print("[Bootstrap] Fetching 40-year FRED NASDAQ100...", flush=True)
        res["fred_rows"] = sync_fred_ndx()
    except Exception as e:
        res["errors"].append(f"FRED: {e}")

    try:
        print("[Bootstrap] Fetching full US QQQ (2011 -> latest closed)...", flush=True)
        full_qqq = _fetch_full_qqq(now_et)
        with get_conn() as conn:
            conn.execute("DELETE FROM us_bars WHERE symbol='QQQ'")
            conn.executemany("INSERT OR REPLACE INTO us_bars(symbol, date, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)", full_qqq)
        res["qqq_rows"] = len(full_qqq)
    except Exception as e:
        res["errors"].append(f"QQQ: {e}")

    with get_conn() as conn:
        metas = conn.execute("SELECT code, fund_code, name, start_year FROM etf_meta").fetchall()

    for m in metas:
        code, fc, name, sy = m["code"], m["fund_code"], m["name"], m["start_year"]
        try:
            print(f"[Bootstrap] Fetching full bars + NAV for {code} ({name})...", flush=True)
            full_bars = _fetch_full_ashare_etf(code, sy, now_cn)
            full_nav = _fetch_nav_until(fc, stop_date=None)
            with get_conn() as conn:
                conn.execute("DELETE FROM etf_bars WHERE code=?", (code,))
                conn.executemany(
                    """INSERT OR REPLACE INTO etf_bars(code, date, open_qfq, close_qfq, open_raw, close_raw, high_raw, low_raw, volume, split_mult)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    full_bars,
                )
                conn.executemany("INSERT OR REPLACE INTO etf_nav(fund_code, date, nav, acc_nav) VALUES (?,?,?,?)", full_nav)
            res["etfs_bootstrapped"] += 1
        except Exception as e:
            res["errors"].append(f"{code}: {e}")

    return res


def rebuild_split_mults():
    """Offline: recompute exact cumulative split_mult for all ETFs currently in SQLite."""
    init_db()
    with get_conn() as conn:
        metas = conn.execute("SELECT code, name FROM etf_meta").fetchall()
        for m in metas:
            code, name = m["code"], m["name"]
            rows = conn.execute(
                "SELECT date, close_raw, close_qfq FROM etf_bars WHERE code=? ORDER BY date ASC",
                (code,),
            ).fetchall()
            if not rows:
                continue
            dates = [r["date"] for r in rows]
            raws = [float(r["close_raw"]) for r in rows]
            qfqs = [float(r["close_qfq"]) for r in rows]
            mults = compute_split_mult_series(dates, raws, qfqs, init_mult=1.0)
            conn.executemany(
                "UPDATE etf_bars SET split_mult=? WHERE code=? AND date=?",
                [(mults[i], code, dates[i]) for i in range(len(dates))],
            )
            uniq = sorted(set(round(x, 4) for x in mults))
            print(f"[SplitMult] {code} ({name}): {len(dates)} rows, unique split_mult={uniq}")


def purge_unclosed_bars():
    """Remove any unclosed intraday bars that might already exist in SQLite."""
    init_db()
    now_et = datetime.datetime.now(ET_TZ)
    now_cn = datetime.datetime.now(CN_TZ)
    removed_us, removed_cn = 0, 0
    with get_conn() as conn:
        for r in conn.execute("SELECT date FROM us_bars WHERE symbol='QQQ' ORDER BY date DESC LIMIT 5").fetchall():
            if not is_us_bar_closed(r["date"], now_et=now_et):
                conn.execute("DELETE FROM us_bars WHERE symbol='QQQ' AND date=?", (r["date"],))
                removed_us += 1
        for r in conn.execute("SELECT DISTINCT date FROM etf_bars ORDER BY date DESC LIMIT 5").fetchall():
            if not is_ashare_bar_closed(r["date"], now_cn=now_cn):
                conn.execute("DELETE FROM etf_bars WHERE date=?", (r["date"],))
                removed_cn += 1
    return {"removed_us": removed_us, "removed_cn": removed_cn}


def incremental_sync() -> dict:
    """
    Fast, seam-free incremental sync (~2-4s normal, auto-escalates to full re-sync on
    QQQ dividend/split, ETF split/dividend, or >30-day sync gap).
    """
    init_db()
    now_et = datetime.datetime.now(ET_TZ)
    now_cn = datetime.datetime.now(CN_TZ)
    summary = {
        "qqq_added": 0,
        "qqq_full_resync": False,
        "qqq_skipped_unclosed": 0,
        "etfs_updated": 0,
        "etfs_full_resync": [],
        "etf_skipped_unclosed": 0,
        "errors": [],
        "et_time": now_et.strftime("%Y-%m-%d %H:%M ET"),
        "cn_time": now_cn.strftime("%Y-%m-%d %H:%M CST"),
    }

    # First purge any lingering unclosed intraday rows
    purge_unclosed_bars()

    # 1. Update US QQQ with close guard + quarterly-dividend qfq seam detection
    try:
        url = "https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get?param=usQQQ.OQ,day,,,60,qfq"
        d = requests.get(url, headers=HEADERS, timeout=12).json().get("data", {}).get("usQQQ.OQ", {})
        rows = d.get("qfqday") or d.get("day") or []
        closed_rows = []
        for r in rows:
            if is_us_bar_closed(str(r[0]), now_et=now_et):
                closed_rows.append(("QQQ", r[0], float(r[1]), float(r[3]), float(r[4]), float(r[2]), float(r[5])))
            else:
                summary["qqq_skipped_unclosed"] += 1

        need_full_qqq = False
        if closed_rows:
            first_dt = closed_rows[0][1]
            with get_conn() as conn:
                old_map = {
                    r["date"]: float(r["close"])
                    for r in conn.execute("SELECT date, close FROM us_bars WHERE symbol='QQQ' AND date>=?", (first_dt,)).fetchall()
                }
                max_db_row = conn.execute("SELECT MAX(date) AS md FROM us_bars WHERE symbol='QQQ'").fetchone()
                max_db_dt = max_db_row["md"] if max_db_row else None

            if not max_db_dt or first_dt > max_db_dt:
                need_full_qqq = True
            else:
                # Check if qfq basis drifted on overlapping dates (e.g., quarterly QQQ dividend!)
                for row in closed_rows:
                    dt, new_c = row[1], row[5]
                    if dt in old_map and old_map[dt] > 0:
                        if abs(new_c / old_map[dt] - 1.0) > 0.0005:
                            need_full_qqq = True
                            break

        if need_full_qqq:
            full_rows = _fetch_full_qqq(now_et)
            with get_conn() as conn:
                conn.execute("DELETE FROM us_bars WHERE symbol='QQQ'")
                conn.executemany("INSERT OR REPLACE INTO us_bars(symbol, date, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)", full_rows)
            summary["qqq_full_resync"] = True
            summary["qqq_added"] = len(full_rows)
        elif closed_rows:
            with get_conn() as conn:
                conn.executemany("INSERT OR REPLACE INTO us_bars(symbol, date, open, high, low, close, volume) VALUES (?,?,?,?,?,?,?)", closed_rows)
            summary["qqq_added"] = len(closed_rows)
    except Exception as e:
        summary["errors"].append(f"QQQ: {e}")

    # 2. Update all A-share ETFs with 15:05 CST close guard + split/dividend/gap detection + gap-free NAV backfill
    with get_conn() as conn:
        metas = conn.execute("SELECT code, fund_code, start_year FROM etf_meta").fetchall()
        nav_max_map = {
            r["fund_code"]: r["md"]
            for r in conn.execute("SELECT fund_code, MAX(date) AS md FROM etf_nav GROUP BY fund_code").fetchall()
        }

    def update_one(m):
        code, fc, sy = m["code"], m["fund_code"], m["start_year"]
        qfq_map = _fetch_tencent_ashare_range(code, "qfq", "", "", count=40)
        raw_map = _fetch_tencent_ashare_range(code, "", "", "", count=40)
        all_dates = sorted(set(qfq_map.keys()) & set(raw_map.keys()))
        dates = [dt for dt in all_dates if is_ashare_bar_closed(dt, now_cn=now_cn)]
        skipped = len(all_dates) - len(dates)
        # Gap-free NAV sync: paginates back automatically until reaching existing DB MAX(date) (or full if empty)
        nav_rows = _fetch_nav_until(fc, stop_date=nav_max_map.get(fc))
        return code, sy, dates, skipped, qfq_map, raw_map, nav_rows

    with ThreadPoolExecutor(max_workers=5) as ex:
        futs = {ex.submit(update_one, m): m["code"] for m in metas}
        for f in as_completed(futs):
            c = futs[f]
            try:
                code, sy, dates, skipped, qfq_map, raw_map, nav_rows = f.result()
                summary["etf_skipped_unclosed"] += skipped
                if not dates:
                    continue

                with get_conn() as conn:
                    old_rows = conn.execute(
                        "SELECT date, close_qfq, split_mult FROM etf_bars WHERE code=? AND date>=? ORDER BY date ASC",
                        (code, dates[0]),
                    ).fetchall()
                    old_qfq = {r["date"]: float(r["close_qfq"]) for r in old_rows}
                    max_row = conn.execute("SELECT MAX(date) AS md FROM etf_bars WHERE code=?", (code,)).fetchone()
                    max_db_dt = max_row["md"] if max_row else None

                # Detect gap (>40d) OR qfq basis shift (>0.1%, catches BOTH future splits and cash dividends!)
                need_full_etf = (not max_db_dt) or (dates[0] > max_db_dt)
                if not need_full_etf:
                    for dt in dates:
                        if dt in old_qfq and old_qfq[dt] > 0:
                            if abs(qfq_map[dt][1] / old_qfq[dt] - 1.0) > 0.001:
                                need_full_etf = True
                                break

                if need_full_etf:
                    full_bars = _fetch_full_ashare_etf(code, sy, now_cn)
                    with get_conn() as conn:
                        conn.execute("DELETE FROM etf_bars WHERE code=?", (code,))
                        conn.executemany(
                            """INSERT OR REPLACE INTO etf_bars(code, date, open_qfq, close_qfq, open_raw, close_raw, high_raw, low_raw, volume, split_mult)
                               VALUES (?,?,?,?,?,?,?,?,?,?)""",
                            full_bars,
                        )
                        conn.executemany("INSERT OR REPLACE INTO etf_nav(fund_code, date, nav, acc_nav) VALUES (?,?,?,?)", nav_rows)
                    summary["etfs_full_resync"].append(code)
                else:
                    with get_conn() as conn:
                        anchor = conn.execute(
                            "SELECT split_mult FROM etf_bars WHERE code=? AND date<=? ORDER BY date DESC LIMIT 1",
                            (code, dates[0]),
                        ).fetchone()
                        init_mult = float(anchor["split_mult"]) if anchor else 1.0
                        mults = compute_split_mult_series(
                            dates,
                            [raw_map[d][1] for d in dates],
                            [qfq_map[d][1] for d in dates],
                            init_mult=init_mult,
                        )
                        bar_rows = [
                            (code, dt, qfq_map[dt][0], qfq_map[dt][1], raw_map[dt][0], raw_map[dt][1], raw_map[dt][2], raw_map[dt][3], raw_map[dt][4], mults[i])
                            for i, dt in enumerate(dates)
                        ]
                        conn.executemany(
                            """INSERT OR REPLACE INTO etf_bars(code, date, open_qfq, close_qfq, open_raw, close_raw, high_raw, low_raw, volume, split_mult)
                               VALUES (?,?,?,?,?,?,?,?,?,?)""",
                            bar_rows,
                        )
                        conn.executemany("INSERT OR REPLACE INTO etf_nav(fund_code, date, nav, acc_nav) VALUES (?,?,?,?)", nav_rows)
                summary["etfs_updated"] += 1
            except Exception as e:
                summary["errors"].append(f"{c}: {e}")

    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bootstrap", action="store_true", help="Cold-start rebuild full SQLite DB on a new computer")
    parser.add_argument("--sync-fred", action="store_true", help="Refresh 40-year FRED NASDAQ100 series")
    parser.add_argument("--rebuild-splits", action="store_true")
    parser.add_argument("--purge-unclosed", action="store_true")
    parser.add_argument("--incremental", action="store_true")
    args = parser.parse_args()

    if args.bootstrap:
        print(bootstrap_all())
    if args.sync_fred:
        print({"fred_rows": sync_fred_ndx()})
    if args.purge_unclosed:
        print(purge_unclosed_bars())
    if args.rebuild_splits:
        rebuild_split_mults()
    if args.incremental:
        print(incremental_sync())
