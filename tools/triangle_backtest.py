"""
tools/triangle_backtest.py -- backtest the seven triangle-family patterns on NSE daily data,
and the live ``scan_for_triangle``.

How a backtest runs
-------------------
For every stock, bar by bar:

1. Read the pattern visible at the close of bar t-1 (tools.patterns.detect_at;
   no future swings are used).
2. If bar t breaks or sweeps it, enter at the open of bar t+1 and walk the trade
   forward until the stop, the target, or ``max_hold`` bars (exit at that close).
3. If no pattern was visible at t-1, the same two rules run on a plain 20-bar
   range instead. That is the BASELINE: it tells us whether the triangle shape
   adds anything over "price broke out of a range".

A trade is only taken if the stock was liquid at the time: 60-bar median
turnover of at least ``min_turnover`` rupees and a close of at least
``min_price``. Both use bars up to t only. Results are in R (profit or loss
divided by the risk taken), after a round-trip cost of ``cost_pct``.

Command line (full NSE run; caches data under data/cache/daily):

    python -m tools.triangle_backtest --universe ALL --years 5
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import re
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

import numpy as np
import pandas as pd

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from tools import setup_probability as SP  # noqa: E402
from tools.patterns import (  # noqa: E402
    BREAKOUT,
    DEFAULT_PARAMS,
    PATTERNS,
    PLAIN_NAMES,
    SWEEP_RECLAIM,
    Bars,
    Event,
    Params,
    Pattern,
    describe,
    detect_at,
    event_at,
    make_bars,
    r_multiple,
    simulate,
    trade_plan,
)

logger = logging.getLogger(__name__)

DATA_DIR = _ROOT / "data"
UNIVERSE_FILE = DATA_DIR / "universe" / "nse_equity.csv"
CACHE_DIR = DATA_DIR / "cache" / "daily"
TRADES_FILE = DATA_DIR / "cache" / "triangle_trades.csv"
RESULTS_FILE = DATA_DIR / "triangle_backtest_results.json"
LOG_DIR = DATA_DIR / "logs"
SIGNALS_LOG = LOG_DIR / "triangle_signals.log"

INDEX_SYMBOLS = {"NIFTY": "^NSEI", "BANKNIFTY": "^NSEBANK"}
BASELINE = "BASELINE_RANGE"
STRATEGIES = (BREAKOUT, SWEEP_RECLAIM)


@dataclass(frozen=True)
class BacktestConfig:
    years: int = 5
    max_hold: int = 40            # bars; then exit at that bar's close
    cost_pct: float = 0.003       # 0.3% round trip: STT, exchange charges, slippage
    min_turnover: float = 1e7     # rupees: 60-bar median of close x volume (1 crore)
    min_price: float = 20.0
    baseline_len: int = 20        # bars in the plain range used as the control
    min_trades: int = 30          # below this a result is "not enough data"
    warmup: int = 60


DEFAULT_CONFIG = BacktestConfig()


# ══════════════════════════════════════════════════════════════
#  Universe and data
# ══════════════════════════════════════════════════════════════

def nse_symbols() -> List[str]:
    """Every EQ and BE series stock in data/universe/nse_equity.csv (from NSE's EQUITY_L.csv)."""
    if not UNIVERSE_FILE.exists():
        return []
    with open(str(UNIVERSE_FILE), newline="", encoding="utf-8") as fh:
        return [row["symbol"].strip() for row in csv.DictReader(fh) if row.get("symbol")]


def resolve_universe(spec: str) -> List[str]:
    """'ALL' = NIFTY + every NSE stock; 'NIFTY50' = NIFTY + the 25-stock scan list; else a comma list."""
    s = (spec or "ALL").strip()
    if s.upper() == "ALL":
        return ["NIFTY", "BANKNIFTY"] + nse_symbols()
    if s.upper() == "NIFTY50":
        from tools.paper_trading import NIFTY50_SCAN_UNIVERSE
        return ["NIFTY"] + [t.replace(".NS", "") for t in NIFTY50_SCAN_UNIVERSE]
    return [t.strip().upper() for t in s.split(",") if t.strip()]


def _yahoo(symbol: str) -> str:
    """Symbol as intraday_trader.data.fetch_daily wants it: index -> ^NSEI, stock stays bare."""
    return INDEX_SYMBOLS.get(symbol.upper(), symbol)


def _cache_path(symbol: str, years: int) -> Path:
    return CACHE_DIR / "{}_{}y.pkl".format(re.sub(r"[^\w\-]", "_", symbol), years)


def load_daily(symbols: List[str], years: int, max_age_days: float = 3.0,
               refresh: bool = False) -> Dict[str, pd.DataFrame]:
    """Daily OHLCV per symbol, from the cache when it is fresh enough, else from Yahoo."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    out: Dict[str, pd.DataFrame] = {}
    need: List[str] = []
    now = time.time()
    for s in symbols:
        f = _cache_path(s, years)
        if not refresh and f.exists() and (now - f.stat().st_mtime) < max_age_days * 86400:
            try:
                out[s] = pd.read_pickle(f)
                continue
            except Exception:
                pass
        need.append(s)

    if need:
        from intraday_trader import data as itd
        logger.info("Downloading %d symbols from Yahoo (%dy daily)", len(need), years)
        by_yahoo = {_yahoo(s): s for s in need}
        got = itd.fetch_daily(list(by_yahoo), period="{}y".format(years))
        for ysym, df in got.items():
            s = by_yahoo.get(ysym, ysym)
            if df is None or df.empty:
                continue
            df.to_pickle(_cache_path(s, years))
            out[s] = df
    return out


# ══════════════════════════════════════════════════════════════
#  Per-symbol backtest
# ══════════════════════════════════════════════════════════════

def _range_pattern(b: Bars, t: int, n: int, params: Params) -> Optional[Pattern]:
    """The baseline: the plain range of bars t-n..t-1 drawn as two flat lines."""
    lo_i, hi_i = t - n, t - 1
    if lo_i < 0:
        return None
    top = float(b.h[lo_i:hi_i + 1].max())
    bot = float(b.l[lo_i:hi_i + 1].min())
    atr = float(b.atr[hi_i])
    if top <= bot or atr <= 0:
        return None
    last_ok = hi_i - params.pivot_half
    ph = b.ph_idx[b.ph_idx <= last_ok]
    pl = b.pl_idx[b.pl_idx <= last_ok]
    if len(ph) == 0 or len(pl) == 0:
        return None
    return Pattern(
        kind=BASELINE, start=lo_i, end=hi_i,
        up_slope=0.0, up_icpt=top, lo_slope=0.0, lo_icpt=bot,
        up_pivots=[int(ph[-1])], lo_pivots=[int(pl[-1])],
        atr=atr, width_start=top - bot, width_now=top - bot, apex=None,
        volume_contracting=None,
    )


def sma(values: np.ndarray, n: int = 50) -> np.ndarray:
    return pd.Series(values).rolling(n, min_periods=n).mean().to_numpy()


def setup_fields(b: Bars, ev: Event, plan: Dict[str, Any], sma50: np.ndarray, t: Optional[int] = None) -> Dict[str, Any]:
    """Everything known about a setup on its signal bar: the inputs of the probability model.

    ``t`` is the bar the facts are read at; it defaults to the event bar.
    """
    pat = ev.pattern
    t = ev.bar if t is None else t
    want = pat.expected_dir
    sign = 1 if ev.direction == "LONG" else -1
    got = -sign if ev.kind == SWEEP_RECLAIM else sign   # a sweep trades against the poke
    prog = pat.progress
    atr = float(b.atr[t]) if b.atr[t] > 0 else pat.atr
    trend = 0
    if np.isfinite(sma50[t]):
        trend = sign if b.c[t] > sma50[t] else -sign
    mom = float((b.c[t] - b.c[t - 20]) / atr * sign) if t >= 20 and atr > 0 else 0.0
    return {
        "pattern": pat.kind,
        "strategy": ev.kind,
        "direction": ev.direction,
        "side": ev.side,
        "rr_planned": round(plan["rr"], 2),
        "target_basis": plan.get("target_basis", "measured"),
        "risk_atr": round(plan["risk"] / atr, 3) if atr > 0 else None,
        "atr_pct": round(atr / plan["entry"] * 100, 3) if plan["entry"] > 0 else None,
        "trend_align": trend,
        "momentum20": round(mom, 3),
        "pattern_bars": int(pat.span + 1),
        "progress": round(prog, 3) if prog is not None else None,
        "volume_contracting": pat.volume_contracting,
        "volume_ratio": round(ev.volume_ratio, 2) if ev.volume_ratio is not None else None,
        "vs_expected": "NO VIEW" if want == 0 else ("WITH" if want == got else "AGAINST"),
    }


def _trade_record(symbol: str, b: Bars, ev: Event, params: Params, cfg: BacktestConfig,
                  sma50: np.ndarray) -> Optional[Dict[str, Any]]:
    t = ev.bar
    if t + 1 >= b.n:
        return None
    plan = trade_plan(b, ev, float(b.o[t + 1]), params)
    if plan is None:
        return None
    res = simulate(b, ev.direction, plan, t + 1, cfg.max_hold)
    if res["outcome"] == "OPEN":
        return None
    rec = {
        "symbol": symbol,
        "signal_date": str(b.dates[t]),
        "entry_date": str(b.dates[t + 1]),
        "exit_date": str(b.dates[res["exit_bar"]]),
        "entry": round(plan["entry"], 2),
        "stop": round(plan["stop"], 2),
        "target": round(plan["target"], 2),
        "outcome": res["outcome"],
        "exit": round(res["exit"], 2),
        "r": round(r_multiple(ev.direction, plan, res["exit"], cfg.cost_pct), 3),
        "bars_held": int(res["exit_bar"] - t),
    }
    rec.update(setup_fields(b, ev, plan, sma50))
    return rec


def iter_events(b: Bars, params: Params, cfg: BacktestConfig) -> Iterator[Tuple[int, Event]]:
    """Every pattern and baseline event for one symbol, bar by bar, no lookahead.

    Pattern events come from the pattern seen at t-1. When no pattern is visible,
    the plain range of the last ``cfg.baseline_len`` bars is used instead
    (pattern kind BASELINE_RANGE). A breakout ends a pattern (later patterns
    must start after it); each swing can be swept once.
    """
    last_break = -1
    base_last_break = -1
    swept = set()             # (source, side, swing index) already swept once
    prev = detect_at(b, cfg.warmup - 1, params)
    for t in range(cfg.warmup, b.n):
        cur = detect_at(b, t, params)
        if prev is not None:
            if prev.start > last_break:
                ev = event_at(b, t, prev, params)
                if ev is not None:
                    key = ("P", ev.side, prev.key_upper if ev.side == "UPPER" else prev.key_lower)
                    if ev.kind == BREAKOUT:
                        last_break = t
                    if not (ev.kind == SWEEP_RECLAIM and key in swept):
                        swept.add(key)
                        yield t, ev
        else:
            rng = _range_pattern(b, t, cfg.baseline_len, params)
            if rng is not None and rng.start > base_last_break:
                ev = event_at(b, t, rng, params)
                if ev is not None:
                    top_bar = rng.start + int(np.argmax(b.h[rng.start:rng.end + 1]))
                    bot_bar = rng.start + int(np.argmin(b.l[rng.start:rng.end + 1]))
                    key = ("B", ev.side, top_bar if ev.side == "UPPER" else bot_bar)
                    if ev.kind == BREAKOUT:
                        base_last_break = t
                    if not (ev.kind == SWEEP_RECLAIM and key in swept):
                        swept.add(key)
                        yield t, ev
        prev = cur


def liquidity_gate(symbol: str, b: Bars, cfg: BacktestConfig):
    """A function t -> bool: was the stock liquid enough to trade at bar t (past data only)?"""
    is_index = symbol.upper() in INDEX_SYMBOLS or symbol.startswith("^")
    turnover = pd.Series(b.c * b.v).rolling(60, min_periods=60).median().to_numpy()

    def liquid(t: int) -> bool:
        if is_index:
            return True
        return bool(b.c[t] >= cfg.min_price and np.isfinite(turnover[t]) and turnover[t] >= cfg.min_turnover)
    return liquid


def backtest_symbol(job: Tuple[str, pd.DataFrame, Params, BacktestConfig]) -> List[Dict[str, Any]]:
    """All pattern and baseline trades for one symbol. Top-level so a process pool can run it."""
    symbol, df, params, cfg = job
    if df is None or len(df) < cfg.warmup + 30:
        return []
    b = make_bars(df, params)
    liquid = liquidity_gate(symbol, b, cfg)
    sma50 = sma(b.c)
    trades: List[Dict[str, Any]] = []
    for t, ev in iter_events(b, params, cfg):
        if liquid(t):
            rec = _trade_record(symbol, b, ev, params, cfg, sma50)
            if rec:
                trades.append(rec)
    return trades


# ══════════════════════════════════════════════════════════════
#  Statistics
# ══════════════════════════════════════════════════════════════

def _week(d: str) -> str:
    iso = datetime.strptime(d, "%Y-%m-%d").isocalendar()
    return "{}-{:02d}".format(iso[0], iso[1])


def stats(df: pd.DataFrame) -> Dict[str, Any]:
    """n, win rate, average R with a 95% interval, and more.

    The interval is cluster-robust by entry week: breakouts across many stocks
    on the same week move together, so treating them as independent would make
    the interval look tighter than it is.
    """
    n = int(len(df))
    if n == 0:
        return {"n": 0}
    r = df["r"].to_numpy(dtype=float)
    mean = float(r.mean())
    e = r - mean
    weeks = df["entry_date"].map(_week).to_numpy()
    sums = pd.Series(e).groupby(weeks).sum().to_numpy()
    g = len(sums)
    if g > 1:
        se = math.sqrt(float((sums ** 2).sum()) * g / (g - 1)) / n
    else:
        se = float("nan")
    pos = r[r > 0].sum()
    neg = -r[r < 0].sum()
    return {
        "n": n,
        "weeks": g,
        "win_rate": round(float((r > 0).mean() * 100), 1),
        "avg_r": round(mean, 3),
        "median_r": round(float(np.median(r)), 3),
        "ci_low": round(mean - 1.96 * se, 3) if np.isfinite(se) else None,
        "ci_high": round(mean + 1.96 * se, 3) if np.isfinite(se) else None,
        "profit_factor": round(float(pos / neg), 2) if neg > 0 else None,
        "total_r": round(float(r.sum()), 1),
        "target_pct": round(float((df["outcome"] == "TARGET").mean() * 100), 1),
        "stop_pct": round(float((df["outcome"] == "STOP").mean() * 100), 1),
        "timeout_pct": round(float((df["outcome"] == "TIMEOUT").mean() * 100), 1),
        "avg_rr_planned": round(float(df["rr_planned"].mean()), 2),
        "avg_bars_held": round(float(df["bars_held"].mean()), 1),
    }


def verdict(s: Dict[str, Any], base_avg: Optional[float], min_trades: int) -> str:
    if s.get("n", 0) < min_trades:
        return "NOT ENOUGH DATA"
    bar = max(0.0, base_avg if base_avg is not None else 0.0)
    if s.get("ci_low") is not None and s["ci_low"] > bar:
        return "EDGE"
    if s["avg_r"] > bar:
        return "UNPROVEN"
    return "NO EDGE"


def _progress_bucket(p: Any) -> str:
    if p is None or (isinstance(p, float) and not np.isfinite(p)):
        return "n/a"
    if p < 0.5:
        return "early (<50%)"
    if p <= 0.75:
        return "sweet spot (50-75%)"
    return "late (>75%)"


def _equity(df: pd.DataFrame, points: int = 120) -> List[float]:
    r = df.sort_values("entry_date")["r"].to_numpy(dtype=float).cumsum()
    if len(r) <= points:
        return [round(float(x), 2) for x in r]
    idx = np.linspace(0, len(r) - 1, points).astype(int)
    return [round(float(r[i]), 2) for i in idx]


def summarize(trades: pd.DataFrame, cfg: BacktestConfig) -> Dict[str, Any]:
    """Group results, compare with the baseline, find sub-setups that hold up."""
    out: Dict[str, Any] = {"groups": [], "baseline": {}, "edges": [], "slices_tested": 0}
    if trades.empty:
        return out

    split_date = str(trades["entry_date"].sort_values().iloc[len(trades) // 2])
    trades = trades.copy()
    trades["period"] = np.where(trades["entry_date"] < split_date, "first half", "second half")
    trades["timing"] = trades["progress"].map(_progress_bucket)
    trades["volume"] = trades["volume_contracting"].map(
        lambda v: "contracting" if v is True else ("not contracting" if v is False else "n/a"))

    for strat in STRATEGIES:
        sub = trades[(trades["pattern"] == BASELINE) & (trades["strategy"] == strat)]
        out["baseline"][strat] = stats(sub)
        out["baseline"][strat]["equity"] = _equity(sub) if len(sub) else []

    for pat in PATTERNS:
        for strat in STRATEGIES:
            sub = trades[(trades["pattern"] == pat) & (trades["strategy"] == strat)]
            s = stats(sub)
            base_avg = out["baseline"][strat].get("avg_r")
            s.update({
                "pattern": pat,
                "pattern_name": PLAIN_NAMES[pat],
                "strategy": strat,
                "baseline_avg_r": base_avg,
                "vs_baseline": round(s["avg_r"] - base_avg, 3) if s.get("n") and base_avg is not None else None,
                "verdict": verdict(s, base_avg, cfg.min_trades),
                "equity": _equity(sub) if len(sub) else [],
                "breakdown": {},
            })
            if len(sub) and "prob_target" in sub:
                s["avg_prob"] = round(float(sub["prob_target"].mean()) * 100, 1)
                f = sub[(sub["prob_method"] == "model") & (sub["ev_r"] > 0)]
                fs = stats(f)
                fs["verdict"] = verdict(fs, base_avg, cfg.min_trades) if fs.get("n") else "NOT ENOUGH DATA"
                s["ev_filter"] = {k: fs.get(k) for k in ("n", "win_rate", "avg_r", "ci_low", "ci_high", "verdict")}
            if len(sub):
                for col in ("direction", "vs_expected", "volume", "timing", "period"):
                    s["breakdown"][col] = {
                        str(k): {kk: v for kk, v in stats(g).items()
                                 if kk in ("n", "win_rate", "avg_r", "ci_low", "ci_high")}
                        for k, g in sub.groupby(col)
                    }
                    for k, g in sub.groupby(col):
                        if k == "n/a":
                            continue
                        out["slices_tested"] += 1
                        gs = stats(g)
                        if gs["n"] >= cfg.min_trades and gs.get("ci_low") is not None \
                                and gs["ci_low"] > max(0.0, base_avg or 0.0):
                            out["edges"].append({
                                "pattern": pat, "strategy": strat, "filter": col, "value": str(k),
                                "n": gs["n"], "win_rate": gs["win_rate"], "avg_r": gs["avg_r"],
                                "ci_low": gs["ci_low"], "ci_high": gs["ci_high"],
                            })
            out["groups"].append(s)
    # Two filters can pick the same trades (a rising wedge that breaks up is both
    # "LONG" and "AGAINST" the textbook): keep one row per set of trades.
    seen, unique = set(), []
    for e in sorted(out["edges"], key=lambda e: e["ci_low"], reverse=True):
        sig = (e["pattern"], e["strategy"], e["n"], e["avg_r"])
        if sig in seen:
            continue
        seen.add(sig)
        unique.append(e)
    out["edges"] = unique
    return out


# ══════════════════════════════════════════════════════════════
#  Probability: market trend, walk-forward scoring, trade log
# ══════════════════════════════════════════════════════════════

def market_align(trades: pd.DataFrame, nifty: Optional[pd.DataFrame]) -> pd.Series:
    """+1 when NIFTY's close vs its 50-day average agrees with the trade direction, -1 when not, 0 unknown."""
    if nifty is None or nifty.empty or trades.empty:
        return pd.Series(0, index=trades.index)
    up = pd.Series(np.where(nifty["Close"] > nifty["Close"].rolling(50, min_periods=50).mean(), 1, -1),
                   index=pd.DatetimeIndex(nifty.index).strftime("%Y-%m-%d"))
    up[nifty["Close"].rolling(50, min_periods=50).mean().isna().to_numpy()] = 0
    m = trades["signal_date"].map(up).fillna(0).astype(int)
    sign = np.where(trades["direction"] == "LONG", 1, -1)
    return pd.Series(m.to_numpy() * sign, index=trades.index)


def probability_summary(pt: pd.DataFrame, model: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """How good the walk-forward probabilities were, and whether taking only EV > 0 setups helps."""
    scored = pt[pt["prob_method"] == "model"]
    pos = scored[scored["ev_r"] > 0]
    neg = scored[scored["ev_r"] <= 0]
    out = {
        "what": "P(target hit before stop within the holding limit), walk-forward: refit monthly on signals "
                "whose holding window had fully ended before the month began. EV = p x RR - (1 - p).",
        "trades_scored_by_model": int(len(scored)),
        "trades_scored_by_prior": int((pt["prob_method"] == "prior").sum()),
        "first_model_month": str(scored["signal_date"].min())[:7] if len(scored) else None,
        "calibration": SP.calibration(pt),
        "ev_positive": stats(pos),
        "ev_not_positive": stats(neg),
        "all_scored": stats(scored),
    }
    if len(scored):
        out["brier"] = round(float(((scored["prob_target"] - (scored["outcome"] == "TARGET")) ** 2).mean()), 4)
        base = float((scored["outcome"] == "TARGET").mean())
        out["brier_no_skill"] = round(base * (1 - base), 4)
    if model:
        out["drivers"] = SP.top_drivers(model, 8)
    return out


def write_trade_log(pt: pd.DataFrame, meta: Dict[str, Any]) -> Path:
    """One line per pattern trade, in signal-date order, with its probability score."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / "triangle_backtest_{}.log".format(meta["run_date"])
    df = pt.sort_values(["signal_date", "symbol"])
    with open(str(path), "w", encoding="utf-8") as fh:
        fh.write("# Triangle pattern backtest trade log | run {} | NSE daily {}y | {} trades\n".format(
            meta["run_date"], meta["years"], len(df)))
        fh.write("# P(target) = walk-forward probability of hitting the target before the stop, known on the "
                 "signal day. EV = P x RR - (1 - P), in R. Every target is at least {}R. "
                 "R = result after costs.\n".format(DEFAULT_PARAMS.min_rr))
        fh.write("# signal_date | symbol | pattern | entry_rule | direction | entry | stop | target | RR | "
                 "P(target) [method] | EV | outcome | exit_date | exit | R | bars\n")
        for r in df.to_dict("records"):
            fh.write("{sd} | {sym:<12} | {pat:<13} | {strat:<13} | {dir:<5} | entry {e:.2f} | stop {st:.2f} | "
                     "target {tg:.2f} | RR {rr:.2f} | P(target) {p:5.1f}% [{m}] | EV {ev:+.2f}R | {out:<7} | "
                     "exit {xd} @ {x:.2f} | R {r:+.2f} | {bh} bars\n".format(
                         sd=r["signal_date"], sym=r["symbol"], pat=r["pattern"], strat=r["strategy"],
                         dir=r["direction"], e=r["entry"], st=r["stop"], tg=r["target"], rr=r["rr_planned"],
                         p=r["prob_target"] * 100, m=r["prob_method"], ev=r["ev_r"], out=r["outcome"],
                         xd=r["exit_date"], x=r["exit"], r=r["r"], bh=r["bars_held"]))
    return path


def _log_signal(line: str) -> None:
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(str(SIGNALS_LOG), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as exc:
        logger.warning("Could not write %s: %s", SIGNALS_LOG, exc)


# ══════════════════════════════════════════════════════════════
#  Lessons
# ══════════════════════════════════════════════════════════════

def lessons_rules(summary: Dict[str, Any], meta: Dict[str, Any], cfg: BacktestConfig) -> List[Dict[str, str]]:
    """Rules for lessons.md: only groups with at least cfg.min_trades trades."""
    rules: List[Dict[str, str]] = []
    run = meta["run_date"]
    scope = "NSE daily {}y, {} stocks, target >= {}R".format(meta["years"], meta["symbols_with_trades"],
                                                                DEFAULT_PARAMS.min_rr)
    for g in summary["groups"]:
        if g["n"] < cfg.min_trades:
            continue
        name = "{} {}".format(g["pattern_name"], "breakout" if g["strategy"] == BREAKOUT else "sweep-and-reclaim")
        if g["verdict"] == "EDGE":
            head = "Tradeable edge"
        elif g["verdict"] == "UNPROVEN":
            head = "Positive but unproven (could be luck)"
        else:
            head = "No edge: do not trade on the pattern alone"
        lesson = ("[{}] {}: {}. {} trades, win {}%, avg {:+.2f}R (95% CI {:+.2f} to {:+.2f}) "
                  "vs plain-range baseline {:+.2f}R. Source: {}.").format(
            run, name, head, g["n"], g["win_rate"], g["avg_r"],
            g["ci_low"] if g["ci_low"] is not None else float("nan"),
            g["ci_high"] if g["ci_high"] is not None else float("nan"),
            g["baseline_avg_r"] or 0.0, scope)
        rules.append({"stock": "NSE-ALL", "interval": "1d",
                      "setup_type": "TRIANGLE_{}_{}".format(g["pattern"], g["strategy"]),
                      "rr": "{:+.2f}R avg".format(g["avg_r"]), "lesson": lesson})
    for g in summary["groups"]:
        f = g.get("ev_filter") or {}
        if f.get("n", 0) >= cfg.min_trades and f.get("verdict") == "EDGE":
            name = "{} {}".format(g["pattern_name"], "breakout" if g["strategy"] == BREAKOUT else "sweep-and-reclaim")
            lesson = ("[{}] {} has an edge only when its probability gives EV > 0 (P(target) above 1/(1+RR)): "
                      "{} trades, win {}%, avg {:+.2f}R (95% CI {:+.2f} to {:+.2f}). Probabilities were walk-forward "
                      "(no lookahead). Source: {}.").format(run, name, f["n"], f["win_rate"], f["avg_r"],
                                                           f["ci_low"], f["ci_high"], scope)
            rules.append({"stock": "NSE-ALL", "interval": "1d",
                          "setup_type": "TRIANGLE_{}_{}_EV".format(g["pattern"], g["strategy"]),
                          "rr": "{:+.2f}R avg".format(f["avg_r"]), "lesson": lesson})
    tested = summary.get("slices_tested", 0)
    for e in summary["edges"][:8]:
        lesson = ("[{}] Possible edge, not confirmed: {} {} only when {} = {}: {} trades, win {}%, "
                  "avg {:+.2f}R (95% CI {:+.2f} to {:+.2f}). One of {} filter slices tested, so it may be "
                  "chance; re-test before trading. Source: {}.").format(
            run, PLAIN_NAMES[e["pattern"]], e["strategy"].lower().replace("_", "-"),
            e["filter"], e["value"], e["n"], e["win_rate"], e["avg_r"], e["ci_low"], e["ci_high"],
            tested, scope)
        rules.append({"stock": "NSE-ALL", "interval": "1d",
                      "setup_type": "TRIANGLE_{}_{}".format(e["pattern"], e["strategy"]),
                      "rr": "{:+.2f}R avg".format(e["avg_r"]), "lesson": lesson})
    return rules


# ══════════════════════════════════════════════════════════════
#  HTML report
# ══════════════════════════════════════════════════════════════

def _esc(s: Any) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _spark(values: List[float], w: int = 140, h: int = 32) -> str:
    if len(values) < 2:
        return ""
    lo, hi = min(values + [0.0]), max(values + [0.0])
    span = (hi - lo) or 1.0
    pts = " ".join("{:.1f},{:.1f}".format(i * w / (len(values) - 1), h - (v - lo) / span * h)
                   for i, v in enumerate(values))
    zero = h - (0 - lo) / span * h
    color = "#3fb950" if values[-1] >= 0 else "#f85149"
    return ('<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}">'
            '<line x1="0" x2="{w}" y1="{z:.1f}" y2="{z:.1f}" stroke="#484f58" stroke-dasharray="3 3"/>'
            '<polyline fill="none" stroke="{c}" stroke-width="1.5" points="{p}"/></svg>').format(
        w=w, h=h, z=zero, c=color, p=pts)


_BADGE = {"EDGE": "#238636", "UNPROVEN": "#9e6a03", "NO EDGE": "#da3633", "NOT ENOUGH DATA": "#484f58"}


def _fmt_r(x: Any) -> str:
    return "—" if x is None else "{:+.2f}".format(x)


_FEATURE_WORDS = {
    "log_rr": "bigger risk-to-reward (further target)", "risk_atr": "wider stop (in ATRs)",
    "atr_pct": "higher volatility", "log_volume_ratio": "higher volume on the signal bar",
    "progress": "later in the pattern (closer to the apex)", "log_pattern_bars": "longer pattern",
    "momentum20": "20-day momentum in the trade's direction", "is_sweep": "sweep-and-reclaim entry",
    "is_long": "long trade", "with_expected": "break in the textbook direction",
    "against_expected": "break against the textbook direction", "volume_contracting": "volume shrank during the pattern",
    "trend_align": "stock above/below its 50-day average in the trade's favour",
    "market_align": "NIFTY above/below its 50-day average in the trade's favour",
}


def _probability_html(summary: Dict[str, Any], meta: Dict[str, Any]) -> str:
    pr = summary.get("probability")
    if not pr:
        return ""
    cal = "".join("<tr><td>{}</td><td>{}</td><td>{}%</td><td>{}%</td><td>{}</td></tr>".format(
        c["band"], c["n"], c["predicted"], c["actual"], _fmt_r(c["avg_r"])) for c in pr["calibration"])
    split = ""
    for key, label in (("ev_positive", "EV &gt; 0 (probability high enough for the RR)"),
                       ("ev_not_positive", "EV &le; 0"), ("all_scored", "All model-scored trades")):
        st = pr.get(key) or {}
        if st.get("n"):
            split += "<tr><td>{}</td><td>{}</td><td>{}%</td><td><b>{}</b></td><td>{} to {}</td></tr>".format(
                label, st["n"], st["win_rate"], _fmt_r(st["avg_r"]), _fmt_r(st.get("ci_low")), _fmt_r(st.get("ci_high")))
    per = ""
    for g in summary["groups"]:
        f = g.get("ev_filter") or {}
        if f.get("n"):
            per += ("<tr><td>{}</td><td>{}</td><td>{}%</td><td>{}</td><td>{}%</td><td>{}</td><td>{} to {}</td>"
                    "<td><span class='badge' style='background:{}'>{}</span></td></tr>").format(
                _esc(g["pattern_name"]), _esc(g["strategy"].replace("_", " ").title()), g.get("avg_prob", "—"),
                f["n"], f["win_rate"], _fmt_r(f["avg_r"]), _fmt_r(f.get("ci_low")), _fmt_r(f.get("ci_high")),
                _BADGE[f["verdict"]], f["verdict"])
    drivers = "".join("<li>{} <b>{}</b> the chance of reaching the target (weight {:+.2f})</li>".format(
        _esc(_FEATURE_WORDS.get(d["feature"], d["feature"].replace("pat_", "pattern: "))), d["effect"], d["weight"])
        for d in pr.get("drivers", []))
    return """<h2>Probability of each setup</h2>
<p class="dim">{what} Scored by the model: {nm} trades (from {first}); by a smoothed prior while history was short: {np}.
Brier score {brier} vs {nobrier} for a no-skill guess (lower is better). Every trade and its probability is in
<code>{log}</code>.</p>
<h4>Is the probability honest? (predicted vs actual target rate)</h4>
<table class="small"><tr><th>Probability band</th><th>Trades</th><th>Predicted</th><th>Actual</th><th>Avg R</th></tr>{cal}</table>
<h4>Does taking only EV &gt; 0 setups help?</h4>
<table class="small"><tr><th></th><th>Trades</th><th>Win</th><th>Avg R</th><th>95% range</th></tr>{split}</table>
<h4>Each pattern, EV &gt; 0 setups only</h4>
<table class="small"><tr><th>Pattern</th><th>Entry</th><th>Avg P(target), all</th><th>Trades</th><th>Win</th><th>Avg R</th><th>95% range</th><th>Verdict</th></tr>{per}</table>
<h4>What moves the probability most (final model)</h4><ul>{drivers}</ul>""".format(
        what=_esc(pr["what"]), nm=pr["trades_scored_by_model"], first=pr.get("first_model_month"),
        np=pr["trades_scored_by_prior"], brier=pr.get("brier"), nobrier=pr.get("brier_no_skill"),
        log=_esc(meta.get("trade_log", "")), cal=cal, split=split, per=per, drivers=drivers)


def build_html(summary: Dict[str, Any], meta: Dict[str, Any], cfg: BacktestConfig) -> str:
    rows = []
    groups = sorted(summary["groups"], key=lambda g: (
        {"EDGE": 0, "UNPROVEN": 1, "NO EDGE": 2, "NOT ENOUGH DATA": 3}[g["verdict"]], -(g.get("avg_r") or -9)))
    for g in groups:
        if not g.get("n"):
            rows.append("<tr><td>{}</td><td>{}</td><td>0</td><td colspan='5'>no trades</td>"
                        "<td><span class='badge' style='background:#484f58'>NOT ENOUGH DATA</span></td></tr>".format(
                            _esc(g["pattern_name"]), _esc(g["strategy"])))
            continue
        rows.append(
            "<tr><td>{name}</td><td>{strat}</td><td>{n}</td><td>{win}%</td>"
            "<td><b>{avg}</b><br><span class='dim'>{lo} to {hi}</span></td>"
            "<td>{vs}</td><td>{pf}</td><td>{spark}</td>"
            "<td><span class='badge' style='background:{bc}'>{v}</span></td></tr>".format(
                name=_esc(g["pattern_name"]), strat=_esc(g["strategy"].replace("_", " ").title()),
                n=g["n"], win=g["win_rate"], avg=_fmt_r(g["avg_r"]), lo=_fmt_r(g.get("ci_low")),
                hi=_fmt_r(g.get("ci_high")), vs=_fmt_r(g.get("vs_baseline")),
                pf=g.get("profit_factor") if g.get("profit_factor") is not None else "—",
                spark=_spark(g.get("equity", [])), bc=_BADGE[g["verdict"]], v=g["verdict"]))
    for strat in STRATEGIES:
        b = summary["baseline"].get(strat, {})
        if b.get("n"):
            rows.append(
                "<tr class='base'><td>Baseline: plain 20-bar range</td><td>{}</td><td>{}</td><td>{}%</td>"
                "<td><b>{}</b><br><span class='dim'>{} to {}</span></td><td>—</td><td>{}</td><td>{}</td>"
                "<td><span class='badge' style='background:#30363d'>CONTROL</span></td></tr>".format(
                    strat.replace("_", " ").title(), b["n"], b["win_rate"], _fmt_r(b["avg_r"]),
                    _fmt_r(b.get("ci_low")), _fmt_r(b.get("ci_high")),
                    b.get("profit_factor") if b.get("profit_factor") is not None else "—",
                    _spark(b.get("equity", []))))

    edges = summary.get("edges", [])
    if edges:
        edge_rows = "".join(
            "<tr><td>{}</td><td>{}</td><td>{} = {}</td><td>{}</td><td>{}%</td><td>{}</td><td>{} to {}</td></tr>".format(
                _esc(PLAIN_NAMES[e["pattern"]]), _esc(e["strategy"].replace("_", " ").title()),
                _esc(e["filter"]), _esc(e["value"]), e["n"], e["win_rate"], _fmt_r(e["avg_r"]),
                _fmt_r(e["ci_low"]), _fmt_r(e["ci_high"])) for e in edges)
        edge_html = ("<table><tr><th>Pattern</th><th>Entry</th><th>Only when</th><th>Trades</th><th>Win</th>"
                     "<th>Avg R</th><th>95% range</th></tr>{}</table>").format(edge_rows)
    else:
        edge_html = "<p class='dim'>No sub-setup with at least {} trades beat both zero and the baseline with confidence.</p>".format(cfg.min_trades)

    details = []
    labels = {"direction": "Trade direction", "vs_expected": "Break vs textbook direction",
              "volume": "Volume during the pattern", "timing": "How far to the apex",
              "period": "Which half of the test period"}
    for g in groups:
        if not g.get("n"):
            continue
        blocks = []
        for col, label in labels.items():
            vals = g["breakdown"].get(col, {})
            if not vals:
                continue
            cells = "".join("<tr><td>{}</td><td>{}</td><td>{}%</td><td>{}</td><td>{} to {}</td></tr>".format(
                _esc(k), v["n"], v.get("win_rate", "—"), _fmt_r(v.get("avg_r")),
                _fmt_r(v.get("ci_low")), _fmt_r(v.get("ci_high"))) for k, v in vals.items())
            blocks.append("<h4>{}</h4><table class='small'><tr><th></th><th>Trades</th><th>Win</th>"
                          "<th>Avg R</th><th>95% range</th></tr>{}</table>".format(label, cells))
        details.append("<details><summary>{} · {} · {} trades</summary><div class='grid'>{}</div></details>".format(
            _esc(g["pattern_name"]), _esc(g["strategy"].replace("_", " ").title()), g["n"], "".join(blocks)))

    prob_html = _probability_html(summary, meta)
    m = meta
    return """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Triangle Pattern Backtest — NSE</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body{{background:#0d1117;color:#e6edf3;font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;margin:0;padding:24px 32px;max-width:1200px}}
h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:17px;margin:32px 0 8px;border-bottom:1px solid #30363d;padding-bottom:6px}}
h4{{margin:12px 0 4px;font-size:13px;color:#8b949e}}
.dim{{color:#8b949e;font-size:12px}} .cards{{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}}
.card{{background:#161b22;border:1px solid #30363d;border-radius:8px;padding:10px 16px;min-width:130px}}
.card b{{display:block;font-size:20px}}
table{{border-collapse:collapse;width:100%;margin:8px 0}} th,td{{padding:6px 8px;border-bottom:1px solid #21262d;text-align:left;vertical-align:middle}}
th{{color:#8b949e;font-weight:600;font-size:12px}} tr.base td{{color:#8b949e;background:#0b0f14}}
table.small td,table.small th{{padding:3px 6px;font-size:12px}}
.badge{{color:#fff;border-radius:10px;padding:2px 8px;font-size:11px;font-weight:600;white-space:nowrap}}
details{{background:#161b22;border:1px solid #30363d;border-radius:8px;margin:6px 0;padding:6px 12px}}
summary{{cursor:pointer;font-weight:600}} .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:0 24px}}
ul{{margin:4px 0;padding-left:20px}} li{{margin:3px 0}} .warn{{border-left:3px solid #d29922;padding-left:12px}}
</style></head><body>
<h1>Triangle Pattern Backtest — NSE daily</h1>
<div class="dim">{start} to {end} · run {run} · {years} years of Yahoo Finance daily data</div>
<div class="cards">
<div class="card"><span class="dim">Symbols asked</span><b>{asked}</b></div>
<div class="card"><span class="dim">With data</span><b>{have}</b></div>
<div class="card"><span class="dim">Traded at least once</span><b>{traded}</b></div>
<div class="card"><span class="dim">Pattern trades</span><b>{ntr}</b></div>
<div class="card"><span class="dim">Baseline trades</span><b>{nbase}</b></div>
</div>

<h2>The answer: which patterns are worth trading?</h2>
<p class="dim">R = profit or loss divided by the amount risked, after {cost}% round-trip costs. "vs baseline" is the
pattern's average R minus the same entry rule on a plain 20-bar range. EDGE needs the whole 95% range above zero and above
the baseline, with at least {mint} trades.</p>
<table><tr><th>Pattern</th><th>Entry</th><th>Trades</th><th>Win</th><th>Avg R<br>(95% range)</th><th>vs baseline</th>
<th>Profit factor</th><th>Cumulative R</th><th>Verdict</th></tr>{rows}</table>

<h2>Sub-setups that hold up</h2>
<p class="dim">A single filter applied to one pattern, kept only if it has at least {mint} trades and its whole 95% range beats zero and the baseline.
{tested} slices were tested; at a 95% level about one in twenty passes by chance, so treat anything here as a lead to re-test, not an edge.</p>
{edges}

{prob}

<h2>Breakdown by pattern</h2>
{details}

<h2>How the test works</h2>
<ul>
<li><b>Pattern:</b> a line through the most recent 2-4 swing highs and one through the swing lows (a swing = highest or lowest of 3 bars on each side). Only swings already confirmed at the time are used, so the test cannot see the future. Shape is set by the slopes: under {flat} ATR per bar counts as flat.</li>
<li><b>Breakout:</b> a candle closes outside a line by at least {buf} ATR. Enter at the next open. Stop at the last swing on the other side of the pattern (at least {floor} ATR away). Target = the broken line plus the pattern's height (a pennant uses its flagpole), pushed out to at least {minrr}R (1:{minrr} risk-to-reward) when that is closer.</li>
<li><b>Sweep and reclaim:</b> the wick pokes outside a line but the candle closes back inside. Trade the other way at the next open, stop just beyond the wick, target the far line (at least {minrr}R).</li>
<li><b>Exit:</b> stop, target, or after {hold} bars at the close. On a bar that touches both, the stop is counted first. A gap through either level fills at the open.</li>
<li><b>Liquidity filter:</b> a stock is only traded on days when its 60-day median turnover is at least ₹{turn} crore and its close is at least ₹{minp}, both measured with past data only.</li>
<li><b>Baseline:</b> the same two entry rules on any plain 20-bar range when no pattern is present. A pattern is only worth something if it beats this.</li>
</ul>

<h2>Caveats</h2>
<div class="warn"><ul>
<li><b>Survivorship:</b> the stock list is today's NSE list. Companies delisted in the last {years} years are missing, which tends to flatter long trades.</li>
<li><b>Settings are untested:</b> the slope, fit and buffer thresholds are starting values. A pattern that only works at one setting is not an edge.</li>
<li><b>Correlation:</b> many stocks break out in the same market move. The 95% ranges are grouped by entry week to account for that, but a strong year can still dominate.</li>
<li><b>Daily bars:</b> the order of high and low inside a day is unknown; counting the stop first makes results slightly pessimistic.</li>
<li><b>Data:</b> Yahoo Finance prices, split-adjusted, not dividend-adjusted. Bad ticks on small stocks can create false patterns.</li>
</ul></div>
<p class="dim" style="margin-top:32px">This is an educational analysis, not financial advice. Trade at your own risk.</p>
</body></html>""".format(
        start=_esc(m.get("first_date", "?")), end=_esc(m.get("last_date", "?")), run=_esc(m["run_date"]),
        years=m["years"], asked=m["symbols_requested"], have=m["symbols_with_data"],
        traded=m["symbols_with_trades"], ntr=m["pattern_trades"], nbase=m["baseline_trades"],
        cost=round(cfg.cost_pct * 100, 2), mint=cfg.min_trades, rows="".join(rows), edges=edge_html,
        details="".join(details), flat=DEFAULT_PARAMS.flat_slope, buf=DEFAULT_PARAMS.break_buffer_atr,
        floor=DEFAULT_PARAMS.stop_floor_atr, hold=cfg.max_hold, turn=round(cfg.min_turnover / 1e7, 2),
        minp=int(cfg.min_price), tested=summary.get("slices_tested", 0), prob=prob_html,
        minrr=DEFAULT_PARAMS.min_rr)


# ══════════════════════════════════════════════════════════════
#  Run
# ══════════════════════════════════════════════════════════════

def run_backtest(universe: str = "ALL", years: int = 5, workers: int = 1, refresh: bool = False,
                 save_lessons: bool = True, save_report: bool = True,
                 cfg: Optional[BacktestConfig] = None, params: Params = DEFAULT_PARAMS) -> Dict[str, Any]:
    """Run the full backtest and return a JSON-ready summary (also written to RESULTS_FILE)."""
    cfg = cfg or BacktestConfig(years=years)
    t0 = time.time()
    symbols = resolve_universe(universe)
    data = load_daily(symbols, cfg.years, refresh=refresh)
    t_data = time.time() - t0

    jobs = [(s, data[s], params, cfg) for s in symbols if s in data]
    all_trades: List[Dict[str, Any]] = []
    if workers > 1 and len(jobs) > 20:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            for res in pool.map(backtest_symbol, jobs, chunksize=8):
                all_trades.extend(res)
    else:
        for job in jobs:
            all_trades.extend(backtest_symbol(job))
    t_bt = time.time() - t0 - t_data

    trades = pd.DataFrame(all_trades)
    model = None
    if not trades.empty:
        trades["market_align"] = market_align(trades, data.get("NIFTY"))
        is_pat = trades["pattern"] != BASELINE
        pt = SP.walk_forward(trades[is_pat], horizon_days=int(cfg.max_hold * 1.5))
        trades = pd.concat([pt, trades[~is_pat]], ignore_index=True)
        if len(pt) >= SP.MIN_TRAIN:
            model = SP.fit(SP.feature_matrix(pt), (pt["outcome"] == "TARGET").to_numpy(dtype=float))
    TRADES_FILE.parent.mkdir(parents=True, exist_ok=True)
    if not trades.empty:
        trades.to_csv(str(TRADES_FILE), index=False)

    dates = [str(df.index.min().date()) for df in data.values() if len(df)] or ["?"]
    meta = {
        "run_date": datetime.now().strftime("%Y-%m-%d"),
        "universe": universe,
        "universe_limitation": "Static symbol list. Historical membership and delisting returns are unavailable.",
        "years": cfg.years,
        "symbols_requested": len(symbols),
        "symbols_with_data": len(data),
        "symbols_with_trades": int(trades["symbol"].nunique()) if not trades.empty else 0,
        "pattern_trades": int((trades["pattern"] != BASELINE).sum()) if not trades.empty else 0,
        "baseline_trades": int((trades["pattern"] == BASELINE).sum()) if not trades.empty else 0,
        "first_date": min(dates),
        "last_date": str(max(df.index.max() for df in data.values()).date()) if data else "?",
        "seconds_data": round(t_data, 1),
        "seconds_backtest": round(t_bt, 1),
        "config": asdict(cfg),
        "params": asdict(params),
        "trades_file": str(TRADES_FILE),
    }
    summary = summarize(trades, cfg) if not trades.empty else {"groups": [], "baseline": {}, "edges": []}
    if not trades.empty:
        pt = trades[trades["pattern"] != BASELINE]
        summary["probability"] = probability_summary(pt, model)
        summary["probability_model"] = model
        meta["trade_log"] = str(write_trade_log(pt, meta))
    result = {"meta": meta, **summary}
    RESULTS_FILE.write_text(json.dumps(result, indent=1), encoding="utf-8")

    if save_report and not trades.empty:
        from tools.persistence import manage_html_report
        rep = manage_html_report("TRIANGLE-BACKTEST", build_html(summary, meta, cfg))
        result["report"] = rep.get("saved_path")
    if save_lessons and not trades.empty:
        from tools.persistence import sync_trading_knowledge
        sync = sync_trading_knowledge(lessons_rules(summary, meta, cfg))
        result["lessons"] = {k: sync.get(k) for k in ("rules_added", "rules_skipped")}
    return result


def compact(result: Dict[str, Any]) -> Dict[str, Any]:
    """The result without equity arrays and breakdowns: small enough for an MCP reply."""
    groups = [{k: v for k, v in g.items() if k not in ("equity", "breakdown")} for g in result.get("groups", [])]
    base = {k: {kk: vv for kk, vv in v.items() if kk != "equity"} for k, v in result.get("baseline", {}).items()}
    out = {"meta": result.get("meta"), "groups": groups, "baseline": base, "edges": result.get("edges", []),
           "slices_tested": result.get("slices_tested", 0), "probability": result.get("probability")}
    for k in ("report", "lessons"):
        if k in result:
            out[k] = result[k]
    return out


# ══════════════════════════════════════════════════════════════
#  Live scan
# ══════════════════════════════════════════════════════════════

def _resolve_live(ticker: str) -> str:
    t = ticker.upper().strip()
    if t in INDEX_SYMBOLS:
        return INDEX_SYMBOLS[t]
    from tools.market_data import TICKER_ALIASES
    if t in TICKER_ALIASES:
        return TICKER_ALIASES[t]
    if any(ch in t for ch in ".^=-"):
        return t
    return t + ".NS" if t in set(nse_symbols()) else t


def _saved_results() -> Optional[Dict[str, Any]]:
    if not RESULTS_FILE.exists():
        return None
    try:
        return json.loads(RESULTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def _saved_stats(res: Optional[Dict[str, Any]], kind: str) -> Optional[Dict[str, Any]]:
    if not res:
        return None
    out = {"run_date": res.get("meta", {}).get("run_date"), "years": res.get("meta", {}).get("years")}
    for g in res.get("groups", []):
        if g.get("pattern") == kind:
            row = {k: g.get(k) for k in ("n", "win_rate", "avg_r", "ci_low", "ci_high", "vs_baseline", "verdict")}
            row["ev_positive_only"] = g.get("ev_filter")
            out[g["strategy"]] = row
    out["edges"] = [e for e in res.get("edges", []) if e.get("pattern") == kind]
    return out


def _nifty_trend(symbol: str, b: Bars, period: str) -> int:
    """+1 if NIFTY closed above its 50-day average on the latest bar, -1 below, 0 unknown."""
    try:
        if symbol == "^NSEI":
            c = pd.Series(b.c)
        else:
            import yfinance as yf
            from intraday_trader.data import clean_daily
            c = clean_daily(yf.download("^NSEI", period=period, interval="1d", auto_adjust=False,
                                        progress=False))["Close"].reset_index(drop=True)
        m = c.rolling(50, min_periods=50).mean()
        if len(c) == 0 or not np.isfinite(m.iloc[-1]):
            return 0
        return 1 if c.iloc[-1] > m.iloc[-1] else -1
    except Exception:
        return 0


def _band_actual(calibration: List[Dict[str, Any]], p: float) -> Optional[Dict[str, Any]]:
    """The backtest row for the probability band p falls in: what such setups actually did."""
    for c in calibration or []:
        lo, hi = c["band"].rstrip("%").split("-")
        if float(lo) / 100 <= p < float(hi) / 100 or (float(hi) >= 100 and p >= float(lo) / 100):
            return c
    return None


def _probability_block(model: Optional[Dict[str, Any]], fields: Dict[str, Any], plan: Dict[str, Any],
                       calibration: Optional[List[Dict[str, Any]]] = None,
                       cost_pct: float = DEFAULT_CONFIG.cost_pct) -> Dict[str, Any]:
    """Describe historical calibration and model the two-outcome cost hurdle."""
    entry, stop, target = (float(plan[key]) for key in ("entry", "stop", "target"))
    risk = abs(entry - stop)
    win_r = float(plan["rr"]) - (entry + target) * cost_pct / (2 * risk)
    loss_r = 1.0 + (entry + stop) * cost_pct / (2 * risk)
    hurdle = loss_r / (win_r + loss_r) if win_r > 0 else None
    p = SP.predict_one(model, fields) if model else None
    band = _band_actual(calibration or [], p) if p is not None else None
    calibrated = band is not None and band["n"] >= 100
    return {
        "p_target": band["actual"] if calibrated else None,
        "model_p_target": round(p * 100, 1) if p is not None else None,
        "expected_r": band["avg_r"] if calibrated else None,
        "breakeven_p": round(hurdle * 100, 1) if hurdle is not None else None,
        "backtest_band": band,
        "take_it": False,
        "meaning": "Watch only. The exact live gate has no independent net-return validation."
                   + ("" if calibrated else " No sufficiently populated calibration band."),
    }


def _plan_view(plan: Dict[str, Any]) -> Dict[str, Any]:
    return {k: (round(v, 2) if isinstance(v, float) else v) for k, v in plan.items()}


def scan_for_triangle(ticker: str, period: str = "2y", params: Params = DEFAULT_PARAMS,
                      cfg: BacktestConfig = DEFAULT_CONFIG) -> Dict[str, Any]:
    """Live scan: the pattern on the latest daily bar, any break or sweep in the last 5 bars,
    the probability of each setup reaching its target, and how the pattern did in the saved backtest.
    Every setup it reports is also appended to data/logs/triangle_signals.log."""
    import yfinance as yf
    from intraday_trader.data import clean_daily

    symbol = _resolve_live(ticker)
    try:
        raw = yf.download(symbol, period=period, interval="1d", auto_adjust=False, progress=False)
    except Exception as exc:
        return {"error": "Download failed for {}: {}".format(symbol, exc)}
    df = clean_daily(raw)
    if len(df) < 80:
        return {"error": "Not enough daily data for {} ({} bars).".format(symbol, len(df))}

    b = make_bars(df, params)
    n = b.n
    sma50 = sma(b.c)
    now_ist = pd.Timestamp.now(tz="Asia/Kolkata")
    developing = symbol.endswith(".NS") or symbol.startswith("^NSE")
    developing = developing and b.dates[-1] == now_ist.strftime("%Y-%m-%d") and \
        (now_ist.hour, now_ist.minute) < (15, 30)
    saved = _saved_results()
    model = (saved or {}).get("probability_model")
    calib = ((saved or {}).get("probability") or {}).get("calibration", [])
    cost_pct = ((saved or {}).get("meta") or {}).get("config", {}).get("cost_pct", cfg.cost_pct)
    nifty = _nifty_trend(symbol, b, period)
    stamp = now_ist.strftime("%Y-%m-%d %H:%M IST")

    def market(direction: str) -> int:
        return nifty * (1 if direction == "LONG" else -1)

    def log(kind: str, f: Dict[str, Any], plan: Dict[str, Any], prob: Dict[str, Any], when: str) -> None:
        _log_signal("{} | {} | {:<12} | {:<13} | {:<13} | {:<5} | {} | entry {:.2f} | stop {:.2f} | target {:.2f} | "
                    "RR {:.2f} | P(target) {} | EV {} | bar {}".format(
                        stamp, kind, ticker.upper(), f["pattern"], f["strategy"], f["direction"], when,
                        plan["entry"], plan["stop"], plan["target"], plan["rr"],
                        "{:.1f}%".format(prob["p_target"]) if prob.get("p_target") is not None else "n/a",
                        "{:+.2f}R".format(prob["expected_r"]) if prob.get("expected_r") is not None else "n/a",
                        b.dates[-1]))

    out: Dict[str, Any] = {
        "ticker": ticker.upper(),
        "resolved_symbol": symbol,
        "last_bar_date": str(b.dates[-1]),
        "last_bar_developing": bool(developing),
        "last_close": round(float(b.c[-1]), 2),
        "atr14": round(float(b.atr[-1]), 2),
        "nifty_above_50dma": {1: True, -1: False}.get(nifty),
        "min_rr": params.min_rr,
    }

    pat = detect_at(b, n - 1, params)
    out["active_pattern"] = describe(b, pat) if pat else None
    if pat:
        # If it breaks on the next bar: entry just beyond the line, same stop/target rules as the backtest.
        buf = params.break_buffer_atr * pat.atr
        hypo = []
        for side, direction, line in (("UPPER", "LONG", pat.upper(n)), ("LOWER", "SHORT", pat.lower(n))):
            ev = Event(BREAKOUT, side, direction, n - 1, line, None, pat)
            entry = line + buf if direction == "LONG" else line - buf
            plan = trade_plan(b, ev, entry, params)
            if plan is None:
                continue
            f = setup_fields(b, ev, plan, sma50, t=n - 1)
            f["market_align"] = market(direction)
            prob = _probability_block(model, f, plan, calib, cost_pct)
            hypo.append({"if": "next bar closes {} {}".format("above" if side == "UPPER" else "below", round(line, 2)),
                         "direction": direction, "plan": _plan_view(plan), "probability": prob})
            log("IF-BREAK", f, plan, prob, "next bar")
        out["if_it_breaks"] = hypo

    recent = None
    latest_closed = n - 2 if developing else n - 1
    for t in range(latest_closed, max(n - 6, cfg.warmup), -1):
        prev = detect_at(b, t - 1, params)
        if prev is None:
            continue
        ev = event_at(b, t, prev, params)
        if ev is None:
            continue
        entry = float(b.o[t + 1]) if t + 1 < n else float(b.c[t])
        plan = trade_plan(b, ev, entry, params)
        recent = {
            "date": str(b.dates[t]),
            "bars_ago": n - 1 - t,
            "event": ev.kind,
            "line_broken": ev.side,
            "trade_direction": ev.direction,
            "pattern": prev.kind,
            "pattern_name": PLAIN_NAMES[prev.kind],
            "line_value": round(ev.line_value, 2),
            "volume_vs_pattern_avg": round(ev.volume_ratio, 2) if ev.volume_ratio is not None else None,
            "entry_basis": "next open" if t + 1 < n else "last close (next open not known yet)",
            "plan": _plan_view(plan) if plan else None,
        }
        if plan:
            f = setup_fields(b, ev, plan, sma50)
            f["market_align"] = market(ev.direction)
            recent["probability"] = _probability_block(model, f, plan, calib, cost_pct)
            log("EVENT", f, plan, recent["probability"], str(b.dates[t]))
            if t + 1 < n:
                res = simulate(b, ev.direction, plan, t + 1, cfg.max_hold)
                recent["status_since"] = "still open" if res["outcome"] == "OPEN" else res["outcome"]
        out["active_pattern_from_before_event"] = describe(b, prev)
        break
    out["recent_event"] = recent

    kind = (recent or {}).get("pattern") or (pat.kind if pat else None)
    out["backtest_stats"] = _saved_stats(saved, kind) if kind else None
    if kind and out["backtest_stats"] is None:
        out["backtest_note"] = "No saved backtest yet. Run run_triangle_backtest to see how this pattern has done."
    if recent or pat:
        out["signals_log"] = str(SIGNALS_LOG)

    if recent:
        pr = recent.get("probability") or {}
        out["why_now"] = "{} {} on {} ({} the {} line at {}){}.".format(
            recent["pattern_name"], "breakout" if recent["event"] == BREAKOUT else "sweep-and-reclaim",
            recent["date"], "closed through" if recent["event"] == BREAKOUT else "wick poked through and closed back inside",
            recent["line_broken"].lower(), recent["line_value"],
            "; historical band P(target) {}%, mean net {:+.2f}R".format(pr["p_target"], pr["expected_r"]) if pr.get("p_target") is not None else "")
    elif pat:
        d = out["active_pattern"]
        out["why_now"] = "{} forming for {} bars; break above {} or below {} on the next bar.".format(
            d["pattern_name"], d["bars_in_pattern"], d["upper_line_next_bar"], d["lower_line_next_bar"])
    else:
        out["why_now"] = "No triangle-family pattern on the daily chart right now."
    return out


# ══════════════════════════════════════════════════════════════
#  CLI
# ══════════════════════════════════════════════════════════════

def main(argv: Optional[Iterable[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Backtest triangle-family patterns on NSE daily data.")
    ap.add_argument("--universe", default="ALL", help="ALL, NIFTY50, or a comma list of NSE symbols")
    ap.add_argument("--years", type=int, default=5)
    ap.add_argument("--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1))
    ap.add_argument("--refresh", action="store_true", help="re-download even if the cache is fresh")
    ap.add_argument("--no-lessons", action="store_true")
    ap.add_argument("--no-report", action="store_true")
    a = ap.parse_args(list(argv) if argv is not None else None)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    res = run_backtest(a.universe, a.years, workers=a.workers, refresh=a.refresh,
                       save_lessons=not a.no_lessons, save_report=not a.no_report)
    m = res["meta"]
    print("Symbols {} asked, {} with data, {} traded | pattern trades {} | baseline trades {} | data {}s, test {}s".format(
        m["symbols_requested"], m["symbols_with_data"], m["symbols_with_trades"], m["pattern_trades"],
        m["baseline_trades"], m["seconds_data"], m["seconds_backtest"]))
    for strat, b in res.get("baseline", {}).items():
        if b.get("n"):
            print("BASELINE {:14s} n={:5d} win={:5.1f}% avgR={:+.3f} [{:+.3f},{:+.3f}]".format(
                strat, b["n"], b["win_rate"], b["avg_r"], b["ci_low"], b["ci_high"]))
    for g in res.get("groups", []):
        if g.get("n"):
            print("{:14s} {:14s} n={:5d} win={:5.1f}% avgR={:+.3f} [{:+.3f},{:+.3f}] vsBase={:+.3f} {}".format(
                g["pattern"], g["strategy"], g["n"], g["win_rate"], g["avg_r"],
                g["ci_low"] if g["ci_low"] is not None else float("nan"),
                g["ci_high"] if g["ci_high"] is not None else float("nan"),
                g["vs_baseline"] or 0.0, g["verdict"]))
        else:
            print("{:14s} {:14s} n=0".format(g["pattern"], g["strategy"]))
    for e in res.get("edges", []):
        print("EDGE  {} {} {}={} n={} avgR={:+.3f} [{:+.3f},{:+.3f}]".format(
            e["pattern"], e["strategy"], e["filter"], e["value"], e["n"], e["avg_r"], e["ci_low"], e["ci_high"]))
    pr = res.get("probability") or {}
    if pr:
        print("PROBABILITY  scored by model {} (from {}), by prior {} | Brier {} vs no-skill {}".format(
            pr["trades_scored_by_model"], pr["first_model_month"], pr["trades_scored_by_prior"],
            pr.get("brier"), pr.get("brier_no_skill")))
        for c in pr["calibration"]:
            print("  band {:>7s} n={:5d} predicted {:5.1f}% actual {:5.1f}% avgR {:+.3f}".format(
                c["band"], c["n"], c["predicted"], c["actual"], c["avg_r"]))
        for name in ("ev_positive", "ev_not_positive"):
            st = pr[name]
            if st.get("n"):
                print("  {:16s} n={:5d} win={:5.1f}% avgR={:+.3f} [{:+.3f},{:+.3f}]".format(
                    name, st["n"], st["win_rate"], st["avg_r"], st["ci_low"], st["ci_high"]))
        for g in res.get("groups", []):
            f = g.get("ev_filter") or {}
            if f.get("n"):
                print("  EV>0 {:14s} {:14s} n={:5d} win={:5.1f}% avgR={:+.3f} [{},{}] {}".format(
                    g["pattern"], g["strategy"], f["n"], f["win_rate"], f["avg_r"], f["ci_low"], f["ci_high"],
                    f["verdict"]))
    print("Trade log:", res.get("meta", {}).get("trade_log"))
    print("Report:", res.get("report"))
    print("Lessons:", res.get("lessons"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
