"""Isolated, observed-spread forward entry experiments. No notifications or orders."""
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
import logging
from pathlib import Path
import sqlite3
from .agents.runtime import PaperJournal, relevant_calendar_events
from .entry_policies import VERSION, POLICIES, LABELS
from .models import Timeframe
from . import retest_study
from .scarcity import RETEST, earlier_chase_skips, enabled as scarcity_enabled

LOG=logging.getLogger(__name__)

def ledger_path(parent_path):
    return Path(parent_path).parent/(VERSION+"_observations.db")

def lane_path(parent_path,policy):
    if policy not in POLICIES:raise ValueError("UNKNOWN_ENTRY_POLICY")
    return Path(parent_path).parent/(VERSION+"_"+policy+".db")

class ExperimentJournal(PaperJournal):
    def __init__(self,parent_path,policy):
        self.entry_experiment_policy=policy
        self.last_trade_id=None
        super().__init__(lane_path(parent_path,policy),team_lab=False)

    def record_review(self, review, now):
        # Shared agent research belongs to the main journal. A lane only needs
        # its decision ledger and durable admitted-trade evidence for comparison.
        with closing(sqlite3.connect(self.path, timeout=15)) as db, db:
            db.execute('INSERT INTO v3_paper_reviews(at,symbol,decision,blockers) VALUES (?,?,?,?)',
                       (now.isoformat(), review['symbol'], review['decision'], ', '.join(review['blockers'])))
            db.execute('DELETE FROM v3_paper_reviews WHERE id NOT IN '
                       '(SELECT id FROM v3_paper_reviews ORDER BY id DESC LIMIT 500)')

    def open(self,candidate,review,now,*,queue_notification=False):
        self.last_trade_id=None
        experiment=candidate.strategy_evidence.get("entry_experiment",{})
        from .entry_policies import experiment_evidence
        if experiment!=experiment_evidence(self.entry_experiment_policy) or not candidate.reference_only:
            self.last_admission_reason="ENTRY_EXPERIMENT_IDENTITY_REQUIRED"
            return False
        result=super().open(candidate,review,now,queue_notification=False)
        if result:
            with closing(sqlite3.connect(self.path)) as db:
                self.last_trade_id=db.execute(
                    "SELECT id FROM v3_paper_trades WHERE symbol=? AND opened_at=? ORDER BY id DESC LIMIT 1",
                    (candidate.symbol,now.isoformat())).fetchone()[0]
        return result

    def deliver_notifications(self,*args,**kwargs):
        return dict(attempted=0,sent=0,failed=0)

