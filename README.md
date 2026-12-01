[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/icandoitone/makefun-btc-race-4h-20261201-1000-01/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/icandoitone/makefun-btc-race-4h-20261201-1000-01/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)

Built for the [make.fun bounty "BTC scalp race on 1-minute bars: race a trading bot live for 4 hours"](https://make.fun/bounty/btc-race-4h-20261201-1000).

# CbBTC Deep-Dip Swing + Pace

A trading bot for the make.fun contest **btc-race-4h-20261201-1000**
("BTC scalp race on 1-minute bars"). It trades Coinbase Wrapped BTC
(cbBTC) against USDC on 1-minute bars, starting with $1,000 of paper
money, long only, at most one open position. It speaks
`agent-fun/bars-replay/v1` on stdin/stdout: one JSON line per minute in,
one reply with buy/sell orders out. Every order fills at the next bar's
open, so the bot only ever reacts to closed bars.

## Strategy

Three behaviours share one position; the entry that opens the position
sets its mode, and the exits follow that mode.

- **Swing** — the edge. Buy $700 when the close falls 45 bps or more
  below the trailing 20-bar moving average. A deep dip on this market
  tends to recover over the next hour, and $700 is big enough that the
  recovery beats the ~29 bps round-trip cost of a full-size trade. Sell
  everything at +80 bps above the blended entry, at −30 bps, or after
  90 bars. A deep dip while a smaller position is held flips straight
  into the swing: the old position is sold and the swing bought in the
  same reply. Scale in $100 when the close drops 20 bps below the
  blended entry, at most twice per position.
- **Momentum** — buy $100 when the 5-bar EMA crosses above the 21-bar
  EMA while the close sits above its 60-bar average. Sell all at
  +30 bps, −20 bps, or after 20 bars.
- **Pace** — if no fill has landed for 5 bars, buy $100 when the close
  is above its 5-bar average (or after 20 bars with no fill
  regardless). Sell at +25 bps, −15 bps, or after 15 bars. This keeps
  the trade count up in quiet stretches so the entry clears the
  20-trade bar on the 4-hour race window.

All decisions use integer arithmetic on the protocol's units; there is
no floating point in the decision path (EMAs are fixed-point), no wall
clock, no network and no files. Two runs on the same data produce
byte-identical replies. Every buy is at least $100, and every order
names a 150 bps max slippage against the latest close. The small
trades' take-profits sit well above their ~14 bps round-trip cost
(4 bps fee + 2 bps slippage + ~1 bp impact each way at this depth);
a target below the cost would lock in a loss even when it hits.

## Dev backtest

Graded on the kit's frozen 24-hour dev window (1,440 one-minute bars)
with the kit's own grader (`grade-local --driver process`, L1
reproduced) and cross-checked with an independent replay of the exact
harness fill model through the real `main.py` over the protocol:

| Metric | Result |
|---|---|
| Net PnL | **+$8.69** |
| Trades | **148** |
| Max drawdown | **1.09%** |
| Trades per 240 bars (avg / worst window) | 25.0 / 18 |
| Windows of 240 bars with ≥20 trades | 99% |
| Median 240-bar window PnL | +$1.44 |
| Determinism | two runs byte-identical |

Neighbouring parameter sets (deep dip 43–45 bps, swing take-profit
70–80 bps, swing stop 30–40 bps, pace idle 5–6 bars) all stay
profitable on the same window, so the result is not a knife-edge fit.
The 20-trade race bar is met with margin on average (25.0 trades per
240 bars), and in 99% of the dev window's rolling 240-bar windows.

## How to run

```sh
python3 -P -s main.py
```

The bot reads `hello`, then one `batch` per minute, from stdin, and
writes one `reply` per batch to stdout. It exits cleanly on `done`.
