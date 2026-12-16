"""King Trade NIFTY: LIVE uses real money; PAPER never submits orders.
Stops are software-monitored. A stopped process does not close positions.
No automatic recovery of open trades after a Cloud restart.
Run only one instance. Do not manually trade its occupied contracts.
"""


"""Daily inputs for the isolated Dhan-native automation."""

from datetime import date
from decimal import Decimal


# Change these values for the trading day. None means the optional limit is off.
# Never paste an access token into this file; use a secure runtime secret store.
CONFIRM_TRADE_DATE = None  # Example: "2026-12-17"; confirmation is required.
CALL_LOTS = 1
PUT_LOTS = 1
CALL_STRIKE = "ITM+1"
PUT_STRIKE = "ITM+1"
EXPIRY = "CURRENT"  # CURRENT or NEXT; same-day expiry must be skipped.
TIMEFRAME_MINUTES = 5
TRADE_WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI")
PROFIT_LIMIT_INR = None
LOSS_LIMIT_INR = None
MAX_TRADES = None
TRAILING_STOP_PERCENT = None
STOP_LOSS_PERCENT = None
TARGET_PERCENT = None
MODE = "LIVE"  # LIVE sends real-money orders; PAPER simulates them.
ORDER_ACCESS_CONFIRMED = False  # Confirm Cloud order/static-IP authorization externally.
STATE_DIRECTORY = "./king_trade_state"
RESTART_KEY = ""  # After prior LIVE orders today: latest strategy orderId.
RESTART_STRATEGY_PNL_INR = None  # Required after manual reconciliation, signed INR.
RESTART_TRADES_TODAY = None  # Required after reconciliation; do not reset daily count.
INTRADAY_HISTORY_DAYS = 90
DAILY_HISTORY_DAYS = 3650





CLIENT_ID = "{{CLIENT_ID}}"
ACCESS_TOKEN = "{{ACCESS_TOKEN}}"


from dataclasses import dataclass, field
from datetime import date, datetime, time as wall_time
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo
IST = ZoneInfo('Asia/Kolkata')
ENTRY_OPEN = wall_time(9, 15)
SQUARE_OFF = wall_time(15, 0)
SIDES = {'CALL', 'PUT'}
STRIKES = {'ATM', 'ITM+1', 'ITM+2', 'OTM+1', 'OTM+2'}

def _positive(value: Decimal, name: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError(f'{name} must be a positive finite Decimal')

@dataclass(frozen=True)
class DailySettings:
    confirmed_for: date
    call_lots: int = 1
    put_lots: int = 1
    call_strike: str = 'ITM+1'
    put_strike: str = 'ITM+1'
    expiry: str = 'CURRENT'
    timeframe_minutes: int = 5
    weekdays: tuple[int, ...] = (0, 1, 2, 3, 4)
    profit_limit: Optional[Decimal] = None
    loss_limit: Optional[Decimal] = None
    max_trades: Optional[int] = None
    trailing_percent: Optional[Decimal] = None
    stop_percent: Optional[Decimal] = None
    target_percent: Optional[Decimal] = None

    def __post_init__(self):
        if not isinstance(self.confirmed_for, date) or isinstance(self.confirmed_for, datetime):
            raise ValueError('confirmed_for must be a date')
        for name in ('call_lots', 'put_lots', 'timeframe_minutes'):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f'{name} must be a positive integer')
        if self.timeframe_minutes > 375:
            raise ValueError('timeframe_minutes must be 1..375')
        if not self.weekdays or any((type(day) is not int or day not in range(5) for day in self.weekdays)):
            raise ValueError('weekdays must contain Monday=0 through Friday=4')
        if self.max_trades is not None and (isinstance(self.max_trades, bool) or not isinstance(self.max_trades, int) or self.max_trades <= 0):
            raise ValueError('max_trades must be a positive integer or None')
        if self.call_strike not in STRIKES or self.put_strike not in STRIKES:
            raise ValueError('invalid strike selection')
        if self.expiry not in {'CURRENT', 'NEXT'}:
            raise ValueError('expiry must be CURRENT or NEXT')
        for name in ('profit_limit', 'loss_limit', 'trailing_percent', 'stop_percent', 'target_percent'):
            value = getattr(self, name)
            if value is not None:
                _positive(value, name)
                if name in {'trailing_percent', 'stop_percent'} and value >= 100:
                    raise ValueError(f'{name} must be less than 100')

def _local_time(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now must be timezone-aware')
    return now.astimezone(IST)

def entry_block_reason(settings: DailySettings, now: datetime, side: str, open_sides: set[str], filled_or_pending_entries: int, daily_pnl: Decimal, pnl_latched: bool) -> Optional[str]:
    local = _local_time(now)
    if side not in SIDES or not open_sides <= SIDES:
        raise ValueError('invalid option side')
    if isinstance(filled_or_pending_entries, bool) or not isinstance(filled_or_pending_entries, int) or filled_or_pending_entries < 0:
        raise ValueError('invalid entry count')
    if not isinstance(daily_pnl, Decimal) or not daily_pnl.is_finite():
        raise ValueError('daily_pnl must be a finite Decimal')
    if local.date() != settings.confirmed_for:
        return 'daily_confirmation_required'
    if local.weekday() not in settings.weekdays:
        return 'weekday_disabled'
    if local.time() < ENTRY_OPEN:
        return 'before_market_open'
    if local.time() >= SQUARE_OFF:
        return 'square_off'
    if pnl_latched or (settings.profit_limit is not None and daily_pnl >= settings.profit_limit) or (settings.loss_limit is not None and daily_pnl <= -settings.loss_limit):
        return 'daily_pnl_limit'
    if settings.max_trades is not None and filled_or_pending_entries >= settings.max_trades:
        return 'daily_trade_limit'
    if side in open_sides:
        return 'side_already_open'
    return None

@dataclass
class Position:
    side: str
    entry_premium: Decimal
    spot_stop: Decimal
    spot_t1: Decimal
    highest_live_premium: Decimal = field(init=False)
    highest_completed_close: Optional[Decimal] = None
    trailing_stop: Optional[Decimal] = None
    t1_touched: bool = False
    peak_trail_active: bool = False

    def __post_init__(self):
        if self.side not in SIDES:
            raise ValueError('invalid option side')
        for name in ('entry_premium', 'spot_stop', 'spot_t1'):
            _positive(getattr(self, name), name)
        self.highest_live_premium = self.entry_premium

def update_trailing(position: Position, settings: DailySettings, *, option_ltp: Decimal, completed_close: Optional[Decimal]=None, both_sides_open: bool=False) -> None:
    _positive(option_ltp, 'option_ltp')
    position.highest_live_premium = max(position.highest_live_premium, option_ltp)
    if completed_close is not None:
        _positive(completed_close, 'completed_close')
        if position.highest_completed_close is None:
            position.highest_completed_close = completed_close
        else:
            position.highest_completed_close = max(position.highest_completed_close, completed_close)
    candidate = None
    if position.t1_touched or both_sides_open:
        position.peak_trail_active = True
    if position.peak_trail_active:
        candidate = position.highest_live_premium * Decimal('0.95')
    elif settings.trailing_percent is not None and position.highest_completed_close is not None and (position.highest_completed_close > position.entry_premium):
        candidate = position.highest_completed_close * (1 - settings.trailing_percent / 100)
    if candidate is not None:
        position.trailing_stop = max(position.trailing_stop or candidate, candidate)

def exit_reason(position: Position, settings: DailySettings, *, now: datetime, spot_ltp: Decimal, option_ltp: Decimal, daily_pnl: Decimal, pnl_latched: bool=False, both_sides_open: bool=False, completed_close: Optional[Decimal]=None) -> Optional[str]:
    local = _local_time(now)
    if local.date() > settings.confirmed_for or local.time() >= SQUARE_OFF:
        return 'square_off'
    if local.date() < settings.confirmed_for:
        raise ValueError('position predates the confirmed trading day')
    if not isinstance(daily_pnl, Decimal) or not daily_pnl.is_finite():
        raise ValueError('daily_pnl must be a finite Decimal')
    if pnl_latched or (settings.profit_limit is not None and daily_pnl >= settings.profit_limit) or (settings.loss_limit is not None and daily_pnl <= -settings.loss_limit):
        return 'daily_pnl_limit'
    _positive(spot_ltp, 'spot_ltp')
    _positive(option_ltp, 'option_ltp')
    if position.side == 'CALL' and spot_ltp <= position.spot_stop or (position.side == 'PUT' and spot_ltp >= position.spot_stop):
        return 'king_trade_spot_stop'
    if settings.stop_percent is not None and option_ltp <= position.entry_premium * (1 - settings.stop_percent / 100):
        return 'premium_stop'
    if settings.target_percent is not None and option_ltp >= position.entry_premium * (1 + settings.target_percent / 100):
        return 'premium_target'
    if position.side == 'CALL' and spot_ltp >= position.spot_t1 or (position.side == 'PUT' and spot_ltp <= position.spot_t1):
        position.t1_touched = True
    update_trailing(position, settings, option_ltp=option_ltp, completed_close=completed_close, both_sides_open=both_sides_open)
    if position.trailing_stop is not None and option_ltp <= position.trailing_stop:
        return 'trailing_stop'
    return None

from bisect import bisect_left, bisect_right, insort
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import math
from typing import Optional

@dataclass(frozen=True)
class Candle:
    timestamp: datetime
    open: float
    high: float
    low: float
    close: float
    first_regular_bar: bool = False
    regular_session: bool = True

    def __post_init__(self):
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError('candle timestamp must be timezone-aware')
        for value in (self.open, self.high, self.low, self.close):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError('OHLC values must be numeric')
            if not math.isfinite(value) or value <= 0:
                raise ValueError('OHLC values must be positive and finite')
        if self.low > min(self.open, self.close) or self.high < max(self.open, self.close):
            raise ValueError('invalid OHLC range')
        if not isinstance(self.first_regular_bar, bool) or not isinstance(self.regular_session, bool):
            raise ValueError('session flags must be boolean')
        if self.first_regular_bar and (not self.regular_session):
            raise ValueError('first regular bar must be in the regular session')

@dataclass(frozen=True)
class HigherLevels:
    htf1_high: Optional[float] = None
    htf1_low: Optional[float] = None
    htf2_high: Optional[float] = None
    htf2_low: Optional[float] = None
    daily_pivots: tuple[float, ...] = ()

    def __post_init__(self):
        for value in (self.htf1_high, self.htf1_low, self.htf2_high, self.htf2_low, *self.daily_pivots):
            if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float)) or (not math.isfinite(value)) or (value <= 0)):
                raise ValueError('higher-timeframe pivots must be positive finite prices')

