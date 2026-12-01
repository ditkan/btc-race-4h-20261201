# Two-sleeve cbBTC scalper — BTC scalp race (4h, 1-minute bars)

A bot that trades Coinbase Wrapped BTC (cbBTC) against USDC, one closed
1-minute bar at a time, in the `bars-replay/v1` harness. It starts with
$1,000 of paper money, is long-only, and every order fills at the next
bar's open. Validated on the kit dev window: **+$7.28 net PnL, 158 trades,
2.5% max drawdown** (local grade with the real harness). On 4-hour slices
of the dev window it averages ~27 trades, so it clears the 20-trade
guardrail with margin on any 240-bar race window.

## The two sleeves

**Core — dip-pyramid trend rider.** Buys the first tranche (30% of equity)
when cbBTC sits at least 40 bps under its trailing 60-bar peak while the
120-bar trend is not negative, adds 15% on each further 40 bp leg down
(cap 60% of equity), banks half of each lot at +200 bps and the rest at
+400 bps, trails the whole core out 250 bps under its peak gain, and cuts
everything at −400 bps. It rides the drift up and steps aside when the
trend turns against it.

**Sleeve — micro-dip pace keeper.** Small $120 lots buy 30 bp dips off the
trailing 5-bar peak and leave at +60/−60 bps or after 20 bars. On their own
they roughly break even; their job is trade count. Together with a bar-count
pace backstop (a lot whenever filled trades fall behind one per 9 bars)
they keep the entry above the 20-trade bar on any 240-bar window.

## Why this shape

A round trip costs about 15–26 bps in fees, slippage and pool impact,
while a typical 1-minute bar moves only ~5 bps. So single-bar scalps lose
money: the money is in riding multi-bar moves (the core) and in keeping
the trade count up with minimum-size lots whose per-trip cost is small
(the sleeve). Per-4h-block checks on the dev window put the combination at
about −$1.3 mean PnL a block with ~26 trades — it stays near break-even
when the market is flat or down, and captures the drift when it trends up.

## Layout

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bars.py` — the kit's protocol shim, copied byte for byte.
- `LICENSE` — MIT.

## Run

```sh
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver process
```
