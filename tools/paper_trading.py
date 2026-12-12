"""
tools/paper_trading.py -- Paper trading simulation layer.

Manages:
  - Portfolio state (data/paper_trading.json)
  - Intraday breakout scanning (Nifty 50 universe)
  - Position sizing (0.5% risk rule)
  - SL / target / EOD exit management
  - 3-month backtest with INR accounting

All file paths are resolved relative to project DATA_DIR (mcp-trading-agent/data/).
"""

from __future__ import annotations

import json
import logging
import tempfile
import uuid
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone
from functools import wraps
from pathlib import Path
from threading import RLock
from typing import Any

import numpy as np
import pandas as pd
import yfinance as yf

logger = logging.getLogger(__name__)

# ── Path setup (mirrors persistence.py pattern) ──────────────────────────────
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR      = _PROJECT_ROOT / "data"
PT_STATE_FILE = DATA_DIR / "paper_trading.json"
_STATE_LOCK = RLock()

# ── Constants ─────────────────────────────────────────────────────────────────
INITIAL_CAPITAL  = 100_000.0
RISK_PCT         = 0.005       # 0.5% risk per trade
CHARGE_PER_TRADE = 50.0        # INR, charged separately on entry AND exit
MIN_RR           = 2.0
SESSION_OPEN = time(9, 15)
SESSION_CUTOFF = time(15)
MAX_DAILY_ORDERS = 3
IST = timezone(timedelta(hours=5, minutes=30))

# yfinance interval validation
_VALID_INTERVALS = {"1m", "2m", "5m", "15m", "30m", "60m", "90m"}

# ── Nifty 50 universe: 25 most liquid constituents (Yahoo Finance .NS format) ─
NIFTY50_SCAN_UNIVERSE: list[str] = [
    "RELIANCE.NS",
    "TCS.NS",
    "INFY.NS",
    "HDFCBANK.NS",
    "ICICIBANK.NS",
    "HINDUNILVR.NS",
    "SBIN.NS",
    "BHARTIARTL.NS",
    "ITC.NS",
    "KOTAKBANK.NS",
    "LT.NS",
    "AXISBANK.NS",
    "ASIANPAINT.NS",
    "BAJFINANCE.NS",
    "MARUTI.NS",
    "WIPRO.NS",
    "ULTRACEMCO.NS",
    "ONGC.NS",
    "TITAN.NS",
    "NTPC.NS",
    "POWERGRID.NS",
    "SUNPHARMA.NS",
    "TECHM.NS",
    "HCLTECH.NS",
    "MM.NS",  # Mahindra & Mahindra — yfinance uses MM.NS not M&M.NS
]


# ── IST time helpers ──────────────────────────────────────────────────────────

def _now_ist() -> datetime:
    """Return current time as a naive datetime in IST (+05:30)."""
    ist = timezone(timedelta(hours=5, minutes=30))
    return datetime.now(timezone.utc).astimezone(ist).replace(tzinfo=None)


def _is_market_open() -> bool:
    """Return True when IST time is between 09:15 and 15:00 (exclusive)."""
    now = _now_ist()
    market_open  = now.replace(hour=9,  minute=15, second=0, microsecond=0)
    market_close = now.replace(hour=15, minute=0,  second=0, microsecond=0)
    return now.weekday() < 5 and market_open <= now < market_close


def _is_eod() -> bool:
    """Return True when IST time is at or past 15:00."""
    return _now_ist().hour >= 15


# ── State I/O ─────────────────────────────────────────────────────────────────

def _default_state() -> dict[str, Any]:
    return {
        "initialized_at":    _now_ist().isoformat(),
        "initial_capital":   INITIAL_CAPITAL,
        "current_capital":   INITIAL_CAPITAL,
        "ledger_version":    2,
        "expired_orders":    [],
        "risk_per_trade_pct": RISK_PCT * 100,
        "charge_per_trade":  CHARGE_PER_TRADE,
        "min_rr":            MIN_RR,
        "open_positions":    [],
        "closed_trades":     [],
        "session_history":   [],
    }


