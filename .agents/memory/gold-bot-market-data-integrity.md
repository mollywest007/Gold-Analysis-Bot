---
name: Gold Bot Market Data Integrity
description: Rules for preserving trustworthy candle boundaries and liquidity evidence.
---

Higher-timeframe aggregation must use complete UTC-aligned provider candles and discard partial edge buckets. Liquidity sweeps must compare the current wick with the prior range, never a range containing that same wick.

**Why:** Positional grouping can shift H4/M3 candles when a response begins mid-bucket, and including the current candle makes a strict sweep test impossible while still looking plausible in reports.

**How to apply:** Keep timestamps aligned with filtered OHLCV rows, reject incomplete aggregation buckets, and use the prior completed range for sweep detection. Treat simulated or stale candles as unavailable for actionable plans. Manual Telegram refreshes should preserve recent candle history, invalidate only the live quote, and rely on short timeframe TTLs so the card stays responsive without fabricating an incomplete candle. User-facing analysis results should expire quickly and display the latest candle timestamp so live quote freshness is not confused with candle freshness.

Yahoo Finance responses may include the currently forming bar. Diagnostics must identify a bar by its open time and report whether `open + interval` is past the current time; only completed-bar close times can be used for freshness age.

**Why:** Yahoo returns the currently forming interval candle, and only a completed bar is valid for the signal strategy.

**How to apply:** Label forming bars explicitly in logs and keep the completed-candle filter authoritative for all signal calculations.

For live XAU/USD, Yahoo Finance GC=F supplies analysis candles, normalized to Swissquote spot only when the existing basis validation passes. Swissquote remains the sole executable spot reference. Twelve Data and SiftingIO are not part of the active live market-data path. Do not use raw futures, synthetic, stale, or unverified candles for actionable live signals.

**Why:** The user explicitly requested restoring Yahoo Finance after SiftingIO's live minute/hour responses were about 15 hours stale.

**How to apply:** Route live candles through Yahoo's existing fetcher and preserve Swissquote normalization, completed-bar filtering, freshness checks, and the existing spot/futures basis guard. Do not call Twelve Data or SiftingIO for live scans.

Keep the main scanner at five seconds. Yahoo requests should continue using the existing timeframe-aware cache; do not reintroduce Twelve Data or SiftingIO request guards into the active path.

**Why:** Yahoo is the user-selected live candle provider, so provider-specific credit pacing from the replaced feeds should not affect scans.

**How to apply:** Preserve the existing five-second scan and Yahoo timeframe cache behavior; keep trade analysis fail-closed when Yahoo or the matching Swissquote quote is unavailable.