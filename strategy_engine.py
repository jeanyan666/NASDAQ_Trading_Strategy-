"""
Core Quantitative Strategy Engine & Live Quote Monitor backed by SQLite (v3.0).

All second-round independent audit findings resolved:
1. True Broad 48-Member Ensemble (`strategy_mode='ensemble'`, frozen 2026-12-17):
   - Trend: SMA {50, 100, 150, 200} × Hysteresis Buffer {0%, 1%, 2%} (12 trend voters)
   - Vol  : RV windows {10, 20, 40, 60} days @ fixed 15% target volatility (4 real vol windows)
   - Eliminates both narrow peak-neighborhood picking and `{12,15,18%}` linear pseudo-diversification.
2. Zero Holiday Look-Ahead in NAV-Basis Backtest (`sim_nav_causal`):
   - Multi-day holiday NAV return `acc_nav[D_i] / acc_nav[D_{i-1}] - 1` strictly uses the
     position locked in on `D_{i-1}` (which only saw `us_date < D_{i-1}`), never post-holiday US data!
3. Symmetric Control Variables on 6.1Y Dual-Basis & Unified Drifted-Weight Deadband:
   - Both 6.1Y Price-Basis and 6.1Y NAV-Basis apply the EXACT SAME high-premium guard (`P2/P1/none`)
     and the EXACT SAME 10% drifted-weight deadband on the A-share execution timeline.
4. Pre-Auction (09:15–09:25) & Weekend IOPV Timestamp Alignment:
   - Verifies A-share quote timestamp is strictly after `latest_qqq_date` close and >= 09:25 CST.
   - If stale/pre-auction, aligns IOPV to `us_date < px_date` so overnight US moves never fabricate fake premiums.
5. Frozen Parameters (`FROZEN_DEADBAND=0.10`, `FROZEN_SWAP_THRESH=0.02`, `ENSEMBLE_TARGET_VOL=0.15`)
   enforced identically across live dashboard and backtest.
"""

import re
import datetime
import requests
import numpy as np
import pandas as pd

from db import get_conn

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
}

# Frozen v3.0 Broad Ensemble Specification (Frozen 2026-12-17)
ENSEMBLE_SMAS = (50, 100, 150, 200)
ENSEMBLE_BUFS = (0.00, 0.01, 0.02)
ENSEMBLE_RVS = (10, 20, 40, 60)
ENSEMBLE_TARGET_VOL = 0.15
FROZEN_DEADBAND = 0.10
FROZEN_SWAP_THRESH = 0.02
MIN_AVG20_AMT_WAN = 3000.0  # Minimum 20-day avg daily turnover (3000万元) for eligible execution ETF
ONE_WAY_COST = 0.001


def hysteresis_signal(price: pd.Series, ma: pd.Series, buf: float = 0.01) -> pd.Series:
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


def should_rebalance_weight(tgt_w: float, cur_w: float, deadband: float = FROZEN_DEADBAND) -> bool:
    """Single unified deadband predicate used across 13.6Y, 6.1Y (Price & NAV), and Live Dashboard."""
    if tgt_w == 0.0 and cur_w > 0.01:
        return True
    if tgt_w >= 0.99 and cur_w < 0.95:
        return True
    return abs(tgt_w - cur_w) >= deadband


def calc_rsi(close: pd.Series, n: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / n, min_periods=n, adjust=False).mean()
    avg_loss = loss.ewm(alpha=1.0 / n, min_periods=n, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0, np.nan)
    return (100.0 - 100.0 / (1.0 + rs)).fillna(50.0)


def compute_prem_cap(p_min: float, guard_mode: str) -> float:
    """High-Premium Protection risk guardrail (retained as risk control, not alpha)."""
    if guard_mode == "P2":
        if p_min <= 0.04:
            return 1.0
        return float(np.clip(1.0 - (p_min - 0.04) / 0.12, 0.25, 1.0))
    elif guard_mode == "P1":
        if p_min > 0.10:
            return 0.40
        elif p_min > 0.05:
            return 0.70
        return 1.0
    return 1.0


def _clean_acc_nav(nav_df: pd.DataFrame) -> pd.DataFrame:
    df = nav_df.sort_values("date").copy()
    ratio = (df["acc_nav"] / df["nav"]).ffill().fillna(1.0)
    df["acc_nav"] = df["acc_nav"].fillna(df["nav"] * ratio)
    return df


def _parse_quote_datetime(qt_time: str, fallback_date: pd.Timestamp) -> tuple:
    """Parse Tencent quote timestamp '20261217150003' or '2026-12-17 收盘' -> (pd.Timestamp date, int HHMM)."""
    m = re.match(r"^(\d{4})(\d{2})(\d{2})(\d{2})(\d{2})", str(qt_time or "").strip())
    if m:
        dt = pd.Timestamp(f"{m.group(1)}-{m.group(2)}-{m.group(3)}")
        hhmm = int(m.group(4)) * 100 + int(m.group(5))
        return dt, hhmm
    return pd.Timestamp(fallback_date), 1500


def fetch_live_quotes(codes: list) -> dict:
    if not codes:
        return {}
    url = "https://qt.gtimg.cn/q=" + ",".join(codes)
    try:
        r = requests.get(url, headers=HEADERS, timeout=5)
        r.encoding = "gbk"
        out = {}
        for line in r.text.strip().splitlines():
            if '="' not in line:
                continue
            left, right = line.split('="', 1)
            code = left.replace("v_", "").strip()
            parts = right.rstrip('";').split("~")
            if len(parts) < 38:
                continue
            px = float(parts[3]) if parts[3] else 0.0
            prev_c = float(parts[4]) if parts[4] else 0.0
            o_px = float(parts[5]) if parts[5] else 0.0
            pct = float(parts[32]) if parts[32] else ((px / prev_c - 1) * 100 if prev_c > 0 else 0.0)
            amt_wan = float(parts[37]) if parts[37] else 0.0
            qt_time = parts[30] if len(parts) > 30 else ""
            if px > 0:
                out[code] = {
                    "price": px,
                    "prev_close": prev_c,
                    "open": o_px,
                    "pct_chg": pct,
                    "amount_wan": amt_wan,
                    "quote_time": qt_time,
                    "is_live": True,
                }
        return out
    except Exception:
        return {}


def load_qqq_df() -> pd.DataFrame:
    with get_conn() as conn:
        df = pd.read_sql_query(
            "SELECT date, open, high, low, close, volume FROM us_bars WHERE symbol='QQQ' ORDER BY date ASC",
            conn,
        )
    df["date"] = pd.to_datetime(df["date"])
    return df


