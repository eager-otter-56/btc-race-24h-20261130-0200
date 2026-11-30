[![make.fun · btc-race-24h-20261130-0200](https://make.fun/badge/btc-race-24h-20261130-0200.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)
[![rank](https://make.fun/badge/btc-race-24h-20261130-0200/eager-otter-56/btc-race-24h-20261130-0200/rank.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)
[![reward](https://make.fun/badge/btc-race-24h-20261130-0200/eager-otter-56/btc-race-24h-20261130-0200/reward.svg)](https://make.fun/bounty/btc-race-24h-20261130-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261130-0200)

# Dip and Heal — BTC race bot (24h)

A paper-money cbBTC trading bot for the make.fun 24-hour BTC race:
https://make.fun/bounty/btc-race-24h-20261130-0200

`main.py` (Python 3.13, standard library only) speaks the
agent-fun/bars-replay/v1 protocol: it reads the hello message, then
one closed 1-minute bar per batch on stdin, and answers each batch
with a reply carrying its orders on stdout. It is fully
deterministic — no network, no wall clock, no files, no randomness —
and it reconciles its position from the account in every batch,
detecting fills by the change in held quantity.

## Strategy: buy the dip, sell the heal

The dev window is flat and choppy, so holding BTC outright pays a
full round trip of fees, slippage and impact for no drift. This bot
instead trades the chop against a slow trend line, an exponential
moving average over 240 bars:

- **Build.** After a 240-bar warm-up, it buys 130 USDC chunks spaced
  three bars apart, up to 85% of equity and always keeping a 115 USDC
  cash reserve — but only in a stabilised dip: the close at least
  0.4% under the average, the trailing 60-bar return no worse than
  -1.2% (not a crash), and the trailing 30-bar return no worse than
  -0.15% (the fall has stopped).
- **Heal exit.** The whole core is sold once the close reaches 0.3%
  above the average.
- **Guards.** A breakdown exit flattens the book when the close is
  more than 2% under the average with a trailing 240-bar return below
  -2%. Equity 7% under its peak flattens everything and starts a
  480-bar cooldown. No new core is built in the final quarter of the
  window, so a late dip cannot strand the bot into the end-of-window
  flatten.
- **Insurance.** If nothing has filled by bar 480, one 100 USDC
  satellite is bought and managed with a +0.30% take-profit, a -0.60%
  stop and a 60-bar time stop, so the at-least-one-trade guardrail
  always holds.

On the frozen 1,440-bar dev window the bot made about +$3.5 net of
all fees over 11 trades with about 0.8% maximum drawdown in local
simulation, byte-identical across repeated runs.
