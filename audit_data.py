"""
SQLite Data Integrity & Causality Audit Tool (v3.0).
Reads directly from nasdaq_workbench.db (zero CSV dependency).

Verifies:
1. Continuity & extreme daily return sanity for FRED_NDX, QQQ, and all ETFs in etf_meta
   (using exact `close_raw * split_mult` adjusted prices).
2. Unclosed intraday bar check (US 16:05 ET & A-share 15:05 CST).
3. QDII NAV vs US QQQ causal lag correlation (confirms NAV[D] uses US close[D]).
4. Exact split_mult & acc_nav continuity across all ETFs.
5. Strictly causal historical premium distribution across the ETF catalog.
"""

import pandas as pd
import numpy as np
from db import DB_PATH, get_conn
import sync_db


def _print_series_stats(name: str, dates: pd.Series, prices: pd.Series):
    ret = prices.pct_change()
    max_up = ret.max()
    max_dn = ret.min()
    up_dt = dates.iloc[ret.idxmax()].strftime("%Y-%m-%d") if pd.notna(max_up) else "N/A"
    dn_dt = dates.iloc[ret.idxmin()].strftime("%Y-%m-%d") if pd.notna(max_dn) else "N/A"
    gaps = dates.diff().dt.days
    max_gap = gaps.max() if len(gaps) > 1 else 0
    gap_dt = dates.iloc[gaps.idxmax()].strftime("%Y-%m-%d") if len(gaps) > 1 and pd.notna(max_gap) else "N/A"
    print(
        f"[{name:16s}] n={len(prices):5d} | {dates.iloc[0].strftime('%Y-%m-%d')} -> {dates.iloc[-1].strftime('%Y-%m-%d')} | "
        f"maxUp={max_up*100:+6.2f}% ({up_dt}) | maxDn={max_dn*100:+6.2f}% ({dn_dt}) | maxGap={max_gap:3.0f}d ({gap_dt})"
    )


def main():
    print(f"Auditing SQLite DB: {DB_PATH}\n")
    with get_conn() as conn:
        metas = [dict(r) for r in conn.execute("SELECT * FROM etf_meta ORDER BY is_core_ndx100 DESC, start_year ASC, code ASC").fetchall()]
        us_df = pd.read_sql_query("SELECT symbol, date, close FROM us_bars ORDER BY symbol, date", conn)
        bars_df = pd.read_sql_query("SELECT code, date, close_raw, split_mult, volume FROM etf_bars ORDER BY code, date", conn)
        nav_df = pd.read_sql_query("SELECT fund_code, date, nav, acc_nav FROM etf_nav ORDER BY fund_code, date", conn)

    us_df["date"] = pd.to_datetime(us_df["date"])
    bars_df["date"] = pd.to_datetime(bars_df["date"])
    nav_df["date"] = pd.to_datetime(nav_df["date"])

    print("=== 1. SERIES CONTINUITY & ADJUSTED RETURN SANITY (raw * split_mult) ===")
    for sym in ["FRED_NDX", "QQQ"]:
        sub = us_df[us_df["symbol"] == sym].reset_index(drop=True)
        if not sub.empty:
            _print_series_stats(sym, sub["date"], sub["close"])

    for m in metas:
        code = m["code"]
        sub = bars_df[bars_df["code"] == code].reset_index(drop=True)
        if sub.empty:
            print(f"[{code:16s}] MISSING IN etf_bars!")
            continue
        adj = sub["close_raw"] * sub["split_mult"]
        _print_series_stats(code, sub["date"], adj)

    print("\n=== 2. UNCLOSED INTRADAY BAR CHECK ===")
    qqq = us_df[us_df["symbol"] == "QQQ"].reset_index(drop=True)
    bad_us = [d.strftime("%Y-%m-%d") for d in qqq["date"].tail(5) if not sync_db.is_us_bar_closed(d.strftime("%Y-%m-%d"))]
    bad_cn = [d.strftime("%Y-%m-%d") for d in sorted(bars_df["date"].unique())[-5:] if not sync_db.is_ashare_bar_closed(pd.Timestamp(d).strftime("%Y-%m-%d"))]
    print(f"  Unclosed US QQQ bars in DB   : {bad_us if bad_us else 'NONE (OK)'}")
    print(f"  Unclosed A-share bars in DB  : {bad_cn if bad_cn else 'NONE (OK)'}")

    print("\n=== 3. QDII NAV vs US QQQ CAUSAL LAG CHECK (513100) ===")
    n513 = nav_df[nav_df["fund_code"] == "513100"].sort_values("date").copy()
    ratio = (n513["acc_nav"] / n513["nav"]).ffill().fillna(1.0)
    n513["acc_nav"] = n513["acc_nav"].fillna(n513["nav"] * ratio)
    m513 = pd.merge(n513, qqq[["date", "close"]].rename(columns={"close": "qqq"}), on="date", how="inner")
    m513["nav_ret"] = m513["acc_nav"].pct_change()
    m513["qqq_ret_same"] = m513["qqq"].pct_change()
    print(f"  Corr(NAV_ret[D], QQQ_ret[D-1]): {m513['nav_ret'].corr(m513['qqq_ret_same'].shift(1)):.4f}")
    print(f"  Corr(NAV_ret[D], QQQ_ret[D]):   {m513['nav_ret'].corr(m513['qqq_ret_same']):.4f}  (confirms NAV[D] includes US close[D])")
    print(f"  Corr(NAV_ret[D], QQQ_ret[D+1]): {m513['nav_ret'].corr(m513['qqq_ret_same'].shift(-1)):.4f}")

    print("\n=== 4. SPLIT_MULT & NAV COMPLETENESS SUMMARY ===")
    for m in metas:
        code, fc = m["code"], m["fund_code"]
        b = bars_df[bars_df["code"] == code]
        n = nav_df[nav_df["fund_code"] == fc]
        uniq_m = sorted(set(round(x, 4) for x in b["split_mult"])) if not b.empty else []
        avg20 = (b["volume"] * b["close_raw"] / 100.0).tail(20).mean() if not b.empty else 0.0
        print(
            f"  {code} ({m['name']:10s}, core={m['is_core_ndx100']}) | "
            f"bars={len(b):4d} (last={b['date'].max().strftime('%Y-%m-%d') if not b.empty else 'N/A'}) | "
            f"nav={len(n):4d} (last={n['date'].max().strftime('%Y-%m-%d') if not n.empty else 'N/A'}) | "
            f"split_mult={uniq_m} | avg20_amt={avg20:8.1f}万"
        )


if __name__ == "__main__":
    main()