def compute_qqq_indicators(qqq: pd.DataFrame, strategy_mode: str = "ensemble", target_vol: float = 0.15) -> pd.DataFrame:
    """Compute strictly causal US QQQ indicators and raw continuous target weight (deadband applied on A-share timeline)."""
    df = qqq.copy()
    c = df["close"]
    ret = c.pct_change()
    df["ret"] = ret
    df["sma20"] = c.rolling(20).mean()
    df["sma60"] = c.rolling(60).mean()
    df["sma120"] = c.rolling(120).mean()
    df["sma120_hi"] = df["sma120"] * 1.01
    df["sma120_lo"] = df["sma120"] * 0.99
    df["trend120"] = hysteresis_signal(c, df["sma120"], 0.01)

    for w in ENSEMBLE_SMAS:
        df[f"sma{w}"] = c.rolling(w).mean()
        # Track canonical 1% buffer state per SMA for concise UI vote display
        df[f"trend{w}"] = hysteresis_signal(c, df[f"sma{w}"], 0.01)

    for k in ENSEMBLE_RVS:
        df[f"rv{k}"] = ret.rolling(k).std() * np.sqrt(252)

    df["rsi2"] = calc_rsi(c, 2)
    df["rsi14"] = calc_rsi(c, 14)
    df["high252"] = c.rolling(252, min_periods=20).max()
    df["dd252"] = c / df["high252"] - 1.0
    df["ret5"] = c / c.shift(5) - 1.0
    df["ret20"] = c / c.shift(20) - 1.0
    df["ret60"] = c / c.shift(60) - 1.0

    # 48-member Broad Ensemble: 4 SMAs × 3 Buffers × 4 RV windows @ 15% Target Vol
    trend_12 = sum(
        hysteresis_signal(c, df[f"sma{w}"], b)
        for w in ENSEMBLE_SMAS
        for b in ENSEMBLE_BUFS
    )
    df["trend_votes_12"] = trend_12
    df["trend_votes_4"] = sum(df[f"trend{w}"] for w in ENSEMBLE_SMAS)
    ens_trend_frac = trend_12 / float(len(ENSEMBLE_SMAS) * len(ENSEMBLE_BUFS))
    ens_vol_scale = sum((ENSEMBLE_TARGET_VOL / df[f"rv{k}"]).clip(0.0, 1.0) for k in ENSEMBLE_RVS) / float(len(ENSEMBLE_RVS))
    df["ens_vol_scale"] = ens_vol_scale.fillna(0.0)
    df["rv_eff"] = (df["rv10"] + df["rv20"] + df["rv40"] + df["rv60"]) / 4.0
    df["ens_raw_w"] = (ens_trend_frac * ens_vol_scale).fillna(0.0)
    df["single_raw_w"] = ((target_vol / df["rv20"]).clip(0.0, 1.0) * df["trend120"]).fillna(0.0)

    df["raw_vol_w"] = df["ens_raw_w"] if strategy_mode == "ensemble" else df["single_raw_w"]
    return df