@dataclass(frozen=True)
class Signal:
    timestamp: datetime
    signal: str
    option_to_buy: str
    entry: float
    stop: float
    t1: float
    t2: Optional[float]
    route: str
    historical_target: bool

class KingTrade:

    def __init__(self, *, tick_size: float=0.05, strength: int=3, zone_multiplier: float=0.25, min_touches: int=2, recovery_percent: float=10.0, t1_cancel_percent: float=10.0, wait_bars: int=30):
        if isinstance(strength, bool) or not isinstance(strength, int) or (not 1 <= strength <= 10):
            raise ValueError('strength must be an integer from 1 to 10')
        if isinstance(min_touches, bool) or not isinstance(min_touches, int) or min_touches < 2:
            raise ValueError('min_touches must be at least 2')
        if isinstance(wait_bars, bool) or not isinstance(wait_bars, int) or wait_bars < 3:
            raise ValueError('wait_bars must be an integer of at least 3')
        for value, name, minimum in ((tick_size, 'tick_size', 0.0), (zone_multiplier, 'zone_multiplier', 0.0), (recovery_percent, 'recovery_percent', 0.0), (t1_cancel_percent, 't1_cancel_percent', 0.0)):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or (not math.isfinite(value)) or (value <= minimum):
                raise ValueError(f'{name} must be positive and finite')
        self.tick_size = tick_size
        self.strength = strength
        self.zone_multiplier = zone_multiplier
        self.min_touches = min_touches
        self.recovery_percent = recovery_percent
        self.t1_cancel_percent = t1_cancel_percent
        self.wait_bars = wait_bars
        self.bars: list[Candle] = []
        self.prices: list[float] = []
        self.touches: list[int] = []
        self.chart_level: list[bool] = []
        self.higher_level: list[bool] = []
        self.swing_highs: list[float] = []
        self.swing_lows: list[float] = []
        self._true_ranges: list[float] = []
        self.atr: Optional[float] = None
        self.active = False
        self.long = True
        self.stop: Optional[float] = None
        self.t1: Optional[float] = None
        self.t2: Optional[float] = None
        self.t1_hit = False
        self.trade_bar: Optional[int] = None
        self.re_level = self.re_dip = self.re_bar = None
        self.arm_level = self.arm_dip = self.arm_bar = None
        self.last_reclaim_level = self.last_reclaim_bar = None
        self.reclaim_left = True
        self.break_level = self.break_low = self.break_bar = None
        self.break_stage = 0
        self.new_low = self.new_bar = None
        self.new_confirmed = self.new_higher_low = False
        self.new_used = True
        self.last_reversal_bar = self.last_reversal_low = None
        self.reject_level = self.reject_low_since = self.reject_support = self.reject_bar = None
        self.reject_count = 0
        self.reject_left = False
        self.last_regular_low = None

    def _floor(self, value: float) -> float:
        return float((Decimal(str(value)) / Decimal(str(self.tick_size))).__floor__() * Decimal(str(self.tick_size)))

    def _ceil(self, value: float) -> float:
        return float((Decimal(str(value)) / Decimal(str(self.tick_size))).__ceil__() * Decimal(str(self.tick_size)))

    def _major(self, index: int) -> bool:
        return self.touches[index] >= self.min_touches or (self.chart_level[index] and self.higher_level[index])

    def _add_level(self, price: Optional[float], chart: bool, width: float) -> None:
        if price is None:
            return
        i = bisect_left(self.prices, price)
        best = -1
        best_distance = width
        if i < len(self.prices) and abs(self.prices[i] - price) <= best_distance:
            best = i
            best_distance = abs(self.prices[i] - price)
        if i > 0 and abs(self.prices[i - 1] - price) <= best_distance:
            best = i - 1
        if best >= 0:
            self.touches[best] += 1
            if chart:
                self.chart_level[best] = True
            else:
                self.higher_level[best] = True
        else:
            self.prices.insert(i, price)
            self.touches.insert(i, 1)
            self.chart_level.insert(i, chart)
            self.higher_level.insert(i, not chart)

    def _trim_levels(self, price: float) -> None:
        while len(self.prices) > 400:
            i = 0 if abs(self.prices[0] - price) > abs(self.prices[-1] - price) else -1
            for values in (self.prices, self.touches, self.chart_level, self.higher_level):
                values.pop(i)

    def _add_swing(self, values: list[float], price: float, width: float, high: bool, close: float) -> None:
        extreme = price
        i = bisect_left(values, price - width)
        while i < len(values) and values[i] <= price + width:
            extreme = max(extreme, values[i]) if high else min(extreme, values[i])
            values.pop(i)
        insort(values, extreme)
        while len(values) > 400:
            i = 0 if abs(values[0] - close) > abs(values[-1] - close) else -1
            values.pop(i)

    def _pivot(self, strength: int, high: bool) -> Optional[float]:
        if len(self.bars) < 2 * strength + 1:
            return None
        values = [b.high if high else b.low for b in self.bars[-(2 * strength + 1):]]
        candidate = values[strength]
        before, after = (values[:strength], values[strength + 1:])
        if high:
            return candidate if all((candidate >= p for p in before)) and all((candidate > p for p in after)) else None
        return candidate if all((candidate <= p for p in before)) and all((candidate < p for p in after)) else None

    def _swing_zone(self, price: float, width: float) -> bool:
        run = 0
        for offset in range(2 * self.strength + 1):
            bar = self.bars[-1 - offset]
            if bar.high >= price - width and bar.low <= price + width:
                run += 1
                if run >= 3 and offset >= self.strength and (offset - run + 1 <= self.strength):
                    return True
            else:
                run = 0
        return False

    def _major_between(self, low: float, high: float) -> Optional[float]:
        i = bisect_left(self.prices, high) - 1
        while i >= 0:
            if self.prices[i] <= low:
                break
            if self._major(i):
                return self.prices[i]
            i -= 1
        return None

    def _support_touched(self, previous: float, low: float, width: float) -> Optional[float]:
        i = bisect_left(self.prices, previous) - 1
        while i >= 0:
            if self._major(i):
                return self.prices[i] if low <= self.prices[i] + width else None
            i -= 1
        return None

    def _resistance_touched(self, close: float, high: float, width: float) -> Optional[float]:
        i = bisect_left(self.prices, close)
        while i < len(self.prices):
            price = self.prices[i]
            if price - width > high:
                break
            if self._major(i) and price > close and (high <= price + width):
                return price
            i += 1
        return None

    def _targets(self, entry: float, stop: float, long: bool) -> tuple[float, Optional[float], bool]:
        if long:
            risk = entry - stop
            i2 = bisect_left(self.swing_highs, entry + 2 * risk)
            i1 = bisect_left(self.swing_highs, entry + risk)
            i = i2 if i2 < len(self.swing_highs) else i1
            historical = i < len(self.swing_highs)
            t1 = self.swing_highs[i] if historical else self._ceil(entry + risk)
            i3 = bisect_left(self.swing_highs, t1 + (t1 - entry) * 0.5)
            t2 = self.swing_highs[i3] if historical and i3 < len(self.swing_highs) else None
        else:
            risk = stop - entry
            i2 = bisect_right(self.swing_lows, entry - 2 * risk) - 1
            i1 = bisect_right(self.swing_lows, entry - risk) - 1
            i = i2 if i2 >= 0 and self.swing_lows[i2] > 0 else i1
            historical = i >= 0 and self.swing_lows[i] > 0
            t1 = self.swing_lows[i] if historical else self._floor(entry - risk)
            i3 = bisect_right(self.swing_lows, t1 - (entry - t1) * 0.5) - 1
            t2 = self.swing_lows[i3] if historical and i3 >= 0 and (self.swing_lows[i3] > 0) else None
        return (t1, t2, historical)

    def _reversal(self) -> bool:
        bar = self.bars[-1]
        prev = self.bars[-2] if len(self.bars) >= 2 else None
        prev2 = self.bars[-3] if len(self.bars) >= 3 else None
        body = abs(bar.close - bar.open)
        rng = bar.high - bar.low
        upper = bar.high - max(bar.open, bar.close)
        lower = min(bar.open, bar.close) - bar.low
        hammer = rng > 0 and lower >= 2 * body and (upper <= max(body, rng * 0.1))
        inv_hammer = prev is not None and rng > 0 and (upper >= 2 * body) and (lower <= max(body, rng * 0.1)) and (prev.close < prev.open)
        long_wick = rng > 0 and lower >= 0.5 * rng
        engulf = prev is not None and bar.close > bar.open and (prev.close < prev.open) and (bar.close >= prev.open) and (bar.open <= prev.close)
        piercing = prev is not None and prev.close < prev.open and (bar.close > bar.open) and (bar.open < prev.close) and (bar.close > (prev.open + prev.close) / 2) and (bar.close < prev.open)
        morning = prev is not None and prev2 is not None and (prev2.close < prev2.open) and (abs(prev.close - prev.open) <= 0.3 * abs(prev2.close - prev2.open)) and (bar.close > bar.open) and (bar.close > (prev2.open + prev2.close) / 2)
        tweezer = prev is not None and prev.close < prev.open and (bar.close > bar.open) and (abs(bar.low - prev.low) <= max(self.tick_size, rng * 0.05))
        return hammer or inv_hammer or long_wick or engulf or piercing or morning or tweezer

    def _manage_indicator_trade(self, bar: Candle, index: int) -> None:
        if not self.active or index <= self.trade_bar:
            return
        if self.long and bar.low <= self.stop or (not self.long and bar.high >= self.stop):
            self.active = False
            return
        t1_hit = bar.high >= self.t1 if self.long else bar.low <= self.t1
        if not self.t1_hit and t1_hit:
            self.t1_hit = True
            if self.t2 is None:
                self.active = False
        if self.active and self.t1_hit and (self.t2 is not None):
            t2_hit = bar.high >= self.t2 if self.long else bar.low <= self.t2
            if t2_hit:
                self.active = False
        if self.active and self.long and self.t1_hit and (bar.close < self.t1 * (1 - self.t1_cancel_percent / 100)):
            self.active = False
            self.re_level, self.re_dip, self.re_bar = (self.t1, bar.low, index)

    def _consume_buy_routes(self, reclaim: bool, breakout: bool, rebreak: bool, new: bool, index: int) -> None:
        if reclaim:
            self.last_reclaim_level = self.arm_level
            self.last_reclaim_bar = index
            self.reclaim_left = False
            self.arm_level = None
        if breakout:
            self.break_stage = 0
        if rebreak:
            self.re_level = None
        if new:
            self.new_used = True

    def _open(self, bar: Candle, index: int, stop: float, long: bool, route: str) -> Optional[Signal]:
        entry = bar.close
        if stop <= 0 or (long and stop >= entry) or (not long and stop <= entry):
            return None
        t1, t2, historical = self._targets(entry, stop, long)
        if t1 <= 0:
            return None
        self.active, self.long = (True, long)
        self.stop, self.t1, self.t2 = (stop, t1, t2)
        self.t1_hit, self.trade_bar = (False, index)
        self.re_level = None
        return Signal(bar.timestamp, 'BUY' if long else 'SELL', 'CALL' if long else 'PUT', entry, stop, t1, t2, route, historical)

    def on_bar(self, bar: Candle, levels: HigherLevels) -> Optional[Signal]:
        if not isinstance(bar, Candle) or not isinstance(levels, HigherLevels):
            raise TypeError('bar and levels must be Candle and HigherLevels')
        if self.bars and bar.timestamp <= self.bars[-1].timestamp:
            raise ValueError('bars must be strictly chronological without duplicates')
        previous = self.bars[-1] if self.bars else None
        prev_close = previous.close if previous else bar.close
        self.bars.append(bar)
        index = len(self.bars) - 1
        true_range = max(bar.high - bar.low, abs(bar.high - prev_close), abs(bar.low - prev_close))
        if self.atr is None:
            self._true_ranges.append(true_range)
            if len(self._true_ranges) == 14:
                self.atr = sum(self._true_ranges) / 14
        else:
            self.atr = (self.atr * 13 + true_range) / 14
        width = max(self.tick_size, (self.atr or 0) * self.zone_multiplier)
        high_pivot, low_pivot = (self._pivot(self.strength, True), self._pivot(self.strength, False))
        self._add_level(high_pivot, True, width)
        self._add_level(low_pivot, True, width)
        if high_pivot is not None and self._swing_zone(high_pivot, width):
            self._add_swing(self.swing_highs, high_pivot, width, True, bar.close)
        if low_pivot is not None and self._swing_zone(low_pivot, width):
            self._add_swing(self.swing_lows, low_pivot, width, False, bar.close)
        for price in (levels.htf1_high, levels.htf1_low, levels.htf2_high, levels.htf2_low, *levels.daily_pivots):
            self._add_level(price, False, width)
        self._trim_levels(bar.close)
        reversal = self._reversal()
        reclaim_bar = self._major_between(bar.low, bar.close) is not None
        self._manage_indicator_trade(bar, index)
        if self.last_reclaim_level is not None and index > self.last_reclaim_bar and (bar.close > self.last_reclaim_level + width):
            self.reclaim_left = True
        touched = self._support_touched(prev_close, bar.low, width)
        can_arm = self.last_reclaim_level is None or self.reclaim_left or (touched is not None and abs(touched - self.last_reclaim_level) > width)
        if touched is not None and can_arm and (self.arm_level is None or touched < self.arm_level - width):
            self.arm_level, self.arm_dip, self.arm_bar = (touched, bar.low, index)
        elif self.arm_level is not None:
            self.arm_dip = min(self.arm_dip, bar.low)
        if self.arm_level is not None and (index - self.arm_bar > self.wait_bars or (self.arm_dip >= self.arm_level and bar.close > self.arm_level + 4 * width)):
            self.arm_level = None
        reclaim = self.arm_level is not None and self.arm_dip < self.arm_level and (bar.close > self.arm_level) and (bar.close > bar.open)
        if self.break_stage > 0 and (index - self.break_bar > self.wait_bars or bar.close < self.break_level - width):
            self.break_stage = 0
        if self.break_stage == 1 and index > self.break_bar and (bar.low <= self.break_level + width):
            self.break_stage, self.break_low = (2, bar.low)
        elif self.break_stage == 2:
            self.break_low = min(self.break_low, bar.low)
        if self.break_stage == 0:
            broke = self._major_between(prev_close, bar.close)
            if broke is not None:
                self.break_level, self.break_stage, self.break_bar = (broke, 1, index)
        breakout = self.break_stage == 2 and bar.close > self.break_level and (bar.close > bar.open)
        if self.re_level is not None:
            self.re_dip = min(self.re_dip, bar.low)
            if index - self.re_bar > self.wait_bars * 2:
                self.re_level = None
        rebreak = self.re_level is not None and index > self.re_bar and (bar.close > self.re_level)
        new_pivot = self._pivot(1, False)
        if reversal or reclaim_bar:
            self.last_reversal_bar, self.last_reversal_low = (index, bar.low)
        if new_pivot is not None:
            pivot_bar = index - 1
            if not self.new_used and self.new_low is not None and (new_pivot > self.new_low) and (pivot_bar > self.new_bar):
                self.new_higher_low = True
            else:
                self.new_low, self.new_bar = (new_pivot, pivot_bar)
                self.new_used, self.new_higher_low = (False, False)
                self.new_confirmed = self.last_reversal_bar is not None and self.last_reversal_bar >= pivot_bar - 1 and (self.last_reversal_low <= new_pivot + 2 * width)
        if self.new_low is not None and (not self.new_used):
            if bar.close < self.new_low:
                self.new_used = True
            elif index > self.new_bar and (reversal or reclaim_bar) and (bar.low <= self.new_low + 2 * width):
                self.new_confirmed = True
        new = False
        if not self.new_used and self.new_low is not None and (self.new_confirmed or self.new_higher_low) and (bar.close >= self.new_low * (1 + self.recovery_percent / 100)):
            if bar.close > self.new_low * (1 + 2 * self.recovery_percent / 100):
                self.new_used = True
            else:
                new = True
        if self.reject_level is not None and (bar.close > self.reject_level + width or index - self.reject_bar > self.wait_bars * 3):
            self.reject_level, self.reject_count = (None, 0)
        resistance = self._resistance_touched(bar.close, bar.high, width)
        counted = False
        if resistance is not None:
            if self.reject_level is None or abs(resistance - self.reject_level) > width:
                self.reject_level, self.reject_count, self.reject_left = (resistance, 1, False)
                self.reject_low_since, self.reject_support, self.reject_bar = (None, None, index)
                counted = True
            elif self.reject_left:
                self.reject_count += 1
                self.reject_left = False
                self.reject_support, self.reject_low_since, self.reject_bar = (self.reject_low_since, None, index)
                counted = True
        if self.reject_level is not None and (not counted):
            self.reject_low_since = bar.low if self.reject_low_since is None else min(self.reject_low_since, bar.low)
            if bar.high < self.reject_level - width:
                self.reject_left = True
        rejection = self.reject_level is not None and self.reject_count >= 2 and (self.reject_support is not None) and (bar.close < self.reject_support)
        previous_sell = previous is not None and bar.high > previous.high and (bar.close < previous.low) and (bar.close < bar.open)
        gap_sell = bar.first_regular_bar and self.last_regular_low is not None and (bar.open < self.last_regular_low) and (bar.close < self.last_regular_low)
        if bar.regular_session:
            self.last_regular_low = bar.low
        sell = rejection or previous_sell or gap_sell
        if (reclaim or breakout or rebreak or new) and (not sell) and (not self.active or not self.long):
            raw_stop = self.arm_dip if reclaim else self.break_low if breakout else self.re_dip if rebreak else self.new_low
            route = 'support_reclaim' if reclaim else 'break_retest' if breakout else 't1_rebreak' if rebreak else 'new_support_recovery'
            self._consume_buy_routes(reclaim, breakout, rebreak, new, index)
            return self._open(bar, index, self._floor(raw_stop), True, route)
        if sell:
            raw_stop = bar.high if gap_sell else max(bar.high, previous.high) if previous_sell else (self.reject_level + self.reject_support) / 2
            route = 'gap_down' if gap_sell else 'previous_candle_rejection' if previous_sell else 'resistance_rejection'
            if rejection:
                self.reject_level, self.reject_count = (None, 0)
            self._consume_buy_routes(reclaim, breakout, rebreak, new, index)
            if not self.active or self.long:
                return self._open(bar, index, self._ceil(raw_stop), False, route)
        return None

