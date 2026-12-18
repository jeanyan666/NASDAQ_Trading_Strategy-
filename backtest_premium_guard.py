"""
Unified High-Premium Guardrail Comparison CLI (v3.0) — backed directly by SQLite
and strategy_engine.py (symmetric Price & NAV basis, zero CSV/qfq drift).
Note: High-premium regimes (>5%) occurred mainly in 2025-2026 (N≈1 cycle);
treat P2/P1 strictly as risk guardrails, not statistical alpha.
"""

import pandas as pd
import strategy_engine as se


def main():
    print("================ 6.1Y HIGH-PREMIUM GUARDRAIL COMPARISON (v3.0 Unified SQLite) ================")
    rows = []
    for mode in ["ensemble", "single_120"]:
        for guard in ["none", "P1", "P2"]:
            bt = se.get_backtest_payload(strategy_mode=mode, guard_mode=guard, target_vol=0.15)
            s6 = bt["span_6y"]
            rows.append({
                "Mode": mode,
                "Guard": guard,
                "Price_CAGR%": s6["kpi_full"]["cagr_pct"],
                "Price_MDD%": s6["kpi_full"]["mdd_pct"],
                "Price_Sharpe": s6["kpi_full"]["sharpe"],
                "NAV_CAGR%": s6["kpi_st_nav"]["cagr_pct"],
                "NAV_MDD%": s6["kpi_st_nav"]["mdd_pct"],
                "NAV_Sharpe": s6["kpi_st_nav"]["sharpe"],
                "Tr/Yr": s6["kpi_full"]["trades_yr"],
                "Sw/Yr": s6["kpi_full"]["swaps_yr"],
            })
    print(pd.DataFrame(rows).set_index(["Mode", "Guard"]).to_string(float_format=lambda x: f"{x:6.2f}"))


if __name__ == "__main__":
    main()
