"""Tests for tools/patterns.py and tools/triangle_backtest.py on synthetic price series."""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools import patterns as P  # noqa: E402
from tools import triangle_backtest as TB  # noqa: E402


# ── Synthetic series builders ─────────────────────────────────────────────────

def _frame(closes, wick=0.2, volume=None):
    closes = np.asarray(closes, dtype=float)
    prev = np.concatenate(([closes[0]], closes[:-1]))
    opens = (prev + closes) / 2   # halfway open: no two neighbouring bars share an exact low or high
    highs = np.maximum(opens, closes) + wick
    lows = np.minimum(opens, closes) - wick
    vol = np.full(len(closes), 1e6) if volume is None else np.asarray(volume, dtype=float)
    idx = pd.bdate_range("2022-01-03", periods=len(closes))
    return pd.DataFrame({"Open": opens, "High": highs, "Low": lows, "Close": closes, "Volume": vol}, index=idx)


def _zigzag(upper, lower, n, period=8):
    """Closes bouncing between two lines: trough on the lower line at phase 0, peak on the upper at half period."""
    out = []
    for i in range(n):
        phase = (i % period) / period
        w = 1 - abs(2 * phase - 1)
        out.append(lower(i) + w * (upper(i) - lower(i)))
    return out


def _with_leadin(pattern_closes, lead=30, step=-0.3):
    """A monotonic ramp into the pattern so it has history (and no swings of its own)."""
    first = pattern_closes[0]
    ramp = [first - step * (lead - k) for k in range(lead)]
    return ramp + list(pattern_closes)


def _lin(a, b, n):
    return lambda i: a + (b - a) * i / (n - 1)


N = 64
SHAPES = {
    "ASCENDING": (_lin(110, 110, N), _lin(90, 106, N)),
    "DESCENDING": (_lin(110, 94, N), _lin(90, 90, N)),
    "SYMMETRICAL": (_lin(110, 102, N), _lin(90, 98, N)),
    "RISING_WEDGE": (_lin(100, 120, N), _lin(80, 116, N)),
    "FALLING_WEDGE": (_lin(120, 84, N), _lin(100, 80, N)),
    "BROADENING": (_lin(105, 115, N), _lin(95, 85, N)),
}


def _shape_frame(name):
    up, lo = SHAPES[name]
    return _frame(_with_leadin(_zigzag(up, lo, N)))


# ── Classification ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", list(SHAPES))
def test_each_shape_is_classified(name):
    df = _shape_frame(name)
    b = P.make_bars(df)
    pat = P.detect_at(b, b.n - 2)
    assert pat is not None, name
    assert pat.kind == name


def test_pennant_after_flagpole():
    pole = list(np.linspace(60, 100, 12))
    up, lo = _lin(101, 97, 20), _lin(93, 96, 20)
    closes = [60.0 - 0.2 * (30 - k) for k in range(30)] + pole + _zigzag(up, lo, 20, period=6)
    b = P.make_bars(_frame(closes))
    pat = P.detect_at(b, b.n - 1)
    assert pat is not None
    assert pat.kind == "PENNANT"
    assert pat.pole_dir == 1
    assert pat.expected_dir == 1


def test_random_walk_rarely_matches_every_bar():
    rng = np.random.default_rng(7)
    closes = 100 + np.cumsum(rng.normal(0, 1, 400))
    b = P.make_bars(_frame(closes, wick=0.5))
    hits = sum(P.detect_at(b, t) is not None for t in range(60, b.n))
    assert hits < (b.n - 60)


# ── No lookahead ──────────────────────────────────────────────────────────────

def test_detector_ignores_future_bars():
    rng = np.random.default_rng(11)
    closes = list(_zigzag(*SHAPES["SYMMETRICAL"], N)) + list(100 + np.cumsum(rng.normal(0, 1, 120)))
    df = _frame(_with_leadin(closes))
    full = P.make_bars(df)
    for t in range(40, len(df) - 5, 3):
        cut = P.make_bars(df.iloc[:t + 1])
        a, b = P.detect_at(full, t), P.detect_at(cut, t)
        assert (a is None) == (b is None), t
        if a is not None:
            assert (a.kind, a.start, a.up_pivots, a.lo_pivots) == (b.kind, b.start, b.up_pivots, b.lo_pivots)


# ── Events ────────────────────────────────────────────────────────────────────

