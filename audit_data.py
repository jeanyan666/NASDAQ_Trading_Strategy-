"""
Audit cached datasets for:
1. Completeness, continuity, abnormal daily returns (split/dividend errors)
2. Consistency between Tencent qfq price and Eastmoney acc_nav
3. Exact causal lag between Eastmoney QDII NAV date (FSRQ) and US QQQ date
4. Historical daily premium distribution (raw close vs unit NAV, and causal IOPV vs raw open/close)
"""

import os
import pandas as pd
import numpy as np

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")


def audit_series(path, name, col="close"):
    df = pd.read_csv(path)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").reset_index(drop=True)
    ret = df[col].pct_change()
    max_up = ret.max()
    max_dn = ret.min()
    max_up_dt = df.loc[ret.idxmax(), "date"].strftime("%Y-%m-%d")
    max_dn_dt = df.loc[ret.idxmin(), "date"].strftime("%Y-%m-%d")
    gaps = df["date"].diff().dt.days
    max_gap = gaps.max()
    max_gap_dt = df.loc[gaps.idxmax(), "date"].strftime("%Y-%m-%d")
    print(f"[{name:16s}] n={len(df):5d} | {df['date'].iloc[0].strftime('%Y-%m-%d')} -> {df['date'].iloc[-1].strftime('%Y-%m-%d')} | "
          f"maxUp={max_up*100:+6.2f}% ({max_up_dt}) | maxDn={max_dn*100:+6.2f}% ({max_dn_dt}) | maxGap={max_gap:.0f}d ({max_gap_dt})")
    return df


def main():
    print("=== 1. SERIES CONTINUITY & SANITY CHECK ===")
    ndx = audit_series(f"{DATA_DIR}/fred_ndx.csv", "FRED_NDX")
    qqq = audit_series(f"{DATA_DIR}/us_qqq.csv", "US_QQQ")
    etfs = ["sh513100", "sz159941", "sh513300", "sh513110", "sz159632", "sz159509"]
    for c in etfs:
        audit_series(f"{DATA_DIR}/{c}_qfq.csv", f"{c}_qfq")

    print("\n=== 2. QDII NAV vs US QQQ CAUSAL LAG CHECK (513100) ===")
    nav = pd.read_csv(f"{DATA_DIR}/nav_513100.csv")
    nav["date"] = pd.to_datetime(nav["date"])
    raw = pd.read_csv(f"{DATA_DIR}/sh513100_raw.csv")
    raw["date"] = pd.to_datetime(raw["date"])
    qfq = pd.read_csv(f"{DATA_DIR}/sh513100_qfq.csv")
    qfq["date"] = pd.to_datetime(qfq["date"])

    m = pd.merge(nav, qqq[["date", "close"]].rename(columns={"close": "qqq"}), on="date", how="inner")
    m["nav_ret"] = m["acc_nav"].pct_change()
    m["qqq_ret_same"] = m["qqq"].pct_change()
    m["qqq_ret_lag1"] = m["qqq_ret_same"].shift(1)
    m["qqq_ret_lead1"] = m["qqq_ret_same"].shift(-1)
    print(f"Corr(NAV_ret[D], QQQ_ret[D-1]): {m['nav_ret'].corr(m['qqq_ret_lag1']):.4f}")
    print(f"Corr(NAV_ret[D], QQQ_ret[D]):   {m['nav_ret'].corr(m['qqq_ret_same']):.4f}")
    print(f"Corr(NAV_ret[D], QQQ_ret[D+1]): {m['nav_ret'].corr(m['qqq_ret_lead1']):.4f}")

    print("\n=== 3. RAW CLOSE vs UNIT NAV PREMIUM CHECK (ALL A-SHARE ETFs) ===")
    for c in etfs:
        fc = c[2:]
        r_df = pd.read_csv(f"{DATA_DIR}/{c}_raw.csv")
        n_df = pd.read_csv(f"{DATA_DIR}/nav_{fc}.csv")
        r_df["date"] = pd.to_datetime(r_df["date"])
        n_df["date"] = pd.to_datetime(n_df["date"])
        # Align raw close on D with NAV on D-1 (the latest US close before A-share day D!)
        # Wait: let's check both raw(D)/nav(D)-1 and raw(D)/nav(D-1)-1
        n_df["nav_prev"] = n_df["nav"].shift(1)
        mm = pd.merge(r_df, n_df, on="date", how="inner")
        prem_same = mm["close"] / mm["nav"] - 1
        prem_prev = mm["close"] / mm["nav_prev"] - 1
        print(f"[{c}] n={len(mm):4d} | Close(D)/NAV(D)-1: med={prem_same.median()*100:+5.2f}%, p95={prem_same.quantile(0.95)*100:+5.2f}%, max={prem_same.max()*100:+6.2f}% | "
              f"Close(D)/NAV(D-1)-1: med={prem_prev.median()*100:+5.2f}%, p95={prem_prev.quantile(0.95)*100:+5.2f}%, max={prem_prev.max()*100:+6.2f}%")

    print("\n=== 4. QFQ PRICE RETURN vs ACC_NAV RETURN CHECK (513100) ===")
    mm2 = pd.merge(qfq[["date", "close"]], nav[["date", "acc_nav"]], on="date", how="inner")
    r_qfq = mm2["close"].iloc[-1] / mm2["close"].iloc[0] - 1
    r_nav = mm2["acc_nav"].iloc[-1] / mm2["acc_nav"].iloc[0] - 1
    print(f"513100 ({mm2['date'].iloc[0].strftime('%Y-%m-%d')} -> {mm2['date'].iloc[-1].strftime('%Y-%m-%d')}): "
          f"QFQ total ret = {r_qfq*100:.1f}%, ACC_NAV total ret = {r_nav*100:.1f}%")


if __name__ == "__main__":
    main()
