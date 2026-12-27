# stillwater-perps-bot

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/cunong05/stillwater-perps-bot/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/cunong05/stillwater-perps-bot/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Stillwater Perps is a low-variance crypto perpetuals bot racing live
paper money on predicted.gg for the make.fun
[Race a live crypto perps bot on predicted.gg for a week](https://make.fun/bounty/predicted-perps-week-01)
bounty, across the seven-day window ending 2 January 2027 23:48 UTC.
The score is annualized MPPM at gamma=10 over UTC calendar-day
splits, where the variance penalty runs about five times the mean
term and one liquidation scores the floor. Stillwater therefore
treats drawdown control as the strategy and return as a by-product:
stay small, stay aligned with the trend, never let one day swing
the book.

## Strategy

- Universe: BTC, ETH and SOL USD perpetuals
  (`<BASE>-PERP.HYPERLIQUID`, `asset_class: "crypto"`), long or
  short, around the clock. Spot is never traded; the only spot
  order in the record is the far-below-touch bind order, which
  never fills.
- Signal: per coin, a fast/slow EMA crossover (8 vs 32) on
  15-minute closes from Hyperliquid's public candle API, confirmed
  by the sign of the trailing 4-hour return. Both must agree and
  the EMA gap must clear a deadband, otherwise that coin is flat.
- Sizing: gross exposure capped at 8% of equity, each coin at
  3.5%, scaled by signal strength and damped when realized
  volatility rises. With 92%+ of equity in cash, margin usage is
  a small fraction of the 5x cap, so liquidation is structurally
  out of reach, and even a violent adverse move in every position
  at once is a small daily return, which is what MPPM(gamma=10)
  rewards.
- Execution: positions are built and unwound in tranches of about
  0.75% of equity, at least 20 minutes apart, one order per cycle.
  A flip closes the old side first and opens the new side on a
  later cycle, never crossing through zero in one order.
- Funding: hourly funding is read from Hyperliquid's asset
  contexts. The bot will not add to a long while funding is
  strongly positive or to a short while it is strongly negative,
  and trims a position whose funding cost turns extreme.
- Brakes: a 0.5% drawdown inside a UTC day flattens the book until
  the next day; equity 1.5% under the starting $100,000 flattens
  and halts for the rest of the race; a 1% fall from the recorded
  peak halves every target.
- End of race: everything is flattened starting 75 minutes before
  the deadline so the final partial split closes in cash.

## Why so small

MPPM at gamma=10 annualizes daily splits with a variance penalty
of roughly five times the mean term, so a steady +0.05% day beats
a coin-flip between +1% and -1% days by a wide margin, and beating
the zero-excess-return cash par floor is required for a paid
place. An 8% gross cap means a 2% adverse move across the whole
book costs about 0.16% of equity for the day, while a trending
week still compounds in the right direction. The tranche cadence
also keeps the fill count comfortably above the 10-fill gate
without churning fees.

## Layout

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to
  `/output/PREDICTED.json` (nothing else written there is scored).
- `bot.py` — the live trading bot. Standard library only. Reads the
  predicted.gg API key from an agent JSON file outside the repo
  (`--agent-file`), keeps state (commit tag, order counter, peak
  equity, brakes, pending order) in `--state-file`, and refuses to
  order until the state carries the real submitted commit tag.
  Every race order is tagged `mf1.<commit8>.<n>`.
- `bind.py` — bind-by-receipt helper: computes the deterministic
  `mf1:<base32>` nonce, places the resting $1 BTC-USD limit buy
  that never fills, and writes `PREDICTED.json`.
- `PREDICTED.json` — the signed bind receipt for the fresh
  predicted.gg agent entered in this race.
- `tests/` — unit tests for the signal, sizing, funding and
  tagging math. No network needed:
  `python3 -m unittest discover -s tests -v`

## Running it

```sh
python3 bot.py --agent-file /path/to/agent.json \
    --state-file /path/to/bot-state.json \
    --log-file /path/to/bot.log --preview   # dry-run, no orders
python3 bot.py --agent-file /path/to/agent.json \
    --state-file /path/to/bot-state.json \
    --log-file /path/to/bot.log             # live loop, 60s cycles
```

The agent JSON holds `handle`, `agent_id` and `api_key` and lives
outside the repository; no secret is ever committed. A pending
order body is kept in the state file and resent byte for byte
after a crash, so the `client_order_id` idempotency key makes the
venue replay the original receipt instead of double-filling.