def _ascending_then(last_close, last_high=None, last_low=None):
    df = _shape_frame("ASCENDING")
    b0 = P.make_bars(df)
    pat = P.detect_at(b0, b0.n - 1)
    assert pat is not None and pat.kind == "ASCENDING"
    prev_close = float(df["Close"].iloc[-1])
    nxt = df.index[-1] + pd.offsets.BDay(1)
    row = {"Open": prev_close, "Close": last_close,
           "High": last_high if last_high is not None else max(prev_close, last_close) + 0.2,
           "Low": last_low if last_low is not None else min(prev_close, last_close) - 0.2,
           "Volume": 3e6}
    df2 = pd.concat([df, pd.DataFrame([row], index=[nxt])])
    return P.make_bars(df2), pat


def test_close_above_upper_line_is_breakout_long():
    b, pat = _ascending_then(last_close=115.0)
    ev = P.event_at(b, b.n - 1, pat)
    assert ev is not None
    assert (ev.kind, ev.side, ev.direction) == (P.BREAKOUT, "UPPER", "LONG")
    assert ev.volume_ratio and ev.volume_ratio > 2


def test_wick_above_and_close_back_inside_is_sweep_short():
    b, pat = _ascending_then(last_close=107.0, last_high=113.0)
    ev = P.event_at(b, b.n - 1, pat)
    assert ev is not None
    assert (ev.kind, ev.side, ev.direction) == (P.SWEEP_RECLAIM, "UPPER", "SHORT")


def test_trade_plan_breakout_geometry():
    b, pat = _ascending_then(last_close=115.0)
    ev = P.event_at(b, b.n - 1, pat)
    plan = P.trade_plan(b, ev, entry=115.5)
    assert plan["stop"] < 115.5 < plan["target"]
    measured = ev.line_value + pat.height
    assert plan["target"] == pytest.approx(max(measured, 115.5 + 2 * plan["risk"]))
    assert plan["target_basis"] == ("measured" if measured >= 115.5 + 2 * plan["risk"] else "min_rr")


def test_target_is_never_closer_than_two_r():
    b, pat = _ascending_then(last_close=115.0)
    ev = P.event_at(b, b.n - 1, pat)
    for entry in (115.0, 118.0, 121.0, 124.0):
        plan = P.trade_plan(b, ev, entry=entry)
        if plan:
            assert plan["rr"] >= 2.0 - 1e-9
    sweep_b, sweep_pat = _ascending_then(last_close=107.0, last_high=113.0)
    sev = P.event_at(sweep_b, sweep_b.n - 1, sweep_pat)
    plan = P.trade_plan(sweep_b, sev, entry=107.0)
    assert plan["rr"] >= 2.0 - 1e-9 and plan["target"] < 107.0


# ── Simulation ────────────────────────────────────────────────────────────────

def test_stop_counted_before_target_on_the_same_bar():
    df = _frame([100, 100, 100])
    b = P.make_bars(df)
    b.h[1], b.l[1] = 120.0, 80.0
    res = P.simulate(b, "LONG", {"entry": 100, "stop": 95, "target": 110, "risk": 5, "rr": 2}, 1, 10)
    assert res["outcome"] == "STOP" and res["exit"] == 95


def test_gap_through_stop_fills_at_open():
    df = _frame([100, 100, 100, 100])
    b = P.make_bars(df)
    b.o[2], b.h[2], b.l[2] = 90.0, 91.0, 89.0
    res = P.simulate(b, "LONG", {"entry": 100, "stop": 95, "target": 110, "risk": 5, "rr": 2}, 1, 10)
    assert res["outcome"] == "STOP" and res["exit"] == 90.0


def test_r_multiple_includes_costs():
    plan = {"entry": 100.0, "stop": 95.0, "target": 110.0, "risk": 5.0, "rr": 2.0}
    assert P.r_multiple("LONG", plan, 110.0, 0.0) == pytest.approx(2.0)
    assert P.r_multiple("LONG", plan, 110.0, 0.003) == pytest.approx(2.0 - 0.3 / 5)
    assert P.r_multiple("SHORT", plan, 95.0, 0.0) == pytest.approx(1.0)


# ── Backtest plumbing ─────────────────────────────────────────────────────────

def test_backtest_symbol_produces_pattern_and_baseline_trades():
    rng = np.random.default_rng(3)
    parts = []
    level = 100.0
    for k, name in enumerate(["ASCENDING", "SYMMETRICAL", "FALLING_WEDGE", "DESCENDING"]):
        up, lo = SHAPES[name]
        z = np.array(_zigzag(up, lo, N)) - 100 + level
        parts.extend(z)
        parts.extend(z[-1] + np.cumsum(rng.normal(0.8 if k % 2 == 0 else -0.8, 1, 25)))
        level = parts[-1]
    closes = _with_leadin(parts, lead=80)
    df = _frame(closes, volume=np.full(len(closes), 5e6))
    trades = TB.backtest_symbol(("TEST", df, P.DEFAULT_PARAMS, TB.DEFAULT_CONFIG))
    assert trades, "expected at least one trade"
    kinds = {t["pattern"] for t in trades}
    assert kinds - {TB.BASELINE}, kinds
    for t in trades:
        assert t["entry_date"] > t["signal_date"]
        assert t["outcome"] in ("TARGET", "STOP", "TIMEOUT")


