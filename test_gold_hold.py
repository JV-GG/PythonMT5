"""Gold is held: its stop loss stays put, it has no take profit, and it is closed at 20:40 UTC. The other pairs keep the
profit-lock ladder. Fake MT5, no network. Run: python test_gold_hold.py"""
import asyncio
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import config
import mt5_service as ms
import news_guard
import signal_watcher as sw
import trade_monitor as tm


class FakeMT5:
    TRADE_ACTION_DEAL, TRADE_ACTION_SLTP = 1, 6
    ORDER_TYPE_BUY = POSITION_TYPE_BUY = 0
    ORDER_TYPE_SELL = 1
    ORDER_TIME_GTC = 0
    ORDER_FILLING_FOK, ORDER_FILLING_IOC, ORDER_FILLING_RETURN = 0, 1, 2
    SYMBOL_TRADE_MODE_DISABLED, SYMBOL_TRADE_MODE_FULL = 0, 4
    TRADE_RETCODE_DONE = 10009
    TIMEFRAME_M1 = 1

    def __init__(self):
        self.sent: list[dict] = []
        self.positions: dict[int, NS] = {}
        self.quotes = {"XAUUSD": (3600.00, 3600.26), "EURUSD": (1.17000, 1.17010)}
        self.slip = 0.0            # how much worse than asked an open is filled
        self.market_open = True

    def terminal_info(self):
        return NS()

    def symbols_get(self):
        return tuple(self.symbol_info(n) for n in self.quotes)

    def symbol_select(self, name, enable=True):
        return True

    def symbol_info(self, name):
        digits = 2 if name == "XAUUSD" else 5
        return NS(name=name, trade_mode=4, expiration_time=0, path=name, visible=True, digits=digits, point=10 ** -digits,
                  trade_stops_level=0, filling_mode=2, volume_min=0.01, volume_max=100.0, volume_step=0.01)

    def symbol_info_tick(self, name):
        return NS(bid=self.quotes[name][0], ask=self.quotes[name][1], time=0)

    def copy_rates_from_pos(self, *a):
        return None

    def account_info(self):
        return NS(currency="USD", margin_free=1e9, margin_mode=2, login=1, server="Fake")

    def order_calc_margin(self, *a):
        return 1.0

    def last_error(self):
        return (0, "")

    def positions_get(self, ticket=None, symbol=None):
        return tuple(p for p in self.positions.values() if ticket in (None, p.ticket) and symbol in (None, p.symbol))

    def order_send(self, req):
        self.sent.append(req)
        if req["action"] == self.TRADE_ACTION_SLTP:
            self.positions[req["position"]].sl, self.positions[req["position"]].tp = req["sl"], req["tp"]
            return NS(retcode=10009, comment="Done")
        if not self.market_open:
            return NS(retcode=10018, comment="Market closed", order=0, price=0.0, volume=0.0, deal=0)
        if "position" in req:
            del self.positions[req["position"]]
            return NS(retcode=10009, comment="Done", order=0, price=req["price"], volume=req["volume"], deal=0)
        fill = req["price"] + (self.slip if req["type"] == self.ORDER_TYPE_BUY else -self.slip)
        ticket = 1000 + len(self.sent)
        self.positions[ticket] = NS(ticket=ticket, symbol=req["symbol"], type=req["type"], volume=req["volume"], price_open=fill,
                                    price_current=fill, sl=req["sl"], tp=req["tp"], profit=0.0, comment="", magic=req["magic"])
        return NS(retcode=10009, comment="Done", order=ticket, price=fill, volume=req["volume"], deal=0)


s = config.get_settings()
for key, value in dict(
    dry_run=False, portal_mode=True, lot_size=0.01, allowed_symbols=["XAUUSD", "EURUSD"], adaptive_sl_tp_enabled=True,
    local_time_restriction_enabled=False, session_restrictions_enabled=False, news_close_enabled=True, modify_min_interval_s=0.0,
    xauusd_allowed_weekdays=["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"],
).items():
    setattr(s, key, value)
