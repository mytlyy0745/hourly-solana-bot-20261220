# Hourly Solana Trading Bot

![competition](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)
![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/mytlyy0745/hourly-solana-bot-20261220/rank.svg)
![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/mytlyy0745/hourly-solana-bot-20261220/reward.svg)

An entry for the [Hourly Solana Trading Bot Sprint](https://make.fun) on make.fun:
a deterministic Python bot that trades $10,000 of paper money across seven Solana
assets (FARTCOIN, JITOSOL, POPCAT, RAY, SOL, WETH, WIF) on hourly bars under the
`agent-fun/bars-replay/v1` protocol (NDJSON hello/batch/done on stdin, one reply
line per batch on stdout).

## Strategy

- Cross-sectional momentum (3/6/12/24h returns plus an EMA trend term),
  divided by realised volatility, ranks the seven assets every bar.
- Holds the top trending names with inverse-volatility weights capped below
  the 25% per-symbol limit; gross exposure follows market breadth, so a broad
  sell-off parks most of the book in cash or defensive assets.
- Every-bar exits: a hard stop versus average cost and a trailing stop versus
  the highest close since entry. Scheduled rebalances rotate toward targets,
  and cash freed by sells is redeployed on the following bar.
- Trade size is capped by pool depth so modelled price impact stays small;
  slippage tolerance scales with each asset's volatility.
- A drawdown governor cuts gross exposure in steps as equity falls from its
  peak, keeping max drawdown inside the guardrail.
- With no warm-up history it starts from a diversified basket close to
  buy-and-hold and rotates into momentum as bars accumulate.

Fully deterministic: no clock, randomness, network, or environment reads, so
two executions produce byte-identical action logs. Standard library only.

## Run

`python3 main.py` and speak the bars-replay protocol on stdin/stdout.
