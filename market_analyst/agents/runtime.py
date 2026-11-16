"""Verified input adapters and a separate paper journal. No order API exists here."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_DOWN
import json
from math import isfinite
import os
from pathlib import Path
import sqlite3


def timestamp(value):
    try:
        result = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return result if result.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


class CalendarBatch(tuple):
    def __new__(cls, events=(), *, verified=False, start=None, end=None, fetched_at=None):
        obj = super().__new__(cls, events)
        obj.verified, obj.start, obj.end, obj.fetched_at = verified, start, end, fetched_at
        return obj


def calendar_clearance(batch, related_events, now):
    """An empty calendar is clear only after a successful covered provider fetch."""
    before, after = timedelta(minutes=30), timedelta(minutes=30)
    for event in related_events:
        when = getattr(event, 'scheduled_at', None)
        if when is None or when.utcoffset() is None:
            return 'unknown', False
        impact = str(getattr(event, 'impact', '')).lower()
        if impact not in {'low', 'medium', 'high'}:
            return 'unknown', False
        if impact == 'high' and when - before <= now <= when + after:
            return 'blocked', True
    if not isinstance(batch, CalendarBatch) or not batch.verified:
        return 'unknown', False
    if not all(isinstance(v, datetime) and v.utcoffset() is not None
               for v in (batch.start, batch.end, batch.fetched_at)):
        return 'unknown', False
    if not (batch.start <= now - after and batch.end >= now + before
            and 0 <= (now - batch.fetched_at).total_seconds() <= 600):
        return 'unknown', False
    return 'verified_clear', False


def relevant_calendar_events(symbol, events):
    """Conservative currency mapping for FX, metals, energy and index CFDs."""
    currencies = set(symbol.split('/')) if '/' in symbol else {
        'GER40': {'EUR', 'USD'}, 'FRA40': {'EUR', 'USD'}, 'EU50': {'EUR', 'USD'},
        'UK100': {'GBP', 'USD'}, 'JPN225': {'JPY', 'USD'},
        'AUS200': {'AUD', 'USD'}, 'HK50': {'HKD', 'CNY', 'USD'},
        'NAS100': {'USD'}, 'SPX500': {'USD'}, 'US30': {'USD'},
        'WTI': {'USD'}, 'BRENT': {'USD'}, 'NATGAS': {'USD'},
    }.get(symbol)
    if currencies is None:
        return tuple(events)  # Unknown mapping must not silently discard risk.
    return tuple(e for e in events if not e.affected_assets or
                 currencies.intersection(str(a).upper() for a in e.affected_assets))


def load_sizing(symbol, now, *, current_reference=None):
    """Read operator-verified broker-export values; reject stale or mixed currency data.

    value_per_price_unit is in ACCOUNT currency per one broker quantity unit.
    It is never inferred from a symbol name or treated as an MT5 lot conversion.
    """
    path = os.getenv('V3_RISK_SNAPSHOT_PATH', '').strip()
    if not path:
        return {}, 'RISK_SNAPSHOT_NOT_CONFIGURED'
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'))
        instrument = data['instruments'][symbol]
        for row in (data, instrument):
            observed = timestamp(row.get('observed_at'))
            if row.get('verified') is not True or not row.get('source') or observed is None:
                raise ValueError('unverified')
            if not 0 <= (now - observed).total_seconds() <= 900:
                raise ValueError('stale')
        currency = data['account_currency']
        if not currency or instrument['value_currency'] != currency:
            raise ValueError('currency')
        if instrument.get('quantity_unit') not in {'IG_CONTRACT', 'MT5_LOT'}:
            raise ValueError('quantity unit')
        if instrument['quantity_unit'] == 'MT5_LOT':
            # A cash CFD and an MT5 ticker must explicitly share a price family.
            bid, ask = float(instrument['reference_bid']), float(instrument['reference_ask'])
            if (instrument.get('price_family_verified') is not True or current_reference is None
                    or not all(isfinite(v) and v > 0 for v in (bid, ask, current_reference))
                    or ask < bid or abs((bid+ask)/2-current_reference) > max(10*(ask-bid), .001*current_reference)):
                raise ValueError('price family')
        numeric = ('value_per_price_unit', 'quantity_step', 'minimum_quantity', 'maximum_quantity',
                   'estimated_slippage', 'extra_cost_price_units')
        if isinstance(data['equity'], bool) or any(isinstance(instrument[k], bool) for k in numeric):
            raise ValueError('boolean numeric input')
        values = {key: float(instrument[key]) for key in
                  ('value_per_price_unit', 'quantity_step', 'minimum_quantity', 'maximum_quantity')}
        values['equity'] = float(data['equity'])
        if not all(isfinite(v) and v > 0 for v in values.values()):
            raise ValueError('numeric')
        if values['minimum_quantity'] > values['maximum_quantity']:
            raise ValueError('limits')
        costs = {key: float(instrument[key]) for key in ('estimated_slippage', 'extra_cost_price_units')}
        if not all(isfinite(v) and v >= 0 for v in costs.values()) or instrument.get('costs_verified') is not True:
            raise ValueError('costs')
        return dict(equity=values['equity'],
                    contract_value_per_price_unit=values['value_per_price_unit'],
                    quantity_step=values['quantity_step'], minimum_quantity=values['minimum_quantity'],
                    maximum_quantity=values['maximum_quantity'],
                    quantity_unit=instrument['quantity_unit'], costs_verified=True, **costs), 'VERIFIED_BROKER_EXPORT'
    except (OSError, ValueError, TypeError, KeyError, OverflowError, AttributeError):
        return {}, 'RISK_SNAPSHOT_INVALID_OR_STALE'


def rounded_quantity(units, step, minimum, maximum):
    value = (Decimal(str(min(units, maximum))) / Decimal(str(step))).to_integral_value(rounding=ROUND_DOWN) * Decimal(str(step))
    return float(value) if value >= Decimal(str(minimum)) else 0.0


class PaperJournal:
    """Simulated fills only; no claim that a human or broker opened a trade."""
    def __init__(self, path):
        self.path = str(path)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS v3_paper_trades (
                id INTEGER PRIMARY KEY, symbol TEXT, side TEXT, opened_at TEXT,
                entry REAL, original_stop REAL, stop REAL, tp1 REAL, tp2 REAL,
                partial INTEGER DEFAULT 0, status TEXT DEFAULT 'OPEN', net_r REAL,
                last_bar TEXT, closed_at TEXT, review_json TEXT)''')
            columns = {r[1] for r in db.execute('PRAGMA table_info(v3_paper_trades)')}
            for name, definition in (('friction', 'REAL DEFAULT 0'), ('costs_verified', 'INTEGER DEFAULT 0')):
                if name not in columns:
                    db.execute(f'ALTER TABLE v3_paper_trades ADD COLUMN {name} {definition}')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS v3_one_open_symbol ON v3_paper_trades(symbol) WHERE status='OPEN'")

    def open(self, candidate, review, now):
        if review.get('decision') != 'PAPER_CANDIDATE' or review.get('live_trading_allowed') is not False:
            return False
        risk = next((f['metrics'] for f in review['findings'] if f['agent'] == 'risk_manager'), {})
        entry = risk.get('entry_reference')
        if entry is None:
            return False
        with closing(sqlite3.connect(self.path)) as db, db:
            # Enforce the portfolio limit transactionally as well as in the reviewer.
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT COUNT(*) FROM v3_paper_trades WHERE status='OPEN'").fetchone()[0] >= 5:
                return False
            cursor = db.execute('''INSERT OR IGNORE INTO v3_paper_trades
                (symbol,side,opened_at,entry,original_stop,stop,tp1,tp2,review_json,friction,costs_verified)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                (candidate.symbol, candidate.side, now.isoformat(), entry, candidate.stop,
                 candidate.stop, candidate.target, candidate.target2, json.dumps(review, allow_nan=False),
                 candidate.estimated_slippage + candidate.extra_cost_price_units, int(candidate.costs_verified)))
            return cursor.rowcount == 1

    def observe(self, symbol, candles, now, *, bar_seconds=300):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM v3_paper_trades WHERE symbol=? AND status='OPEN'", (symbol,)).fetchall()
            for row in rows:
                opened = timestamp(row['opened_at'])
                stop, partial = row['stop'], bool(row['partial'])
                friction = row['friction']
                risk = abs(row['entry'] - row['original_stop']) + friction
                direction = 1 if row['side'] == 'BUY' else -1
                # Reject duplicate/misordered input rather than retroactively replaying it.
                bars = tuple(candles)
                if any(b.timestamp >= a.timestamp for b, a in zip(bars, bars[1:])):
                    continue
                for bar in bars:
                    if (bar.timestamp < opened or bar.timestamp + timedelta(seconds=bar_seconds) > now
                            or row['last_bar'] and bar.timestamp <= timestamp(row['last_bar'])):
                        continue
                    deadline = opened + timedelta(hours=4)
                    if bar.timestamp + timedelta(seconds=bar_seconds) > deadline:
                        break
                    hit_stop = bar.low <= stop if direction == 1 else bar.high >= stop
                    target = row['tp2'] if partial else row['tp1']
                    hit_target = bar.high >= target if direction == 1 else bar.low <= target
                    status, result = 'OPEN', None
                    if hit_stop and hit_target:
                        status = 'AMBIGUOUS'
                    elif hit_stop:
                        # Gap through stop uses the worse bar-open price.
                        fill = min(stop, bar.open) if direction == 1 else max(stop, bar.open)
                        result = (direction * (fill - row['entry']) - friction) / risk
                        result = .5 * (direction * (row['tp1'] - row['entry']) - friction) / risk + .5 * result if partial else result
                        status = 'CLOSED'
                    elif hit_target:
                        if not partial and row['tp2'] is not None:
                            # Move the stop only for subsequent candles; never assume intrabar order.
                            if (bar.high >= row['tp2'] if direction == 1 else bar.low <= row['tp2']):
                                status = 'AMBIGUOUS'
                            else:
                                partial, stop = True, row['entry']
                        else:
                            result = (direction * (target - row['entry']) - friction) / risk
                            result = .5 * (direction * (row['tp1'] - row['entry']) - friction) / risk + .5 * result if partial else result
                            status = 'CLOSED'
                    db.execute('''UPDATE v3_paper_trades SET stop=?,partial=?,status=?,net_r=?,last_bar=?,closed_at=? WHERE id=?''',
                               (stop, int(partial), status, result, bar.timestamp.isoformat(),
                                (bar.timestamp + timedelta(seconds=bar_seconds)).isoformat() if status != 'OPEN' else None, row['id']))
                    if status != 'OPEN':
                        break
                db.execute("UPDATE v3_paper_trades SET status='EXPIRED',closed_at=? WHERE id=? AND status='OPEN' AND opened_at<=?",
                           (now.isoformat(), row['id'], (now-timedelta(hours=4)).isoformat()))

    def metrics(self):
        with closing(sqlite3.connect(self.path)) as db:
            statuses = dict(db.execute('SELECT status,COUNT(*) FROM v3_paper_trades GROUP BY status'))
            results = [r[0] for r in db.execute("SELECT net_r FROM v3_paper_trades WHERE status='CLOSED' ORDER BY closed_at,id")]
            costs_verified = bool(results) and db.execute("SELECT COUNT(*) FROM v3_paper_trades WHERE status='CLOSED' AND costs_verified=0").fetchone()[0] == 0
        equity = peak = drawdown = 0.0
        for result in results:
            equity += result
            peak = max(peak, equity)
            drawdown = max(drawdown, peak-equity)
        return dict(mode='PAPER_SIMULATION', sample=len(results), open=statuses.get('OPEN', 0),
                    ambiguous=statuses.get('AMBIGUOUS', 0), expired=statuses.get('EXPIRED', 0),
                    win_rate=(sum(v > 0 for v in results)/len(results) if results else None),
                    mean_r=(sum(results)/len(results) if results else None), total_r=sum(results),
                    max_drawdown_r=drawdown, costs_included=costs_verified, profitability_verified=False)