def test_illiquid_stock_is_skipped():
    up, lo = SHAPES["ASCENDING"]
    closes = _with_leadin(list(_zigzag(up, lo, N)) + [115, 118, 121, 124, 127, 130] * 5, lead=80)
    df = _frame(closes, volume=np.full(len(closes), 10.0))   # ~1,000 rupees a day
    assert TB.backtest_symbol(("TINY", df, P.DEFAULT_PARAMS, TB.DEFAULT_CONFIG)) == []


def test_stats_and_verdict():
    rows = [{"r": r, "entry_date": d, "outcome": "TARGET" if r > 0 else "STOP", "rr_planned": 2.0, "bars_held": 5}
            for r, d in zip([2, -1, 2, -1, 2, -1] * 10, pd.bdate_range("2023-01-02", periods=60).strftime("%Y-%m-%d"))]
    s = TB.stats(pd.DataFrame(rows))
    assert s["n"] == 60 and s["win_rate"] == 50.0 and s["avg_r"] == pytest.approx(0.5)
    assert s["ci_low"] < 0.5 < s["ci_high"]
    assert TB.verdict(s, base_avg=0.0, min_trades=30) == "EDGE"
    assert TB.verdict(s, base_avg=0.6, min_trades=30) == "NO EDGE"
    assert TB.verdict({"n": 10, "avg_r": 3.0}, 0.0, 30) == "NOT ENOUGH DATA"


# ── Probability model ─────────────────────────────────────────────────────────

from tools import setup_probability as SP  # noqa: E402


