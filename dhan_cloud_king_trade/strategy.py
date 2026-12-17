"""Pure risk decisions; this module never places or manages broker orders."""
from dataclasses import dataclass, field
from datetime import date, datetime, time as wall_time
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo
IST = ZoneInfo('Asia/Kolkata')
ENTRY_OPEN = wall_time(9, 15)
SQUARE_OFF = wall_time(15, 10)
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
        for name, value in (('call_lots', self.call_lots), ('put_lots', self.put_lots), ('timeframe_minutes', self.timeframe_minutes)):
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
        for name, value in (('profit_limit', self.profit_limit), ('loss_limit', self.loss_limit), ('trailing_percent', self.trailing_percent), ('stop_percent', self.stop_percent), ('target_percent', self.target_percent)):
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
        for name, value in (('entry_premium', self.entry_premium), ('spot_stop', self.spot_stop), ('spot_t1', self.spot_t1)):
            _positive(value, name)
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

"""NIFTY spot, completed-bar translation of the supplied King Trade indicator.

This module computes signal candidates only. It never connects to a broker.
See README.md for the higher-timeframe input contract and parity limitations.
"""
from bisect import bisect_left, bisect_right, insort
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import math
from typing import Optional

@dataclass(frozen=True)
class Candle:
    """Completed standard NIFTY spot bar; timestamp is the bar's start."""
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
    """Pine request.security pivot events known at the start of this bar.

    Provide 15m/30m values only on their timeframe-change bars, and daily_pivots
    only when the Pine daily pivot accumulator grows. Do not send the same
    event again. Missing values are None, not invented prices.
    """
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
    """Stateful indicator calculation on chronologically ordered closed bars."""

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
        """Process one completed bar with its supplied higher-timeframe events."""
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

"""Project completed higher-timeframe candle pivots onto NIFTY chart bars."""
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
    """Consume ordered completed 15m, 30m and daily bars without lookahead.

    Include sufficient prior history in each stream. End timestamps must be
    actual session-aware completion times, including shortened sessions.
    """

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
        if self.previous is not None and (len(first) > 1 or len(second) > 1 or (len(daily) > 1 and timestamp.date() == self.previous.date())):
            self.failed = True
            raise ValueError('missing chart bars or inconsistent higher-timeframe history')
        self.previous = timestamp
        h1_high, h1_low = first[-1] if first else (None, None)
        h2_high, h2_low = second[-1] if second else (None, None)
        daily_pivots = tuple((value for pair in daily for value in pair if value is not None))[-300:]
        return HigherLevels(h1_high, h1_low, h2_high, h2_low, daily_pivots)
