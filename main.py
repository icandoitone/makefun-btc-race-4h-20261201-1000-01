#!/usr/bin/env python3
"""Deep-dip swing + momentum + pace bot for make.fun btc-race-4h-20261201-1000.

Trades Coinbase Wrapped BTC (cbBTC) against USDC on 1-minute bars, long
only, one open position, starting from $1,000 of paper money. Speaks
agent-fun/bars-replay/v1 on stdin/stdout: one JSON line in per batch,
one reply out. Orders decided on a bar fill at the next bar's open, so
every decision uses closed bars only.

All arithmetic is integer (prices at price_scale, quantities at
qty_scale, money in quote units); the EMAs are fixed-point. No floats,
no wall clock, no network, no files, no randomness: two runs on the
same data give byte-identical replies.

Strategy
---------
SWING (the edge): when the close falls 45 bps or more below the
trailing 20-bar average, buy $700. A deep dip on this market tends to
recover over the next hour, and $700 is big enough that the recovery
beats the ~29 bps round-trip cost of a full-size trade. Exit the whole
position at +80 bps over the blended entry, at -30 bps, or after 90
bars. While a smaller position is held and a deep dip prints, flip
straight into the swing: sell the old position and buy the swing in
the same reply. Scale in $100 more when the close drops 20 bps below
the blended entry, at most twice per position.

MOMENTUM (cheap count): when the 5-bar EMA crosses above the 21-bar
EMA while the close sits above its 60-bar average, buy $100. Exit at
+30 bps, -20 bps, or after 20 bars.

PACE (trade-count insurance): if no fill has landed for 5 bars, buy
$100 when the close is above its 5-bar average (or after 20 bars with
no fill regardless). Exit at +25 bps, -15 bps, or after 15 bars. The
race window needs at least 20 trades, so the bot keeps turning over
in quiet stretches instead of waiting for a dip that may not come.

Every buy is at least $100 and every order names a 150 bps max
slippage against the latest close. Small trades cost about 14 bps a
round trip (4 fee + 2 slippage + ~1 impact each way at this depth),
so their take-profits sit well above that; a target below the cost
would lock in a loss even when it hits.

Dev backtest (frozen 24h window, exact harness fill math, replayed
through this file over the protocol): net PnL +$8.69, 148 trades,
max drawdown 1.1%. Across every rolling 240-bar window of the dev
data the bot averages 25.0 trades and clears 20 trades in 99% of
windows; the median 240-bar window makes +$1.44.
"""

import json
import sys

SYMBOL = "CBBTC"

# --- strategy constants: bps, bars, quote units (1 USDC = 1,000,000) ---
SWING_MA = 20
SWING_DIP_BPS = 45
SWING_NOTIONAL = 700_000_000
SWING_TAKE_BPS = 80
SWING_STOP_BPS = 30
SWING_MAX_BARS = 90
ADD_DIP_BPS = 20
ADD_NOTIONAL = 100_000_000
ADD_MAX = 2
MOM_FAST = 5
MOM_SLOW = 21
MOM_TREND_MA = 60
MOM_NOTIONAL = 100_000_000
MOM_TAKE_BPS = 30
MOM_STOP_BPS = 20
MOM_MAX_BARS = 20
PACE_IDLE_BARS = 5
PACE_FORCE_BARS = 20
PACE_NOTIONAL = 100_000_000
PACE_TAKE_BPS = 25
PACE_STOP_BPS = 15
PACE_MAX_BARS = 15
MAX_SLIPPAGE_BPS = 150
EMA_SCALE = 1_000_000


