"""Atropos BTC 5m: long and short as separate strategies, Pantera style.

Each side gets its own settings, searched on a grid:
- entry: "mkt"   all 10000 USDT at the signal price (market, taker), or
         "split" half at market, half as a limit order d $ better
                 (long: price - d, short: price + d; maker fee), kept open
                 until it fills or the position ends.
- exits, all measured in $ from the signal price:
  SL    stop-market (taker) at price -/+ SL
  BE    once the price has moved BE $ in favour, the stop moves to the
        signal price plus the round-trip fees (taker)
  TP    "fixed": limit (maker) at price +/- TP for the whole position
        "trail": once ACT $ in favour, the stop follows DIST $ behind the
                 best price (taker)
- max open positions on the side (a signal is skipped while that many are open)
- switch: an opposite signal closes the side's positions at its price (taker)
- 7-day expiry at the close (taker)

Fills are conservative: a stop is assumed to hit before a target in the same
candle, a stop never uses the candle's own high/low to move, and a stop gapped
through fills at the candle's open.

Usage
  python3 atropos/split_grid.py --candles okx_btc_5m.csv
  python3 atropos/split_grid.py --candles okx_btc_5m.csv --fit-until 2026-10-31
"""
import argparse
import itertools

import numpy as np

from backtest import SIGNAL_FILES, load_candles_csv, load_signals

NOTIONAL = 10000.0
TAKER, MAKER = 0.0005, 0.0002
MAX_BARS = 288 * 7

SLS = [800, 1200, 1600, 2000, 2500, 3000, 4000]
TPS = [600, 800, 1000, 1500, 2000, 2500, 3000, 4000]
ACTS = [500, 800, 1000, 1500, 2000, 2500]
DISTS = [200, 300, 500, 800, 1000, 1500]
BES = [None, 500, 800, 1200]
DS = [None, 100, 200, 300, 500, 800]      # None = all at market
MAXES = [1, 2, 3]
SWITCH = [False, True]


class Trade:
    """One signal: candles after its signal candle, in $ relative to the signal price."""

    def __init__(self, s, i, entry, H, L, O, C, opp_bar):
        self.label, self.side, self.i, self.entry = s["label"], s["side"], i, entry
        sl = slice(i + 1, min(i + 1 + MAX_BARS, len(C)))
        h, l, o, c = H[sl] - entry, L[sl] - entry, O[sl] - entry, C[sl] - entry
        if self.side == "long":
            self.up, self.dn, self.op, self.cl = h, -l, o, c
        else:
            self.up, self.dn, self.op, self.cl = -l, h, -o, -c
        self.n = len(c)
        self.full = self.n == MAX_BARS              # False: data ends before the expiry
        self.peak_prev = np.concatenate([[-np.inf], np.maximum.accumulate(self.up)[:-1]])
        self.cum_dn = np.maximum.accumulate(self.dn)
        # bar (index into the arrays) of the next opposite signal, closed at its close
        self.opp = opp_bar - i - 1 if opp_bar is not None and opp_bar - i - 1 < self.n else None
        self.sgn = 1 if self.side == "long" else -1
        self.fill = {d: first(self.dn >= d) for d in DS if d is not None}   # bar the limit half fills
        self.cache = {}


def first(mask, start=0):
    if start >= len(mask):
        return None
    k = np.argmax(mask[start:])
    return start + int(k) if mask[start + k] else None


