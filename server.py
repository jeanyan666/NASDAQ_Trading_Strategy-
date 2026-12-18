"""
Local HTTP server for the Nasdaq-100 ETF Monitoring Workbench.
Zero third-party web framework dependency (uses Python stdlib ThreadingHTTPServer).
Run:
  /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 server.py --port 8765
"""

import os
import json
import time
import argparse
from urllib.parse import urlparse, parse_qs
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

from db import BASE_DIR, init_db, get_conn
import sync_db
import strategy_engine as se
import backup_restore

STATIC_DIR = os.path.join(BASE_DIR, "static")
BACKTEST_CACHE = {}


def json_bytes(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


class WorkbenchHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # Clean concise server log
        pass

    def _send_json(self, obj, status=200):
        body = json_bytes(obj)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, path):
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                self._send_html(os.path.join(STATIC_DIR, "index.html"))
                return

            if path == "/api/dashboard":
                s_mode = qs.get("strategy_mode", [None])[0]
                guard = qs.get("guard", [None])[0]
                tv_str = qs.get("target_vol", [None])[0]
                tv = float(tv_str) if tv_str else None
                rng = qs.get("range", ["3y"])[0]
                live = qs.get("live", ["1"])[0] != "0"
                payload = se.get_dashboard_payload(strategy_mode=s_mode, guard_mode=guard, target_vol=tv, range_key=rng, use_live=live)
                self._send_json(payload)
                return

            if path == "/api/backtest":
                s_mode = qs.get("strategy_mode", ["ensemble"])[0]
                guard = qs.get("guard", ["P2"])[0]
                tv = float(qs.get("target_vol", ["0.15"])[0])
                key = (s_mode, guard, round(tv, 4))
                cached = BACKTEST_CACHE.get(key)
                if cached and (time.time() - cached["ts"] < 600):
                    self._send_json(cached["data"])
                    return
                data = se.get_backtest_payload(strategy_mode=s_mode, guard_mode=guard, target_vol=tv)
                BACKTEST_CACHE[key] = {"ts": time.time(), "data": data}
                self._send_json(data)
                return

            if path == "/api/trades":
                with get_conn() as conn:
                    rows = [dict(r) for r in conn.execute("SELECT * FROM trade_log ORDER BY trade_date DESC, id DESC LIMIT 200").fetchall()]
                self._send_json({"trades": rows})
                return

            if path == "/api/health":
                self._send_json({"ok": True, "db": os.path.join(BASE_DIR, "nasdaq_workbench.db")})
                return

            self._send_json({"error": "Not found"}, status=404)
        except Exception as e:
            self._send_json({"error": str(e)}, status=500)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/portfolio":
                body = self._read_json_body()
                with get_conn() as conn:
                    cur = dict(conn.execute("SELECT * FROM portfolio_state WHERE id=1").fetchone())
                    cash_rmb = float(body.get("cash_rmb", cur["cash_rmb"]))
                    held_code = str(body.get("held_code", cur["held_code"]) or "")
                    held_shares = float(body.get("held_shares", cur["held_shares"]))
                    strategy_mode = str(body.get("strategy_mode", cur.get("strategy_mode", "ensemble")))
                    guard_mode = str(body.get("guard_mode", cur["guard_mode"]))
                    target_vol = float(body.get("target_vol", cur["target_vol"]))
                    # swap_thresh & deadband are frozen in v3.0 to keep live & backtest 100% identical
                    conn.execute(
                        """UPDATE portfolio_state
                           SET cash_rmb=?, held_code=?, held_shares=?, strategy_mode=?, guard_mode=?, target_vol=?, swap_thresh=?, deadband=?, updated_at=CURRENT_TIMESTAMP
                           WHERE id=1""",
                        (cash_rmb, held_code, held_shares, strategy_mode, guard_mode, target_vol, se.FROZEN_SWAP_THRESH, se.FROZEN_DEADBAND),
                    )
                backup_restore.export_ledger()
                self._send_json({"ok": True})
                return

            if path == "/api/backup":
                res = backup_restore.hot_backup_db()
                self._send_json({"ok": True, "backup": res})
                return

            if path == "/api/sync":
                res = sync_db.incremental_sync()
                BACKTEST_CACHE.clear()
                self._send_json({"ok": True, "sync": res})
                return

            if path == "/api/trades":
                body = self._read_json_body()
                trade_date = str(body["trade_date"])
                action = str(body["action"])
                code = str(body["code"])
                shares = float(body["shares"])
                price = float(body["price"])
                amount = round(shares * price, 2)
                prem_pct = float(body["prem_pct"]) if body.get("prem_pct") not in (None, "") else None
                note = str(body.get("note", ""))
                with get_conn() as conn:
                    conn.execute(
                        """INSERT INTO trade_log(trade_date, action, code, shares, price, amount, prem_pct, note)
                           VALUES (?,?,?,?,?,?,?,?)""",
                        (trade_date, action, code, shares, price, amount, prem_pct, note),
                    )
                backup_restore.export_ledger()
                self._send_json({"ok": True})
                return

            self._send_json({"error": "Not found"}, status=404)
        except Exception as e:
            self._send_json({"error": str(e)}, status=500)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        if parsed.path.startswith("/api/trades/"):
            try:
                tid = int(parsed.path.rsplit("/", 1)[-1])
                with get_conn() as conn:
                    conn.execute("DELETE FROM trade_log WHERE id=?", (tid,))
                backup_restore.export_ledger()
                self._send_json({"ok": True})
            except Exception as e:
                self._send_json({"error": str(e)}, status=500)
            return
        self._send_json({"error": "Not found"}, status=404)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8788)
    args = parser.parse_args()

    init_db()
    server = ThreadingHTTPServer((args.host, args.port), WorkbenchHandler)
    print(f"Nasdaq ETF Workbench running at http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
