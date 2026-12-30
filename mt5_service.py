"""
MetaTrader 5 service layer.
Handles MT5 connection, trade execution, spacing checks, and risk management.
"""
import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None
import logging
from typing import Any

from config import canonical_symbol, get_settings
from schemas import TradeInfo, PHASE_INITIAL, TradeRequest, TradeResponse


logger = logging.getLogger(__name__)


def log_event(kind: str, **fields: Any) -> None:
    """
    Append one structured event to the events file (JSON Lines) for later analysis.
    Never raises — event logging must not interfere with trading.
    """
    try:
        path = get_settings().events_file
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        record = {
            "ts": datetime.now().isoformat(timespec="milliseconds"),
            "utc": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "kind": kind,
            **fields,
        }
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, default=str) + "\n")
    except Exception:
        logger.debug(f"Failed to write {kind} event", exc_info=True)


class MT5ConnectionError(Exception):
    """Raised when MT5 connection fails."""
    pass


class MT5TradeError(Exception):
    """Raised when a trade execution fails."""
    pass


def connect_mt5() -> bool:
    """
    Initialize MT5 connection using credentials from config.
    Returns True on success, raises MT5ConnectionError on failure.
    """
    settings = get_settings()

    if settings.dry_run:
        logger.info(f"⚡ [DRY-RUN MODE] MT5 connection simulated successfully for server: {settings.mt5_server or 'DEMO'}")
        return True

    if not settings.mt5_login or not settings.mt5_password or not settings.mt5_server:
        if getattr(settings, "portal_mode", False):
            # Desktop app: attach to the MetaTrader 5 terminal the customer already has open and logged
            # in — no account number, password or server typed into our app. The password never leaves MT5.
            init_kwargs = {}
            if settings.mt5_terminal_path:
                init_kwargs["path"] = settings.mt5_terminal_path
            if not mt5.initialize(**init_kwargs):
                raise MT5ConnectionError(
                    "Couldn't reach MetaTrader 5. Open MT5, log in to your broker account, then click Start trading.")
            info = mt5.account_info()
            if info is None:
                mt5.shutdown()
                raise MT5ConnectionError(
                    "MetaTrader 5 is open but not logged in. Log in to your broker account in MT5, then click Start trading.")
            logger.info(f"MT5 connected (attached to the open terminal). Account: {info.login}, server: {info.server}")
            if _money_divisor() > 1:
                logger.info("Cent account: balance and profit are divided by 100, so the USD limits are real dollars")
            return True
        logger.warning(
            "MT5 credentials not configured. Running in Dry-Run simulation mode."
        )
        return True

    logger.info(f"Connecting to MT5 server: {settings.mt5_server}")

    init_kwargs = {}
    if settings.mt5_terminal_path:
        init_kwargs["path"] = settings.mt5_terminal_path

    if not mt5.initialize(**init_kwargs):
        error_code = mt5.last_error()
        logger.warning(f"MT5 initialize() failed (Error: {error_code}) — switching to Dry-Run simulation mode.")
        return True

    logged_in = mt5.login(
        login=settings.mt5_login,
        password=settings.mt5_password,
        server=settings.mt5_server,
    )

    if not logged_in:
        error_code = mt5.last_error()
        mt5.shutdown()
        logger.warning(f"MT5 login failed (Error: {error_code}) — switching to Dry-Run simulation mode.")
        return True

    logger.info(f"MT5 connected successfully. Account: {settings.mt5_login}")
    if _money_divisor() > 1:
        logger.info("Cent account: balance and profit are divided by 100, so the USD limits are real dollars")
    return True


def disconnect_mt5() -> None:
    """Shutdown MT5 connection."""
    try:
        mt5.shutdown()
    except Exception:
        pass
    logger.info("MT5 disconnected.")


_resolved_symbol_cache: dict[str, str] = {}

# Account currencies that are counted in cents
_CENT_CURRENCIES = {"USC", "EUC", "GBC", "AUC"}
# How brokers mark a cent instrument: XAUUSD.sc, XAUUSD.c, XAUUSD-c, XAUUSD.cent, XAUUSDcent, XAUUSDc
_CENT_NAME = re.compile(r"(?:[.\-_](?i:s?c|cent)|(?i:cent)|c)$")

def _is_dated_contract(info: Any) -> bool:
    """Futures can pass as CFDs in calc mode and carry no expiry (XAU.F26.m), so the path and name are checked too."""
    return (
        bool(info.expiration_time)
        or "futur" in info.path.lower()
        or re.search(r"[.\-_][A-Za-z]{1,3}\d{2}(?![A-Za-z0-9])", info.name) is not None
    )


def _broker_symbols(canonical: str) -> list[Any]:
    """
    Ask MT5 for every instrument that is `canonical` under the broker's naming, best first.
    A broker can list several (Prorex has XAUUSD and XAUUSD.m), so the order is fixed rather than
    price-based: fully tradeable, then matching the account type (cent names on a cent account, the
    others on a standard one), then in Market Watch, then named with the pair code over an alias like
    GOLD, then suffixed over plain, as the suffix marks the account's own instrument.
    A restart must not move the bot to a different symbol.
    """
    disabled_mode = getattr(mt5, "SYMBOL_TRADE_MODE_DISABLED", 0)
    full_mode = getattr(mt5, "SYMBOL_TRADE_MODE_FULL", 4)
    matches = [
        info for info in (mt5.symbols_get() or ())
        if canonical_symbol(info.name) == canonical and info.trade_mode != disabled_mode and not _is_dated_contract(info)
    ]
    cent = _money_divisor() > 1
    return sorted(matches, key=lambda s: (
        s.trade_mode != full_mode, bool(_CENT_NAME.search(s.name)) != cent, not s.visible, canonical not in s.name.upper(), s.name == canonical, s.name,
    ))


def _filling_mode(symbol: str) -> int:
    """Pick a filling mode the broker accepts for this symbol: its filling_mode is a bitmask of FOK=1, IOC=2."""
    flags = getattr(mt5.symbol_info(symbol), "filling_mode", 0)
    if flags & 2:
        return mt5.ORDER_FILLING_IOC
    if flags & 1:
        return mt5.ORDER_FILLING_FOK
    return mt5.ORDER_FILLING_RETURN


def _broker_volume(symbol: str, volume: float) -> float:
    """
    Fit the configured lot to the broker's limits for this symbol, which differ by broker and account type.
    Only ever rounds down: a lot under the minimum is refused, as raising it would risk more than configured.
    """
    info = mt5.symbol_info(symbol)
    if info is None:
        return volume

    capped = min(volume, info.volume_max) if info.volume_max else volume
    step = info.volume_step or 0.01
    fitted = round(math.floor(capped / step + 1e-9) * step, 8)
    if fitted < info.volume_min:
        raise MT5TradeError(
            f"Lot {volume} for {symbol} is below the broker minimum {info.volume_min}. "
            f"Raise this symbol's volume in .env to trade it."
        )
    if fitted != volume:
        logger.warning(
            f"Lot for {symbol} adjusted {volume} -> {fitted} (broker min={info.volume_min} "
            f"max={info.volume_max} step={info.volume_step})"
        )
    return fitted


