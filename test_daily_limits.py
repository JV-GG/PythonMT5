"""Checks for the customer's daily limits (no MT5, no network). Run: python test_daily_limits.py

- settings_store.parse_limit_usd / daily_limit_rules: what the app accepts and how it maps onto the engine
- mt5_service.is_daily_profit_target_safe / is_drawdown_safe with dollar-only limits (pct = 0)
"""
import mt5_service as ms
import settings_store as ss
from config import get_settings


def test_parse_and_rules():
    assert ss.parse_limit_usd("50") == 50.0
    assert ss.parse_limit_usd(" $1,250.50 ") == 1250.5
    assert ss.parse_limit_usd(75) == 75.0
    for bad in ("", "abc", "0", "-5", "nan", None, "2000000"):
        assert ss.parse_limit_usd(bad) is None, bad

    r = ss.daily_limit_rules(True, 80.0, False, 120.0)
    assert r == {
        "daily_profit_target_enabled": True, "daily_profit_target_usd": 80.0, "daily_profit_target_pct": 0.0,
        "daily_drawdown_enabled": False, "daily_drawdown_min_usd": 120.0, "daily_drawdown_pct": 0.0,
    }
    assert {"profit_target_on", "profit_target_usd", "loss_limit_on", "loss_limit_usd"} <= set(ss.FIELDS)


class Account:
    """Stands in for MT5: balance/equity and today's closed profit, set by each check."""
    balance = 1000.0
    equity = 1000.0
    closed = 0.0


def _patch():
    ms._get_account_info = lambda: {"balance": Account.balance, "equity": Account.equity,
                                    "margin": 0.0, "free_margin": Account.equity}
    ms._get_today_closed_profit = lambda: Account.closed
    ms._reset_daily_metrics = lambda: None
    ms._save_daily_state = lambda: None
    ms._daily_start_balance = 1000.0
    ms._peak_equity = None
    ms._daily_loss_limit_hit = False
    ms._daily_profit_target_hit = False
    ms._loss_limit_rule_at_hit = None


def _apply(s, **rules):
    for k, v in rules.items():
        setattr(s, k, v)


def test_profit_target():
    s = get_settings()
    _patch()
    _apply(s, **ss.daily_limit_rules(True, 50.0, False, 100.0))
    Account.balance = Account.equity = 1000.0

    Account.closed = 0.0
    assert ms.is_daily_profit_target_safe()[0] is True          # pct 0 must not mean "0% reached"
    Account.closed = 49.99
    assert ms.is_daily_profit_target_safe()[0] is True
    Account.closed = 50.0
    assert ms.is_daily_profit_target_safe()[0] is False         # reached: no new trades
    assert ms._daily_profit_target_hit is True
    Account.closed = 60.0
    assert ms.is_daily_profit_target_safe()[0] is False         # stays paused

    _apply(s, **ss.daily_limit_rules(True, 100.0, False, 100.0))  # customer raises the target
    assert ms.is_daily_profit_target_safe()[0] is True
    _apply(s, **ss.daily_limit_rules(False, 100.0, False, 100.0))  # customer turns it off
    Account.closed = 10_000.0
    assert ms.is_daily_profit_target_safe()[0] is True


def test_loss_limit():
    s = get_settings()
    _patch()
    _apply(s, **ss.daily_limit_rules(False, 50.0, True, 100.0))
    Account.closed = 0.0
    Account.balance = 1000.0

    Account.equity = 950.0
    assert ms.is_drawdown_safe()[0] is True                     # down $50 of $100
    Account.equity = 900.0
    assert ms.is_drawdown_safe()[0] is False                    # down $100: limit (exactly the amount, not 10%)
    Account.equity = 980.0
    assert ms.is_drawdown_safe()[0] is False                    # recovering under the same limit: still paused

    _apply(s, **ss.daily_limit_rules(False, 50.0, True, 250.0))  # customer raises the limit above today's loss
    assert ms.is_drawdown_safe()[0] is True
    assert ms._daily_loss_limit_hit is False

    _apply(s, **ss.daily_limit_rules(False, 50.0, False, 250.0))  # off: no limit at all
    Account.equity = 100.0
    assert ms.is_drawdown_safe()[0] is True


def test_server_rule_unchanged_stays_paused():
    """The live VPS rules (10% / $100 floor): a hit stays for the day however the account moves after."""
    s = get_settings()
    _patch()
    _apply(s, daily_drawdown_enabled=True, daily_drawdown_pct=0.10, daily_drawdown_min_usd=100.0)
    Account.closed = 0.0
    Account.balance, Account.equity = 1000.0, 890.0
    assert ms.is_drawdown_safe()[0] is False
    Account.equity = 1000.0
    assert ms.is_drawdown_safe()[0] is False


if __name__ == "__main__":
    test_parse_and_rules()
    test_profit_target()
    test_loss_limit()
    test_server_rule_unchanged_stays_paused()
    print("test_daily_limits: all checks passed")