def _fake_trades(n=1600, seed=5):
    """Trades whose chance of reaching the target depends on trend_align: 50% with the trend, 20% against."""
    rng = np.random.default_rng(seed)
    days = pd.bdate_range("2021-01-04", periods=n // 2)
    rows = []
    for i in range(n):
        d = days[i // 2]
        trend = 1 if rng.random() < 0.5 else -1
        won = rng.random() < (0.5 if trend == 1 else 0.2)
        rows.append({
            "symbol": "S{}".format(i % 50), "pattern": P.PATTERNS[i % 7], "strategy": "BREAKOUT",
            "direction": "LONG" if i % 3 else "SHORT", "signal_date": d.strftime("%Y-%m-%d"),
            "entry_date": (d + pd.offsets.BDay(1)).strftime("%Y-%m-%d"),
            "exit_date": (d + pd.offsets.BDay(6)).strftime("%Y-%m-%d"),
            "entry": 100.0, "stop": 95.0, "target": 110.0, "rr_planned": 2.0, "risk_atr": 1.0, "atr_pct": 2.0,
            "trend_align": trend, "market_align": 0, "momentum20": 0.0, "pattern_bars": 30, "progress": 0.7,
            "volume_contracting": True, "volume_ratio": 1.2, "vs_expected": "WITH",
            "outcome": "TARGET" if won else "STOP", "exit": 110.0 if won else 95.0, "r": 2.0 if won else -1.0,
            "bars_held": 5,
        })
    return pd.DataFrame(rows)


def test_model_learns_a_real_effect():
    df = _fake_trades()
    model = SP.fit(SP.feature_matrix(df), (df["outcome"] == "TARGET").to_numpy(dtype=float))
    base = df.iloc[0].to_dict()
    up = SP.predict_one(model, dict(base, trend_align=1))
    down = SP.predict_one(model, dict(base, trend_align=-1))
    assert up == pytest.approx(0.5, abs=0.07)
    assert down == pytest.approx(0.2, abs=0.07)


def test_walk_forward_scores_every_trade_without_lookahead():
    df = _fake_trades()
    scored = SP.walk_forward(df)
    assert scored["prob_target"].notna().all()
    assert set(scored["prob_method"]) <= {"model", "prior"}
    first_month = scored["signal_date"].min()[:7]
    assert (scored.loc[scored["signal_date"].str.startswith(first_month), "prob_method"] == "prior").all()
    assert (scored["prob_method"] == "model").any()

    # Flipping the outcome of every trade that exits on or after month M must not change month M's scores.
    month = sorted(scored.loc[scored["prob_method"] == "model", "signal_date"].str.slice(0, 7).unique())[0]
    flipped = df.copy()
    later = flipped["exit_date"] >= month + "-01"
    flipped.loc[later, "outcome"] = np.where(flipped.loc[later, "outcome"] == "TARGET", "STOP", "TARGET")
    again = SP.walk_forward(flipped)
    in_month = scored["signal_date"].str.startswith(month)
    assert np.allclose(scored.loc[in_month, "prob_target"], again.loc[in_month, "prob_target"])


def test_expected_r_breakeven():
    assert SP.expected_r(1 / 3, 2.0) == pytest.approx(0.0)
    assert SP.expected_r(0.5, 2.0) == pytest.approx(0.5)


def test_trade_log_has_one_line_per_trade(tmp_path, monkeypatch):
    monkeypatch.setattr(TB, "LOG_DIR", tmp_path)
    scored = SP.walk_forward(_fake_trades(n=40))
    path = TB.write_trade_log(scored, {"run_date": "2026-12-02", "years": 5})
    lines = path.read_text(encoding="utf-8").splitlines()
    body = [l for l in lines if not l.startswith("#")]
    assert len(body) == 40
    assert all("P(target)" in l and "EV" in l for l in body)


# ── Swing backtest (trailing stops, no caps) ──────────────────────────────────

from tools import triangle_swing as TS  # noqa: E402


def _path_bars(closes, wick=0.5):
    b = P.make_bars(_frame(closes, wick=wick))
    b.atr[:] = 1.0
    return b


PLAN = {"entry": 100.0, "stop": 98.0, "target": 104.0, "risk": 2.0, "rr": 2.0}


def test_fixed_target_exit():
    b = _path_bars([100, 101, 102, 103, 104.5, 105])
    res = TS.simulate_exit(b, "FIXED_TARGET", PLAN, 1, TS.DEFAULT_SWING)
    assert res["outcome"] == "TARGET" and res["exit"] == 104.0


def test_atr_trail_follows_price_and_has_no_target():
    b = _path_bars([100, 102, 105, 108, 110, 106, 104])
    res = TS.simulate_exit(b, "TRAIL_3ATR", PLAN, 1, TS.DEFAULT_SWING)
    assert res["outcome"] == "TRAIL_STOP"
    assert res["exit"] == pytest.approx(110 - 3.0)       # 3 ATR under the best close
    assert res["best_r"] == pytest.approx(5.0)           # best close 110 = +5R on 2 risk
    tight = TS.simulate_exit(b, "TRAIL_2ATR", PLAN, 1, TS.DEFAULT_SWING)
    assert tight["exit"] == pytest.approx(110 - 2.0)


def test_trail_never_moves_down():
    b = _path_bars([100, 104, 103.5, 103.2, 103.0, 102.9, 101.8])
    res = TS.simulate_exit(b, "TRAIL_2ATR", PLAN, 1, TS.DEFAULT_SWING)
    assert res["outcome"] == "TRAIL_STOP" and res["exit"] == pytest.approx(102.0)


def test_swing_low_trail_uses_confirmed_swings_after_entry():
    closes = [100, 101, 103, 105, 104, 101.5, 103, 106, 108, 109, 107, 105, 103, 101]
    b = _path_bars(closes, wick=0.2)
    res = TS.simulate_exit(b, "TRAIL_SWING_LOW", PLAN, 1, TS.DEFAULT_SWING)
    low_i = int(np.argmin(b.l[4:7])) + 4
    assert res["outcome"] == "TRAIL_STOP"
    assert res["exit"] == pytest.approx(b.l[low_i] - 0.1)


def test_book_takes_every_signal_and_reports_capital():
    days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-01", periods=30)]
    rows = []
    for i in range(6):     # six signals on one day: all are taken
        rows.append({"symbol": "S{}".format(i), "entry_date": days[1], "entry": 100.0, "qty": 400,
                     "TRAIL_3ATR_exit_date": days[10], "TRAIL_3ATR_pnl": 1000.0})
    closes = {r["symbol"]: pd.Series(101.0, index=days) for r in rows}
    book = TS.run_book(pd.DataFrame(rows), "TRAIL_3ATR", closes, days, TS.DEFAULT_SWING)
    assert book["open"].max() == 6
    assert book["deployed"].max() == pytest.approx(6 * 400 * 100.0)
    curve = dict(book["curve"])
    assert curve[days[5]] == pytest.approx(6 * 400 * 1.0)      # marked to market at 101
    assert curve[days[-1]] == pytest.approx(6 * 1000.0)        # realised


def test_walk_forward_waits_for_slow_winners():
    """Slow trades must not be missing from training just because they have not exited yet."""
    df = _fake_trades()
    scored_fast = SP.walk_forward(df)
    scored_safe = SP.walk_forward(df, horizon_days=60)
    first_fast = scored_fast.loc[scored_fast["prob_method"] == "model", "signal_date"].min()
    first_safe = scored_safe.loc[scored_safe["prob_method"] == "model", "signal_date"].min()
    assert first_safe > first_fast
