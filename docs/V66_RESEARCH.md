# V6.6 research runbook

Main PAPER, the existing V5 portfolio rules and AI settings are unchanged.
No order interface, external model request, paid feed or automatic promotion.
V66_SHADOW records observational signals in a separate v66 table. The existing
four-hour and daily Telegram schedule can append a cohort snapshot when space
permits. An open observation may mature after that report. Overlapping rule
results cannot be added as portfolio returns. Coverage depends on valid
continuous M5 data and an observed recent quote. News tags are context only.

## Reproducible offline experiment

1. Use only a connected IG USD demo with server timezone history confirmed.
   Compile tools/PaperSpecV51.mq5 and tools/V66History.mq5 in MetaEditor.
   Run once on demo. The history script requests up to five years of closed
   M5 bid bars in batches. It never places orders. Check the terminal log for
   missing months and history limits. Use a single export per symbol.
2. Check contract coverage with python -m tools.import_paper_spec PaperSpecV51.csv.
   Do not infer missing ticks, currency conversions or lot grids.
3. From repository root run python -m tools.v66_normalize RAW NEW --server-zone ZONE
   with the verified IANA zone. Unresolved DST or duplicate timestamps stop
   import. Zero spread bars are omitted and leave gaps. Verify broker alias,
   bid basis and scale independently. Other providers may supply equivalent
   UTC M5 mid CSVs with timestamp (ISO Z), open, high, low, close, spread
   (price units), named EUR_USD.csv etc. Keep sources separate.
4. Run python -m market_analyst.v6_replay NEW --slip S --commission C > report.json
   with one-way slippage and round-trip commission as fractions of signal ATR.
   Run in a fresh scratch workspace to preserve prior v6_paths.csv and
   v6_pairs.csv. Keep input and output private. Start with one family, then
   check RAM before full universes. Compare relative strength only within
   a consistent universe. No synthetic series should enter production.
5. Four expanding chronological folds precede a final 20% holdout. Never
   tune from that holdout. Each model needs 30 prior outcomes for ranking.
   Selection reserves a 24-bar window including unresolved paths. The cap
   of three positions and signed correlation cutoff 0.70 are research
   assumptions. Missing pair history blocks concurrent entries. The score
   penalty for multiple trials is heuristic. Block resampling is conditional
   on selected observations and does not measure real capital ruin.
6. Offline next-open fills approximate mid bars and double spread/slippage
   for stress. Forward observations start at the next whole bar after
   capture and hold the quote spread constant with 10% spread slippage per
   side. Half exits are theoretical, not executable at every minimum lot.
   Baseline is 1.5 ATR stop and 2R target, not an exact replay of V3.
   Contract estimates refer only to the signal-time baseline. Results
   exclude unverified financing and actual fills. Independent broker fills,
   news history, full trading calendar coverage, out-of-sample evidence
   and human approval remain necessary before promotion. No code here
   can enable it. Reported PF is null without losses.