def exit_of(t, sl, be, tp_mode, tp, act, dist, switch):
    """(bar, price in $ from signal, fee rate, kind) for one position."""
    be_stop = t.entry * 2 * TAKER                    # signal price + round-trip fees
    stop = np.full(t.n, -float(sl))
    if be is not None:
        stop = np.where(t.peak_prev >= be, max(-sl, be_stop), stop)
    if tp_mode == "trail":
        trail = np.where(t.peak_prev >= act, t.peak_prev - dist, -np.inf)
        stop = np.maximum(stop, trail)
    hit = -t.dn <= stop
    k_stop = first(hit)
    k_tp = first(t.up >= tp) if tp_mode == "fixed" else None
    end = t.n - 1
    if switch and t.opp is not None:
        end = t.opp
    cands = []
    if k_stop is not None and k_stop <= end:
        cands.append((k_stop, 0, min(stop[k_stop], t.op[k_stop]), TAKER,
                      "SL" if stop[k_stop] <= -sl + 1e-9 else ("BE" if stop[k_stop] <= be_stop + 1e-9 else "TR")))
    if k_tp is not None and k_tp <= end:
        cands.append((k_tp, 1, max(float(tp), t.op[k_tp]), MAKER, "TP"))
    if cands:
        k, _, p, fee, kind = min(cands)
        return k, p, fee, kind
    if switch and t.opp is not None:
        return end, t.cl[end], TAKER, "OPP"
    return end, t.cl[end], TAKER, ("EXP" if t.full else "OPEN")


def pnl(t, ex, d):
    """Net USDT of one position and the share of it that got filled."""
    k, p, fee, kind = ex
    e, sg = t.entry, t.sgn
    exit_px = e + sg * p
    if d is None:
        q = NOTIONAL / e
        return q * p - NOTIONAL * TAKER - q * exit_px * fee, 1.0
    q = NOTIONAL / 2 / e
    out = q * p - NOTIONAL / 2 * TAKER - q * exit_px * fee
    kf = t.fill[d]
    # same candle as a take-profit: assume the dip to the limit did not come first
    if kf is not None and (kf < k or (kf == k and kind != "TP")):
        out += q * (p + d) - q * (e - sg * d) * MAKER - q * exit_px * fee
        return out, 1.0
    return out, 0.5


def run_side(trades, params):
    """Positions actually taken under one side's settings: [(trade, exit, net, filled)]."""
    sl, be, tp_mode, tp, act, dist, d, mx, sw = params
    taken, open_ends = [], []
    for t in trades:
        open_ends = [e for e in open_ends if e > t.i]
        if len(open_ends) >= mx:
            continue
        key = (sl, be, tp_mode, tp, act, dist, sw)
        ex = t.cache.get(key)
        if ex is None:
            ex = t.cache[key] = exit_of(t, sl, be, tp_mode, tp, act, dist, sw)
        net, filled = pnl(t, ex, d)
        taken.append((t, ex, net, filled))
        open_ends.append(t.i + 1 + ex[0])
    return taken


def stats(taken):
    nets = np.array([x[2] for x in taken]) if taken else np.zeros(0)
    eq = np.cumsum(nets)
    dd = float(np.max(np.maximum.accumulate(np.concatenate([[0], eq])) - np.concatenate([[0], eq]))) if len(eq) else 0.0
    return {"n": len(nets), "net": float(nets.sum()), "win": float((nets > 0).mean()) if len(nets) else 0.0,
            "dd": dd, "worst": float(nets.min()) if len(nets) else 0.0}


def mtm(taken, n_bars):
    """Mark-to-market equity per candle, open positions valued at the close."""
    eq = np.zeros(n_bars)
    for t, (k, p, fee, _), net, filled in taken:
        q = NOTIONAL / t.entry * filled
        start = t.i + 1
        eq[start:start + k + 1] += q * t.cl[:k + 1] - NOTIONAL * TAKER * filled
        eq[start + k + 1:] += net
    return eq


def grid(trades):
    rows = []
    for sl, be, d, mx, sw in itertools.product(SLS, BES, DS, MAXES, SWITCH):
        for tp in TPS:
            if be is not None and be >= tp:
                continue
            rows.append((sl, be, "fixed", tp, None, None, d, mx, sw))
        for act, dist in itertools.product(ACTS, DISTS):
            if dist >= act + sl or (be is not None and be >= act + 1000):
                continue
            rows.append((sl, be, "trail", 0, act, dist, d, mx, sw))
    return rows


