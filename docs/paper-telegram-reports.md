# Telegram PAPER reports

Enable `PAPER_REPORTS_TELEGRAM_ENABLED=true` together with the existing Telegram transport. The main PAPER worker posts the previous Istanbul weekday's archived daily report and the latest finished four-hour shadow window after a completed scan. Window boundaries are 00:00, 04:00, 08:00, 12:00, 16:00 and 20:00 TSİ. Delivery due at midnight waits for the worker to resume at 02:00 TSİ, or until Monday after Friday night. The 00:00–04:00 window only has observations while the worker is operating. Current-day daily previews are never sent as the final daily report.

The shadow summary lists openings and terminal events in the window, including ambiguous status and whether the main PAPER strategy also opened the candidate. It includes zero-activity windows and does not notify on each individual shadow event. After downtime, the worker takes the latest due window and the latest completed weekday, avoiding a burst of historical messages.

A durable delivery claim prevents duplicates from repeated scans or concurrent workers. If the Telegram transport cannot confirm delivery, the claim is retained without automatic replay to avoid duplicating a message Telegram may already have accepted. The outcome is logged as `PAPER_REPORT_TELEGRAM`.