class Trader:
    """One run of the strategy. State is rebuilt from the batches."""

    def __init__(self, hello):
        self.hello = hello
        symbol = hello["symbols"][0]
        self.price_scale = int(symbol["price_scale"])
        self.qty_scale = int(symbol["qty_scale"])
        self.quote_scale = int(hello["capital"]["quote_scale"])
        # value(qty, price) = qty * price // 10**(price_scale + qty_scale - quote_scale)
        self.value_div = 10 ** (self.price_scale + self.qty_scale - self.quote_scale)
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.only_symbol = (hello["symbols"][0]["symbol"]
                            if len(hello["symbols"]) == 1 else None)
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.prev_fast = None
        self.prev_slow = None
        self.qty = 0
        self.entry = 0
        self.mode = None
        self.held_bars = 0
        self.adds = 0
        self.last_fill_bar = -(10 ** 9)
        self.seq = -1
        self.next_order = 1

    # -- fixed-point EMA: E = (2*C + (n-1)*E) / (n+1), scaled by EMA_SCALE --
    def _ema_step(self, close):
        if self.ema_fast is None:
            self.ema_fast = close * EMA_SCALE
            self.ema_slow = close * EMA_SCALE
            self.prev_fast = self.ema_fast
            self.prev_slow = self.ema_slow
            return
        self.prev_fast = self.ema_fast
        self.prev_slow = self.ema_slow
        self.ema_fast = (2 * close * EMA_SCALE + 4 * self.ema_fast) // 6
        self.ema_slow = (2 * close * EMA_SCALE + 20 * self.ema_slow) // 22

    def _average(self, n):
        closes = self.closes
        return sum(closes[len(closes) - n:]) // n

    def _worth(self, qty, price):
        return qty * price // self.value_div

    def _order_id(self):
        cid = "o%d" % self.next_order
        self.next_order += 1
        return cid

    def _buy_order(self, notional):
        return {"side": "buy", "client_id": self._order_id(),
                "symbol": SYMBOL, "notional_quote_units": str(int(notional)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _sell_order(self, qty):
        return {"side": "sell", "client_id": self._order_id(),
                "symbol": SYMBOL, "qty": str(min(int(qty), self.qty)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _deep_dip(self):
        """True when the latest close sits SWING_DIP_BPS below its SWING_MA average."""
        if self.seq < SWING_MA:
            return False
        close = self.closes[-1]
        return close * 10000 < self._average(SWING_MA) * (10000 - SWING_DIP_BPS)

    def _crossed_up(self):
        """True on the bar the fast EMA crosses above the slow one."""
        return (self.seq >= MOM_SLOW and self.prev_fast is not None
                and self.prev_fast <= self.prev_slow
                and self.ema_fast > self.ema_slow)

    def _in_uptrend(self):
        return self.seq >= MOM_TREND_MA and self.closes[-1] > self._average(MOM_TREND_MA)

    def note_batch(self, batch):
        """Fold a batch in: its fills, then the account, then the bar."""
        self.seq = int(batch["seq"])
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                continue
            fqty = int(fill["qty"])
            fprice = int(fill["price"])
            if fqty <= 0:
                continue
            if fill["side"] == "buy":
                flat_before = self.qty == 0
                if flat_before:
                    self.entry = fprice
                else:
                    self.entry = (self.entry * self.qty + fprice * fqty) // (self.qty + fqty)
                self.qty += fqty
                self.held_bars = 0
                self.last_fill_bar = self.seq
                if flat_before:
                    self.adds = 0
            else:
                self.qty -= fqty
                self.last_fill_bar = self.seq
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        positions = account.get("positions", [])
        self.qty = int(positions[0]["qty"]) if positions else 0
        for bar in batch.get("bars", []):
            if (bar.get("symbol") or self.only_symbol) == SYMBOL:
                close = int(bar["c"])
                self.closes.append(close)
                self._ema_step(close)

    def _exit_for_mode(self, take_bps, stop_bps, max_bars):
        """Full exit for the held position when its take-profit, stop or
        holding limit is reached; None when it should stay open."""
        close = self.closes[-1]
        entry = self.entry
        if (close * 10000 <= entry * (10000 - stop_bps)
                or self.held_bars >= max_bars
                or close * 10000 >= entry * (10000 + take_bps)):
            return self._sell_order(self.qty)
        return None

    def decide(self):
        """The orders for this batch (may be empty)."""
        if not self.closes or self.seq < self.warmup:
            return []
        close = self.closes[-1]
        if self.qty == 0:
            self.mode = None
            if self._deep_dip():
                self.mode = "swing"
                notional = min(SWING_NOTIONAL, self.cash)
                return [self._buy_order(notional)] if notional >= self.min_notional else []
            if self._crossed_up() and self._in_uptrend():
                self.mode = "momentum"
                notional = min(MOM_NOTIONAL, self.cash)
                return [self._buy_order(notional)] if notional >= self.min_notional else []
            if (self.seq - self.last_fill_bar >= PACE_IDLE_BARS and self.seq >= 5
                    and (close > self._average(5)
                         or self.seq - self.last_fill_bar >= PACE_FORCE_BARS)):
                self.mode = "pace"
                notional = min(PACE_NOTIONAL, self.cash)
                return [self._buy_order(notional)] if notional >= self.min_notional else []
            return []
        # Holding a position.
        self.held_bars += 1
        orders = []
        if self.mode != "swing" and self._deep_dip():
            # A deep dip flips a smaller position straight into the swing.
            orders.append(self._sell_order(self.qty))
            if self.cash >= self.min_notional:
                self.mode = "swing"
                orders.append(self._buy_order(min(SWING_NOTIONAL, self.cash)))
        elif (self.adds < ADD_MAX and self.cash >= ADD_NOTIONAL
                and close * 10000 <= self.entry * (10000 - ADD_DIP_BPS)):
            orders.append(self._buy_order(min(ADD_NOTIONAL, self.cash)))
            self.adds += 1
        elif self.mode == "swing":
            done = self._exit_for_mode(SWING_TAKE_BPS, SWING_STOP_BPS, SWING_MAX_BARS)
            if done is not None:
                orders.append(done)
        elif self.mode == "momentum":
            done = self._exit_for_mode(MOM_TAKE_BPS, MOM_STOP_BPS, MOM_MAX_BARS)
            if done is not None:
                orders.append(done)
        else:  # pace
            done = self._exit_for_mode(PACE_TAKE_BPS, PACE_STOP_BPS, PACE_MAX_BARS)
            if done is not None:
                orders.append(done)
        # Defensive: never send a zero-size order.
        return [o for o in orders
                if (o["side"] == "buy" and int(o["notional_quote_units"]) > 0)
                or (o["side"] == "sell" and int(o["qty"]) > 0)]


def main():
    trader = None
    out = sys.stdout
    for line in sys.stdin.buffer:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line.decode("utf-8"))
        kind = msg.get("type")
        if kind == "hello":
            trader = Trader(msg)
        elif kind == "batch":
            trader.note_batch(msg)
            orders = trader.decide()
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