def resolve_symbol(symbol: str) -> str:
    """
    Resolve a symbol name to the broker's exact MT5 tradeable symbol by reading the broker's own
    symbol list (e.g. XAUUSD -> XAUUSD.m), so a new broker naming needs no code change.
    A cached name is re-checked because the broker can drop it while the bot is running.
    """
    if mt5 is None or get_settings().dry_run:
        return symbol

    cached = _resolved_symbol_cache.get(symbol)
    if cached is not None and mt5.symbol_info(cached) is not None:
        return cached

    matches = _broker_symbols(canonical_symbol(symbol))
    for info in matches:
        if mt5.symbol_select(info.name, True) and mt5.symbol_info_tick(info.name) is not None:
            _resolved_symbol_cache[symbol] = info.name
            logger.info(
                f"Resolved symbol '{symbol}' -> '{info.name}' (trade_mode={info.trade_mode}, "
                f"broker lists: {[m.name for m in matches]})"
            )
            return info.name

    logger.warning(f"No tradeable broker symbol found for '{symbol}' (broker lists: {[m.name for m in matches]})")
    return symbol


def open_trade(request: TradeRequest, magic: int | None = None) -> TradeResponse:
    """
    Execute a trade on MT5.
    Returns TradeResponse with order_id and executed price on success.
    Raises MT5TradeError on failure.
    `magic` overrides the bot's magic number (the test trade uses its own so nothing else manages it).
    """
    settings = get_settings()
    symbol = resolve_symbol(request.symbol)

    if settings.dry_run or not mt5.terminal_info():
        # Dry-run / macOS simulation execution
        simulated_ticket = int(time.time() * 1000) % 1000000 + 800000
        simulated_price = (request.sl + (request.tp or request.tp1)) / 2.0
        logger.info(
            f"⚡ [DRY-RUN TRADE EXECUTION SIMULATED] Ticket: #{simulated_ticket} | Symbol: {symbol} | "
            f"Type: {request.order_type.upper()} | Volume: {request.volume} | Price: {simulated_price:.5f} | "
            f"SL: {request.sl:.5f} | TP1: {request.tp1:.5f} | TP2: {request.tp_final}"
        )
        return TradeResponse(
            success=True,
            order_id=simulated_ticket,
            executed_price=simulated_price,
            message=f"[DRY-RUN] Simulated trade #{simulated_ticket} executed successfully for {symbol} {request.order_type.upper()}",
        )

    if not mt5.terminal_info():
        raise MT5ConnectionError("MT5 is not initialized. Call connect_mt5() first.")

    if not mt5.symbol_select(symbol):
        raise MT5TradeError(f"Symbol '{symbol}' not found or cannot be selected in MT5.")

    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        raise MT5TradeError(f"Failed to get tick data for '{symbol}'.")

    # ── Final pre-execution sanity check ─────────────────────────────────────────
    # Fail fast with a clear message rather than sending garbage to MT5.
    if request.order_type == "buy":
        if not (request.sl < tick.bid and (not request.tp or tick.ask < request.tp)):   # tp 0 = no take profit
            raise MT5TradeError(
                f"Pre-execution sanity failed for BUY {symbol}: "
                f"SL={request.sl} must be < Bid={tick.bid:.5f} and Ask={tick.ask:.5f} must be < TP={request.tp}."
            )
    else:
        if not (request.tp < tick.bid and tick.ask < request.sl):
            raise MT5TradeError(
                f"Pre-execution sanity failed for SELL {symbol}: "
                f"TP={request.tp} must be < Bid={tick.bid:.5f} and Ask={tick.ask:.5f} must be < SL={request.sl}."
            )

    action_type = mt5.TRADE_ACTION_DEAL
    order_type = mt5.ORDER_TYPE_BUY if request.order_type == "buy" else mt5.ORDER_TYPE_SELL
    price = tick.ask if request.order_type == "buy" else tick.bid
    volume = _broker_volume(symbol, request.volume)
    order_type_filling = _filling_mode(symbol)

    trade_request: dict[str, Any] = {
        "action": action_type,
        "symbol": symbol,
        "volume": volume,
        "type": order_type,
        "price": price,
        "sl": request.sl,
        "tp": request.tp,
        "deviation": settings.default_deviation,
        "magic": settings.magic_number if magic is None else magic,
        "comment": request.comment if request.comment is not None else settings.default_comment,
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": order_type_filling,
    }

    # Never send an order the account can't afford: the broker counts every "no money" rejection against us
    needed = mt5.order_calc_margin(order_type, symbol, volume, price)
    account = mt5.account_info()
    if needed is not None and account is not None and needed > account.margin_free:
        raise MT5TradeError(
            f"Insufficient margin for {symbol}: need {needed:.2f}, free {account.margin_free:.2f}. Order not sent."
        )

    logger.info(
        f"Executing trade | symbol={symbol} volume={volume} "
        f"type={request.order_type} price={price} sl={request.sl} tp={request.tp} "
        f"comment={trade_request['comment']}"
    )

    result = mt5.order_send(trade_request)

    if result is None:
        raise MT5TradeError(
            f"order_send() returned None. Error code: {mt5.last_error()}"
        )

    if result.retcode != mt5.TRADE_RETCODE_DONE:
        raise MT5TradeError(
            f"Trade failed. Retcode={result.retcode} ({result.comment})"
        )

    # On Market Execution accounts (e.g. Vantage .sc cent pairs), result.price in MqlTradeResult is often 0.0.
    # Resolve actual fill price from the opened position or deal, falling back to the requested market price.
    fill_price = float(result.price) if (result.price and result.price > 0) else 0.0
    if fill_price <= 0.0:
        pos_list = mt5.positions_get(ticket=result.order)
        if pos_list and len(pos_list) > 0 and pos_list[0].price_open > 0:
            fill_price = float(pos_list[0].price_open)
    if fill_price <= 0.0 and getattr(result, "deal", 0) > 0:
        deals = mt5.history_deals_get(ticket=result.deal)
        if deals and len(deals) > 0 and deals[0].price > 0:
            fill_price = float(deals[0].price)
    if fill_price <= 0.0:
        fill_price = float(price)

    spread = tick.ask - tick.bid
    # >0 = filled worse than the price we sent
    slippage = (fill_price - price) if request.order_type == "buy" else (price - fill_price)
    logger.info(
        f"Trade executed | order_id={result.order} price={fill_price} (raw={result.price}) "
        f"volume={result.volume} retcode={result.retcode} | requested={price} spread={spread:.5f} slippage={slippage:.5f}"
    )
    log_event(
        "trade_open", order_id=result.order, symbol=symbol, direction=request.order_type, volume=result.volume,
        requested_price=price, fill_price=fill_price, spread=spread, slippage=slippage,
        sl=request.sl, tp1=request.tp1 if request.tp1 is not None else request.tp, tp2=request.tp_final,
        comment=trade_request["comment"],
    )

    # Adverse slippage: the fill is worse than the price the levels were measured from, which widens the SL and
    # shrinks the TP. Shift both by the slippage (one request, forward only) so the planned distances hold.
    info = mt5.symbol_info(symbol)
    shift = round(fill_price - price, info.digits) if info else 0.0
    if slippage > 0 and shift != 0:
        new_sl = round(request.sl + shift, info.digits)
        new_tp = round(request.tp + shift, info.digits) if request.tp else 0.0
        if getattr(modify_position_sl_tp(result.order, new_sl, new_tp), "retcode", None) == mt5.TRADE_RETCODE_DONE:
            request.sl, request.tp = new_sl, new_tp
            if request.tp1 is not None:
                request.tp1 = round(request.tp1 + shift, info.digits)
            if request.tp_final is not None:
                request.tp_final = round(request.tp_final + shift, info.digits)
            logger.info(f"Levels shifted {shift:+.{info.digits}f} for slippage | order_id={result.order} sl={new_sl} tp={new_tp}")

    return TradeResponse(
        success=True,
        order_id=result.order,
        executed_price=fill_price,
        message=f"Order {result.order} executed successfully.",
    )