def compute_etf_radar_and_history(qqq_df: pd.DataFrame, use_live: bool = True) -> dict:
    """
    Strictly causal IOPV and premium computation:
    - Uses exact `raw * split_mult` vs `acc_nav` (zero bfill, zero 3-decimal qfq rounding).
    - Checks quote_time vs latest_qqq_date so 09:15-09:25 pre-auction or weekend stale prices
      align IOPV to `us_date < px_date` instead of fabricating fake overnight-gap premiums!
    """
    with get_conn() as conn:
        metas = [dict(r) for r in conn.execute("SELECT * FROM etf_meta ORDER BY is_core_ndx100 DESC, start_year ASC, code ASC").fetchall()]
        bars_df = pd.read_sql_query("SELECT * FROM etf_bars ORDER BY code, date", conn)
        nav_df = pd.read_sql_query("SELECT * FROM etf_nav ORDER BY fund_code, date", conn)

    bars_df["date"] = pd.to_datetime(bars_df["date"])
    nav_df["date"] = pd.to_datetime(nav_df["date"])

    qqq_s = qqq_df[["date", "close"]].sort_values("date").rename(columns={"date": "us_date", "close": "qqq_close"})
    latest_qqq_date = qqq_s["us_date"].iloc[-1]
    latest_qqq_close = float(qqq_s["qqq_close"].iloc[-1])

    live_quotes = fetch_live_quotes([m["code"] for m in metas]) if use_live else {}

    radar = []
    min_prem_hist_frames = []
    any_pre_auction_stale = False
    stale_reason = ""

    for m in metas:
        code, fc = m["code"], m["fund_code"]
        b = bars_df[bars_df["code"] == code].sort_values("date").copy()
        n = _clean_acc_nav(nav_df[nav_df["fund_code"] == fc])
        if b.empty or n.empty:
            continue

        b["open_adj"] = b["open_raw"] * b["split_mult"]
        b["close_adj"] = b["close_raw"] * b["split_mult"]

        latest_nav_row = n.iloc[-1]
        nav_dt = latest_nav_row["date"]
        unit_nav_val = float(latest_nav_row["nav"])
        acc_nav_val = float(latest_nav_row["acc_nav"])
        cur_split_mult = float(b["split_mult"].iloc[-1])

        lq = live_quotes.get(code)
        if lq:
            cur_px = lq["price"]
            pct_chg = lq["pct_chg"]
            amt_wan = lq["amount_wan"]
            qt_time = lq["quote_time"]
            is_live = True
            px_date, px_hhmm = _parse_quote_datetime(qt_time, b["date"].iloc[-1])
        else:
            cur_px = float(b["close_raw"].iloc[-1])
            prev_px = float(b["close_raw"].iloc[-2]) if len(b) >= 2 else cur_px
            pct_chg = (cur_px / prev_px - 1.0) * 100.0
            amt_wan = float(b["volume"].iloc[-1] * cur_px / 100.0)
            qt_time = b["date"].iloc[-1].strftime("%Y-%m-%d") + " 收盘"
            is_live = False
            px_date, px_hhmm = pd.Timestamp(b["date"].iloc[-1]), 1500

        # Timestamp sync check: has cur_px already priced in latest_qqq_date?
        price_synced_to_latest_us = (px_date > latest_qqq_date) and (px_hhmm >= 925)
        if price_synced_to_latest_us:
            iopv_us_close = latest_qqq_close
            iopv_us_date = latest_qqq_date
        else:
            # A-share quote has NOT priced in latest_qqq_date yet:
            # - On trading days 09:00-09:24, px_date is ALREADY today (> latest_qqq_date), while cur_px is yesterday's close -> roll back strictly < latest_qqq_date!
            # - On weekends / offline stale closes (px_date <= latest_qqq_date) -> roll back strictly < px_date!
            us_cutoff = latest_qqq_date if (px_date > latest_qqq_date and px_hhmm < 925) else px_date
            prior_us = qqq_s[qqq_s["us_date"] < us_cutoff]
            if not prior_us.empty:
                iopv_us_close = float(prior_us["qqq_close"].iloc[-1])
                iopv_us_date = prior_us["us_date"].iloc[-1]
            else:
                iopv_us_close = latest_qqq_close
                iopv_us_date = latest_qqq_date
            if m["is_core_ndx100"] == 1:
                any_pre_auction_stale = True
                stale_reason = (
                    f"当前 A 股报价时间为 {px_date.strftime('%Y-%m-%d')} {px_hhmm//100:02d}:{px_hhmm%100:02d}，"
                    f"尚未反映美股 {latest_qqq_date.strftime('%Y-%m-%d')} 最新收盘；溢价已自动按 {iopv_us_date.strftime('%Y-%m-%d')} 美股收盘对齐，避免假溢价，请于 09:25 集合竞价出价后刷新。"
                )

        qqq_at_nav_rows = qqq_s[qqq_s["us_date"] <= nav_dt]
        qqq_at_nav = float(qqq_at_nav_rows["qqq_close"].iloc[-1]) if not qqq_at_nav_rows.empty else iopv_us_close

        # Cash-dividend-proof live IOPV: anchor directly on unit NAV (avoids multiplicative split_mult vs additive acc_nav drift)
        b_at_nav = b[b["date"] <= nav_dt]
        bar_mult_at_nav = float(b_at_nav["split_mult"].iloc[-1]) if not b_at_nav.empty else cur_split_mult
        # Only divide unit NAV by split jump if a split occurred strictly AFTER nav_dt and unit NAV hasn't reflected it yet
        recent_split_ratio = (cur_split_mult / bar_mult_at_nav) if (bar_mult_at_nav > 0 and cur_split_mult / bar_mult_at_nav > 1.2) else 1.0
        est_iopv = (unit_nav_val / recent_split_ratio) * (iopv_us_close / qqq_at_nav)
        cur_prem = cur_px / est_iopv - 1.0

        # Historical strictly causal premium series (NAV lagged >=2 trading days, zero bfill)
        nav_u = pd.merge_asof(n.rename(columns={"date": "nav_date"}), qqq_s, left_on="nav_date", right_on="us_date", direction="backward")
        nav_u["nav_pub_date"] = nav_u["nav_date"].shift(-2)
        nav_pub = nav_u.dropna(subset=["nav_pub_date"]).sort_values("nav_pub_date")

        bh = pd.merge_asof(b, qqq_s.rename(columns={"us_date": "us_latest_date", "qqq_close": "qqq_latest"}),
                           left_on="date", right_on="us_latest_date", direction="backward", allow_exact_matches=False)
        bh = pd.merge_asof(bh, nav_pub[["nav_pub_date", "nav_date", "acc_nav", "qqq_close"]].rename(columns={"qqq_close": "qqq_at_nav"}),
                           left_on="date", right_on="nav_pub_date", direction="backward")
        bh["hist_acc_iopv"] = bh["acc_nav"] * (bh["qqq_latest"] / bh["qqq_at_nav"])
        bh["hist_prem"] = bh["close_adj"] / bh["hist_acc_iopv"] - 1.0
        bh.loc[bh["hist_prem"].abs() > 0.50, "hist_prem"] = np.nan

        if m["is_core_ndx100"] == 1:
            min_prem_hist_frames.append(bh.set_index("date")["hist_prem"].rename(code))

        valid_1y = bh["hist_prem"].dropna().tail(243)
        valid_3y = bh["hist_prem"].dropna().tail(729)
        pctile_1y = float((valid_1y < cur_prem).mean() * 100.0) if len(valid_1y) > 20 else None
        pctile_3y = float((valid_3y < cur_prem).mean() * 100.0) if len(valid_3y) > 20 else None

        # 20-day average daily turnover in 万元 (Tencent volume is in lots = 100 shares -> vol * px / 100)
        avg_amt20_wan = float((b["volume"] * b["close_raw"] / 100.0).tail(20).mean())
        liquid_ok = avg_amt20_wan >= MIN_AVG20_AMT_WAN

        radar.append({
            "code": code,
            "fund_code": fc,
            "name": m["name"],
            "is_core": bool(m["is_core_ndx100"]),
            "liquid_ok": liquid_ok,
            "avg_amt20_wan": round(avg_amt20_wan, 1),
            "note": m["note"],
            "price": round(cur_px, 3),
            "pct_chg": round(pct_chg, 2),
            "amount_wan": round(amt_wan, 1),
            "nav_date": nav_dt.strftime("%Y-%m-%d"),
            "nav_val": round(unit_nav_val / recent_split_ratio, 4),
            "est_iopv": round(est_iopv, 4),
            "prem_pct": round(cur_prem * 100.0, 2),
            "prem_raw": cur_prem,
            "pctile_1y": round(pctile_1y, 1) if pctile_1y is not None else None,
            "pctile_3y": round(pctile_3y, 1) if pctile_3y is not None else None,
            "quote_time": qt_time,
            "is_live": is_live,
            "price_synced_us": price_synced_to_latest_us,
        })

    # Sort core ETFs: liquid_ok first by lowest premium, then illiquid core ETFs
    core_list = sorted([x for x in radar if x["is_core"]], key=lambda x: (not x["liquid_ok"], x["prem_raw"]))
    watch_list = [x for x in radar if not x["is_core"]]
    eligible_core = [x for x in core_list if x["liquid_ok"]]
    best_core = eligible_core[0] if eligible_core else (core_list[0] if core_list else None)
    for item in core_list + watch_list:
        item["spread_vs_best_pct"] = round((item["prem_raw"] - best_core["prem_raw"]) * 100.0, 2) if best_core else 0.0

    hist_prem_series = []
    if min_prem_hist_frames:
        pm = pd.concat(min_prem_hist_frames, axis=1).sort_index()
        pm_recent = pm.tail(750)
        min_s = pm_recent.min(axis=1)
        med_s = pm_recent.median(axis=1)
        max_s = pm_recent.max(axis=1)
        for dt_idx in pm_recent.index:
            if pd.notna(min_s.loc[dt_idx]):
                hist_prem_series.append({
                    "date": dt_idx.strftime("%Y-%m-%d"),
                    "min_prem": round(float(min_s.loc[dt_idx]) * 100.0, 2),
                    "med_prem": round(float(med_s.loc[dt_idx]) * 100.0, 2),
                    "max_prem": round(float(max_s.loc[dt_idx]) * 100.0, 2),
                })

    return {
        "core_radar": core_list,
        "watch_radar": watch_list,
        "best_etf": best_core,
        "hist_prem_series": hist_prem_series,
        "latest_qqq_date": latest_qqq_date.strftime("%Y-%m-%d"),
        "is_live_quote": any(x["is_live"] for x in core_list),
        "prem_stale": any_pre_auction_stale,
        "prem_stale_reason": stale_reason,
    }


