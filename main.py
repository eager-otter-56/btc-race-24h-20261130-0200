#!/usr/bin/env python3
"""Dip and Heal - a mean-reversion bot for the 24h cbBTC bars race.

Design intent
-------------
The dev window for this race is flat and choppy: price ends almost where
it started, so a bot that simply buys and holds pays fees, slippage and
impact for no drift and finishes below zero. The edge this bot hunts is
smaller and more patient. On a one-minute bar series, price regularly
sags a little below its slow trend and then heals back to it. Buying
that sag in modest chunks, and selling the whole position once the
price has climbed back above the trend, turns the chop itself into the
return while keeping exposure out of genuine downtrends.

Concretely the bot keeps an exponential moving average over 240 bars
as its trend line. It does nothing for the first 240 bars while that
average settles. Afterwards it builds a core position in 130 USDC
chunks, spaced three bars apart, up to 85 percent of equity, but only
while all of these hold: the close is at least 0.4 percent below the
average (a real dip, not noise), the trailing 60-bar return is no
worse than -1.2 percent (not a crash in progress), and the trailing
30-bar return is no worse than -0.15 percent (the dip has stopped
falling and is stabilising). A cash reserve of 115 USDC is always
kept back. The position is sold in full when the close reaches 0.3
percent above the average - the dip has healed.

Three guards sit around that core. A breakdown exit flattens the book
when the close falls more than 2 percent below the average together
with a trailing 240-bar return worse than -2 percent. A drawdown
guard flattens and then cools down for 480 bars when equity drops
7 percent from its peak. And no new core is built in the last quarter
of the 1440-bar window, so a late dip cannot strand the bot in a
position that the end-of-window flatten would dump at a loss.

Finally, an insurance satellite protects the race guardrail of at
least one trade: if nothing has filled by bar 480, the bot buys a
single 100 USDC lot and manages it with a +0.30 percent take-profit,
a -0.60 percent stop and a 60-bar time stop.

Protocol notes
--------------
The bot speaks agent-fun/bars-replay/v1 directly: it reads the hello
message once, then answers every batch with exactly one reply echoing
its seq, carrying its orders for that bar, and stops at done. Orders
decided on one batch fill at the next bar open, so the bot never
trusts its own order list for state: it reconciles its position from
the account carried by each batch and detects fills by watching the
held quantity change between batches. It is fully deterministic -
no clock, no randomness, no network, standard library only - so two
executions on the same bars produce byte-identical replies.
"""

import json
import sys

SYMBOL = "CBBTC"
WARMUP_BARS = 240
EMA_SPAN = 240
CHUNK_USDC = 130.0
CHUNK_GAP_BARS = 3
TARGET_WEIGHT = 0.85
CASH_RESERVE_USDC = 115.0
DIP_TRIGGER = 0.004
HEAL_TRIGGER = 0.003
CRASH_FLOOR_60 = -0.012
STABLE_FLOOR_30 = -0.0015
BREAKDOWN_DROP = 0.02
BREAKDOWN_RETURN_240 = -0.02
LAST_BUILD_BAR = 1080
DD_LIMIT = 0.07
COOLDOWN_BARS = 480
INSURANCE_BAR = 480
INSURANCE_USDC = 100.0
INSURANCE_TP = 0.0030
INSURANCE_SL = -0.0060
INSURANCE_MAX_HOLD = 60
MAX_SLIPPAGE_BPS = 300