def _load_state() -> dict[str, Any]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not PT_STATE_FILE.exists():
        state = _default_state()
        _save_state(state)
        logger.info("Initialised fresh paper_trading.json at %s", PT_STATE_FILE)
        return state
    state = json.loads(PT_STATE_FILE.read_text(encoding="utf-8"))
    if state.get("ledger_version") != 2:
        for trade in state["closed_trades"]:
            trade["pnl_net"] = round(
                trade["pnl_gross"] - trade.get("entry_charges", CHARGE_PER_TRADE)
                - trade.get("exit_charges", CHARGE_PER_TRADE), 2
            )
            trade["outcome"] = "WIN" if trade["pnl_net"] > 0 else "LOSS"
        state["ledger_version"] = 2
    return state


def _save_state(state: dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=PT_STATE_FILE.parent, delete=False
        ) as temp:
            temp_path = Path(temp.name)
            json.dump(state, temp, indent=2, ensure_ascii=False)
        temp_path.replace(PT_STATE_FILE)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _synchronized_state(func):
    @wraps(func)
    def locked(*args, **kwargs):
        with _STATE_LOCK:
            return func(*args, **kwargs)
    return locked


# ── Position sizing helper ────────────────────────────────────────────────────

def _available_cash(state: dict[str, Any]) -> float:
    reserved = sum(
        pos["entry_value"] + CHARGE_PER_TRADE * (2 if pos.get("pending") else 1)
        for pos in state["open_positions"]
    )
    return round(state["current_capital"] - reserved, 2)


def _calc_position_size(
    current_capital: float,
    entry: float,
    stop_loss: float,
    available_cash: float,
) -> dict[str, Any]:
    risk_per_unit = abs(entry - stop_loss)
    fees = 2 * CHARGE_PER_TRADE
    if risk_per_unit <= 0 or entry <= 0:
        return {"feasible": False, "reason": "Invalid entry or stop"}
    risk_budget = current_capital * RISK_PCT
    quantity = min(int((risk_budget - fees) / risk_per_unit), int((available_cash - fees) / entry))
    if quantity < 1:
        return {"feasible": False, "reason": "One share and round-trip fees exceed cash or risk budget"}
    return {
        "feasible": True,
        "quantity": quantity,
        "entry_value": round(quantity * entry, 2),
        "risk_capital": round(quantity * risk_per_unit + fees, 2),
    }


def _download_candles(ticker: str, interval: str, days: int) -> list[dict]:
    df = yf.download(ticker, period=f"{days}d", interval=interval, progress=False,
                     auto_adjust=False)
    if df.empty:
        return []
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    index = pd.to_datetime(df.index)
    df.index = index.tz_localize(IST) if index.tz is None else index.tz_convert(IST)
    df = df.sort_index().dropna(subset=["Open", "High", "Low", "Close"])
    now = pd.Timestamp(_now_ist(), tz=IST)
    duration = pd.Timedelta(minutes=60 if interval == "60m" else int(interval[:-1]))
    return [
        {"datetime": dt.strftime("%Y-%m-%d %H:%M"), "open": float(row["Open"]),
         "high": float(row["High"]), "low": float(row["Low"]), "close": float(row["Close"])}
        for dt, row in df.iterrows()
        if SESSION_OPEN <= dt.time() and dt + duration <= now
    ]


def _fetch_today_candles(ticker: str, interval: str, days: int) -> list[dict]:
    today = _now_ist().strftime("%Y-%m-%d")
    return [bar for bar in _download_candles(ticker, interval, days)
            if bar["datetime"][:10] == today]


