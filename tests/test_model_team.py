from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import closing
import sqlite3
import unittest

from market_analyst.agents.runtime import PaperJournal
from market_analyst.model_team import ROLES, advance


class ModelTeamTests(unittest.TestCase):
    def test_tool_retrieval_round_trip_and_nine_distinct_turns(self):
        now = datetime.now(UTC)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.db"
            PaperJournal(path, team_lab=False)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("""INSERT INTO v3_paper_trades(symbol,side,status,opened_at,review_json)
                              VALUES ('EUR/USD','BUY','OPEN',?,'{}')""",(now.isoformat(),))
            calls = []
            def ask(role, packet):
                calls.append(role)
                if role == "market_scanner" and "requested_evidence" not in packet:
                    return {"lookup":"positions"}
                if role == "market_scanner":
                    self.assertEqual(packet["requested_evidence"]["positions"][0]["side"],"BUY")
                if role == "supervisor":
                    self.assertEqual(len(packet["prior_peer_messages"]),8)
                return {"recipient":"supervisor","message":"test "+role}
            for _ in range(12):
                advance(path,ask,"offline-test",now)
            self.assertEqual(calls,["market_scanner",*ROLES])
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM v3_model_turns").fetchone()[0],9)
                self.assertEqual(db.execute("SELECT status FROM v3_paper_trades").fetchone()[0],"OPEN")
