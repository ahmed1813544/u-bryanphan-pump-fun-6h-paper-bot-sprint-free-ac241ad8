"""Selective Momentum Sniper: a deterministic paper-trading bot for make.fun's
pumpfun-replay template (agent-fun/replay/v2, pumpfun-forward-6h).

Idea, from studying the dev window's tape: most pump.fun coins pump ~20-30% in
their first slots and then bleed back to their create price, but a filtered slice
of launches keeps running - several percent of coins 5-10x. The edge is (a) only
buying launches that already show genuine breadth (several distinct non-creator
buyers, a small creator buy, no sells yet, price not yet run away) and (b) riding
the winners with adds as the curve grows while letting losers go on a wide
trailing stop instead of a tight stop that normal volatility trips first.

Mechanics (hello / batch / orders / slot protocol, see protocol.schema.json):
- the harness sends hello (capital, caps, fees, latency in slots), then one
  batch per slot with the events, marks, fills and account; we answer each batch
  with one reply echoing its seq and our orders.
- buys are capped at 1% of a curve's real SOL reserve per reply, so size is built
  by adding into strength as the curve grows; sells are whole-position exits.
- every trade costs 95 + 30 bps of curve fees plus a 105k-lamport tx fee, so a
  round trip needs roughly +3% just to break even - entries must clear that bar.

Deterministic: no clock, no environment, no unseeded randomness; iteration is
over insertion-ordered dicts and sorted mint lists only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
FEE_BPS = 125  # protocol 95 + creator 30 bps charged on each leg

# ---- entry filters (decided on a coin's opening tape, age in slots) ----
MAX_ENTRY_AGE = 25        # only launches this young may be entered
MIN_BUYERS = 4            # distinct non-creator buyers seen before entry
MIN_CROWD_BUY = 0               # min non-creator buy SOL seen before entry (0 = off)
MAX_DEV_BUY = 500_000_000       # creator's own buys must stay under 0.5 SOL
MIN_REAL_SOL = 1_000_000_000    # need real reserves >= 1 SOL so the 1% cap buys >= 0.01 SOL
MIN_RUNUP = 0.95          # price now vs create price: not dumped below its start
MAX_RUNUP = 2.0           # ... and not already run away
MIN_FIRST_BUY = 15_000_000     # smallest first buy: 0.015 SOL (above the 0.01 SOL round-trip bar)

# ---- sizing ----
FIRST_BUY = 30_000_000         # aim for 0.03 SOL on the first buy (cap permitting)
ADD_BUY = 50_000_000           # each add-on buy, at most 0.05 SOL
MAX_POSITION = 400_000_000     # most SOL deployed into one coin, 0.40 SOL
ADD_MIN_STEP = 0.03            # add only once price is 3% above the last buy's price
ADD_MIN_VALUE = 0.98           # ... and the position is not underwater
FLOW_WINDOW = 30               # slots of tape the add-on flow check looks back over

# ---- exits ----
TRAIL_ARM = 1.25          # trailing stop arms once value reaches 1.25x cost
TRAIL_GIVEBACK = 0.28     # ... then exit on a 28% fall from the peak value
TRAIL2_ARM = 2.0          # once the peak reaches 2x cost, the trail loosens ...
TRAIL2_GIVEBACK = 0.45    # ... to a 45% giveback, so a real runner is not cut early
PARTIAL_AT = 1.6          # bank half the position once value reaches 1.6x cost
HARD_STOP = 0.55          # deep stop: exit if value falls to 55% of cost
MAX_HOLD = 6000           # slots (~40 min) before a position is closed regardless
STALE_SLOTS = 500         # slots with no trade on the coin before we free the slot
LOSER_SLOTS = 0           # after this many slots, exit a position that never got
LOSER_LEVEL = 0.92        # going (value under this share of cost, peak under 1.10x)
BUY_SLIPPAGE_BPS = 2000   # refuse a buy whose fill price jumped >20% in the latency
SELL_SLIPPAGE_BPS = 10_000  # sells always go out wide open: getting out matters more


def sell_orders(mint, tokens, vq, vt, rq, room):
    """Split a whole-position sale into pieces whose quote each stays well
    inside the curve's real reserves (one big sell is refused as too large)."""
    if tokens <= 0 or room <= 0:
        return []
    # Largest chunk whose quote out is at most half the real reserves.
    target_q = max(rq // 2, 1)
    if vq > target_q:
        chunk = (target_q * vt) // (vq - target_q)
    else:
        chunk = tokens
    if chunk <= 0:
        chunk = tokens
    n = min(room, 6, (tokens + chunk - 1) // chunk)
    if n <= 1:
        return [{"side": "sell", "mint": mint, "token_amount": tokens,
                 "max_slippage_bps": SELL_SLIPPAGE_BPS}]
    piece = tokens // n
    out = []
    for i in range(n):
        amt = tokens - piece * (n - 1) if i == n - 1 else piece
        out.append({"side": "sell", "mint": mint, "token_amount": amt,
                    "max_slippage_bps": SELL_SLIPPAGE_BPS})
    return out


class Coin:
    """Opening-tape state for one curve."""

    __slots__ = ("created_slot", "creator", "create_price", "dev_buy", "buyers",
                 "sell_sol", "dev_sold", "last_trade_slot", "decided", "flow",
                 "crowd_buy")

    def __init__(self, created_slot, creator, create_price):
        self.created_slot = created_slot
        self.creator = creator
        self.create_price = create_price
        self.dev_buy = 0
        self.buyers = set()
        self.sell_sol = 0
        self.dev_sold = False
        self.last_trade_slot = created_slot
        self.decided = False
        # Recent trades as (slot, is_buy, sol_lamports); trimmed to FLOW_WINDOW's span.
        self.flow = []
        # Cumulative lamports bought by non-creator wallets since creation.
        self.crowd_buy = 0


class Held:
    """State for an open position."""

    __slots__ = ("opened_slot", "invested", "peak_value", "last_add_price", "took_partial")

    def __init__(self, opened_slot, invested, price):
        self.opened_slot = opened_slot
        self.invested = invested
        self.peak_value = 0
        self.last_add_price = price
        self.took_partial = False


coins = {}
held = {}
selling = set()  # mints with a sell already in flight


def price_of(vq, vt):
    return vq / vt if vt > 0 else 0.0


def sell_value(tokens, vq, vt, tx):
    """Lamports a sale of `tokens` would net after curve fees and one tx fee."""
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    q -= (q * FEE_BPS + 9999) // 10000
    return q - tx


def net_flow(coin, now):
    """Net bought-minus-sold lamports on the coin over the last FLOW_WINDOW slots."""
    total = 0
    for slot, is_buy, sol in coin.flow:
        if slot > now - FLOW_WINDOW:
            total += sol if is_buy else -sol
    return total


def entry_signal(coin, curve, now):
    """True when a young coin's opening tape passes every filter."""
    if coin.decided or now - coin.created_slot > MAX_ENTRY_AGE:
        return False
    if len(coin.buyers) < MIN_BUYERS:
        return False
    if coin.crowd_buy < MIN_CROWD_BUY:
        return False
    if coin.dev_buy > MAX_DEV_BUY or coin.dev_sold or coin.sell_sol > 0:
        return False
    if curve is None or curve.complete:
        return False
    if curve.real_quote_reserves < MIN_REAL_SOL:
        return False
    price = price_of(curve.virtual_quote_reserves, curve.virtual_token_reserves)
    if coin.create_price <= 0:
        return False
    runup = price / coin.create_price
    return MIN_RUNUP <= runup <= MAX_RUNUP


def on_batch(state, batch):
    now = batch["slot"]
    tx = state.tx_fee_lamports()
    cap = state.hello["caps"]["max_orders_per_batch"]
    orders = []

    # ---- fold the batch's events into the tapes ----
    touched = []
    for e in batch["events"]:
        kind = e["event"]
        mint = e["mint"]
        if kind == "CreateEvent":
            vq = int(e["virtual_quote_reserves"])
            vt = int(e["virtual_token_reserves"])
            coins[mint] = Coin(e["slot"], e["creator"], price_of(vq, vt))
        elif kind == "TradeEvent":
            c = coins.get(mint)
            if c is None:
                continue
            sol = int(e["sol_amount"])
            is_buy = e["is_buy"]
            c.last_trade_slot = e["slot"]
            c.flow.append((e["slot"], is_buy, sol))
            if is_buy:
                if e["user"] == c.creator:
                    c.dev_buy += sol
                else:
                    c.buyers.add(e["user"])
                    c.crowd_buy += sol
            else:
                c.sell_sol += sol
                if e["user"] == c.creator:
                    c.dev_sold = True
            if mint not in touched:
                touched.append(mint)
        else:  # CompleteEvent: the replay closes the position itself
            c = coins.get(mint)
            if c is not None:
                c.decided = True
            held.pop(mint, None)
            selling.discard(mint)
    for mint in touched:
        c = coins[mint]
        cut = 0
        while cut < len(c.flow) and c.flow[cut][0] <= now - FLOW_WINDOW - 5:
            cut += 1
        if cut:
            del c.flow[:cut]

    # ---- reconcile held positions with the account ----
    for mint in list(held):
        if mint not in state.positions:
            pending = any(p.order["mint"] == mint for p in state.pending.values())
            if not pending:
                held.pop(mint, None)
                selling.discard(mint)
    # A sell that resolved (filled or rejected) frees the mint for another
    # exit attempt: only a sell still in flight keeps it in `selling`.
    for mint in list(selling):
        if not any(p.order["mint"] == mint and p.order["side"] == "sell"
                   for p in state.pending.values()):
            selling.discard(mint)

    marks = {}
    for m in batch["marks"]:
        marks[m["mint"]] = (int(m["virtual_quote_reserves"]), int(m["virtual_token_reserves"]))

    def value_of(mint, pos):
        mk = marks.get(mint)
        if mk is not None:
            vq, vt = mk
        else:
            curve = state.curves.get(mint)
            if curve is None:
                return 0
            vq, vt = curve.virtual_quote_reserves, curve.virtual_token_reserves
        return sell_value(int(pos.token_amount), vq, vt, tx)

    pending_mints = set()
    for p in state.pending.values():
        pending_mints.add(p.order["mint"])

    # ---- exits first: trailing stop, deep stop, creator sold, stale, max hold ----
    for mint in sorted(state.positions):
        if len(orders) >= cap:
            break
        if mint in selling or mint in pending_mints:
            continue
        pos = state.positions[mint]
        h = held.get(mint)
        if h is None:
            curve = state.curves.get(mint)
            price = price_of(curve.virtual_quote_reserves, curve.virtual_token_reserves) if curve else 0.0
            h = Held(now, int(pos.cost_lamports), price)
            held[mint] = h
        value = value_of(mint, pos)
        cost = int(pos.cost_lamports) + tx
        if value > h.peak_value:
            h.peak_value = value
        # Bank half once the position is up 60%: the remainder rides free and
        # the trail re-arms from the remainder's own peak.
        if not h.took_partial and value >= int(cost * PARTIAL_AT):
            curve = state.curves.get(mint)
            if curve is not None:
                vq, vt = curve.virtual_quote_reserves, curve.virtual_token_reserves
                rq = curve.real_quote_reserves
            else:
                mk = marks.get(mint)
                vq, vt, rq = (mk[0], mk[1], 0) if mk else (0, 1, 0)
            half = int(pos.token_amount) // 2
            pieces = sell_orders(mint, half, vq, vt, rq, cap - len(orders))
            if pieces:
                orders.extend(pieces)
                h.took_partial = True
                h.peak_value = 0
            continue
        giveback = TRAIL2_GIVEBACK if h.peak_value >= int(cost * TRAIL2_ARM) else TRAIL_GIVEBACK
        coin = coins.get(mint)
        stale = coin is not None and now - coin.last_trade_slot >= STALE_SLOTS
        exit_now = False
        if value <= int(cost * HARD_STOP):
            exit_now = True
        elif h.peak_value >= int(cost * TRAIL_ARM) and value <= int(h.peak_value * (1 - giveback)):
            exit_now = True
        elif coin is not None and coin.dev_sold:
            exit_now = True
        elif now - h.opened_slot >= MAX_HOLD:
            exit_now = True
        elif stale and value < int(cost * 1.10):
            exit_now = True
        elif (LOSER_SLOTS > 0 and now - h.opened_slot >= LOSER_SLOTS
                and h.peak_value < int(cost * 1.10)
                and value < int(cost * LOSER_LEVEL)):
            exit_now = True
        if not exit_now:
            continue
        curve = state.curves.get(mint)
        if curve is not None:
            vq, vt = curve.virtual_quote_reserves, curve.virtual_token_reserves
            rq = curve.real_quote_reserves
        else:
            mk = marks.get(mint)
            vq, vt, rq = (mk[0], mk[1], 0) if mk else (0, 1, 0)
        pieces = sell_orders(mint, int(pos.token_amount), vq, vt, rq, cap - len(orders))
        if not pieces:
            continue
        orders.extend(pieces)
        selling.add(mint)

    # ---- entries and add-ons on coins that traded this batch ----
    free = state.free_cash_lamports()
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    # Rank fresh candidates by buyer breadth, then by run-up: strongest first.
    candidates = []
    for mint in touched:
        c = coins.get(mint)
        if c is None or c.decided:
            continue
        if mint in held or mint in selling or mint in pending_mints:
            continue
        curve = state.curves.get(mint)
        if entry_signal(c, curve, now):
            price = price_of(curve.virtual_quote_reserves, curve.virtual_token_reserves)
            candidates.append((len(c.buyers), price / c.create_price, mint))
    candidates.sort(key=lambda t: (-t[0], -t[1], t[2]))

    for _buyers, _runup, mint in candidates:
        if len(orders) >= cap or slots_left <= 0:
            break
        c = coins[mint]
        curve = state.curves.get(mint)
        buy_cap = int(state.max_buy_lamports(mint) * 97 // 100)
        amount = min(FIRST_BUY, buy_cap)
        if amount < MIN_FIRST_BUY or free < amount + tx:
            c.decided = True
            continue
        price = price_of(curve.virtual_quote_reserves, curve.virtual_token_reserves)
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        held[mint] = Held(now, amount, price)
        c.decided = True
        free -= amount + tx
        slots_left -= 1

    # Add-ons: pyramid into strength only, while the position is not underwater.
    for mint in sorted(state.positions):
        if len(orders) >= cap:
            break
        if mint in selling or mint in pending_mints:
            continue
        h = held.get(mint)
        if h is None or h.invested >= MAX_POSITION:
            continue
        pos = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        price = price_of(curve.virtual_quote_reserves, curve.virtual_token_reserves)
        if price < h.last_add_price * (1 + ADD_MIN_STEP):
            continue
        if value_of(mint, pos) < int((int(pos.cost_lamports) + tx) * ADD_MIN_VALUE):
            continue
        c = coins.get(mint)
        if c is not None and net_flow(c, now) < 0:
            continue
        buy_cap = int(state.max_buy_lamports(mint) * 97 // 100)
        amount = min(ADD_BUY, MAX_POSITION - h.invested, buy_cap)
        if amount < MIN_FIRST_BUY or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        h.invested += amount
        h.last_add_price = price
        free -= amount + tx

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