ms.ACTIVE_TRADES_FILE = os.path.join(tempfile.mkdtemp(), "active_trades.json")
ms.log_event = sw.log_event = tm.log_event = lambda *a, **k: None
sw.is_margin_safe = sw.is_drawdown_safe = sw.is_daily_profit_target_safe = lambda: (True, None)
NO_NEWS = news_guard.cached_events = lambda: []


def opened(pair="XAU/USD", side="BUY", entry=3600.0, risk=15.0, slip=0.0):
    """The watcher polls once with this signal waiting on the server. Returns (terminal, the position, the bot's record)."""
    fake = ms.mt5 = sw.mt5 = tm.mt5 = FakeMT5()
    fake.slip = slip
    for state in (ms.active_trades, ms._resolved_symbol_cache, sw._last_signals, sw._last_executed_signal, sw._reject_until,
                  tm._news_closed, tm._news_left, tm._day_end_tries):
        state.clear()
    d = 1 if side == "BUY" else -1
    payload = {"pair": pair, "timestamp": datetime.now(timezone.utc).isoformat(), "aiSignal": {
        "signal": side, "confidence": 70, "entry": entry, "stopLoss": entry - d * risk,
        "takeProfit1": entry + d * risk, "takeProfit": entry + 2 * d * risk}}

    async def fetch_signals(client, symbols):
        return {pair.replace("/", ""): payload}

    config.get_portal = lambda: NS(fetch_signals=fetch_signals, allowed_mt5=None)
    asyncio.run(sw._poll_and_fire(None))
    assert len(fake.positions) == 1, f"no position opened: {fake.sent}"
    position = next(iter(fake.positions.values()))
    return fake, position, ms.active_trades[position.ticket]


def cycle():
    """One pass of the monitor loop over the open positions."""
    positions = tm._get_open_positions()
    tm._guard_news(positions)
    for pos in positions:
        if pos["ticket"] not in tm._news_closed:
            tm._process_one_position(pos)


def test_day_end_is_the_next_20_40_utc():
    at = lambda *a: datetime(*a, tzinfo=timezone.utc).timestamp()
    assert ms.next_day_end(at(2026, 12, 30, 12, 0), 1240) == at(2026, 12, 30, 20, 40)
    assert ms.next_day_end(at(2026, 12, 30, 20, 40), 1240) == at(2026, 12, 31, 20, 40)
    assert ms.next_day_end(at(2026, 12, 31, 23, 0), 1240) == at(2027, 1, 1, 20, 40)


def test_gold_opens_with_its_stop_and_no_take_profit():
    for side, sl in (("BUY", 3585.26), ("SELL", 3615.0)):
        _, position, trade = opened(side=side)
        assert (position.sl, position.tp) == (sl, 0.0), (side, position)
        assert time.time() < trade.hold_until <= time.time() + 86400 and trade.hold_until % 86400 == 1240 * 60, trade


def test_a_bad_fill_moves_the_stop_but_adds_no_take_profit():
    _, position, _ = opened(side="BUY", slip=0.20)
    assert (position.sl, position.tp) == (3585.46, 0.0), position


def test_other_pairs_keep_their_target():
    _, position, trade = opened("EUR/USD", "BUY", 1.17, 0.0050)
    assert (position.tp, trade.hold_until) == (1.1746, 0.0), (position, trade)


def test_gold_keeps_its_target_when_holding_is_off():
    for key in ("gold_hold_enabled", "adaptive_sl_tp_enabled"):   # the server's switch, and the customer's "Adaptive SL & TP"
        setattr(s, key, False)
        try:
            _, position, trade = opened()
            assert (position.tp, trade.hold_until) == (3613.76, 0.0), (key, position, trade)
        finally:
            setattr(s, key, True)


def test_the_ladder_leaves_a_held_trade_alone():
    fake, _, _ = opened()
    before = len(fake.sent)
    for bid in (3605.0, 3609.0, 3613.8, 3640.0):   # 35%, 65%, TP1 and far past TP2
        fake.quotes["XAUUSD"] = (bid, bid + 0.26)
        cycle()
    assert fake.sent[before:] == [] and len(fake.positions) == 1, fake.sent


