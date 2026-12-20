[![make.fun · u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/4rland/makefun-u-vinzsenzo-hourly-solana-trading-5475075b/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/4rland/makefun-u-vinzsenzo-hourly-solana-trading-5475075b/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

# Hourly Solana Trading Bot — regime-gated cross-sectional momentum

Paper-trading bot for the make.fun `bars-replay/v1` harness: $10,000 across
FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH and WIF on hourly bars.

## Strategy

- Starts with a small defensive basket (SOL/WETH/JITOSOL, 35% of equity) so
  an immediate rally is not missed while history accumulates.
- Every 12 bars ranks all assets by 12h/24h/48h momentum, an EMA(12/36)
  trend term, and volatility/stretch penalties, with an incumbency bonus
  to avoid churn. Holds at most 4 names, each capped at 24% of equity.
- Total exposure follows the market regime (median 12h return, breadth,
  median trend): near fully invested in a broad uptrend, mostly cash in a
  broad decline.
- Per-position trailing stop (-7% from peak close, or -7% in 12h) with a
  12-bar re-entry cooldown, plus a portfolio drawdown brake.
- Small probe round-trips late in the window guarantee the minimum trade
  count in a quiet market. Deterministic: no clock, randomness or network.

## Run

```sh
python3 -P -s main.py   # speaks bars-replay/v1 JSON lines on stdin/stdout
```

`vendor/makefun_bars.py` is the make.fun bars SDK shim (protocol handling);
all strategy logic is in `main.py`.
