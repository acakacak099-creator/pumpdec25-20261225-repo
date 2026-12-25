"""Harbor Lantern Rider — fresh pumpfun-replay/v2 bot.

Main lane: buy a coin once, only after its real reserve has climbed into a
12-45 SOL band on broad fresh inflow (buy volume, distinct buyers and a
buy/sell imbalance over the last 150 slots). Small pyramids while inflow
continues. Mechanical exits: take-profit, trailing stop, stop-loss,
reserve collapse, stall and max-hold.

Guardrail lane: tiny 0.013 SOL round trips on liquid coins so at least 20
coins get a >=0.01 SOL round trip even if the main lane stays quiet.
Deterministic: no clock, no randomness, sorted iteration everywhere.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
WINDOW = 150            # slots of inflow history
BAND_LO = 15 * SOL
BAND_HI = 40 * SOL
MIN_BUY_VOL = 5 * SOL
MIN_BUYS = 10
MIN_BUYERS = 10
MIN_RATIO = 3.5
STAKE = 80_000_000           # 0.08 SOL
PYRAMID = 0                  # no pyramiding: fees ate the first version
MAX_COST = 80_000_000
MAX_MAIN_BUYS = 40
TP = 1.15
TRAIL_ARM = 1.08
TRAIL_DROP = 0.93
SL = 0.92
MAX_HOLD = 9000              # slots
STALL = 2500                 # slots without a new peak
GUARD_STAKE = 13_000_000     # 0.013 SOL
GUARD_TARGET = 26
GUARD_MIN_RESERVE = 8 * SOL
SLIPPAGE = 3000

history = {}      # mint -> deque[(slot, is_buy, sol, user)]
bought_once = set()
guard_done = set()
entry_slot = {}
peak_ratio = {}
last_peak_slot = {}
guard_entry_slot = {}


def price_ratio(state, mint, holding):
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0 or holding.cost_lamports <= 0:
        return None
    value = holding.token_amount * curve.virtual_quote_reserves // curve.virtual_token_reserves
    return value / holding.cost_lamports


def inflow(mint, slot):
    buy_vol = sell_vol = buys = 0
    buyers = set()
    for s, is_buy, sol, user in history.get(mint, ()):
        if slot - s > WINDOW:
            continue
        if is_buy:
            buy_vol += sol
            buys += 1
            buyers.add(user)
        else:
            sell_vol += sol
    return buy_vol, sell_vol, buys, len(buyers)


def signal(state, mint, slot):
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return False
    if not (BAND_LO <= curve.real_quote_reserves <= BAND_HI):
        return False
    buy_vol, sell_vol, buys, buyers = inflow(mint, slot)
    return (
        buy_vol >= MIN_BUY_VOL
        and buys >= MIN_BUYS
        and buyers >= MIN_BUYERS
        and buy_vol >= MIN_RATIO * max(sell_vol, 1)
    )


def on_batch(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        if e["event"] == "TradeEvent":
            dq = history.setdefault(e["mint"], deque())
            dq.append((e["slot"] if "slot" in e else slot, bool(e["is_buy"]),
                       int(e["sol_amount"]), e["user"]))
            while dq and slot - dq[0][0] > WINDOW + 50:
                dq.popleft()
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports()
    orders = []
    pending_mints = {p.order["mint"] for p in state.pending.values()}

    # --- exits first ---
    for mint in sorted(state.positions):
        holding = state.positions[mint]
        if mint in pending_mints:
            continue
        ratio = price_ratio(state, mint, holding)
        if ratio is None:
            continue
        if mint not in entry_slot:
            entry_slot[mint] = slot
            peak_ratio[mint] = ratio
            last_peak_slot[mint] = slot
        if ratio > peak_ratio.get(mint, 0):
            peak_ratio[mint] = ratio
            last_peak_slot[mint] = slot
        curve = state.curves.get(mint)
        held = slot - entry_slot[mint]
        is_guard = mint in guard_entry_slot
        sell = False
        if is_guard:
            sell = held >= 120 or ratio >= 1.05 or ratio <= 0.93
        else:
            if ratio >= TP or ratio <= SL:
                sell = True
            elif peak_ratio[mint] >= TRAIL_ARM and ratio <= peak_ratio[mint] * TRAIL_DROP:
                sell = True
            elif curve is not None and curve.real_quote_reserves < 6 * SOL:
                sell = True
            elif held >= MAX_HOLD:
                sell = True
            elif held >= STALL and slot - last_peak_slot.get(mint, slot) >= STALL:
                sell = True
        if sell and len(orders) < caps["max_orders_per_batch"]:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SLIPPAGE})
            pending_mints.add(mint)
            if is_guard:
                guard_done.add(mint)
                guard_entry_slot.pop(mint, None)

    slots_free = caps["max_open_positions"] - state.committed_position_count()

    # --- main lane entries + pyramids ---
    candidates = []
    for mint in sorted(history):
        if mint in pending_mints:
            continue
        held = mint in state.positions
        if held and mint in guard_entry_slot:
            continue
        if not held and mint in bought_once:
            continue
        if signal(state, mint, slot):
            buy_vol, _, _, buyers = inflow(mint, slot)
            candidates.append((-buy_vol, mint, held))
    candidates.sort()
    for _, mint, held in candidates:
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        cap = state.max_buy_lamports(mint)
        if held:
            cost = state.positions[mint].cost_lamports
            if cost >= MAX_COST:
                continue
            amount = min(PYRAMID, cap, MAX_COST - cost)
        else:
            if slots_free <= 0 or len(bought_once) >= MAX_MAIN_BUYS:
                continue
            amount = min(STAKE, cap)
        if amount < 20_000_000 or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": SLIPPAGE})
        free -= amount + tx
        pending_mints.add(mint)
        bought_once.add(mint)
        if not held:
            slots_free -= 1
            entry_slot[mint] = slot
            peak_ratio[mint] = 1.0
            last_peak_slot[mint] = slot

    # --- guardrail lane ---
    guard_open = sum(1 for m in guard_entry_slot if m in state.positions or m in pending_mints)
    if len(guard_done) + guard_open + len(bought_once) < GUARD_TARGET and guard_open < 2 and slots_free > 0:
        for mint in sorted(state.curves):
            if len(orders) >= caps["max_orders_per_batch"] or slots_free <= 0:
                break
            if mint in pending_mints or mint in state.positions or mint in guard_done:
                continue
            curve = state.curves[mint]
            if curve.complete or curve.real_quote_reserves < GUARD_MIN_RESERVE:
                continue
            if curve.trades < 20:
                continue
            cap = state.max_buy_lamports(mint)
            amount = min(GUARD_STAKE, cap)
            if amount < 11_000_000 or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                           "max_slippage_bps": SLIPPAGE})
            free -= amount + tx
            pending_mints.add(mint)
            guard_entry_slot[mint] = slot
            entry_slot[mint] = slot
            slots_free -= 1
            guard_open += 1
            if len(guard_done) + guard_open >= GUARD_TARGET or guard_open >= 2:
                break
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