def describe(p):
    sl, be, mode, tp, act, dist, d, mx, sw = p
    s = f"SL {sl}" + (f" BE {be}" if be else "")
    s += f" TP {tp}" if mode == "fixed" else f" trail {act}/{dist}"
    s += " 즉시" if d is None else f" 절반+지정가 -{d}"
    return s + f" max{mx}" + (" 스위칭" if sw else "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--candles", required=True)
    ap.add_argument("--signals", nargs="+", default=SIGNAL_FILES)
    ap.add_argument("--fit-until", default="2026-10-31", help="walk-forward: fit on signals up to this date")
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--rank", choices=["fit", "robust"], default="robust")
    a = ap.parse_args()

    candles = load_candles_csv(a.candles)
    times = sorted(candles)
    idx = {t: i for i, t in enumerate(times)}
    O, H, L, C = (np.array([candles[t][j] for t in times]) for j in range(4))
    sigs = [s for s in load_signals(a.signals, 9) if s["ts"] in idx]
    trades = []
    for n, s in enumerate(sigs):
        i = idx[s["ts"]]
        opp = next((idx[x["ts"]] for x in sigs[n + 1:] if x["side"] != s["side"]), None)
        trades.append(Trade(s, i, C[i], H, L, O, C, opp))
    print(f"{len(trades)} signals {trades[0].label} ~ {trades[-1].label}")
    rows = grid(trades)
    print(f"{len(rows)} settings per side")

    for side in ("long", "short"):
        tr = [t for t in trades if t.side == side]
        fit = [t for t in tr if t.label[:10] <= a.fit_until]
        test = [t for t in tr if t.label[:10] > a.fit_until]
        print(f"\n=== {side}: {len(tr)} signals (fit {len(fit)}, test {len(test)}) ===")
        res = []
        for p in rows:
            taken = run_side(tr, p)
            full = stats(taken)
            f = stats([x for x in taken if x[0].label[:10] <= a.fit_until])
            te = stats([x for x in taken if x[0].label[:10] > a.fit_until])
            res.append((p, full, f, te))
        for combo in [("즉시", "fixed"), ("즉시", "trail"), ("분할", "fixed"), ("분할", "trail")]:
            sub = [r for r in res if (r[0][6] is None) == (combo[0] == "즉시") and r[0][2] == combo[1]]
            if a.rank == "fit":
                # pick on the fit period, report the test period
                sub.sort(key=lambda r: r[2]["net"] / max(r[2]["dd"], 300), reverse=True)
            else:
                # robust: the weaker of the two periods, then net over drawdown on the full period
                sub.sort(key=lambda r: (min(r[2]["net"], r[3]["net"]), r[1]["net"] / max(r[1]["dd"], 300)),
                         reverse=True)
            print(f"-- {combo[0]} / {combo[1]} (rank: {a.rank})")
            for p, full, f, te in sub[:a.top]:
                print(f"  {describe(p):<46} fit {f['net']:>6.0f}/{-f['dd']:>5.0f}  "
                      f"test {te['net']:>6.0f}/{-te['dd']:>5.0f} ({te['n']})  "
                      f"full {full['net']:>6.0f}/{-full['dd']:>5.0f} n{full['n']} win {full['win']:.0%}")


if __name__ == "__main__":
    main()


# Picks: among settings that made money both before and after --fit-until,
# the best net over mark-to-market drawdown for each entry / take-profit combination.
PICKS = {
    "long": {
        "즉시 / 고정": (1200, 800, "fixed", 2500, None, None, None, 1, False),
        "즉시 / 트레일": (1200, 800, "trail", 0, 1500, 1000, None, 2, False),
        "분할 / 고정": (1200, 800, "fixed", 2500, None, None, 100, 1, False),
        "분할 / 트레일": (1200, 800, "trail", 0, 1500, 1000, 100, 2, False),
    },
    "short": {
        "즉시 / 고정": (2000, 1200, "fixed", 3000, None, None, None, 2, True),
        "즉시 / 트레일": (2000, None, "trail", 0, 1500, 1500, None, 2, True),
        "분할 / 고정": (2000, 1200, "fixed", 3000, None, None, 100, 2, True),
        "분할 / 트레일": (2000, None, "trail", 0, 1500, 1500, 100, 2, True),
    },
}
