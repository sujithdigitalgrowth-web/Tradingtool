"""Paper-only "reverse after 10 minutes" shadow book, run alongside the main ST6 bot.

Added 2026-12-03 to test hedge_after_10min_backtest.py's "reverse" variant live
without touching the main bot's trades:

  * Every main entry (non-test) is copied into the shadow book, if the shadow
    book is flat at that moment.
  * REVERSE_CHECK_MIN minutes after a copied entry, if the option is below its
    entry price, the shadow book closes it (REV_CUT) and buys the opposite ATM
    option (same expiry rule as the main bot, lots = main bot lots) with a fresh
    3xATR spot stop. The reversed leg is never reversed again.
  * Otherwise every shadow leg exits like the main bot: 3xATR spot stop,
    Supertrend flip against it, 15:15 square-off.

Never places orders. Trades go to logs/shadow_reverse_trades.json (not the main
trade history), the open leg to logs/shadow_state.json so a restart resumes it.
P&L is gross (no costs), same as the main trade log.
"""
import json
from logzero import logger
import os
import threading
import time
from datetime import datetime

import backtest as bt


REVERSE_CHECK_MIN = 10
SHADOW_TRADES_FILE = "logs/shadow_reverse_trades.json"
SHADOW_STATE_FILE = "logs/shadow_state.json"
LTP_POLL_SECS = 15      # REST poll interval for a shadow leg the main bot isn't holding
SPOT_POLL_SECS = 10     # REST poll interval for Nifty while the main bot is flat
OPP = {"CE": "PE", "PE": "CE"}