def _scan_today_for_setups(
    ticker: str,
    today_candles: list[dict],
    min_rr: float,
) -> list[dict[str, Any]]:
    """
    Apply BSL/SSL sweep + FVG detection on today's candles only.
    Replicates the core logic of run_intraday_backtest (HALF=5, ATR-adaptive SL).
    Returns signals where rr >= min_rr (no walk-forward simulation — live signals).
    """
    if len(today_candles) < 12:
        return []

    highs  = np.array([c["high"]  for c in today_candles], dtype=float)
    lows   = np.array([c["low"]   for c in today_candles], dtype=float)
    closes = np.array([c["close"] for c in today_candles], dtype=float)
    times  = [c["datetime"] for c in today_candles]
    n      = len(today_candles)

    HALF    = 5
    SL_BUFF = 0.0015
    ATR_PERIOD = 14

    # Wilder ATR
    _hs = pd.Series(highs)
    _ls = pd.Series(lows)
    _cs = pd.Series(closes)
    _pc = _cs.shift(1).fillna(_cs)
    _tr = pd.concat([_hs - _ls, (_hs - _pc).abs(), (_ls - _pc).abs()], axis=1).max(axis=1)
    atr_arr = _tr.ewm(alpha=1.0 / ATR_PERIOD, adjust=False).mean().values

    # Swing detection
    swing_high_idx: list[int] = []
    swing_low_idx:  list[int] = []
    for i in range(HALF, n - HALF):
        if highs[i] == float(np.max(highs[i - HALF: i + HALF + 1])):
            swing_high_idx.append(i)
        if lows[i] == float(np.min(lows[i - HALF: i + HALF + 1])):
            swing_low_idx.append(i)

    signals: list[dict[str, Any]] = []

    for i in range(HALF + 1, n - 1):

        # ── SHORT: BSL Sweep → Bearish FVG ──────────────────────────
        prior_sh = [idx for idx in swing_high_idx if idx + HALF < i]
        if prior_sh:
            sh_level = highs[prior_sh[-1]]
            if highs[i] > sh_level and closes[i] < sh_level:
                for j in range(i, min(i + 5, n - 1)):
                    if j >= 1 and (j + 1) < n and lows[j - 1] > highs[j + 1]:
                        fvg_top   = lows[j - 1]
                        fvg_bot   = highs[j + 1]
                        fvg_entry = round((fvg_top + fvg_bot) / 2, 2)
                        _sl_buf   = max(float(highs[i]) * SL_BUFF, float(atr_arr[i]) * 0.25)
                        sl_price  = round(float(highs[i]) + _sl_buf, 2)
                        ssl_cands = [lows[idx] for idx in swing_low_idx if idx + HALF < i and lows[idx] < fvg_entry]
                        if ssl_cands:
                            tgt   = round(max(ssl_cands), 2)
                            risk  = sl_price - fvg_entry
                            rwd   = fvg_entry - tgt
                            if risk > 0:
                                rr = round(rwd / risk, 2)
                                if rr >= min_rr:
                                    signals.append({
                                        "ticker":      ticker,
                                        "direction":   "SHORT",
                                        "setup_type":  "BSL_SWEEP_FVG",
                                        "signal_time": times[i],
                                        "confirmation_bar": times[j + 1],
                                        "entry":       fvg_entry,
                                        "stop_loss":   sl_price,
                                        "target":      tgt,
                                        "rr":          rr,
                                        "fvg_zone":    [round(fvg_top, 2), round(fvg_bot, 2)],
                                        "swept_level": round(sh_level, 2),
                                        "atr":         round(float(atr_arr[i]), 2),
                                    })
                        break

        # ── LONG: SSL Sweep → Bullish FVG ───────────────────────────
        prior_sl = [idx for idx in swing_low_idx if idx + HALF < i]
        if prior_sl:
            sl_level = lows[prior_sl[-1]]
            if lows[i] < sl_level and closes[i] > sl_level:
                for j in range(i, min(i + 5, n - 1)):
                    if j >= 1 and (j + 1) < n and highs[j - 1] < lows[j + 1]:
                        fvg_bot   = highs[j - 1]
                        fvg_top   = lows[j + 1]
                        fvg_entry = round((fvg_top + fvg_bot) / 2, 2)
                        _sl_buf   = max(float(lows[i]) * SL_BUFF, float(atr_arr[i]) * 0.25)
                        sl_price  = round(float(lows[i]) - _sl_buf, 2)
                        bsl_cands = [highs[idx] for idx in swing_high_idx if idx + HALF < i and highs[idx] > fvg_entry]
                        if bsl_cands:
                            tgt  = round(min(bsl_cands), 2)
                            risk = fvg_entry - sl_price
                            rwd  = tgt - fvg_entry
                            if risk > 0:
                                rr = round(rwd / risk, 2)
                                if rr >= min_rr:
                                    signals.append({
                                        "ticker":      ticker,
                                        "direction":   "LONG",
                                        "setup_type":  "SSL_SWEEP_FVG",
                                        "signal_time": times[i],
                                        "confirmation_bar": times[j + 1],
                                        "entry":       fvg_entry,
                                        "stop_loss":   sl_price,
                                        "target":      tgt,
                                        "rr":          rr,
                                        "fvg_zone":    [round(fvg_bot, 2), round(fvg_top, 2)],
                                        "swept_level": round(sl_level, 2),
                                        "atr":         round(float(atr_arr[i]), 2),
                                    })
                        break

    return signals


