"""Can we cut the fast stop-losses? Tested on the new live rules (ST6, 3xATR SL capped 80pt,
no profit floors, -8,000 loss cap only, 15pt pre-move filter, 3-candle cooldown, 5 lots).

Variants:
  momentum X : skip a flip if Nifty moved < X pts in the signal direction over the 30 min before
               (measured from 5m closes ending at the signal candle)
  early M/N  : exit at market if the trade has not been >= N pts in profit (spot) within M minutes
Walk-forward: train 2020-01..2023-06, test 2023-07..2026-11.

Usage: python quick_loss_filters_backtest.py <data_dir>
"""
import os, sys
from datetime import date, datetime, time as dtime, timedelta
import pandas as pd
import trail_variants_7yr_backtest as tv
from daily_1500_backtest import prep
from indicator_backtest import atr

TRAIN_END = date(2023, 6, 30)


def run(days, flips, vprev, atr_at, c5, mom=None, early=None):
    rows = []
    for d, day in days:
        iv = vprev[d]; exp_dt = datetime.combine(tv.expiry_for(d), dtime(15, 30))
        pos, n, pnl, cool = None, 0, 0.0, None
        O, H, L, C = day.Open.values, day.High.values, day.Low.values, day.Close.values
        for k, ts in enumerate(day.index):
            hm = ts.strftime("%H:%M"); t = (exp_dt - ts.replace(tzinfo=None)).total_seconds() / (365 * 86400)
            s = flips.get(ts)
            if pos:
                side, es, K, ep, slp = pos["side"], pos["es"], pos["K"], pos["ep"], pos["sl"]
                xp = why = None
                mins = (ts - pos["ts"]).total_seconds() / 60
                if hm >= "15:15":
                    xp, why = tv.bs(O[k], K, t, iv, side), "EOD"
                elif ((es - L[k]) if side == "CE" else (H[k] - es)) >= slp:
                    xp, why = tv.bs(es - slp if side == "CE" else es + slp, K, t, iv, side), "SL"
                else:
                    pos["best"] = max(pos["best"], (H[k] - es) if side == "CE" else (es - L[k]))
                    if early and mins >= early[0] and pos["best"] < early[1]:
                        xp, why = tv.bs(C[k], K, t, iv, side), "EARLY"
                    else:
                        nx = flips.get(ts + timedelta(minutes=1))
                        if nx and nx[0] != side:
                            xp, why = tv.bs(C[k], K, t, iv, side), "FLIP"
                if xp is not None:
                    p = (xp - ep) * 325 - 700
                    rows.append((d, p, why, mins)); pnl += p; n += 1; pos = None
                    if p < 0: cool = ts + timedelta(minutes=15)
                    if hm >= "15:15": break
            if pos is None and s and "09:20" <= hm <= "14:30" and n < 4:
                if cool is not None and ts < cool: continue
                if pnl <= -8000: continue
                side, pre = s
                if pre is not None and abs(pre) > 15: continue
                if mom is not None:
                    w = c5[(c5.index < ts - timedelta(minutes=5)) & (c5.index >= ts - timedelta(minutes=35))]
                    run_pts = ((O[k] - w.min()) if side == "CE" else (w.max() - O[k])) if len(w) else 0
                    if run_pts < mom: continue
                slp = min(80.0, max(10.0, 3 * atr_at.get(ts, 15.0)))
                K = int(round(O[k] / 50) * 50)
                pos = dict(side=side, es=O[k], K=K, ep=tv.bs(O[k], K, t, iv, side), sl=slp, ts=ts, best=0.0)
    return pd.DataFrame(rows, columns=["date", "pnl", "why", "mins"])


def stats(t):
    daily = t.groupby("date").pnl.sum(); eq = daily.cumsum()
    tr, te = t[t.date <= TRAIN_END], t[t.date > TRAIN_END]
    y = t.groupby([d.year for d in t.date]).pnl.sum()
    loss = t[t.pnl < 0]
    return {"7yr total": round(t.pnl.sum()), "train/wk": round(tr.pnl.sum() / 182), "test/wk": round(te.pnl.sum() / 178),
            "trades": len(t), "win%": round((t.pnl > 0).mean() * 100),
            "losses <=30m": int((loss.mins <= 30).sum()), "avg loss": round(loss.pnl.mean()),
            "losing yrs": int((y < 0).sum()), "2025": round(y.get(2025, 0)),
            "max_dd": round((eq - eq.cummax()).min()), "worst day": round(daily.min())}


if __name__ == "__main__":
    tv.DATA = sys.argv[1]
    m1, m5, st, vix = tv.load()
    vd = sorted(vix.index); vprev = {vd[j]: vix[vd[j - 1]] / 100 for j in range(1, len(vd))}
    days = [(d, g) for d, g in m1.groupby(m1.index.date) if vprev.get(d) is not None and len(g) >= 300]
    flips, a5 = prep(m5, st), atr(m5)
    atr_at = {ts + timedelta(minutes=5): v for ts, v in a5.items()}
    cfgs = [("NEW live rules (baseline)", {})]
    cfgs += [(f"momentum >= {x}pt", {"mom": x}) for x in (20, 30, 40)]
    cfgs += [(f"early exit {m}m/<{n}pt", {"early": (m, n)}) for m, n in ((10, 10), (15, 10), (15, 20), (30, 20), (30, 30))]
    cfgs += [("momentum 30 + early 15m/<10", {"mom": 30, "early": (15, 10)})]
    rows = []
    for name, c in cfgs:
        rows.append({"config": name, **stats(run(days, flips, vprev, atr_at, m5.Close, **c))})
        print(name, "done", flush=True)
    r = pd.DataFrame(rows)
    os.makedirs("backtest_results", exist_ok=True); r.to_csv("backtest_results/quick_loss_filters.csv", index=False)
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 20)
    print(r.to_string(index=False))
