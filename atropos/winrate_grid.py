"""Find percent TP / SL / trailing settings with a win rate of at least --min-win.

Every signal is its own trade (no switching or adding), entries and fills as
in grid.py, distances in basis points of the entry (pct_grid.py). Exit shapes:
  tp     whole position at TP1
  be     share F at TP1, rest at TP2, stop to break-even after TP1
  trail  share F at TP1 (F may be 0: trailing take-profit only), rest trails
         DIST behind the best price once price is ACT in favor
A win is a closed trade with net > 0 (fees included); open trades are left out.

Usage
  python3 atropos/winrate_grid.py --candles okx_btc_5m.csv [--min-win 80] [--train 38]
"""
import argparse
import itertools

import numpy as np

import grid
import pct_grid
from backtest import SIGNAL_FILES, load_candles_csv, load_signals

SLS = range(60, 801, 40)
TP1S = range(20, 301, 20)
FRACS = (0.2, 0.5, 0.8)
TP2_STEP = 40
ACTS = range(20, 401, 20)
DISTS = range(10, 201, 10)
USDT = pct_grid.USDT


def combos():
    for sl in SLS:
        for act, dist in itertools.product(ACTS, DISTS):  # trailing take-profit only
            if dist < act:
                yield (sl, 10000, 0.0, "trail", act, dist)
        for tp1 in TP1S:
            yield (sl, tp1, 1.0, "be", tp1 + TP2_STEP, None)  # whole position at TP1
            for frac in FRACS:
                for tp2 in range(tp1 + TP2_STEP, 601, TP2_STEP):
                    yield (sl, tp1, frac, "be", tp2, None)
                for act, dist in itertools.product(ACTS, DISTS):
                    if act >= tp1 and dist < act:
                        yield (sl, tp1, frac, "trail", act, dist)


def describe(p):
    sl, tp1, frac, mode, a, b = p
    if frac == 0:
        exit_ = f"트레일 익절: +{a / 100:.2f}% 부터 최고가 −{b / 100:.2f}%"
    elif frac == 1:
        exit_ = f"TP +{tp1 / 100:.2f}% 전량"
    elif mode == "be":
        exit_ = f"TP1 +{tp1 / 100:.2f}% {int(frac * 100)}% · TP2 +{a / 100:.2f}% (TP1 후 본절)"
    else:
        exit_ = (f"TP1 +{tp1 / 100:.2f}% {int(frac * 100)}% · 나머지 +{a / 100:.2f}% 부터 "
                 f"최고가 −{b / 100:.2f}% 트레일")
    return f"SL −{sl / 100:.2f}% · {exit_}"


def stats(trades, p):
    nets, wins, closed = [], 0, 0
    for t in trades:
        legs = grid.legs(t, *p)
        net = sum(grid.leg(t, q, pts, r) for q, _, pts, r in legs if q) * USDT
        nets.append(net)
        if not any(q and b >= t.n and t.n < t.max_bars for q, b, _, _ in legs):
            closed += 1
            wins += net > 0
    eq = np.cumsum([0, *nets])
    return {"net": eq[-1], "win": wins / closed * 100 if closed else 0, "closed": closed,
            "mdd": -float(np.max(np.maximum.accumulate(eq) - eq)), "worst": min(nets)}


def search(trades, min_win, top):
    found = []
    for p in combos():
        s = stats(trades, p)
        if s["win"] >= min_win:
            found.append((s["net"], p, s))
    found.sort(key=lambda x: x[0], reverse=True)
    return found[:top]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--signals", nargs="+", default=SIGNAL_FILES)
    ap.add_argument("--candles", required=True)
    ap.add_argument("--min-win", type=float, default=80)
    ap.add_argument("--train", type=int, default=38, help="signals used to fit in walk-forward")
    ap.add_argument("--max-bars", type=int, default=288 * 7)
    a = ap.parse_args()

    candles = load_candles_csv(a.candles)
    times = sorted(candles)[:-1]
    idx = {t: i for i, t in enumerate(times)}
    sigs = [s for s in load_signals(a.signals, 9) if s["ts"] in idx]
    trades = [pct_grid.pct_trade(s, candles, times, idx, a.max_bars) for s in sigs]
    for t in trades:
        t.max_bars = a.max_bars

    print(f"{len(trades)} signals {trades[0].label} ~ {trades[-1].label}")
    best = search(trades, a.min_win, 12)
    print(f"\n== all signals, win >= {a.min_win:.0f}%: best net (10000 USDT per trade)")
    for net, p, s in best:
        print(f"{net:>8.0f}  win {s['win']:>5.1f}% ({s['closed']})  MDD {s['mdd']:>7.0f}  "
              f"worst {s['worst']:>6.0f}  {describe(p)}")

    train, test = trades[:a.train], trades[a.train:]
    fit = search(train, a.min_win, 3)
    print(f"\n== walk-forward: fit on {train[0].label} ~ {train[-1].label}, "
          f"test on {test[0].label} ~ {test[-1].label}")
    for net, p, s in fit:
        t = stats(test, p)
        print(f"train {net:>7.0f} win {s['win']:>5.1f}% | test {t['net']:>7.0f} "
              f"win {t['win']:>5.1f}% ({t['closed']})  {describe(p)}")


if __name__ == "__main__":
    main()