# ── Public functions (each wrapped as one MCP tool) ───────────────────────────

@_synchronized_state
def paper_trade_portfolio() -> dict[str, Any]:
    """
    Load (or initialise) the paper trading portfolio.
    Returns capital summary, open positions, closed trade stats, and session info.
    """
    state   = _load_state()
    capital = state["current_capital"]
    initial = state["initial_capital"]
    closed  = state["closed_trades"]
    open_p  = state["open_positions"]

    wins   = [t for t in closed if t.get("outcome") == "WIN"]
    losses = [t for t in closed if t.get("outcome") == "LOSS"]
    total_net_pnl = sum(t.get("pnl_net", 0.0) for t in closed)

    return {
        "status":           "success",
        "initialized_at":   state.get("initialized_at"),
        "initial_capital":  initial,
        "current_capital":  round(capital, 2),
        "available_cash":   _available_cash(state),
        "pending_orders":   sum(bool(pos.get("pending")) for pos in open_p),
        "total_pnl_net":    round(total_net_pnl, 2),
        "pnl_pct":          round((capital - initial) / initial * 100, 2),
        "open_positions":   sum(not pos.get("pending") for pos in open_p),
        "closed_trades":    len(closed),
        "wins":             len(wins),
        "losses":           len(losses),
        "win_rate_pct":     round(len(wins) / len(closed) * 100, 1) if closed else 0.0,
        "positions":        open_p,
        "recent_closed":    closed[-5:],
        "is_market_open":   _is_market_open(),
        "current_ist_time": _now_ist().strftime("%Y-%m-%d %H:%M:%S"),
        "risk_per_trade_pct": state.get("risk_per_trade_pct", RISK_PCT * 100),
        "charge_per_trade":   state.get("charge_per_trade", CHARGE_PER_TRADE),
    }


def paper_trade_scan_breakouts(
    interval: str = "15m",
    days: int = 5,
) -> dict[str, Any]:
    """
    Scan the 25-stock Nifty 50 universe for intraday BSL/SSL + FVG signals
    on today's candles only. Returns signals with RR >= 2.0, sorted by RR.
    Returns market_closed status if called outside 09:15-15:00 IST.
    """
    interval = interval.strip().lower()
    if interval not in _VALID_INTERVALS:
        return {"status": "error", "message": "Unsupported intraday interval", "signals": []}
    if not _is_market_open():
        return {
            "status":  "market_closed",
            "message": (
                f"Market closed — IST time: {_now_ist().strftime('%H:%M')}. "
                "Trading hours: 09:15–15:00."
            ),
            "signals": [],
        }

    signals: list[dict[str, Any]] = []
    errors:  list[str] = []

    for ticker in NIFTY50_SCAN_UNIVERSE:
        try:
            today_candles = _fetch_today_candles(ticker, interval, days)
            if len(today_candles) < 12:
                continue
            ticker_signals = _scan_today_for_setups(ticker, today_candles, MIN_RR)
            signals.extend(signal for signal in ticker_signals
                           if signal["confirmation_bar"] == today_candles[-1]["datetime"])
        except Exception as exc:
            errors.append(f"{ticker}: {exc}")
            logger.warning("Scan error for %s: %s", ticker, exc)

    signals.sort(key=lambda s: (-s["rr"], s["ticker"]))
    return {
        "status":         "success",
        "scanned":        len(NIFTY50_SCAN_UNIVERSE),
        "signals_found":  len(signals),
        "min_rr_filter":  MIN_RR,
        "interval":       interval,
        "signals":        signals,
        "scan_errors":    errors,
        "scanned_at_ist": _now_ist().strftime("%Y-%m-%d %H:%M:%S"),
    }


