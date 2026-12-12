"""
tools/patterns.py -- triangle-family chart patterns on daily candles.

Seven shapes, each drawn with one line through the swing highs and one through
the swing lows, and told apart by the slopes of those two lines:

    SYMMETRICAL    highs falling, lows rising           (lines converge)
    ASCENDING      highs flat,    lows rising           (lines converge)
    DESCENDING     highs falling, lows flat             (lines converge)
    PENNANT        a short SYMMETRICAL right after a sharp move (the flagpole)
    RISING_WEDGE   both rising, lows steeper            (lines converge)
    FALLING_WEDGE  both falling, highs steeper          (lines converge)
    BROADENING     highs rising,  lows falling          (lines diverge)

One detector serves the live scan and the backtest. ``detect_at(bars, t)``
reads only bars 0..t and only uses swing points that were already confirmed at
the close of bar t (a swing needs ``pivot_half`` later bars to prove itself),
so a backtest that calls it bar by bar cannot see the future.

Two events are read off a pattern detected at bar t-1, using bar t:

    BREAKOUT       bar t closes outside a line           -> trade the break
    SWEEP_RECLAIM  bar t's wick pokes outside a line but  -> trade the other way
                   the bar closes back inside            (ICT Turtle Soup)

Every slope and tolerance is measured in ATRs so the same settings mean the
same thing on NIFTY at 24,000 and on a 300-rupee stock.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

PATTERNS = (
    "SYMMETRICAL",
    "ASCENDING",
    "DESCENDING",
    "PENNANT",
    "RISING_WEDGE",
    "FALLING_WEDGE",
    "BROADENING",
)
BREAKOUT = "BREAKOUT"
SWEEP_RECLAIM = "SWEEP_RECLAIM"

PLAIN_NAMES = {
    "SYMMETRICAL": "Symmetrical triangle",
    "ASCENDING": "Ascending triangle",
    "DESCENDING": "Descending triangle",
    "PENNANT": "Pennant",
    "RISING_WEDGE": "Rising wedge",
    "FALLING_WEDGE": "Falling wedge",
    "BROADENING": "Broadening (megaphone)",
}


@dataclass(frozen=True)
class Params:
    """Detector settings. Defaults are starting points, not proven values."""

    pivot_half: int = 3            # a swing high is the highest bar of 3 bars each side
    lookback: int = 120            # bars searched for the swings that draw the lines
    max_pivots: int = 4            # most recent swings tried per line
    min_span: int = 10             # a pattern must last at least this many bars
    flat_slope: float = 0.04       # |slope| under this many ATRs per bar counts as flat
    converge_ratio: float = 0.85   # width now <= 85% of width at start -> converging
    diverge_ratio: float = 1.15    # width now >= 115% of width at start -> diverging
    fit_tol_atr: float = 0.6       # every swing used must sit within this of its line
    contain_tol_atr: float = 0.3   # every close since the start must sit inside the lines
    break_buffer_atr: float = 0.1  # a break must clear the line by this much
    pennant_max_span: int = 20     # a pennant is short; longer is an ordinary triangle
    pole_bars: int = 10            # the flagpole is measured over this many bars
    pole_min_atr: float = 4.0      # ...and must cover at least this many ATRs
    atr_period: int = 14
    stop_floor_atr: float = 0.5    # never risk less than this (avoids silly R values)
    min_rr: float = 2.0            # the target is always at least this many times the risk


DEFAULT_PARAMS = Params()


# ══════════════════════════════════════════════════════════════
#  Bars: the arrays every function below reads
# ══════════════════════════════════════════════════════════════

@dataclass
class Bars:
    """One ticker's daily candles as numpy arrays, with ATR and swing flags precomputed.

    The swing flag at bar i looks at bars i-half..i+half, so it is only usable
    from bar i+half onward. ``detect_at`` enforces that.
    """

    dates: np.ndarray
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    v: np.ndarray
    atr: np.ndarray
    ph_idx: np.ndarray   # indices of swing highs, ascending
    pl_idx: np.ndarray   # indices of swing lows, ascending

    @property
    def n(self) -> int:
        return len(self.c)


def _atr(h: np.ndarray, l: np.ndarray, c: np.ndarray, period: int) -> np.ndarray:
    prev = np.concatenate(([c[0]], c[:-1]))
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev), np.abs(l - prev)))
    return pd.Series(tr).ewm(alpha=1.0 / period, adjust=False).mean().to_numpy()


def _pivots(x: np.ndarray, half: int, high: bool) -> np.ndarray:
    """Swing points: strictly beyond the bars to the left, at least equal to the bars to the right.

    The asymmetry keeps one pivot per run of equal values.
    """
    n = len(x)
    out = []
    for i in range(half, n - half):
        left = x[i - half:i]
        right = x[i + 1:i + half + 1]
        if high:
            if x[i] > left.max() and x[i] >= right.max():
                out.append(i)
        else:
            if x[i] < left.min() and x[i] <= right.min():
                out.append(i)
    return np.asarray(out, dtype=int)


def make_bars(df: pd.DataFrame, params: Params = DEFAULT_PARAMS) -> Bars:
    """Build Bars from a frame with Open/High/Low/Close/Volume columns and a date index."""
    o = df["Open"].to_numpy(dtype=float)
    h = df["High"].to_numpy(dtype=float)
    l = df["Low"].to_numpy(dtype=float)
    c = df["Close"].to_numpy(dtype=float)
    v = df["Volume"].to_numpy(dtype=float) if "Volume" in df else np.zeros(len(c))
    return Bars(
        dates=np.asarray(pd.DatetimeIndex(df.index).strftime("%Y-%m-%d")),
        o=o, h=h, l=l, c=c, v=np.nan_to_num(v),
        atr=_atr(h, l, c, params.atr_period),
        ph_idx=_pivots(h, params.pivot_half, True),
        pl_idx=_pivots(l, params.pivot_half, False),
    )


# ══════════════════════════════════════════════════════════════
#  Pattern
# ══════════════════════════════════════════════════════════════

@dataclass
class Pattern:
    kind: str
    start: int                 # first bar of the pattern (earliest swing used)
    end: int                   # bar the pattern was read at
    up_slope: float            # price per bar
    up_icpt: float
    lo_slope: float
    lo_icpt: float
    up_pivots: List[int]
    lo_pivots: List[int]
    atr: float
    width_start: float
    width_now: float
    apex: Optional[float]      # bar index where the lines meet (converging shapes only)
    volume_contracting: Optional[bool]
    pole_dir: int = 0          # +1 / -1 for a pennant's flagpole, else 0
    pole_len: float = 0.0
    prior_trend: int = 0       # +1 / -1: direction of the 20 bars before the pattern

    def upper(self, x: float) -> float:
        return self.up_slope * x + self.up_icpt

    def lower(self, x: float) -> float:
        return self.lo_slope * x + self.lo_icpt

    @property
    def span(self) -> int:
        return self.end - self.start

    @property
    def progress(self) -> Optional[float]:
        """How far along to the apex the pattern was when read: 0 = start, 1 = apex."""
        if self.apex is None or self.apex <= self.start:
            return None
        return (self.end - self.start) / (self.apex - self.start)

    @property
    def height(self) -> float:
        """Measured-move height: flagpole for a pennant, widest part otherwise."""
        if self.kind == "PENNANT":
            return self.pole_len
        return max(self.width_start, self.width_now)

    @property
    def expected_dir(self) -> int:
        """Direction the textbooks expect the break: +1 up, -1 down, 0 no view."""
        return {
            "ASCENDING": 1,
            "DESCENDING": -1,
            "RISING_WEDGE": -1,
            "FALLING_WEDGE": 1,
            "PENNANT": self.pole_dir,
            "SYMMETRICAL": self.prior_trend,
        }.get(self.kind, 0)

    @property
    def key_upper(self) -> int:
        return self.up_pivots[-1]

    @property
    def key_lower(self) -> int:
        return self.lo_pivots[-1]


def _fit(xs: np.ndarray, ys: np.ndarray) -> tuple:
    """Least-squares line. Returns (slope, intercept, max absolute residual)."""
    xm = xs.mean()
    ym = ys.mean()
    dx = xs - xm
    denom = float((dx * dx).sum())
    slope = float((dx * (ys - ym)).sum() / denom) if denom > 0 else 0.0
    icpt = float(ym - slope * xm)
    resid = float(np.abs(ys - (slope * xs + icpt)).max())
    return slope, icpt, resid


def _best_line(idx: np.ndarray, prices: np.ndarray, tol: float, max_k: int) -> Optional[tuple]:
    """Fit the most recent k swings, k from max_k down to 2; keep the largest k that fits."""
    for k in range(min(max_k, len(idx)), 1, -1):
        xs = idx[-k:].astype(float)
        slope, icpt, resid = _fit(xs, prices[idx[-k:]])
        if resid <= tol:
            return slope, icpt, idx[-k:]
    return None


def _classify(su: float, sl: float, ratio: float, p: Params) -> Optional[str]:
    fu = abs(su) < p.flat_slope
    fl = abs(sl) < p.flat_slope
    if ratio <= p.converge_ratio:
        if fu and fl:
            return None
        if fu:
            return "ASCENDING" if sl > 0 else None
        if fl:
            return "DESCENDING" if su < 0 else None
        if su < 0 < sl:
            return "SYMMETRICAL"
        if su > 0 and sl > 0:
            return "RISING_WEDGE"
        if su < 0 and sl < 0:
            return "FALLING_WEDGE"
        return None
    if ratio >= p.diverge_ratio:
        # Widening already proves the lines move apart. Do not require a non-flat
        # slope: ATR grows with the swings, so both slopes can read as flat in ATRs.
        if su > -p.flat_slope and sl < p.flat_slope:
            return "BROADENING"
    return None


def detect_at(b: Bars, t: int, p: Params = DEFAULT_PARAMS) -> Optional[Pattern]:
    """The pattern visible at the close of bar t, or None. Reads bars 0..t only."""
    if t < p.min_span + p.pivot_half or t >= b.n:
        return None
    atr = float(b.atr[t])
    if not np.isfinite(atr) or atr <= 0:
        return None

    last_ok = t - p.pivot_half          # swings after this are not confirmed yet
    first_ok = max(0, t - p.lookback)
    hi = b.ph_idx[(b.ph_idx >= first_ok) & (b.ph_idx <= last_ok)]
    lo = b.pl_idx[(b.pl_idx >= first_ok) & (b.pl_idx <= last_ok)]
    if len(hi) < 2 or len(lo) < 2:
        return None

    tol = p.fit_tol_atr * atr
    up = _best_line(hi, b.h, tol, p.max_pivots)
    dn = _best_line(lo, b.l, tol, p.max_pivots)
    if up is None or dn is None:
        return None
    mu, bu, hi_used = up
    ml, bl, lo_used = dn

    # The swings on the two lines must interleave, not sit in separate eras.
    if max(hi_used[0], lo_used[0]) >= min(hi_used[-1], lo_used[-1]):
        return None

    start = int(min(hi_used[0], lo_used[0]))
    if t - start < p.min_span:
        return None

    w0 = (mu * start + bu) - (ml * start + bl)
    wt = (mu * t + bu) - (ml * t + bl)
    if w0 <= 0 or wt <= 0:
        return None

    # Every close from the start up to t must sit inside the lines.
    xs = np.arange(start, t + 1, dtype=float)
    ctol = p.contain_tol_atr * atr
    closes = b.c[start:t + 1]
    if np.any(closes > mu * xs + bu + ctol) or np.any(closes < ml * xs + bl - ctol):
        return None

    kind = _classify(mu / atr, ml / atr, wt / w0, p)
    if kind is None:
        return None

    apex = None
    if mu != ml and kind != "BROADENING":
        apex = (bl - bu) / (mu - ml)

    vol_contracting = None
    vols = b.v[start:t + 1]
    if len(vols) >= 4 and vols.sum() > 0:
        mid = len(vols) // 2
        vol_contracting = bool(vols[mid:].mean() < vols[:mid].mean())

    prior_trend = 0
    if start >= 20:
        prior_trend = 1 if b.c[start] > b.c[start - 20] else -1

    pole_dir, pole_len = 0, 0.0
    if kind == "SYMMETRICAL" and t - start <= p.pennant_max_span and start >= p.pole_bars:
        move = float(b.c[start] - b.c[start - p.pole_bars])
        if abs(move) >= p.pole_min_atr * atr:
            kind = "PENNANT"
            pole_dir = 1 if move > 0 else -1
            pole_len = abs(move)

    return Pattern(
        kind=kind, start=start, end=t,
        up_slope=mu, up_icpt=bu, lo_slope=ml, lo_icpt=bl,
        up_pivots=[int(i) for i in hi_used], lo_pivots=[int(i) for i in lo_used],
        atr=atr, width_start=float(w0), width_now=float(wt), apex=apex,
        volume_contracting=vol_contracting,
        pole_dir=pole_dir, pole_len=pole_len, prior_trend=prior_trend,
    )


# ══════════════════════════════════════════════════════════════
#  Events and trade plans
# ══════════════════════════════════════════════════════════════

@dataclass
class Event:
    kind: str                  # BREAKOUT or SWEEP_RECLAIM
    side: str                  # "UPPER" or "LOWER": the line that was broken or swept
    direction: str             # LONG or SHORT: the trade it implies
    bar: int                   # the bar that broke or swept
    line_value: float          # the line's value at that bar
    volume_ratio: Optional[float]  # breakout bar volume / pattern average volume
    pattern: Pattern = field(repr=False)


def event_at(b: Bars, t: int, pat: Pattern, p: Params = DEFAULT_PARAMS) -> Optional[Event]:
    """Did bar t break or sweep the pattern read at bar t-1?"""
    if t != pat.end + 1 or t >= b.n:
        return None
    upper = pat.upper(t)
    lower = pat.lower(t)
    if upper <= lower:          # lines already crossed: the pattern ran out of room
        return None
    buf = p.break_buffer_atr * pat.atr
    hi, lo, cl = b.h[t], b.l[t], b.c[t]

    vols = b.v[pat.start:pat.end + 1]
    vol_ratio = float(b.v[t] / vols.mean()) if vols.sum() > 0 else None

    if cl > upper + buf:
        return Event(BREAKOUT, "UPPER", "LONG", t, upper, vol_ratio, pat)
    if cl < lower - buf:
        return Event(BREAKOUT, "LOWER", "SHORT", t, lower, vol_ratio, pat)
    poke_up = hi > upper + buf and cl <= upper
    poke_dn = lo < lower - buf and cl >= lower
    if poke_up and not poke_dn:
        return Event(SWEEP_RECLAIM, "UPPER", "SHORT", t, upper, vol_ratio, pat)
    if poke_dn and not poke_up:
        return Event(SWEEP_RECLAIM, "LOWER", "LONG", t, lower, vol_ratio, pat)
    return None


def trade_plan(b: Bars, ev: Event, entry: float, p: Params = DEFAULT_PARAMS) -> Optional[Dict[str, float]]:
    """Stop and target for an event, given the entry price. None if the geometry is broken.

    BREAKOUT       stop at the last swing on the other side of the pattern,
                   target = breakout line + measured-move height.
    SWEEP_RECLAIM  stop just beyond the sweep wick, target = the far line.

    If that target is closer than ``min_rr`` times the risk, it is pushed out to
    exactly ``min_rr`` R (``target_basis`` says which one was used).
    """
    pat = ev.pattern
    t = ev.bar
    buf = p.break_buffer_atr * pat.atr
    floor = p.stop_floor_atr * pat.atr
    long = ev.direction == "LONG"

    if ev.kind == BREAKOUT:
        if long:
            stop = float(b.l[pat.key_lower])
            target = ev.line_value + pat.height
        else:
            stop = float(b.h[pat.key_upper])
            target = ev.line_value - pat.height
    else:
        if long:
            stop = float(b.l[t]) - buf
            target = pat.upper(t)
        else:
            stop = float(b.h[t]) + buf
            target = pat.lower(t)

    basis = "measured"
    if long:
        stop = min(stop, entry - floor)
        if not stop < entry:
            return None
        risk = entry - stop
        if target < entry + p.min_rr * risk:
            target, basis = entry + p.min_rr * risk, "min_rr"
        reward = target - entry
    else:
        stop = max(stop, entry + floor)
        if not entry < stop:
            return None
        risk = stop - entry
        if target > entry - p.min_rr * risk:
            target, basis = entry - p.min_rr * risk, "min_rr"
        reward = entry - target
    return {"entry": float(entry), "stop": float(stop), "target": float(target),
            "risk": float(risk), "rr": float(reward / risk), "target_basis": basis}


def simulate(b: Bars, direction: str, plan: Dict[str, float], start: int, max_hold: int) -> Dict[str, Any]:
    """Walk forward from bar `start` (the entry bar). Stop is checked before target on
    every bar, and a gap through either level fills at the open. Returns exit info;
    outcome OPEN when the data ends before the trade does."""
    entry, stop, target = plan["entry"], plan["stop"], plan["target"]
    long = direction == "LONG"
    last = min(start + max_hold, b.n)
    for k in range(start, last):
        o, h, l = b.o[k], b.h[k], b.l[k]
        if long:
            if k > start and o <= stop:
                return {"outcome": "STOP", "exit": float(o), "exit_bar": k}
            if l <= stop:
                return {"outcome": "STOP", "exit": float(stop), "exit_bar": k}
            if k > start and o >= target:
                return {"outcome": "TARGET", "exit": float(o), "exit_bar": k}
            if h >= target:
                return {"outcome": "TARGET", "exit": float(target), "exit_bar": k}
        else:
            if k > start and o >= stop:
                return {"outcome": "STOP", "exit": float(o), "exit_bar": k}
            if h >= stop:
                return {"outcome": "STOP", "exit": float(stop), "exit_bar": k}
            if k > start and o <= target:
                return {"outcome": "TARGET", "exit": float(o), "exit_bar": k}
            if l <= target:
                return {"outcome": "TARGET", "exit": float(target), "exit_bar": k}
    if last - start < max_hold:
        return {"outcome": "OPEN", "exit": None, "exit_bar": None}
    return {"outcome": "TIMEOUT", "exit": float(b.c[last - 1]), "exit_bar": last - 1}


def r_multiple(direction: str, plan: Dict[str, float], exit_price: float, cost_pct: float) -> float:
    """Result in units of risk, after a round-trip cost given as a fraction of the entry price."""
    move = exit_price - plan["entry"] if direction == "LONG" else plan["entry"] - exit_price
    return (move - plan["entry"] * cost_pct) / plan["risk"]


# ══════════════════════════════════════════════════════════════
#  Description helpers for the live scan
# ══════════════════════════════════════════════════════════════

def describe(b: Bars, pat: Pattern) -> Dict[str, Any]:
    """A JSON-ready view of a pattern read at its last bar."""
    t = pat.end
    nxt = t + 1
    prog = pat.progress
    out: Dict[str, Any] = {
        "pattern": pat.kind,
        "pattern_name": PLAIN_NAMES[pat.kind],
        "start_date": str(b.dates[pat.start]),
        "bars_in_pattern": pat.span + 1,
        "touches_upper": len(pat.up_pivots),
        "touches_lower": len(pat.lo_pivots),
        "upper_swings": [{"date": str(b.dates[i]), "high": round(float(b.h[i]), 2)} for i in pat.up_pivots],
        "lower_swings": [{"date": str(b.dates[i]), "low": round(float(b.l[i]), 2)} for i in pat.lo_pivots],
        "upper_line_today": round(pat.upper(t), 2),
        "lower_line_today": round(pat.lower(t), 2),
        "upper_line_next_bar": round(pat.upper(nxt), 2),
        "lower_line_next_bar": round(pat.lower(nxt), 2),
        "upper_slope_atr_per_bar": round(pat.up_slope / pat.atr, 4),
        "lower_slope_atr_per_bar": round(pat.lo_slope / pat.atr, 4),
        "width_start": round(pat.width_start, 2),
        "width_now": round(pat.width_now, 2),
        "atr": round(pat.atr, 2),
        "volume_contracting": pat.volume_contracting,
        "apex_bars_ahead": round(pat.apex - t, 1) if pat.apex is not None else None,
        "progress_to_apex_pct": round(prog * 100, 1) if prog is not None else None,
        "expected_break": {1: "UP", -1: "DOWN"}.get(pat.expected_dir, "EITHER"),
        "measured_target_up": round(pat.upper(nxt) + pat.height, 2),
        "measured_target_down": round(pat.lower(nxt) - pat.height, 2),
    }
    if pat.kind == "PENNANT":
        out["flagpole"] = {"direction": "UP" if pat.pole_dir > 0 else "DOWN", "length": round(pat.pole_len, 2)}
    if prog is not None:
        if prog < 0.5:
            out["timing_note"] = "Early: less than halfway to the apex."
        elif prog <= 0.75:
            out["timing_note"] = "Entering the usual breakout zone (about two-thirds to three-quarters of the way to the apex)."
        elif prog <= 1.0:
            out["timing_note"] = "Late: close to the apex, where breakouts tend to be weaker."
    return out