class ShadowReverse:
    def __init__(self, trader, lt_module):
        self.t = trader
        self._ltmod = lt_module
        self._lock = threading.Lock()
        self.pos = None
        self.trades = []
        self._last_ltp_poll = 0.0
        self._last_spot_poll = 0.0
        self._load()

    # ── helpers ────────────────────────────────────────────────
    @property
    def active(self):
        return self.pos is not None

    def _lt(self):
        return self._ltmod         # the live_trader module (passed in to avoid a circular import)

    def _load(self):
        lt = self._lt()
        today = lt._today().isoformat()
        try:
            if os.path.exists(SHADOW_TRADES_FILE):
                with open(SHADOW_TRADES_FILE) as f:
                    self.trades = [r for r in json.load(f) if r.get("date") == today]
            if os.path.exists(SHADOW_STATE_FILE):
                with open(SHADOW_STATE_FILE) as f:
                    s = json.load(f)
                if s and s.get("date") == today:
                    self.pos = s
                    logger.info(f"[SHADOW] resumed open leg {s.get('symbol')} from state file")
        except Exception as e:
            logger.warning(f"[SHADOW] load failed: {e}")

    def _save_pos(self):
        try:
            os.makedirs("logs", exist_ok=True)
            tmp = SHADOW_STATE_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.pos, f, default=str)
            os.replace(tmp, SHADOW_STATE_FILE)
        except Exception as e:
            logger.warning(f"[SHADOW] state save failed: {e}")

    def _append(self, rec):
        try:
            os.makedirs("logs", exist_ok=True)
            hist = []
            if os.path.exists(SHADOW_TRADES_FILE):
                with open(SHADOW_TRADES_FILE) as f:
                    hist = json.load(f)
            hist.append(rec)
            tmp = SHADOW_TRADES_FILE + ".tmp"
            with open(tmp, "w") as f:
                json.dump(hist, f, indent=2, default=str)
            os.replace(tmp, SHADOW_TRADES_FILE)
        except Exception as e:
            logger.warning(f"[SHADOW] trade log append failed: {e}")

    def reset_day(self):
        with self._lock:
            self.trades = []
            if self.pos is not None and self.pos.get("date") != self._lt()._today().isoformat():
                self.pos = None
                self._save_pos()

    def _spot(self):
        t = self.t
        if t.position.get("active"):
            return t.nifty_ltp            # main monitor loop refreshes it every 5s
        if time.monotonic() - self._last_spot_poll >= SPOT_POLL_SECS:
            self._last_spot_poll = time.monotonic()
            return t.get_nifty_ltp()
        return t.nifty_ltp

    def _ltp(self, force=False):
        p, t = self.pos, self.t
        mp = t.position
        if mp.get("active") and mp.get("token") == p["token"] and mp.get("live_ltp"):
            return mp["live_ltp"]
        if force or time.monotonic() - self._last_ltp_poll >= LTP_POLL_SECS:
            self._last_ltp_poll = time.monotonic()
            v = t.get_option_ltp(p["symbol"], p["token"])
            if v:
                p["live_ltp"] = round(v, 2)
        return p.get("live_ltp")

    # ── entry ──────────────────────────────────────────────────
    def mirror(self, main_pos):
        """Copy a fresh main-bot entry into the shadow book."""
        if main_pos.get("is_test") or not main_pos.get("active"):
            return
        lt = self._lt()
        with self._lock:
            if self.pos is not None:
                logger.info(f"[SHADOW] busy with {self.pos['symbol']} — not copying {main_pos['symbol']}")
                return
            self.pos = {
                "date": lt._today().isoformat(), "symbol": main_pos["symbol"], "token": main_pos["token"],
                "side": main_pos["side"], "strike": main_pos["strike"], "expiry": main_pos.get("expiry"),
                "qty": main_pos["qty"], "entry_price": main_pos["entry_price"],
                "entry_spot": main_pos["entry_spot"],
                "sl": main_pos.get("spot_sl_pts") or bt.ST6_SPOT_SL,
                "entry_time": main_pos["entry_time"], "entry_ts": lt._now().isoformat(),
                "checked": False, "is_rev": False, "live_ltp": main_pos["entry_price"],
                "st_last_candle_ts": str(self.t._st_ref.get("ts")),
            }
            self._save_pos()
        logger.info(f"[SHADOW] copied entry {main_pos['symbol']} @{main_pos['entry_price']}")

    def _open_reverse(self, side, spot):
        lt, t = self._lt(), self.t
        strike = int(round(spot / 50) * 50)
        expiry = lt._next_thursday(t._scrip)
        token, symbol = lt._find_option(t._scrip, strike, side, expiry)
        if not token:
            logger.warning(f"[SHADOW] reverse leg: option {strike}{side} {expiry} not found — staying flat")
            return
        ltp = t.get_option_ltp(symbol, token)
        if not ltp:
            logger.warning(f"[SHADOW] reverse leg: LTP fetch failed for {symbol} — staying flat")
            return
        with self._lock:
            self.pos = {
                "date": lt._today().isoformat(), "symbol": symbol, "token": token, "side": side,
                "strike": strike, "expiry": str(expiry), "qty": t.lots * bt.LOT_SIZE,
                "entry_price": round(ltp, 2), "entry_spot": round(spot, 2), "sl": t._spot_sl_points(),
                "entry_time": lt._now().strftime("%H:%M"), "entry_ts": lt._now().isoformat(),
                "checked": True, "is_rev": True, "live_ltp": round(ltp, 2),
                "st_last_candle_ts": str(t._st_ref.get("ts")),
            }
            self._save_pos()
        logger.info(f"[SHADOW] reversed into {symbol} @{ltp} (stop {self.pos['sl']}pt)")
        lt._tg(f"🔁 <b>[SHADOW] REVERSE ENTRY</b>\nSymbol : {symbol}\nLTP    : ₹{ltp:.2f}\n"
               f"Spot   : {spot:.2f}\nTime   : {lt._now().strftime('%H:%M')}")

    # ── exit ───────────────────────────────────────────────────
    def _close(self, reason, ltp):
        lt = self._lt()
        with self._lock:
            p = self.pos
            if p is None:
                return
            ltp = ltp or p.get("live_ltp") or p["entry_price"]
            pnl = round((ltp - p["entry_price"]) * p["qty"], 2)
            rec = {"date": p["date"], "time": p["entry_time"], "exit_time": lt._now().strftime("%H:%M"),
                   "symbol": p["symbol"], "side": p["side"], "strike": p["strike"],
                   "entry": p["entry_price"], "exit": round(ltp, 2), "entry_spot": p["entry_spot"],
                   "qty": p["qty"], "lots": p["qty"] // bt.LOT_SIZE, "pnl": pnl, "reason": reason,
                   "leg": "reverse" if p["is_rev"] else "copy", "sl_pts": p["sl"], "paper": True}
            self.trades.append(rec)
            self.pos = None
            self._save_pos()
        self._append(rec)
        day = sum(r["pnl"] for r in self.trades)
        logger.info(f"[SHADOW] closed {rec['symbol']} {reason} ltp={ltp} pnl={pnl} (shadow day ₹{day:,.2f})")
        lt._tg(f"{'✅' if pnl >= 0 else '🔴'} <b>[SHADOW] EXIT — {reason}</b>\nSymbol : {rec['symbol']} ({rec['leg']})\n"
               f"Entry  : ₹{rec['entry']:.2f}  Exit: ₹{rec['exit']:.2f}\nP&L    : ₹{pnl:,.2f}\n"
               f"Shadow day: ₹{day:,.2f}  |  Main day: ₹{self.t.daily_pnl:,.2f}")

    # ── per-poll management (monitor loop, every ~5s) ──────────
    def manage(self):
        p = self.pos
        if p is None:
            return
        lt, t = self._lt(), self.t
        now = lt._now(); hm = now.strftime("%H:%M")
        if p.get("date") != lt._today().isoformat():
            self.pos = None; self._save_pos(); return
        ltp = self._ltp()
        if hm >= lt.SQUAREOFF_TIME:
            self._close("EOD_SQUAREOFF", self._ltp(force=True)); return
        spot = self._spot()
        if spot:
            adverse = (p["entry_spot"] - spot) if p["side"] == "CE" else (spot - p["entry_spot"])
            if adverse >= p["sl"]:
                self._close("ST_SPOT_SL", self._ltp(force=True)); return
        if not p["checked"]:
            mins = (now - datetime.fromisoformat(p["entry_ts"])).total_seconds() / 60
            if mins >= REVERSE_CHECK_MIN:
                p["checked"] = True; self._save_pos()
                ltp = self._ltp(force=True)
                if ltp is not None and ltp < p["entry_price"] and spot:
                    side = p["side"]
                    self._close("REV_CUT", ltp)
                    self._open_reverse(OPP[side], spot)
                    return
                logger.info(f"[SHADOW] 10-min check: {p['symbol']} ltp={ltp} ≥ entry {p['entry_price']} — keeping")
        st_ts = t._st_ref.get("ts")
        if st_ts is not None and str(st_ts) != p.get("st_last_candle_ts"):
            p["st_last_candle_ts"] = str(st_ts)
            v, pv = t._st_ref.get("value"), t._st_ref.get("prev")
            if v is not None and pv is not None and v != pv and (
                    (p["side"] == "CE" and v == -1) or (p["side"] == "PE" and v == 1)):
                self._close("ST_FLIP", self._ltp(force=True)); return

    def state(self):
        p = dict(self.pos) if self.pos else None
        if p:
            ltp = p.get("live_ltp") or p["entry_price"]
            p["live_pnl"] = round((ltp - p["entry_price"]) * p["qty"], 2)
        return {"enabled": True, "rule": f"copy main entry; if option < entry after {REVERSE_CHECK_MIN} min, "
                                         f"exit and buy the opposite side",
                "position": p, "trades": list(self.trades),
                "daily_pnl": round(sum(r["pnl"] for r in self.trades), 2)}
