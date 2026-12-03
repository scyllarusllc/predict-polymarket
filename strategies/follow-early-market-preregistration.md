# Follow early market favorite — pre-registration

Registered: **2026-12-02 14:55:13.793 UTC** (Unix milliseconds `1796223313793`). The evaluation starts with 5-minute rounds whose `period_start` is strictly after this instant. This rule was fixed before any post-registration round was available. Do not tune the thresholds against earlier samples.

- At 35 seconds after the market opens, use the first recorded order-book snapshot in `[35s, 37s]`. If absent, skip the round.
- For each Up/Down side compute market-implied probability as `(best bid + best ask) / 2`; choose the larger side. Enter only if that side's midpoint is within `0.55–0.80`, inclusive.
- Simulate taker purchase at that side's best ask, constrained by displayed ask depth and a **$1 total entry budget including fee**. Taker fee per share: `0.05 × ask × (1 − ask)`, per Polymarket's published BTC 5-minute schedule.
- Hold to official market resolution. Trade PnL = winning shares paid out minus entry cost; losing shares pay zero. No actual orders are placed.
- Reverse-model subset: include a baseline trade only if the **fixed model's probability for the chosen favorite side is more than 0.05 below its market midpoint**. Model: existing `fair_value.py` open-price basis adjustment, Coinbase 1-second return volatility, 60-second trailing sigma window, 60-second TWAP probability. The opening Polymarket price-to-beat must have been recorded before the 35-second quote. The model is a research proxy, not the settlement feed.
- Report signals, settled trades, win rate, mean ask entry, aggregate net PnL, and a two-sided 90% bootstrap interval of aggregate net PnL (5,000 resamples of settled trade PnLs, RNG seed `20261202`).
- Stop adding rounds when the baseline reaches **200 settled trades**; report the reverse-model subset over that same period. A missing quote, missing causal model input, or unresolved market is not fabricated into a trade or model signal.

The registered constants live in `follow_early_market.py`. Changes to this document or those constants after registration would start a new hypothesis and require a new start timestamp.
