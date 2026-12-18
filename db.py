"""
SQLite storage layer for Nasdaq-100 ETF Monitoring Workbench (v2.0).
Single self-contained DB: nasdaq_workbench.db

v2.0 Schema Upgrades:
- etf_bars stores raw OHLCV + cumulative `split_mult` (starts at 1.0 on listing day,
  multiplies by exact split ratio on split dates). This eliminates 3-decimal qfq
  rounding noise AND prevents incremental-sync discontinuity seams on future splits.
- portfolio_state adds `strategy_mode` ('ensemble' default vs 'single_120').
"""

import os
import sqlite3
from contextlib import contextmanager

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "nasdaq_workbench.db")

ETF_CATALOG = [
    # (code, fund_code, name, start_year, is_core_ndx100, note)
    ("sh513100", "513100", "国泰纳指ETF", 2013, 1, "历史最久，流动性龙头"),
    ("sz159941", "159941", "广发纳指ETF", 2015, 1, "规模大，成交活跃"),
    ("sh513300", "513300", "华夏纳指ETF", 2020, 1, "大厂主流，流动性佳"),
    ("sz159632", "159632", "华安纳指ETF", 2022, 1, "溢价经常偏低"),
    ("sh513110", "513110", "华泰柏瑞纳指ETF", 2023, 1, "溢价经常偏低"),
    ("sh513870", "513870", "富国纳指ETF", 2023, 1, "主流纳指100"),
    ("sz159696", "159696", "易方达纳指ETF", 2023, 1, "主流纳指100"),
    ("sz159501", "159501", "嘉实纳指ETF", 2023, 1, "主流纳指100"),
    ("sh513390", "513390", "博时纳指100ETF", 2023, 1, "主流纳指100"),
    ("sz159509", "159509", "景顺纳指科技ETF", 2023, 0, "纯科技NDXT，高弹性高溢价，仅警示观察"),
]


@contextmanager
def get_conn():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _ensure_column(conn, table: str, col: str, col_def: str):
    existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_def}")


def init_db():
    with get_conn() as conn:
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS etf_meta (
                code TEXT PRIMARY KEY,
                fund_code TEXT NOT NULL,
                name TEXT NOT NULL,
                start_year INTEGER NOT NULL,
                is_core_ndx100 INTEGER NOT NULL DEFAULT 1,
                note TEXT DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS us_bars (
                symbol TEXT NOT NULL,
                date TEXT NOT NULL,
                open REAL,
                high REAL,
                low REAL,
                close REAL NOT NULL,
                volume REAL,
                PRIMARY KEY (symbol, date)
            );

            CREATE TABLE IF NOT EXISTS etf_bars (
                code TEXT NOT NULL,
                date TEXT NOT NULL,
                open_qfq REAL,
                close_qfq REAL,
                open_raw REAL,
                close_raw REAL,
                high_raw REAL,
                low_raw REAL,
                volume REAL,
                split_mult REAL NOT NULL DEFAULT 1.0,
                PRIMARY KEY (code, date)
            );

            CREATE TABLE IF NOT EXISTS etf_nav (
                fund_code TEXT NOT NULL,
                date TEXT NOT NULL,
                nav REAL NOT NULL,
                acc_nav REAL,
                PRIMARY KEY (fund_code, date)
            );

            CREATE TABLE IF NOT EXISTS portfolio_state (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                cash_rmb REAL NOT NULL DEFAULT 100000.0,
                held_code TEXT DEFAULT '',
                held_shares REAL NOT NULL DEFAULT 0.0,
                strategy_mode TEXT NOT NULL DEFAULT 'ensemble',
                guard_mode TEXT NOT NULL DEFAULT 'P2',
                target_vol REAL NOT NULL DEFAULT 0.15,
                swap_thresh REAL NOT NULL DEFAULT 0.02,
                deadband REAL NOT NULL DEFAULT 0.10,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS trade_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                trade_date TEXT NOT NULL,
                action TEXT NOT NULL,
                code TEXT NOT NULL,
                shares REAL NOT NULL,
                price REAL NOT NULL,
                amount REAL NOT NULL,
                prem_pct REAL,
                note TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_us_bars_sym_dt ON us_bars(symbol, date);
            CREATE INDEX IF NOT EXISTS idx_etf_bars_code_dt ON etf_bars(code, date);
            CREATE INDEX IF NOT EXISTS idx_etf_nav_fc_dt ON etf_nav(fund_code, date);
        """)

        # Non-destructive schema migration for existing v1.0 DBs
        _ensure_column(conn, "etf_bars", "split_mult", "REAL NOT NULL DEFAULT 1.0")
        _ensure_column(conn, "portfolio_state", "strategy_mode", "TEXT NOT NULL DEFAULT 'ensemble'")

        conn.executemany(
            """INSERT OR REPLACE INTO etf_meta(code, fund_code, name, start_year, is_core_ndx100, note)
               VALUES (?, ?, ?, ?, ?, ?)""",
            ETF_CATALOG,
        )

        conn.execute(
            """INSERT OR IGNORE INTO portfolio_state(id, cash_rmb, held_code, held_shares, strategy_mode, guard_mode, target_vol, swap_thresh, deadband)
               VALUES (1, 100000.0, '', 0.0, 'ensemble', 'P2', 0.15, 0.02, 0.10)"""
        )


if __name__ == "__main__":
    init_db()
    print(f"Initialized SQLite DB (v2.0 schema) at {DB_PATH}")
