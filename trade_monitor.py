"""
Trade Monitor — watches open MT5 positions and applies adaptive TP/SL trailing.

Phase 1 (initial): Normal trade with initial SL and TP1. Waits for Phase 2 trigger.
Phase 2 (trailing): Triggered when price is within monitor_tp1_proximity_pct of the TP1 distance from TP1.
  - TP moves to TP2 (if set), then continues trailing upward (BUY) or downward (SELL).
  - SL moves upward only (BUY) or downward only (SELL), locking in profit.
  - Once triggered, SL and TP both follow price — never reverse.

Held gold trades (TradeInfo.hold_until) skip all of this: they keep their stop loss and are closed at the day's end.

The monitor reads open positions directly from MT5 each poll cycle, so it works
for any trade — whether opened via the watcher, the /trade endpoint, or the
threaded manager in main.py.  All state lives in the shared `active_trades`
registry (mt5_service.py).

Started by main.py on app startup. Stops on app shutdown.
"""
import asyncio
import time
import logging

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None

from config import canonical_symbol, get_settings
from schemas import PHASE_INITIAL, PHASE_PARTIAL_LOCK, PHASE_TP1_HIT, TradeInfo
from mt5_service import active_trades, close_position, log_event, modify_position_sl_tp, next_day_end, register_trade, unregister_trade, save_active_trades
import news_guard

logger = logging.getLogger(__name__)


# ── MT5 helpers ──────────────────────────────────────────────────────────────

def _get_open_positions() -> list[dict]:
    """Fetch all open positions from MT5."""
    settings = get_settings()
    if settings.dry_run or mt5 is None or not mt5.terminal_info():
        return []
    positions = mt5.positions_get()
    if positions is None:
        return []
    return [
        {
            "ticket":        p.ticket,
            "symbol":        p.symbol,
            "type":          "buy" if p.type == mt5.POSITION_TYPE_BUY else "sell",
            "volume":        p.volume,
            "price_open":    p.price_open,
            "price_current": p.price_current,
            "sl":            p.sl,
            "tp":            p.tp,
            "profit":        p.profit,
            "comment":       p.comment or "",
            "magic":         p.magic,
        }
        for p in positions
    ]


def _get_tick(symbol: str) -> dict | None:
    """Get current bid/ask for a symbol. Returns None on failure."""
    if mt5 is None:
        return None
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        return None
    return {"bid": tick.bid, "ask": tick.ask}


# ── Stop level validations & Safe SL/TP Clamping ────────────────────────────

def get_best_valid_sl(symbol: str, direction: str, target_sl: float, current_sl: float) -> float | None:
    """
    Intelligently find the best valid Stop Loss price for a position.
    
    If target_sl is valid according to MT5 trade_stops_level, returns target_sl.
    If target_sl is currently too close to market price (or on the wrong side due to rapid price fluctuations),
    clamps target_sl to the maximum safe distance allowed by MT5 right now, provided that clamped level
    is strictly better than current_sl (moving exclusively in the profit/risk-reduction direction).
    
    Returns None if no better valid SL can be set right now.
    """
    settings = get_settings()
    if settings.dry_run or mt5 is None or not mt5.terminal_info():
        return target_sl

    tick = _get_tick(symbol)
    if tick is None:
        return None
    sym_info = mt5.symbol_info(symbol)
    if sym_info is None:
        return None

    stops_level = sym_info.trade_stops_level
    point = sym_info.point
    digits = sym_info.digits
    pip_size = _get_pip_size(symbol)

    # Spread protection: factor in live broker spread so wide spread sessions (e.g. Asian session) don't trigger Invalid Stops
    spread = abs(tick["ask"] - tick["bid"])
    min_distance = max((stops_level * point) + (spread * 1.5) + (3 * point), 5 * point)

    if direction == "buy":
        max_safe_sl = round(tick["bid"] - min_distance, digits)
        candidate_sl = min(target_sl, max_safe_sl)
        
        # Must be strictly better than current_sl
        min_improvement = 0.5 * pip_size if current_sl > 0.0 else 0.0
        if candidate_sl > (current_sl + min_improvement):
            return round(candidate_sl, digits)
        return None
    else:
        min_safe_sl = round(tick["ask"] + min_distance, digits)
        candidate_sl = max(target_sl, min_safe_sl)
        
        min_improvement = 0.5 * pip_size if current_sl > 0.0 else 0.0
        if candidate_sl < (current_sl - min_improvement) or current_sl == 0.0:
            return round(candidate_sl, digits)
        return None


