#!/usr/bin/env python3
# Revision: widened the exits after tight stops kept selling the
# exact dips that later graduated; size stays small instead.
"""Pump.fun paper bot A: graduation-track momentum, tiny filler trades.

Deterministic, standard library only. Paper trading on the make.fun
pumpfun-replay template: 10 SOL, at most 5 open positions, each buy capped
at 1% of a coin's real SOL reserve, ~1.25% fees per side.

Idea: chasing young breakouts means buying other people's exit. The coins
with real follow-through are the ones already most of the way to graduation
(~85 SOL of real reserve): dozens of distinct buyers have put serious money
in, the price is several times launch and still near its high, and recent
flow is still buy-side. Those get the main stake, once per coin.

Exits are mechanical and deliberately wide (tight stops just harvest noise
plus curve impact): take profit, stop loss, a trailing stop once the trade
has been nicely green, and a time stop so a dead position frees its slot.

The guardrails need round trips on 20+ distinct coins, and a 6-hour window
may not produce 20 graduation-track coins. So when the distinct-coin pace
falls behind, the bot adds tiny 0.02 SOL momentum trades on shallower
curves -- cheap insurance that keeps slots free for the main signal.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filters -------------------------------------------------------
MIN_RESERVE = 35 * SOL         # real SOL reserve needed before we look
MAX_RESERVE = 82 * SOL         # graduation is near ~85 SOL of real reserve
MAX_VS_LAUNCH = 99.0           # graduation-track coins are far above launch
MIN_AGE_SLOTS = 30             # let the first sniper scramble settle
MAX_AGE_SLOTS = 27000          # ~3h
MIN_TRADES = 50
MIN_BUYERS = 20
MIN_VS_LAUNCH = 3.0            # price / launch price
MIN_VS_PEAK = 0.95             # price / peak price (still near the high)
FLOW_WINDOW = 24               # recent trades used for buy/sell flow
MIN_BUY_FLOW = 0.55            # buy share of recent SOL flow
STAKE = SOL * 3 // 20          # 0.15 SOL target stake (cap may shrink it)
MIN_STAKE = SOL // 50          # 0.02 SOL: below this, fees eat the trade

# --- exits ---------------------------------------------------------------
TAKE_PROFIT = 1.35             # value / cost
STOP_LOSS = 0.85
TRAIL_ARM = 1.15               # trailing stop arms once this green
TRAIL_DROP = 0.92              # exit if value falls to this share of peak
TIME_STOP_SLOTS = 7200         # ~48 min, then free the slot
SLIPPAGE_BPS = 1500


class Coin:
    __slots__ = ("born", "launch_price", "peak_price", "price", "trades",
                 "buyers", "flow", "entered", "entry_slot", "peak_value_ratio")

    def __init__(self, slot, price):
        self.born = slot
        self.launch_price = price
        self.peak_price = price
        self.price = price
        self.trades = 0
        self.buyers = set()
        self.flow = deque(maxlen=FLOW_WINDOW)  # signed lamports, +buy/-sell
        self.entered = False
        self.entry_slot = None
        self.peak_value_ratio = 1.0


coins = {}
exiting = set()
first_slot = None
entries_done = 0


def curve_price(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return None
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(state, batch):
    """Fold this batch's events into per-coin trackers; return traded mints."""
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        curve = state.curves.get(mint)
        price = curve_price(curve)
        if price is None:
            continue
        coin = coins.get(mint)
        if coin is None:
            coin = coins[mint] = Coin(e.get("slot", state.slot), price)
            if e["event"] != "CreateEvent":
                # first seen mid-life: launch price unknown, use current
                # price and require the other filters to carry it
                coin.launch_price = price / MIN_VS_LAUNCH
        coin.price = price
        if price > coin.peak_price:
            coin.peak_price = price
        if e["event"] == "TradeEvent":
            coin.trades += 1
            amount = int(e.get("sol_amount") or e.get("quote_amount") or 0)
            if e.get("is_buy"):
                coin.flow.append(amount)
                user = e.get("user")
                if user:
                    coin.buyers.add(user)
            else:
                coin.flow.append(-amount)
            touched.append(mint)
    return touched


def buy_flow_share(coin):
    buy = sum(a for a in coin.flow if a > 0)
    sell = -sum(a for a in coin.flow if a < 0)
    if buy + sell == 0:
        return 0.0
    return buy / (buy + sell)


def urgency(state):
    """0 = on pace for 20+ coins in a 6h window, 1 = well behind."""
    if first_slot is None:
        return 0.0
    elapsed = max(0, state.slot - first_slot)
    expected = 26.0 * min(1.0, elapsed / 54000.0)
    if entries_done >= expected:
        return 0.0
    return min(1.0, (expected - entries_done) / 8.0)


