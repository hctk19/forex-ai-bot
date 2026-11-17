# Final approval by V3 agents — PAPER only

Production startup defaults FINAL_AI_APPROVAL_ENABLED=false.
In this mode the final trade AI and final AI web research stages are not called.
News interpretation remains independently controlled by OPENAI_FEATURES_ENABLED.

The finalization point now obtains a fresh provider execution quote, checks the
existing safety and execution rules, then calls the seven V3 deterministic
reviewers and supervisor. Every agent must pass. Unknown calendar/news status,
missing/stale sizing exports, stale quotes, poor execution, and unresolved
context previously delegated to AI remain WAIT. There is no forced signal quota.

An accepted decision creates a PAPER position and its TEST / PAPER Telegram notice
atomically in SQLite. Telegram notices explicitly say they are simulations,
contain the verified paper entry, SL, TP, quantity and individual agent reasons,
and never register as live V2 signals or broker orders. No live permission changes.
The existing V2_TELEGRAM_ENABLED flag must be true for paper notice delivery.
Repeated scans do not recreate the same open symbol or resend a claimed notice.

The position notebook remains v3_pozisyon_defteri.txt beside the state database.
v3_paper_notifications preserves PENDING/SENDING/SENT/FAILED/EXPIRED delivery state.
Only notices for still-open positions created within 120 seconds are attempted.
Failed or uncertain attempts are retained for inspection and are not retried
automatically, to avoid duplicate delivery after an uncertain network outcome.
Legacy shadow review does not enqueue notices; the new final agent gate does.

Setting FINAL_AI_APPROVAL_ENABLED=true explicitly restores the legacy final
review pipeline. Direct scan_once callers retain legacy behavior unless the
setting is supplied. The eight roles are deterministic software reviewers,
not eight independent language models.

Deployment and real source health must be verified separately. Successful
offline tests do not demonstrate broker connectivity or profitability.