def get_dashboard_payload(strategy_mode: str = None, guard_mode: str = None, target_vol: float = None, range_key: str = "3y", use_live: bool = True) -> dict:
    with get_conn() as conn:
        pf = dict(conn.execute("SELECT * FROM portfolio_state WHERE id=1").fetchone())

    s_mode = strategy_mode or pf.get("strategy_mode") or "ensemble"
    g_mode = guard_mode or pf["guard_mode"] or "P2"
    t_vol = ENSEMBLE_TARGET_VOL if s_mode == "ensemble" else (float(target_vol) if target_vol is not None else float(pf["target_vol"]))
    # Frozen execution rules identical to backtest
    swap_thresh = FROZEN_SWAP_THRESH
    deadband = FROZEN_DEADBAND

    qqq_raw = load_qqq_df()
    qqq = compute_qqq_indicators(qqq_raw, strategy_mode=s_mode, target_vol=t_vol)
    last = qqq.iloc[-1]

    radar_info = compute_etf_radar_and_history(qqq_raw, use_live=use_live)
    best_etf = radar_info["best_etf"]
    all_radar_map = {x["code"]: x for x in (radar_info["core_radar"] + radar_info["watch_radar"])}

    p_min = best_etf["prem_raw"] if best_etf else 0.0
    prem_cap = compute_prem_cap(p_min, g_mode)
    raw_vol_w = float(last["raw_vol_w"])
    guarded_w = min(raw_vol_w, prem_cap)

    cash_rmb = float(pf["cash_rmb"])
    held_code = pf["held_code"] or ""
    held_shares = float(pf["held_shares"])
    held_item = all_radar_map.get(held_code) if held_code else None
    held_px = held_item["price"] if held_item else 0.0
    stock_val = held_shares * held_px
    total_assets = cash_rmb + stock_val
    cur_w = (stock_val / total_assets) if total_assets > 0 else 0.0

    votes_12 = int(last["trend_votes_12"])
    votes_4 = int(last["trend_votes_4"])
    trend_active = (votes_12 > 0) if s_mode == "ensemble" else bool(last["trend120"] > 0.5)
    need_exit = (not trend_active) and (held_shares > 0)

    need_swap = False
    swap_spread_pct = 0.0
    if held_item and best_etf and held_shares > 0 and best_etf["code"] != held_code:
        swap_spread_pct = round((held_item["prem_raw"] - best_etf["prem_raw"]) * 100.0, 2)
        if (held_item["prem_raw"] - best_etf["prem_raw"]) >= swap_thresh:
            need_swap = True

    diff_w = guarded_w - cur_w
    need_rebalance = should_rebalance_weight(guarded_w, cur_w, deadband)

    mode_label = "v3.0 宽域真集成 (4均线×3缓冲×4波动窗)" if s_mode == "ensemble" else f"单点对照 VolTgt{int(t_vol*100)}_SMA120"

    if need_exit:
        action_code = "EXIT"
        action_level = "danger"
        if s_mode == "ensemble":
            action_title = "趋势全部跌破 (0/12) · 建议清仓转纯现金"
            action_desc = f"美股 QQQ (${last['close']:.2f}) 当前 12 组趋势投票全部归零（0/12），请卖出全部 {int(held_shares)} 股 {held_item['name']}({held_code})，转纯现金防守。"
        else:
            action_title = "跌破 SMA120 下轨 · 建议清仓转纯现金"
            action_desc = f"美股 QQQ (${last['close']:.2f}) 已跌破 SMA120 下轨 (${last['sma120_lo']:.2f})，请卖出全部 {int(held_shares)} 股 {held_item['name']}({held_code})，转纯现金防守。"
        order_detail = {"side": "SELL_ALL", "target_code": held_code, "target_name": held_item["name"], "delta_shares": -int(held_shares), "delta_rmb": -round(stock_val, 0)}
    elif need_swap and guarded_w > 0:
        action_code = "SWAP"
        action_level = "warning"
        tgt_val = guarded_w * total_assets
        buy_shares = int((tgt_val / best_etf["price"]) // 100 * 100) if best_etf["price"] > 0 else 0
        action_title = f"触发 ≥{swap_thresh*100:.0f}% 溢价换仓 · 规避 +{swap_spread_pct:.2f}% 溢价差"
        action_desc = (
            f"当前持有 {held_item['name']}({held_code}, 溢价 {held_item['prem_pct']:+.2f}%) "
            f"比最便宜的 {best_etf['name']}({best_etf['code']}, 溢价 {best_etf['prem_pct']:+.2f}%) 贵 {swap_spread_pct:.2f}%。"
            f"建议盘中 T+0 全部卖出 {held_code}，同步买入约 {buy_shares} 股 {best_etf['code']}（目标仓位 {guarded_w*100:.0f}%）。"
        )
        order_detail = {"side": "SWAP", "sell_code": held_code, "sell_shares": int(held_shares), "target_code": best_etf["code"], "target_name": best_etf["name"], "target_shares": buy_shares, "target_rmb": round(buy_shares * best_etf["price"], 0)}
    elif need_rebalance:
        exec_item = held_item if (held_item and diff_w < 0) else best_etf
        if not held_item and diff_w > 0:
            exec_item = best_etf
        delta_rmb = diff_w * total_assets
        raw_shares = abs(delta_rmb) / exec_item["price"] if (exec_item and exec_item["price"] > 0) else 0
        lot_shares = int(round(raw_shares / 100.0) * 100)
        if diff_w > 0:
            action_code = "BUY"
            action_level = "success" if p_min <= 0.05 else "warning"
            action_title = f"建议加仓至 {guarded_w*100:.0f}%（优先买 {exec_item['name']}）"
            action_desc = (
                f"[{mode_label}] 当前仓位 {cur_w*100:.1f}% → 目标仓位 {guarded_w*100:.1f}%（偏差 {diff_w*100:+.1f}% 超过 10% 死区）。"
                f"建议买入 {exec_item['name']}({exec_item['code']}, 溢价 {exec_item['prem_pct']:+.2f}%) 约 {lot_shares} 股（约 ¥{lot_shares*exec_item['price']:,.0f}）。"
            )
            if prem_cap < raw_vol_w:
                action_desc += f" ⚠️ 高溢价风控({g_mode})生效：全市场最低溢价 {p_min*100:+.2f}%，上限从 {raw_vol_w*100:.0f}% 压至 {prem_cap*100:.0f}%。"
            order_detail = {"side": "BUY", "target_code": exec_item["code"], "target_name": exec_item["name"], "delta_shares": lot_shares, "delta_rmb": round(lot_shares * exec_item["price"], 0)}
        else:
            action_code = "SELL"
            action_level = "warning"
            action_title = f"建议减仓至 {guarded_w*100:.0f}%（风控降仓）"
            action_desc = (
                f"[{mode_label}] 当前仓位 {cur_w*100:.1f}% → 目标仓位 {guarded_w*100:.1f}%（偏差 {diff_w*100:+.1f}% 超过 10% 死区）。"
                f"建议卖出 {exec_item['name']}({exec_item['code']}) 约 {lot_shares} 股（约 ¥{lot_shares*exec_item['price']:,.0f}），转纯现金。"
            )
            order_detail = {"side": "SELL", "target_code": exec_item["code"], "target_name": exec_item["name"], "delta_shares": -lot_shares, "delta_rmb": -round(lot_shares * exec_item["price"], 0)}
    else:
        action_code = "HOLD"
        action_level = "neutral"
        action_title = "维持现有仓位 · 今日无需操作"
        action_desc = (
            f"[{mode_label}] 当前仓位 {cur_w*100:.1f}% 与目标仓位 {guarded_w*100:.1f}% 偏差为 {diff_w*100:+.1f}%（在 10% 冻结死区内），"
            f"且无 ≥{swap_thresh*100:.0f}% 溢价换仓触发，安心观望或持有即可。"
        )
        order_detail = {"side": "HOLD", "delta_shares": 0, "delta_rmb": 0}

    # Build consistent 12-vote breakdown (4 SMAs × 3 Buffers) so UI items ALWAYS sum exactly to trend_votes_12!
    sma_status = []
    all_triggers = []
    cur_c = float(last["close"])
    for w in ENSEMBLE_SMAS:
        ma_v = float(last[f"sma{w}"])
        v3 = 0
        for b in ENSEMBLE_BUFS:
            st_b = bool(hysteresis_signal(qqq["close"], qqq[f"sma{w}"], b).iloc[-1] > 0.5)
            if st_b:
                v3 += 1
            trig_px = ma_v * (1.0 - b if st_b else 1.0 + b)
            dist_p = (cur_c / trig_px - 1.0) * 100.0
            all_triggers.append({
                "window": w,
                "buf_pct": int(round(b * 100)),
                "bull": st_b,
                "trigger": round(trig_px, 2),
                "dist_pct": round(dist_p, 2),
            })
        sma_status.append({
            "window": w,
            "ma": round(ma_v, 2),
            "votes_3": v3,
            "bull": v3 >= 2,
        })

    if s_mode == "ensemble":
        nearest = min(all_triggers, key=lambda x: abs(x["dist_pct"]))
        dir_txt = "最近减仓" if nearest["bull"] else "最近加仓"
        b_sign = ("-" if nearest["bull"] else "+") + f"{nearest['buf_pct']}%" if nearest["buf_pct"] > 0 else "0%"
        trigger_label = f"{dir_txt}(SMA{nearest['window']} {b_sign})"
        trigger_px = nearest["trigger"]
        dist_trigger_pct = nearest["dist_pct"]
    else:
        st120 = bool(last["trend120"] > 0.5)
        trigger_px = float(last["sma120_lo"]) if st120 else float(last["sma120_hi"])
        trigger_label = "距跌破SMA120下轨" if st120 else "距翻多SMA120上轨"
        dist_trigger_pct = (cur_c / trigger_px - 1.0) * 100.0

    range_days = {"6m": 130, "1y": 255, "3y": 760, "5y": 1260, "all": len(qqq)}.get(range_key, 760)
    sub = qqq.tail(range_days)
    chart_qqq = []
    for _, r in sub.iterrows():
        chart_qqq.append({
            "date": r["date"].strftime("%Y-%m-%d"),
            "close": round(float(r["close"]), 2),
            "sma50": round(float(r["sma50"]), 2) if pd.notna(r["sma50"]) else None,
            "sma100": round(float(r["sma100"]), 2) if pd.notna(r["sma100"]) else None,
            "sma120": round(float(r["sma120"]), 2) if pd.notna(r["sma120"]) else None,
            "sma120_hi": round(float(r["sma120_hi"]), 2) if pd.notna(r["sma120_hi"]) else None,
            "sma120_lo": round(float(r["sma120_lo"]), 2) if pd.notna(r["sma120_lo"]) else None,
            "sma150": round(float(r["sma150"]), 2) if pd.notna(r["sma150"]) else None,
            "sma200": round(float(r["sma200"]), 2) if pd.notna(r["sma200"]) else None,
            "rv10": round(float(r["rv10"]) * 100.0, 2) if pd.notna(r["rv10"]) else None,
            "rv20": round(float(r["rv20"]) * 100.0, 2) if pd.notna(r["rv20"]) else None,
            "rv60": round(float(r["rv60"]) * 100.0, 2) if pd.notna(r["rv60"]) else None,
            "rv_eff": round(float(r["rv_eff"]) * 100.0, 2) if pd.notna(r["rv_eff"]) else None,
            "raw_w": round(float(r["raw_vol_w"]) * 100.0, 1),
        })

    return {
        "server_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "config": {
            "strategy_mode": s_mode,
            "mode_label": mode_label,
            "guard_mode": g_mode,
            "target_vol": t_vol,
            "swap_thresh": swap_thresh,
            "deadband": deadband,
            "frozen_date": "2026-12-17",
        },
        "decision": {
            "action_code": action_code,
            "action_level": action_level,
            "title": action_title,
            "desc": action_desc,
            "order": order_detail,
            "raw_vol_w_pct": round(raw_vol_w * 100.0, 1),
            "prem_cap_pct": round(prem_cap * 100.0, 1),
            "final_target_w_pct": round(guarded_w * 100.0, 1),
            "prem_guard_active": prem_cap < raw_vol_w,
        },
        "qqq_snapshot": {
            "date": last["date"].strftime("%Y-%m-%d"),
            "close": round(float(last["close"]), 2),
            "day_chg_pct": round(float(last["ret"]) * 100.0, 2) if pd.notna(last["ret"]) else 0.0,
            "trend_bull": trend_active,
            "trend_votes_4": votes_4,
            "trend_votes_12": votes_12,
            "sma_status": sma_status,
            "sma20": round(float(last["sma20"]), 2),
            "sma50": round(float(last["sma50"]), 2),
            "sma60": round(float(last["sma60"]), 2),
            "sma100": round(float(last["sma100"]), 2),
            "sma120": round(float(last["sma120"]), 2),
            "sma120_hi": round(float(last["sma120_hi"]), 2),
            "sma120_lo": round(float(last["sma120_lo"]), 2),
            "sma150": round(float(last["sma150"]), 2),
            "sma200": round(float(last["sma200"]), 2),
            "trigger_label": trigger_label,
            "trigger_px": round(trigger_px, 2),
            "dist_trigger_pct": round(dist_trigger_pct, 2),
            "rv10_pct": round(float(last["rv10"]) * 100.0, 2),
            "rv20_pct": round(float(last["rv20"]) * 100.0, 2),
            "rv40_pct": round(float(last["rv40"]) * 100.0, 2),
            "rv60_pct": round(float(last["rv60"]) * 100.0, 2),
            "rv_eff_pct": round(float(last["rv_eff"]) * 100.0, 2),
            "rsi2": round(float(last["rsi2"]), 1),
            "rsi14": round(float(last["rsi14"]), 1),
            "dd252_pct": round(float(last["dd252"]) * 100.0, 2),
            "ret5_pct": round(float(last["ret5"]) * 100.0, 2),
            "ret20_pct": round(float(last["ret20"]) * 100.0, 2),
            "ret60_pct": round(float(last["ret60"]) * 100.0, 2),
        },
        "portfolio": {
            "cash_rmb": round(cash_rmb, 2),
            "held_code": held_code,
            "held_name": held_item["name"] if held_item else "空仓",
            "held_shares": held_shares,
            "held_price": held_px,
            "stock_val": round(stock_val, 2),
            "total_assets": round(total_assets, 2),
            "cur_w_pct": round(cur_w * 100.0, 1),
            "held_prem_pct": held_item["prem_pct"] if held_item else None,
            "swap_spread_pct": swap_spread_pct,
        },
        "radar": radar_info,
        "chart_qqq": chart_qqq,
    }