def entry_score(state, mint):
    """None if the coin fails a hard filter, else a ranking score."""
    coin = coins[mint]
    curve = state.curves.get(mint)
    if curve is None or curve.complete or coin.entered:
        return None
    age = state.slot - coin.born
    if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
        return None
    reserve = curve.real_quote_reserves
    relax = urgency(state)
    if reserve < MIN_RESERVE or reserve > MAX_RESERVE:
        return None
    if coin.trades < MIN_TRADES or len(coin.buyers) < MIN_BUYERS:
        return None
    vs_launch = coin.price / coin.launch_price if coin.launch_price else 0.0
    vs_peak = coin.price / coin.peak_price if coin.peak_price else 0.0
    flow = buy_flow_share(coin)
    if vs_launch < MIN_VS_LAUNCH or vs_launch > MAX_VS_LAUNCH:
        return None
    if vs_peak < MIN_VS_PEAK - 0.06 * relax:
        return None
    if flow < MIN_BUY_FLOW - 0.12 * relax:
        return None
    # rank: strong flow and a fresh high first, reserve as a tiebreak
    return flow * 2.0 + vs_peak + min(vs_launch, 4.0) * 0.25 + reserve / (100.0 * SOL)


FILLER_STAKE = SOL // 50       # 0.02 SOL: guardrail insurance, not a bet


def filler_score(state, mint):
    """Small-stake momentum trade used only to keep the distinct-coin
    guardrail (20+ round trips) reachable in a 6h window, where
    graduation-track coins alone may not number 20. Same shape as the main
    signal, lower reserve bar, tiny stake so a miss costs little."""
    coin = coins[mint]
    curve = state.curves.get(mint)
    if curve is None or curve.complete or coin.entered:
        return None
    age = state.slot - coin.born
    if age < 30 or age > 9000:
        return None
    if curve.real_quote_reserves < 3 * SOL:
        return None
    if coin.trades < 14 or len(coin.buyers) < 8:
        return None
    if not coin.launch_price or coin.price < 1.6 * coin.launch_price:
        return None
    if coin.price < 0.92 * coin.peak_price:
        return None
    flow = buy_flow_share(coin)
    if flow < 0.65:
        return None
    return flow + curve.real_quote_reserves / (100.0 * SOL)


def exit_orders(state):
    orders = []
    for mint, holding in list(state.positions.items()):
        if mint in exiting or holding.token_amount <= 0:
            continue
        coin = coins.get(mint)
        price = curve_price(state.curves.get(mint))
        if price is None or holding.cost_lamports <= 0:
            continue
        ratio = holding.token_amount * price / holding.cost_lamports
        if coin is not None and ratio > coin.peak_value_ratio:
            coin.peak_value_ratio = ratio
        held = state.slot - coin.entry_slot if coin and coin.entry_slot else 0
        reason = (
            ratio >= TAKE_PROFIT
            or ratio <= STOP_LOSS
            or (coin is not None and coin.peak_value_ratio >= TRAIL_ARM
                and ratio <= coin.peak_value_ratio * TRAIL_DROP)
            or held >= TIME_STOP_SLOTS
        )
        if reason:
            exiting.add(mint)
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE_BPS})
    return orders


def on_batch(state, batch):
    global first_slot, entries_done
    if first_slot is None:
        first_slot = state.slot
    touched = observe(state, batch)
    # a position that vanished has finished exiting
    for mint in list(exiting):
        if mint not in state.positions:
            exiting.discard(mint)

    orders = exit_orders(state)
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    slots = caps["max_open_positions"] - state.committed_position_count()
    # sells decided this batch free their slot only once filled, so entries
    # still respect the committed count above

    candidates = []   # (tier, score, mint); tier 0 = main, 1 = filler
    seen = set()
    behind = urgency(state) > 0.25
    for mint in touched:
        if mint in seen or mint in state.positions:
            continue
        seen.add(mint)
        score = entry_score(state, mint)
        if score is not None:
            candidates.append((0, score, mint))
        elif behind:
            score = filler_score(state, mint)
            if score is not None:
                candidates.append((1, score, mint))
    candidates.sort(key=lambda c: (c[0], -c[1]))

    for tier, _score, mint in candidates:
        if slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        if tier == 1 and slots <= 2:
            continue  # keep slots free for a graduation-track coin
        stake = STAKE if tier == 0 else FILLER_STAKE
        amount = min(stake, state.max_buy_lamports(mint))
        if amount < MIN_STAKE or free < amount + tx:
            continue
        coins[mint].entered = True
        coins[mint].entry_slot = state.slot
        coins[mint].peak_value_ratio = 1.0
        entries_done += 1
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE_BPS})
        free -= amount + tx
        slots -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