# ---------------------------------------------------------------------------
# ATR-based dynamic spacing
# ---------------------------------------------------------------------------

# ATR cache: {symbol: {"value": float, "timestamp": float}}
# Prevents recalculating ATR on every single request.
_atr_cache: dict[str, dict[str, float]] = {}

# How long (seconds) a cached ATR value is valid before refresh.
ATR_CACHE_TTL = 20.0

# Multiplier applied to ATR to derive the minimum distance per symbol.
# Higher = more conservative spacing; lower = tighter spacing allowed.
symbol_atr_multiplier: dict[str, float] = {
    "GBPUSD": 1.0,
    "EURUSD": 1.0,
    "USDJPY": 1.0,
    "AUDUSD": 1.0,
    "BTCUSD": 1.0,
    "XAUUSD": 1.0,
    "XAGUSD": 1.0,
}

# Fallback minimum distances (used if ATR fetch fails).
FALLBACK_MIN_DISTANCE: dict[str, float] = {
    "GBPUSD": 0.003,
    "EURUSD": 0.003,
    "USDJPY": 0.3,
    "AUDUSD": 0.003,
    "BTCUSD": 100.0,
    "XAUUSD": 1.0,
    "XAGUSD": 0.05,
}


def get_atr(symbol: str, timeframe: int = getattr(mt5, "TIMEFRAME_M5", 5), period: int = 14) -> float | None:
    """
    Calculate the Average True Range (ATR) for a given symbol.

    ATR is computed from M5 bars using Wilder's smoothing method (simple rolling mean
    of the True Range over `period` bars), matching the standard MT5 ATR indicator.

    Results are cached for ATR_CACHE_TTL seconds to avoid excessive MT5 calls.

    Args:
        symbol:    MT5 symbol, e.g. "BTCUSD"
        timeframe: MT5 timeframe constant (default: M5)
        period:    ATR lookback period (default: 14)

    Returns:
        Latest ATR value, or None if the symbol cannot be fetched.
    """
    now = time.time()
    cached = _atr_cache.get(symbol)

    if cached is not None and (now - cached["timestamp"]) < ATR_CACHE_TTL:
        return cached["value"]

    resolved_sym = resolve_symbol(symbol)
    rates = mt5.copy_rates_from_pos(resolved_sym, timeframe, 0, period + 1)
    if rates is None or len(rates) < period + 1:
        logger.warning(f"ATR fetch failed for {symbol} (resolved: {resolved_sym}): insufficient data")
        return None

    # MT5 on Windows returns numpy.void rows that don't expose named attributes.
    # Convert each row to a plain dict so .high / .low / .close always work.
    if hasattr(rates[0], "tolist"):
        rates = [row.tolist() for row in rates]

    tr_list: list[float] = []
    for i in range(1, len(rates)):
        row = rates[i]
        high = row.high if hasattr(row, "high") else row[2]
        low = row.low if hasattr(row, "low") else row[3]
        prev_close = rates[i - 1].close if hasattr(rates[i - 1], "close") else rates[i - 1][4]
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        tr_list.append(tr)

    if len(tr_list) < period:
        logger.warning(f"ATR fetch failed for {symbol}: not enough TR samples")
        return None

    atr = sum(tr_list[-period:]) / period

    if atr <= 0:
        logger.warning(f"ATR is zero or negative for {symbol}: {atr}")
        return None

    _atr_cache[symbol] = {"value": atr, "timestamp": now}
    logger.info(f"ATR={atr:.5f} cached for {symbol} (TTL={ATR_CACHE_TTL}s)")
    return atr


def get_dynamic_min_distance(symbol: str) -> float:
    """
    Return the minimum required price distance for a symbol using ATR.

    Formula: min_distance = ATR * symbol_atr_multiplier[symbol]

    Falls back to fixed values if ATR cannot be retrieved or is invalid.

    Args:
        symbol: MT5 symbol, e.g. "BTCUSD"

    Returns:
        Minimum distance in price units.
    """
    atr = get_atr(symbol)
    clean_sym = canonical_symbol(symbol)
    multiplier = symbol_atr_multiplier.get(symbol, symbol_atr_multiplier.get(clean_sym, 1.0))

    if atr is not None:
        min_dist = atr * multiplier
        logger.info(f"Dynamic spacing | symbol={symbol} atr={atr:.5f} multiplier={multiplier} min_distance={min_dist:.5f}")
        return min_dist

    # Fallback to fixed values
    fallback = FALLBACK_MIN_DISTANCE.get(symbol, FALLBACK_MIN_DISTANCE.get(clean_sym, 0.0))
    logger.warning(f"ATR unavailable for {symbol}, using fallback min_distance={fallback}")
    return fallback


SESSIONS_UTC = {
    "asia": (22, 9),      # Tokyo/Sydney (22:00 to 09:00 UTC)
    "london": (8, 16),    # London (08:00 to 16:00 UTC)
    "us": (13, 22),       # New York (13:00 to 22:00 UTC)
}


def _is_hour_in_session(hour: int, start: int, end: int) -> bool:
    """Return True if hour falls within start (inclusive) and end (exclusive)."""
    if start <= end:
        return start <= hour < end
    else:  # Crosses midnight (e.g., 22 to 9)
        return hour >= start or hour < end


# Why the last should_execute_trade() call returned False (read by the watcher for event logging)
last_skip_reason: str = ""