def _summarize_curve(eq_s: pd.Series, trades: int):
    yrs = (eq_s.index[-1] - eq_s.index[0]).days / 365.25
    nr = eq_s.pct_change().fillna(0.0)
    cagr = (eq_s.iloc[-1] / eq_s.iloc[0]) ** (1.0 / yrs) - 1.0
    vol = nr.std(ddof=1) * np.sqrt(243)
    sharpe = (nr.mean() * 243) / vol if vol > 0 else 0.0
    dd = eq_s / np.maximum.accumulate(eq_s) - 1.0
    mdd = dd.min()
    calmar = cagr / abs(mdd) if mdd < 0 else 0.0
    return {
        "cagr_pct": round(cagr * 100, 2),
        "mdd_pct": round(mdd * 100, 2),
        "vol_pct": round(vol * 100, 2),
        "sharpe": round(sharpe, 2),
        "calmar": round(calmar, 2),
        "trades_yr": round(trades / yrs, 1),
        "end_mult": round(float(eq_s.iloc[-1] / eq_s.iloc[0]), 2),
    }, dd


def _sim_single_price_unified(df: pd.DataFrame, raw_w_arr: np.ndarray) -> tuple:
    """Unified A-share open-execution simulator with drifted-weight deadband."""
    o, c = df["open_adj"].values, df["close_adj"].values
    cash, sh, eq, tr = 1.0, 0.0, np.zeros(len(df)), 0
    for i in range(len(df)):
        eq_o = cash + sh * o[i]
        cur_w = (sh * o[i]) / eq_o if eq_o > 0 else 0.0
        tgt_w = float(raw_w_arr[i])
        if should_rebalance_weight(tgt_w, cur_w, FROZEN_DEADBAND):
            tv = tgt_w * eq_o
            dv = tv - sh * o[i]
            if abs(dv) > 1e-9:
                sh = tv / o[i]
                cash = eq_o - tv - abs(dv) * ONE_WAY_COST
                tr += 1
        eq[i] = cash + sh * c[i]
    return pd.Series(eq, index=df["date"]), tr


