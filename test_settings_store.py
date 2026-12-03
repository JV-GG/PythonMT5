"""Self-contained checks for settings_store (no keyring, no MT5). Run: python3 test_settings_store.py"""
import settings_store as ss


def test_clamp_lot():
    assert ss.clamp_lot("0.05") == 0.05
    assert ss.clamp_lot("5") == 1.0          # above max
    assert ss.clamp_lot("0") == 0.01         # below min
    assert ss.clamp_lot("abc") == 0.01       # not a number
    assert ss.clamp_lot("") == 0.01
    assert ss.clamp_lot("0.5", 0.1, 0.3) == 0.3  # custom clamp
    assert ss.clamp_lot(None) == 0.01


def test_valid_account():
    assert ss.valid_account("51882204") is True
    assert ss.valid_account(" 12345 ") is True
    assert ss.valid_account("abc") is False
    assert ss.valid_account("") is False
    assert ss.valid_account("12.5") is False


def test_pairs_to_trade():
    allowed = ["XAUUSD", "BTCUSD", "ETHUSD"]
    assert ss.pairs_to_trade([], allowed) == allowed                 # none ticked -> all allowed
    assert ss.pairs_to_trade(["BTCUSD"], allowed) == ["BTCUSD"]      # kept
    assert ss.pairs_to_trade(["XAG/USD"], allowed) == []             # ticked but not allowed -> dropped
    assert ss.pairs_to_trade(["btc/usd"], allowed) == ["BTCUSD"]     # case / slash normalised
    assert ss.pairs_to_trade(["ETHUSD", "XAUUSD"], allowed) == ["XAUUSD", "ETHUSD"]  # allowed order kept


def test_pair_lots():
    assert ss.parse_pair_lots({}) == ({}, None)
    assert ss.parse_pair_lots(None) == ({}, None)
    # empty box = default lot (left out); codes normalised; rounded to 0.01
    assert ss.parse_pair_lots({"XAUUSD": "0.02", "btc/usd": " 0.1 ", "XAGUSD": ""}) == (
        {"XAUUSD": 0.02, "BTCUSD": 0.1}, None)
    lots, err = ss.parse_pair_lots({"XAUUSD": "abc"})
    assert lots == {} and "XAUUSD" in err and "number" in err
    lots, err = ss.parse_pair_lots({"XAUUSD": "5"})
    assert lots == {} and "between 0.01 and 1" in err
    lots, err = ss.parse_pair_lots({"XAUUSD": "0"})
    assert lots == {} and err


def test_engine_uses_pair_lot():
    """The trade request takes the pair's own lot, else the default; always inside the server's limits."""
    from config import get_settings
    from schemas import TradeRequest
    s = get_settings()
    saved = (s.portal_mode, s.lot_size, s.pair_lots, s.min_lot, s.max_lot, s.allowed_symbols)
    try:
        s.allowed_symbols = ["XAUUSD", "BTCUSD", "XAGUSD"]
        s.portal_mode, s.lot_size, s.min_lot, s.max_lot = True, 0.03, 0.01, 1.0
        s.pair_lots = {"XAUUSD": 0.02, "BTCUSD": 5.0}
        req = lambda sym: TradeRequest(symbol=sym, order_type="buy", sl=1.0, tp=2.0).volume
        assert req("XAUUSD.sc") == 0.02      # broker suffix still finds the pair's lot
        assert req("XAGUSD") == 0.03         # no lot of its own -> default
        assert req("BTCUSD") == 1.0          # clamped to the server's max
    finally:
        s.portal_mode, s.lot_size, s.pair_lots, s.min_lot, s.max_lot, s.allowed_symbols = saved


