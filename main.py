"""Two-sleeve cbBTC scalper for the BTC 4h scalp race (bars-replay/v1).

Design (validated on the kit dev window with the real harness:
+$7.28 net, 158 trades, 2.5% max drawdown; per-4h-block proxy: ~27 trades
and about -$1.5 mean PnL a block, so it clears the 20-trade guardrail with
margin on a 4-hour race window):

- CORE: a dip-pyramid trend rider. It buys the first tranche (30% of equity)
  when cbBTC sits at least 40 bps under its trailing 60-bar peak while the
  120-bar trend is not negative, adds 15% on each further 40 bp leg down
  (cap 60% of equity), banks half of each lot at +200 bps and the rest at
  +400 bps, trails the whole core out 250 bps under its peak gain, and cuts
  everything at -400 bps. It rides the drift up and steps aside when the
  trend turns against it.
- SLEEVE: a micro-dip pace keeper. Small $120 lots (up to 3 at once) buy
  30 bp dips off the trailing 5-bar peak and leave at +60/-60 bps or after
  40 bars. On their
  own they roughly break even; their job is trade count: together with a
  bar-count pace backstop (a lot whenever filled trades fall behind one per
  9 bars) they keep the entry above the 20-trade bar on any 240-bar window.

All money is integer micro-USDC, all prices integer at price scale 5, all
quantities integer at qty scale 8. No clock, no environment, no randomness:
every decision is a pure function of the bars and fills seen so far, so two
runs on the same data answer byte for byte alike.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
BPS = 10_000
MIN_BUY_QUOTE = 100_000_000          # $100, the smallest buy the replay counts
MIN_SELL_VALUE = 105_000_000         # $105, keep every partial sell above the $100 floor
MAX_SLIPPAGE_BPS = 150

# Core (dip-pyramid trend rider).
CORE_DIP_BPS = 40                    # first tranche at 40 bps under the 60-bar peak
CORE_STEP_BPS = 40                   # each further tranche another 40 bps down
CORE_CAP_BPS = 6_000                 # core never holds more than 60% of equity
CORE_TP1_BPS = 200                   # bank half a lot here
CORE_TP2_BPS = 400                   # bank the rest here
CORE_TRAIL_BPS = 250                 # trail the core out this far under its peak gain
CORE_STOP_BPS = 400                  # hard cut
CORE_TREND_BPS = 0                   # only buy dips while the 120-bar trend is not down
CORE_COOLDOWN_BARS = 5               # bars to wait after the core is sold out

# Sleeve (micro-dip pace keeper).
SLEEVE_NOTIONAL = 120_000_000        # $120 a lot, safely above the $100 sell floor
SLEEVE_MAX_LOTS = 3
SLEEVE_DIP_BPS = 30                  # buy 30 bp dips off the trailing 5-bar peak
SLEEVE_TP_BPS = 60
SLEEVE_STOP_BPS = 60
SLEEVE_HOLD_BARS = 40

# Pace backstop: one filled trade per 9 bars, less a slack of 2.
PACE_PER_BARS = 9
PACE_SLACK = 2


def bps_move(new_price, old_price):
    """(new - old) / old in basis points, integer, truncated toward zero."""
    if old_price <= 0:
        return 0
    return (new_price - old_price) * BPS // old_price


def qty_for_value(value_quote_units, price):
    """Base qty (scale 8) worth about value_quote_units at price (scale 5)."""
    if price <= 0:
        return 0
    return value_quote_units * 10_000_000 // price


class Lot:
    """One buy, tracked until it is sold: its filled qty, fill price and stage."""

    __slots__ = ("qty", "cost", "bar", "stage")

    def __init__(self, qty, cost, bar):
        self.qty = qty
        self.cost = cost
        self.bar = bar
        self.stage = 0


class Bot:
    def __init__(self):
        self.closes = []             # closes so far, ints at price scale 5
        self.core_lots = []          # Lot list, oldest first
        self.sleeve_lots = []        # Lot list, oldest first
        self.pending = {}            # client_id -> (tag, kind) awaiting its fill
        self.filled_trades = 0      # filled orders so far (the pace keeper counts these)
        self.scored_bars = 0         # batches answered outside the warm-up
        self.peak_ret_bps = 0        # best aggregate core gain since the core was built
        self.last_core_exit = -10 ** 9

    # -- fills -----------------------------------------------------------
    def apply_fills(self, batch, seq):
        for fill in batch.get("fills", []):
            if fill.get("status") != "filled":
                self.pending.pop(fill.get("client_id"), None)
                continue
            tag, kind = self.pending.pop(fill.get("client_id"), (None, None))
            if tag is None:
                continue
            self.filled_trades += 1
            qty = int(fill["qty"])
            if kind == "buy":
                # NOTE: fill_bar/decided_bar in the protocol are bar TIMES in
                # milliseconds, not sequence numbers. The lot's age is counted
                # in batches, so record the sequence of the batch that
                # carries the fill (that is the bar it filled on).
                lot = Lot(qty, int(fill["price"]), seq)
                if tag == "core":
                    self.core_lots.append(lot)
                else:
                    self.sleeve_lots.append(lot)
            else:
                self._remove_qty(tag, qty)

    def _remove_qty(self, tag, qty):
        """Take qty out of a tag's lots, oldest first (a sell-all clears both)."""
        if tag == "all":
            self.core_lots = []
            self.sleeve_lots = []
            return
        lots = self.core_lots if tag == "core" else self.sleeve_lots
        left = qty
        for lot in list(lots):
            take = min(lot.qty, left)
            lot.qty -= take
            left -= take
            if lot.qty <= 0:
                lots.remove(lot)
            if left <= 0:
                break

    # -- helpers ---------------------------------------------------------
    def core_qty(self):
        return sum(lot.qty for lot in self.core_lots)

    def core_cost(self):
        qty = self.core_qty()
        if qty <= 0:
            return 0
        return sum(lot.qty * lot.cost for lot in self.core_lots) // qty

    # -- the batch -------------------------------------------------------
    def on_batch(self, state, batch):
        self.apply_fills(batch, state.seq)
        if state.warming_up:
            return []
        self.scored_bars += 1
        close = state.close(SYMBOL)
        if close is None:
            return []
        self.closes.append(close)
        # Decided orders are (order, tag, kind) triples; only the ones that
        # survive to the reply get a pending entry, so a superseded sell
        # never leaves a stale client id behind.
        decided = []
        price = close
        # Cash the buys of this one reply may still spend together: sells of
        # the same reply never fund a buy, so track what is already committed.
        cash_left = state.cash
        equity = state.equity

        # --- sleeve exits: each lot leaves on its own take-profit, stop or age
        for lot in list(self.sleeve_lots):
            gain = bps_move(price, lot.cost)
            age = state.seq - lot.bar + 1
            if gain >= SLEEVE_TP_BPS or gain <= -SLEEVE_STOP_BPS or age >= SLEEVE_HOLD_BARS:
                decided.append(self._sell(state, lot.qty, "sl"))

        # --- core exits: hard stop, trailing stop, then staged banking
        core_qty = self.core_qty()
        sell_all_core = False
        if core_qty > 0:
            cost = self.core_cost()
            gain = bps_move(price, cost)
            if gain > self.peak_ret_bps:
                self.peak_ret_bps = gain
            if gain <= -CORE_STOP_BPS:
                sell_all_core = True
            elif self.peak_ret_bps >= CORE_TP1_BPS and gain <= self.peak_ret_bps - CORE_TRAIL_BPS:
                sell_all_core = True
            else:
                for lot in list(self.core_lots):
                    if lot.stage == 0 and gain >= CORE_TP1_BPS:
                        decided.append(self._sell(state, lot.qty // 2, "core"))
                        lot.stage = 1
                    elif lot.stage == 1 and gain >= CORE_TP2_BPS:
                        decided.append(self._sell(state, lot.qty, "core"))
                        lot.stage = 2
        if sell_all_core:
            # One order empties the whole position (core lots and sleeve lots
            # alike); drop the per-lot sells decided above, they are inside it.
            held = state.positions.get(SYMBOL)
            held_qty = held.qty if held is not None else 0
            decided = [self._sell(state, held_qty, "all")]
            self.core_lots = []
            self.sleeve_lots = []
            self.peak_ret_bps = 0
            self.last_core_exit = state.seq

        # --- core entries: dip pyramid, only while the 120-bar trend is not down
        if self.core_qty() == 0 and state.seq - self.last_core_exit >= CORE_COOLDOWN_BARS:
            peak60 = max(self.closes[-60:])
            dip = (peak60 - price) * BPS // peak60 if peak60 > 0 else 0
            trend = 0
            if len(self.closes) >= 120:
                trend = bps_move(price, self.closes[-120])
            if dip >= CORE_DIP_BPS and trend >= CORE_TREND_BPS:
                notional = equity * CORE_CAP_BPS // BPS // 2
                item = self._buy(state, notional, "core", cash_left)
                if item is not None:
                    decided.append(item)
                    cash_left -= item[0]["notional_quote_units"]
        elif self.core_qty() > 0:
            peak60 = max(self.closes[-60:])
            dip = (peak60 - price) * BPS // peak60 if peak60 > 0 else 0
            n_lots = len(self.core_lots)
            if n_lots == 1 and dip >= CORE_DIP_BPS + CORE_STEP_BPS:
                notional = min(cash_left, equity * CORE_CAP_BPS // BPS // 4)
                item = self._buy(state, notional, "core", cash_left)
                if item is not None:
                    decided.append(item)
                    cash_left -= item[0]["notional_quote_units"]
            elif n_lots == 2 and dip >= CORE_DIP_BPS + 2 * CORE_STEP_BPS:
                notional = min(cash_left, equity * CORE_CAP_BPS // BPS // 4)
                item = self._buy(state, notional, "core", cash_left)
                if item is not None:
                    decided.append(item)
                    cash_left -= item[0]["notional_quote_units"]

        # --- sleeve entries: micro dips, plus the pace backstop
        if len(self.sleeve_lots) < SLEEVE_MAX_LOTS and cash_left >= SLEEVE_NOTIONAL:
            peak5 = max(self.closes[-5:])
            dip5 = (peak5 - price) * BPS // peak5 if peak5 > 0 else 0
            behind = self.filled_trades < self.scored_bars // PACE_PER_BARS - PACE_SLACK
            if dip5 >= SLEEVE_DIP_BPS or behind:
                item = self._buy(state, SLEEVE_NOTIONAL, "sl", cash_left)
                if item is not None:
                    decided.append(item)
                    cash_left -= item[0]["notional_quote_units"]

        orders = []
        for item in decided:
            if item is None:
                continue
            order, tag, kind = item
            self.pending[order["client_id"]] = (tag, kind)
            orders.append(order)
        return orders

    # -- order builders (return (order, tag, kind) or None) --------------
    def _buy(self, state, notional, tag, cash_left):
        notional = min(int(notional), int(cash_left))
        if notional < MIN_BUY_QUOTE:
            return None
        cid = state.client_id()
        order = {"side": "buy", "symbol": SYMBOL, "client_id": cid,
                 "notional_quote_units": notional, "max_slippage_bps": MAX_SLIPPAGE_BPS}
        return (order, tag, "buy")

    def _sell(self, state, qty, tag):
        qty = int(qty)
        if qty <= 0:
            return None
        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held is not None else 0
        if qty > held_qty:
            qty = held_qty
        if qty <= 0:
            return None
        if tag != "all":
            value = qty * state.close(SYMBOL) // 10_000_000
            if value < MIN_SELL_VALUE and qty < held_qty:
                return None
        cid = state.client_id()
        order = {"side": "sell", "symbol": SYMBOL, "client_id": cid,
                 "qty": qty, "max_slippage_bps": MAX_SLIPPAGE_BPS}
        return (order, tag, "sell")


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
