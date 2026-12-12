"""
tools/setup_probability.py -- probability that a triangle setup reaches its target.

The probability is P(target is hit before the stop, within the holding limit).
It comes from a logistic regression on past setups, using only facts known on
the signal day (pattern, entry rule, direction, risk-to-reward, stop distance,
volatility, volume, trend, market trend, ...).

In the backtest the model is refit at the start of every month and only then
scores the month's trades. It trains on signals old enough that their whole
holding window had ended before that month began (``horizon_days``), whether
they won or lost. Training on "trades that have exited" alone would be biased:
stop-outs exit fast and long winners exit late, so recent history would be
mostly losers and the model would learn that far targets are never reached. Until at least ``MIN_TRAIN`` trades have
closed, a smoothed win rate of the same pattern and entry rule is used instead
(``prob_method = "prior"``).

Expected value is approximated as  EV = p x RR - (1 - p) x 1, in R. It ignores
trades that end on the time limit, so it is a rough guide, not a promise.
A setup is only worth taking when EV > 0, which needs p > 1 / (1 + RR):
33% for a 1:2 trade, 25% for 1:3.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from tools.patterns import PATTERNS

MIN_TRAIN = 500        # closed trades needed before the model replaces the prior
L2 = 1.0               # ridge penalty on the standardized weights
PRIOR_STRENGTH = 20.0  # pseudo-trades pulling a small group's win rate toward the overall rate

CONTINUOUS = ["log_rr", "risk_atr", "atr_pct", "log_volume_ratio", "progress", "log_pattern_bars", "momentum20"]
BINARY = ["is_sweep", "is_long", "with_expected", "against_expected", "volume_contracting",
          "trend_align", "market_align"]
CATEGORIES = ["pat_" + p for p in PATTERNS]
FEATURES = CONTINUOUS + BINARY + CATEGORIES


def _num(x: Any, default: float = 0.0) -> float:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return v if math.isfinite(v) else default


def feature_row(rec: Dict[str, Any]) -> Dict[str, float]:
    """The model inputs for one setup, from a trade record or a live setup dict."""
    rr = max(_num(rec.get("rr_planned"), 2.0), 0.05)
    vr = _num(rec.get("volume_ratio"), 1.0) or 1.0
    vc = rec.get("volume_contracting")
    row = {
        "log_rr": math.log(rr),
        "risk_atr": min(max(_num(rec.get("risk_atr"), 1.0), 0.0), 10.0),
        "atr_pct": min(max(_num(rec.get("atr_pct"), 2.0), 0.0), 20.0),
        "log_volume_ratio": math.log(min(max(vr, 0.05), 20.0)),
        "progress": min(max(_num(rec.get("progress"), 1.0), 0.0), 1.5),
        "log_pattern_bars": math.log(max(_num(rec.get("pattern_bars"), 20.0), 1.0)),
        "momentum20": max(-10.0, min(10.0, _num(rec.get("momentum20"), 0.0))),
        "is_sweep": 1.0 if rec.get("strategy") == "SWEEP_RECLAIM" else 0.0,
        "is_long": 1.0 if rec.get("direction") == "LONG" else 0.0,
        "with_expected": 1.0 if rec.get("vs_expected") == "WITH" else 0.0,
        "against_expected": 1.0 if rec.get("vs_expected") == "AGAINST" else 0.0,
        "volume_contracting": 1.0 if (vc is True or vc == 1 or vc == "True") else 0.0,
        "trend_align": _num(rec.get("trend_align"), 0.0),
        "market_align": _num(rec.get("market_align"), 0.0),
    }
    for p in PATTERNS:
        row["pat_" + p] = 1.0 if rec.get("pattern") == p else 0.0
    return row


def feature_matrix(df: pd.DataFrame) -> np.ndarray:
    rows = [feature_row(r) for r in df.to_dict("records")]
    return np.array([[r[f] for f in FEATURES] for r in rows], dtype=float)


# ══════════════════════════════════════════════════════════════
#  Logistic regression (Newton steps, ridge penalty), numpy only
# ══════════════════════════════════════════════════════════════

def _sigmoid(z: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


def fit(X: np.ndarray, y: np.ndarray, l2: float = L2, iters: int = 30) -> Dict[str, Any]:
    """Fit on raw features; standardization is stored in the model so predict() can repeat it."""
    mean = X.mean(axis=0)
    std = X.std(axis=0)
    std[std < 1e-9] = 1.0
    Z = (X - mean) / std
    n, d = Z.shape
    Zb = np.hstack([np.ones((n, 1)), Z])
    w = np.zeros(d + 1)
    base = float(np.clip(y.mean(), 1e-3, 1 - 1e-3))
    w[0] = math.log(base / (1 - base))
    reg = l2 * np.eye(d + 1)
    reg[0, 0] = 0.0
    for _ in range(iters):
        p = _sigmoid(Zb @ w)
        g = Zb.T @ (p - y) + reg @ w
        H = (Zb * (p * (1 - p))[:, None]).T @ Zb + reg
        step = np.linalg.solve(H, g)
        w -= step
        if float(np.abs(step).max()) < 1e-7:
            break
    return {"features": list(FEATURES), "mean": mean.tolist(), "std": std.tolist(),
            "intercept": float(w[0]), "weights": w[1:].tolist(), "n_train": int(n),
            "train_target_rate": round(float(y.mean()), 4)}


def predict(model: Dict[str, Any], X: np.ndarray) -> np.ndarray:
    Z = (X - np.asarray(model["mean"])) / np.asarray(model["std"])
    return _sigmoid(Z @ np.asarray(model["weights"]) + model["intercept"])


def predict_one(model: Dict[str, Any], rec: Dict[str, Any]) -> float:
    row = feature_row(rec)
    X = np.array([[row[f] for f in model["features"]]], dtype=float)
    return float(predict(model, X)[0])


def top_drivers(model: Dict[str, Any], k: int = 6) -> List[Dict[str, Any]]:
    """Largest weights on the standardized scale: which inputs move the probability most."""
    pairs = sorted(zip(model["features"], model["weights"]), key=lambda fw: -abs(fw[1]))[:k]
    return [{"feature": f, "weight": round(w, 3), "effect": "raises" if w > 0 else "lowers"} for f, w in pairs]


def expected_r(p: float, rr: float) -> float:
    return p * rr - (1.0 - p)


# ══════════════════════════════════════════════════════════════
#  Walk-forward scoring for the backtest
# ══════════════════════════════════════════════════════════════

def walk_forward(trades: pd.DataFrame, horizon_days: int = 0) -> pd.DataFrame:
    """Add prob_target, prob_method and ev_r to every trade, month by month, without lookahead.

    A trade trains the model for month M only if it exited before M began AND its
    signal is more than ``horizon_days`` calendar days before M (so every trade from
    that signal date has finished, winners included). Use about 1.5 x the holding
    limit in trading days.
    """
    df = trades.copy().reset_index(drop=True)
    df["won"] = (df["outcome"] == "TARGET").astype(float)
    df["month"] = df["signal_date"].str.slice(0, 7)
    X_all = feature_matrix(df)
    prob = np.full(len(df), np.nan)
    method = np.array([""] * len(df), dtype=object)

    for month in sorted(df["month"].unique()):
        rows = np.where(df["month"].to_numpy() == month)[0]
        start = month + "-01"
        cutoff = (pd.Timestamp(start) - pd.Timedelta(days=horizon_days)).strftime("%Y-%m-%d")
        train = np.where((df["exit_date"].to_numpy() < start) & (df["signal_date"].to_numpy() < cutoff))[0]
        y = df["won"].to_numpy()[train]
        if len(train) >= MIN_TRAIN and 0 < y.sum() < len(y):
            model = fit(X_all[train], y)
            prob[rows] = predict(model, X_all[rows])
            method[rows] = "model"
            continue
        # Not enough history yet: smoothed win rate of the same pattern and entry rule.
        tr = df.iloc[train]
        overall = float(y.mean()) if len(y) else None
        for i in rows:
            rec = df.iloc[i]
            base = overall if overall is not None else 1.0 / (1.0 + float(rec["rr_planned"]))
            same = tr[(tr["pattern"] == rec["pattern"]) & (tr["strategy"] == rec["strategy"])]
            wins = float(same["won"].sum())
            prob[i] = (wins + PRIOR_STRENGTH * base) / (len(same) + PRIOR_STRENGTH)
            method[i] = "prior"

    df["prob_target"] = np.round(prob, 4)
    df["prob_method"] = method
    df["ev_r"] = np.round(df["prob_target"] * df["rr_planned"] - (1 - df["prob_target"]), 3)
    return df.drop(columns=["won", "month"])


def calibration(df: pd.DataFrame, edges=(0, .05, .1, .15, .2, .25, .3, .35, .4, .45, .5, 1.01)) -> List[Dict[str, Any]]:
    """Predicted vs actual target rate per probability band (model-scored trades only)."""
    m = df[df["prob_method"] == "model"]
    out = []
    for lo, hi in zip(edges[:-1], edges[1:]):
        g = m[(m["prob_target"] >= lo) & (m["prob_target"] < hi)]
        if len(g) == 0:
            continue
        out.append({
            "band": "{:.0f}-{:.0f}%".format(lo * 100, min(hi, 1.0) * 100),
            "n": int(len(g)),
            "predicted": round(float(g["prob_target"].mean()) * 100, 1),
            "actual": round(float((g["outcome"] == "TARGET").mean()) * 100, 1),
            "avg_r": round(float(g["r"].mean()), 3),
        })
    return out
