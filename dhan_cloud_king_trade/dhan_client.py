"""Dhan-only REST data and NIFTY option selection; no order writes."""
import csv
import io
import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, time as wall_time, timedelta
from decimal import Decimal, InvalidOperation
from email.utils import parsedate_to_datetime
from typing import Callable
from zoneinfo import ZoneInfo
import requests
from strategy import CompletedBar
from strategy import Candle
IST = ZoneInfo('Asia/Kolkata')
OPEN = wall_time(9, 15)
CLOSE = wall_time(15, 30)
MASTER_URL = 'https://images.dhan.co/api-data/api-scrip-master.csv'
LOG = logging.getLogger(__name__)
_PACE_LOCK = threading.Lock()
_NEXT_REQUEST = 0.0
_RETRY_UNTIL = 0.0

class DataError(RuntimeError):
    """Unusable or unavailable Dhan evidence; never a no-signal result."""

class TransientReadError(DataError):
    """A read-only Dhan request returned a temporary gateway error."""

class OrderNotSent(DataError):
    """Order preflight failed before invoking the transport."""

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

    def __init__(self, client_id: str, token_provider: Callable[[], str], *, http=requests, clock=lambda: datetime.now(IST)):
        if not client_id or not callable(token_provider):
            raise ValueError('Dhan client ID and token provider are required')
        self.client_id = client_id
        self.token_provider = token_provider
        self.http = http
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
        if before_send is not None:
            before_send()
        try:
            response = self.http.request(method, 'https://api.dhan.co/v2' + path, json=payload, timeout=10, headers={'access-token': token, 'client-id': self.client_id, 'Content-Type': 'application/json', 'Accept': 'application/json'})
            if response.status_code == 429:
                delay = 60.0
                retry = response.headers.get('Retry-After')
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
            if not 200 <= response.status_code < 300:
                if method == 'GET' and response.status_code in {502, 503, 504}:
                    raise TransientReadError(f'Dhan HTTP {response.status_code} on read')
                code = 'unavailable'
                try:
                    detail = response.json()
                except ValueError:
                    detail = None
                if isinstance(detail, dict):
                    candidate = detail.get('errorCode')
                    if isinstance(candidate, (str, int)) and (not isinstance(candidate, bool)):
                        candidate = str(candidate)
                        if 0 < len(candidate) <= 30 and all((c in 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_' for c in candidate)):
                            code = candidate
                raise DataError(f'Dhan HTTP {response.status_code}: {method} {path}; errorCode={code}')
            body = response.json()
        except requests.RequestException:
            raise DataError('Dhan transport unavailable') from None
        except ValueError:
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
            payload.update(interval='1', fromDate=(start.astimezone(IST) - timedelta(minutes=1)).strftime('%Y-%m-%d %H:%M:%S'), toDate=end.astimezone(IST).strftime('%Y-%m-%d %H:%M:%S'))
        try:
            raw = self.request('POST', '/charts/historical' if daily else '/charts/intraday', payload)
        except DataError as exc:
            from_date, to_date = (payload['fromDate'], payload['toDate'])
            raise DataError(f'{exc}; history {from_date} to {to_date}') from None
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
            response = self.http.get(MASTER_URL, timeout=30)
            response.raise_for_status()
            return parse_master(csv.DictReader(io.StringIO(response.content.decode('utf-8-sig'))), today)
        except (requests.RequestException, UnicodeDecodeError):
            raise DataError('Dhan security master unavailable') from None

    def holidays(self, year: int) -> set[date]:
        try:
            response = self.http.get('https://www.nseindia.com/api/holiday-master?type=trading', headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'application/json'}, timeout=15)
            response.raise_for_status()
            body = response.json()
        except (requests.RequestException, ValueError):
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
    """Session-anchored aggregation; reject completed buckets with missing minutes."""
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

"""In-memory execution. PAPER never writes to Dhan."""
import copy
import logging
import uuid
from dataclasses import asdict
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from strategy import ENTRY_OPEN, SQUARE_OFF, DailySettings, Position, entry_block_reason, exit_reason
LOG = logging.getLogger(__name__)
TERMINAL = {'TRADED', 'REJECTED', 'CANCELLED', 'EXPIRED'}
PENDING = {'TRANSIT', 'PENDING', 'PART_TRADED'}
ORDER_PREFIX = 'KTN'

class ExecutionError(RuntimeError):
    pass

def rounded(value: Decimal, tick: Decimal, *, up: bool) -> Decimal:
    return (value / tick).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * tick

class Execution:

    def __init__(self, data, settings: DailySettings, *, mode: str='PAPER', order_access_confirmed: bool=False, baseline_pnl: Decimal=Decimal(0), baseline_count: int=0, prior_correlations=(), account_controls=None):
        if mode not in {'PAPER', 'LIVE'}:
            raise ValueError('mode must be PAPER or LIVE')
        if mode == 'LIVE' and order_access_confirmed is not True:
            raise ExecutionError('confirm Dhan order authorization before selecting LIVE')
        self._positions = {}
        self._orders = {}
        self._signals = {}
        self._halted_days = set()
        self.data, self.settings, self.mode = (data, settings, mode)
        self.baseline_pnl, self.baseline_count = (baseline_pnl, baseline_count)
        self.prior_correlations = set(prior_correlations)
        self.account_controls = account_controls

    def close(self):
        pass

    def positions(self):
        return copy.deepcopy(list(self._positions.values()))

    def orders(self):
        return copy.deepcopy(list(self._orders.values()))

    def _save(self, table, item):
        if table not in {'positions', 'orders'}:
            raise ValueError('invalid state table')
        target = self._positions if table == 'positions' else self._orders
        target[item['id']] = copy.deepcopy(item)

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
        self._halted_days.add(day)

    def latched(self, day: date):
        return day in self._halted_days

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
                if now.date() != self.settings.confirmed_for or not ENTRY_OPEN <= now.time() < SQUARE_OFF or (not 0 <= (now - confirmed).total_seconds() <= 75):
                    raise OrderNotSent('entry expired before transport')
        guard()
        now = self.data.clock()
        order = {'id': ORDER_PREFIX + uuid.uuid4().hex[:22], 'position': position['id'], 'side': side, 'quantity': quantity, 'filled': 0, 'value': '0', 'status': 'UNKNOWN', 'created_at': now.isoformat(), 'reference_price': str(price)}
        self._save('positions', position)
        self._save('orders', order)
        if self.mode == 'PAPER':
            record = {'correlationId': order['id'], 'orderStatus': 'TRADED', 'transactionType': side, 'quantity': quantity, 'filledQty': quantity, 'averageTradedPrice': float(price), 'securityId': position['contract']['security_id'], 'exchangeSegment': 'NSE_FNO', 'productType': 'INTRADAY'}
            self._apply(order, record)
            return
        try:
            ack = self.data.request('POST', '/orders', {'dhanClientId': self.data.client_id, 'correlationId': order['id'], 'transactionType': side, 'exchangeSegment': 'NSE_FNO', 'productType': 'INTRADAY', 'orderType': 'MARKET', 'validity': 'IOC', 'securityId': position['contract']['security_id'], 'quantity': quantity, 'price': 0, 'triggerPrice': 0, 'disclosedQuantity': 0, 'afterMarketOrder': False}, before_send=guard)
        except OrderNotSent:
            order['status'] = 'REJECTED'
            self._save('orders', order)
            LOG.warning('Order preflight failed before transport; no order sent')
            raise
        except DataError:
            LOG.error('LIVE write unresolved: %s. Never resubmitting this intent.', order['id'])
            raise
        if not isinstance(ack, dict) or not str(ack.get('orderId', '')).strip():
            raise ExecutionError('ambiguous Dhan acknowledgment; reconcile, never retry')
        order['broker_id'] = str(ack['orderId'])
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
        if key in self._signals:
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
        self._signals[key] = reason or 'checking_funds'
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
        margin_available = number(margin.get('availableBalance'), 'margin available', zero=True)
        shortfall = number(margin.get('insufficientBalance'), 'insufficient balance', zero=True)
        if funds < required or margin_available < required or shortfall > 0:
            LOG.warning('Skipping entry: insufficient funds/margin; side=%s strike=%s expiry=%s lots=%s lot_size=%s quantity=%s ask=%s premium_cost=%s fundlimit_available=%s margin_available=%s total_margin=%s brokerage=%s required=%s broker_shortfall=%s fundlimit_failed=%s margin_balance_failed=%s shortfall_failed=%s', signal.option_to_buy, contract.strike, contract.expiry, lots, contract.lot_size, quantity, price, price * quantity, funds, margin_available, margin['totalMargin'], margin['brokerage'], required, shortfall, funds < required, margin_available < required, shortfall > 0)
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
        if now.date() != day or not ENTRY_OPEN <= now.time() < SQUARE_OFF:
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

"""Read-only account controls and explicit, flat-only restart admission."""
import logging
from decimal import Decimal, InvalidOperation
LOG = logging.getLogger(__name__)

class SafetyHalt(ExecutionError):
    """No more writes: inspect/reconcile manually before a fresh session."""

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
        self.missing_pnl_reported = False

    def check(self, positions):
        kill = self.data.request('GET', '/killswitch')
        pnl = self.data.request('GET', '/pnlExit')
        if not isinstance(kill, dict) or kill.get('killSwitchStatus') not in {'ACTIVATE', 'ACTIVE', 'DEACTIVATE', 'INACTIVE'}:
            raise DataError('unrecognized Dhan kill-switch response')
        if kill['killSwitchStatus'] in {'ACTIVATE', 'ACTIVE'}:
            raise SafetyHalt('Dhan kill switch active; no automatic override')
        if not isinstance(pnl, dict):
            raise DataError('unrecognized Dhan account P&L response')
        pnl_status = pnl.get('pnlExitStatus')
        if pnl_status is None:
            if self.active_seen:
                raise SafetyHalt('Dhan P&L exit status disappeared; verify account and restart manually')
            if not self.missing_pnl_reported:
                LOG.warning('Dhan reports no P&L exit status; applying local limits and trade cap only')
                self.missing_pnl_reported = True
            return
        if pnl_status not in {'ACTIVE', 'INACTIVE', 'DISABLED'}:
            raise DataError('unrecognized Dhan account P&L response')
        self.missing_pnl_reported = False
        if pnl_status != 'ACTIVE':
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