def test_closed_at_the_day_end_even_at_a_loss():
    fake, _, trade = opened()
    fake.quotes["XAUUSD"] = (3595.0, 3595.26)
    trade.hold_until = time.time() + 60
    cycle()
    assert len(fake.positions) == 1, "closed too early"
    trade.hold_until = time.time() - 1
    cycle()
    assert not fake.positions and not ms.active_trades, fake.sent


def test_the_customer_cannot_strand_a_held_trade():
    """Switching "Adaptive SL & TP" (or the server rule) off later must not leave an open trade with no take profit forever."""
    fake, _, trade = opened()
    trade.hold_until = time.time() - 1
    s.adaptive_sl_tp_enabled = s.gold_hold_enabled = False
    try:
        cycle()
    finally:
        s.adaptive_sl_tp_enabled = s.gold_hold_enabled = True
    assert not fake.positions, fake.sent


def test_a_held_trade_whose_record_is_lost_is_still_closed():
    """File deleted, new PC, MT5 logged in to another account for a while: nothing else would ever close the trade."""
    fake, position, _ = opened()
    ms.active_trades.clear()
    cycle()
    assert len(fake.positions) == 1, "closed too early"
    trade = ms.active_trades[position.ticket]
    assert (trade.symbol, trade.direction, trade.hold_until % 86400) == ("XAUUSD", "buy", 1240 * 60), trade
    trade.hold_until = time.time() - 1
    cycle()
    assert not fake.positions


def test_only_a_held_trade_is_picked_up_again():
    for change in ({"magic": 0}, {"magic": ms.TEST_MAGIC}, {"tp": 3613.76}, {"symbol": "EURUSD"}):
        fake, position, _ = opened()       # the customer's own trade, a test trade, a ladder trade, another pair
        ms.active_trades.clear()
        vars(position).update(change)
        cycle()
        assert not ms.active_trades and len(fake.positions) == 1, change


def test_a_closed_market_is_not_spammed():
    fake, _, trade = opened()
    clock = [trade.hold_until + 1]
    tm.time = NS(time=lambda: clock[0], monotonic=time.monotonic)
    try:
        fake.market_open = False
        before = len(fake.sent)
        cycle()
        assert len(fake.sent) == before + 1
        cycle()                                        # a second later
        clock[0] += 3600
        cycle()                                        # an hour later, still the same last quote: the market is shut
        assert len(fake.sent) == before + 1, fake.sent[before:]
        fake.market_open = True
        fake.quotes["XAUUSD"] = (3602.0, 3602.26)      # quotes are back
        cycle()
        assert not fake.positions
    finally:
        tm.time = time


def test_the_news_guard_only_banks_ladder_trades():
    news_guard.cached_events = lambda: [news_guard.CalendarEvent("CPI", "USD", time.time() + 60, "High")]
    try:
        for pair, entry, risk, left_open in (("XAU/USD", 3600.0, 15.0, 1), ("EUR/USD", 1.17, 0.0050, 0)):
            fake, position, _ = opened(pair, "BUY", entry, risk)
            position.profit = 25.0
            cycle()
            assert len(fake.positions) == left_open, (pair, fake.sent)
    finally:
        news_guard.cached_events = NO_NEWS


def test_a_restart_remembers_the_closing_time():
    _, position, trade = opened()
    closes = trade.hold_until
    ms.active_trades.clear()
    ms.load_active_trades()
    assert ms.active_trades[position.ticket].hold_until == closes

    with open(ms.ACTIVE_TRADES_FILE) as f:
        saved = json.load(f)
    del saved[str(position.ticket)]["hold_until"]      # opened by an older version: finishes on the ladder it started with
    with open(ms.ACTIVE_TRADES_FILE, "w") as f:
        json.dump(saved, f)
    ms.active_trades.clear()
    ms.load_active_trades()
    assert ms.active_trades[position.ticket].hold_until == 0.0


if __name__ == "__main__":
    for name, check in list(globals().items()):
        if name.startswith("test_"):
            check()
    print("ok")