def get_best_valid_tp(symbol: str, direction: str, target_tp: float, current_tp: float) -> float | None:
    """
    Intelligently find the best valid Take Profit price for a position.
    """
    if target_tp <= 0.0:
        return current_tp

    settings = get_settings()
    if settings.dry_run or mt5 is None or not mt5.terminal_info():
        return target_tp

    tick = _get_tick(symbol)
    if tick is None:
        return target_tp
    sym_info = mt5.symbol_info(symbol)
    if sym_info is None:
        return target_tp

    stops_level = sym_info.trade_stops_level
    point = sym_info.point
    digits = sym_info.digits
    spread = abs(tick["ask"] - tick["bid"])
    min_distance = max((stops_level * point) + (spread * 1.5) + (3 * point), 5 * point)

    if direction == "buy":
        min_safe_tp = round(tick["ask"] + min_distance, digits)
        return max(target_tp, min_safe_tp)
    else:
        max_safe_tp = round(tick["bid"] - min_distance, digits)
        return min(target_tp, max_safe_tp)


def _is_valid_sl(symbol: str, direction: str, sl: float) -> bool:
    """Ensure SL is on the correct side of current price and respects stops level."""
    if mt5 is None:
        return False
    tick = _get_tick(symbol)
    if tick is None:
        return False
    sym_info = mt5.symbol_info(symbol)
    if sym_info is None:
        return False
    stops_level = sym_info.trade_stops_level
    point = sym_info.point
    min_distance = max(stops_level, 5) * point
    
    if direction == "buy":
        return sl < tick["bid"] - min_distance
    else:
        return sl > tick["ask"] + min_distance


def _is_valid_tp(symbol: str, direction: str, tp: float) -> bool:
    """Ensure TP is on the correct side of current price and respects stops level."""
    if mt5 is None:
        return False
    tick = _get_tick(symbol)
    if tick is None:
        return False
    sym_info = mt5.symbol_info(symbol)
    if sym_info is None:
        return False
    stops_level = sym_info.trade_stops_level
    point = sym_info.point
    min_distance = max(stops_level, 5) * point
    
    if direction == "buy":
        return tp > tick["ask"] + min_distance
    else:
        return tp < tick["bid"] - min_distance


# ── Phase 2 triggering ────────────────────────────────────────────────────────

def _get_clean_symbol(symbol: str) -> str:
    """Strip broker suffixes like -STD, .std, etc."""
    return canonical_symbol(symbol)


def _get_pip_size(symbol: str) -> float:
    """Return pip size for the symbol."""
    clean = _get_clean_symbol(symbol)
    if clean == "BTCUSD":
        return 1.0
    elif clean == "XAUUSD":
        return 0.1
    elif clean == "XAGUSD":
        return 0.01
    elif clean in _JPY_PAIRS or "JPY" in clean:
        return 0.01
    else:
        return 0.0001


def _m1_atr(symbol: str, period: int) -> float:
    """Mean true range of the last `period` completed M1 bars; 0.0 when MT5 can't provide them."""
    if mt5 is None:
        return 0.0
    rates = mt5.copy_rates_from_pos(symbol, mt5.TIMEFRAME_M1, 1, period + 1)
    if rates is None or len(rates) < period + 1:
        return 0.0
    true_ranges = [
        max(rates[i]["high"] - rates[i]["low"],
            abs(rates[i]["high"] - rates[i - 1]["close"]),
            abs(rates[i]["low"] - rates[i - 1]["close"]))
        for i in range(1, len(rates))
    ]
    return float(sum(true_ranges) / len(true_ranges))


# ── Held gold trades ─────────────────────────────────────────────────────────

DAY_END_RETRY_S = 30.0
_day_end_tries: dict[int, tuple[float, dict | None]] = {}  # ticket -> (time, quote) of the last close the broker refused


def _close_at_day_end(pos: dict, trade: TradeInfo) -> None:
    """A held gold trade: nothing moves until its closing time, then it is closed at market, winning or losing."""
    now = time.time()
    if now < trade.hold_until:
        return
    ticket, symbol = pos["ticket"], pos["symbol"]
    quote = _get_tick(symbol)
    last = _day_end_tries.get(ticket)
    # A closed market keeps its last quote, so wait for a new one instead of sending requests the broker can only refuse
    if last and (now - last[0] < DAY_END_RETRY_S or quote == last[1]):
        return
    logger.info(f"[{ticket}] {symbol} {pos['type'].upper()} | Day end: closing the held trade ({pos['profit']:.2f})")
    if close_position(ticket, symbol, pos["volume"], pos["type"], comment="Day end close"):
        _day_end_tries.pop(ticket, None)
        log_event("day_end_close", order_id=ticket, symbol=symbol, direction=pos["type"], profit=pos["profit"])
    else:
        _day_end_tries[ticket] = (now, quote)


