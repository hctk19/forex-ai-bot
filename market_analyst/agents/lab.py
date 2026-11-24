"""Forward-only, isolated portfolio experiments. Never sends Telegram or orders."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

POLICIES = ('baseline', 'confidence_72', 'stop_atr_125', 'family_confirmation_v1')


class AgentLab:
    def __init__(self, parent_path):
        self.directory = Path(parent_path).parent

    def path(self, policy, *, family_v2=False):
        prefix = 'v3_team_family_v2_' if family_v2 else 'v3_team_'
        return self.directory / (prefix+policy+'.db')

    def consider(self, candidate, review, now):
        if not candidate.reference_only or review.get('decision') != 'PAPER_CANDIDATE':
            return
        # New instrument profiles use the identical-entry exit trials, not the
        # old unequal-selection family experiment portfolios.
        if candidate.strategy_id.startswith('instrument_v1_'):
            return
        from .runtime import PaperJournal
        from .family_entry import family_entry
        family = family_entry(candidate)
        family_v2 = candidate.strategy_id.startswith('family_v2_')
        for policy in POLICIES:
            accepted = (policy == 'baseline' or
                        policy == 'confidence_72' and candidate.confidence >= 72 or
                        policy == 'stop_atr_125' and candidate.atr > 0
                        and abs(candidate.entry-candidate.stop)/candidate.atr >= 1.25
                        or policy == 'family_confirmation_v1' and family['accepted'])
            journal = PaperJournal(self.path(policy, family_v2=family_v2), team_lab=False)
            experiment = dict(review, experiment_policy=policy,
                              experiment_accepted=accepted,
                              family_entry_evidence=family if policy=='family_confirmation_v1' else {})
            journal.record_review(experiment, now)
            if accepted:
                journal.open(candidate, experiment, now, queue_notification=False)

    def observe(self, symbol, candles, now, bar_seconds):
        from .runtime import PaperJournal
        for family_v2 in (False,True):
            for policy in POLICIES:
                path=self.path(policy,family_v2=family_v2)
                if path.exists():
                    PaperJournal(path, team_lab=False).observe(
                        symbol, candles, now, bar_seconds=bar_seconds)

    def _report_lanes(self, *, family_v2=False):
        lanes = {}
        for policy in POLICIES:
            path = self.path(policy, family_v2=family_v2)
            if not path.exists():
                lanes[policy] = {'closed': 0, 'open': 0, 'validation_sample': 0}
                continue
            with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=2)) as db:
                values = [r[0] for r in db.execute(
                    "SELECT net_r FROM v3_paper_trades WHERE status='CLOSED' ORDER BY opened_at,id")]
                active = db.execute("SELECT count(*) FROM v3_paper_trades WHERE status IN ('OPEN','TRACKING')").fetchone()[0]
                ambiguous = db.execute("SELECT count(*) FROM v3_paper_trades WHERE status='AMBIGUOUS'").fetchone()[0]
            validation = values[20:]
            from ..paper_statistics import summarize
            stats=summarize(values)
            lanes[policy] = dict(wins=stats['wins'],losses=stats['losses'],
                                 breakeven=stats['breakeven'],win_rate_pct=stats['win_rate_pct'],
                                 closed=len(values), open=active, ambiguous=ambiguous,
                                 total_r=sum(values), validation_sample=len(validation),
                                 validation_mean_r=sum(validation)/len(validation) if validation else None)
        baseline = lanes['baseline']
        proposals = []
        for policy in POLICIES[1:]:
            lane = lanes[policy]
            if (baseline['validation_sample'] >= 20 and lane['validation_sample'] >= 20
                    and lane['validation_mean_r'] > max(0, baseline['validation_mean_r']+.1)):
                proposals.append(dict(policy=policy, status='REQUIRES_NEW_FORWARD_VALIDATION',
                                      reason='EXPLORATORY_PORTFOLIO_COMPARISON_ONLY'))
        return dict(mode='FORWARD_PAPER_EXPERIMENTS', lanes=lanes, proposals=proposals,
                    minimum_closed_per_lane=40, automatic_promotion=False,
                    costs_verified=False, profitability_verified=False,
                    limitation='Independent portfolios; unequal trade selection and unresolved positions can bias comparisons.')


    def report(self):
        legacy=self._report_lanes()
        fresh=self._report_lanes(family_v2=True)
        legacy['family_v2']=fresh
        return legacy
