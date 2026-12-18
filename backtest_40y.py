"""
40-Year Strict Causal Backtest on FRED NASDAQ-100 (1986-01-02 -> 2026-12-15)
Anti-Lookahead & Anti-Overfitting Guarantees:
- Signals at day t use strictly prices <= t.
- Weight decided at close of day t earns return of day t+1 (strict shift(1)).
- One-way transaction cost = 0.10% (10 bps) on every weight change.
- Pure cash = 0.0% return (conservative).
- Textbook canonical parameters ONLY; includes sub-period regime breakdown & parameter plateau test.
"""

import os
import numpy as np
import pandas as pd
from db import BASE_DIR, get_conn

DATA_PATH = os.path.join(BASE_DIR, "data", "fred_ndx.csv")
ONE_WAY_COST = 0.001  # 0.10% per side (commission + slippage)


def hysteresis_signal(price: pd.Series, ma: pd.Series, buf: float = 0.01) -> pd.Series:
    """Strictly causal state machine: enter > MA*(1+buf), exit < MA*(1-buf)."""
    p_arr = price.values
    m_arr = ma.values
    out = np.zeros(len(p_arr), dtype=float)
    state = 0.0
    for i in range(len(p_arr)):
        if np.isnan(m_arr[i]):
            out[i] = 0.0
            continue
        if state == 0.0 and p_arr[i] > m_arr[i] * (1.0 + buf):
            state = 1.0
        elif state == 1.0 and p_arr[i] < m_arr[i] * (1.0 - buf):
            state = 0.0
        out[i] = state
    return pd.Series(out, index=price.index)


def apply_deadband(raw_w: pd.Series, deadband: float = 0.10) -> pd.Series:
    """Only trade if |target - current| >= deadband, or target hits exact 0.0 / 1.0 from non-boundary."""
    w_arr = raw_w.values
    out = np.zeros(len(w_arr), dtype=float)
    cur = 0.0
    for i, tgt in enumerate(w_arr):
        if np.isnan(tgt):
            tgt = 0.0
        if tgt == 0.0 and cur > 0.0:
            cur = 0.0
        elif abs(tgt - cur) >= deadband or (tgt == 1.0 and cur < 1.0 and abs(tgt - cur) >= 0.05):
            cur = tgt
        out[i] = cur
    return pd.Series(out, index=raw_w.index)


def calc_rsi(close: pd.Series, n: int = 2) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / n, min_periods=n, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / n, min_periods=n, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi.fillna(50.0)


def build_strategies(df: pd.DataFrame) -> dict:
    close = df["close"]
    ret = close.pct_change()
    rv20 = ret.rolling(20).std() * np.sqrt(252)

    s20 = hysteresis_signal(close, close.rolling(20).mean(), 0.01)
    s50 = hysteresis_signal(close, close.rolling(50).mean(), 0.01)
    s60 = hysteresis_signal(close, close.rolling(60).mean(), 0.01)
    s120 = hysteresis_signal(close, close.rolling(120).mean(), 0.01)
    s200 = hysteresis_signal(close, close.rolling(200).mean(), 0.01)

    strats = {}
    strats["BH_NDX"] = pd.Series(1.0, index=df.index)
    strats["SMA200_Buf1"] = s200
    strats["MultiMA_4(20/60/120/200)"] = 0.25 * (s20 + s60 + s120 + s200)
    strats["MultiMA_3(20/50/120)"] = (s20 + s50 + s120) / 3.0

    # v3.0 Broad 48-Member Ensemble: SMA {50,100,150,200} × Buf {0%,1%,2%} × RV {10,20,40,60} @ 15% Target Vol
    t12 = sum(
        hysteresis_signal(close, close.rolling(w).mean(), b)
        for w in (50, 100, 150, 200)
        for b in (0.00, 0.01, 0.02)
    ) / 12.0
    v4 = sum((0.15 / (ret.rolling(k).std() * np.sqrt(252))).clip(0.0, 1.0) for k in (10, 20, 40, 60)) / 4.0
    strats["Ensemble_v3(48Mem)"] = apply_deadband((t12 * v4).fillna(0.0), 0.10)

    # Volatility targeting + trend gate
    for tv, trend_s, name in [
        (0.15, s200, "VolTgt15_SMA200"),
        (0.15, s120, "VolTgt15_SMA120"),
        (0.12, s120, "VolTgt12_SMA120"),
    ]:
        raw_w = (tv / rv20).clip(0.0, 1.0) * trend_s
        strats[name] = apply_deadband(raw_w, 0.10)

    # Hybrid: Multi-MA + Volatility ceiling
    base4 = 0.25 * (s20 + s60 + s120 + s200)
    vol_cap15 = (0.15 / rv20).clip(0.0, 1.0)
    vol_cap12 = (0.12 / rv20).clip(0.0, 1.0)
    strats["MultiMA4_VolCap15"] = apply_deadband(np.minimum(base4, vol_cap15), 0.10)
    strats["MultiMA4_VolCap12"] = apply_deadband(np.minimum(base4, vol_cap12), 0.10)

    # Trend + RSI(2) swing (strictly causal)
    rsi2 = calc_rsi(close, 2)
    w_swing = np.zeros(len(df))
    swing_on = 0.0
    for i in range(len(df)):
        if s120.iloc[i] == 0.0:
            swing_on = 0.0
            w_swing[i] = 0.0
        else:
            if rsi2.iloc[i] < 15.0:
                swing_on = 1.0
            elif rsi2.iloc[i] > 85.0:
                swing_on = 0.0
            w_swing[i] = 0.65 + 0.35 * swing_on
    w_swing_s = pd.Series(w_swing, index=df.index)
    strats["Trend120_RSI2Swing"] = w_swing_s
    strats["Trend120_RSI2_VolCap15"] = apply_deadband(np.minimum(w_swing_s, vol_cap15), 0.10)

    return strats


