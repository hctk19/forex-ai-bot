"""Paired forward observations and isolated paper trades for the Phase 3 hypothesis."""
from collections import Counter
from contextlib import closing
from datetime import UTC, timedelta
import json
import logging
from pathlib import Path
import sqlite3

from . import v5_fund, phase3_path, v51, v51_reference, v5_forward as forward
from .agents.runtime import PaperJournal, timestamp
from .candle_health import series_health
from .entry_policies import STRUCTURE_POLICY
from .instrument_strategies import propose
from .models import Timeframe
from .phase3_entry import VERSION, execute, observed_quote, plan

LOG = logging.getLogger(__name__)
M5 = timedelta(minutes=5)


class Phase3Lab:
    def __init__(self, parent_path):
        self.path = Path(parent_path).with_name(VERSION + ".sqlite3")
        self.journal = PaperJournal(self.path, team_lab=False)
        self.scan = Counter()
        self.fund_feeds = {}
        self.quant_feeds = {}
        self.quant_snapshots = {}
        self.quant_provider = None
        self.conversion_snapshots = {}
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS phase3_pairs (
                candidate_id TEXT PRIMARY KEY, symbol TEXT NOT NULL, family TEXT,
                candle_at TEXT NOT NULL, seen_at TEXT NOT NULL, baseline_open INTEGER,
                shadow_state TEXT NOT NULL, trade_id INTEGER, evidence TEXT NOT NULL)""")
            db.execute("CREATE INDEX IF NOT EXISTS phase3_pairs_seen ON phase3_pairs(seen_at)")
            phase3_path.run(db, phase3_path.initialize)
            phase3_path.run(db, v51.initialize)
            phase3_path.run(db, forward.initialize)
            self.watermark = phase3_path.run(db, v5_fund.initialize)

    def evaluate(self, snapshot, baseline, provider, now):
        series = getattr(snapshot, "series", {}).get(Timeframe.M5)
        bars = tuple(getattr(series, "candles", ()))
        if not bars or bars[-1].timestamp.utcoffset() is None:
            self.scan["unkeyed_data"] += 1
            return
        symbol = snapshot.symbol
        candle_at = bars[-1].timestamp.astimezone(UTC).isoformat()
        candidate_id = f"{VERSION}:{symbol}:{candle_at}"
        # Consume only new full, valid bars and never resolve a trade over a missing path.
        health = series_health(series, symbol, Timeframe.M5, now, collect_closed_stamps=True)
        if health.get("continuity_closed_stamps"):
            self.fund_feeds[symbol] = (series.provider, bars[-96:])
            self._observe(symbol, series.provider, bars, now)
        if health.get("valid"):
            self.quant_snapshots[symbol] = snapshot
            self.quant_provider = provider
            self.quant_feeds[symbol] = (series.provider, bars[-96:], {}, baseline.get("news_topics", []))
        old_evidence = baseline.get("strategy_evidence") or {}
        base = dict(side=baseline.get("side"), decision=baseline.get("decision"),
                    opened=baseline.get("paper_opened"), blockers=baseline.get("blockers", []),
                    strategy=baseline.get("strategy_id"), checks=old_evidence.get("checks", {}))
        if "FAMILY_EVALUATION_FAILED" in base["blockers"]:
            base["opened"] = None
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if symbol in {"USD/JPY","USD/CHF","USD/CAD","USD/NOK","USD/SEK",
                          "AUD/USD","GBP/USD","EUR/USD","NZD/USD"} and health.get("valid") and v51.enabled():
                phase3_path.run(db, v51_reference.capture, provider, snapshot, now)
            # Refresh conversion evidence for this symbol from already captured
            # batch/stream quotes, without any additional provider request.
            if v51.enabled():
                currency = (symbol.split("/")[-1] if "/" in symbol and symbol not in v51_reference.UNITS
                            else v51_reference.INDEX_CCY.get(symbol) or v51_reference.UNITS.get(symbol,(None,None))[1])
                if currency and currency != "USD":
                    for cross in (currency+"/USD","USD/"+currency):
                        conversion = self.conversion_snapshots.get(cross)
                        if conversion is not None and cross != symbol:
                            phase3_path.run(db,v51_reference.capture,provider,conversion,now)
            prior = db.execute("""SELECT baseline_open,shadow_state FROM phase3_pairs
                                  WHERE candidate_id=?""", (candidate_id,)).fetchone()
            prior_open = prior[0] if prior else None
            combined = 1 if prior_open == 1 or base["opened"] is True else (
                0 if prior_open == 0 or base["opened"] is False else None)
            if prior and prior[1] not in {"WAIT_QUOTE", "VETO_RETRY_DATA"}:
                if combined != prior_open:
                    db.execute("UPDATE phase3_pairs SET baseline_open=? WHERE candidate_id=?",
                               (combined, candidate_id))
                    LOG.info("PAPER_PHASE3_BASELINE_UPDATE | %s",
                             json.dumps(dict(candidate_id=candidate_id, baseline=base)))
                phase3_path.run(db, forward.evaluate, candidate_id, snapshot, provider, now,
                                combined, dict(reason=prior[1]), {})
                phase3_path.run(db, forward.sync, candidate_id, combined, prior[1])
                return
            proposal = plan(snapshot, now)
            shadow = proposal
            trade = None
            quote = {}
            if proposal["state"] == "TRIGGERED":
                quote = observed_quote(provider, snapshot, now)
                shadow, trade = execute(proposal, symbol, quote)
            elif proposal["reason"].startswith(("STRATEGY_STALE_", "STRATEGY_RECENT_DATA_GAP_",
                                                "STRATEGY_HISTORY_INSUFFICIENT_")):
                shadow = dict(proposal, state="VETO_RETRY_DATA")

            # #79 is recorded at the planner boundary; the main baseline is the actual decision.
            v4 = propose(snapshot, now=now, entry_policy=STRUCTURE_POLICY)
            v4_ev = v4["evidence"]
            comparison = dict(candidate_id=candidate_id, version=VERSION, symbol=symbol,
                              family=v4["group"], at=now.isoformat(), candle_at=candle_at,
                              baseline=base, shadow=shadow, v4_planner=dict(accepted=v4["accepted"],
                                side=v4["side"], reason=v4["reason"], checks=v4_ev.get("checks", {})))
            detail = json.dumps(comparison, allow_nan=False)
            trade_id = None
            if trade is not None:
                costs = dict(quote, applied=True, fill_model="OBSERVED_SPREAD")
                audit = dict(cost_evidence=costs, source=series.provider, candidate_id=candidate_id)
                review = json.dumps(dict(strategy_id=VERSION, entry_audit=audit), allow_nan=False)
                trade_id = db.execute("""INSERT INTO v3_paper_trades
                    (symbol,side,opened_at,entry,original_stop,stop,tp1,review_json,friction,costs_verified,status)
                    VALUES(?,?,?,?,?,?,?,?,?,0,'TRACKING')""",
                    (symbol, trade.side, now.isoformat(), trade.entry, trade.stop, trade.stop,
                     trade.target, review, trade.estimated_slippage)).lastrowid
                db.execute("INSERT INTO v3_paper_events(trade_id,at,event,detail) VALUES(?,?,?,?)",
                           (trade_id, now.isoformat(), "SHADOW_OPEN", candidate_id))
                phase3_path.run(db, phase3_path.admit, trade_id)
                phase3_path.run(db, v51.admit, trade_id, trade,
                                shadow.get("evidence", {}).get("spread_stop_v1", {}), quote.get("quote_at"))
            db.execute("""INSERT INTO phase3_pairs VALUES(?,?,?,?,?,?,?,?,?)
                        ON CONFLICT(candidate_id) DO UPDATE SET
                        seen_at=excluded.seen_at,baseline_open=excluded.baseline_open,
                        shadow_state=excluded.shadow_state,trade_id=excluded.trade_id,evidence=excluded.evidence""",
                       (candidate_id, symbol, v4["group"], candle_at, now.isoformat(), combined,
                        shadow["state"], trade_id, detail))
            phase3_path.run(db, forward.evaluate, candidate_id, snapshot, provider, now,
                            combined, shadow, quote)
            phase3_path.run(db, forward.sync, candidate_id, combined, shadow["state"])
        self.scan[shadow["state"]] += 1
        LOG.info("PAPER_PHASE3_PAIR | %s", detail)

    def _observe(self, symbol, provider, bars, now):
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            phase3_path.run(db, phase3_path.observe, symbol, provider, bars, now)
            phase3_path.run(db, forward.observe, symbol, provider, bars, now)
            rows = db.execute("""SELECT id,opened_at,last_bar,review_json FROM v3_paper_trades
                                WHERE symbol=? AND status IN ('OPEN','TRACKING')""", (symbol,)).fetchall()
            if not rows:
                return
            stamps = {b.timestamp for b in bars if b.timestamp + M5 <= now}
            if not stamps:
                return
            newest = max(stamps)
            for trade_id, opened, last_bar, raw_review in rows:
                opened_at = timestamp(opened)
                expected = timestamp(last_bar) + M5 if last_bar else opened_at.replace(
                    minute=opened_at.minute // 5 * 5, second=0, microsecond=0)
                if not last_bar and expected < opened_at:
                    expected += M5
                if expected > newest:
                    continue
                same_source = json.loads(raw_review)["entry_audit"]["source"] == provider
                span = int((newest - expected) / M5) + 1
                complete = span <= len(stamps) and all(expected + i * M5 in stamps for i in range(span))
                if same_source and complete:
                    continue
                reason = "SHADOW_PRICE_PATH_GAP" if same_source else "SHADOW_PRICE_SOURCE_CHANGED"
                db.execute("UPDATE v3_paper_trades SET status='AMBIGUOUS',closed_at=? WHERE id=?",
                           (now.isoformat(), trade_id))
                db.execute("INSERT INTO v3_paper_events(trade_id,at,event,detail) VALUES(?,?,?,?)",
                           (trade_id, now.isoformat(), "AMBIGUOUS", reason))
        self.journal.observe(symbol, bars, now, bar_seconds=300, reconcile_quiet=True, candle_source=provider)

    def report(self, now):
        # Do network work outside all SQLite transactions. Use only the
        # existing sampler, including its allowance cooldown and single batch.
        decision_at = now
        try:
            from .v68_quotes import sample
            if self.quant_feeds:
                decision_at, diagnostics = sample(self.quant_provider, self.quant_snapshots,
                                                  self.quant_feeds, observed_quote)
                LOG.info("V68_QUOTES | %s", diagnostics)
        except Exception:
            LOG.exception("V68_SAMPLE_FAILED")
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("DELETE FROM phase3_pairs WHERE trade_id IS NULL AND seen_at<?",
                       ((now - timedelta(days=7)).isoformat(),))
            rows = db.execute("""SELECT p.family, COUNT(t.id),
                SUM(p.baseline_open=0), SUM(p.baseline_open IS NULL),
                SUM(p.baseline_open=0 AND t.status='CLOSED'),
                AVG(CASE WHEN p.baseline_open=0 AND t.status='CLOSED' THEN t.net_r END),
                SUM(p.baseline_open=0 AND t.status='AMBIGUOUS')
                FROM phase3_pairs p JOIN v3_paper_trades t ON p.trade_id=t.id GROUP BY p.family""")
            families = {}
            for family, trades, extra, unknown, closed, mean, ambiguous in rows:
                families[family] = dict(shadow_opened=trades, extra=extra or 0, baseline_unknown=unknown or 0,
                                        extra_closed=closed or 0, extra_mean_r=mean,
                                        extra_ambiguous=ambiguous or 0)
            phase3_path.run(db, phase3_path.report)
            v51.snapshot(db, now, emit=True)
            from .v6_audit import audit_shadow
            LOG.info("V6_SHADOW_AUDIT | %s",json.dumps(audit_shadow(db),allow_nan=False))
            LOG.info("V6_CONTRACT_COVERAGE | %s",json.dumps(v51_reference.coverage(),allow_nan=False))
            phase3_path.run(db, forward.report)
            phase3_path.run(db, v5_fund.finish, self.fund_feeds, now, self.watermark)
            try:
                from . import v6_forward
                db.execute("SAVEPOINT quant66")
                try:
                    for symbol,(_,_,quote,_) in self.quant_feeds.items():
                        v51_reference.remember(db,symbol,quote)
                    LOG.info("V66_SHADOW | %s",v6_forward.run(db,self.quant_feeds,decision_at))
                except Exception:
                    db.execute("ROLLBACK TO quant66")
                    raise
                finally:
                    db.execute("RELEASE quant66")
            except Exception:
                LOG.exception("V66_SHADOW_FAILED")
            pairs = db.execute("SELECT COUNT(*) FROM phase3_pairs").fetchone()[0]
        return dict(version=VERSION, scan=dict(self.scan), retained_pairs=pairs,
                    families=families, promotion=False)