class EntryLab:
    def __init__(self,parent_path):
        self.parent_path=Path(parent_path)
        self.path=ledger_path(parent_path)
        self.journals={p:ExperimentJournal(parent_path,p) for p in POLICIES
                       if p != RETEST or scarcity_enabled()}
        self.evaluated_symbols=set()
        self.new_observations=Counter()
        with closing(sqlite3.connect(self.path)) as db,db:
            db.execute("""CREATE TABLE IF NOT EXISTS entry_observations (
                policy TEXT NOT NULL,symbol TEXT NOT NULL,candle_at TEXT NOT NULL,
                at TEXT NOT NULL,side TEXT,decision TEXT,opened INTEGER NOT NULL,
                trade_id INTEGER,blockers TEXT,
                PRIMARY KEY(policy,symbol,candle_at))""")
            db.execute("""CREATE TABLE IF NOT EXISTS retest_pairs (
                trade_id INTEGER PRIMARY KEY, symbol TEXT NOT NULL, provider TEXT NOT NULL,
                inputs TEXT NOT NULL, result TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS entry_observation_time ON entry_observations(at)")

    def evaluate(self,snapshot,*,now,provider=None,calendar_batch=None,
                 news_sources_verified=False,news_context=None):
        from .instrument_strategies import propose
        from .agents.family_gate import finalize_snapshot
        from .paper_costs import capture_quote
        if snapshot is None or Timeframe.M5 not in snapshot.series:return
        bars=tuple(snapshot.get(Timeframe.M5).candles)
        if not bars:return
        symbol=snapshot.symbol
        candle_at=bars[-1].timestamp.isoformat()
        self.evaluated_symbols.add(symbol)
        # Tracking precedes every entry decision, including inactive/stale WAITs.
        for journal in self.journals.values():
            journal.observe(symbol,bars,now,bar_seconds=300)
        with closing(sqlite3.connect(self.path)) as db:
            existing={p for (p,) in db.execute(
                "SELECT policy FROM entry_observations WHERE symbol=? AND candle_at=?",
                (symbol,candle_at))}
            prior_skips = (earlier_chase_skips(db, symbol, bars[-1].timestamp)
                           if RETEST in self.journals and RETEST not in existing else frozenset())
        pending=[p for p in self.journals if p not in existing]
        series_provider = snapshot.get(Timeframe.M5).provider
        if symbol in retest_study.SYMBOLS:
            with closing(sqlite3.connect(self.path)) as db, db:
                pairs = db.execute("SELECT trade_id,provider,inputs FROM retest_pairs WHERE symbol=? AND result IS NULL", (symbol,)).fetchall()
                for tid, source, raw in pairs:
                    inputs = json.loads(raw)
                    outcome = retest_study.compare(inputs, bars, now)
                    if outcome is None:
                        continue
                    if source != series_provider:
                        outcome = {"status": "SOURCE_CHANGED"}
                    db.execute("UPDATE retest_pairs SET result=? WHERE trade_id=? AND result IS NULL",
                               (json.dumps(outcome, allow_nan=False), tid))
                    LOG.info("V3_RETEST_PAIR | symbol=%s | baseline_id=%s | %s", symbol, tid, outcome)
        if not pending:return
        from .v4_validation import initialize as initialize_v4, record_additional
        proposals={p:propose(snapshot,now=now,entry_policy=p,
                             **({"prior_chase_skips": prior_skips} if p == RETEST else {}))
                   for p in pending}
        # One immutable cached quote for all lanes; never spend extra REST budget.
        observed=(capture_quote(provider,snapshot,now,allow_http=False)
                  if provider is not None and any(p["accepted"] for name,p in proposals.items() if name != RETEST) else None)
        retest_quote = observed
        if provider is not None and RETEST in proposals and proposals[RETEST]["accepted"]:
            from .phase3_entry import observed_quote
            retest_quote = observed_quote(provider, snapshot, now)
        with closing(sqlite3.connect(self.path)) as db,db:
            initialize_v4(db,now)
        for policy in pending:
            journal=self.journals[policy]
            journal.last_trade_id=None
            try:
                result=finalize_snapshot(snapshot,now=now,journal=journal,
                    calendar_batch=calendar_batch,
                    related_events=relevant_calendar_events(symbol,calendar_batch or ()),
                    news_sources_verified=news_sources_verified,
                    instrument_mode=True,news_context=news_context,
                    entry_policy=policy,quote_evidence=retest_quote if policy == RETEST else observed,
                    **({"prior_chase_skips": prior_skips} if policy == RETEST else {}))
            except Exception:
                LOG.exception("V3_ENTRYLAB_EVALUATION_FAILED | policy=%s | symbol=%s",policy,symbol)
                result=dict(side="WAIT",decision="ERROR",paper_opened=False,
                            blockers=["ENTRYLAB_EVALUATION_FAILED"])
            if policy == RETEST and set(result.get("blockers", [])) & {
                "ENTRYLAB_REALTIME_QUOTE_REQUIRED", "ENTRYLAB_QUOTE_STALE_OR_UNVERIFIED",
                "ENTRYLAB_POST_RETEST_QUOTE_REQUIRED",
            }:
                continue  # Allow a quote retry while this same retest candle remains current.
            with closing(sqlite3.connect(self.path)) as db,db:
                db.execute("INSERT OR IGNORE INTO entry_observations VALUES(?,?,?,?,?,?,?,?,?)",
                    (policy,symbol,candle_at,now.isoformat(),result["side"],result["decision"],
                     int(bool(result.get("paper_opened"))),journal.last_trade_id,
                     json.dumps(result.get("blockers",[]))))
                if (policy == "baseline" and journal.last_trade_id and symbol in retest_study.SYMBOLS
                        and observed and observed.get("spread_observed") and series_provider.startswith("ig")):
                    with closing(sqlite3.connect(journal.path)) as journal_db:
                        trade = journal_db.execute("SELECT side,original_stop,tp1,opened_at FROM v3_paper_trades WHERE id=?",
                                                   (journal.last_trade_id,)).fetchone()
                    inputs = dict(side=1 if trade[0] == "BUY" else -1, stop=trade[1], target=trade[2],
                                  opened_at=trade[3], signal_at=candle_at, spread=observed["spread"])
                    db.execute("INSERT OR IGNORE INTO retest_pairs(trade_id,symbol,provider,inputs) VALUES(?,?,?,?)",
                               (journal.last_trade_id,symbol,series_provider,json.dumps(inputs,allow_nan=False)))
                if policy=="baseline" or result.get("paper_opened"):
                    record_additional(db,symbol,candle_at,now)
                db.execute("DELETE FROM entry_observations WHERE at<?",
                           ((now-timedelta(days=5)).isoformat(),))
            self.new_observations[policy]+=1
            if result.get("paper_opened"):
                LOG.info("V3_ENTRYLAB_OPENED | policy=%s | symbol=%s | side=%s | trade_id=%s",
                         policy,symbol,result["side"],journal.last_trade_id)

    def report(self,now):
        report=read_report(self.parent_path,now=now)
        report["scan"]=dict(symbols=len(self.evaluated_symbols),lanes=len(self.journals),
                            new_observations=dict(self.new_observations))
        return report

def read_report(parent_path,*,now=None):
    """Read-only: missing files stay absent and mean unavailable evidence."""
    from .paper_statistics import summarize
    from .market_groups import group_for
    now=now or datetime.now(UTC)
    since=(now-timedelta(days=5)).isoformat()
    result=dict(version=VERSION,window_days=5,lanes={},automatic_promotion=False,
                costs_verified=False,profitability_verified=False,
                comparison="COMMON_OBSERVATIONS_INDEPENDENT_PORTFOLIOS",
                fill_model="OBSERVED_REALTIME_SPREAD_WITH_ASSUMED_SLIPPAGE",
                validation="AT_LEAST_40_CLOSED_PER_LANE_THEN_NEW_FORWARD_VALIDATION")
    path=ledger_path(parent_path)
    if not path.exists():return dict(result,available=False)
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='retest_pairs'").fetchone():
            counts = Counter()
            paired = []
            for (raw,) in db.execute("SELECT result FROM retest_pairs WHERE json_extract(inputs,'$.opened_at')>=?", (since,)):
                item = json.loads(raw) if raw else {"status":"PENDING"}
                counts[item["status"]] += 1
                if item["status"] == "COMPARED":
                    first, delayed = item["immediate"], item["retest"]
                    counts[delayed["status"]] += 1
                    if "r" in first and ("r" in delayed or delayed["status"] in {"NO_RETEST","LEVEL_REACHED_BEFORE_ENTRY"}):
                        paired.append((first["r"], delayed.get("r", 0)))
            result["commodity_retest"] = dict(counts=dict(counts), comparable=len(paired),
                immediate_total_r=sum(x for x,y in paired), retest_total_r=sum(y for x,y in paired),
                horizon_m5=24, wait_m5=6, exit_rule="FIRST_TP1_OR_SL_OR_HORIZON", no_fill_r=0)
        for policy in POLICIES:
            if policy == RETEST and not lane_path(parent_path, policy).exists():
                continue
            observed,opened,errors=db.execute(
                "SELECT COUNT(*),COALESCE(SUM(opened),0),COALESCE(SUM(decision='ERROR'),0) "
                "FROM entry_observations WHERE policy=? AND at>=?",(policy,since)).fetchone()
            shared,added,unmatched=db.execute("""SELECT
                COALESCE(SUM(b.opened=1 AND e.side=b.side),0),
                COALESCE(SUM(b.policy IS NOT NULL AND b.decision!='ERROR'
                             AND (b.opened=0 OR e.side!=b.side)),0),
                COALESCE(SUM(b.policy IS NULL OR b.decision='ERROR'),0)
                FROM entry_observations e LEFT JOIN entry_observations b
                ON b.policy='baseline' AND b.symbol=e.symbol AND b.candle_at=e.candle_at
                WHERE e.policy=? AND e.at>=? AND e.opened=1""",(policy,since)).fetchone()
            missed=db.execute("""SELECT COUNT(*) FROM entry_observations b
                JOIN entry_observations e ON e.symbol=b.symbol AND e.candle_at=b.candle_at AND e.policy=?
                WHERE b.policy='baseline' AND b.at>=? AND b.opened=1
                  AND e.decision!='ERROR' AND (e.opened=0 OR e.side!=b.side)""",(policy,since)).fetchone()[0]
            blockers=db.execute(
                "SELECT blockers,COUNT(*) FROM entry_observations WHERE policy=? AND at>=? AND opened=0 GROUP BY blockers",
                (policy,since)).fetchall()
            counts=Counter()
            for raw,n in blockers:
                for code in json.loads(raw):counts[code]+=n
            stats=dict(observations=observed,admitted=opened,errors=errors,
                       shared_with_baseline=shared,additional_vs_baseline=added,
                       missed_baseline=missed,unmatched_baseline=unmatched,
                       blockers=dict(counts.most_common(4)),groups={})
            added_ids={row[0] for row in db.execute("""SELECT e.trade_id
                FROM entry_observations e JOIN entry_observations b
                ON b.policy='baseline' AND b.symbol=e.symbol AND b.candle_at=e.candle_at
                WHERE e.policy=? AND e.at>=? AND e.opened=1 AND b.decision!='ERROR'
                  AND (b.opened=0 OR e.side!=b.side)""",(policy,since))}
            lp=lane_path(parent_path,policy)
            if lp.exists():
                with closing(sqlite3.connect(lp.resolve().as_uri()+"?mode=ro",uri=True)) as lane:
                    raw_trades=lane.execute("SELECT id,symbol,status,net_r,opened_at,closed_at FROM v3_paper_trades "
                                        "WHERE opened_at>=? ORDER BY COALESCE(closed_at,opened_at),id",(since,)).fetchall()
                    stats["lifetime_closed"]=lane.execute("SELECT COUNT(*) FROM v3_paper_trades WHERE status='CLOSED'").fetchone()[0]
                    stats["active_all"]=lane.execute("SELECT COUNT(*) FROM v3_paper_trades WHERE status IN ('OPEN','TRACKING')").fetchone()[0]
                trades=[row[1:] for row in raw_trades]
                stats["additional_results"]=summarize([r for tid,_,status,r,_,_ in raw_trades
                                                       if tid in added_ids and status=="CLOSED"])
                values=[r for _,status,r,_,_ in trades if status=="CLOSED"]
                stats.update(summarize(values))
                stats.update(open=sum(s in {"OPEN","TRACKING"} for _,s,_,_,_ in trades),
                    ambiguous=sum(s=="AMBIGUOUS" for _,s,_,_,_ in trades),
                    early_stop_losses=sum(s=="CLOSED" and type(r) in (int,float) and r<0 and end is not None
                        and 0<=(datetime.fromisoformat(end)+timedelta(minutes=5)-datetime.fromisoformat(start)).total_seconds()<=900
                        for _,s,r,start,end in trades))
                for group in ("forex","metals","energy","indices"):
                    rows=[r for r in trades if group_for(r[0])==group]
                    stats["groups"][group]=dict(opened=len(rows),
                        additional_results=summarize([r for tid,symbol,s,r,_,_ in raw_trades
                                                      if tid in added_ids and s=="CLOSED" and group_for(symbol)==group]),
                        **summarize([r for _,s,r,_,_ in rows if s=="CLOSED"]))
            result["lanes"][policy]=stats
    return dict(result,available=True)

def report_lines(parent_path,*,now=None):
    report=read_report(parent_path,now=now)
    lines=["GIRIS DENEYLERI | "+VERSION+" | son 5 gun | AYRI PAPER"]
    if not report.get("available"):
        return lines+["Henuz gozlem yok; rapor dosya veya islem olusturmaz."]
    for policy,stats in report["lanes"].items():
        lines.append(f"{policy} ({LABELS[policy]}): gozlem={stats['observations']} acilan={stats['admitted']} "
                     f"kapanan={stats.get('closed',0)} acik={stats.get('open',0)} belirsiz={stats.get('ambiguous',0)}")
        lines.append(f"  Toplam={stats.get('total_r',0):.2f}R | ortalama={stats.get('mean_r')} | "
                     f"maks. dusus={stats.get('max_drawdown_r',0):.2f}R | ilk 15 dk kayip={stats.get('early_stop_losses',0)}")
        lines.append(f"  Baseline ortak={stats['shared_with_baseline']} ek={stats['additional_vs_baseline']} "
                     f"kacirilan={stats['missed_baseline']} eslesmeyen={stats['unmatched_baseline']} hata={stats['errors']}")
        extra=stats.get("additional_results",{})
        lines.append(f"  Ek islemlerin sonucu: kapanan={extra.get('closed',0)} toplam={extra.get('total_r',0):.2f}R | ortalama={extra.get('mean_r')} | "
                     f"kolun tum kapanislari={stats.get('lifetime_closed',0)} | tum aktif={stats.get('active_all',0)}")
        lines.append("  Engeller: "+", ".join(f"{k}:{v}" for k,v in stats["blockers"].items()))
        lines.append("  Gruplar: "+", ".join(f"{g}={v['opened']} acilis/{v['total_r']:.2f}R"
                     for g,v in stats["groups"].items()))
    study = report.get("commodity_retest")
    if study:
        lines.append(f"Emtia M5 geri test | eslesen={study['comparable']} | hemen={study['immediate_total_r']:.2f}R | "
                     f"geri test={study['retest_total_r']:.2f}R | durumlar={study['counts']}")
    lines.extend(["Tum kollar ayni gozlem/kotasyonu kullanir; portfoyler farkli islemler secebilir.",
        "Giris spreadi dahil; cikis spreadi sabit varsayim, kayma varsayim, finansman dogrulanmadi.",
        "Erken kayip: cikis mumunun tamami acilistan sonraki ilk 15 dakikada tamamlanmis olmali.",
        "En az 40 kapanis/kol ilk inceleme esigidir; ek ileri dogrulama olmadan otomatik terfi YOK.",
        "Deney islemleri ana sinyal defterine veya Telegram islem bildirimlerine karismaz."])
    return lines