# ── Position processing ──────────────────────────────────────────────────────

_JPY_PAIRS = {"USDJPY", "GBPJPY", "EURJPY", "AUDJPY", "CADJPY", "CHFJPY"}


def _process_one_position(pos: dict) -> None:
    """
    Evaluate a single registered trade and apply Phase 2 adaptive TP/SL if needed.
    Reads/writes from the shared `active_trades` registry.
    """
    ticket = pos["ticket"]
    symbol = pos["symbol"]
    direction = pos["type"]         # "buy" or "sell"
    current_sl = pos["sl"]
    current_tp = pos["tp"]
    is_buy = direction == "buy"

    trade = active_trades.get(ticket)
    if trade is None:
        s = get_settings()
        if pos["magic"] == s.magic_number and not pos["tp"] and _get_clean_symbol(symbol) == "XAUUSD":
            # Only a held trade has no take profit. Its record is gone (file deleted, new PC, MT5 was on another account)
            # and nothing else would ever close it, so track it again.
            logger.info(f"[{ticket}] {symbol} {direction.upper()} | Held gold trade found without a record: tracking it again")
            register_trade(ticket, "XAUUSD", direction, pos["price_open"], current_sl, 0.0,
                           hold_until=next_day_end(time.time(), s.gold_day_end_utc_min))
        return
    if trade.hold_until:
        _close_at_day_end(pos, trade)
        return
    if not get_settings().adaptive_sl_tp_enabled:
        # The customer turned adaptive SL & TP off: leave the signal's stop loss and take profit as they are
        return

    tick = _get_tick(symbol)
    if tick is None:
        return
    price = tick["bid"] if is_buy else tick["ask"]

    # Ensure entry_price always reflects the real broker position open price (fixes Market Execution 0.0 entry)
    if pos.get("price_open", 0.0) > 0 and (trade.entry_price <= 0 or abs(trade.entry_price - pos["price_open"]) > 1e-7):
        logger.info(
            f"[{ticket}] {symbol} {direction.upper()} | Syncing entry_price {trade.entry_price} -> {pos['price_open']} from MT5 position"
       )
        trade.entry_price = float(pos["price_open"])
        save_active_trades()

    entry = trade.entry_price
    tp1 = trade.initial_tp1
    tp_final = trade.tp2 if trade.tp2 is not None else tp1
    phase = trade.phase
    pip_size = _get_pip_size(symbol)

    settings = get_settings()

    # ── Noise floor ──────────────────────────────────────────────────────────
    # Every SL target below stays at least k × ATR(M1) from the current price, so normal 1-minute swings can't
    # stop out a trade the ladder just locked (the % steps alone left ~$0.6 of room on gold vs ~$1.4 ATR).
    # It only ever holds an SL back from moving closer; it never widens one.
    noise_gap = 0.0
    if settings.noise_floor_atr_mult > 0:
        if trade.atr <= 0:
            trade.atr = _m1_atr(symbol, settings.noise_floor_atr_period)
            if trade.atr > 0:
                save_active_trades()
                logger.info(
                    f"[{ticket}] {symbol} {direction.upper()} | ATR(M1) {trade.atr:.5f} -> SL kept at least "
                    f"{settings.noise_floor_atr_mult * trade.atr:.5f} from price"
               )
        noise_gap = settings.noise_floor_atr_mult * trade.atr

    def floor(target_sl: float) -> float:
        if noise_gap <= 0:
            return target_sl
        return min(target_sl, price - noise_gap) if is_buy else max(target_sl, price + noise_gap)

    if phase == PHASE_INITIAL:
        # BUY: price moves up toward TP1; SELL: price moves down toward TP1
        move_to_tp1 = abs(tp1 - entry)
        threshold_60 = round((entry + move_to_tp1 * settings.phase1_trigger_pct) if is_buy else (entry - move_to_tp1 * settings.phase1_trigger_pct), 6)

        triggered_60 = (price >= threshold_60) if is_buy else (price <= threshold_60)
        if triggered_60:
            locked_sl = floor((entry + move_to_tp1 * settings.phase1_lock_pct) if is_buy else (entry - move_to_tp1 * settings.phase1_lock_pct))

            success, applied_sl, applied_tp = _modify_position(ticket, symbol, direction, locked_sl, current_tp, current_sl, current_tp, stage="phase1_60", price=price)
            trade.phase = PHASE_PARTIAL_LOCK
            if success:
                trade.current_sl = applied_sl
                trade.current_tp = applied_tp
                current_sl = applied_sl
                current_tp = applied_tp
                logger.info(f"[{ticket}] {symbol} {direction.upper()} | Phase 1 lock SL applied (+{settings.phase1_lock_pct:.0%} TP1 distance) | applied_sl={applied_sl:.5f} (target={locked_sl:.5f}) price={price:.5f}")
            else:
                logger.info(f"[{ticket}] {symbol} {direction.upper()} | Phase 1 (60% TP1) reached at price={price:.5f}; transitioning to PHASE_PARTIAL_LOCK (SL already at {current_sl:.5f})")
            save_active_trades()
            phase = trade.phase

        elif settings.early_risk_reduction_enabled:
            # 2. Check 50% trigger (Lock 25% TP1 profit)
            threshold_50 = round((entry + move_to_tp1 * settings.early_step_50_trigger_pct) if is_buy else (entry - move_to_tp1 * settings.early_step_50_trigger_pct), 6)
            triggered_50 = (price >= threshold_50) if is_buy else (price <= threshold_50)

            if triggered_50:
                lock_50_sl = floor((entry + move_to_tp1 * settings.early_step_50_lock_pct) if is_buy else (entry - move_to_tp1 * settings.early_step_50_lock_pct))
                success, applied_sl, _ = _modify_position(ticket, symbol, direction, lock_50_sl, current_tp, current_sl, current_tp, stage="early_50", price=price)
                if success:
                    trade.current_sl = applied_sl
                    save_active_trades()
                    logger.info(f"[{ticket}] {symbol} {direction.upper()} | Early 50% TP1 move | SL locked at +{settings.early_step_50_lock_pct:.0%} profit ({applied_sl:.5f}) at price {price:.5f}")

            else:
                # 3. Check 40% trigger (Lock 10% TP1 profit)
                threshold_40 = round((entry + move_to_tp1 * settings.early_step_40_trigger_pct) if is_buy else (entry - move_to_tp1 * settings.early_step_40_trigger_pct), 6)
                triggered_40 = (price >= threshold_40) if is_buy else (price <= threshold_40)

                if triggered_40:
                    lock_40_sl = floor((entry + move_to_tp1 * settings.early_step_40_lock_pct) if is_buy else (entry - move_to_tp1 * settings.early_step_40_lock_pct))
                    success, applied_sl, _ = _modify_position(ticket, symbol, direction, lock_40_sl, current_tp, current_sl, current_tp, stage="early_40", price=price)
                    if success:
                        trade.current_sl = applied_sl
                        save_active_trades()
                        logger.info(f"[{ticket}] {symbol} {direction.upper()} | Early 40% TP1 move | SL locked at +{settings.early_step_40_lock_pct:.0%} profit ({applied_sl:.5f}) at price {price:.5f}")

                else:
                    # 4. Check 30% trigger (Lock 5% TP1 profit)
                    threshold_30 = round((entry + move_to_tp1 * settings.early_step_30_trigger_pct) if is_buy else (entry - move_to_tp1 * settings.early_step_30_trigger_pct), 6)
                    triggered_30 = (price >= threshold_30) if is_buy else (price <= threshold_30)

                    if triggered_30:
                        lock_30_sl = floor((entry + move_to_tp1 * settings.early_step_30_lock_pct) if is_buy else (entry - move_to_tp1 * settings.early_step_30_lock_pct))
                        success, applied_sl, _ = _modify_position(ticket, symbol, direction, lock_30_sl, current_tp, current_sl, current_tp, stage="early_30", price=price)
                        if success:
                            trade.current_sl = applied_sl
                            save_active_trades()
                            logger.info(f"[{ticket}] {symbol} {direction.upper()} | Early 30% TP1 move | SL locked at +{settings.early_step_30_lock_pct:.0%} profit ({applied_sl:.5f}) at price {price:.5f}")

                    else:
                        # 5. Check 25% trigger (Lock 2% TP1 profit)
                        threshold_25 = round((entry + move_to_tp1 * settings.early_step_25_trigger_pct) if is_buy else (entry - move_to_tp1 * settings.early_step_25_trigger_pct), 6)
                        triggered_25 = (price >= threshold_25) if is_buy else (price <= threshold_25)

                        if triggered_25:
                            lock_25_sl = floor((entry + move_to_tp1 * settings.early_step_25_lock_pct) if is_buy else (entry - move_to_tp1 * settings.early_step_25_lock_pct))
                            success, applied_sl, _ = _modify_position(ticket, symbol, direction, lock_25_sl, current_tp, current_sl, current_tp, stage="early_25", price=price)
                            if success:
                                trade.current_sl = applied_sl
                                save_active_trades()
                                logger.info(f"[{ticket}] {symbol} {direction.upper()} | Early 25% TP1 move | SL locked at +{settings.early_step_25_lock_pct:.0%} profit ({applied_sl:.5f}) at price {price:.5f}")

                        else:
                            # 6. Check 20% trigger (Cut SL risk by 50%)
                            threshold_20 = round((entry + move_to_tp1 * settings.early_risk_cut_trigger_pct) if is_buy else (entry - move_to_tp1 * settings.early_risk_cut_trigger_pct), 6)
                            triggered_20 = (price >= threshold_20) if is_buy else (price <= threshold_20)

                            if triggered_20 and trade.initial_sl > 0:
                                initial_risk = abs(entry - trade.initial_sl)
                                risk_cut_sl = floor((entry - initial_risk * 0.50) if is_buy else (entry + initial_risk * 0.50))
                                success, applied_sl, _ = _modify_position(ticket, symbol, direction, risk_cut_sl, current_tp, current_sl, current_tp, stage="risk_cut_20", price=price)
                                if success:
                                    trade.current_sl = applied_sl
                                    save_active_trades()
                                    logger.info(f"[{ticket}] {symbol} {direction.upper()} | Early risk reduction (20% TP1 move) | SL cut 50% closer to Entry ({applied_sl:.5f}) at price {price:.5f}")

    if phase == PHASE_PARTIAL_LOCK:
        move_to_tp1 = abs(tp1 - entry)
        near_tp1 = abs(tp1 - price) <= move_to_tp1 * settings.monitor_tp1_proximity_pct
        hit_tp1 = (price >= tp1) if is_buy else (price <= tp1)
        
        if near_tp1 or hit_tp1:
            locked_sl = floor((entry + move_to_tp1 * settings.phase2_lock_pct) if is_buy else (entry - move_to_tp1 * settings.phase2_lock_pct))
            
            # Determine initial extended TP for Phase 3
            if trade.tp2 is not None:
                initial_tp_final = trade.tp2
            else:
                initial_tp_final = (tp1 + move_to_tp1) if is_buy else (tp1 - move_to_tp1)

            success, applied_sl, applied_tp = _modify_position(ticket, symbol, direction, locked_sl, initial_tp_final, current_sl, current_tp, stage="tp1_hit", price=price)
            if success:
                trade.phase = PHASE_TP1_HIT
                trade.current_sl = applied_sl
                trade.current_tp = applied_tp
                trade.triggered_at = price
                save_active_trades()
                logger.info(f"[{ticket}] {symbol} {direction.upper()} | TP1 hit/approached, extending TP | locked_sl={applied_sl:.5f} tp_final={applied_tp:.5f} price={price:.5f}")
        else:
            # SL trails: maintain the trigger-to-lock distance (e.g. 75% - 50% = 25% of TP1 distance)
            sl_distance_pct = settings.phase1_trigger_pct - settings.phase1_lock_pct
            sl_distance = move_to_tp1 * sl_distance_pct
            new_sl = floor((price - sl_distance) if is_buy else (price + sl_distance))

            success, applied_sl, _ = _modify_position(ticket, symbol, direction, new_sl, current_tp, current_sl, current_tp, stage="partial_trail", price=price)
            if success:
                trade.current_sl = applied_sl
                save_active_trades()
                logger.debug(f"[{ticket}] {symbol} {direction.upper()} | PHASE_PARTIAL_LOCK trailing SL updated | new_sl={applied_sl:.5f} price={price:.5f}")

    elif phase == PHASE_TP1_HIT:
        # Trail SL: trail at settings.trailing_sl_pct of entry-to-TP2 total move distance
        move_to_tp_final = abs(tp_final - entry)
        trailing_distance = move_to_tp_final * settings.trailing_sl_pct
        new_sl = (price - trailing_distance) if is_buy else (price + trailing_distance)

        # Force SL to be at least initial_tp1 once price clears it
        if is_buy:
            if new_sl < tp1:
                new_sl = tp1
        else:
            if new_sl > tp1:
                new_sl = tp1
        new_sl = floor(new_sl)

        # Trail TP one step ahead of price, but only once price is within half a step of it. Moving it on every tick
        # sent a modify request almost every poll (5,737 of 6,612 in the VPS logs); a 12-month gold replay gives the
        # same profit either way. Keeping it fixed at TP2 instead cost profit in the same replay.
        if trade.tp2 is not None:
            tp_distance = abs(trade.tp2 - tp1)
        else:
            tp_distance = abs(tp1 - entry)
        room = (current_tp - price) if is_buy else (price - current_tp)
        new_tp = ((price + tp_distance) if is_buy else (price - tp_distance)) if room < tp_distance * 0.5 else current_tp

        success, applied_sl, applied_tp = _modify_position(ticket, symbol, direction, new_sl, new_tp, current_sl, current_tp, stage="tp1_trail", price=price)
        if success:
            trade.current_sl = applied_sl
            trade.current_tp = applied_tp
            save_active_trades()
            logger.info(f"[{ticket}] {symbol} {direction.upper()} | Trailing updated | new_sl={applied_sl:.5f} new_tp={applied_tp:.5f} price={price:.5f}")