from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Sequence

@dataclass(frozen=True)
class CompletedBar:
    candle: Candle
    end: datetime

    def __post_init__(self):
        if self.end.tzinfo is None or self.end.utcoffset() is None:
            raise ValueError('bar end must be timezone-aware')
        if self.end <= self.candle.timestamp:
            raise ValueError('bar end must be after its start')

class _PivotStream:

    def __init__(self, bars: Sequence[CompletedBar], strength: int):
        self.bars = list(bars)
        self.strength = strength
        self.cursor = 0
        self.consumed: list[Candle] = []
        previous = None
        for item in self.bars:
            if not isinstance(item, CompletedBar):
                raise TypeError('expected CompletedBar')
            if previous is not None and item.candle.timestamp < previous:
                raise ValueError('higher-timeframe bars must be ordered and non-overlapping')
            previous = item.end

    def _pivot(self, high: bool) -> Optional[float]:
        strength = self.strength
        if len(self.consumed) < 2 * strength + 1:
            return None
        values = [b.high if high else b.low for b in self.consumed[-(2 * strength + 1):]]
        price = values[strength]
        if high:
            return price if all((price >= x for x in values[:strength])) and all((price > x for x in values[strength + 1:])) else None
        return price if all((price <= x for x in values[:strength])) and all((price < x for x in values[strength + 1:])) else None

    def advance(self, timestamp: datetime) -> list[tuple[Optional[float], Optional[float]]]:
        pivots = []
        while self.cursor < len(self.bars) and self.bars[self.cursor].end <= timestamp:
            self.consumed.append(self.bars[self.cursor].candle)
            self.cursor += 1
            pivots.append((self._pivot(True), self._pivot(False)))
        return pivots