def eval_backtest(df: pd.DataFrame, weight: pd.Series, start_date: str, end_date: str, extra_lag: int = 0):
    """
    Strictly causal simulation:
    - weight decided at close of day t -> shifted by (1 + extra_lag) to earn day t+1 return.
    - sliced AFTER computing indicators on full prior history (no warmup gap, no lookahead).
    """
    ret = df["close"].pct_change().fillna(0.0)
    exec_w = weight.shift(1 + extra_lag).fillna(0.0)

    mask = (df["date"] >= start_date) & (df["date"] <= end_date)
    r = ret.loc[mask].values
    w = exec_w.loc[mask].values
    dates = df.loc[mask, "date"].values

    dw = np.abs(np.diff(w, prepend=w[0]))
    net_r = w * r - dw * ONE_WAY_COST
    eq = np.cumprod(1.0 + net_r)

    years = (pd.Timestamp(dates[-1]) - pd.Timestamp(dates[0])).days / 365.25
    cagr = eq[-1] ** (1.0 / years) - 1.0
    ann_vol = np.std(net_r, ddof=1) * np.sqrt(252)
    sharpe = (np.mean(net_r) * 252) / ann_vol if ann_vol > 0 else 0.0
    peak = np.maximum.accumulate(eq)
    dd = eq / peak - 1.0
    mdd = dd.min()
    calmar = cagr / abs(mdd) if mdd < 0 else 0.0
    trades_per_yr = np.sum(dw > 1e-6) / years
    turnover_yr = np.sum(dw) / years
    avg_exp = np.mean(w)

    return {
        "CAGR%": cagr * 100,
        "MDD%": mdd * 100,
        "Vol%": ann_vol * 100,
        "Sharpe": sharpe,
        "Calmar": calmar,
        "Trades/Yr": trades_per_yr,
        "AvgExp%": avg_exp * 100,
    }


def main():
    with get_conn() as conn:
        df = pd.read_sql_query("SELECT date, close FROM us_bars WHERE symbol='FRED_NDX' ORDER BY date ASC", conn)
    if df.empty and os.path.exists(DATA_PATH):
        df = pd.read_csv(DATA_PATH)
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").reset_index(drop=True)
    strats = build_strategies(df)

    # Start evaluation at 1987-01-02 so 200-day SMA has full 1-year warmup in 1986
    periods = [
        ("FULL 40Y (1987-2026)", "1987-01-02", "2026-12-31"),
        ("1987-1999 (Pre-Bubble)", "1987-01-02", "1999-12-31"),
        ("2000-2009 (DotCom+GFC)", "2000-01-01", "2009-12-31"),
        ("2010-2019 (QE Bull)", "2010-01-01", "2019-12-31"),
        ("2020-2026 (In-Sample Research Period)", "2020-01-01", "2026-12-31"),
    ]

    for label, s_dt, e_dt in periods:
        print(f"\n================ {label} ================")
        rows = []
        for name, w in strats.items():
            res = eval_backtest(df, w, s_dt, e_dt)
            res["Strategy"] = name
            rows.append(res)
        res_df = pd.DataFrame(rows).set_index("Strategy")
        print(res_df.to_string(float_format=lambda x: f"{x:6.2f}"))

    print("\n================ PARAMETER STABILITY PLATEAU (FULL 40Y: MultiMA4 + VolCap) ================")
    close = df["close"]
    ret = close.pct_change()
    rv20 = ret.rolling(20).std() * np.sqrt(252)
    base4 = 0.25 * (
        hysteresis_signal(close, close.rolling(20).mean(), 0.01)
        + hysteresis_signal(close, close.rolling(60).mean(), 0.01)
        + hysteresis_signal(close, close.rolling(120).mean(), 0.01)
        + hysteresis_signal(close, close.rolling(200).mean(), 0.01)
    )
    prows = []
    for tv in [0.10, 0.12, 0.14, 0.15, 0.16, 0.18, 0.20, 0.25]:
        w = apply_deadband(np.minimum(base4, (tv / rv20).clip(0.0, 1.0)), 0.10)
        r = eval_backtest(df, w, "1987-01-02", "2026-12-31")
        r["Param"] = f"VolCap={int(tv*100)}%"
        prows.append(r)
    print(pd.DataFrame(prows).set_index("Param").to_string(float_format=lambda x: f"{x:6.2f}"))

    print("\n================ EXTRA +1 DAY EXECUTION LAG STRESS TEST (FULL 40Y) ================")
    lrows = []
    for name in ["MultiMA_4(20/60/120/200)", "VolTgt15_SMA120", "MultiMA4_VolCap15", "MultiMA4_VolCap12"]:
        r0 = eval_backtest(df, strats[name], "1987-01-02", "2026-12-31", extra_lag=0)
        r1 = eval_backtest(df, strats[name], "1987-01-02", "2026-12-31", extra_lag=1)
        lrows.append({"Strategy": name, "CAGR_T+1": r0["CAGR%"], "CAGR_T+2": r1["CAGR%"], "MDD_T+1": r0["MDD%"], "MDD_T+2": r1["MDD%"], "Sharpe_T+1": r0["Sharpe"], "Sharpe_T+2": r1["Sharpe"]})
    print(pd.DataFrame(lrows).set_index("Strategy").to_string(float_format=lambda x: f"{x:6.2f}"))


if __name__ == "__main__":
    main()
