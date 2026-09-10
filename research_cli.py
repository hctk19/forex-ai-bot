from __future__ import annotations
import argparse, json
from pathlib import Path
from research_engine import load_rows, full_research_report, write_report
from calibration_engine import build_calibration_report
from learning_engine import recommend_weights

p = argparse.ArgumentParser(description="Forex AI Analyst V2 offline research CLI")
p.add_argument("input_csv", help="backtest_results.csv or sent_trade_journal.csv")
p.add_argument("--out-dir", default="research_output")
a = p.parse_args()
rows = load_rows(a.input_csv)
out = Path(a.out_dir); out.mkdir(parents=True, exist_ok=True)
report = full_research_report(rows)
write_report(report, out / "research_report.json")
(out / "calibration_report.json").write_text(json.dumps(build_calibration_report(rows), ensure_ascii=False, indent=2), encoding="utf-8")
(out / "ai_weights_proposal.json").write_text(json.dumps(recommend_weights(rows), ensure_ascii=False, indent=2), encoding="utf-8")
print(json.dumps(report["overall"], ensure_ascii=False, indent=2))
