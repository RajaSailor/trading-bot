"""Inputs for the isolated Dhan-native automation.

Start at/after 09:15 IST; entries end and square-off starts at 15:10 IST.
Leave the worker running until exits are confirmed; Cloud Stop cannot close
positions after it terminates Python. Restart only after manual reconciliation.
"""

from datetime import date
from decimal import Decimal

from strategy import DailySettings

CLIENT_ID = "{{CLIENT_ID}}"
ACCESS_TOKEN = "{{ACCESS_TOKEN}}"

# Change these values for the trading day. None means the optional limit is off.
# Never paste an access token into this file; use a secure runtime secret store.
# Before stopping, manually close strategy positions and settle pending orders.
# Before every restart, manually check account P&L controls and strategy orders.
CALL_LOTS = 1
PUT_LOTS = 1
CALL_STRIKE = "ITM+1"
PUT_STRIKE = "ITM+1"
EXPIRY = "CURRENT"  # CURRENT or NEXT; same-day expiry must be skipped.
TIMEFRAME_MINUTES = 5
TRADE_WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI")
PROFIT_LIMIT_INR = None
LOSS_LIMIT_INR = None
MAX_TRADES = 5  # Daily entry cap; signals still depend on TIMEFRAME_MINUTES.
TRAILING_STOP_PERCENT = None
STOP_LOSS_PERCENT = None
TARGET_PERCENT = None
LIVE_TRADE = True  # False simulates orders; True submits real-money orders.
MODE = "LIVE" if LIVE_TRADE else "PAPER"
ORDER_ACCESS_CONFIRMED = True  # Still requires actual broker/static-IP authorization.
SINGLE_WORKER_CONFIRMED = True  # Operator setting, not a lock: run exactly one worker.
RESTART_KEY = ""  # After prior LIVE orders today: latest strategy orderId.
RESTART_STRATEGY_PNL_INR = None  # Required after manual reconciliation, signed INR.
RESTART_TRADES_TODAY = None  # Required after reconciliation; do not reset daily count.
INTRADAY_HISTORY_DAYS = 90
DAILY_HISTORY_DAYS = 3650


def build_settings(today: date) -> DailySettings:
    return DailySettings(
        confirmed_for=today,
        call_lots=CALL_LOTS,
        put_lots=PUT_LOTS,
        call_strike=CALL_STRIKE,
        put_strike=PUT_STRIKE,
        expiry=EXPIRY,
        timeframe_minutes=TIMEFRAME_MINUTES,
        weekdays=tuple(("MON", "TUE", "WED", "THU", "FRI").index(day)
                       for day in TRADE_WEEKDAYS),
        profit_limit=_optional_decimal(PROFIT_LIMIT_INR),
        loss_limit=_optional_decimal(LOSS_LIMIT_INR),
        max_trades=MAX_TRADES,
        trailing_percent=_optional_decimal(TRAILING_STOP_PERCENT),
        stop_percent=_optional_decimal(STOP_LOSS_PERCENT),
        target_percent=_optional_decimal(TARGET_PERCENT),
    )


def _optional_decimal(value):
    return None if value is None else Decimal(str(value))

