"""
Unified A-Share Backtest CLI (v3.0) — backed directly by SQLite (nasdaq_workbench.db)
and strategy_engine.py so CLI output matches the Web Workbench and README to the exact decimal.
"""

import pandas as pd
import strategy_engine as se


def main():
    print("================ UNIFIED SQLITE v3.0 DUAL-BASIS BACKTEST (Price vs NAV) ================")
    for mode in ["ensemble", "single_120"]:
        for guard in ["P2", "P1", "none"]:
            bt = se.get_backtest_payload(strategy_mode=mode, guard_mode=guard, target_vol=0.15)
            s13, s6 = bt["span_13y"], bt["span_6y"]
            if guard == "P2":
                print(f"\n--- Mode: {mode} | 13.6Y ({s13['start']} -> {s13['end']}, Single 513100, In-Sample) ---")
                print(f"  Price Basis | BH: CAGR={s13['kpi_bh']['cagr_pct']:5.2f}% MDD={s13['kpi_bh']['mdd_pct']:6.2f}% Sharpe={s13['kpi_bh']['sharpe']:4.2f}")
                print(f"              | ST: CAGR={s13['kpi_st']['cagr_pct']:5.2f}% MDD={s13['kpi_st']['mdd_pct']:6.2f}% Sharpe={s13['kpi_st']['sharpe']:4.2f} Tr/Yr={s13['kpi_st']['trades_yr']:4.1f}")
                print(f"  NAV Basis   | BH: CAGR={s13['kpi_bh_nav']['cagr_pct']:5.2f}% MDD={s13['kpi_bh_nav']['mdd_pct']:6.2f}% Sharpe={s13['kpi_bh_nav']['sharpe']:4.2f}")
                print(f"              | ST: CAGR={s13['kpi_st_nav']['cagr_pct']:5.2f}% MDD={s13['kpi_st_nav']['mdd_pct']:6.2f}% Sharpe={s13['kpi_st_nav']['sharpe']:4.2f} Tr/Yr={s13['kpi_st_nav']['trades_yr']:4.1f}")
            print(f"  6.1Y ({s6['start']} -> {s6['end']}) [guard={guard:4s}] | "
                  f"Price: CAGR={s6['kpi_full']['cagr_pct']:5.2f}% MDD={s6['kpi_full']['mdd_pct']:6.2f}% Sh={s6['kpi_full']['sharpe']:4.2f} | "
                  f"NAV: CAGR={s6['kpi_st_nav']['cagr_pct']:5.2f}% MDD={s6['kpi_st_nav']['mdd_pct']:6.2f}% Sh={s6['kpi_st_nav']['sharpe']:4.2f}")


if __name__ == "__main__":
    main()