def test_ladder():
    # recommended values (all boxes empty or default) -> the server's ladder exactly
    locks, err = ss.parse_ladder({})
    assert err is None
    assert locks == {"early_step_25_lock_pct": 0.02, "early_step_30_lock_pct": 0.05, "early_step_40_lock_pct": 0.10,
                     "early_step_50_lock_pct": 0.25, "phase1_lock_pct": 0.50, "phase2_lock_pct": 0.70,
                     "trailing_sl_pct": 0.20}, locks
    assert ss.parse_ladder(ss.default_ladder()) == (locks, None)

    # customer values, "%" allowed
    locks, err = ss.parse_ladder({"phase1": "55%", "phase2": "80", "trailing": "15"})
    assert err is None and locks["phase1_lock_pct"] == 0.55 and locks["phase2_lock_pct"] == 0.8
    assert locks["trailing_sl_pct"] == 0.15

    # a lock at/above its trigger would put the SL at or past the price
    _, err = ss.parse_ladder({"phase1": "60"})
    assert err and "below 60%" in err
    _, err = ss.parse_ladder({"early_step_25": "abc"})
    assert err and "number" in err
    # a later step can't lock less than an earlier one
    _, err = ss.parse_ladder({"early_step_40": "1"})
    assert err and "can't be less" in err
    _, err = ss.parse_ladder({"trailing": "2"})
    assert err and "between 5% and 100%" in err

    # early protection off: early boxes aren't checked against the order, and aren't sent
    locks, err = ss.parse_ladder({"early_step_50": "40", "phase1": "30"}, early_on=False)
    assert err is None and "early_step_50_lock_pct" not in locks and locks["phase1_lock_pct"] == 0.30

    rules = ss.ladder_rules(False, True, {})
    assert rules == {"adaptive_sl_tp_enabled": False, "early_risk_reduction_enabled": True}


def test_monitor_leaves_trades_alone_when_off():
    """Adaptive SL & TP off: the monitor never reads prices or moves a stop loss for the bot's trades."""
    import trade_monitor as tm
    from config import get_settings
    from schemas import TradeInfo
    s = get_settings()
    saved = (s.adaptive_sl_tp_enabled, tm._get_tick, tm.save_active_trades, tm._m1_atr)
    calls = []
    try:
        tm.save_active_trades = lambda: None   # never touch a real bot's active_trades file
        tm._m1_atr = lambda sym, period: 0.0
        tm.active_trades[987654] = TradeInfo(order_id=987654, symbol="XAUUSD", direction="buy", entry_price=2000.0,
                                             initial_sl=1990.0, initial_tp1=2010.0)
        tm._get_tick = lambda sym: calls.append(sym) or {"bid": 2008.0, "ask": 2008.2}
        pos = {"ticket": 987654, "symbol": "XAUUSD", "type": "buy", "sl": 1990.0, "tp": 2010.0, "price_open": 2000.0}
        s.adaptive_sl_tp_enabled = False
        tm._process_one_position(pos)
        assert calls == [], "off: no price read, no SL/TP change"
        s.adaptive_sl_tp_enabled = True
        try:
            tm._process_one_position(pos)
        except Exception:
            pass   # no MT5 here; reaching the price read is what matters
        assert calls == ["XAUUSD"], calls
    finally:
        s.adaptive_sl_tp_enabled, tm._get_tick, tm.save_active_trades, tm._m1_atr = saved
        tm.active_trades.pop(987654, None)


def test_roundtrip_file(tmp_path, monkeypatch):
    # force the file fallback (no keyring backend)
    monkeypatch.setattr(ss, "_keyring", lambda: None)
    monkeypatch.setattr(ss, "_settings_path", lambda: str(tmp_path / "s.json"))
    ss.save_settings({"mt5_login": "123", "mt5_password": "p", "mt5_server": "X", "lot_size": 0.05,
                      "pairs": ["XAUUSD"], "pair_lots": {"XAUUSD": "0.02"}, "ignored": "x"})
    got = ss.load_settings()
    assert got["mt5_login"] == "123"
    assert got["pairs"] == ["XAUUSD"]
    assert got["pair_lots"] == {"XAUUSD": "0.02"}
    assert "ignored" not in got  # only known FIELDS persisted


if __name__ == "__main__":
    test_clamp_lot()
    test_valid_account()
    test_pairs_to_trade()
    test_pair_lots()
    test_engine_uses_pair_lot()
    test_ladder()
    test_monitor_leaves_trades_alone_when_off()
    # tiny stand-ins so the file runs without pytest
    import tempfile, types
    with tempfile.TemporaryDirectory() as d:
        mp = types.SimpleNamespace(setattr=lambda o, n, v: setattr(o, n, v))
        test_roundtrip_file(__import__("pathlib").Path(d), mp)
    print("test_settings_store: all checks passed")