def should_execute_trade(
    symbol: str,
    direction: str,
    new_entry_price: float,
    active_trades_ref: dict[int, TradeInfo],
) -> bool:
    """
    Decide whether a new trade should be allowed.
    Enforces a limit of max_positions_per_symbol active positions per symbol.
    Also restricts buys and sells per symbol to max_buy_positions_per_symbol and max_sell_positions_per_symbol respectively.

    Args:
        symbol:           MT5 symbol, e.g. "GBPUSD"
        direction:        "buy" or "sell"
        new_entry_price:  proposed entry price from the signal
        active_trades_ref: reference to the shared active_trades dict

    Returns:
        True  → trade is allowed (fewer than limits for this symbol and direction)
        False → trade is blocked (limit reached)
    """
    global last_skip_reason
    settings = get_settings()
    last_skip_reason = ""

    # Local time restrictions check
    if settings.local_time_restriction_enabled:
        from datetime import time as dt_time
        local_now = datetime.now()
        current_time = local_now.time()

        try:
            sh, sm = map(int, settings.local_time_start.split(":"))
            eh, em = map(int, settings.local_time_end.split(":"))
            start_time = dt_time(sh, sm)
            end_time = dt_time(eh, em)
        except Exception:
            start_time = dt_time(10, 0)
            end_time = dt_time(20, 0)

        if start_time <= end_time:
            allowed = start_time <= current_time < end_time
        else:
            allowed = current_time >= start_time or current_time < end_time

        if not allowed:
            logger.warning(
                f"Trade blocked (local time restrictions): Current local time {local_now.strftime('%H:%M:%S')} "
                f"is outside the allowed window {settings.local_time_start} - {settings.local_time_end}."
            )
            last_skip_reason = "local_time"
            return False

        logger.debug(
            f"Local time check passed: Current local time {local_now.strftime('%H:%M:%S')} "
            f"is within the allowed window {settings.local_time_start} - {settings.local_time_end}."
        )

    # Session restrictions check
    if settings.session_restrictions_enabled:
        utc_now = datetime.now(timezone.utc)
        current_hour = utc_now.hour

        in_allowed = False
        in_avoid = False
        matched_allowed_sessions = []
        matched_avoid_sessions = []

        for sess_name, (start, end) in SESSIONS_UTC.items():
            if _is_hour_in_session(current_hour, start, end):
                if sess_name in settings.allowed_sessions:
                    in_allowed = True
                    matched_allowed_sessions.append(sess_name)
                if sess_name in settings.avoid_sessions:
                    in_avoid = True
                    matched_avoid_sessions.append(sess_name)

        if in_avoid:
            logger.warning(
                f"Trade blocked (session restrictions): Current time {utc_now.strftime('%H:%M:%S')} UTC "
                f"is within avoided session(s) {matched_avoid_sessions}."
            )
            last_skip_reason = "avoided_session"
            return False

        if not in_allowed:
            logger.warning(
                f"Trade blocked (session restrictions): Current time {utc_now.strftime('%H:%M:%S')} UTC "
                f"is not within any allowed session(s) {settings.allowed_sessions}."
            )
            last_skip_reason = "outside_allowed_session"
            return False

        logger.debug(
            f"Session check passed: Current time {utc_now.strftime('%H:%M:%S')} UTC is in allowed "
            f"session(s) {matched_allowed_sessions} and not in avoided sessions."
        )

    max_total = settings.max_positions_per_symbol
    max_buy = settings.max_buy_positions_per_symbol
    max_sell = settings.max_sell_positions_per_symbol

    resolved_sym = resolve_symbol(symbol)
    matching_symbols = {symbol, resolved_sym}

    # Map ticket ID to direction ("buy" or "sell")
    active_positions: dict[int, str] = {}

    # 1. Count positions in active_trades registry (preferred — no MT5 round-trip)
    for order_id, trade in active_trades_ref.items():
        if trade.symbol in matching_symbols:
            active_positions[order_id] = trade.direction.lower()

    # 2. Count positions in MT5 (covers trades opened outside this system)
    positions = mt5.positions_get() if mt5 is not None else None
    if positions is not None:
        for position in positions:
            if position.symbol in matching_symbols and position.magic == settings.magic_number:
                dir_str = "buy" if position.type == mt5.POSITION_TYPE_BUY else "sell"
                active_positions[position.ticket] = dir_str

    current_total = len(active_positions)
    # Check total positions limit per symbol
    if current_total >= max_total:
        logger.warning(
            f"Trade skipped: Symbol {symbol} has {current_total} active positions, "
            f"reaching/exceeding the total limit of {max_total}."
        )
        last_skip_reason = "max_total_positions"
        return False

    # Check direction-specific limits (max 5 buy, max 5 sell)
    target_dir = direction.lower()
    current_dir_count = sum(1 for d in active_positions.values() if d == target_dir)
    max_dir_allowed = max_buy if target_dir == "buy" else max_sell

    if current_dir_count >= max_dir_allowed:
        logger.warning(
            f"Trade skipped: Symbol {symbol} has {current_dir_count} active {target_dir.upper()} positions, "
            f"reaching/exceeding the direction limit of {max_dir_allowed}."
        )
        last_skip_reason = f"max_{target_dir}_positions"
        return False

    logger.info(
        f"Trade allowed: Symbol={symbol} direction={target_dir.upper()} has {current_dir_count}/{max_dir_allowed} active "
        f"and {current_total}/{max_total} total active positions."
    )
    return True


# ---------------------------------------------------------------------------
# Global risk management state (session-scoped)
# ---------------------------------------------------------------------------

_daily_start_balance: float | None = None
_daily_loss_limit_hit: bool = False
_daily_profit_target_hit: bool = False
_loss_limit_rule_at_hit: tuple[float, float] | None = None   # (pct, min_usd) in force when the loss limit fired
_last_reset_date: str | None = None

# Equity peak tracking (resets every trading session with daily metrics)
_peak_equity: float | None = None
EQUITY_DRAWDOWN_LIMIT = 0.10     # 10% drop from peak → block trading

# The session state above is saved here so a restart mid-session keeps the day's
# starting balance, equity peak and breaker flags instead of starting the day over.
DAILY_STATE_FILE = "daily_state.json"


def _save_daily_state() -> None:
    """Persist the current session's risk state (skipped in dry-run so tests can't overwrite it)."""
    if get_settings().dry_run or _last_reset_date is None:
        return
    state = {
        "date": _last_reset_date,
        "start_balance": _daily_start_balance,
        "peak_equity": _peak_equity,
        "loss_limit_hit": _daily_loss_limit_hit,
        "profit_target_hit": _daily_profit_target_hit,
        "loss_rule_at_hit": list(_loss_limit_rule_at_hit) if _loss_limit_rule_at_hit else None,
    }
    try:
        tmp = DAILY_STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, DAILY_STATE_FILE)
    except Exception as e:
        logger.warning(f"Could not save daily state: {e}")