class DipAndHeal:
    """Stateful strategy: one instance runs the whole window."""

    def __init__(self):
        self.closes = []
        self.ema = None
        self.alpha = 2.0 / (EMA_SPAN + 1.0)
        self.order_seq = 0
        self.prev_qty = 0
        self.fill_count = 0
        self.last_build_bar = -1000
        self.peak_equity = 1000.0
        self.cooldown_until = -1
        self.mode = "flat"  # flat | core | satellite
        self.satellite_done = False
        self.satellite_entry_price = None
        self.satellite_entry_bar = None
        self.satellite_pending_price = None
        self.satellite_pending_bar = None
        self.sell_pending = False

    # -- order helpers -------------------------------------------------
    def _next_id(self, tag):
        self.order_seq += 1
        return "%s%d" % (tag, self.order_seq)

    def _buy(self, usdc):
        units = int(round(usdc * 1000000.0))
        return {
            "side": "buy",
            "client_id": self._next_id("b"),
            "symbol": SYMBOL,
            "notional_quote_units": str(units),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def _sell_all(self, qty_raw):
        return {
            "side": "sell",
            "client_id": self._next_id("s"),
            "symbol": SYMBOL,
            "qty": str(qty_raw),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    # -- market helpers ------------------------------------------------
    def _trailing_return(self, bars_back):
        if len(self.closes) <= bars_back:
            return None
        past = self.closes[-1 - bars_back]
        if past <= 0:
            return None
        return self.closes[-1] / past - 1.0

    # -- main per-batch decision ---------------------------------------
    def on_batch(self, batch):
        seq = batch["seq"]
        account = batch["account"]
        cash = int(account["cash_quote_units"]) / 1000000.0
        equity = int(account["equity_quote_units"]) / 1000000.0
        qty_raw = 0
        for pos in account["positions"]:
            if pos["symbol"] == SYMBOL:
                qty_raw = int(pos["qty"])
        bar = None
        for cand in batch["bars"]:
            if cand["symbol"] == SYMBOL:
                bar = cand
        if bar is None:
            return []
        close = int(bar["c"]) / 100000.0
        self.closes.append(close)
        if self.ema is None:
            self.ema = close
        else:
            self.ema = self.ema + self.alpha * (close - self.ema)

        # Reconcile fills from the quantity change since the last batch.
        if qty_raw > self.prev_qty:
            self.fill_count += 1
            self.sell_pending = False
            if self.satellite_pending_price is not None:
                self.mode = "satellite"
                self.satellite_entry_price = self.satellite_pending_price
                self.satellite_entry_bar = self.satellite_pending_bar
                self.satellite_pending_price = None
                self.satellite_pending_bar = None
            elif self.mode == "flat":
                self.mode = "core"
        elif qty_raw < self.prev_qty:
            self.fill_count += 1
            self.sell_pending = False
            if qty_raw == 0:
                self.mode = "flat"
                self.satellite_entry_price = None
                self.satellite_entry_bar = None
        self.prev_qty = qty_raw

        if equity > self.peak_equity:
            self.peak_equity = equity

        holding = qty_raw > 0

        # Drawdown guard comes first: flatten and cool down.
        if holding and self.peak_equity > 0:
            if equity <= self.peak_equity * (1.0 - DD_LIMIT):
                if not self.sell_pending:
                    self.sell_pending = True
                    self.cooldown_until = seq + COOLDOWN_BARS
                    return [self._sell_all(qty_raw)]
                return []

        # Satellite management: tight take-profit, stop and time stop.
        if holding and self.mode == "satellite":
            entry = self.satellite_entry_price
            if entry:
                change = close / entry - 1.0
                held = seq - (self.satellite_entry_bar or seq)
                if change >= INSURANCE_TP or change <= INSURANCE_SL or held >= INSURANCE_MAX_HOLD:
                    if not self.sell_pending:
                        self.sell_pending = True
                        return [self._sell_all(qty_raw)]
            return []

        # Core exits: the dip healed, or the trend broke down.
        if holding and self.mode == "core":
            if close >= self.ema * (1.0 + HEAL_TRIGGER):
                if not self.sell_pending:
                    self.sell_pending = True
                    return [self._sell_all(qty_raw)]
                return []
            ret240 = self._trailing_return(240)
            if close < self.ema * (1.0 - BREAKDOWN_DROP):
                if ret240 is not None and ret240 < BREAKDOWN_RETURN_240:
                    if not self.sell_pending:
                        self.sell_pending = True
                        return [self._sell_all(qty_raw)]
                    return []

        if seq < WARMUP_BARS:
            return []
        if self.sell_pending:
            return []

        # Insurance satellite: bar 480 and still no fill at all.
        if (
            seq >= INSURANCE_BAR
            and not holding
            and not self.satellite_done
            and self.fill_count == 0
            and self.mode == "flat"
        ):
            self.satellite_done = True
            self.satellite_pending_price = close
            self.satellite_pending_bar = seq + 1
            spend = min(INSURANCE_USDC, cash)
            if spend >= 1.0:
                return [self._buy(spend)]
            return []

        # Core building: only in a stabilised dip, never in the last
        # quarter, never during cooldown, never on top of a satellite,
        # and never while an insurance order is still awaiting its fill.
        if self.satellite_pending_price is not None:
            return []
        if holding and self.mode != "core":
            return []
        if seq > LAST_BUILD_BAR:
            return []
        if seq <= self.cooldown_until:
            return []
        if seq - self.last_build_bar < CHUNK_GAP_BARS:
            return []
        if close > self.ema * (1.0 - DIP_TRIGGER):
            return []
        ret60 = self._trailing_return(60)
        ret30 = self._trailing_return(30)
        if ret60 is None or ret30 is None:
            return []
        if ret60 < CRASH_FLOOR_60 or ret30 < STABLE_FLOOR_30:
            return []
        position_value = equity - cash
        room = TARGET_WEIGHT * equity - position_value
        spend = min(CHUNK_USDC, room, cash - CASH_RESERVE_USDC)
        if spend < 1.0:
            return []
        self.last_build_bar = seq
        if not holding:
            self.mode = "core"
        return [self._buy(spend)]


def main():
    bot = DipAndHeal()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            continue
        if kind == "batch":
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