_last_modify_at: dict[int, float] = {}  # ticket -> time.monotonic() of the last modify request


def _modify_position(
    ticket: int,
    symbol: str,
    direction: str,
    target_sl: float,
    target_tp: float,
    current_sl: float = 0.0,
    current_tp: float = 0.0,
    stage: str = "",
    price: float | None = None,
) -> tuple[bool, float, float]:
    """
    Send position modification to MT5 with retry resilience and SL clamping fallback.
    Returns (success: bool, applied_sl: float, applied_tp: float).
    """
    settings = get_settings()
    if settings.dry_run or mt5 is None or not mt5.terminal_info():
        return True, target_sl, target_tp

    best_sl_val = get_best_valid_sl(symbol, direction, target_sl, current_sl)
    best_sl: float = best_sl_val if best_sl_val is not None else current_sl

    best_tp_val = get_best_valid_tp(symbol, direction, target_tp, current_tp) if target_tp > 0 else current_tp
    best_tp: float = best_tp_val if best_tp_val is not None else current_tp

    # TP only ever moves forward (further into profit), same rule get_best_valid_sl enforces for the SL
    if current_tp > 0 and ((best_tp < current_tp) if direction == "buy" else (best_tp > current_tp)):
        best_tp = current_tp

    sym_info = mt5.symbol_info(symbol)
    point = sym_info.point if sym_info else 0.00001
    digits = sym_info.digits if sym_info else 5

    # Avoid unnecessary MT5 calls if no change (compared at broker precision, so float noise never sends a request)
    sl_same = best_sl == 0.0 or round(best_sl, digits) == round(current_sl, digits)
    tp_same = best_tp == 0.0 or round(best_tp, digits) == round(current_tp, digits)
    if sl_same and tp_same:
        return False, current_sl, current_tp

    # Broker rate limit: at most one burst of modify requests per position every modify_min_interval_s,
    # counted from the last request whether it succeeded or not (Vantage reset the account over modify spam)
    now = time.monotonic()
    if now - _last_modify_at.get(ticket, -1e9) < settings.modify_min_interval_s:
        return False, current_sl, current_tp
    _last_modify_at[ticket] = now

    for attempt in range(1, 4):
        req_sl = round(best_sl, digits)
        req_tp = round(best_tp, digits) if best_tp > 0.0 else 0.0

        request = {
            "action":    mt5.TRADE_ACTION_SLTP,
            "position":  ticket,
            "sl":        req_sl,
            "tp":        req_tp,
            "type_time": mt5.ORDER_TIME_GTC,
        }
        result = mt5.order_send(request)
        if result is None:
            logger.warning(f"[{ticket}] {symbol} {direction.upper()} | order_send returned None (attempt {attempt})")
            return False, current_sl, current_tp

        if result.retcode == mt5.TRADE_RETCODE_DONE:
            log_event(
                "sl_move", order_id=ticket, symbol=symbol, direction=direction, stage=stage, price=price,
                old_sl=current_sl, new_sl=req_sl, target_sl=target_sl, old_tp=current_tp, new_tp=req_tp,
           )
            if abs(req_sl - target_sl) > (1.0 * point):
                logger.debug(
                    f"[{ticket}] {symbol} {direction.upper()} | Resilient Profit Lock | Target SL {target_sl:.{digits}f} clamped to safe level {req_sl:.{digits}f} "
                    f"due to price proximity (MT5 position updated successfully)."
               )
            return True, req_sl, req_tp

        # Retcode 10016: Invalid Stops -> Retry with extra spread buffer
        if result.retcode == 10016:
            tick = _get_tick(symbol)
            m_price_str = f"bid={tick['bid']:.{digits}f}" if (tick and direction == "buy") else (f"ask={tick['ask']:.{digits}f}" if tick else "N/A")
            logger.warning(
                f"[{ticket}] {symbol} {direction.upper()} | MT5 rejected sl={req_sl:.{digits}f} at {m_price_str} (Invalid Stops 10016) | "
                f"attempt {attempt}/3 -> calculating safe fallback..."
           )
            if tick and sym_info:
                stops_level = sym_info.trade_stops_level
                pip_size = _get_pip_size(symbol)
                spread = abs(tick["ask"] - tick["bid"])
                min_distance = max((stops_level * point) + (spread * 1.5) + ((attempt * 3) * point), 5 * point)
                
                if direction == "buy":
                    # Stepping down SL away from market bid to guarantee MT5 acceptance
                    max_safe = tick["bid"] - min_distance
                    fallback_sl = round(min(req_sl - (3 * point), max_safe), digits)
                    if fallback_sl > (current_sl + (0.5 * pip_size) if current_sl > 0 else 0.0):
                        best_sl = fallback_sl
                    else:
                        break
                else:
                    # Stepping up SL away from market ask to guarantee MT5 acceptance
                    min_safe = tick["ask"] + min_distance
                    fallback_sl = round(max(req_sl + (3 * point), min_safe), digits)
                    if fallback_sl < (current_sl - (0.5 * pip_size) if current_sl > 0 else 999999.0):
                        best_sl = fallback_sl
                    else:
                        break
        else:
            # 10025 = "No changes": harmless, happens when the clamped level equals the current one
            log = logger.debug if result.retcode == 10025 else logger.warning
            log(
                f"[{ticket}] {symbol} {direction.upper()} | Modify position failed — retcode={result.retcode} ({result.comment})"
           )
            break

    return False, current_sl, current_tp