def _submit_order(state: dict, ticker: str, direction: str, entry: float,
                  stop_loss: float, target: float, submitted_at: datetime) -> dict:
    if not all(np.isfinite(value) and value > 0 for value in (entry, stop_loss, target)):
        return {"status": "rejected", "reason": "Prices must be finite and positive"}
    valid = (stop_loss < entry < target if direction == "LONG"
             else target < entry < stop_loss if direction == "SHORT" else False)
    if not valid:
        return {"status": "rejected", "reason": "Stop and target must match trade direction"}
    gross_rr = abs(target - entry) / abs(entry - stop_loss)
    if gross_rr < MIN_RR:
        return {"status": "rejected", "reason": f"Gross RR {gross_rr:.2f} is below {MIN_RR:.1f}"}
    if any(position["ticker"] == ticker for position in state["open_positions"]):
        return {"status": "rejected", "reason": "Ticker already has an order or position"}
    today = submitted_at.date().isoformat()
    count = sum(
        order.get("submitted_at", order.get("opened_at", ""))[:10] == today
        for key in ("open_positions", "closed_trades", "expired_orders")
        for order in state.get(key, [])
    )
    if count >= MAX_DAILY_ORDERS:
        return {"status": "rejected", "reason": "Three orders already accepted this session"}

    sizing = _calc_position_size(state["current_capital"], entry, stop_loss, _available_cash(state))
    if not sizing["feasible"]:
        return {"status": "rejected", "reason": sizing["reason"]}
    quantity = sizing["quantity"]
    fees = 2 * CHARGE_PER_TRADE
    net_reward = quantity * abs(target - entry) - fees
    if net_reward <= 0:
        return {"status": "rejected", "reason": "Target proceeds do not cover modeled fees"}
    order = {
        "trade_id": str(uuid.uuid4()), "ticker": ticker, "direction": direction,
        "entry": entry, "stop_loss": stop_loss, "target": target, "rr": round(gross_rr, 2),
        "net_rr": round(net_reward / sizing["risk_capital"], 2), "quantity": quantity,
        "entry_value": sizing["entry_value"], "risk_capital": sizing["risk_capital"],
        "submitted_at": submitted_at.isoformat(), "pending": True,
    }
    state["open_positions"].append(order)
    return {"status": "pending", **order, "current_capital": state["current_capital"],
            "available_cash": _available_cash(state)}


def _process_bar(state: dict, position: dict, bar: dict, *, cutoff: bool = False) -> dict | None:
    stamp = bar["datetime"]
    if cutoff and position.get("pending"):
        state["open_positions"].remove(position)
        state.setdefault("expired_orders", []).append(position)
        return {"status": "expired", **position, "exit_reason": "UNFILLED"}
    if position.get("last_checked_bar", "") >= stamp:
        return None
    position["last_checked_bar"] = stamp
    long = position["direction"] == "LONG"
    filled_this_bar = position.get("pending", False)
    if filled_this_bar:
        touched = bar["low"] <= position["entry"] if long else bar["high"] >= position["entry"]
        if not touched:
            return None
        position.update(pending=False, opened_at=stamp, entry_charges=CHARGE_PER_TRADE)
        state["current_capital"] = round(state["current_capital"] - CHARGE_PER_TRADE, 2)

    stop, target = position["stop_loss"], position["target"]
    if cutoff:
        reason, price = "EOD_CLOSE", bar["open"]
    elif (bar["low"] <= stop if long else bar["high"] >= stop):
        reason = "SL_HIT"
        price = min(stop, bar["open"]) if long else max(stop, bar["open"])
    elif not filled_this_bar and (bar["high"] >= target if long else bar["low"] <= target):
        reason, price = "TARGET_HIT", target
    else:
        return None

    gross = round(position["quantity"] * (price - position["entry"]) * (1 if long else -1), 2)
    net = round(gross - position.get("entry_charges", CHARGE_PER_TRADE) - CHARGE_PER_TRADE, 2)
    state["current_capital"] = round(state["current_capital"] + gross - CHARGE_PER_TRADE, 2)
    trade = {
        **position, "status": "closed", "closed_at": stamp, "exit_reason": reason,
        "exit_price": round(price, 2), "exit_charges": CHARGE_PER_TRADE, "pnl_gross": gross,
        "pnl_net": net, "outcome": "WIN" if net > 0 else "LOSS",
    }
    state["open_positions"].remove(position)
    state["closed_trades"].append(trade)
    return trade


