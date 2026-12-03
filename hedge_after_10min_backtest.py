"""If an ST6 trade is negative 10 minutes after entry, add the opposite option (or reverse).

Base = new live rules: Supertrend(10,3) 5m flip, 3xATR(14) spot SL capped 80pt, exit on opposite
flip / 15:15, no profit floors, -8,000 daily loss cap, 15pt pre-move filter, 3-candle cooldown,
max 4 trades, 5 lots. Options by Black-Scholes (Nifty 1m + India VIX prev close), Rs.140/lot RT.

Variants (checked once, at entry + M minutes, if the main leg's option is below entry):
  hedgeN  : buy N lots of the opposite ATM option; it closes when the main leg closes
  reverse : close the main leg and open the opposite side (5 lots) with its own 3xATR stop,
            managed like a normal trade

Usage: python hedge_after_10min_backtest.py <data_dir>
"""
import os, sys
from datetime import date, datetime, time as dtime, timedelta
import pandas as pd
import trail_variants_7yr_backtest as tv
from daily_1500_backtest import prep
from indicator_backtest import atr

LOT, CPL = 65, 140
TRAIN_END = date(2023, 6, 30)
OPP = {"CE": "PE", "PE": "CE"}


def run(days, flips, vprev, atr_at, mode=None, hedge_lots=5, check_min=10):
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
                xp = None
                if hm >= "15:15":
                    xs = O[k]; xp = tv.bs(xs, K, t, iv, side)
                elif ((es - L[k]) if side == "CE" else (H[k] - es)) >= slp:
                    xs = es - slp if side == "CE" else es + slp; xp = tv.bs(xs, K, t, iv, side)
                else:
                    xs = C[k]; ltp = tv.bs(xs, K, t, iv, side)
                    mins = (ts - pos["ts"]).total_seconds() / 60
                    if mode and not pos["checked"] and mins >= check_min:
                        pos["checked"] = True
                        if ltp < ep:
                            if mode == "hedge":
                                hs = OPP[side]; pos["hedge"] = (hs, K, tv.bs(xs, K, t, iv, hs))
                            elif mode == "reverse":
                                xp = ltp; pos["rev"] = True
                    if xp is None:
                        nx = flips.get(ts + timedelta(minutes=1))
                        if nx and nx[0] != side:
                            xp = ltp
                if xp is not None:
                    p = (xp - ep) * 5 * LOT - 5 * CPL
                    if pos.get("hedge"):
                        hs, hk, hep = pos["hedge"]
                        p += (tv.bs(xs, hk, t, iv, hs) - hep) * hedge_lots * LOT - hedge_lots * CPL
                    rows.append((d, p, pos.get("hedge") is not None, pos.get("rev", False), pos.get("isrev", False)))
                    pnl += p; n += 1
                    rev = pos.get("rev"); pos = None
                    if rev and hm < "15:15":
                        ns = OPP[side]; K2 = int(round(xs / 50) * 50)
                        sl2 = min(80.0, max(10.0, 3 * atr_at.get(ts.floor("5min"), 15.0)))
                        pos = dict(side=ns, es=xs, K=K2, ep=tv.bs(xs, K2, t, iv, ns), sl=sl2, ts=ts, checked=True, isrev=True)
                        continue
                    if p < 0: cool = ts + timedelta(minutes=15)
                    if hm >= "15:15": break
            if pos is None and s and "09:20" <= hm <= "14:30" and n < 4:
                if cool is not None and ts < cool: continue
                if pnl <= -8000: continue
                side, pre = s
                if pre is not None and abs(pre) > 15: continue
                slp = min(80.0, max(10.0, 3 * atr_at.get(ts, 15.0)))
                K = int(round(O[k] / 50) * 50)
                pos = dict(side=side, es=O[k], K=K, ep=tv.bs(O[k], K, t, iv, side), sl=slp, ts=ts, checked=False)
    return pd.DataFrame(rows, columns=["date", "pnl", "hedged", "reversed", "is_rev_leg"])


def stats(t, start=None):
    if start: t = t[t.date >= start]
    daily = t.groupby("date").pnl.sum(); eq = daily.cumsum()
    out = {"total": round(t.pnl.sum()), "trades": len(t), "win%": round((t.pnl > 0).mean() * 100),
           "avg loss": round(t[t.pnl < 0].pnl.mean()), "worst day": round(daily.min()), "max_dd": round((eq - eq.cummax()).min())}
    if not start:
        tr, te = t[t.date <= TRAIN_END], t[t.date > TRAIN_END]
        out.update({"train/wk": round(tr.pnl.sum() / 182), "test/wk": round(te.pnl.sum() / 178)})
    return out


if __name__ == "__main__":
    tv.DATA = sys.argv[1]
    m1, m5, st, vix = tv.load()
    vd = sorted(vix.index); vprev = {vd[j]: vix[vd[j - 1]] / 100 for j in range(1, len(vd))}
    days = [(d, g) for d, g in m1.groupby(m1.index.date) if vprev.get(d) is not None and len(g) >= 300]
    flips, a5 = prep(m5, st), atr(m5)
    atr_at = {ts + timedelta(minutes=5): v for ts, v in a5.items()}
    cfgs = [("current new rules", {}), ("hedge 5 lots at 10m if negative", {"mode": "hedge"}),
            ("hedge 3 lots at 10m if negative", {"mode": "hedge", "hedge_lots": 3}),
            ("reverse at 10m if negative", {"mode": "reverse"})]
    r5, r7 = [], []
    for name, c in cfgs:
        t = run(days, flips, vprev, atr_at, **c)
        r5.append({"variant": name, **stats(t, date(2026, 7, 13))}); r7.append({"variant": name, **stats(t)})
    pd.set_option("display.width", 250); pd.set_option("display.max_columns", 20)
    print("LAST 5 MONTHS (13 Jul - 30 Nov 2026)"); print(pd.DataFrame(r5).to_string(index=False))
    print("\nFULL 7 YEARS"); print(pd.DataFrame(r7).to_string(index=False))
    os.makedirs("backtest_results", exist_ok=True)
    pd.DataFrame(r7).to_csv("backtest_results/hedge_after_10min_7yr.csv", index=False)
    pd.DataFrame(r5).to_csv("backtest_results/hedge_after_10min_5mo.csv", index=False)
