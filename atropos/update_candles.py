"""Download or extend the OKX BTC-USDT-SWAP 5-minute candle cache the backtests read.

Pages OKX history-candles backwards from now until it reaches the newest
candle already in the file (or --since for a new file), and keeps only
confirmed candles. Uses curl, because OKX answers Python's urllib with 403.

Usage
  python3 atropos/update_candles.py okx_btc_5m.csv                    # extend
  python3 atropos/update_candles.py okx_btc_5m.csv --since 2026-08-01 # new file
  -> CSV with header time,open,high,low,close (time = candle open, ms UTC)
"""
import argparse
import csv
import json
import os
import subprocess
import time
from datetime import datetime, timezone

URL = ("https://www.okx.com/api/v5/market/history-candles"
       "?instId=BTC-USDT-SWAP&bar=5m&limit=100&after={after}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--since", default="2026-08-01", help="start date (UTC) when the file does not exist")
    a = ap.parse_args()

    rows = {}
    if os.path.exists(a.path):
        with open(a.path, newline="") as f:
            r = csv.reader(f)
            next(r)
            for x in r:
                rows[int(x[0])] = x[1:5]
    stop = max(rows) if rows else int(datetime.strptime(a.since, "%Y-%m-%d")
                                       .replace(tzinfo=timezone.utc).timestamp() * 1000)
    after = int(time.time() * 1000) + 300000
    new = 0
    while True:
        out = subprocess.run(["curl", "-s", "--max-time", "20", URL.format(after=after)],
                             capture_output=True, text=True).stdout
        data = json.loads(out)["data"]
        if not data:
            break
        for k in data:
            ts = int(k[0])
            if k[8] == "1" and ts >= stop and ts not in rows:  # k[8] == "1": candle closed
                rows[ts] = k[1:5]
                new += 1
        after = min(int(k[0]) for k in data)
        if after <= stop:
            break
        time.sleep(0.15)

    with open(a.path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["time", "open", "high", "low", "close"])
        for ts in sorted(rows):
            w.writerow([ts] + rows[ts])
    last = datetime.fromtimestamp(max(rows) / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if rows else "-"
    print(f"{new} new candles, {len(rows)} in all, last {last}")


if __name__ == "__main__":
    main()