@_synchronized_state
def paper_trade_open(
    ticker: str,
    direction: str,
    entry: float,
    stop_loss: float,
    target: float,
    rr: float,
) -> dict[str, Any]:
    """Queue a limit order. Recompute RR from the submitted prices."""
    if not _is_market_open():
        return {"status": "rejected", "reason": "Outside the paper-trading entry window"}
    ticker = ticker.strip().upper().removesuffix(".NS") + ".NS"
    if ticker not in NIFTY50_SCAN_UNIVERSE:
        return {"status": "rejected", "reason": "Ticker is outside the cash-equity scan universe"}
    state = _load_state()
    result = _submit_order(state, ticker, direction.strip().upper(), entry, stop_loss, target, _now_ist())
    if result["status"] == "pending":
        _save_state(state)
    return result


@_synchronized_state
def paper_trade_check_positions() -> dict[str, Any]:
    """Replay completed minute bars from each order's eligible start through square-off."""
    state = _load_state()
    now = _now_ist()
    closed_now, expired_now, errors = [], [], []
    for position in list(state["open_positions"]):
        submitted = datetime.fromisoformat(position.get("submitted_at", position.get("opened_at")))
        if submitted.tzinfo is not None:
            submitted = submitted.astimezone(IST).replace(tzinfo=None)
        first_bar = submitted.replace(second=0, microsecond=0)
        if first_bar < submitted:
            first_bar += timedelta(minutes=1)
        try:
            age = (now.date() - submitted.date()).days
            if age > 29:
                errors.append(f"{position['ticker']}: minute history unavailable for order date")
                continue
            bars = _download_candles(position["ticker"], "1m", max(1, age + 1))
            for bar in bars:
                stamp = datetime.fromisoformat(bar["datetime"])
                if stamp < first_bar or stamp.date() != submitted.date():
                    continue
                result = _process_bar(state, position, bar, cutoff=stamp.time() >= SESSION_CUTOFF)
                if result:
                    destination = expired_now if result["status"] == "expired" else closed_now
                    destination.append(result)
                    break
            else:
                if now.date() > submitted.date() or (now.date() == submitted.date() and _is_eod()):
                    errors.append(f"{position['ticker']}: eligible square-off bar unavailable")
        except Exception as exc:
            errors.append(f"{position['ticker']}: {exc}")

    _save_state(state)
    return {
        "status": "partial" if errors else "success", "closed_now": closed_now,
        "expired_now": expired_now, "errors": errors, "still_open": len(state["open_positions"]),
        "current_capital": state["current_capital"], "available_cash": _available_cash(state),
        "eod_forced_close": any(trade["exit_reason"] == "EOD_CLOSE" for trade in closed_now),
    }


@_synchronized_state
def paper_trade_reset() -> dict[str, Any]:
    """Reset the paper trading portfolio to a fresh ₹1,00,000 starting balance."""
    state = _default_state()
    _save_state(state)
    logger.info("Paper trading portfolio reset to ₹%.0f", INITIAL_CAPITAL)
    return {
        "status":          "reset",
        "message":         "Paper trading portfolio reset to ₹1,00,000.",
        "initial_capital": INITIAL_CAPITAL,
        "reset_at":        state["initialized_at"],
    }