def _sim_nav_strict_causal(nav_df_in: pd.DataFrame, us_sig: pd.DataFrame, start_dt: pd.Timestamp,
                           prem_cap_by_date: pd.Series = None) -> tuple:
    """
    100% Holiday-Safe Strictly Causal NAV-Basis Simulation:
    - Return `r[i] = acc_nav[D_i] / acc_nav[D_{i-1}] - 1` covers `(D_{i-1}, D_i]` (including any holiday).
    - Position applied to `r[i]` is strictly the position locked in at `D_{i-1}`!
    - On each A-share NAV day `D_j`:
      1. First earn return `r[j]` on shares/cash carried over from `D_{j-1}` (locked before any holiday!).
      2. Then observe `us_date < D_j` (and optional `prem_cap` known on `D_j` from `prev_prem`) to decide
         whether to rebalance (unified drifted-weight 10% deadband) for the NEXT interval `(D_j, D_{j+1}]`!
    Zero holiday look-ahead, symmetric control variables, unified deadband!
    """
    nd = nav_df_in[nav_df_in["date"] >= start_dt].sort_values("date").reset_index(drop=True)
    al_n = pd.merge_asof(nd[["date"]], us_sig, left_on="date", right_on="us_date", direction="backward", allow_exact_matches=False)
    assert (al_n["us_date"] < al_n["date"]).all(), "NAV CAUSALITY VIOLATION!"
    raw_w = al_n["raw_vol_w"].fillna(0.0).values
    acc = nd["acc_nav"].values
    dates = nd["date"].values

    if prem_cap_by_date is not None:
        caps = prem_cap_by_date.reindex(nd["date"]).ffill().fillna(1.0).values
        eff_w = np.minimum(raw_w, caps)
    else:
        eff_w = raw_w

    cash = 1.0
    sh = 0.0
    eq_st = np.zeros(len(nd))
    trades = 0

    for i in range(len(nd)):
        px = acc[i]
        # Strictly prior-known NAV for daytime deadband check (never peek at tonight's acc[i] to judge cur_w!)
        obs_px = acc[i - 1] if i > 0 else acc[0]
        eq_obs = cash + sh * obs_px
        cur_w_obs = (sh * obs_px) / eq_obs if eq_obs > 0 else 0.0

        # Step 1: Mark-to-market at D_i using shares locked on D_{i-1} (strictly causal across holidays!)
        eq_now = cash + sh * px
        eq_st[i] = eq_now

        # Step 2: Execute rebalance at D_i unknown NAV if daytime signal + prior-NAV cur_w_obs crosses deadband
        tgt_w = float(eff_w[i])
        if should_rebalance_weight(tgt_w, cur_w_obs, FROZEN_DEADBAND):
            tv = tgt_w * eq_now
            dv = tv - sh * px
            if abs(dv) > 1e-9:
                fee = abs(dv) * ONE_WAY_COST
                sh = tv / px
                cash = eq_now - tv - fee
                trades += 1
                eq_st[i] = cash + sh * px

    eq_st_s = pd.Series(eq_st, index=nd["date"])
    eq_bh_s = pd.Series(acc / acc[0], index=nd["date"])
    return eq_bh_s, eq_st_s, trades


