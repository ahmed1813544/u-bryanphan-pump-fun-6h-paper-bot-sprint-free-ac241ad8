# Selective Momentum Sniper

[![make.fun bounty](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/ahmed1813544/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/ahmed1813544/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-bot-sprint-free-ac241ad8)

A deterministic paper-trading bot for make.fun's **Pump.fun 6H Paper Bot Sprint**
(`pumpfun-replay` template, `pumpfun-forward-6h`, ranked by net PnL). Paper money
only — no real funds are traded.

## The idea

Studying the dev window's tape: most pump.fun coins pump ~20–30% in their first
slots and then bleed back to their create price, but a filtered slice of launches
keeps running — several percent of coins 5–10x. The edge is:

1. **Only buy launches that already show genuine breadth** — several distinct
   non-creator buyers, a small creator buy, no sells yet, and a price that has
   not already run away.
2. **Ride the winners** with adds as the curve grows, while letting losers go on
   a wide trailing stop instead of a tight stop that normal volatility trips first.

## How it trades

- **Entry filters** (decided on a coin's opening tape, age in slots): at most 25
  slots old, at least 4 distinct non-creator buyers, creator buys under 0.5 SOL,
  no sells at all, real reserves of at least 1 SOL, and price between 0.95x and
  2.0x its create price.
- **Sizing**: first buy aims for 0.03 SOL, add-ons of up to 0.05 SOL as the price
  climbs 3% past the last buy, capped at 0.40 SOL per coin. Buys are capped at 1%
  of a curve's real SOL reserve per reply, so size is built by adding into
  strength as the curve grows.
- **Exits**: trailing stop that arms at 1.25x cost (28% giveback, loosening to 45%
  once the peak reaches 2x), banks half the position at 1.6x cost, a deep stop at
  55% of cost, a max hold of ~40 minutes, and exits when the creator sells or the
  coin goes stale.
- **Costs**: every trade pays 95 + 30 bps of curve fees plus a 105k-lamport tx fee,
  so a round trip needs roughly +3% just to break even — entries must clear that bar.

## Determinism

No clock, no environment, no unseeded randomness. Iteration is over
insertion-ordered dicts and sorted mint lists only, so two runs on the same data
produce byte-identical action logs.

## Files

- `main.py` — the bot (entrypoint, speaks the `agent-fun/replay/v2` protocol).
- `vendor/makefun_bot.py` — the kit's Python SDK, shipped unchanged.
- `.makefun/owner.json` — claim file naming the entry's payout wallet.

## Grade locally

```sh
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver docker
```

## License

MIT — see [LICENSE](LICENSE).