# ── Monitor loop ─────────────────────────────────────────────────────────────

async def _monitor_loop() -> None:
    """
    Background asyncio loop that polls open MT5 positions every monitor_poll_interval
    seconds and applies adaptive TP/SL trailing via the shared active_trades registry.
    """
    settings = get_settings()
    interval = settings.monitor_poll_interval
    logger.info(f"Trade monitor started — polling every {interval}s")

    while True:
        await asyncio.sleep(interval)
        try:
            positions = _get_open_positions()
            open_tickets = {pos["ticket"] for pos in positions}
            if settings.news_close_enabled and positions and news_guard.refresh_due():
                # The feed download (hourly) runs off the loop so position management never waits on it
                await asyncio.to_thread(news_guard.load_events)
            _guard_news(positions)
            _news_closed.intersection_update(open_tickets)
            _news_left.intersection_update(open_tickets)
            for pos in positions:
                if pos["ticket"] in _news_closed:
                    continue
                _process_one_position(pos)
            _sync_closed_positions(open_tickets)
        except Exception:
            logger.exception("Unexpected error in monitor loop")


# Positions closed before a release (skipped by the trailing logic), and losing ones already reported as left on their SL
_news_closed: set[int] = set()
_news_left: set[int] = set()


def _guard_news(positions: list[dict]) -> None:
    """Close the bot's profitable positions a few minutes before a high-impact release for their symbol."""
    settings = get_settings()
    if not settings.news_close_enabled or not positions:
        return
    events = news_guard.cached_events()
    for pos in positions:
        ticket = pos["ticket"]
        if pos["magic"] != settings.magic_number or ticket in _news_closed:
            continue
        trade = active_trades.get(ticket)
        if trade is not None and trade.hold_until:
            continue   # held gold rides through on its stop loss: banking only the winners cost a third of the replay's gain
        event = news_guard.upcoming_event(_get_clean_symbol(pos["symbol"]), events, settings.news_close_minutes_before)
        if event is None:
            continue
        what = news_guard.describe(event)
        if pos["profit"] > 0:
            logger.info(f"[{ticket}] {pos['symbol']} {pos['type'].upper()} | News guard: closing in profit ({pos['profit']:.2f}) before {what}")
            if close_position(ticket, pos["symbol"], pos["volume"], pos["type"], comment="News guard close"):
                _news_closed.add(ticket)
                log_event("news_close", order_id=ticket, symbol=pos["symbol"], direction=pos["type"], profit=pos["profit"], event=what)
        elif ticket not in _news_left:
            # Re-checked every cycle: closed if it turns profitable before the release; reported once
            _news_left.add(ticket)
            logger.info(f"[{ticket}] {pos['symbol']} {pos['type'].upper()} | News guard: losing ({pos['profit']:.2f}), left on its SL through {what}")
            log_event("news_left", order_id=ticket, symbol=pos["symbol"], direction=pos["type"], profit=pos["profit"], event=what)


