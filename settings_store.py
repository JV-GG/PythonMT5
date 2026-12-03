"""
Remember the customer's GUI settings between launches.

Stored in the Windows Credential Manager via keyring (same place as the device key), so the MT5
password is not left in a plain file; falls back to a 0600 file under ~/.beyondsignal when keyring is
unavailable. The customer chose to have their MT5 login remembered so they only click Start next time.
"""
from __future__ import annotations

import json
import os

from portal_link import _keyring  # reuse the same credential backend as the device key

_SERVICE = "BeyondSignalBot"
_ACCOUNT = "gui_settings"
FIELDS = ("mt5_login", "mt5_password", "mt5_server", "lot_size", "pairs", "pair_lots",
          "profit_target_on", "profit_target_usd", "loss_limit_on", "loss_limit_usd")

# Daily limits the customer starts with (the same dollar amounts the server rules used as their floor)
DEFAULT_PROFIT_TARGET_USD = 50.0
DEFAULT_LOSS_LIMIT_USD = 100.0
MAX_DAILY_LIMIT_USD = 1_000_000.0


def _settings_path() -> str:
    base = os.path.join(os.path.expanduser("~"), ".beyondsignal")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "settings.json")


def load_settings() -> dict:
    raw = None
    kr = _keyring()
    if kr is not None:
        try:
            raw = kr.get_password(_SERVICE, _ACCOUNT)
        except Exception:
            raw = None
    if raw is None:
        p = _settings_path()
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                raw = f.read()
    try:
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_settings(data: dict) -> None:
    raw = json.dumps({k: data.get(k) for k in FIELDS})
    kr = _keyring()
    if kr is not None:
        try:
            kr.set_password(_SERVICE, _ACCOUNT, raw)
            return
        except Exception:
            pass
    p = _settings_path()
    with open(p, "w", encoding="utf-8") as f:
        f.write(raw)
    try:
        os.chmod(p, 0o600)
    except Exception:
        pass


# ── pure helpers (unit-tested) ────────────────────────────────────────────────
def clamp_lot(value, lo: float = 0.01, hi: float = 1.0) -> float:
    """A valid lot inside [lo, hi]; bad input falls back to the minimum."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return lo
    if v != v:  # NaN
        return lo
    return max(lo, min(hi, v))


def parse_pair_lots(raw, lo: float = 0.01, hi: float = 1.0) -> tuple[dict[str, float], str | None]:
    """The lot the customer typed for each pair: {MT5 code: lot}. An empty box = that pair uses the default lot
    (left out). Returns ({}, why) when a box holds something that isn't a lot in [lo, hi] — the app then says so
    instead of trading a size the customer didn't mean."""
    out: dict[str, float] = {}
    for pair, value in (raw or {}).items():
        text = str(value if value is not None else "").strip()
        if not text:
            continue
        code = str(pair).replace("/", "").upper()
        try:
            lot = float(text)
        except ValueError:
            return {}, f"The lot size for {code} must be a number like 0.02 — or leave it empty to use the default."
        if lot != lot or lot < lo or lot > hi:
            return {}, f"The lot size for {code} must be between {lo:g} and {hi:g}."
        out[code] = round(lot, 2)
    return out, None


def parse_limit_usd(value) -> float | None:
    """A daily target / loss limit typed by the customer, in dollars: a positive amount (commas and a leading $
    allowed), rounded to cents. None when it isn't one — the app then refuses to start and says why."""
    s = str(value if value is not None else "").strip().replace(",", "").lstrip("$").strip()
    try:
        v = float(s)
    except ValueError:
        return None
    if v != v or v <= 0 or v > MAX_DAILY_LIMIT_USD:  # NaN, zero/negative, absurd
        return None
    return round(v, 2)


def daily_limit_rules(profit_on: bool, profit_usd: float, loss_on: bool, loss_usd: float) -> dict:
    """The engine settings for the customer's daily limits (overlaid on the server's rules).
    Dollar amounts only: the % parts are switched off (0 = no % target; loss limit = exactly the amount).
    Unticked = no limit that day."""
    return {
        "daily_profit_target_enabled": bool(profit_on),
        "daily_profit_target_usd": float(profit_usd),
        "daily_profit_target_pct": 0.0,
        "daily_drawdown_enabled": bool(loss_on),
        "daily_drawdown_min_usd": float(loss_usd),
        "daily_drawdown_pct": 0.0,
    }


def valid_account(value) -> bool:
    """MT5 login is an all-digits account number."""
    return bool(str(value).strip()) and str(value).strip().isdigit()


def pairs_to_trade(selected, allowed) -> list[str]:
    """The pairs the bot should trade: the customer's ticks kept to what the plan allows, order preserved.
    Empty selection means 'all allowed'."""
    allowed_up = [p.replace("/", "").upper() for p in allowed]
    if not selected:
        return list(allowed_up)
    sel = {p.replace("/", "").upper() for p in selected}
    return [p for p in allowed_up if p in sel]