class HigherTimeframePivots:

    def __init__(self, htf1: Sequence[CompletedBar], htf2: Sequence[CompletedBar], daily: Sequence[CompletedBar], *, strength: int=3):
        if isinstance(strength, bool) or not isinstance(strength, int) or (not 1 <= strength <= 10):
            raise ValueError('strength must be an integer from 1 to 10')
        self.htf1 = _PivotStream(htf1, strength)
        self.htf2 = _PivotStream(htf2, strength)
        self.daily = _PivotStream(daily, strength)
        self.previous: Optional[datetime] = None
        self.failed = False

    def on_bar(self, timestamp: datetime) -> HigherLevels:
        if self.failed:
            raise ValueError('higher-timeframe provider must be rebuilt after a history error')
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError('chart timestamp must be timezone-aware')
        if self.previous is not None and timestamp <= self.previous:
            raise ValueError('chart bars must be strictly chronological')
        first = self.htf1.advance(timestamp)
        second = self.htf2.advance(timestamp)
        daily = self.daily.advance(timestamp)
        if self.previous is not None and (len(first) > 1 or len(second) > 1 or len(daily) > 1):
            self.failed = True
            raise ValueError('missing chart bars or inconsistent higher-timeframe history')
        self.previous = timestamp
        h1_high, h1_low = first[-1] if first else (None, None)
        h2_high, h2_low = second[-1] if second else (None, None)
        daily_pivots = tuple((value for pair in daily for value in pair if value is not None))[-300:]
        return HigherLevels(h1_high, h1_low, h2_high, h2_low, daily_pivots)

import csv
import io
import json
import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, time as wall_time, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo
IST = ZoneInfo('Asia/Kolkata')
OPEN = wall_time(9, 15)
CLOSE = wall_time(15, 30)
MASTER_URL = 'https://images.dhan.co/api-data/api-scrip-master.csv'
LOG = logging.getLogger(__name__)
_PACE_LOCK = threading.Lock()
_NEXT_REQUEST = 0.0
_RETRY_UNTIL = 0.0

class DataError(RuntimeError):
    pass

class OrderNotSent(DataError):
    pass

def number(value, name: str, *, zero: bool=False) -> Decimal:
    if isinstance(value, bool):
        raise DataError(f'invalid {name}')
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        raise DataError(f'invalid {name}') from None
    if not result.is_finite() or result < 0 or (not zero and result == 0):
        raise DataError(f'invalid {name}')
    return result

