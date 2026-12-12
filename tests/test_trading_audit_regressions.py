from datetime import datetime

import numpy as np
import pytest

from tools import market_data, paper_trading as paper, triangle_backtest as triangle


def candle(at, opened=100, high=101, low=99, close=100):
    return {"datetime": f"2026-12-11 {at}", "open": opened,
            "high": high, "low": low, "close": close}


def test_intraday_limit_cannot_win_without_a_fill():
    assert market_data._simulate_trade(
        "LONG", 100, 95, 110, np.array([112, 114]), np.array([104, 103]),
        0, 2, require_limit_fill=True
    ) == ("UNFILLED", None)
    assert market_data._simulate_trade(
        "LONG", 100, 95, 110, np.array([112, 109]), np.array([99, 101]),
        0, 2, require_limit_fill=True
    ) == ("OPEN", None)


def test_paper_reserves_cash_and_reconciles_both_fees():
    state = paper._default_state()
    when = datetime(2026, 12, 11, 12)
    order = paper._submit_order(state, "TCS.NS", "LONG", 100, 95, 110, when)
    assert order["status"] == "pending"
    assert order["risk_capital"] == 500
    assert state["current_capital"] == 100_000
    assert paper._available_cash(state) == 91_900
    position = state["open_positions"][0]
    assert paper._process_bar(state, position, candle("12:01", high=112)) is None
    assert state["current_capital"] == 99_950
    assert paper._available_cash(state) == 91_900
    result = paper._process_bar(state, position, candle("12:02", high=111))
    assert result["pnl_net"] == 700
    assert state["current_capital"] - state["initial_capital"] == result["pnl_net"]
    assert paper._available_cash(state) == 100_700


def test_position_checker_replays_the_stop_before_cutoff(monkeypatch, tmp_path):
    monkeypatch.setattr(paper, "PT_STATE_FILE", tmp_path / "paper.json")
    monkeypatch.setattr(paper, "DATA_DIR", tmp_path)
    monkeypatch.setattr(paper, "_now_ist", lambda: datetime(2026, 12, 11, 15, 15))
    monkeypatch.setattr(paper, "_download_candles", lambda *_: [
        candle("12:00", low=90),
        candle("12:01"),
        candle("12:02", opened=94, low=93),
        candle("15:00", opened=108),
    ])
    state = paper._default_state()
    paper._submit_order(state, "TCS.NS", "LONG", 100, 95, 110,
                        datetime(2026, 12, 11, 12, 0, 10))
    paper._save_state(state)
    result = paper.paper_trade_check_positions()
    trade, = result["closed_now"]
    assert trade["opened_at"] == "2026-12-11 12:01"
    assert trade["exit_reason"] == "SL_HIT"
    assert trade["exit_price"] == 94
    assert not paper.paper_trade_check_positions()["closed_now"]


def test_paper_backtest_uses_cash_universe_and_squares_off(monkeypatch):
    monkeypatch.setattr(paper, "NIFTY50_SCAN_UNIVERSE", ["TCS.NS"])
    monkeypatch.setattr(paper, "_download_candles", lambda *_: [
        candle("14:30"), candle("14:45"), candle("15:00", opened=108),
    ])
    monkeypatch.setattr(paper, "_scan_today_for_setups", lambda *_: [{
        "ticker": "TCS.NS", "direction": "LONG", "entry": 100, "stop_loss": 95,
        "target": 110, "rr": 2, "confirmation_bar": "2026-12-11 14:30",
    }])
    result = paper.run_paper_backtest()
    trade, = result["trades"]
    assert trade["opened_at"] == "2026-12-11 14:45"
    assert trade["exit_reason"] == "EOD_CLOSE"
    assert trade["exit_price"] == 108
    assert result["total_net_pnl_inr"] == trade["pnl_net"] == 540


@pytest.mark.parametrize("sample", [99, 100])
def test_triangle_does_not_promote_raw_scores_or_exploratory_bands(monkeypatch, sample):
    monkeypatch.setattr(triangle.SP, "predict_one", lambda *_: 0.44)
    block = triangle._probability_block(
        {"fixture": True}, {}, {"entry": 100, "stop": 95, "target": 110, "rr": 2},
        [{"band": "40-45%", "n": sample, "actual": 42, "avg_r": 0.16}]
    )
    assert block["p_target"] == (42 if sample == 100 else None)
    assert block["expected_r"] == (0.16 if sample == 100 else None)
    assert block["breakeven_p"] > 33.3
    assert block["take_it"] is False
