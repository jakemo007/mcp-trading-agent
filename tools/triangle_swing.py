"""
tools/triangle_swing.py -- swing-trade backtest of the triangle-family patterns with trailing stops.

No portfolio caps: every LONG signal is taken, each sized to risk the same fixed
amount (``risk_per_trade``, ₹2,000 = 2% of ₹1,00,000). There is no limit on open
positions, no per-stock cap and no cash limit; instead the result reports how much
capital the trades would have needed at the peak.

Signals are the LONG events from tools.triangle_backtest.iter_events: a close above
a pattern's upper line (BREAKOUT) or a wick below its lower line that closes back
inside (SWEEP_RECLAIM), on a liquid stock closing above its 20-day EMA. Entry at
the next day's open, first stop from the pattern (at least 0.5 ATR away).

Exits, fixed before looking at any result (NSE cash is LONG only overnight):

    TRAIL_2ATR       stop trails 2 ATR below the highest close since entry
    TRAIL_3ATR       ... 3 ATR
    TRAIL_4ATR       ... 4 ATR
    TRAIL_SWING_LOW  stop trails just under the latest confirmed swing low
    FIXED_TARGET     reference only: the pattern target (at least 2R), no trailing

Trails never move down and have no profit target; a trade also closes after
``max_hold`` trading days. The best trail is picked on the first part of the period
(``split_date``) and judged on the rest, which it was not picked on.

Every trade gets P(>= 2R): the walk-forward probability that it ends with at least
2R, known on the signal day (tools.setup_probability).

Command line:

    python -m tools.triangle_swing --universe ALL --years 5
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools import setup_probability as SP  # noqa: E402
from tools import triangle_backtest as TB  # noqa: E402
from tools.patterns import (  # noqa: E402
    BREAKOUT,
    DEFAULT_PARAMS,
    PATTERNS,
    PLAIN_NAMES,
    Bars,
    Params,
    make_bars,
    trade_plan,
)

logger = logging.getLogger(__name__)

TRAILS = ("TRAIL_2ATR", "TRAIL_3ATR", "TRAIL_4ATR", "TRAIL_SWING_LOW")
EXITS = TRAILS + ("FIXED_TARGET",)
EXIT_WORDS = {
    "TRAIL_2ATR": "Trail 2 ATR below the highest close",
    "TRAIL_3ATR": "Trail 3 ATR below the highest close",
    "TRAIL_4ATR": "Trail 4 ATR below the highest close",
    "TRAIL_SWING_LOW": "Trail under the latest swing low",
    "FIXED_TARGET": "Fixed target, at least 2R (reference)",
}
SIGNAL_SETS = ("TRIANGLES", "BASELINE")
RESULTS_FILE = TB.DATA_DIR / "triangle_swing_results.json"


@dataclass(frozen=True)
class SwingConfig:
    years: int = 5
    capital: float = 100_000.0       # reference capital for the % figures only, never a limit
    risk_per_trade: float = 2_000.0  # rupees risked on every trade (2% of the reference capital)
    cost_pct: float = 0.003          # round trip, charged half on entry and half on exit
    max_hold: int = 250              # trading days (about a year): let the trail decide
    ema_filter: int = 20
    swing_buffer_atr: float = 0.1    # TRAIL_SWING_LOW sits this far under the swing low
    split_date: str = "2025-01-01"   # pick the best trail before this date, judge it after


DEFAULT_SWING = SwingConfig()


# ══════════════════════════════════════════════════════════════
#  Exits
# ══════════════════════════════════════════════════════════════

def simulate_exit(b: Bars, variant: str, plan: Dict[str, float], start: int, scfg: SwingConfig,
                  pivot_half: int = DEFAULT_PARAMS.pivot_half) -> Dict[str, Any]:
    """Walk a LONG trade forward from its entry bar under one exit style.

    The trailing stop moves only at a bar's close (so it applies from the next bar)
    and never moves down. The stop is checked before the target on every bar and a
    gap through a level fills at the open. Also returns the best close reached (in R),
    to show how much of the move the exit kept. OPEN = data ended; exit = last close.
    """
    entry, stop, target, risk = plan["entry"], plan["stop"], plan["target"], plan["risk"]
    first_stop = stop
    best_close = entry
    atr_mult = {"TRAIL_2ATR": 2.0, "TRAIL_3ATR": 3.0, "TRAIL_4ATR": 4.0}.get(variant)
    last = min(start + scfg.max_hold, b.n)

    def done(outcome: str, price: float, k: int) -> Dict[str, Any]:
        return {"outcome": outcome, "exit": float(price), "exit_bar": k,
                "best_r": round((best_close - entry) / risk, 3)}

    for k in range(start, last):
        o, h, l, c = b.o[k], b.h[k], b.l[k], b.c[k]
        label = "STOP" if stop <= first_stop else "TRAIL_STOP"
        if k > start and o <= stop:
            return done(label, o, k)
        if l <= stop:
            return done(label, stop, k)
        if variant == "FIXED_TARGET":
            if k > start and o >= target:
                return done("TARGET", o, k)
            if h >= target:
                return done("TARGET", target, k)
        best_close = max(best_close, c)
        if atr_mult is not None:
            stop = max(stop, best_close - atr_mult * float(b.atr[k]))
        elif variant == "TRAIL_SWING_LOW":
            j = int(np.searchsorted(b.pl_idx, k - pivot_half, side="right")) - 1   # latest swing confirmed by k
            if j >= 0 and b.pl_idx[j] >= start:
                stop = max(stop, float(b.l[b.pl_idx[j]]) - scfg.swing_buffer_atr * float(b.atr[k]))
    if last - start >= scfg.max_hold:
        return done("TIMEOUT", b.c[last - 1], last - 1)
    return done("OPEN", b.c[b.n - 1], b.n - 1)


# ══════════════════════════════════════════════════════════════
#  Signals (per symbol, in a worker process)
# ══════════════════════════════════════════════════════════════

def swing_candidates(job: Tuple[str, pd.DataFrame, Params, TB.BacktestConfig, SwingConfig]) -> List[Dict[str, Any]]:
    """Every LONG signal for one stock that passes the liquidity and EMA filters, with its exit under each style."""
    symbol, df, params, cfg, scfg = job
    if df is None or len(df) < cfg.warmup + 30 or symbol.upper() in TB.INDEX_SYMBOLS:
        return []
    b = make_bars(df, params)
    liquid = TB.liquidity_gate(symbol, b, cfg)
    sma50 = TB.sma(b.c)
    ema = pd.Series(b.c).ewm(span=scfg.ema_filter, adjust=False).mean().to_numpy()
    out: List[Dict[str, Any]] = []
    for t, ev in TB.iter_events(b, params, cfg):
        if ev.direction != "LONG" or t + 1 >= b.n or not liquid(t) or b.c[t] <= ema[t]:
            continue
        plan = trade_plan(b, ev, float(b.o[t + 1]), params)
        if plan is None:
            continue
        qty = int(math.floor(scfg.risk_per_trade / plan["risk"]))
        if qty <= 0:
            continue
        rec: Dict[str, Any] = {
            "symbol": symbol,
            "signal_date": str(b.dates[t]),
            "entry_date": str(b.dates[t + 1]),
            "entry": round(plan["entry"], 2),
            "stop": round(plan["stop"], 2),
            "target": round(plan["target"], 2),
            "risk": round(plan["risk"], 4),
            "qty": qty,
        }
        rec.update(TB.setup_fields(b, ev, plan, sma50))
        for v in EXITS:
            res = simulate_exit(b, v, plan, t + 1, scfg, params.pivot_half)
            value_in = qty * plan["entry"]
            value_out = qty * res["exit"]
            pnl = value_out - value_in - (value_in + value_out) * scfg.cost_pct / 2
            rec[v + "_outcome"] = res["outcome"]
            rec[v + "_exit"] = round(res["exit"], 2)
            rec[v + "_exit_date"] = str(b.dates[res["exit_bar"]])
            rec[v + "_bars"] = int(res["exit_bar"] - t)
            rec[v + "_pnl"] = round(pnl, 2)
            rec[v + "_r"] = round(pnl / (qty * plan["risk"]), 3)
            rec[v + "_best_r"] = res["best_r"]
        out.append(rec)
    return out


# ══════════════════════════════════════════════════════════════
#  Uncapped book: every signal, fixed rupee risk
# ══════════════════════════════════════════════════════════════

def _drawdown_rupees(pnl_curve: np.ndarray) -> float:
    peak = np.maximum.accumulate(np.concatenate(([0.0], pnl_curve)))[1:]
    return float((pnl_curve - peak).min()) if len(pnl_curve) else 0.0


def run_book(cands: pd.DataFrame, variant: str, closes: Dict[str, pd.Series], calendar: List[str],
             scfg: SwingConfig) -> Dict[str, Any]:
    """Daily rupee P&L (realised + open trades marked to market), capital in use and open positions."""
    pos = {d: i for i, d in enumerate(calendar)}
    n = len(calendar)
    realised = np.zeros(n)
    unreal = np.zeros(n)
    deployed = np.zeros(n + 1)
    count = np.zeros(n + 1)
    close_arr = {s: c.to_numpy(dtype=float) for s, c in closes.items()}
    for r in cands.to_dict("records"):
        e = pos.get(r["entry_date"])
        x = pos.get(r[variant + "_exit_date"])
        if e is None or x is None:
            continue
        realised[x] += r[variant + "_pnl"]
        if x > e:
            px = close_arr[r["symbol"]][e:x]
            px = np.where(np.isfinite(px), px, r["entry"])
            unreal[e:x] += r["qty"] * (px - r["entry"])
        deployed[e] += r["qty"] * r["entry"]
        deployed[x] -= r["qty"] * r["entry"]
        count[e] += 1
        count[x] -= 1
    pnl_curve = np.cumsum(realised) + unreal
    return {"curve": [(d, round(float(v), 2)) for d, v in zip(calendar, pnl_curve)],
            "deployed": np.cumsum(deployed)[:n], "open": np.cumsum(count)[:n]}


def book_stats(cands: pd.DataFrame, variant: str, book: Dict[str, Any], scfg: SwingConfig) -> Dict[str, Any]:
    closed = cands[cands[variant + "_outcome"] != "OPEN"]
    r = cands[variant + "_r"]
    pnl_curve = np.array([v for _, v in book["curve"]], dtype=float)
    peak_cap = float(book["deployed"].max()) if len(book["deployed"]) else 0.0
    total = float(cands[variant + "_pnl"].sum())
    early = closed[(closed["entry_date"] < scfg.split_date)
                   & (closed[variant + "_exit_date"] < scfg.split_date)]
    late = cands[cands["entry_date"] >= scfg.split_date]
    by_year = cands.groupby(cands["entry_date"].str.slice(0, 4))[variant + "_pnl"].sum().round(0)
    out = {
        "trades": int(len(cands)),
        "still_open": int((cands[variant + "_outcome"] == "OPEN").sum()),
        "win_rate": round(float((r > 0).mean() * 100), 1),
        "avg_r": round(float(r.mean()), 3),
        "median_r": round(float(r.median()), 3),
        "pct_2r_or_more": round(float((r >= 2).mean() * 100), 1),
        "pct_5r_or_more": round(float((r >= 5).mean() * 100), 1),
        "best_r": round(float(r.max()), 2),
        "avg_best_r": round(float(cands[variant + "_best_r"].mean()), 2),
        "kept_of_best_pct": round(float(r.clip(lower=0).sum() / max(cands[variant + "_best_r"].clip(lower=0).sum(), 1e-9) * 100), 1),
        "avg_days": round(float(cands[variant + "_bars"].mean()), 1),
        "total_pnl": round(total, 0),
        "max_drawdown_rupees": round(_drawdown_rupees(pnl_curve), 0),
        "peak_capital_needed": round(peak_cap, 0),
        "peak_open_positions": int(book["open"].max()) if len(book["open"]) else 0,
        "return_on_peak_capital_pct": round(total / peak_cap * 100, 1) if peak_cap > 0 else None,
        "avg_r_before_split": round(float(early[variant + "_r"].mean()), 3) if len(early) else None,
        "avg_r_after_split": round(float(late[variant + "_r"].mean()), 3) if len(late) else None,
        "trades_before_split": int(len(early)),
        "trades_after_split": int(len(late)),
        "pnl_by_entry_year": {str(k): float(v) for k, v in by_year.items()},
    }
    st = TB.stats(pd.DataFrame({"r": closed[variant + "_r"], "entry_date": closed["entry_date"],
                                "outcome": closed[variant + "_outcome"], "rr_planned": closed["rr_planned"],
                                "bars_held": closed[variant + "_bars"]}))
    out["ci_low"], out["ci_high"] = st.get("ci_low"), st.get("ci_high")
    return out


def nifty_return(nifty: pd.DataFrame, calendar: List[str]) -> Dict[str, Any]:
    c = nifty["Close"].copy()
    c.index = pd.DatetimeIndex(c.index).strftime("%Y-%m-%d")
    c = c.reindex(calendar).ffill().dropna()
    years = max((pd.Timestamp(c.index[-1]) - pd.Timestamp(c.index[0])).days / 365.25, 1e-9)
    total = float(c.iloc[-1] / c.iloc[0] - 1)
    eq = c.to_numpy() / c.iloc[0]
    peak = np.maximum.accumulate(eq)
    return {"total_return_pct": round(total * 100, 1),
            "cagr_pct": round(((1 + total) ** (1 / years) - 1) * 100, 1),
            "max_drawdown_pct": round(float(((eq - peak) / peak).min() * 100), 1)}


# ══════════════════════════════════════════════════════════════
#  Per pattern and exit
# ══════════════════════════════════════════════════════════════

def pattern_table(cands: pd.DataFrame, cfg: TB.BacktestConfig) -> List[Dict[str, Any]]:
    rows = []
    base = cands[cands["pattern"] == TB.BASELINE]

    for v in EXITS:
        def frame(df: pd.DataFrame) -> pd.DataFrame:
            f = df[df[v + "_outcome"] != "OPEN"]
            return pd.DataFrame({"r": f[v + "_r"], "entry_date": f["entry_date"], "outcome": f[v + "_outcome"],
                                 "rr_planned": f["rr_planned"], "bars_held": f[v + "_bars"]})
        bstats = TB.stats(frame(base))
        rows.append({"exit": v, "pattern": TB.BASELINE, "strategy": BREAKOUT,
                     **{k: bstats.get(k) for k in ("n", "win_rate", "avg_r", "ci_low", "ci_high", "avg_bars_held")},
                     "verdict": "CONTROL"})
        for pat in PATTERNS:
            for strat in TB.STRATEGIES:
                sub = cands[(cands["pattern"] == pat) & (cands["strategy"] == strat)]
                st = TB.stats(frame(sub)) if len(sub) else {"n": 0}
                if not st.get("n"):
                    continue
                rows.append({"exit": v, "pattern": pat, "strategy": strat,
                             **{k: st.get(k) for k in ("n", "win_rate", "avg_r", "ci_low", "ci_high", "avg_bars_held")},
                             "vs_baseline": round(st["avg_r"] - (bstats.get("avg_r") or 0.0), 3),
                             "verdict": TB.verdict(st, bstats.get("avg_r"), cfg.min_trades)})
    return rows


# ══════════════════════════════════════════════════════════════
#  Probability: P(trade ends with at least 2R), per exit
# ══════════════════════════════════════════════════════════════

def score_probability(cands: pd.DataFrame, variant: str, scfg: SwingConfig) -> Tuple[pd.DataFrame, List[Dict[str, Any]]]:
    """Walk-forward P(R >= 2) for one exit; returns (prob_target, prob_method) columns and the calibration."""
    view = cands.assign(outcome=np.where(cands[variant + "_r"] >= 2, "TARGET", "MISS"),
                        exit_date=cands[variant + "_exit_date"], r=cands[variant + "_r"])
    closed = view[cands[variant + "_outcome"] != "OPEN"]
    scored = SP.walk_forward(closed, horizon_days=int(scfg.max_hold * 1.5))
    scored.index = closed.index
    out = pd.DataFrame(index=cands.index, columns=["prob_target", "prob_method"])
    out.loc[closed.index, "prob_target"] = scored["prob_target"]
    out.loc[closed.index, "prob_method"] = scored["prob_method"]
    still = cands[variant + "_outcome"] == "OPEN"
    if still.any() and len(closed) >= SP.MIN_TRAIN:
        model = SP.fit(SP.feature_matrix(closed), (closed["outcome"] == "TARGET").to_numpy(dtype=float))
        out.loc[still, "prob_target"] = SP.predict(model, SP.feature_matrix(cands[still])).round(4)
        out.loc[still, "prob_method"] = "model"
    out["prob_target"] = out["prob_target"].astype(float).fillna(float((closed["outcome"] == "TARGET").mean()))
    out["prob_method"] = out["prob_method"].fillna("prior")
    cal_frame = scored.assign(outcome=closed["outcome"].to_numpy())
    return out, SP.calibration(cal_frame)


# ══════════════════════════════════════════════════════════════
#  Log, lessons, report
# ══════════════════════════════════════════════════════════════

def write_swing_log(cands: pd.DataFrame, probs: Dict[str, pd.DataFrame], meta: Dict[str, Any]) -> Path:
    TB.LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = TB.LOG_DIR / "triangle_swing_{}.log".format(meta["run_date"])
    tri = cands[cands["pattern"] != TB.BASELINE].sort_values(["entry_date", "symbol"])
    with open(str(path), "w", encoding="utf-8") as fh:
        fh.write("# Triangle swing backtest, trailing stops, no caps | run {} | NSE daily {}y | every LONG signal, "
                 "Rs {:,.0f} risk each | {} trades per exit\n".format(
                     meta["run_date"], meta["years"], DEFAULT_SWING.risk_per_trade, len(tri)))
        fh.write("# P(>=2R) = walk-forward probability that the trade ends with at least 2R under that exit, "
                 "known on the signal day. best = best close reached, in R.\n")
        fh.write("# exit | entry_date | symbol | pattern | entry_rule | qty | entry | first stop | "
                 "P(>=2R) [method] | exit_date | exit | outcome | P&L Rs | R | best R | days\n")
        for v in EXITS:
            p = probs[v]
            fh.write("\n## {} ({})\n".format(v, EXIT_WORDS[v]))
            for i, r in tri.iterrows():
                fh.write("{v} | {ed} | {sym:<12} | {pat:<14} | {st:<13} | qty {q:>6} | entry {e:.2f} | stop {s:.2f} | "
                         "P(>=2R) {pp:5.1f}% [{m}] | exit {xd} @ {x:.2f} | {o:<10} | P&L {pnl:+,.0f} | "
                         "R {rr:+.2f} | best {br:+.2f} | {d} days\n".format(
                             v=v, ed=r["entry_date"], sym=r["symbol"], pat=r["pattern"], st=r["strategy"],
                             q=r["qty"], e=r["entry"], s=r["stop"], pp=p.at[i, "prob_target"] * 100,
                             m=p.at[i, "prob_method"], xd=r[v + "_exit_date"], x=r[v + "_exit"],
                             o=r[v + "_outcome"], pnl=r[v + "_pnl"], rr=r[v + "_r"], br=r[v + "_best_r"],
                             d=r[v + "_bars"]))
    return path


def lessons_rules(result: Dict[str, Any]) -> List[Dict[str, str]]:
    meta = result["meta"]
    scope = "NSE daily {}y swing, every LONG signal, close>EMA20, fixed Rs risk, no caps".format(meta["years"])
    rules = []
    pick = result["best_trail"]
    if pick is None:
        return []
    tri = result["books"]["TRIANGLES|" + pick]
    base = result["books"]["BASELINE|" + pick]
    lesson = ("[{}] Swing with trailing stops: best trail on data before {} was '{}'. After {} (not used to pick it) "
              "triangles averaged {:+.2f}R vs plain 20-day-high breakouts {:+.2f}R; whole period {:+.2f}R over {} "
              "trades, {}% of trades >= 2R, peak capital needed Rs {:,.0f}. Source: {}.").format(
        meta["run_date"], meta["split_date"], EXIT_WORDS[pick], meta["split_date"],
        tri["avg_r_after_split"] or 0.0, base["avg_r_after_split"] or 0.0, tri["avg_r"], tri["trades"],
        tri["pct_2r_or_more"], tri["peak_capital_needed"], scope)
    rules.append({"stock": "NSE-ALL", "interval": "1d", "setup_type": "TRIANGLE_SWING_TRAIL",
                  "rr": "{:+.2f}R avg".format(tri["avg_r"]), "lesson": lesson})
    edges: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for row in result["pattern_table"]:
        if row.get("verdict") == "EDGE" and row["exit"] in TRAILS:
            edges.setdefault((row["pattern"], row["strategy"]), []).append(row)
    tested = sum(1 for r in result["pattern_table"] if r["pattern"] != TB.BASELINE and r["exit"] in TRAILS)
    for (pat, strat), rows in edges.items():
        best = max(rows, key=lambda r: r["ci_low"])
        lesson = ("[{}] Possible swing edge, not confirmed: {} {} passed with {} of {} trailing exits; best {}: "
                  "{} trades, win {}%, avg {:+.2f}R (95% CI {:+.2f} to {:+.2f}) vs baseline {:+.2f}R. One of {} rows "
                  "tested, so it may be chance; re-test before trading. Source: {}.").format(
            meta["run_date"], PLAIN_NAMES[pat], strat.lower().replace("_", "-"), len(rows), len(TRAILS),
            EXIT_WORDS[best["exit"]], best["n"], best["win_rate"], best["avg_r"], best["ci_low"], best["ci_high"],
            best["vs_baseline"], tested, scope)
        rules.append({"stock": "NSE-ALL", "interval": "1d", "setup_type": "TRIANGLE_SWING_{}_{}".format(pat, strat),
                      "rr": "{:+.2f}R avg".format(best["avg_r"]), "lesson": lesson})
    return rules


_COLORS = {"TRAIL_2ATR": "#ff7b72", "TRAIL_3ATR": "#3fb950", "TRAIL_4ATR": "#58a6ff",
           "TRAIL_SWING_LOW": "#d2a8ff", "FIXED_TARGET": "#8b949e"}


def _curve_svg(series: List[Tuple[str, List[Tuple[str, float]], str, bool]], w: int = 1100, h: int = 340) -> str:
    """Cumulative rupee P&L curves with a dashed zero line."""
    allv = [v for _, c, _, _ in series for _, v in c] + [0.0]
    lo, hi = min(allv), max(allv)
    span = (hi - lo) or 1.0
    dates = sorted({d for _, c, _, _ in series for d, _ in c})
    pos = {d: i for i, d in enumerate(dates)}
    n = max(len(dates) - 1, 1)
    pad = 78

    def xy(d: str, v: float) -> Tuple[float, float]:
        return pad + pos[d] * (w - pad - 10) / n, 10 + (hi - v) / span * (h - 40)

    parts = ['<svg width="100%" viewBox="0 0 {} {}" style="background:#0d1117">'.format(w, h)]
    for frac in (0, .25, .5, .75, 1):
        v = lo + span * frac
        _, y = xy(dates[0], v)
        parts.append('<line x1="{p}" x2="{w}" y1="{y:.1f}" y2="{y:.1f}" stroke="#21262d"/>'
                     '<text x="4" y="{ty:.1f}" fill="#8b949e" font-size="11">₹{v:,.0f}</text>'.format(
                         p=pad, w=w - 10, y=y, ty=y + 4, v=v))
    _, y0 = xy(dates[0], 0.0)
    parts.append('<line x1="{}" x2="{}" y1="{:.1f}" y2="{:.1f}" stroke="#8b949e" stroke-dasharray="5 4"/>'.format(
        pad, w - 10, y0, y0))
    for d in dates[::max(1, len(dates) // 6)]:
        x, _ = xy(d, 0.0)
        parts.append('<text x="{:.1f}" y="{}" fill="#8b949e" font-size="11">{}</text>'.format(x, h - 8, d[:7]))
    for label, c, color, dashed in series:
        step = max(1, len(c) // 600)
        pts = " ".join("{:.1f},{:.1f}".format(*xy(d, v)) for d, v in c[::step] + [c[-1]])
        parts.append('<polyline fill="none" stroke="{}" stroke-width="{}" {} points="{}"><title>{}</title></polyline>'.format(
            color, 1.2 if dashed else 2, 'stroke-dasharray="4 3"' if dashed else "", pts, label))
        x, y = xy(*c[-1])
        parts.append('<text x="{:.1f}" y="{:.1f}" fill="{}" font-size="11" text-anchor="end">₹{:,.0f}</text>'.format(
            x - 4, y - 4, color, c[-1][1]))
    parts.append("</svg>")
    return "".join(parts)


def build_html(result: Dict[str, Any]) -> str:
    meta, books, nifty = result["meta"], result["books"], result["nifty"]
    esc, fr = TB._esc, TB._fmt_r
    pick = result["best_trail"]
    rows = []
    for v in EXITS:
        for ss in SIGNAL_SETS:
            p = books["{}|{}".format(ss, v)]
            star = " ★" if (v == pick and ss == "TRIANGLES") else ""
            rows.append(
                "<tr{cls}><td>{ss}</td><td>{ex}{star}</td><td>{n:,}</td><td>{win}%</td><td><b>{ar}</b><br>"
                "<span class='dim'>{lo} to {hi}</span></td><td>{p2}%</td><td>{p5}%</td><td>{kept}%</td>"
                "<td>{b1}</td><td>{b2}</td><td><b style='color:{c}'>₹{tot:,.0f}</b></td><td>₹{dd:,.0f}</td>"
                "<td>₹{cap:,.0f}</td><td>{op}</td><td>{days}</td></tr>".format(
                    cls=" class='base'" if ss == "BASELINE" else "",
                    ss="Triangle patterns" if ss == "TRIANGLES" else "Baseline: 20-day-high breakout",
                    ex=esc(EXIT_WORDS[v]), star=star, n=p["trades"], win=p["win_rate"], ar=fr(p["avg_r"]),
                    lo=fr(p.get("ci_low")), hi=fr(p.get("ci_high")), p2=p["pct_2r_or_more"], p5=p["pct_5r_or_more"],
                    kept=p["kept_of_best_pct"], b1=fr(p["avg_r_before_split"]), b2=fr(p["avg_r_after_split"]),
                    c="#3fb950" if p["total_pnl"] > 0 else "#f85149", tot=p["total_pnl"],
                    dd=p["max_drawdown_rupees"], cap=p["peak_capital_needed"], op=p["peak_open_positions"],
                    days=p["avg_days"]))
    years = sorted({y for p in books.values() for y in p["pnl_by_entry_year"]})
    yr_rows = "".join("<tr{}><td>{} · {}</td>{}</tr>".format(
        " class='base'" if ss == "BASELINE" else "", "Triangles" if ss == "TRIANGLES" else "Baseline",
        esc(EXIT_WORDS[v]), "".join("<td>₹{:,.0f}</td>".format(books["{}|{}".format(ss, v)]["pnl_by_entry_year"].get(y, 0))
                                    for y in years))
        for v in EXITS for ss in SIGNAL_SETS)

    series = [(EXIT_WORDS[v], books["TRIANGLES|" + v]["curve"], _COLORS[v], v == "FIXED_TARGET") for v in EXITS]
    series.append(("Baseline · " + EXIT_WORDS[pick], books["BASELINE|" + pick]["curve"], "#e3b341", True))
    svg = _curve_svg(series)
    legend = " ".join("<span style='color:{}'>■ {}</span>".format(c, esc(l)) for l, _, c, _ in series)

    pt = "".join(
        "<tr{cls}><td>{ex}</td><td>{pat}</td><td>{st}</td><td>{n}</td><td>{win}%</td><td><b>{ar}</b></td>"
        "<td>{lo} to {hi}</td><td>{vs}</td><td>{days}</td><td><span class='badge' style='background:{bc}'>{v}</span></td></tr>".format(
            cls=" class='base'" if r["pattern"] == TB.BASELINE else "", ex=esc(r["exit"].replace("_", " ").title()),
            pat="Baseline: 20-day high" if r["pattern"] == TB.BASELINE else esc(PLAIN_NAMES[r["pattern"]]),
            st=esc(r["strategy"].replace("_", " ").title()), n=r["n"], win=r["win_rate"], ar=fr(r["avg_r"]),
            lo=fr(r.get("ci_low")), hi=fr(r.get("ci_high")), vs=fr(r.get("vs_baseline")),
            days=r.get("avg_bars_held", "—"), bc=TB._BADGE.get(r["verdict"], "#30363d"), v=r["verdict"])
        for r in result["pattern_table"])

    cal_blocks = ""
    for v in EXITS:
        cal = result["probability"].get(v, [])
        cal_blocks += "<h4>{}</h4><table class='small'><tr><th>P(&ge;2R) band</th><th>Trades</th><th>Predicted</th>" \
                      "<th>Actual</th><th>Avg R</th></tr>{}</table>".format(
                          esc(EXIT_WORDS[v]), "".join("<tr><td>{}</td><td>{}</td><td>{}%</td><td>{}%</td><td>{}</td></tr>".format(
                              c["band"], c["n"], c["predicted"], c["actual"], fr(c["avg_r"])) for c in cal))

    return """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Triangle Swing Backtest (trailing stops) — NSE</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{{background:#0d1117;color:#e6edf3;font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;margin:0;padding:24px 32px;max-width:1280px}}
h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:17px;margin:32px 0 8px;border-bottom:1px solid #30363d;padding-bottom:6px}}
h4{{margin:14px 0 4px;font-size:13px;color:#8b949e}} .dim{{color:#8b949e;font-size:12px}}
.cards{{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}} .card{{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:10px 16px;min-width:130px}}
.card b{{display:block;font-size:20px}}
table{{border-collapse:collapse;width:100%;margin:8px 0}} th,td{{padding:5px 7px;border-bottom:1px solid #21262d;text-align:left;font-size:13px}}
th{{color:#8b949e;font-weight:600;font-size:12px}} tr.base td{{color:#8b949e;background:#0b0f14}}
table.small td,table.small th{{padding:3px 6px;font-size:12px}}
.badge{{color:#fff;border-radius:10px;padding:2px 8px;font-size:11px;font-weight:600;white-space:nowrap}}
ul{{margin:4px 0;padding-left:20px}} li{{margin:3px 0}} .warn{{border-left:3px solid #d29922;padding-left:12px}}
.pick{{background:#161b22;border:1px solid #30363d;border-left:3px solid #3fb950;border-radius:8px;padding:10px 16px;margin:12px 0}}
</style></head><body>
<h1>Triangle Patterns — Swing Backtest with Trailing Stops</h1>
<div class="dim">NSE daily · {first} to {last} · run {run} · every LONG signal taken, no position or capital caps</div>
<div class="cards">
<div class="card"><span class="dim">Risk per trade</span><b>₹{risk:,.0f}</b></div>
<div class="card"><span class="dim">Triangle signals</span><b>{ntri:,}</b></div>
<div class="card"><span class="dim">Baseline signals</span><b>{nbase:,}</b></div>
<div class="card"><span class="dim">Max hold</span><b>{hold} days</b></div>
<div class="card"><span class="dim">NIFTY same period</span><b>{ntot:+.1f}%</b><span class="dim">CAGR {ncagr:+.1f}%, max DD {ndd:.1f}%</span></div>
</div>

<div class="pick"><b>Out-of-sample check.</b> The trail with the best average R on trades entered before {split} was
<b>{pickw}</b>. On trades entered from {split} onward, which played no part in that choice, triangles made
<b>{oos_t}</b> per trade and plain 20-day-high breakouts made <b>{oos_b}</b> with the same trail.</div>

<h2>Every exit, every signal</h2>
<p class="dim">R = profit or loss divided by the ₹ risked, after {cost}% round-trip costs. "Kept" = share of the best close reached that the exit actually banked.
"Before / after" = average R on trades entered before and after {split}. ★ = trail picked on the earlier data.</p>
<table><tr><th>Signals</th><th>Exit</th><th>Trades</th><th>Win</th><th>Avg R<br>(95% range)</th><th>&ge;2R</th><th>&ge;5R</th>
<th>Kept</th><th>Avg R before</th><th>Avg R after</th><th>Total P&amp;L</th><th>Worst drawdown</th><th>Peak capital needed</th>
<th>Peak open</th><th>Avg days</th></tr>{rows}</table>

<h2>Cumulative P&amp;L, triangle signals (₹, open trades marked to market)</h2>
<div class="dim">{legend}</div>
{svg}

<h2>P&amp;L by entry year (₹)</h2>
<table class="small"><tr><th></th>{yh}</tr>{yr}</table>

<h2>Every pattern, every exit</h2>
<p class="dim">EDGE needs at least {mint} closed trades and the whole 95% range above zero and above the baseline with the same exit.
{tested} pattern/exit rows were tested, so expect a few to pass by chance.</p>
<table class="small"><tr><th>Exit</th><th>Pattern</th><th>Entry</th><th>Trades</th><th>Win</th><th>Avg R</th><th>95% range</th>
<th>vs baseline</th><th>Avg days</th><th>Verdict</th></tr>{pt}</table>

<h2>Probability of each trade: P(ends with at least 2R)</h2>
<p class="dim">Walk-forward: refit monthly on signals whose whole holding window had ended before that month (no lookahead, and slow winners
are not left out). Every trade and its P(&ge;2R) is in <code>{log}</code>.</p>
{cal}

<h2>How the test works</h2>
<ul>
<li><b>Signals:</b> LONG only (NSE cash cannot be shorted overnight). A close above a pattern's upper line (breakout) or a wick below its lower line that closes back inside (sweep and reclaim). The signal bar must close above its 20-day EMA and the stock must be liquid (60-day median turnover at least ₹1 crore, price at least ₹20). Entry at the next day's open.</li>
<li><b>No caps:</b> every signal is taken, sized so the first stop risks ₹{risk:,.0f}. There is no limit on open positions, no per-stock cap and no cash limit; the "peak capital needed" column shows what that would really have taken.</li>
<li><b>First stop:</b> the last swing low inside the pattern (breakout) or just under the sweep wick, at least 0.5 ATR away.</li>
<li><b>Trailing exits:</b> the stop moves up at each close and never down: 2, 3 or 4 ATR below the highest close since entry, or just under the latest confirmed swing low. No profit target. Every trade also closes after {hold} trading days.</li>
<li><b>Baseline:</b> the same rules on breakouts above the last 20 days' high when no pattern is present.</li>
</ul>
<h2>Caveats</h2>
<div class="warn"><ul>
<li><b>Survivorship:</b> today's NSE list; stocks delisted in the period are missing, which flatters long trades.</li>
<li><b>Bull market:</b> NIFTY rose over most of the period. Any long-only trend-following rule looks better in it; that is why the baseline matters more than the ₹ total.</li>
<li><b>Capital:</b> with no caps the book sometimes holds many positions at once. Real money would have to skip some of them.</li>
<li><b>Daily bars:</b> the stop is assumed hit before any higher price on the same day.</li>
</ul></div>
<p class="dim" style="margin-top:32px">This is an educational analysis, not financial advice. Trade at your own risk.</p>
</body></html>""".format(
        first=meta["first_date"], last=meta["last_date"], run=meta["run_date"], risk=DEFAULT_SWING.risk_per_trade,
        ntri=meta["triangle_signals"], nbase=meta["baseline_signals"], hold=DEFAULT_SWING.max_hold,
        ntot=nifty["total_return_pct"], ncagr=nifty["cagr_pct"], ndd=nifty["max_drawdown_pct"],
        split=meta["split_date"], pickw=esc(EXIT_WORDS[pick] if pick else "No trail selected (no pre-split closed trades)"),
        oos_t=(fr(books["TRIANGLES|" + pick]["avg_r_after_split"]) + "R" if pick else "unavailable"),
        oos_b=(fr(books["BASELINE|" + pick]["avg_r_after_split"]) + "R" if pick else "unavailable"),
        cost=DEFAULT_SWING.cost_pct * 100, rows="".join(rows), legend=legend, svg=svg,
        yh="".join("<th>{}</th>".format(y) for y in years), yr=yr_rows, mint=TB.DEFAULT_CONFIG.min_trades,
        tested=sum(1 for r in result["pattern_table"] if r["pattern"] != TB.BASELINE), pt=pt,
        log=esc(meta.get("trade_log", "")), cal=cal_blocks)


# ══════════════════════════════════════════════════════════════
#  Run
# ══════════════════════════════════════════════════════════════

def run_swing_backtest(universe: str = "ALL", years: int = 5, workers: int = 1, refresh: bool = False,
                       save_lessons: bool = True, save_report: bool = True,
                       scfg: Optional[SwingConfig] = None, params: Params = DEFAULT_PARAMS) -> Dict[str, Any]:
    scfg = scfg or SwingConfig(years=years)
    cfg = TB.BacktestConfig(years=scfg.years)
    t0 = time.time()
    symbols = TB.resolve_universe(universe)
    if "NIFTY" not in symbols:
        symbols = ["NIFTY"] + symbols
    data = TB.load_daily(symbols, scfg.years, refresh=refresh)
    t_data = time.time() - t0

    jobs = [(s, data[s], params, cfg, scfg) for s in symbols if s in data]
    rows: List[Dict[str, Any]] = []
    if workers > 1 and len(jobs) > 20:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for res in pool.map(swing_candidates, jobs, chunksize=8):
                rows.extend(res)
    else:
        for job in jobs:
            rows.extend(swing_candidates(job))
    cands = pd.DataFrame(rows)
    if cands.empty:
        return {"error": "No signals found."}
    cands["market_align"] = TB.market_align(cands, data.get("NIFTY"))

    nifty = data["NIFTY"]
    calendar = [d for d in pd.DatetimeIndex(nifty.index).strftime("%Y-%m-%d") if d >= cands["entry_date"].min()]
    closes = {}
    for s in cands["symbol"].unique():
        c = data[s]["Close"].copy()
        c.index = pd.DatetimeIndex(c.index).strftime("%Y-%m-%d")
        closes[s] = c.reindex(calendar).ffill()

    books: Dict[str, Dict[str, Any]] = {}
    for ss in SIGNAL_SETS:
        sub = cands[cands["pattern"] == TB.BASELINE] if ss == "BASELINE" else cands[cands["pattern"] != TB.BASELINE]
        for v in EXITS:
            book = run_book(sub, v, closes, calendar, scfg)
            st = book_stats(sub, v, book, scfg)
            st["curve"] = book["curve"]
            books["{}|{}".format(ss, v)] = st

    # Pick the trail on the early data only; the late data judges it.
    early_scores = {v: books["TRIANGLES|" + v]["avg_r_before_split"] for v in TRAILS}
    ranked = {v: score for v, score in early_scores.items() if score is not None}
    best_trail = max(ranked, key=ranked.get) if ranked else None

    tri = cands[cands["pattern"] != TB.BASELINE]
    probs, calibration = {}, {}
    for v in EXITS:
        probs[v], calibration[v] = score_probability(tri, v, scfg)

    meta = {
        "run_date": datetime.now().strftime("%Y-%m-%d"),
        "universe": universe, "years": scfg.years, "split_date": scfg.split_date,
        "symbols_with_data": len(data),
        "triangle_signals": int(len(tri)),
        "baseline_signals": int((cands["pattern"] == TB.BASELINE).sum()),
        "first_date": calendar[0], "last_date": calendar[-1],
        "seconds_data": round(t_data, 1),
        "config": asdict(scfg),
    }
    result: Dict[str, Any] = {
        "meta": meta, "books": books, "best_trail": best_trail,
        "nifty": nifty_return(nifty, calendar),
        "pattern_table": pattern_table(cands, cfg),
        "probability": calibration,
    }
    meta["trade_log"] = str(write_swing_log(cands, probs, meta))
    out_csv = cands.copy()
    for v in EXITS:
        out_csv[v + "_p_2r"] = probs[v]["prob_target"].reindex(out_csv.index)
    out_csv.to_csv(str(TB.DATA_DIR / "cache" / "triangle_swing_signals.csv"), index=False)
    meta["seconds_total"] = round(time.time() - t0, 1)

    slim = json.loads(json.dumps(result))
    for p in slim["books"].values():
        p["curve"] = p["curve"][::5]
    RESULTS_FILE.write_text(json.dumps(slim, indent=1), encoding="utf-8")

    if save_report:
        from tools.persistence import manage_html_report
        rep = manage_html_report("TRIANGLE-SWING-TRAIL", build_html(result))
        result["report"] = rep.get("saved_path")
    if save_lessons:
        from tools.persistence import sync_trading_knowledge
        sync = sync_trading_knowledge(lessons_rules(result))
        result["lessons"] = {k: sync.get(k) for k in ("rules_added", "rules_skipped")}
    return result


def compact(result: Dict[str, Any]) -> Dict[str, Any]:
    """Without curves: small enough for an MCP reply."""
    if "error" in result:
        return result
    books = {k: {kk: vv for kk, vv in v.items() if kk != "curve"} for k, v in result["books"].items()}
    out = {"meta": result["meta"], "best_trail": result["best_trail"], "books": books, "nifty": result["nifty"],
           "pattern_table": result["pattern_table"], "probability": result.get("probability")}
    for k in ("report", "lessons"):
        if k in result:
            out[k] = result[k]
    return out


def main(argv: Optional[Iterable[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Swing backtest of triangle-family patterns with trailing stops (NSE daily).")
    ap.add_argument("--universe", default="ALL")
    ap.add_argument("--years", type=int, default=5)
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--no-lessons", action="store_true")
    ap.add_argument("--no-report", action="store_true")
    a = ap.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)

    res = run_swing_backtest(a.universe, a.years, workers=a.workers, refresh=a.refresh,
                             save_lessons=not a.no_lessons, save_report=not a.no_report)
    if "error" in res:
        print(res["error"])
        return 1
    m, n = res["meta"], res["nifty"]
    print("Period {} to {} | triangle signals {} | baseline signals {} | {}s".format(
        m["first_date"], m["last_date"], m["triangle_signals"], m["baseline_signals"], m["seconds_total"]))
    print("NIFTY: total {:+.1f}% CAGR {:+.1f}% maxDD {:.1f}%".format(n["total_return_pct"], n["cagr_pct"], n["max_drawdown_pct"]))
    print("Best trail on data before {}: {}".format(m["split_date"], res["best_trail"]))
    for key, p in res["books"].items():
        print("{:26s} n={:5d} win={:5.1f}% avgR={:+.3f} [{},{}] med={:+.2f} >=2R {:4.1f}% >=5R {:4.1f}% kept {:5.1f}% "
              "before {} after {} | P&L Rs {:>11,.0f} DD Rs {:>10,.0f} peak cap Rs {:>11,.0f} peak open {} days {}".format(
                  key, p["trades"], p["win_rate"], p["avg_r"], p["ci_low"], p["ci_high"], p["median_r"],
                  p["pct_2r_or_more"], p["pct_5r_or_more"], p["kept_of_best_pct"], p["avg_r_before_split"],
                  p["avg_r_after_split"], p["total_pnl"], p["max_drawdown_rupees"], p["peak_capital_needed"],
                  p["peak_open_positions"], p["avg_days"]))
    for r in res["pattern_table"]:
        if r["verdict"] in ("EDGE", "UNPROVEN", "CONTROL"):
            print("  {:16s} {:14s} {:13s} n={:5d} win={:5.1f}% avgR={:+.3f} [{},{}] vsBase={} {}".format(
                r["exit"], r["pattern"], r["strategy"], r["n"], r["win_rate"], r["avg_r"], r["ci_low"],
                r["ci_high"], r.get("vs_baseline"), r["verdict"]))
    for v, cal in res["probability"].items():
        print("  P(>=2R) calibration", v, [(c["band"], c["n"], c["predicted"], c["actual"]) for c in cal])
    print("Trade log:", m.get("trade_log"))
    print("Report:", res.get("report"))
    print("Lessons:", res.get("lessons"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