def get_backtest_payload(strategy_mode: str = "ensemble", guard_mode: str = "P2", target_vol: float = 0.15) -> dict:
    """
    Strictly causal, symmetric Dual-Basis (Price vs NAV) backtest from SQLite:
    - Uses exact `raw * split_mult`, unified drifted-weight 10% deadband, holiday-safe NAV simulation.
    - Both 6.1Y Price-Basis and 6.1Y NAV-Basis apply the EXACT SAME `guard_mode` (P2 / P1 / none).
    """
    t_vol = ENSEMBLE_TARGET_VOL if strategy_mode == "ensemble" else target_vol
    qqq_raw = load_qqq_df()
    qqq = compute_qqq_indicators(qqq_raw, strategy_mode=strategy_mode, target_vol=t_vol)
    us_sig = qqq[["date", "raw_vol_w"]].rename(columns={"date": "us_date"}).sort_values("us_date")

    with get_conn() as conn:
        bars_all = pd.read_sql_query("SELECT * FROM etf_bars ORDER BY code, date", conn)
        nav_all = pd.read_sql_query("SELECT * FROM etf_nav ORDER BY fund_code, date", conn)
        core_pool = [r["code"] for r in conn.execute("SELECT code FROM etf_meta WHERE is_core_ndx100=1 ORDER BY start_year ASC, code ASC").fetchall()]
    bars_all["date"] = pd.to_datetime(bars_all["date"])
    nav_all["date"] = pd.to_datetime(nav_all["date"])

    # --- Part 1: 13.6Y on sh513100 (Price Basis AND Holiday-Safe NAV Basis, unified deadband) ---
    b513 = bars_all[bars_all["code"] == "sh513100"].sort_values("date").copy().reset_index(drop=True)
    b513["open_adj"] = b513["open_raw"] * b513["split_mult"]
    b513["close_adj"] = b513["close_raw"] * b513["split_mult"]
    n513 = _clean_acc_nav(nav_all[nav_all["fund_code"] == "513100"])

    al = pd.merge_asof(b513[["date"]], us_sig, left_on="date", right_on="us_date", direction="backward", allow_exact_matches=False)
    raw_w_13 = al["raw_vol_w"].fillna(0.0).values

    eq_bh_13, _ = _sim_single_price_unified(b513, np.ones(len(b513)))
    eq_st_13, tr_13 = _sim_single_price_unified(b513, raw_w_13)
    eq_bh_13_nav, eq_st_13_nav, tr_13_nav = _sim_nav_strict_causal(n513, us_sig, b513["date"].iloc[0], prem_cap_by_date=None)

    kpi_bh_13, dd_bh_13 = _summarize_curve(eq_bh_13, 1)
    kpi_st_13, dd_st_13 = _summarize_curve(eq_st_13, tr_13)
    kpi_bh_13_nav, _ = _summarize_curve(eq_bh_13_nav, 1)
    kpi_st_13_nav, _ = _summarize_curve(eq_st_13_nav, tr_13_nav)

    annual_13 = []
    for yr in range(2014, b513["date"].dt.year.max() + 1):
        s_bh = eq_bh_13[eq_bh_13.index.year == yr]
        s_st = eq_st_13[eq_st_13.index.year == yr]
        s_nav_st = eq_st_13_nav[eq_st_13_nav.index.year == yr]
        if len(s_bh) < 5:
            continue
        p_bh = eq_bh_13[eq_bh_13.index.year < yr].iloc[-1]
        p_st = eq_st_13[eq_st_13.index.year < yr].iloc[-1]
        prev_nst = eq_st_13_nav[eq_st_13_nav.index.year < yr]
        p_nst = prev_nst.iloc[-1] if len(prev_nst) else s_nav_st.iloc[0]
        annual_13.append({
            "year": int(yr),
            "bh_ret": round((s_bh.iloc[-1] / p_bh - 1) * 100, 1),
            "st_ret": round((s_st.iloc[-1] / p_st - 1) * 100, 1),
            "st_nav_ret": round((s_nav_st.iloc[-1] / p_nst - 1) * 100, 1) if len(s_nav_st) else None,
            "bh_dd": round((s_bh / np.maximum.accumulate(s_bh) - 1).min() * 100, 1),
            "st_dd": round((s_st / np.maximum.accumulate(s_st) - 1).min() * 100, 1),
        })

    # --- Part 2: 6.1Y Dynamic 9-ETF Core Pool (identical to live pool + >=3000万 20d avg turnover liquidity gate!) ---
    pool = core_pool
    qqq_s = qqq_raw[["date", "close"]].sort_values("date").rename(columns={"date": "us_date", "close": "qqq_close"})
    panels = {}
    for code in pool:
        fc = code[2:]
        b = bars_all[bars_all["code"] == code].sort_values("date").copy()
        if b.empty:
            continue
        b["open_adj"] = b["open_raw"] * b["split_mult"]
        b["close_adj"] = b["close_raw"] * b["split_mult"]
        # Strictly causal 20-day avg turnover known prior to day D (in 万元)
        b["prev_avg_amt20"] = (b["volume"] * b["close_raw"] / 100.0).rolling(20, min_periods=5).mean().shift(1)
        n = _clean_acc_nav(nav_all[nav_all["fund_code"] == fc])
        nav_u = pd.merge_asof(n.rename(columns={"date": "nav_date"}), qqq_s, left_on="nav_date", right_on="us_date", direction="backward")
        nav_u["nav_pub_date"] = nav_u["nav_date"].shift(-2)
        nav_pub = nav_u.dropna(subset=["nav_pub_date"]).sort_values("nav_pub_date")

        bh = pd.merge_asof(b, qqq_s.rename(columns={"us_date": "us_latest", "qqq_close": "qqq_latest"}),
                           left_on="date", right_on="us_latest", direction="backward", allow_exact_matches=False)
        bh = pd.merge_asof(bh, nav_pub[["nav_pub_date", "nav_date", "acc_nav", "qqq_close"]].rename(columns={"qqq_close": "qqq_at_nav"}),
                           left_on="date", right_on="nav_pub_date", direction="backward")
        bh["causal_acc_iopv"] = bh["acc_nav"] * (bh["qqq_latest"] / bh["qqq_at_nav"])
        bh["prem_cls"] = bh["close_adj"] / bh["causal_acc_iopv"] - 1.0
        bh.loc[bh["prem_cls"].abs() > 0.50, "prem_cls"] = np.nan
        bh["prev_prem"] = bh["prem_cls"].shift(1)
        panels[code] = bh.set_index("date")

    cal6 = panels["sh513100"].loc["2020-11-10":].index
    sig6 = pd.merge_asof(pd.DataFrame({"date": cal6}), us_sig, left_on="date", right_on="us_date", direction="backward", allow_exact_matches=False)["raw_vol_w"].fillna(0.0).values

    # Compute daily prem_cap series once so BOTH 6.1Y Price-Basis and 6.1Y NAV-Basis use the EXACT same guard!
    prem_cap_list = []
    cash, held, sh, eq6_arr, tr6, sw6 = 1.0, None, 0.0, np.zeros(len(cal6)), 0, 0

    for i, dt in enumerate(cal6):
        raw_w = float(sig6[i])
        trading = {c: panels[c].loc[dt] for c in pool if c in panels and dt in panels[c].index and pd.notna(panels[c].loc[dt]["open_adj"])}
        obs_all = {c: row for c, row in trading.items() if pd.notna(row["prev_prem"])}
        # Only ETFs passing strictly causal 20-day avg turnover >= 3000万 are eligible for entry / swap / p_min
        obs_liq = {c: row for c, row in obs_all.items() if pd.notna(row["prev_avg_amt20"]) and float(row["prev_avg_amt20"]) >= MIN_AVG20_AMT_WAN}
        obs = obs_liq if obs_liq else obs_all
        best_c = min(obs.keys(), key=lambda c: obs[c]["prev_prem"]) if obs else "sh513100"
        p_min = float(obs[best_c]["prev_prem"]) if obs else 0.0
        cap = compute_prem_cap(p_min, guard_mode)
        prem_cap_list.append(cap)
        eff_w = min(raw_w, cap)

        eq_o = cash + (sh * trading[held]["open_adj"] if held in trading else 0.0)
        cur_w = (sh * trading[held]["open_adj"]) / eq_o if (held in trading and eq_o > 0) else 0.0

        want_swap = (held is not None and eff_w > 0 and held in obs_all and best_c != held and (float(obs_all[held]["prev_prem"]) - p_min) >= FROZEN_SWAP_THRESH)
        need_reb = should_rebalance_weight(eff_w, cur_w, FROZEN_DEADBAND)

        if eff_w == 0.0:
            if held is not None and sh > 0 and held in trading:
                cash += sh * trading[held]["open_adj"] * (1.0 - ONE_WAY_COST)
                sh, held = 0.0, None
                tr6 += 1
        elif want_swap:
            cash += sh * trading[held]["open_adj"] * (1.0 - ONE_WAY_COST)
            sh = 0.0
            tv = eff_w * cash
            sh = tv / trading[best_c]["open_adj"]
            cash = cash - tv - tv * ONE_WAY_COST
            held = best_c
            sw6 += 1
        elif need_reb:
            if held is None:
                held = best_c
            if held in trading:
                o_px = trading[held]["open_adj"]
                tv = eff_w * eq_o
                dv = tv - sh * o_px
                if abs(dv) > 1e-9:
                    sh = tv / o_px
                    cash = eq_o - tv - abs(dv) * ONE_WAY_COST
                    tr6 += 1

        eq6_arr[i] = cash + (sh * trading[held]["close_adj"] if held in trading else 0.0)

    prem_cap_s = pd.Series(prem_cap_list, index=cal6)

    b513_6 = b513[b513["date"] >= "2020-11-10"].reset_index(drop=True)
    eq_bh_6, _ = _sim_single_price_unified(b513_6, np.ones(len(b513_6)))
    eq_full_6 = pd.Series(eq6_arr, index=cal6)
    # Symmetric 6.1Y NAV-Basis WITH the exact same guard_mode prem_cap series!
    eq_bh_6_nav, eq_st_6_nav, tr_6_nav = _sim_nav_strict_causal(n513, us_sig, pd.Timestamp("2020-11-10"), prem_cap_by_date=prem_cap_s)

    kpi_bh_6, dd_bh_6 = _summarize_curve(eq_bh_6, 1)
    kpi_full_6, dd_full_6 = _summarize_curve(eq_full_6, tr6)
    kpi_full_6["swaps_yr"] = round(sw6 / ((cal6[-1] - cal6[0]).days / 365.25), 2)
    kpi_bh_6_nav, _ = _summarize_curve(eq_bh_6_nav, 1)
    kpi_st_6_nav, _ = _summarize_curve(eq_st_6_nav, tr_6_nav)

    step13 = 3
    nav13_al = eq_st_13_nav.reindex(eq_bh_13.index).ffill()
    curve_13 = [
        {"date": d.strftime("%Y-%m-%d"), "bh": round(float(eq_bh_13.loc[d]), 3), "st": round(float(eq_st_13.loc[d]), 3),
         "st_nav": round(float(nav13_al.loc[d]), 3) if pd.notna(nav13_al.loc[d]) else None,
         "bh_dd": round(float(dd_bh_13.loc[d]) * 100, 2), "st_dd": round(float(dd_st_13.loc[d]) * 100, 2)}
        for d in eq_bh_13.index[::step13]
    ]
    if curve_13[-1]["date"] != eq_bh_13.index[-1].strftime("%Y-%m-%d"):
        d = eq_bh_13.index[-1]
        curve_13.append({"date": d.strftime("%Y-%m-%d"), "bh": round(float(eq_bh_13.loc[d]), 3), "st": round(float(eq_st_13.loc[d]), 3),
                         "st_nav": round(float(nav13_al.loc[d]), 3) if pd.notna(nav13_al.loc[d]) else None,
                         "bh_dd": round(float(dd_bh_13.loc[d]) * 100, 2), "st_dd": round(float(dd_st_13.loc[d]) * 100, 2)})

    step6 = 2
    nav6_al = eq_st_6_nav.reindex(eq_full_6.index).ffill()
    curve_6 = [
        {"date": d.strftime("%Y-%m-%d"), "bh": round(float(eq_bh_6.loc[d]), 3), "full": round(float(eq_full_6.loc[d]), 3),
         "st_nav": round(float(nav6_al.loc[d]), 3) if pd.notna(nav6_al.loc[d]) else None,
         "bh_dd": round(float(dd_bh_6.loc[d]) * 100, 2), "full_dd": round(float(dd_full_6.loc[d]) * 100, 2)}
        for d in eq_full_6.index[::step6] if d in eq_bh_6.index
    ]
    if curve_6[-1]["date"] != eq_full_6.index[-1].strftime("%Y-%m-%d"):
        d = eq_full_6.index[-1]
        if d in eq_bh_6.index:
            curve_6.append({"date": d.strftime("%Y-%m-%d"), "bh": round(float(eq_bh_6.loc[d]), 3), "full": round(float(eq_full_6.loc[d]), 3),
                            "st_nav": round(float(nav6_al.loc[d]), 3) if pd.notna(nav6_al.loc[d]) else None,
                            "bh_dd": round(float(dd_bh_6.loc[d]) * 100, 2), "full_dd": round(float(dd_full_6.loc[d]) * 100, 2)})

    return {
        "strategy_mode": strategy_mode,
        "guard_mode": guard_mode,
        "target_vol": t_vol,
        "span_13y": {
            "start": eq_bh_13.index[0].strftime("%Y-%m-%d"),
            "end": eq_bh_13.index[-1].strftime("%Y-%m-%d"),
            "kpi_bh": kpi_bh_13,
            "kpi_st": kpi_st_13,
            "kpi_bh_nav": kpi_bh_13_nav,
            "kpi_st_nav": kpi_st_13_nav,
            "curve": curve_13,
            "annual": annual_13,
        },
        "span_6y": {
            "start": eq_full_6.index[0].strftime("%Y-%m-%d"),
            "end": eq_full_6.index[-1].strftime("%Y-%m-%d"),
            "kpi_bh": kpi_bh_6,
            "kpi_full": kpi_full_6,
            "kpi_bh_nav": kpi_bh_6_nav,
            "kpi_st_nav": kpi_st_6_nav,
            "curve": curve_6,
        },
    }
