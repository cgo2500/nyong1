"""Turn the server's Atropos log into BTC signal files for the backtest.

Only alerts on --timeframe (5m) candles are kept; an alert that names another
candle ('BTC 1') is left out, one that names none (screener) is kept.

monitor.py on the bot server appends every Atropos alert (Telegram and Zetro
webhook alike) to /opt/pantera_gate_bot/atropos_signals.jsonl, one JSON object
per line with msg_time, text, source and pairs (or parsed.pairs) such as
[["BTC", "long"], ...]. This keeps only BTC, merges the Telegram/webhook copies
of one signal, and writes
  server_signals.csv     time_kst,side,note,msg_kst,sources,price  (backtest format)
  server_btc_raw.jsonl   the BTC log lines as they were, for re-parsing later

A message that arrived late lands on the wrong candle; signal_fixes.csv maps
such a candle (and side) to the one the Zetro app lists, checked by price.

Usage
  python3 atropos/import_server_log.py --src /opt/pantera_gate_bot/atropos_signals.jsonl
"""
import argparse
import csv
import json
import os
import re
from datetime import datetime

from telegram_collector import HERE, KST, candle_time

SIDES = {"long": "long", "롱": "long", "buy": "long", "short": "short", "숏": "short", "sell": "short"}


def timeframe(text):
    """Candle minutes an alert names; None when it names none (screener).

    '아트로포스 롱 · BTC 5 · 72337.4' (older single alerts) or
    '지표 · BTC · 아트로포스 5분 · 숏 별 신호 … · 5분봉' (single alerts since December).
    """
    for pat in (r"BTC\s+(\d+)\s*·", r"아트로포스\s*(\d+)\s*분", r"(\d+)\s*분봉"):
        m = re.search(pat, text or "")
        if m:
            return int(m.group(1))
    return None


def other_indicator(text):
    """A '지표 · BTC · …' alert that is not Atropos (빔, 다이아 …)."""
    return "지표" in (text or "") and "아트로포스" not in text


def btc_side(row):
    pairs = (row.get("parsed") or {}).get("pairs") or row.get("pairs") or []
    sides = {SIDES.get(str(s).strip().lower()) for coin, s in pairs if str(coin).upper() == "BTC"}
    sides.discard(None)
    return sides.pop() if len(sides) == 1 else None


def signal_price(text):
    """Price Zetro quotes in a single alert: '… · BTC 5 · 78947.6' or '지금 47,047.3'.

    Screener alerts list several coins, so their price is left out.
    """
    if "스크리너" in (text or ""):
        return ""
    m = re.search(r"BTC\s*\d+\s*·\s*([\d.,]+)", text or "") or re.search(r"지금\s*([\d.,]+)", text or "")
    return m.group(1).replace(",", "") if m else ""


def msg_dt(row, naive_tz):
    dt = datetime.fromisoformat(str(row["msg_time"]).replace("Z", "+00:00"))
    return dt.replace(tzinfo=naive_tz) if dt.tzinfo is None else dt


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="/opt/pantera_gate_bot/atropos_signals.jsonl")
    ap.add_argument("--out", default=os.path.join(HERE, "server_signals.csv"))
    ap.add_argument("--raw-out", default=os.path.join(HERE, "server_btc_raw.jsonl"))
    ap.add_argument("--candle-offset", type=int, default=5,
                    help="minutes between the floored message time and the signal candle")
    ap.add_argument("--merge-min", type=int, default=10,
                    help="same-side messages this close together are one signal")
    ap.add_argument("--fixes", default=os.path.join(HERE, "signal_fixes.csv"))
    ap.add_argument("--timeframe", type=int, default=5,
                    help="keep alerts on this candle (alerts naming another one, e.g. BTC 1, are left out)")
    a = ap.parse_args()

    fixes = {}
    if os.path.exists(a.fixes):
        with open(a.fixes, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                fixes[(row["server_time_kst"], row["side"])] = row["fixed_time_kst"]

    raw, sigs = [], []
    with open(a.src, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            row = json.loads(line)
            side = btc_side(row)
            text = row.get("text")
            if not side or other_indicator(text) or timeframe(text) not in (None, a.timeframe):
                continue
            raw.append(line.rstrip("\n"))
            sigs.append((msg_dt(row, KST), side, row.get("source", "telegram"),
                         signal_price(row.get("text"))))
    sigs.sort(key=lambda s: s[0])

    merged = []
    for dt, side, src, price in sigs:
        last = merged[-1] if merged else None
        if last and last["side"] == side and (dt - last["dt"]).total_seconds() <= a.merge_min * 60:
            last["sources"].add(src)
            last["price"] = last["price"] or price
            continue
        merged.append({"dt": dt, "side": side, "sources": {src}, "price": price})

    with open(a.out, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["time_kst", "side", "note", "msg_kst", "sources", "price"])
        for m in merged:
            candle = candle_time(m["dt"], a.candle_offset).strftime("%Y-%m-%d %H:%M")
            fixed = fixes.get((candle, m["side"]))
            w.writerow([fixed or candle, m["side"], f"수정: {candle} → {fixed}" if fixed else "",
                        m["dt"].astimezone(KST).strftime("%Y-%m-%d %H:%M:%S"), "+".join(sorted(m["sources"])), m["price"]])
    with open(a.raw_out, "w", encoding="utf-8") as f:
        f.write("\n".join(raw) + ("\n" if raw else ""))
    print(f"{len(raw)} BTC log lines -> {len(merged)} signals -> {a.out}")


if __name__ == "__main__":
    main()
