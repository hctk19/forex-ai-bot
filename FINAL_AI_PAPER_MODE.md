# Final AI approval disabled for production paper testing

The production entry point `python main.py` defaults `FINAL_AI_APPROVAL_ENABLED=false`.
This disables the legacy final trade AI review and its final web research stage.
News interpretation remains controlled by OPENAI_FEATURES_ENABLED.

V3 deterministic reviewers and supervisor still evaluate candidates, reject missing
market/calendar/risk data, and write accepted simulated positions and WAIT reasons
to the persistent paper journal and v3_pozisyon_defteri.txt.

With final approval disabled, the legacy BUY/SELL Telegram lane is suppressed.
Candidates count as WAIT in the legacy summary; no AI approval is fabricated and
no broker orders are created. Operational reports can still be sent.
The production logs show FINAL_APPROVAL_MODE=V3_PAPER_ONLY and candidate counts.
V3 paper journal logs remain the source of actual agent approvals and openings.

This is paper testing, not a claim that the eight deterministic roles are eight
independent language models or that missing calendar/risk inputs are resolved.
A later reviewed change is needed before agent verdicts can authorize Telegram
trade signals. Setting FINAL_AI_APPROVAL_ENABLED=true explicitly restores the
legacy final review pipeline and its existing capital protection gates.
Direct scan_once callers retain legacy behavior unless this setting is supplied.
