"""A signal the server filtered (wasSessionFiltered) is shown as 'potential' on the website, never traded."""
import os

os.environ.setdefault("DRY_RUN", "true")
os.environ["XAUUSD_ALLOWED_WEEKDAYS"] = "monday,tuesday,wednesday,thursday,friday,saturday,sunday"  # any day the test runs

from signal_watcher import _transform_signal


def _payload(**extra):
    return {
        "pair": "XAU/USD",
        "sessionInfo": {"name": "London", "quality": "optimal"},
        "aiSignal": {"signal": "BUY", "confidence": 80.0, "entry": 3800.0, "stopLoss": 3780.0,
                     "takeProfit1": 3820.0, "takeProfit": 3840.0},
        **extra,
    }


def test_filtered_signal_is_not_traded():
    assert _transform_signal(_payload(wasSessionFiltered=True, filterReason="Gold blocked 20:00-07:00 UTC")) is None


def test_unfiltered_signal_still_trades():
    assert _transform_signal(_payload(wasSessionFiltered=False)) is not None


if __name__ == "__main__":
    test_filtered_signal_is_not_traded()
    test_unfiltered_signal_still_trades()
    print("ok")
