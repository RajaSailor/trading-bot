import config
"""Dhan-native NIFTY automation. Run: python -m king_trade_cloud.run"""
import logging
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal
from dhan_client import CLOSE, IST, OPEN, DataError, DhanData, TransientReadError, aggregate, select_contract
from dhan_client import Execution, ExecutionError
from strategy import CompletedBar, HigherTimeframePivots
from strategy import KingTrade
from dhan_client import AccountControls, SafetyHalt, admit_restart, occupied_contracts, read_books
from strategy import SQUARE_OFF
LOG = logging.getLogger(__name__)

def load_history(data, now, days, *, daily=False):
    start = datetime.combine((now - timedelta(days=days)).date(), OPEN, IST)
    history_end = now
    if daily:
        start = start.replace(hour=0, minute=0)
        history_end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    result = {}
    cursor = start
    while cursor < history_end:
        end = min(cursor + timedelta(days=365 if daily else 30), history_end)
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
    minutes = sorted((bar for bar in minutes if bar.timestamp.astimezone(IST).weekday() < 5), key=lambda bar: bar.timestamp)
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
    """Keep downloads/replays off the position-monitoring thread."""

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
                if snapshot.time() >= SQUARE_OFF:
                    return
                if not daily:
                    daily = load_history(self.data, snapshot, config.DAILY_HISTORY_DAYS, daily=True)
                if not minutes:
                    minutes = load_history(self.data, snapshot, config.INTRADAY_HISTORY_DAYS)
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

def check_startup_controls(controls, positions):
    for attempt in range(3):
        try:
            controls.check(positions)
            return
        except TransientReadError as exc:
            if attempt == 2:
                raise
            LOG.warning('%s; retrying startup control check (%s/3)', exc, attempt + 2)
            time.sleep(2 * (attempt + 1))

def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    now = datetime.now(IST)
    if now.weekday() >= 5 or not OPEN <= now.time() < CLOSE:
        LOG.info('Market closed: regular NSE session is weekdays 09:15-15:30 IST; no orders sent')
        return
    settings = config.build_settings(now.date())
    if now.time() >= SQUARE_OFF:
        LOG.info('Strategy session closed: no entries at/after 15:10 IST; review any prior broker exposure manually')
        return
    if now.weekday() not in settings.weekdays:
        LOG.info('Strategy disabled today by TRADE_WEEKDAYS; no orders sent')
        return
    mode = config.MODE
    client_id = config.CLIENT_ID
    if not client_id or client_id.startswith('{{'):
        raise ExecutionError('set the Dhan client ID in Cloud secrets/runtime injection')
    data = DhanData(client_id, lambda: config.ACCESS_TOKEN)
    if mode not in {'LIVE', 'PAPER'}:
        raise ExecutionError('MODE must be LIVE or PAPER')
    if mode == 'LIVE' and config.ORDER_ACCESS_CONFIRMED is not True:
        raise ExecutionError('confirm Dhan order authorization before selecting LIVE')
    if mode == 'LIVE' and config.SINGLE_WORKER_CONFIRMED is not True:
        raise ExecutionError('confirm only one Cloud worker will run')
    if now.date() in data.holidays(now.year):
        LOG.info('Market closed: NSE F&O trading holiday; no orders sent')
        return
    execution = None
    history = None
    try:
        _startup_checks(data, mode, now.date())
        books = read_books(data)
        controls = AccountControls(data)
        baseline_pnl, baseline_count = (Decimal(0), 0)
        if mode == 'LIVE':
            check_startup_controls(controls, books[1])
            baseline_pnl, baseline_count = admit_restart(*books, key=config.RESTART_KEY, pnl=config.RESTART_STRATEGY_PNL_INR, count=config.RESTART_TRADES_TODAY)
        execution = Execution(data, settings, mode=mode, order_access_confirmed=config.ORDER_ACCESS_CONFIRMED, baseline_pnl=baseline_pnl, baseline_count=baseline_count, prior_correlations=[row.get('correlationId') for row in books[0]], account_controls=controls if mode == 'LIVE' else None)
        contracts = data.contracts(now.date())
        all_ids = {c.security_id for c in contracts}
        execution.reconcile(all_ids, books)
        started = data.clock()
        history = HistoryWorker(data, settings, started)
        history.update_positions([p for p in execution.positions() if p['owned']])
        history.thread.start()
        completed_closes = {}
        LOG.warning('%s mode. Stops are cloud-monitored, not broker-resident. No TradingView connection.', mode)
        LOG.info('Signal replay excludes weekend intraday sessions; weekday minute coverage remains mandatory')
        while True:
            now = data.clock()
            try:
                books = read_books(data)
                if mode == 'LIVE':
                    controls.check(books[1])
                execution.reconcile(all_ids, books)
                held = [p for p in execution.positions() if p['owned']]
                if now.date() != settings.confirmed_for and (not held) and (not execution.pending()):
                    LOG.info('Trading session date changed; stopping')
                    break
                if now.time() >= SQUARE_OFF and (not held) and (not execution.pending()):
                    LOG.info('15:10 cutoff; confirmed flat, stopping')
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
if __name__ == '__main__':
    main()
