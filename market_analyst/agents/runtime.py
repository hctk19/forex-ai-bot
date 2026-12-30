"""Verified input adapters and a separate paper journal. No order API exists here."""
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_DOWN
import json
from ..storage_codec import loads as stored_json_loads, dumps as stored_json_dumps
import logging
from math import isfinite
import os
from pathlib import Path
import sqlite3
import tempfile


_V6_AUDIT_KEYS = {}  # one complete audit per changed ledger per process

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


from . import position_coach


class PaperJournal:
    """Simulated fills only; no claim that a human or broker opened a trade."""
    def __init__(self, path, *, team_lab=True):
        self.path = str(path)
        self.team_lab = team_lab
        self.last_admission_reason = None
        self._last_diagnostic_signature = None
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS v3_paper_trades (
                id INTEGER PRIMARY KEY, symbol TEXT, side TEXT, opened_at TEXT,
                entry REAL, original_stop REAL, stop REAL, tp1 REAL, tp2 REAL,
                partial INTEGER DEFAULT 0, status TEXT DEFAULT 'OPEN', net_r REAL,
                last_bar TEXT, closed_at TEXT, review_json TEXT)''')
            columns = {r[1] for r in db.execute('PRAGMA table_info(v3_paper_trades)')}
            for name, definition in (('friction', 'REAL DEFAULT 0'), ('costs_verified', 'INTEGER DEFAULT 0'),
                                     ('mfe_r','REAL'), ('mae_r','REAL'),
                                     ('observed_bars','INTEGER DEFAULT 0'), ('excursion_bars','INTEGER DEFAULT 0'),
                                     ('measurement_since','TEXT')):
                if name not in columns:
                    db.execute(f'ALTER TABLE v3_paper_trades ADD COLUMN {name} {definition}')
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS v3_one_open_symbol ON v3_paper_trades(symbol) WHERE status='OPEN'")
            db.execute('''CREATE TABLE IF NOT EXISTS v3_paper_events (
                id INTEGER PRIMARY KEY, trade_id INTEGER, at TEXT, event TEXT, detail TEXT)''')
            from ..family_diagnostics import initialize as initialize_family_diagnostics
            initialize_family_diagnostics(db)
            from ..instrument_journal import initialize as initialize_instruments
            initialize_instruments(db)
            position_coach.initialize(db)
            db.execute("""CREATE TABLE IF NOT EXISTS v3_learning_decisions(
                symbol TEXT,side TEXT,strategy TEXT,bar TEXT,fill_model TEXT,
                lesson TEXT,decision TEXT,PRIMARY KEY(symbol,side,strategy,bar,fill_model))""")
            db.execute('''CREATE TABLE IF NOT EXISTS v3_paper_reviews (
                id INTEGER PRIMARY KEY, at TEXT, symbol TEXT, decision TEXT, blockers TEXT)''')

            db.execute('''CREATE TABLE IF NOT EXISTS v3_market_group_scans (
                id INTEGER PRIMARY KEY, at TEXT, payload TEXT)''')
            db.execute('''CREATE TABLE IF NOT EXISTS v3_agent_team_sessions (
                id INTEGER PRIMARY KEY, at TEXT, symbol TEXT, review_json TEXT)''')

            db.execute('''CREATE TABLE IF NOT EXISTS v3_paper_notifications (
                trade_id INTEGER PRIMARY KEY, symbol TEXT, side TEXT, body TEXT,
                status TEXT DEFAULT 'PENDING', attempted_at TEXT, sent_at TEXT, error TEXT)''')
            from ..exit_trials import initialize
            initialize(db)
            db.execute("""CREATE TABLE IF NOT EXISTS v3_quote_evidence (
                id INTEGER PRIMARY KEY,symbol TEXT,at TEXT,payload TEXT)""")
            # Resume legacy timeouts without overwriting a newer OPEN position.
            # TRACKING is an active historical simulation, never a new notice/order.
            resumed = db.execute("SELECT id FROM v3_paper_trades WHERE status='EXPIRED' AND net_r IS NULL").fetchall()
            for (trade_id,) in resumed:
                db.execute("UPDATE v3_paper_trades SET status='TRACKING',closed_at=NULL WHERE id=?", (trade_id,))
                db.execute('INSERT INTO v3_paper_events(trade_id,at,event,detail) VALUES (?,?,?,?)',
                           (trade_id, datetime.now(UTC).isoformat(), 'TAKIP_YENIDEN_BASLADI',
                            'Eski sure siniri kaldirildi; ilk seviyeler ve son mum korunuyor'))

            from ..v6_audit import initialize
            initialize(db)
            self._emit_price_report(db)

    def _emit_price_report(self, db):
        log = logging.getLogger(__name__)
        if self.team_lab and os.getenv('PAPER_CLOSED_PRICE_AUDIT','1')=='1':
            try:
                from ..v6_audit import audit_main
                audit=audit_main(db)
                signature=tuple((r['id'],r['status'],r['net_r'],r['classification']) for r in audit)
                if signature != _V6_AUDIT_KEYS.get(self.path):
                    from collections import Counter
                    log.info('V6_MAIN_AUDIT | %s',json.dumps(dict(rows=len(audit),classification=dict(Counter(r['classification'] for r in audit)),broker_verified=False),allow_nan=False))
                    for item in audit:
                        log.info('V6_MAIN_AUDIT_ROW | %s',json.dumps(item,allow_nan=False))
                    _V6_AUDIT_KEYS[self.path]=signature
                report=list(self.closed_price_report(db))
                key=tuple((r['id'],r['net_r']) for r in report)
                if key != getattr(self,'_price_report_key',None):
                    for r in report:
                        log.info('PAPER_CLOSED_PRICE | %s',json.dumps(r,allow_nan=False))
                    self._price_report_key=key
            except Exception:
                log.exception('PAPER_CLOSED_PRICE_ERROR')

    def open(self, candidate, review, now, *, queue_notification=False):
        from ..quiet_hours import quiet_seconds
        if candidate.strategy_evidence.get('paper_rules_revision') and quiet_seconds(now):
            self.last_admission_reason = 'ISTANBUL_QUIET_HOURS'
            return False
        self.last_admission_reason = None
        if review.get('decision') != 'PAPER_CANDIDATE' or review.get('live_trading_allowed') is not False:
            self.last_admission_reason = 'AGENT_REVIEW_REJECTED'
            return False
        risk = next((f['metrics'] for f in review['findings'] if f['agent'] == 'risk_manager'), {})
        entry = risk.get('entry_reference')
        if entry is None:
            self.last_admission_reason = 'RISK_ENTRY_UNAVAILABLE'
            return False
        with closing(sqlite3.connect(self.path)) as db, db:
            # Enforce the portfolio limit transactionally as well as in the reviewer.
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT COUNT(*) FROM v3_paper_trades WHERE status IN ('OPEN','TRACKING')").fetchone()[0] >= 5:
                self.last_admission_reason = 'PAPER_PORTFOLIO_LIMIT'
                return False
            from ..market_groups import group_for, group_policy
            group = group_for(candidate.symbol)
            if group != 'unknown':
                active = db.execute("SELECT symbol FROM v3_paper_trades WHERE status IN ('OPEN','TRACKING')").fetchall()
                if sum(group_for(symbol)==group for (symbol,) in active) >= group_policy(candidate.symbol)['maximum_open']:
                    self.last_admission_reason = 'GROUP_PORTFOLIO_LIMIT'
                    return False
            if db.execute("SELECT 1 FROM v3_paper_trades WHERE symbol=? AND status IN ('OPEN','TRACKING')", (candidate.symbol,)).fetchone():
                self.last_admission_reason = 'SYMBOL_ALREADY_TRACKED'
                return False
            # Apply the agreed 180-minute directional cooldown to PAPER too.
            recent = db.execute("SELECT opened_at,closed_at FROM v3_paper_trades WHERE symbol=? AND side=?", (candidate.symbol, candidate.side)).fetchall()
            if any(when is not None and (now-when).total_seconds() < 10800
                   for record in recent for when in map(timestamp, record)):
                self.last_admission_reason = 'DIRECTIONAL_COOLDOWN'
                return False
            if candidate.strategy_id.startswith(('family_v2_','instrument_v1_')):
                losses = db.execute(
                    "SELECT closed_at,net_r,review_json FROM v3_paper_trades WHERE symbol=? AND side=? AND status='CLOSED' ORDER BY closed_at DESC,id DESC LIMIT 2",
                    (candidate.symbol,candidate.side)).fetchall()
                if (len(losses)==2 and all(row[1]<0 and json.loads(row[2]).get('strategy_id')==candidate.strategy_id for row in losses)
                        and timestamp(losses[0][0]) is not None
                        and (now-timestamp(losses[0][0])).total_seconds()<21600):
                    self.last_admission_reason='FAMILY_CONSECUTIVE_LOSS_PAUSE'
                    return False
            history=db.execute("SELECT id,opened_at,closed_at,entry,original_stop,status,net_r FROM v3_paper_trades WHERE symbol=? AND side=? ORDER BY id DESC LIMIT 3",
                               (candidate.symbol,candidate.side)).fetchall()
            review=dict(review)
            audit=dict(review.get('entry_audit',{}))
            audit['previous_same_side']=[dict(zip(('id','opened_at','closed_at','entry','original_stop','status','net_r'),r)) for r in history]
            review['entry_audit']=audit
            cursor = db.execute('''INSERT OR IGNORE INTO v3_paper_trades
                (symbol,side,opened_at,entry,original_stop,stop,tp1,tp2,review_json,friction,costs_verified)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)''',
                (candidate.symbol, candidate.side, now.isoformat(), entry, candidate.stop,
                 candidate.stop, candidate.target, candidate.target2, json.dumps(review, allow_nan=False),
                 candidate.estimated_slippage + candidate.extra_cost_price_units, int(candidate.costs_verified)))
            opened = cursor.rowcount == 1
            if opened:
                from ..exit_trials import admit
                from ..phase4_exit import enabled as phase4_enabled
                admit(db,cursor.lastrowid,candidate,review,now,phase4=self.team_lab and phase4_enabled())
                db.execute('INSERT INTO v3_paper_events(trade_id,at,event,detail) VALUES (?,?,?,?)',
                           (cursor.lastrowid, now.isoformat(), 'ACILIS', 'PAPER - broker emri gonderilmedi'))
                if queue_notification:
                    from .notifications import paper_notification_text
                    body = paper_notification_text(candidate, review, trade_id=cursor.lastrowid, created_at=now.isoformat())
                    db.execute('''INSERT INTO v3_paper_notifications
                        (trade_id,symbol,side,body) VALUES (?,?,?,?)''',
                        (cursor.lastrowid, candidate.symbol, candidate.side, body))
            return opened


    def deliver_notifications(self, notify, now):
        """Persist one attempt per notice; uncertain/failed sends are never called SENT."""
        summary = {"attempted": 0, "sent": 0, "failed": 0}
        with closing(sqlite3.connect(self.path)) as db:
            ids = [r[0] for r in db.execute(
                "SELECT trade_id FROM v3_paper_notifications WHERE status='PENDING' ORDER BY trade_id LIMIT 20")]
        for trade_id in ids:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute('BEGIN IMMEDIATE')
                trade = db.execute(
                    "SELECT status,opened_at FROM v3_paper_trades WHERE id=?", (trade_id,)).fetchone()
                opened_at = timestamp(trade[1]) if trade else None
                if (not trade or trade[0] != 'OPEN' or opened_at is None
                        or not 0 <= (now-opened_at).total_seconds() <= 120):
                    db.execute("UPDATE v3_paper_notifications SET status='EXPIRED',error='STALE_PAPER_NOTICE' WHERE trade_id=? AND status='PENDING'", (trade_id,))
                    continue
                claimed = db.execute(
                    "UPDATE v3_paper_notifications SET status='SENDING',attempted_at=? WHERE trade_id=? AND status='PENDING'",
                    (now.isoformat(), trade_id)).rowcount
                if not claimed:
                    continue
                symbol, side, body = db.execute(
                    "SELECT symbol,side,body FROM v3_paper_notifications WHERE trade_id=?", (trade_id,)).fetchone()
            summary["attempted"] += 1
            error = None
            try:
                sent = notify(body, symbol=symbol, decision='PAPER_'+side, confidence=0) is True
                if not sent:
                    error = 'DELIVERY_NOT_CONFIRMED'
            except Exception as exc:
                sent, error = False, type(exc).__name__
            summary["sent" if sent else "failed"] += 1
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute(
                    "UPDATE v3_paper_notifications SET status=?,sent_at=?,error=? WHERE trade_id=?",
                    ('SENT' if sent else 'FAILED', now.isoformat() if sent else None, error, trade_id))
                db.execute('INSERT INTO v3_paper_events(trade_id,at,event,detail) VALUES (?,?,?,?)',
                    (trade_id, now.isoformat(), 'PAPER_TELEGRAM_SENT' if sent else 'PAPER_TELEGRAM_FAILED',
                     'Test bildirimi; broker emri yok' if sent else error))
        return summary

    def observe(self, symbol, candles, now, *, bar_seconds=300, reconcile_quiet=False, candle_source=None):
        candles = tuple(candles)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT * FROM v3_paper_trades WHERE symbol=? AND status IN ('OPEN','TRACKING')", (symbol,)).fetchall()
            for row in rows:
                opened = timestamp(row['opened_at'])
                stop, partial = row['stop'], bool(row['partial'])
                mfe, mae = row['mfe_r'], row['mae_r']
                observed, measured = row['observed_bars'], row['excursion_bars']
                measurement_since = row['measurement_since']
                friction = row['friction']
                risk = abs(row['entry'] - row['original_stop']) + friction
                direction = 1 if row['side'] == 'BUY' else -1
                # Reject duplicate/misordered input rather than retroactively replaying it.
                bars = tuple(candles)
                if any(b.timestamp >= a.timestamp for b, a in zip(bars, bars[1:])):
                    continue
                audit=json.loads(row['review_json']).get('entry_audit',{})
                quote=audit.get('cost_evidence',{})
                half_spread=quote.get('spread',0)/2 if quote.get('applied') else 0
                expected = (timestamp(row['last_bar'])+timedelta(seconds=bar_seconds)
                            if row['last_bar'] else opened)
                for source_bar in bars:
                    bar=source_bar
                    if half_spread:
                        from dataclasses import replace
                        offset=-direction*half_spread
                        bar=replace(source_bar,open=source_bar.open+offset,high=source_bar.high+offset,
                                    low=source_bar.low+offset,close=source_bar.close+offset)
                    if (bar.timestamp < opened or bar.timestamp + timedelta(seconds=bar_seconds) > now
                            or row['last_bar'] and bar.timestamp <= timestamp(row['last_bar'])):
                        continue
                    # After a quiet period replay every available closed bar in order.
                    # If the overnight path is missing, subsequent prices cannot resolve it.
                    from ..quiet_hours import quiet_seconds
                    gap_seconds=(bar.timestamp-expected).total_seconds()
                    if reconcile_quiet and gap_seconds >= bar_seconds and any(quiet_seconds(expected+timedelta(hours=h))
                            for h in range(min(24*8, int(gap_seconds//3600)+1))):
                        at=(bar.timestamp+timedelta(seconds=bar_seconds)).isoformat()
                        db.execute("UPDATE v3_paper_trades SET status='AMBIGUOUS',closed_at=?,last_bar=? WHERE id=?",
                                   (at,bar.timestamp.isoformat(),row['id']))
                        db.execute("INSERT INTO v3_paper_events(trade_id,at,event,detail) VALUES(?,?,?,?)",
                                   (row['id'],at,'AMBIGUOUS','QUIET_PERIOD_PRICE_PATH_MISSING'))
                        db.execute("UPDATE v3_exit_trials SET status='AMBIGUOUS',closed_at=?,exit_reason=? WHERE trade_id=? AND status='OPEN'",
                                   (at,'QUIET_PERIOD_PRICE_PATH_MISSING',row['id']))
                        position_coach.update(db,row,'AMBIGUOUS',at,None,mfe,mae,measured,None,partial)
                        break
                    expected=bar.timestamp+timedelta(seconds=bar_seconds)
                    hit_stop = bar.low <= stop if direction == 1 else bar.high >= stop
                    target = row['tp2'] if partial else row['tp1']
                    hit_target = bar.high >= target if direction == 1 else bar.low <= target
                    active_status = row['status']
                    status, result = active_status, None
                    was_partial = partial
                    exit_reason = None
                    fill = None
                    if hit_stop and hit_target:
                        status = 'AMBIGUOUS'
                        exit_reason = 'SAME_BAR_TP_SL'
                    elif hit_stop:
                        exit_reason = 'SL_AFTER_TP1' if partial else 'SL'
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
                                exit_reason = 'SAME_BAR_TP1_TP2'
                            else:
                                partial, stop = True, row['entry']
                        else:
                            exit_reason = 'TP2' if partial else 'TP1'
                            fill = target
                            result = (direction * (target - row['entry']) - friction) / risk
                            result = .5 * (direction * (row['tp1'] - row['entry']) - friction) / risk + .5 * result if partial else result
                            status = 'CLOSED'
                    observed += 1
                    measurement_since = measurement_since or bar.timestamp.isoformat()
                    # Price excursions from wholly observed bars before terminal exit.
                    # Never infer whether a terminal bar's high/low occurred before the exit.
                    if status == active_status and risk > 0:
                        favorable = (bar.high-row['entry']) if direction == 1 else (row['entry']-bar.low)
                        adverse = (row['entry']-bar.low) if direction == 1 else (bar.high-row['entry'])
                        mfe = max(mfe or 0.0, favorable/risk, 0.0)
                        mae = max(mae or 0.0, adverse/risk, 0.0)
                        measured += 1
                    db.execute('UPDATE v3_paper_trades SET mfe_r=?,mae_r=?,observed_bars=?,excursion_bars=?,measurement_since=? WHERE id=?',
                               (mfe,mae,observed,measured,measurement_since,row['id']))
                    db.execute('''UPDATE v3_paper_trades SET stop=?,partial=?,status=?,net_r=?,last_bar=?,closed_at=? WHERE id=?''',
                               (stop, int(partial), status, result, bar.timestamp.isoformat(),
                                (bar.timestamp + timedelta(seconds=bar_seconds)).isoformat() if status != active_status else None, row['id']))
                    closed_bar_at = (bar.timestamp + timedelta(seconds=bar_seconds)).isoformat()
                    close_r = ((direction * (bar.close - row['entry']) - friction) / risk
                               if status == active_status and risk > 0 else None)
                    position_coach.update(db, row, status, closed_bar_at, result, mfe, mae,
                                          measured, close_r, partial)
                    if partial != was_partial or status != active_status:
                        from ..v6_audit import record_fill
                        record_fill(db,row['id'],source_bar,candle_source,bar,reason=exit_reason or 'TP1_PARTIAL',
                                    fill=fill if fill is not None else row['tp1'] if partial != was_partial else None,
                                    partial_before=was_partial,status=status)
                        detail = f'stop={stop}; R={result}; exit={exit_reason or "TP1_PARTIAL"}'
                        event = 'TP1_YARIM_KAPANIS_STOP_GIRISE' if partial != was_partial else status
                        db.execute('INSERT INTO v3_paper_events(trade_id,at,event,detail) VALUES (?,?,?,?)',
                                   (row['id'], (bar.timestamp+timedelta(seconds=bar_seconds)).isoformat(), event, detail))
                    if status != active_status:
                        break

        from ..exit_trials import observe as observe_exit_trials
        with closing(sqlite3.connect(self.path)) as db,db:
            observe_exit_trials(db,symbol,candles,now,bar_seconds,candle_source=candle_source)
        if self.team_lab:
            try:
                from .lab import AgentLab
                AgentLab(self.path).observe(symbol, candles, now, bar_seconds)
            except Exception:
                logging.getLogger(__name__).exception('V3_AGENT_LAB_OBSERVATION_FAILED')

    def record_instrument_news(self,context,now):
        from ..instrument_journal import record_news
        with closing(sqlite3.connect(self.path)) as db,db:
            record_news(db,context,now)

    def instrument_portfolio_context(self,symbol):
        with closing(sqlite3.connect(self.path)) as db:
            opened=db.execute("SELECT symbol,side FROM v3_paper_trades WHERE status IN ('OPEN','TRACKING')").fetchall()
        exposure={}
        for asset,side in opened:
            if "/" not in asset or asset.startswith(("XAU","XAG")):continue
            base,quote=asset.split("/");direction=1 if side=="BUY" else -1
            for currency,bias in ((base,direction),(quote,-direction)):
                key=currency+("+" if bias>0 else "-")
                exposure[key]=exposure.get(key,0)+1
        return dict(open_positions=len(opened),currency_direction_counts=exposure,
                    maximum_same_currency_direction=2,notional_correlation_verified=False)

    def record_quote_evidence(self,evidence,now):
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute('INSERT INTO v3_quote_evidence(symbol,at,payload) VALUES(?,?,?)',
                       (evidence['symbol'],now.isoformat(),json.dumps(evidence,allow_nan=False)))
            db.execute('DELETE FROM v3_quote_evidence WHERE at<?',((now-timedelta(days=5)).isoformat(),))

    @staticmethod
    def closed_price_report(db):
        """Reconstruct volume-weighted PAPER exit, never a broker receipt."""
        import math
        fields = "id,symbol,side,opened_at,closed_at,entry,original_stop,tp1,tp2,partial,friction,net_r"
        rows = db.execute(f"""SELECT {fields} FROM v3_paper_trades
            WHERE status='CLOSED' AND net_r IS NOT NULL AND closed_at IS NOT NULL
            ORDER BY closed_at DESC,id DESC LIMIT 30""")
        for raw in rows:
            r = dict(zip(fields.split(','),raw))
            if r['side'] not in ('BUY','SELL') or not all(
                    isinstance(r[k],(float,int)) and math.isfinite(r[k])
                    for k in ('entry','original_stop','friction','net_r','tp1')):
                continue
            direction = 1 if r['side']=='BUY' else -1
            risk = abs(r['entry']-r['original_stop']) + r['friction']
            if risk <= 0:
                continue
            net = risk*r['net_r']
            avg = r['entry'] + direction*(net+r['friction'])
            last = 2*avg-r['tp1'] if r['partial'] else avg
            yield dict(r,model_net_points=net,model_average_exit=avg,model_last_exit=last)

    def log_diagnostics(self):
        """Emit bounded decision evidence, never credentials or fabricated old candles."""
        log=logging.getLogger(__name__)
        from ..paper_statistics import statistics
        from ..exit_trials import report as exit_report
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory=sqlite3.Row
            self._emit_price_report(db)
            stats=statistics(db)
            trials=exit_report(db)
            quotes=db.execute('SELECT payload FROM v3_quote_evidence ORDER BY id DESC LIMIT 500').fetchall()
            latest={}
            for row in quotes:
                q=json.loads(row[0]);latest.setdefault(q['symbol'],q)
            log.info('V3_QUOTE_COVERAGE | %s',json.dumps(dict(
                sampled=len(latest),available=sum(bool(q.get('available')) for q in latest.values()),
                realtime=sum(q.get('delay_status')=='REALTIME' for q in latest.values()),
                delay_unknown=sum(q.get('delay_status')=='UNKNOWN' for q in latest.values()),
                unavailable={symbol:q.get('reason') for symbol,q in latest.items() if not q.get('available')},
                costs_verified=False),allow_nan=False))
            from ..execution_costs import import_receipt_file,receipt_summary
            import_receipt_file(db,Path(self.path).parent/'mt5_demo_execution_receipts.json')
            log.info('V3_EXECUTION_RECEIPTS | %s',json.dumps(receipt_summary(db),allow_nan=False))
            for symbol,q in latest.items():
                if q.get('reason')=='QUOTE_PRICE_FAMILY_MISMATCH':
                    log.info('V3_QUOTE_MISMATCH | symbol=%s | %s',symbol,json.dumps(q,allow_nan=False))
            from ..family_diagnostics import summary as family_summary
            log.info('V3_FAMILY_FUNNEL | %s',json.dumps(family_summary(db,datetime.now(UTC)),allow_nan=False))
            log.info('V3_MATCHED_EXIT_TRIALS | %s',json.dumps(trials,allow_nan=False))
            from .. import phase4_exit
            if self.team_lab and phase4_exit.enabled():
                evidence=phase4_exit.report(db)
                log.info('PAPER_PHASE4_MATCHED | %s',json.dumps(evidence,allow_nan=False))
            from ..v4_validation import report as v4_report
            try:
                evidence=v4_report(db,self.path,datetime.now(UTC))
                log.info('V4_PAPER_VALIDATION | %s',json.dumps(evidence,allow_nan=False))
            except sqlite3.OperationalError as exc:
                log.warning('V4_REPORT_UNAVAILABLE | reason=%s',type(exc).__name__)
            log.info('V3_OUTCOME_COUNTS | %s',json.dumps(stats,allow_nan=False))
            rows=db.execute("SELECT * FROM v3_paper_trades WHERE status='CLOSED' AND net_r<0 ORDER BY id DESC LIMIT 6").fetchall()
            signature=tuple((r['id'],r['net_r']) for r in rows)
            if signature!=self._last_diagnostic_signature:
                for row in rows:
                    audit=json.loads(row['review_json']).get('entry_audit',{})
                    event=db.execute("SELECT detail FROM v3_paper_events WHERE trade_id=? AND event='CLOSED' ORDER BY id DESC LIMIT 1",(row['id'],)).fetchone()
                    evidence=dict(id=row['id'],symbol=row['symbol'],side=row['side'],opened_at=row['opened_at'],
                        closed_at=row['closed_at'],entry=row['entry'],initial_stop=row['original_stop'],
                        tp1=row['tp1'],tp2=row['tp2'],net_r=row['net_r'],mfe_r=row['mfe_r'],mae_r=row['mae_r'],
                        measured_bars=row['excursion_bars'],entry_atr=audit.get('atr'),
                        strategy=audit.get('strategy_id','legacy_v3'),setup=audit.get('setup'),
                        features=audit.get('strategy_evidence',{}),costs=audit.get('cost_evidence',{}),
                        exit=event[0] if event else None,
                        observation='INSUFFICIENT_EXCURSION_EVIDENCE' if not row['excursion_bars'] else 'GAVE_BACK_AT_LEAST_1R' if (row['mfe_r'] or 0)>=1 else 'PRE_EXIT_MFE_BELOW_1R',
                        causality_proven=False)
                    log.info('V3_TRADE_AUDIT | %s',json.dumps(evidence,allow_nan=False))
                self._last_diagnostic_signature=signature

    def record_review(self, review, now):
        with closing(sqlite3.connect(self.path)) as db, db:
            evidence=review.get('strategy_evidence') or {}
            lesson=evidence.get('paper_learning_v1')
            if lesson and evidence.get('reference_candle_at'):
                db.execute('INSERT OR IGNORE INTO v3_learning_decisions VALUES(?,?,?,?,?,?,?)',
                    (review['symbol'],review['side'],review['strategy_id'],evidence['reference_candle_at'],
                     lesson.get('fill_model','UNKNOWN'),json.dumps(lesson),review['decision']))
            from ..family_diagnostics import record
            record(db,review,now)
            from ..agent_research import record as record_research
            record_research(db,review,now)
            from ..instrument_journal import record_review
            record_review(db,review,now)
            db.execute('INSERT INTO v3_paper_reviews(at,symbol,decision,blockers) VALUES (?,?,?,?)',
                       (now.isoformat(), review['symbol'], review['decision'], ', '.join(review['blockers'])))
            db.execute('DELETE FROM v3_paper_reviews WHERE id NOT IN (SELECT id FROM v3_paper_reviews ORDER BY id DESC LIMIT 500)')
            if self.team_lab and review.get('collaboration'):
                db.execute('INSERT INTO v3_agent_team_sessions(at,symbol,review_json) VALUES (?,?,?)',
                           (now.isoformat(), review['symbol'], stored_json_dumps(review, allow_nan=False)))
                db.execute('DELETE FROM v3_agent_team_sessions WHERE id NOT IN (SELECT id FROM v3_agent_team_sessions ORDER BY id DESC LIMIT 1000)')

    def record_group_scan(self, profiles, pending, unavailable, now, *, provider=None):
        from ..market_groups import coverage_payload
        report = coverage_payload(profiles, pending, unavailable, now)
        from ..scan_health import enrich
        report=enrich(report,provider,now)
        with closing(sqlite3.connect(self.path)) as db, db:
            from ..agent_research import record as record_research
            from ..instrument_profiles import get_profile
            for symbol,row in report['assets'].items():
                if row['stage']=='data_or_analysis':
                    p=get_profile(symbol)
                    record_research(db,dict(symbol=symbol,strategy_id=p.profile_id,decision='WAIT',
                        blockers=['BROKER_CLOSED'] if row.get('data_state')=='BROKER_CLOSED' else row['blockers'],
                        findings=[],strategy_evidence=dict(health=row['health'],broker_state=row.get('broker_state',{}))),now)
            db.execute('INSERT INTO v3_market_group_scans(at,payload) VALUES (?,?)',
                       (now.isoformat(),stored_json_dumps(report,allow_nan=False)))
            db.execute('DELETE FROM v3_market_group_scans WHERE at<?',
                       ((now-timedelta(days=5)).isoformat(),))
        for group, summary in report['groups'].items():
            logging.getLogger(__name__).info('V3_MARKET_GROUP_SCAN | group=%s | %s',group,json.dumps(summary))
        return report

    def group_metrics(self):
        from ..market_groups import GROUPS, group_for
        groups = {g:dict(closed=0,wins=0,losses=0,open=0,ambiguous=0,total_r=0.0) for g in GROUPS}
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute('SELECT symbol,status,net_r FROM v3_paper_trades').fetchall()
        for symbol,status,result in rows:
            item = groups.setdefault(group_for(symbol),dict(closed=0,wins=0,losses=0,open=0,ambiguous=0,total_r=0.0))
            if status=='CLOSED':
                item['closed']+=1
                item['wins']+=int(result>0)
                item['losses']+=int(result<0)
                item['total_r']+=result
            elif status in {'OPEN','TRACKING'}:
                item['open']+=1
            elif status=='AMBIGUOUS':
                item['ambiguous']+=1
        return groups

    def feedback(self, symbol, side, regime, *, strategy_id=None, fill_model=None):
        metrics = self.metrics()
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT net_r,review_json FROM v3_paper_trades WHERE symbol=? AND side=? AND status='CLOSED' ORDER BY closed_at,id", (symbol, side)).fetchall()
        values = []
        for result, review_json in rows:
            review = json.loads(review_json)
            matched = next((f['metrics'].get('regime') for f in review.get('findings', ()) if f['agent']=='strategy'), None)
            if (matched == regime and (strategy_id is None or review.get('strategy_id','legacy_v3') == strategy_id)
                    and (fill_model is None or review.get('entry_audit',{}).get('cost_evidence',{}).get('fill_model','REFERENCE_ASSUMED')==fill_model)):
                values.append(result)
        from ..market_groups import group_for
        metrics['market_group'] = self.group_metrics().get(group_for(symbol), {})
        from ..exit_trials import report as exit_report
        with closing(sqlite3.connect(self.path)) as db:
            metrics['exit_trials']=exit_report(db)
        metrics['cohort'] = dict(symbol=symbol, side=side, regime=regime, strategy_id=strategy_id, fill_model=fill_model, sample=len(values),
                                mean_r=sum(values)/len(values) if values else None,
                                total_r=sum(values), sufficient=len(values)>=30)
        return metrics

    def consider_team_experiments(self, candidate, review, now):
        if self.team_lab:
            try:
                from .lab import AgentLab
                AgentLab(self.path).consider(candidate, review, now)
            except Exception:
                logging.getLogger(__name__).exception('V3_AGENT_LAB_CONSIDER_FAILED')

    def export_notebook(self, *, now=None):
        """Regenerate an atomic, human-readable view; SQLite is the source of truth."""
        from ..evidence_reports import blocker_summary
        now = now or datetime.now(UTC)
        configured = os.getenv('V3_POSITION_NOTEBOOK_PATH', '').strip()
        output = Path(configured) if configured else Path(self.path).parent / 'v3_pozisyon_defteri.txt'
        if not output.is_absolute():
            output = Path(self.path).parent / output
        if output.resolve() == Path(self.path).resolve():
            raise ValueError('Notebook path must differ from database path')
        output.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            db.execute('BEGIN')
            opened = db.execute("SELECT * FROM v3_paper_trades WHERE status IN ('OPEN','TRACKING') ORDER BY id").fetchall()
            closed = db.execute("SELECT * FROM v3_paper_trades WHERE status NOT IN ('OPEN','TRACKING') ORDER BY id DESC LIMIT 100").fetchall()
            events = db.execute('SELECT * FROM v3_paper_events ORDER BY id DESC LIMIT 200').fetchall()
            reviews = db.execute('SELECT * FROM v3_paper_reviews ORDER BY id DESC LIMIT 50').fetchall()
            sessions = db.execute('SELECT at,symbol,review_json FROM v3_agent_team_sessions ORDER BY id DESC LIMIT 20').fetchall() if self.team_lab else []
            from ..paper_statistics import report
            success_lines=report(db)
            from ..exit_trials import report_lines
            from ..paper_costs import costs_report
            from ..paper_learning import position_notes
            validation_lines=report_lines(db)+costs_report(db)+position_notes(db)+position_coach.notebook(db)
            from ..instrument_journal import notes_report
            research_lines=notes_report(db)
            from ..agent_research import report as research_report
            research_lines+=research_report(db)
        def clean(value):
            return str(value).replace('\r', ' ').replace('\n', ' ')
        def position(row):
            review = json.loads(row['review_json'])
            sizing = next((f['metrics'] for f in review['findings'] if f['agent']=='risk_manager'), {})
            return (f"#{row['id']} | {clean(row['symbol'])} {row['side']} | PAPER | {row['status']}\n"
                    f"Acilis (UTC): {row['opened_at']} | Kapanis (UTC): {row['closed_at'] or '-'}\n"
                    f"Giris: {row['entry']} | Ilk SL: {row['original_stop']} | Guncel SL: {row['stop']}\n"
                    f"TP1: {row['tp1']} | TP2: {row['tp2'] if row['tp2'] is not None else '-'} | Yari kapandi: {bool(row['partial'])}\n"
                    f"Paper miktar: {sizing.get('paper_quantity', 'Dogrulanmadi')} {clean(sizing.get('quantity_unit', ''))}\n"
                    f"Tahmini sonuc R: {row['net_r'] if row['net_r'] is not None else 'Belirsiz'}\n"
                    f"Giris kaniti: {json.dumps(review.get('entry_audit', {}), ensure_ascii=True)}\n"
                    f"Olculen MFE/MAE (R): {row['mfe_r']}/{row['mae_r']} | gozlenen/olculen mum: {row['observed_bars']}/{row['excursion_bars']} | baslangic UTC: {row['measurement_since']}\n"
                    "Cikis mumu haric; eski veriye geriye donuk olcum yapilmaz.\n")
        team_lines = []
        if self.team_lab:
            from .lab import AgentLab
            team_lines = ['\nAJAN DENEY RAPORU - OTOMATIK TERFI YOK',
                          json.dumps(AgentLab(self.path).report(), ensure_ascii=True, allow_nan=False)]
        lines = ['FOREX V3 - POZISYON TAKIP DEFTERI',
                 'YALNIZ PAPER SIMULASYON. Gercek broker pozisyonu veya emir kaydi degildir.',
                 f'Guncelleme (UTC): {now.isoformat()}',
                 'Bu gorunum otomatik yenilenir. Kalici kayit SQLite veritabanindadir.',
                 '\nTUM GECMIS BASARI RAPORU', *success_lines,
                 '\nMALIYET VE ESLESMIS CIKIS DENEYLERI', *validation_lines,
                 '\nACIK PAPER POZISYONLAR', *([position(r) for r in opened] or ['Acik paper pozisyon yok.']),
                 '\nSON KAPANAN / BELIRSIZ POZISYONLAR', *([position(r) for r in closed] or ['Henuz kayit yok.']),
                 '\nSON TAKIP OLAYLARI',
                 *[f"{r['at']} | #{r['trade_id']} | {r['event']} | {clean(r['detail'])}" for r in reversed(events)],
                 '\nSON AJAN KARARLARI (BEKLEYEN ADAYLAR DAHIL)',
                 *[f"{r['at']} | {clean(r['symbol'])} | {r['decision']} | {blocker_summary(r['blockers'])}" for r in reversed(reviews)],
                 '\nNot: Islem yoksa veri/kalender/risk engelleri kontrol edilmelidir. Sentetik testler bu deftere yazilmaz.']
        lines.append('\nAJAN KARAR VE GELISTIRME DEFTERI')
        lines.append('Kurallara dayali mesajlar; bagimsiz LLM sohbeti veya otomatik kod degisikligi yok.')
        for session in reversed(sessions):
            review = stored_json_loads(session['review_json'])
            lines.append(f"{session['at']} | {clean(session['symbol'])} | {clean(review.get('decision'))}")
            for round_ in review.get('collaboration', {}).get('rounds', ()):
                for message in round_.get('messages', ()):
                    lines.append(clean(json.dumps(message, ensure_ascii=True, allow_nan=False)))
        lines.extend(research_lines)
        lines.extend(team_lines)
        lines.extend(['\nPIYASA GRUPLARI - AYRI PAPER SONUCLARI', json.dumps(self.group_metrics(),allow_nan=False)])
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8-sig', dir=output.parent,
                                             prefix=output.name+'.', suffix='.tmp', delete=False) as handle:
                temporary = Path(handle.name)
                handle.write('\n'.join(lines)+'\n')
            os.replace(temporary, output)
        finally:
            if temporary is not None and temporary.exists():
                temporary.unlink()
        return output

    def metrics(self):
        with closing(sqlite3.connect(self.path)) as db:
            statuses = dict(db.execute('SELECT status,COUNT(*) FROM v3_paper_trades GROUP BY status'))
            results = [r[0] for r in db.execute("SELECT net_r FROM v3_paper_trades WHERE status='CLOSED' ORDER BY closed_at,id")]
            costs_verified = bool(results) and db.execute("SELECT COUNT(*) FROM v3_paper_trades WHERE status='CLOSED' AND costs_verified=0").fetchone()[0] == 0
        from ..paper_statistics import summarize
        stats = summarize(results)
        rate = stats['win_rate_pct']
        return dict(mode='PAPER_SIMULATION', sample=stats['closed'], open=statuses.get('OPEN',0)+statuses.get('TRACKING',0),
                    ambiguous=statuses.get('AMBIGUOUS',0),expired=statuses.get('EXPIRED',0),
                    win_rate=rate/100 if rate is not None else None,breakeven=stats['breakeven'],
                    profit_factor=stats['profit_factor'], invalid_results=stats['invalid_results'],
                    mean_r=stats['mean_r'],total_r=stats['total_r'],max_drawdown_r=stats['max_drawdown_r'],
                    costs_included=costs_verified,profitability_verified=False)