def _restore_daily_state(today_str: str, is_past_start_time: bool) -> bool:
    """
    On startup, reload the saved session state if it belongs to the session that is
    still running: today's, or yesterday's when today's session hasn't started yet.
    Returns True if the state was restored.
    """
    global _daily_start_balance, _daily_loss_limit_hit, _daily_profit_target_hit, _last_reset_date, _peak_equity
    global _loss_limit_rule_at_hit
    if get_settings().dry_run or not os.path.exists(DAILY_STATE_FILE):
        return False
    try:
        with open(DAILY_STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        saved_date = state["date"]
        yesterday = (datetime.strptime(today_str, "%Y-%m-%d") - timedelta(days=1)).strftime("%Y-%m-%d")
        if not (saved_date == today_str or (saved_date == yesterday and not is_past_start_time)):
            return False
        if not state.get("start_balance"):
            return False
        _daily_start_balance = float(state["start_balance"])
        _peak_equity = float(state["peak_equity"]) if state.get("peak_equity") is not None else None
        _daily_loss_limit_hit = bool(state.get("loss_limit_hit"))
        _daily_profit_target_hit = bool(state.get("profit_target_hit"))
        r = state.get("loss_rule_at_hit")
        _loss_limit_rule_at_hit = (float(r[0]), float(r[1])) if r else None
        _last_reset_date = saved_date
    except Exception as e:
        logger.warning(f"Could not restore daily state ({e}) — starting a fresh session")
        return False
    logger.info(
        f"Daily state restored for session {saved_date} | starting_balance={_daily_start_balance:.2f} "
        f"peak_equity={_peak_equity} loss_limit_hit={_daily_loss_limit_hit} "
        f"profit_target_hit={_daily_profit_target_hit}"
    )
    log_event("day_state_restored", date=saved_date, start_balance=_daily_start_balance,
              peak_equity=_peak_equity, loss_limit_hit=_daily_loss_limit_hit,
              profit_target_hit=_daily_profit_target_hit)
    return True


def _money_divisor() -> float:
    """
    How many of the account's money units make one real unit: 100 on a cent account, otherwise 1.
    MT5 reports a cent account in cents, so without this a $5 limit would trigger at 5 real cents.
    An account whose lots are shrunk by contract size instead reports real dollars and needs no conversion.
    """
    mode = get_settings().cent_account.strip().lower()
    if mode in ("true", "false"):
        return 100.0 if mode == "true" else 1.0
    currency = str(getattr(mt5.account_info(), "currency", "")).upper()
    return 100.0 if currency in _CENT_CURRENCIES else 1.0


def _get_account_info() -> dict | None:
    """
    Pull live account metrics from MT5, in real money even on a cent account.
    Returns None if MT5 is unavailable or disconnected.
    """
    settings = get_settings()
    if settings.dry_run or not mt5.terminal_info():
        return {
            "balance": 10000.0,
            "equity": 10000.0,
            "margin": 0.0,
            "free_margin": 10000.0,
        }

    info = mt5.account_info()
    if info is None:
        logger.error("Failed to fetch MT5 account info")
        return None
    divisor = _money_divisor()
    return {
        "balance": info.balance / divisor,
        "equity": info.equity / divisor,
        "margin": info.margin / divisor,
        "free_margin": info.margin_free / divisor,
    }


def _reset_daily_metrics() -> None:
    """
    Snapshot the current balance as the reference point for the new trading session.
    Resets at the start of each local trading day (10:00 AM local time).
    """
    global _daily_start_balance, _daily_loss_limit_hit, _daily_profit_target_hit, _last_reset_date, _peak_equity
    global _loss_limit_rule_at_hit
    local_now = datetime.now()
    today_str = local_now.strftime("%Y-%m-%d")

    settings = get_settings()
    try:
        sh, sm = map(int, settings.local_time_start.split(":"))
    except Exception:
        sh, sm = 10, 0

    # Check if current local time is at or past the session start time (e.g. 10:00 AM)
    is_past_start_time = (local_now.hour > sh) or (local_now.hour == sh and local_now.minute >= sm)

    # After a restart, carry on with the session that is still running instead of resetting it
    if _last_reset_date is None and _restore_daily_state(today_str, is_past_start_time):
        return

    if _last_reset_date is None or (today_str > _last_reset_date and is_past_start_time):
        info = _get_account_info()
        if info is None:
            return
        # None means this process just started (a restart), not a new trading session
        reset_reason = "startup" if _last_reset_date is None else "new_session"
        _daily_start_balance = info["balance"]
        _daily_loss_limit_hit = False
        _daily_profit_target_hit = False
        _loss_limit_rule_at_hit = None
        _peak_equity = None          # reset equity peak watermark for the new session
        _last_reset_date = today_str
        logger.info(
            f"Daily metrics reset for {today_str} at {local_now.strftime('%H:%M:%S')} local time | "
            f"starting_balance={_daily_start_balance:.2f} (resets next trading session at {settings.local_time_start})"
        )
        log_event("day_start", date=today_str, start_balance=_daily_start_balance, reason=reset_reason)
        _save_daily_state()


def is_margin_safe(margin_threshold: float = 0.40) -> tuple[bool, dict | None]:
    """
    Block new trades if current margin usage is at or above the threshold.

    margin_usage = margin_used / (margin_used + free_margin)
    If margin_usage >= threshold → unsafe.

    Returns:
        (True, account_info)   → trading is safe
        (False, account_info)   → margin usage too high
    """
    info = _get_account_info()
    if info is None:
        return False, None

    total_margin = info["margin"] + info["free_margin"]
    if total_margin <= 0:
        # No open positions — trivially safe
        return True, info

    margin_usage = info["margin"] / total_margin

    if margin_usage >= margin_threshold:
        logger.warning(
            f"Margin usage too high | usage={margin_usage:.2%} threshold={margin_threshold:.2%} "
            f"margin={info['margin']:.2f} free_margin={info['free_margin']:.2f}"
        )
        return False, info

    logger.debug(
        f"Margin check passed | usage={margin_usage:.2%} threshold={margin_threshold:.2%} "
        f"margin={info['margin']:.2f} free_margin={info['free_margin']:.2f}"
    )
    return True, info


def is_drawdown_safe() -> tuple[bool, float | None]:
    """
    Check if daily drawdown limit has been reached.
    Calculates a dynamic loss limit = max(10% of day's peak/start baseline, $100.00 USD).
    If total loss from baseline reaches this limit, trading is paused for the remainder
    of the day, until 10:00 AM local time the next day.

    Returns:
        (True,  loss_percent) → trading is allowed
        (False, loss_percent) → daily loss limit reached, trading paused
    """
    global _daily_loss_limit_hit, _peak_equity
    settings = get_settings()
    if not settings.daily_drawdown_enabled:
        return True, None

    _reset_daily_metrics()

    if _daily_start_balance is None or _daily_start_balance <= 0:
        logger.warning("Daily start balance unavailable — allowing trades with caution")
        return True, None

    info = _get_account_info()
    if info is None:
        return False, None

    current_equity = info["equity"]

    # Update peak equity watermark
    if _peak_equity is None or current_equity > _peak_equity:
        _peak_equity = current_equity
        _save_daily_state()

    # Baseline is the highest between starting balance and peak equity
    baseline = max(_daily_start_balance, _peak_equity)

    # Dynamic drawdown limit: max(10% of baseline, $100 USD)
    drawdown_pct = settings.daily_drawdown_pct
    min_usd = settings.daily_drawdown_min_usd
    allowed_loss_usd = max(baseline * drawdown_pct, min_usd)

    # Include today's closed losses + floating PnL in the loss calculation
    closed_profit = _get_today_closed_profit()
    floating_profit = current_equity - info["balance"]
    today_total_pnl = closed_profit + floating_profit

    closed_floating_loss = -today_total_pnl if today_total_pnl < 0 else 0.0
    baseline_loss = baseline - current_equity if baseline > current_equity else 0.0
    current_loss_usd = max(closed_floating_loss, baseline_loss)
    loss_percent = current_loss_usd / baseline if baseline > 0 else 0.0

    global _loss_limit_rule_at_hit
    rule = (float(drawdown_pct), float(min_usd))
    if _daily_loss_limit_hit and _loss_limit_rule_at_hit is None:
        _loss_limit_rule_at_hit = rule   # hit under an older bot that didn't save the rule: treat it as this one
    if (_daily_loss_limit_hit and _loss_limit_rule_at_hit is not None and rule != _loss_limit_rule_at_hit
            and current_loss_usd < allowed_loss_usd):
        # The customer changed the limit in the app (stop -> edit -> start) to above today's loss -> resume.
        # Only a changed setting lifts it: a recovering account under the same limit stays paused for the day.
        _daily_loss_limit_hit = False
        _loss_limit_rule_at_hit = None
        _save_daily_state()
        logger.info(
            f"Daily loss limit raised (now ${allowed_loss_usd:.2f}) above today's loss ${current_loss_usd:.2f} "
            f"— resuming trading."
        )
        return True, loss_percent

    if _daily_loss_limit_hit:
        # Already announced when the limit was first reached — don't repeat on every poll
        logger.debug(
            f"Daily drawdown limit hit | trading paused until next session start at {settings.local_time_start} local time"
        )
        return False, loss_percent

    if current_loss_usd >= allowed_loss_usd:
        _daily_loss_limit_hit = True
        _loss_limit_rule_at_hit = rule
        _save_daily_state()
        logger.warning(
            f"Daily drawdown limit reached | loss=${current_loss_usd:.2f} (limit=${allowed_loss_usd:.2f}) "
            f"baseline=${baseline:.2f} current_equity=${current_equity:.2f} | "
            f"Trading paused until next session start at {settings.local_time_start} local time."
        )
        log_event("breaker", breaker="daily_drawdown", loss_usd=round(current_loss_usd, 2),
                  limit_usd=round(allowed_loss_usd, 2), baseline=baseline, equity=round(current_equity, 2))
        return False, loss_percent

    if current_loss_usd > 0:
        logger.debug(
            f"Daily drawdown check passed | loss=${current_loss_usd:.2f} (limit=${allowed_loss_usd:.2f}) "
            f"baseline=${baseline:.2f}"
        )

    return True, None


def is_equity_peak_safe(equity_drawdown_limit: float = EQUITY_DRAWDOWN_LIMIT) -> tuple[bool, dict | None]:
    """
    Track the intraday peak equity and block new trades if equity has dropped
    more than equity_drawdown_limit (default 10%) from that peak.

    The peak is updated every call so that a new higher equity reading resets
    thewatermark upward. The metric resets to None on the 24-hour boundary
    (handled by _reset_daily_metrics).

    Args:
        equity_drawdown_limit: fraction of peak equity that triggers a block (default 0.10)

    Returns:
        (True,  info_dict)  → trading is allowed
        (False, info_dict)  → equity has dropped too far from peak
    """
    info = _get_account_info()
    if info is None:
        return False, None

    current_equity = info["equity"]

    # Initialize peak on first call or after daily reset
    global _peak_equity
    if _peak_equity is None or current_equity > _peak_equity:
        _peak_equity = current_equity
        _save_daily_state()
        logger.info(
            f"Equity peak updated | peak={_peak_equity:.2f} current={current_equity:.2f}"
        )

    # Guard against division by zero (equity should never be 0 in practice)
    if _peak_equity is None or _peak_equity <= 0:
        logger.warning("Peak equity is zero or negative — allowing trades with caution")
        return True, info

    drawdown = (_peak_equity - current_equity) / _peak_equity

    if drawdown >= equity_drawdown_limit:
        logger.warning(
            f"Equity drawdown too deep | "
            f"peak={_peak_equity:.2f} current={current_equity:.2f} "
            f"drawdown={drawdown:.2%} limit={equity_drawdown_limit:.2%}"
        )
        return False, info

    logger.info(
        f"Equity peak check passed | "
        f"peak={_peak_equity:.2f} current={current_equity:.2f} "
        f"drawdown={drawdown:.2%}"
    )
    return True, info


def _get_today_closed_profit() -> float:
    """
    Query MT5 deal history for today's closed trade profit.
    Sums the profit of all closing deals (DEAL_ENTRY_OUT) since the
    local trading session start time (e.g. 10:00 AM Malaysia time).

    Calculates the server-to-local time offset dynamically so MT5 deal history
    queries match the exact local time window.
    """
    settings = get_settings()
    if settings.dry_run or mt5 is None:
        return 0.0
    try:
        sh, sm = map(int, settings.local_time_start.split(":"))
    except Exception:
        sh, sm = 10, 0

    local_now = datetime.now()
    local_session_start = local_now.replace(hour=sh, minute=sm, second=0, microsecond=0)
    if local_now < local_session_start:
        # Before today's session start (e.g. 02:00 with an 08:00 start) we are still in yesterday's session
        local_session_start -= timedelta(days=1)

    # Calculate MT5 server time offset dynamically
    # Newest tick of any traded symbol: on weekends EURUSD's last tick is Friday's, which put "today" a day or more back
    ticks = [mt5.symbol_info_tick(resolve_symbol(s)) for s in ("EURUSD", *settings.allowed_symbols)]
    newest = max((t.time for t in ticks if t), default=0)
    if newest > 0:
        server_now = datetime.fromtimestamp(newest)
        time_diff = server_now - local_now
    else:
        time_diff = timedelta(0)

    # Map local start and end times to MT5 server time
    server_session_start = local_session_start + time_diff
    server_end_time = (local_now + time_diff) + timedelta(hours=1)

    deals = mt5.history_deals_get(server_session_start, server_end_time)
    if deals is None or len(deals) == 0:
        return 0.0

    # DEAL_ENTRY_OUT (1) = closing deals only (excludes entries/deposits/withdrawals)
    closed_profit = sum(d.profit for d in deals if d.entry == mt5.DEAL_ENTRY_OUT) / _money_divisor()
    return round(closed_profit, 2)


def is_daily_profit_target_safe() -> tuple[bool, dict | None]:
    """
    Check if today's closed trade profit (from MT5 deal history) has reached
    the daily profit target ($50 USD or 5% of day's starting balance).
    Whichever target is reached first pauses trading for the remainder
    of the day, until 10:00 AM local time the next day.

    Uses mt5.history_deals_get() to sum closed P/L — this matches
    what the MT5 app shows as "Total" closed profit.

    Returns:
        (True,  info_dict)  → trading is allowed
        (False, info_dict)  → daily profit target reached, trading paused
    """
    global _daily_profit_target_hit
    settings = get_settings()
    if not settings.daily_profit_target_enabled:
        return True, None

    _reset_daily_metrics()

    info = _get_account_info()
    if info is None:
        return False, None

    closed_profit = _get_today_closed_profit()

    # Calculate percentage based on starting balance (if available)
    if _daily_start_balance is not None and _daily_start_balance > 0:
        profit_pct = closed_profit / _daily_start_balance
    else:
        profit_pct = 0.0

    target_usd = settings.daily_profit_target_usd
    target_pct = settings.daily_profit_target_pct

    hit_usd = closed_profit >= target_usd
    # A percentage of 0 means "no % target" (the desktop app's own dollar target sets it so)
    hit_pct = target_pct > 0 and profit_pct >= target_pct

    if _daily_profit_target_hit:
        if not (hit_usd or hit_pct):
            # The target was raised (.env or the app's settings) above today's closed profit -> resume trading
            _daily_profit_target_hit = False
            _save_daily_state()
            logger.info(
                f"Daily profit target raised (now ${target_usd:.2f}"
                + (f" / {target_pct:.1%}" if target_pct > 0 else "")
                + f") above today's closed profit ${closed_profit:.2f} — resuming trading."
            )
            return True, info
        # Already announced when the target was first reached — don't repeat on every poll
        logger.debug(
            f"Daily profit target hit | trading paused until next session start at {settings.local_time_start} local time"
        )
        return False, info

    if hit_usd or hit_pct:
        _daily_profit_target_hit = True
        _save_daily_state()
        if hit_usd and hit_pct:
            target_desc = f"both {target_usd:.2f} USD and {target_pct:.1%} equity targets"
        elif hit_usd:
            target_desc = f"{target_usd:.2f} USD target"
        else:
            target_desc = f"{target_pct:.1%} equity target"

        logger.warning(
            f"Daily profit target reached ({target_desc}) | "
            f"closed_profit={closed_profit:.2f} ({profit_pct:.2%} of start balance) | "
            f"Trading paused until next session start at {settings.local_time_start} local time."
        )
        log_event("breaker", breaker="daily_profit_target", closed_profit=closed_profit,
                  profit_pct=round(profit_pct, 4), target_usd=target_usd, target_pct=target_pct)
        return False, info

    if closed_profit > 0:
        logger.debug(
            f"Daily profit check passed | closed_profit={closed_profit:.2f} ({profit_pct:.2%}) "
            f"targets: {target_usd:.2f} USD / {target_pct:.1%}"
        )

    return True, info


def is_tp_distance_safe(
    symbol: str,
    direction: str,
    signal_entry: float,
    signal_tp1: float,
    current_price: float | None = None,
) -> tuple[bool, float | None]:
    """
    Check if the remaining TP1 distance from current market price is at least
    `min_remaining_tp_pct` (default 70%) of the signal's original TP1 distance.

    Prevents entering trades where market price has already moved close to TP1,
    which results in bad Risk:Reward ratios (e.g. risking $3.91 to win $0.29).

    Returns:
        (True, remaining_ratio)  → TP distance is sufficient, trade allowed
        (False, remaining_ratio) → TP distance too small, trade blocked
    """
    settings = get_settings()
    if settings.dry_run or mt5 is None:
        return True, None
    if not settings.min_remaining_tp_enabled:
        return True, None

    total_tp1_dist = abs(signal_tp1 - signal_entry)
    if total_tp1_dist <= 0:
        return True, None

    if current_price is None:
        resolved_sym = resolve_symbol(symbol)
        tick = mt5.symbol_info_tick(resolved_sym)
        if tick is None:
            logger.warning(f"Could not fetch tick for {symbol} (resolved: {resolved_sym}) to check TP distance")
            return False, None
        current_price = tick.ask if direction.lower() == "buy" else tick.bid

    is_buy = direction.lower() == "buy"
    remaining_dist = (signal_tp1 - current_price) if is_buy else (current_price - signal_tp1)
    remaining_ratio = remaining_dist / total_tp1_dist

    min_pct = settings.min_remaining_tp_pct

    if remaining_ratio < min_pct:
        logger.warning(
            f"Trade blocked (Insufficient TP1 distance) for {symbol} {direction.upper()} | "
            f"Only {remaining_ratio:.1%} of TP1 distance remaining (Minimum required: {min_pct:.0%}) | "
            f"Signal Entry={signal_entry:.5f}, Current Price={current_price:.5f}, TP1={signal_tp1:.5f}"
        )
        return False, remaining_ratio

    logger.info(
        f"TP1 distance check passed for {symbol} {direction.upper()} | "
        f"{remaining_ratio:.1%} of TP1 distance remaining (Minimum required: {min_pct:.0%}) | "
        f"Signal Entry={signal_entry:.5f}, Current Price={current_price:.5f}, TP1={signal_tp1:.5f}"
    )
    return True, remaining_ratio


# ── Trade registry ──────────────────────────────────────────────────────────────
# Single source of truth for all open trade metadata used by the adaptive SL/TP
# managers (async monitor in trade_monitor.py).
# Key: order_id (int), Value: TradeInfo

import json
import os
from schemas import TradeInfo, PHASE_INITIAL

active_trades: dict[int, TradeInfo] = {}
ACTIVE_TRADES_FILE = "active_trades.json"


def save_active_trades() -> None:
    """Save active trades to active_trades.json for persistence across restarts."""
    try:
        data = {
            str(oid): {
                "order_id": t.order_id,
                "symbol": t.symbol,
                "direction": t.direction,
                "entry_price": t.entry_price,
                "initial_sl": t.initial_sl,
                "initial_tp1": t.initial_tp1,
                "tp2": t.tp2,
                "phase": t.phase,
                "current_sl": t.current_sl,
                "current_tp": t.current_tp,
                "triggered_at": t.triggered_at,
                "atr": t.atr,
                "hold_until": t.hold_until,
            }
            for oid, t in active_trades.items()
        }
        # Save atomically
        temp_file = f"{ACTIVE_TRADES_FILE}.tmp"
        with open(temp_file, "w") as f:
            json.dump(data, f, indent=4)
        if os.path.exists(ACTIVE_TRADES_FILE):
            os.remove(ACTIVE_TRADES_FILE)
        os.rename(temp_file, ACTIVE_TRADES_FILE)
    except Exception as e:
        logger.error(f"Failed to save active trades: {e}")


def load_active_trades() -> None:
    """Load active trades from active_trades.json if it exists."""
    if not os.path.exists(ACTIVE_TRADES_FILE):
        return
    try:
        with open(ACTIVE_TRADES_FILE, "r") as f:
            data = json.load(f)
        for oid_str, val in data.items():
            oid = int(oid_str)
            active_trades[oid] = TradeInfo(
                order_id=val["order_id"],
                symbol=val["symbol"],
                direction=val["direction"],
                entry_price=val["entry_price"],
                initial_sl=val["initial_sl"],
                initial_tp1=val["initial_tp1"],
                tp2=val["tp2"],
                phase=val.get("phase", PHASE_INITIAL),
                current_sl=val.get("current_sl", val["initial_sl"]),
                current_tp=val.get("current_tp", val["initial_tp1"]),
                triggered_at=val.get("triggered_at", 0.0),
                atr=val.get("atr", 0.0),
                hold_until=val.get("hold_until", 0.0),
            )
        logger.info(f"Loaded {len(active_trades)} active trades from persistence.")
    except Exception as e:
        logger.error(f"Failed to load active trades: {e}")


def next_day_end(now: float, minute_of_day: int) -> float:
    """Epoch time of the first `minute_of_day` (UTC) after `now`: when a held gold trade is closed."""
    close = now // 86400 * 86400 + minute_of_day * 60
    return close if close > now else close + 86400


def register_trade(
    order_id: int,
    symbol: str,
    direction: str,
    entry_price: float,
    initial_sl: float,
    initial_tp1: float,
    tp2: float | None = None,
    hold_until: float = 0.0,
) -> None:
    """
    Register an open trade so the adaptive SL/TP managers can track it.
    Call this after a trade is successfully opened.
    """
    active_trades[order_id] = TradeInfo(
        order_id=order_id,
        symbol=symbol,
        direction=direction,
        entry_price=entry_price,
        initial_sl=initial_sl,
        initial_tp1=initial_tp1,
        tp2=tp2,
        phase=PHASE_INITIAL,
        current_sl=initial_sl,
        current_tp=0.0 if hold_until else initial_tp1,
        hold_until=hold_until,
    )
    save_active_trades()


def unregister_trade(order_id: int) -> bool:
    """
    Remove a trade from the registry (e.g. when it is closed).
    Returns True if the trade was removed, False if it wasn't tracked.
    """
    res = active_trades.pop(order_id, None) is not None
    if res:
        save_active_trades()
    return res


def modify_position_sl_tp(position_ticket: int, new_sl: float, new_tp: float | None = None) -> Any:
    """
    Modify SL/TP of an open position.

    Args:
        position_ticket: MT5 position ticket number
        new_sl: New stop loss price
        new_tp: New take profit price (optional — keeps existing TP if None)

    Returns:
        Result dict from mt5.order_send
    """
    request = {
        "action": mt5.TRADE_ACTION_SLTP,
        "position": position_ticket,
        "sl": new_sl,
        "tp": new_tp if new_tp is not None else 0.0,
    }
    logger.debug(
        f"Modifying position {position_ticket} | sl={new_sl} tp={new_tp}"
    )
    result = mt5.order_send(request)
    if result is None:
        logger.error(f"Modify returned None. Error: {mt5.last_error()}")
        return {}
    if result.retcode != mt5.TRADE_RETCODE_DONE:
        if result.retcode == 10016:
            logger.debug(f"Modify failed retcode={result.retcode} (Invalid stops)")
        else:
            logger.warning(
                f"Modify failed retcode={result.retcode} comment={result.comment}"
            )
    else:
        logger.info(
            f"Position {position_ticket} modified successfully | sl={new_sl} tp={new_tp}"
        )
    return result


def close_position(position_ticket: int, symbol: str, volume: float, direction: str, comment: str = "Direction flip close",
                   magic: int | None = None) -> bool:
    """
    Close an open MT5 position by sending an opposite market order.

    Args:
        position_ticket: MT5 position ticket number
        symbol:          Trading symbol, e.g. "GBPUSD"
        volume:          Position volume to close
        direction:       Original direction of the position ("buy" or "sell")

    Returns:
        True if the position was closed successfully, False otherwise.
    """
    # The position's own symbol, not a fresh resolve: it may sit on a sibling such as plain XAUUSD
    position = mt5.positions_get(ticket=position_ticket)
    resolved_sym = position[0].symbol if position else resolve_symbol(symbol)
    tick = mt5.symbol_info_tick(resolved_sym)
    if tick is None:
        logger.error(f"Cannot close position {position_ticket}: no tick data for {symbol} (resolved: {resolved_sym})")
        return False

    # Close a BUY by selling at bid, close a SELL by buying at ask
    if direction == "buy":
        close_type = mt5.ORDER_TYPE_SELL
        price = tick.bid
    else:
        close_type = mt5.ORDER_TYPE_BUY
        price = tick.ask

    request = {
        "action": mt5.TRADE_ACTION_DEAL,
        "symbol": resolved_sym,
        "volume": volume,
        "type": close_type,
        "position": position_ticket,
        "price": price,
        "deviation": get_settings().default_deviation,
        "magic": get_settings().magic_number if magic is None else magic,
        "comment": comment,
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": _filling_mode(resolved_sym),
    }

    logger.info(
        f"Closing position {position_ticket} | symbol={symbol} volume={volume} "
        f"direction={direction} price={price}"
    )

    result = mt5.order_send(request)
    if result is None:
        logger.error(f"Close returned None. Error: {mt5.last_error()}")
        return False

    if result.retcode != mt5.TRADE_RETCODE_DONE:
        logger.warning(
            f"Close failed retcode={result.retcode} comment={result.comment}"
        )
        return False

    # Unregister from active_trades
    unregister_trade(position_ticket)
    logger.info(f"Position {position_ticket} closed successfully.")
    return True


# ---------------------------------------------------------------------------
# Test trade (desktop app "Run test" button)
# ---------------------------------------------------------------------------

# Test orders carry their own magic number: the trade monitor and the news guard only manage settings.magic_number,
# so they never move or close a test position, and it never counts as one of the bot's trades.
TEST_MAGIC = 10999
TEST_COMMENT = "BS test trade"
TEST_LEVEL_PCT = 0.01        # dummy SL / TP sit 1% of price away (far enough for any broker's stop distance)
_MARKET_CLOSED_RETCODE = 10018


def _test_levels(info: Any, tick: Any) -> tuple[float, float]:
    """Dummy SL / TP for a test BUY: 1% of price away, wider if the broker's minimum stop distance or spread needs it."""
    spread = tick.ask - tick.bid
    stops = (getattr(info, "trade_stops_level", 0) or 0) * info.point
    dist = max(tick.ask * TEST_LEVEL_PCT, stops * 3, spread * 10)
    return round(tick.bid - dist, info.digits), round(tick.ask + dist, info.digits)


def _find_test_position(ticket: int, symbol: str) -> Any:
    """The test position: by ticket (hedging accounts), else the newest test-magic position on the symbol (netting)."""
    found = mt5.positions_get(ticket=ticket)
    if found:
        return found[0]
    mine = [p for p in (mt5.positions_get(symbol=symbol) or ()) if p.magic == TEST_MAGIC]
    return max(mine, key=lambda p: p.time_msc) if mine else None


def run_test_trade(symbols: list[str], close_attempts: int = 3) -> dict[str, Any]:
    """
    Prove this PC can execute a signal: open a BUY with dummy SL/TP on the first tradeable symbol, through the same
    open_trade() a real signal uses (lot, symbol name, filling mode, margin check), then close it straight away.

    Returns {"symbol", "ticket", "volume", "open_price", "closed", "pnl"} — pnl in real dollars (cent accounts /100).
    Raises MT5ConnectionError / MT5TradeError with a customer-readable message when the test can't run or fails.
    A position that could not be closed is reported (closed=False) so the user can close it in MT5.
    """
    settings = get_settings()
    if mt5 is None or settings.dry_run or not mt5.terminal_info():
        raise MT5ConnectionError("MetaTrader 5 is not connected. Open MT5, log in to your broker account, and try again.")
    if not symbols:
        raise MT5TradeError("Tick at least one pair to test.")

    problems: list[str] = []
    for sym in symbols:
        resolved = resolve_symbol(sym)
        info = mt5.symbol_info(resolved)
        tick = mt5.symbol_info_tick(resolved)
        if info is None or tick is None or not tick.ask or not tick.bid:
            problems.append(f"{sym}: not available at your broker")
            continue
        if info.trade_mode != getattr(mt5, "SYMBOL_TRADE_MODE_FULL", 4):
            problems.append(f"{sym}: trading is restricted for this symbol at your broker")
            continue
        # A netting account keeps one position per symbol: a test BUY would merge into an open trade there
        netting = getattr(mt5.account_info(), "margin_mode", None) == getattr(mt5, "ACCOUNT_MARGIN_MODE_RETAIL_NETTING", 0)
        if netting and mt5.positions_get(symbol=resolved):
            problems.append(f"{sym}: has an open position (netting account) — test skipped so it isn't touched")
            continue

        sl, tp = _test_levels(info, tick)
        request = TradeRequest(symbol=sym, order_type="buy", sl=sl, tp=tp, tp1=tp, comment=TEST_COMMENT)
        logger.info(f"TEST: opening a test BUY on {resolved} | lot={request.volume} sl={sl} tp={tp}")
        try:
            opened = open_trade(request, magic=TEST_MAGIC)
        except MT5TradeError as e:
            if f"Retcode={_MARKET_CLOSED_RETCODE}" in str(e):
                problems.append(f"{sym}: market is closed right now")
                continue
            raise

        ticket = int(opened.order_id or 0)
        position = _find_test_position(ticket, resolved)
        closed = False
        if position is not None:
            ticket = position.ticket
            for attempt in range(close_attempts):
                if close_position(position.ticket, resolved, position.volume, "buy",
                                  comment="BS test close", magic=TEST_MAGIC):
                    closed = True
                    break
                time.sleep(0.5)
        else:
            logger.warning(f"TEST: order #{ticket} filled but its position wasn't found — check MT5")

        pnl = None
        deals = mt5.history_deals_get(position=ticket) if closed else None
        if deals:
            raw = sum(float(d.profit) + float(getattr(d, "commission", 0.0)) + float(getattr(d, "swap", 0.0))
                      + float(getattr(d, "fee", 0.0)) for d in deals)
            pnl = round(raw / _money_divisor(), 2)

        result = {"symbol": resolved, "ticket": ticket, "volume": getattr(position, "volume", request.volume),
                  "open_price": opened.executed_price, "closed": closed, "pnl": pnl}
        log_event("test_trade", **result)
        if closed:
            logger.info(f"TEST: passed — opened and closed #{ticket} on {resolved}"
                        + (f" | result {pnl:+.2f} USD (spread cost)" if pnl is not None else ""))
        else:
            logger.error(f"TEST: opened #{ticket} on {resolved} but could NOT close it — close it manually in MT5")
        return result

    raise MT5TradeError("Could not run the test on any ticked pair:\n• " + "\n• ".join(problems))
