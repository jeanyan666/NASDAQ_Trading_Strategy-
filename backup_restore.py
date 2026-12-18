"""
WAL-safe SQLite Hot Backup & Lightweight User Ledger Export/Restore.

Separates:
1. Full SQLite DB hot backup (sqlite3.Connection.backup — 100% WAL-safe, atomic)
2. Lightweight human-readable JSON user ledger (`backups/user_ledger.json`, ~2 KB)
   containing ONLY the irreplaceable user data: `portfolio_state` + `trade_log`.
   Ideal for syncing via iCloud / Drive / Private Git and restoring on a new machine
   after running `python3 sync_db.py --bootstrap`.

CLI Usage:
  python3 backup_restore.py --backup
  python3 backup_restore.py --export-ledger
  python3 backup_restore.py --restore backups/user_ledger.json
"""

import os
import json
import glob
import sqlite3
import datetime
import argparse

from db import BASE_DIR, DB_PATH, init_db, get_conn

BACKUP_DIR = os.path.join(BASE_DIR, "backups")
LEDGER_PATH = os.path.join(BACKUP_DIR, "user_ledger.json")


def export_ledger(out_path: str = LEDGER_PATH) -> dict:
    """Export portfolio_state and trade_log to a clean, portable JSON file."""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    init_db()
    with get_conn() as conn:
        pf_row = conn.execute("SELECT * FROM portfolio_state WHERE id=1").fetchone()
        pf = dict(pf_row) if pf_row else {}
        trades = [dict(r) for r in conn.execute("SELECT * FROM trade_log ORDER BY trade_date ASC, id ASC").fetchall()]

    payload = {
        "schema_version": "v3.0",
        "exported_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "portfolio_state": pf,
        "trade_log": trades,
    }
    tmp_path = out_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_path, out_path)
    return {"ledger_path": out_path, "trade_count": len(trades)}


def hot_backup_db(keep_last: int = 30) -> dict:
    """
    WAL-safe atomic online backup using sqlite3.Connection.backup(),
    plus refreshes backups/user_ledger.json and prunes old snapshots.
    """
    os.makedirs(BACKUP_DIR, exist_ok=True)
    init_db()
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    dst_path = os.path.join(BACKUP_DIR, f"nasdaq_workbench_{ts}.db")

    src = sqlite3.connect(DB_PATH, timeout=30)
    dst = sqlite3.connect(dst_path)
    try:
        with dst:
            src.backup(dst)
    finally:
        dst.close()
        src.close()

    # Prune old DB backups beyond keep_last
    existing = sorted(glob.glob(os.path.join(BACKUP_DIR, "nasdaq_workbench_*.db")))
    pruned = 0
    while len(existing) > keep_last:
        old_f = existing.pop(0)
        try:
            os.remove(old_f)
            pruned += 1
        except OSError:
            pass

    ledger_res = export_ledger()
    size_kb = round(os.path.getsize(dst_path) / 1024.0, 1)
    return {
        "backup_file": os.path.basename(dst_path),
        "backup_path": dst_path,
        "size_kb": size_kb,
        "pruned_old": pruned,
        **ledger_res,
    }


def restore_ledger(json_path: str = LEDGER_PATH) -> dict:
    """Restore portfolio_state and trade_log from a user_ledger.json snapshot."""
    if not os.path.exists(json_path):
        raise FileNotFoundError(f"Ledger snapshot not found: {json_path}")
    with open(json_path, "r", encoding="utf-8") as f:
        payload = json.load(f)

    init_db()
    pf = payload.get("portfolio_state") or {}
    trades = payload.get("trade_log") or []

    with get_conn() as conn:
        if pf:
            conn.execute(
                """UPDATE portfolio_state
                   SET cash_rmb=?, held_code=?, held_shares=?, strategy_mode=?, guard_mode=?, target_vol=?, swap_thresh=?, deadband=?, updated_at=?
                   WHERE id=1""",
                (
                    float(pf.get("cash_rmb", 100000.0)),
                    str(pf.get("held_code", "") or ""),
                    float(pf.get("held_shares", 0.0)),
                    str(pf.get("strategy_mode", "ensemble")),
                    str(pf.get("guard_mode", "P2")),
                    float(pf.get("target_vol", 0.15)),
                    0.02,  # enforce frozen swap_thresh
                    0.10,  # enforce frozen deadband
                    pf.get("updated_at") or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )

        conn.execute("DELETE FROM trade_log")
        for t in trades:
            conn.execute(
                """INSERT INTO trade_log(trade_date, action, code, shares, price, amount, prem_pct, note, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (
                    str(t["trade_date"]),
                    str(t["action"]),
                    str(t["code"]),
                    float(t["shares"]),
                    float(t["price"]),
                    float(t["amount"]),
                    float(t["prem_pct"]) if t.get("prem_pct") is not None else None,
                    str(t.get("note", "")),
                    str(t.get("created_at") or datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
                ),
            )

    return {"restored_from": json_path, "trade_count": len(trades), "cash_rmb": pf.get("cash_rmb"), "held_code": pf.get("held_code")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="WAL-safe SQLite backup & user ledger restore")
    parser.add_argument("--backup", action="store_true", help="Create WAL-safe DB snapshot + export user_ledger.json")
    parser.add_argument("--export-ledger", action="store_true", help="Export only backups/user_ledger.json")
    parser.add_argument("--restore", type=str, default="", help="Restore portfolio_state & trade_log from JSON path")
    args = parser.parse_args()

    if args.backup:
        print(json.dumps(hot_backup_db(), ensure_ascii=False, indent=2))
    elif args.export_ledger:
        print(json.dumps(export_ledger(), ensure_ascii=False, indent=2))
    elif args.restore:
        print(json.dumps(restore_ledger(args.restore), ensure_ascii=False, indent=2))
    else:
        parser.print_help()