def run_paper_backtest(days: int = 60) -> dict[str, Any]:
    """Replay the paper cash-equity strategy on completed 15-minute OHLC bars."""
    actual_days = min(max(int(days), 1), 60)
    bars_by_time = defaultdict(dict)
    orders_by_time = defaultdict(list)
    errors = []
    for ticker in NIFTY50_SCAN_UNIVERSE:
        try:
            candles = _download_candles(ticker, "15m", actual_days)
        except Exception as exc:
            errors.append(f"{ticker}: {exc}")
            continue
        if not candles:
            errors.append(f"{ticker}: no candles")
        sessions = defaultdict(list)
        for bar in candles:
            sessions[bar["datetime"][:10]].append(bar)
        for session in sessions.values():
            if not any(datetime.fromisoformat(bar["datetime"]).time() == SESSION_CUTOFF
                       for bar in session):
                continue
            for bar in session:
                bars_by_time[bar["datetime"]][ticker] = bar
            for setup in _scan_today_for_setups(ticker, session, MIN_RR):
                confirm = datetime.fromisoformat(setup["confirmation_bar"]) + timedelta(minutes=15)
                orders_by_time[confirm.strftime("%Y-%m-%d %H:%M")].append(setup)
    if not bars_by_time:
        return {"status": "error", "error": "No complete cash-equity sessions", "data_errors": errors}

    state = _default_state()
    equity = [INITIAL_CAPITAL]
    marks = {}
    for timestamp, bars in sorted(bars_by_time.items()):
        stamp = datetime.fromisoformat(timestamp)
        if stamp.time() > SESSION_CUTOFF:
            continue
        setups = sorted(orders_by_time[timestamp], key=lambda s: (-s["rr"], s["ticker"]))
        if stamp.time() < SESSION_CUTOFF:
            for setup in setups:
                _submit_order(state, setup["ticker"], setup["direction"], setup["entry"],
                              setup["stop_loss"], setup["target"], stamp)
        for position in list(state["open_positions"]):
            bar = bars.get(position["ticker"])
            if bar is not None:
                _process_bar(state, position, bar, cutoff=stamp.time() == SESSION_CUTOFF)
        marks.update((ticker, bar["close"]) for ticker, bar in bars.items())
        unrealized = sum(
            (marks[pos["ticker"]] - pos["entry"]) * pos["quantity"]
            * (1 if pos["direction"] == "LONG" else -1) - CHARGE_PER_TRADE
            for pos in state["open_positions"] if not pos.get("pending")
        )
        equity.append(round(state["current_capital"] + unrealized, 2))

    trades = state["closed_trades"]
    wins = sum(trade["outcome"] == "WIN" for trade in trades)
    best = max((trade["pnl_net"] for trade in trades), default=0.0)
    worst = min((trade["pnl_net"] for trade in trades), default=0.0)
    capital = state["current_capital"]
    return {
        "status": "partial" if errors else "success", "ticker": "NSE cash equities",
        "interval": "15m", "requested_days": days, "actual_days": actual_days,
        "truncated": days > actual_days, "data_errors": errors,
        "first_session": min(bars_by_time)[:10], "last_session": max(bars_by_time)[:10],
        "truncation_note": f"Requested {days} days; capped at {actual_days} days." if days > actual_days else None,
        "execution_note": "15m OHLC execution approximation; live checks use 1m bars. Flat modeled fees exclude spread and impact.",
        "initial_capital": INITIAL_CAPITAL, "final_capital": capital,
        "total_net_pnl_inr": round(capital - INITIAL_CAPITAL, 2),
        "total_gross_pnl_inr": round(sum(trade["pnl_gross"] for trade in trades), 2),
        "total_charges_inr": len(trades) * 2 * CHARGE_PER_TRADE,
        "pnl_pct": round((capital - INITIAL_CAPITAL) / INITIAL_CAPITAL * 100, 2),
        "total_trades": len(trades), "wins": wins, "losses": len(trades) - wins,
        "win_rate_pct": round(wins / len(trades) * 100, 1) if trades else 0.0,
        "max_drawdown_inr": round(float(np.max(np.maximum.accumulate(equity) - equity)), 2),
        "best_trade_pnl": best, "worst_trade_pnl": worst, "equity_curve_inr": equity,
        "expired_orders": len(state["expired_orders"]),
        "trades": [{**trade, "pnl_net_inr": trade["pnl_net"], "pnl_gross_inr": trade["pnl_gross"]}
                   for trade in trades],
    }