def _sync_closed_positions(open_tickets: set[int]) -> None:
    """
    Remove any registered trades that are no longer open in MT5.
    Call this at the end of each monitor cycle.
    """
    settings = get_settings()
    if settings.dry_run or mt5 is None or not mt5.terminal_info():
        return

    stale = [tid for tid in active_trades if tid not in open_tickets]
    for tid in stale:
        # MT5 can take a few cycles to show the closing deal (seen on news / flip closes): retry before giving up
        tries = _close_tries.get(tid, 0)
        if not _log_trade_close(tid, final=tries >= CLOSE_LOG_TRIES):
            _close_tries[tid] = tries + 1
            continue
        _close_tries.pop(tid, None)
        unregister_trade(tid)


_close_tries: dict[int, int] = {}
CLOSE_LOG_TRIES = 20  # monitor cycles (~10 s) to wait for the closing deal


_DEAL_REASONS = {0: "client", 1: "mobile", 2: "web", 3: "bot", 4: "SL", 5: "TP", 6: "stop_out"}


def _log_trade_close(ticket: int, final: bool = True) -> bool:
    """
    Log how a position closed (exit price, reason, profit) using MT5 deal history. Never raises.
    False when the closing deal isn't in the history yet and `final` is False (nothing logged, try again later).
    """
    trade = active_trades.get(ticket)
    detail = ""
    logged = False
    try:
        deals = (mt5.history_deals_get(position=ticket) or []) if mt5 is not None else []
        outs = [d for d in deals if d.entry == mt5.DEAL_ENTRY_OUT]
        ins = [d for d in deals if d.entry == mt5.DEAL_ENTRY_IN]
        if outs and trade is not None:
            last = outs[-1]
            volume = sum(d.volume for d in outs)
            exit_price = sum(d.price * d.volume for d in outs) / volume if volume else last.price
            profit = sum(d.profit + d.commission + d.swap for d in outs)
            reason = _DEAL_REASONS.get(last.reason, str(last.reason))
            held_min = (last.time - ins[0].time) / 60 if ins else None
            move = (exit_price - trade.entry_price) if trade.direction == "buy" else (trade.entry_price - exit_price)
            held = f" held={held_min:.1f}m" if held_min is not None else ""
            detail = (
                f" | {trade.symbol} {trade.direction.upper()} entry={trade.entry_price} exit={exit_price} "
                f"reason={reason} profit={profit:.2f} move={move:.5f} last_phase={trade.phase}{held}"
           )
            log_event(
                "trade_close", order_id=ticket, symbol=trade.symbol, direction=trade.direction,
                entry_price=trade.entry_price, exit_price=exit_price, reason=reason, profit=round(profit, 2),
                move=move, last_phase=trade.phase, final_sl=trade.current_sl, initial_sl=trade.initial_sl,
                tp1=trade.initial_tp1, tp2=trade.tp2, held_minutes=round(held_min, 2) if held_min is not None else None,
           )
            logged = True
    except Exception:
        logger.debug(f"[{ticket}] Could not read close details from MT5", exc_info=True)
    if not logged and not final:
        return False
    logger.info(f"[{ticket}] Removed from monitor — position closed{detail}")
    return True


_monitor_task: asyncio.Task | None = None


def start_monitor() -> bool:
    """Start the background monitor. Returns True if started, False if already running."""
    global _monitor_task
    if _monitor_task is not None and not _monitor_task.done():
        return False
    _monitor_task = asyncio.create_task(_monitor_loop())
    return True


def stop_monitor() -> bool:
    """Stop the background monitor. Returns True if stopped, False if was not running."""
    global _monitor_task
    if _monitor_task is None or _monitor_task.done():
        return False
    _monitor_task.cancel()
    _monitor_task = None
    return True


def monitor_status() -> dict:
    """Return current monitor status and all tracked trades."""
    running = _monitor_task is not None and not _monitor_task.done()
    trades_list = [
        {
            "order_id":    t.order_id,
            "symbol":      t.symbol,
            "direction":   t.direction,
            "entry":       t.entry_price,
            "phase":       t.phase,
            "initial_sl":  t.initial_sl,
            "current_sl":  t.current_sl,
            "initial_tp1": t.initial_tp1,
            "current_tp":  t.current_tp,
            "tp2":         t.tp2,
        }
        for t in active_trades.values()
    ]
    return {
        "running": running,
        "tracked_trades": trades_list,
    }