class DhanData:

    def __init__(self, client_id: str, token_provider: Callable[[], str], *, opener=urlopen, clock=lambda: datetime.now(IST)):
        if not client_id or not callable(token_provider):
            raise ValueError('Dhan client ID and token provider are required')
        self.client_id = client_id
        self.token_provider = token_provider
        self.opener = opener
        self.clock = clock

    def request(self, method: str, path: str, payload=None, *, before_send=None):
        global _NEXT_REQUEST, _RETRY_UNTIL
        token = self.token_provider()
        if not token or token.startswith('{{'):
            raise DataError('Dhan access token is missing; configure the runtime secret')
        with _PACE_LOCK:
            slot = max(time.monotonic(), _NEXT_REQUEST, _RETRY_UNTIL)
            _NEXT_REQUEST = slot + 1.1
        wait = slot - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        with _PACE_LOCK:
            backoff = _RETRY_UNTIL - time.monotonic()
        if backoff > 0:
            raise DataError('Dhan rate-limit backoff active')
        request = Request('https://api.dhan.co/v2' + path, data=json.dumps(payload).encode() if payload is not None else None, method=method, headers={'access-token': token, 'client-id': self.client_id, 'Content-Type': 'application/json', 'Accept': 'application/json'})
        if before_send is not None:
            before_send()
        try:
            with self.opener(request, timeout=10) as response:
                body = json.load(response)
        except HTTPError as exc:
            if exc.code == 429:
                delay = 60.0
                retry = exc.headers.get('Retry-After') if exc.headers else None
                if retry:
                    try:
                        delay = max(delay, float(retry))
                    except ValueError:
                        try:
                            delay = max(delay, parsedate_to_datetime(retry).timestamp() - time.time())
                        except (TypeError, ValueError, OverflowError):
                            LOG.warning('Invalid Dhan Retry-After header; using a 60-second minimum backoff')
                if not math.isfinite(delay):
                    delay = 60.0
                with _PACE_LOCK:
                    _RETRY_UNTIL = max(_RETRY_UNTIL, time.monotonic() + delay)
            raise DataError(f'Dhan HTTP {exc.code}; check account permissions/rate limits') from None
        except (URLError, TimeoutError, OSError):
            raise DataError('Dhan transport unavailable') from None
        except (ValueError, UnicodeDecodeError):
            raise DataError('invalid Dhan JSON response') from None
        if isinstance(body, dict) and body.get('status') in {'failure', 'failed', 'error'}:
            raise DataError('Dhan rejected the data request; check token and data subscription')
        return body

    def history(self, security_id: str, segment: str, instrument: str, start: datetime, end: datetime, *, daily: bool=False) -> list[Candle]:
        if start.tzinfo is None or end.tzinfo is None or start >= end:
            raise ValueError('history range must be ordered timezone-aware times')
        payload = {'securityId': security_id, 'exchangeSegment': segment, 'instrument': instrument, 'oi': False}
        if daily:
            payload.update(expiryCode=0, fromDate=start.date().isoformat(), toDate=end.date().isoformat())
        else:
            payload.update(interval='1', fromDate=start.astimezone(IST).strftime('%Y-%m-%d %H:%M:%S'), toDate=end.astimezone(IST).strftime('%Y-%m-%d %H:%M:%S'))
        raw = self.request('POST', '/charts/historical' if daily else '/charts/intraday', payload)
        if isinstance(raw, dict) and isinstance(raw.get('data'), dict):
            raw = raw['data']
        keys = ('timestamp', 'open', 'high', 'low', 'close')
        if not isinstance(raw, dict) or any((not isinstance(raw.get(k), list) for k in keys)):
            raise DataError('invalid Dhan candle arrays')
        if len({len(raw[k]) for k in keys}) != 1:
            raise DataError('Dhan candle array lengths disagree')
        candles = []
        seen = set()
        for i, stamp in enumerate(raw['timestamp']):
            stamp = float(number(stamp, 'candle timestamp'))
            if not math.isfinite(stamp):
                raise DataError('invalid candle timestamp')
            try:
                timestamp = datetime.fromtimestamp(stamp, IST)
            except (ValueError, OverflowError, OSError):
                raise DataError('invalid candle timestamp') from None
            if daily:
                timestamp = datetime.combine(timestamp.date(), OPEN, IST)
                completed = datetime.combine(timestamp.date(), CLOSE, IST)
            else:
                completed = timestamp + timedelta(minutes=1)
            if timestamp in seen:
                raise DataError('duplicate Dhan candle')
            seen.add(timestamp)
            if not start <= timestamp < end or completed > end:
                continue
            if not daily and (not OPEN <= timestamp.time() < CLOSE):
                continue
            try:
                candles.append(Candle(timestamp, *(float(number(raw[k][i], k)) for k in keys[1:]), first_regular_bar=timestamp.time() == OPEN, regular_session=True))
            except ValueError:
                raise DataError('invalid Dhan candle OHLC') from None
        return sorted(candles, key=lambda candle: candle.timestamp)

    def quotes(self, contracts: list['Contract']) -> dict[str, 'Quote']:
        payload = {'IDX_I': [13]}
        if contracts:
            payload['NSE_FNO'] = sorted({int(item.security_id) for item in contracts})
        raw = self.request('POST', '/marketfeed/quote', payload)
        now = self.clock()
        if not isinstance(raw, dict) or raw.get('status') != 'success' or (not isinstance(raw.get('data'), dict)):
            raise DataError('Dhan quote request failed')
        result = {}
        for segment, ids in payload.items():
            quotes = raw['data'].get(segment)
            if not isinstance(quotes, dict):
                raise DataError('missing Dhan quote segment')
            for security in ids:
                item = quotes.get(str(security))
                if not isinstance(item, dict):
                    raise DataError('missing Dhan quote')
                price = number(item.get('last_price'), 'last_price')
                stamp = parse_trade_time(item.get('last_trade_time'), now)
                if not 0 <= (now - stamp).total_seconds() <= 10:
                    raise DataError('stale Dhan last-trade timestamp')
                bid = ask = None
                if segment == 'NSE_FNO':
                    depth = item.get('depth')
                    if not isinstance(depth, dict):
                        raise DataError('option market depth missing')
                    try:
                        bid = number(depth['buy'][0]['price'], 'bid')
                        ask = number(depth['sell'][0]['price'], 'ask')
                    except (KeyError, IndexError, TypeError):
                        raise DataError('option market depth missing') from None
                    if bid > ask:
                        raise DataError('crossed option market')
                result[str(security)] = Quote(price, bid, ask, stamp)
        return result

    def available_funds(self) -> Decimal:
        raw = self.request('GET', '/fundlimit')
        if not isinstance(raw, dict):
            raise DataError('invalid Dhan funds response')
        fields = [k for k in ('availabelBalance', 'availableBalance') if k in raw]
        if not fields:
            raise DataError('Dhan available balance missing')
        values = {number(raw[k], k, zero=True) for k in fields}
        if len(values) != 1:
            raise DataError('Dhan available balances disagree')
        return values.pop()

    def contracts(self, today: date) -> list['Contract']:
        try:
            with self.opener(MASTER_URL, timeout=30) as response:
                text = io.TextIOWrapper(response, encoding='utf-8-sig', newline='')
                return parse_master(csv.DictReader(text), today)
        except (URLError, TimeoutError, OSError, UnicodeDecodeError):
            raise DataError('Dhan security master unavailable') from None

    def holidays(self, year: int) -> set[date]:
        request = Request('https://www.nseindia.com/api/holiday-master?type=trading', headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'})
        try:
            with self.opener(request, timeout=15) as response:
                body = json.load(response)
        except (URLError, TimeoutError, OSError, ValueError):
            raise DataError('NSE trading calendar unavailable; entries disabled') from None
        if not isinstance(body, dict) or not isinstance(body.get('FO'), list):
            raise DataError('NSE F&O holiday calendar missing')
        try:
            days = {datetime.strptime(row['tradingDate'], '%d-%b-%Y').date() for row in body['FO']}
        except (KeyError, TypeError, ValueError):
            raise DataError('invalid NSE F&O holiday calendar') from None
        if not any((day.year == year for day in days)):
            raise DataError('NSE calendar does not cover this year')
        return {day for day in days if day.year == year}

def parse_trade_time(value, now: datetime) -> datetime:
    if isinstance(value, (int, float)) and (not isinstance(value, bool)):
        stamp = float(number(value, 'trade timestamp'))
        if stamp > 100000000000.0:
            stamp /= 1000
        try:
            return datetime.fromtimestamp(stamp, IST)
        except (ValueError, OverflowError, OSError):
            raise DataError('invalid trade timestamp') from None
    if not isinstance(value, str):
        raise DataError('source trade timestamp missing')
    for fmt in ('%d/%m/%Y %H:%M:%S', '%Y-%m-%d %H:%M:%S', '%H:%M:%S'):
        try:
            parsed = datetime.strptime(value, fmt)
            if fmt == '%H:%M:%S':
                parsed = datetime.combine(now.astimezone(IST).date(), parsed.time())
            return parsed.replace(tzinfo=IST)
        except ValueError:
            continue
    raise DataError('unsupported source trade timestamp')

@dataclass(frozen=True)
class Quote:
    price: Decimal
    bid: Decimal | None
    ask: Decimal | None
    timestamp: datetime

@dataclass(frozen=True)
class Contract:
    security_id: str
    expiry: date
    strike: Decimal
    side: str
    lot_size: int
    tick: Decimal

def parse_master(rows, today: date) -> list[Contract]:
    result = []
    seen = set()
    for row in rows:
        if row.get('SEM_EXM_EXCH_ID', '').strip() != 'NSE' or row.get('SEM_INSTRUMENT_NAME', '').strip() != 'OPTIDX' or (not row.get('SEM_TRADING_SYMBOL', '').strip().startswith('NIFTY-')):
            continue
        side = row.get('SEM_OPTION_TYPE', '').strip()
        if side not in {'CE', 'PE'}:
            raise DataError('invalid NIFTY option side in master')
        try:
            expiry = date.fromisoformat(row['SEM_EXPIRY_DATE'].strip()[:10])
        except (KeyError, ValueError):
            raise DataError('invalid NIFTY expiry in master') from None
        if expiry <= today:
            continue
        lot = number(row.get('SEM_LOT_UNITS'), 'lot size')
        security = row.get('SEM_SMST_SECURITY_ID', '').strip()
        if not lot == lot.to_integral_value() or not security.isdigit():
            raise DataError('invalid NIFTY lot/security ID')
        strike = number(row.get('SEM_STRIKE_PRICE'), 'strike')
        key = (expiry, strike, side)
        if key in seen:
            raise DataError('duplicate NIFTY contract in master')
        seen.add(key)
        result.append(Contract(security, expiry, strike, side, int(lot), number(row.get('SEM_TICK_SIZE'), 'tick') / 100))
    if not result:
        raise DataError('no eligible NIFTY options in master')
    return result

def select_contract(contracts: list[Contract], today: date, spot: Decimal, side: str, selection: str, expiry: str, *, occupied: set[str] | None=None) -> Contract:
    number(spot, 'spot')
    if side not in {'CALL', 'PUT'} or selection not in {'ATM', 'ITM+1', 'ITM+2', 'OTM+1', 'OTM+2'}:
        raise ValueError('unsupported side or strike selection')
    if expiry not in {'CURRENT', 'NEXT'}:
        raise ValueError('unsupported expiry selection')
    expiries = sorted({c.expiry for c in contracts if c.expiry > today})
    index = 0 if expiry == 'CURRENT' else 1
    if len(expiries) <= index:
        raise DataError('requested expiry unavailable')
    candidates = sorted((c for c in contracts if c.expiry == expiries[index] and c.side == ('CE' if side == 'CALL' else 'PE')), key=lambda c: c.strike)
    if not candidates or len({c.strike for c in candidates}) != len(candidates):
        raise DataError('missing or ambiguous listed strike chain')
    atm = min(range(len(candidates)), key=lambda i: (abs(candidates[i].strike - spot), -candidates[i].strike))
    offset = 0
    if selection != 'ATM':
        direction = -1 if side == 'CALL' else 1
        if selection.startswith('OTM'):
            direction *= -1
        offset = direction * int(selection[-1])
    selected = atm + offset
    if not 0 <= selected < len(candidates):
        raise DataError('requested strike not listed')
    while 0 <= selected < len(candidates):
        if candidates[selected].security_id not in (occupied or set()):
            return candidates[selected]
        selected += -1 if side == 'CALL' else 1
    raise DataError('no unoccupied strike listed farther ITM')

def aggregate(minutes: list[Candle], interval: int, now: datetime) -> list[CompletedBar]:
    if isinstance(interval, bool) or not isinstance(interval, int) or (not 1 <= interval <= 375):
        raise ValueError('interval must be 1..375 minutes')
    groups = {}
    seen = set()
    for bar in minutes:
        local = bar.timestamp.astimezone(IST)
        if local.second or local.microsecond or (not OPEN <= local.time() < CLOSE):
            raise DataError('non-session minute timestamp')
        if local in seen:
            raise DataError('duplicate minute timestamp')
        seen.add(local)
        opening = datetime.combine(local.date(), OPEN, IST)
        offset = int((local - opening).total_seconds() // 60)
        start = opening + timedelta(minutes=offset // interval * interval)
        end = min(start + timedelta(minutes=interval), datetime.combine(local.date(), CLOSE, IST))
        groups.setdefault((start, end), []).append(bar)
    result = []
    for (start, end), bars in sorted(groups.items()):
        if end > now:
            continue
        bars.sort(key=lambda c: c.timestamp)
        expected = [start + timedelta(minutes=i) for i in range(int((end - start).total_seconds() // 60))]
        if [b.timestamp for b in bars] != expected:
            raise DataError(f'incomplete {interval}-minute NIFTY bucket at {start.isoformat()}')
        result.append(CompletedBar(Candle(start, bars[0].open, max((b.high for b in bars)), min((b.low for b in bars)), bars[-1].close, first_regular_bar=start.time() == OPEN, regular_session=True), end))
    return result

import json
import logging
import sqlite3
import uuid
from dataclasses import asdict
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
LOG = logging.getLogger(__name__)
TERMINAL = {'TRADED', 'REJECTED', 'CANCELLED', 'EXPIRED'}
PENDING = {'TRANSIT', 'PENDING', 'PART_TRADED'}
ORDER_PREFIX = 'KTN'

class ExecutionError(RuntimeError):
    pass

def rounded(value: Decimal, tick: Decimal, *, up: bool) -> Decimal:
    return (value / tick).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * tick

class Execution:

    def __init__(self, path: str, data, settings: DailySettings, *, mode: str='PAPER', order_access_confirmed: bool=False, baseline_pnl: Decimal=Decimal(0), baseline_count: int=0, prior_correlations=(), account_controls=None):
        if mode not in {'PAPER', 'LIVE'}:
            raise ValueError('mode must be PAPER or LIVE')
        if mode == 'LIVE' and order_access_confirmed is not True:
            raise ExecutionError('confirm Dhan order authorization before selecting LIVE')
        if path == ':memory:' or not path:
            raise ValueError('persistent state path required')
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('\n            CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);\n            CREATE TABLE IF NOT EXISTS signals (key TEXT PRIMARY KEY, reason TEXT NOT NULL);\n            CREATE TABLE IF NOT EXISTS positions (id TEXT PRIMARY KEY, body TEXT NOT NULL);\n            CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, body TEXT NOT NULL);\n        ')
        stored = self.db.execute("SELECT value FROM metadata WHERE key='mode'").fetchone()
        if stored and stored['value'] != mode:
            self.db.close()
            raise ExecutionError('PAPER and LIVE must use different databases')
        account = self.db.execute("SELECT value FROM metadata WHERE key='account'").fetchone()
        if account and account['value'] != data.client_id:
            self.db.close()
            raise ExecutionError('state database belongs to a different Dhan account')
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES('mode',?)", (mode,))
            self.db.execute("INSERT OR IGNORE INTO metadata VALUES('account',?)", (data.client_id,))
        self.data, self.settings, self.mode = (data, settings, mode)
        self.baseline_pnl, self.baseline_count = (baseline_pnl, baseline_count)
        self.prior_correlations = set(prior_correlations)
        self.account_controls = account_controls

    def close(self):
        self.db.close()

    def positions(self):
        return [json.loads(row['body']) for row in self.db.execute('SELECT body FROM positions')]

    def orders(self):
        return [json.loads(row['body']) for row in self.db.execute('SELECT body FROM orders')]

    def _save(self, table, item):
        if table not in {'positions', 'orders'}:
            raise ValueError('invalid state table')
        self.db.execute(f'INSERT OR REPLACE INTO {table} VALUES (?,?)', (item['id'], json.dumps(item)))

    @staticmethod
    def contract(position) -> Contract:
        item = position['contract']
        return Contract(item['security_id'], date.fromisoformat(item['expiry']), Decimal(item['strike']), item['side'], item['lot_size'], Decimal(item['tick']))

    @staticmethod
    def _contract_dict(contract):
        return {**asdict(contract), 'expiry': contract.expiry.isoformat(), 'strike': str(contract.strike), 'tick': str(contract.tick)}

    def pending(self):
        return any((order['status'] not in TERMINAL for order in self.orders()))

    def latch(self, day: date):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO metadata VALUES (?, 'true')", ('halt:' + day.isoformat(),))

    def latched(self, day: date):
        return self.db.execute('SELECT 1 FROM metadata WHERE key=?', ('halt:' + day.isoformat(),)).fetchone() is not None

    def daily_pnl(self, quotes: dict[str, Quote]) -> Decimal:
        pnl = self.baseline_pnl
        for item in self.positions():
            if item['day'] != self.settings.confirmed_for.isoformat() and item['owned'] == 0:
                continue
            pnl += Decimal(item['realized'])
            if item['owned']:
                quote = quotes.get(item['contract']['security_id'])
                if quote is None or quote.bid is None:
                    raise DataError('option bid missing for P&L')
                pnl += (quote.bid - Decimal(item['entry_premium'])) * item['owned']
        return pnl

    def _submit(self, position, side, quantity, price, quote_time):

        def guard():
            now = self.data.clock()
            if not 0 <= (now - quote_time).total_seconds() <= 10:
                raise OrderNotSent('order quote is stale; obtain fresh evidence')
            if side == 'BUY':
                confirmed = datetime.fromisoformat(position['confirmed_at'])
                if now.date() != self.settings.confirmed_for or not (9, 15) <= (now.hour, now.minute) < (15, 0) or (not 0 <= (now - confirmed).total_seconds() <= 75):
                    raise OrderNotSent('entry expired before transport')
        guard()
        now = self.data.clock()
        order = {'id': ORDER_PREFIX + uuid.uuid4().hex[:22], 'position': position['id'], 'side': side, 'quantity': quantity, 'filled': 0, 'value': '0', 'status': 'UNKNOWN', 'created_at': now.isoformat(), 'limit': str(price)}
        with self.db:
            self._save('positions', position)
            self._save('orders', order)
        if self.mode == 'PAPER':
            record = {'correlationId': order['id'], 'orderStatus': 'TRADED', 'transactionType': side, 'quantity': quantity, 'filledQty': quantity, 'averageTradedPrice': float(price), 'securityId': position['contract']['security_id'], 'exchangeSegment': 'NSE_FNO', 'productType': 'INTRADAY'}
            self._apply(order, record)
            return
        try:
            ack = self.data.request('POST', '/orders', {'dhanClientId': self.data.client_id, 'correlationId': order['id'], 'transactionType': side, 'exchangeSegment': 'NSE_FNO', 'productType': 'INTRADAY', 'orderType': 'LIMIT', 'validity': 'IOC', 'securityId': position['contract']['security_id'], 'quantity': quantity, 'price': float(price), 'triggerPrice': 0, 'disclosedQuantity': 0, 'afterMarketOrder': False}, before_send=guard)
        except OrderNotSent:
            order['status'] = 'REJECTED'
            with self.db:
                self._save('orders', order)
            LOG.warning('Order preflight failed before transport; no order sent')
            raise
        except DataError:
            LOG.error('LIVE write unresolved: %s. Never resubmitting this intent.', order['id'])
            raise
        if not isinstance(ack, dict) or not str(ack.get('orderId', '')).strip():
            raise ExecutionError('ambiguous Dhan acknowledgment; reconcile, never retry')
        order['broker_id'] = str(ack['orderId'])
        with self.db:
            self._save('orders', order)
        LOG.warning('LIVE order acknowledged, not a confirmed fill: %s', order['id'])

    def _apply(self, order, record):
        status = record.get('orderStatus')
        if status not in TERMINAL | PENDING:
            raise ExecutionError('unknown broker order status')
        if order['status'] in TERMINAL and status != order['status']:
            raise ExecutionError('broker terminal order status changed; manual review required')
        position = next((p for p in self.positions() if p['id'] == order['position']))
        if str(record.get('securityId')) != position['contract']['security_id'] or record.get('transactionType') != order['side'] or record.get('quantity') != order['quantity'] or (record.get('exchangeSegment') != 'NSE_FNO') or (record.get('productType') != 'INTRADAY'):
            raise ExecutionError('broker order does not match owned intent')
        filled = record.get('filledQty')
        if isinstance(filled, bool) or not isinstance(filled, int) or (not order['filled'] <= filled <= order['quantity']) or (status == 'TRADED' and filled != order['quantity']):
            raise ExecutionError('inconsistent broker fill quantity')
        value = number(record.get('averageTradedPrice'), 'average fill') * filled if filled else Decimal(0)
        delta, delta_value = (filled - order['filled'], value - Decimal(order['value']))
        if delta == 0 and delta_value != 0:
            raise ExecutionError('broker fill value changed without quantity')
        if delta and delta_value <= 0:
            raise ExecutionError('invalid broker incremental fill value')
        if order['side'] == 'BUY':
            if delta:
                total = position['bought'] + delta
                entry = (Decimal(position['entry_premium']) * position['bought'] + delta_value) / total
                position.update(bought=total, owned=position['owned'] + delta, entry_premium=str(entry))
                position['peak'] = str(max(Decimal(position['peak']), entry))
        else:
            if delta > position['owned']:
                raise ExecutionError('exit fills exceed owned quantity')
            position['owned'] -= delta
            position['realized'] = str(Decimal(position['realized']) + delta_value - Decimal(position['entry_premium']) * delta)
        order.update(status=status, filled=filled, value=str(value))
        with self.db:
            self._save('positions', position)
            self._save('orders', order)
        if delta:
            LOG.info('%s %s confirmed %s units (%s)', self.mode, order['side'], delta, order['id'])

    def reconcile(self, nifty_ids: set[str], books=None):
        if self.mode != 'LIVE':
            return
        records, exposure = books if books is not None else read_books(self.data)
        if not isinstance(records, list) or not isinstance(exposure, list):
            raise ExecutionError('invalid Dhan reconciliation books')
        by_correlation = {}
        for record in records:
            if not isinstance(record, dict):
                raise ExecutionError('invalid Dhan order record')
            key = record.get('correlationId')
            if key:
                if key in by_correlation:
                    raise ExecutionError('duplicate broker correlation ID')
                by_correlation[key] = record
        orders = self.orders()
        verify_ids = {p['contract']['security_id'] for p in self.positions() if p['owned']}
        owned_ids = {o['id'] for o in orders}
        for order in orders:
            if order['id'] in by_correlation:
                self._apply(order, by_correlation[order['id']])
            elif order['status'] not in TERMINAL:
                raise SafetyHalt('unresolved broker intent; manual review required, no retry')
        for record in records:
            key = str(record.get('correlationId', ''))
            if key.startswith(ORDER_PREFIX) and key not in owned_ids | self.prior_correlations:
                raise SafetyHalt('another strategy session detected; stop duplicate workers')
        active = [p for p in self.positions() if p['owned'] or any((o['position'] == p['id'] and o['status'] not in TERMINAL for o in self.orders()))]
        active_ids = verify_ids | {p['contract']['security_id'] for p in active}
        for item in active:
            for record in records:
                if record.get('exchangeSegment') == 'NSE_FNO' and str(record.get('securityId')) == item['contract']['security_id'] and (record.get('correlationId') not in owned_ids) and (record['orderStatus'] in PENDING or record.get('filledQty', 0) != item.get('manual_snapshot', {}).get(str(record['orderId']), 0)):
                    raise SafetyHalt('manual order changed an owned contract; reconcile manually')
        actual = {}
        for record in exposure:
            if not isinstance(record, dict) or isinstance(record.get('netQty'), bool) or (not isinstance(record.get('netQty'), int)):
                raise ExecutionError('invalid broker position record')
            security = str(record.get('securityId'))
            if security in active_ids and record.get('exchangeSegment') == 'NSE_FNO':
                actual[security] = actual.get(security, 0) + record['netQty']
        expected = {}
        for item in self.positions():
            security = item['contract']['security_id']
            if security in active_ids:
                expected[security] = expected.get(security, 0) + item['owned']
        if {k: v for k, v in actual.items() if v} != {k: v for k, v in expected.items() if v}:
            raise SafetyHalt('NIFTY broker exposure mismatch; entries and new writes blocked')

    def enter(self, signal, contract: Contract, quotes: dict[str, Quote], now: datetime):
        key = signal.timestamp.isoformat() + ':' + signal.signal
        if self.db.execute('SELECT 1 FROM signals WHERE key=?', (key,)).fetchone():
            return
        day = self.settings.confirmed_for
        positions = self.positions()
        open_sides = {p['side'] for p in positions if p['owned']}
        for order in self.orders():
            if order['status'] not in TERMINAL:
                open_sides.add(next((p['side'] for p in positions if p['id'] == order['position'])))
        count = self.baseline_count + sum((p['bought'] > 0 or any((o['position'] == p['id'] and o['side'] == 'BUY' and (o['status'] not in TERMINAL) for o in self.orders())) for p in positions if p['day'] == day.isoformat()))
        pnl = self.daily_pnl(quotes)
        reason = entry_block_reason(self.settings, now, signal.option_to_buy, open_sides, count, pnl, self.latched(day))
        if self.pending():
            reason = reason or 'unresolved_order'
        with self.db:
            self.db.execute('INSERT INTO signals VALUES (?,?)', (key, reason or 'checking_funds'))
        if reason:
            LOG.info('Skipping %s: %s', key, reason)
            return
        quote = quotes[contract.security_id]
        if quote.ask is None or quote.bid is None or (quote.ask - quote.bid) / quote.ask > Decimal('.02'):
            LOG.warning('Skipping entry: missing/wide option spread')
            return
        lots = self.settings.call_lots if signal.option_to_buy == 'CALL' else self.settings.put_lots
        quantity = lots * contract.lot_size
        price = rounded(quote.ask, contract.tick, up=True)
        funds = self.data.available_funds()
        if self.mode == 'PAPER':
            committed = sum((Decimal(p['entry_premium']) * p['owned'] for p in positions))
            realized = sum((Decimal(p['realized']) for p in positions))
            funds = max(Decimal(0), funds + realized - committed)
        margin = self.data.request('POST', '/margincalculator', {'dhanClientId': self.data.client_id, 'exchangeSegment': 'NSE_FNO', 'transactionType': 'BUY', 'quantity': quantity, 'productType': 'INTRADAY', 'securityId': contract.security_id, 'price': float(price)})
        if not isinstance(margin, dict):
            raise ExecutionError('invalid Dhan margin response')
        required = max(price * quantity, number(margin.get('totalMargin'), 'required margin', zero=True)) + number(margin.get('brokerage'), 'brokerage', zero=True)
        if funds < required or number(margin.get('availableBalance'), 'margin available', zero=True) < required or number(margin.get('insufficientBalance'), 'insufficient balance', zero=True) > 0:
            LOG.warning('Skipping entry: insufficient funds/margin')
            return
        manual_snapshot = {}
        if self.mode == 'LIVE':
            books = read_books(self.data)
            if self.account_controls is not None:
                self.account_controls.check(books[1])
            self.reconcile(set(), books)
            if contract.security_id in occupied_contracts(*books):
                LOG.warning('Skipping entry: contract became occupied during preflight')
                return
            manual_snapshot = {str(row['orderId']): row.get('filledQty', 0) for row in books[0] if row.get('exchangeSegment') == 'NSE_FNO' and str(row.get('securityId')) == contract.security_id}
        now = self.data.clock()
        if now.date() != day or not (9, 15) <= (now.hour, now.minute) < (15, 0):
            LOG.warning('Skipping entry: preflight ended outside the confirmed entry window')
            return
        if not 0 <= (now - quote.timestamp).total_seconds() <= 10:
            raise DataError('entry quote became stale during preflight')
        confirmed_at = signal.timestamp + timedelta(minutes=self.settings.timeframe_minutes)
        if not 0 <= (now - confirmed_at).total_seconds() <= 75:
            LOG.warning('Skipping entry: confirmation expired during preflight')
            return
        item = {'id': uuid.uuid4().hex, 'day': day.isoformat(), 'side': signal.option_to_buy, 'contract': self._contract_dict(contract), 'bought': 0, 'owned': 0, 'entry_premium': '0', 'realized': '0', 'spot_stop': str(signal.stop), 'spot_t1': str(signal.t1), 'peak': '0', 'close_peak': None, 'trailing_stop': None, 't1_touched': False, 'exit_requested': None, 'peak_trail_active': False, 'entry_time': now.isoformat(), 'confirmed_at': confirmed_at.isoformat(), 'manual_snapshot': manual_snapshot}
        self._submit(item, 'BUY', quantity, price, quote.timestamp)

    def manage(self, quotes: dict[str, Quote], now: datetime, completed_closes=None):
        completed_closes = completed_closes or {}
        day = self.settings.confirmed_for
        pnl = self.daily_pnl(quotes)
        if self.settings.profit_limit is not None and pnl >= self.settings.profit_limit or (self.settings.loss_limit is not None and pnl <= -self.settings.loss_limit):
            self.latch(day)
        items = [p for p in self.positions() if p['owned']]
        both = {p['side'] for p in items} == {'CALL', 'PUT'}
        for item in items:
            contract = self.contract(item)
            quote = quotes[contract.security_id]
            state = Position(item['side'], Decimal(item['entry_premium']), Decimal(item['spot_stop']), Decimal(item['spot_t1']))
            state.highest_live_premium = Decimal(item['peak'])
            state.highest_completed_close = Decimal(item['close_peak']) if item['close_peak'] else None
            state.trailing_stop = Decimal(item['trailing_stop']) if item['trailing_stop'] else None
            state.t1_touched = item['t1_touched']
            state.peak_trail_active = item.get('peak_trail_active', False)
            reason = item['exit_requested'] or ('square_off' if item['day'] != day.isoformat() else None) or exit_reason(state, self.settings, now=now, spot_ltp=quotes['13'].price, option_ltp=quote.price, daily_pnl=pnl, pnl_latched=self.latched(day), both_sides_open=both, completed_close=completed_closes.get(item['id']))
            item.update(peak=str(state.highest_live_premium), close_peak=str(state.highest_completed_close) if state.highest_completed_close is not None else None, trailing_stop=str(state.trailing_stop) if state.trailing_stop is not None else None, t1_touched=state.t1_touched, peak_trail_active=state.peak_trail_active, exit_requested=reason)
            with self.db:
                self._save('positions', item)
            if reason:
                pending = any((o['position'] == item['id'] and o['status'] not in TERMINAL for o in self.orders()))
                if pending:
                    LOG.error('Exit required but order unresolved: %s', item['id'])
                    continue
                if quote.bid is None:
                    raise DataError('exit bid unavailable')
                price = rounded(quote.bid, contract.tick, up=False)
                if price <= 0:
                    raise DataError('invalid exit limit price')
                self._submit(item, 'SELL', item['owned'], price, quote.timestamp)
                LOG.warning('%s exit requested: %s; only fills close exposure', self.mode, reason)

import logging
from decimal import Decimal, InvalidOperation
LOG = logging.getLogger(__name__)

class SafetyHalt(ExecutionError):
    pass

def signed_money(value) -> Decimal:
    if isinstance(value, bool):
        raise DataError('invalid signed P&L')
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise DataError('invalid signed P&L') from None
    if not result.is_finite():
        raise DataError('invalid signed P&L')
    return result

def read_books(data):
    orders = data.request('GET', '/orders')
    positions = data.request('GET', '/positions')
    if not isinstance(orders, list) or not isinstance(positions, list):
        raise DataError('invalid broker books')
    for row in orders:
        if not isinstance(row, dict) or row.get('orderStatus') not in PENDING | TERMINAL or (not str(row.get('orderId', '')).strip()):
            raise DataError('invalid order book row')
    for row in positions:
        if not isinstance(row, dict) or type(row.get('netQty')) is not int or (not str(row.get('securityId', '')).isdigit()):
            raise DataError('invalid position book row')
    return (orders, positions)

def occupied_contracts(orders, positions) -> set[str]:
    occupied = {str(row['securityId']) for row in positions if row.get('exchangeSegment') == 'NSE_FNO' and row['netQty'] != 0}
    occupied.update((str(row['securityId']) for row in orders if row.get('exchangeSegment') == 'NSE_FNO' and row['orderStatus'] in PENDING))
    return occupied

def admit_restart(orders, positions, *, key, pnl, count):
    previous = [row for row in orders if str(row.get('correlationId', '')).startswith(ORDER_PREFIX)]
    if not previous:
        if key or pnl is not None or count is not None:
            raise SafetyHalt('restart inputs provided but no matching strategy orders; verify account/date')
        return (Decimal(0), 0)
    securities = {str(row['securityId']) for row in previous}
    if any((row['orderStatus'] not in TERMINAL for row in previous)) or securities & occupied_contracts(orders, positions):
        raise SafetyHalt('prior strategy contracts are not flat/settled; close and reconcile manually')
    latest = max(previous, key=lambda row: (str(row.get('createTime', '')), str(row['orderId'])))
    LOG.warning('Prior strategy orders exist; flat-only restart key is broker orderId %s', latest['orderId'])
    minimum = sum((row.get('transactionType') == 'BUY' and number(row.get('filledQty'), 'filled quantity', zero=True) > 0 for row in previous))
    if key != str(latest['orderId']) or pnl is None or type(count) is not int or (count < minimum):
        raise SafetyHalt('set RESTART_KEY, reconciled RESTART_STRATEGY_PNL_INR and RESTART_TRADES_TODAY')
    return (signed_money(pnl), count)

class AccountControls:

    def __init__(self, data):
        self.data = data
        self.active_seen = False

    def check(self, positions):
        kill = self.data.request('GET', '/killswitch')
        pnl = self.data.request('GET', '/pnlExit')
        if not isinstance(kill, dict) or kill.get('killSwitchStatus') not in {'ACTIVATE', 'DEACTIVATE'}:
            raise DataError('unrecognized Dhan kill-switch response')
        if kill['killSwitchStatus'] == 'ACTIVATE':
            raise SafetyHalt('Dhan kill switch active; no automatic override')
        if not isinstance(pnl, dict) or pnl.get('pnlExitStatus') not in {'ACTIVE', 'INACTIVE', 'DISABLED'}:
            raise DataError('unrecognized Dhan account P&L response')
        if pnl['pnlExitStatus'] != 'ACTIVE':
            if self.active_seen:
                raise SafetyHalt('Dhan P&L exit became inactive; verify account and restart manually')
            return
        self.active_seen = True
        products = pnl.get('productType')
        if not isinstance(products, list) or not products or any((item not in {'INTRADAY', 'DELIVERY'} for item in products)):
            raise DataError('invalid Dhan P&L product scope')
        profit = number(pnl.get('profit'), 'account profit limit', zero=True)
        loss = number(pnl.get('loss'), 'account loss limit', zero=True)
        if profit == loss == 0:
            raise DataError('active account P&L limits are both zero')
        total = sum((signed_money(row.get('realizedProfit')) + signed_money(row.get('unrealizedProfit')) for row in positions if row.get('productType') in products), Decimal(0))
        if profit > 0 and total >= profit or (loss > 0 and total <= -loss):
            raise SafetyHalt('account-wide P&L threshold met; Dhan controls exits, verify all fills manually')

import fcntl
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
LOG = logging.getLogger(__name__)

def load_history(data, now, days, *, daily=False):
    start = datetime.combine((now - timedelta(days=days)).date(), OPEN, IST)
    result = {}
    cursor = start
    while cursor < now:
        end = min(cursor + timedelta(days=365 if daily else 30), now)
        bars = data.history('13', 'IDX_I', 'INDEX', cursor, end, daily=daily)
        for bar in bars:
            if bar.timestamp in result and result[bar.timestamp] != bar:
                raise DataError('conflicting historical candles')
            result[bar.timestamp] = bar
        cursor = end
    if not result:
        raise DataError('Dhan returned no history')
    return result

def validate_coverage(minutes, now):
    by_day = {}
    for bar in minutes:
        by_day.setdefault(bar.timestamp.date(), set()).add(bar.timestamp)
    for day, stamps in by_day.items():
        opening = datetime.combine(day, OPEN, IST)
        end = min(datetime.combine(day, CLOSE, IST), now.replace(second=0, microsecond=0))
        expected = set()
        cursor = opening
        while cursor < end:
            expected.add(cursor)
            cursor += timedelta(minutes=1)
        if stamps != expected:
            raise DataError(f'incomplete NIFTY minute coverage on {day.isoformat()}')

def evaluate(minutes, daily, now, interval, not_before):
    minutes = sorted(minutes, key=lambda bar: bar.timestamp)
    validate_coverage(minutes, now)
    chart = aggregate(minutes, interval, now)
    if not any((item.candle.timestamp.date() == now.date() for item in chart)):
        return []
    htf1 = aggregate(minutes, 15, now) if interval < 15 else []
    htf2 = aggregate(minutes, 30, now) if interval < 30 else []
    daily_bars = [CompletedBar(bar, datetime.combine(bar.timestamp.date(), CLOSE, IST)) for bar in sorted(daily, key=lambda bar: bar.timestamp) if bar.timestamp.date() < now.date()]
    provider = HigherTimeframePivots(htf1, htf2, daily_bars)
    indicator = KingTrade()
    result = []
    for completed in chart:
        signal = indicator.on_bar(completed.candle, provider.on_bar(completed.candle.timestamp))
        if signal is not None and completed.end > not_before and (0 <= (now - completed.end).total_seconds() <= 75):
            result.append(signal)
    return result

def _startup_checks(data, mode, today):
    if mode != 'LIVE':
        return
    profile = data.request('GET', '/profile')
    if not isinstance(profile, dict) or str(profile.get('dhanClientId')) != data.client_id or (not isinstance(profile.get('activeSegment'), str)) or (not {'d', 'derivative'} & {s.strip().lower() for s in profile['activeSegment'].split(',')}):
        raise ExecutionError('Dhan profile/derivatives authorization not established')
    try:
        valid = datetime.strptime(profile['tokenValidity'], '%d/%m/%Y %H:%M').replace(tzinfo=IST)
    except (KeyError, TypeError, ValueError):
        raise ExecutionError('Dhan token validity unavailable') from None
    if valid <= data.clock() or valid.date() < today:
        raise ExecutionError('Dhan token is expired')

class HistoryWorker:

    def __init__(self, data, settings, started):
        self.data, self.settings, self.started = (data, settings, started)
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.contracts = []
        self.output = ([], {})
        self.thread = threading.Thread(target=self._run, name='king-history', daemon=True)

    def update_positions(self, positions):
        with self.lock:
            self.contracts = [(p['id'], p['contract']['security_id'], p['entry_time']) for p in positions]

    def take(self):
        with self.lock:
            output = self.output
            self.output = ([], {})
            return output

    def _run(self):
        minutes, daily = ({}, {})
        while not self.stop.is_set():
            try:
                snapshot = self.data.clock()
                if snapshot.time() >= datetime.strptime('15:00', '%H:%M').time():
                    return
                if not daily:
                    daily = load_history(self.data, snapshot, DAILY_HISTORY_DAYS, daily=True)
                if not minutes:
                    minutes = load_history(self.data, snapshot, INTRADAY_HISTORY_DAYS)
                elif snapshot > datetime.combine(snapshot.date(), OPEN, IST):
                    update = self.data.history('13', 'IDX_I', 'INDEX', datetime.combine(snapshot.date(), OPEN, IST), snapshot)
                    minutes.update({bar.timestamp: bar for bar in update})
                ready = self.data.clock()
                signals = evaluate(list(minutes.values()), list(daily.values()), snapshot, self.settings.timeframe_minutes, self.started)
                signals = [signal for signal in signals if 0 <= (ready - (signal.timestamp + timedelta(minutes=self.settings.timeframe_minutes))).total_seconds() <= 75]
                closes = {}
                if self.settings.trailing_percent is not None:
                    with self.lock:
                        positions = list(self.contracts)
                    for position_id, security, entered in positions:
                        begin = max(datetime.fromisoformat(entered), datetime.combine(snapshot.date(), OPEN, IST))
                        bars = self.data.history(security, 'NSE_FNO', 'OPTIDX', datetime.combine(snapshot.date(), OPEN, IST), snapshot)
                        full = [b for b in aggregate(bars, self.settings.timeframe_minutes, snapshot) if b.candle.timestamp >= begin]
                        if full:
                            closes[position_id] = Decimal(str(max((b.candle.close for b in full))))
                with self.lock:
                    self.output = (signals, closes)
            except (DataError, ValueError) as exc:
                LOG.error('Signal history unavailable: %s', str(exc))
            self.stop.wait(30)

def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    settings = build_settings()
    mode = MODE
    now = datetime.now(IST)
    if settings.confirmed_for != now.date():
        raise ExecutionError("confirm today's IST date in daily_settings.py")
    client_id = os.getenv('DHAN_CLIENT_ID') or CLIENT_ID
    if not client_id or client_id.startswith('{{'):
        raise ExecutionError('set the Dhan client ID in Cloud secrets/runtime injection')
    data = DhanData(client_id, lambda: os.getenv('ACCESS_TOKEN') or os.getenv('DHAN_ACCESS_TOKEN') or ACCESS_TOKEN)
    if mode not in {'LIVE', 'PAPER'}:
        raise ExecutionError('MODE must be LIVE or PAPER')
    if mode == 'LIVE' and ORDER_ACCESS_CONFIRMED is not True:
        raise ExecutionError('confirm Dhan order authorization before selecting LIVE')
    if now.weekday() not in settings.weekdays:
        LOG.info('No entries: weekday not selected')
        return
    if now.date() in data.holidays(now.year):
        LOG.info('No entries: NSE F&O trading holiday')
        return
    directory = Path(STATE_DIRECTORY).resolve()
    directory.mkdir(parents=True, exist_ok=True)
    lock = (directory / 'worker.lock').open('a')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock.close()
        raise ExecutionError('another King Trade worker owns this state directory') from None
    execution = None
    history = None
    try:
        _startup_checks(data, mode, now.date())
        books = read_books(data)
        controls = AccountControls(data)
        baseline_pnl, baseline_count = (Decimal(0), 0)
        if mode == 'LIVE':
            controls.check(books[1])
            baseline_pnl, baseline_count = admit_restart(*books, key=RESTART_KEY, pnl=RESTART_STRATEGY_PNL_INR, count=RESTART_TRADES_TODAY)
        execution = Execution(str(directory / f'{mode.lower()}-{uuid.uuid4().hex}.sqlite'), data, settings, mode=mode, order_access_confirmed=ORDER_ACCESS_CONFIRMED, baseline_pnl=baseline_pnl, baseline_count=baseline_count, prior_correlations=[row.get('correlationId') for row in books[0]], account_controls=controls if mode == 'LIVE' else None)
        contracts = data.contracts(now.date())
        all_ids = {c.security_id for c in contracts}
        execution.reconcile(all_ids, books)
        started = data.clock()
        history = HistoryWorker(data, settings, started)
        history.update_positions([p for p in execution.positions() if p['owned']])
        history.thread.start()
        completed_closes = {}
        LOG.warning('%s mode. Stops are cloud-monitored, not broker-resident. No TradingView connection.', mode)
        while True:
            now = data.clock()
            try:
                books = read_books(data)
                if mode == 'LIVE':
                    controls.check(books[1])
                execution.reconcile(all_ids, books)
                held = [p for p in execution.positions() if p['owned']]
                if now.date() != settings.confirmed_for and (not held) and (not execution.pending()):
                    LOG.info('Daily confirmation expired; stopping')
                    break
                if now.time() >= datetime.strptime('15:00', '%H:%M').time() and (not held) and (not execution.pending()):
                    LOG.info('15:00 cutoff; confirmed flat, stopping')
                    break
                if now.time() < OPEN and (not held) and (not execution.pending()):
                    time.sleep(5)
                    continue
                held_contracts = [execution.contract(p) for p in held]
                quotes = data.quotes(held_contracts)
                execution.manage(quotes, data.clock(), completed_closes)
                history.update_positions([p for p in execution.positions() if p['owned']])
                signals, closes = history.take()
                completed_closes.update(closes)
                for signal in signals:
                    now = data.clock()
                    spot = data.quotes([])['13'].price
                    selection = settings.call_strike if signal.option_to_buy == 'CALL' else settings.put_strike
                    books = read_books(data)
                    if mode == 'LIVE':
                        controls.check(books[1])
                        execution.reconcile(all_ids, books)
                    contract = select_contract(contracts, now.date(), spot, signal.option_to_buy, selection, settings.expiry, occupied=occupied_contracts(*books))
                    held = [p for p in execution.positions() if p['owned']]
                    quotes = data.quotes([execution.contract(p) for p in held] + [contract])
                    execution.manage(quotes, data.clock(), completed_closes)
                    execution.enter(signal, contract, quotes, data.clock())
                    held = [p for p in execution.positions() if p['owned']]
                    quotes = data.quotes([execution.contract(p) for p in held])
                    execution.manage(quotes, data.clock(), completed_closes)
            except SafetyHalt as exc:
                LOG.critical('SAFETY HALT: %s. No recovery of lost trailing state; inspect Dhan manually.', exc)
                raise
            except (DataError, ExecutionError) as exc:
                LOG.error('Automation blocked/error: %s; inspect Dhan for unresolved exposure', str(exc))
                time.sleep(5)
            time.sleep(1.1)
    finally:
        if history is not None:
            history.stop.set()
            history.thread.join(timeout=1)
        if execution is not None:
            execution.close()
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()

def build_settings() -> DailySettings:
    if CONFIRM_TRADE_DATE is None:
        raise ValueError('Confirm the trading date before starting')
    return DailySettings(confirmed_for=date.fromisoformat(CONFIRM_TRADE_DATE), call_lots=CALL_LOTS, put_lots=PUT_LOTS, call_strike=CALL_STRIKE, put_strike=PUT_STRIKE, expiry=EXPIRY, timeframe_minutes=TIMEFRAME_MINUTES, weekdays=tuple((('MON', 'TUE', 'WED', 'THU', 'FRI').index(day) for day in TRADE_WEEKDAYS)), profit_limit=_optional_decimal(PROFIT_LIMIT_INR), loss_limit=_optional_decimal(LOSS_LIMIT_INR), max_trades=MAX_TRADES, trailing_percent=_optional_decimal(TRAILING_STOP_PERCENT), stop_percent=_optional_decimal(STOP_LOSS_PERCENT), target_percent=_optional_decimal(TARGET_PERCENT))

def _optional_decimal(value):
    return None if value is None else Decimal(str(value))

if __name__ == "__main__":
    main()

