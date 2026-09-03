# Near-Miss AI Safety Bridge — 2026-09-03

- A/A+ plans that already pass stop, target, RR and quality can reach mandatory AI/web review when the only remaining safety issues are a narrowly bounded confidence-floor miss and/or intraday opposing-zone timing.
- Confidence grace defaults to 1 point below the absolute floor; minimum bridge RR defaults to 2.0.
- Bridge requires M15 + H1 alignment with H4 aligned/neutral and NORMAL/STRONG confirmation.
- Manipulation/unknown regime, stop/target/data failures, deeper confidence misses and non-intraday opposing zones remain hard blocked.
- Under Capital Protection, normal strict candidates keep priority. Only when no strict candidate exists can one bridge candidate consume the scan's Trade AI slot.
- No automatic approval: bridge candidates still require web/Trade AI and all downstream execution checks.
- OpenAI daily/scan guardrails are unchanged.

Tests: 744 passed.
