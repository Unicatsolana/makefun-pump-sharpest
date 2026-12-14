"""Pump.fun 6h paper sprint: cap-riding probes, aggressive profit pyramid.

Deterministic bot for the pumpfun-replay harness via the vendored kit shim.
No clock, no random, no network; sorted iteration wherever order matters.

Why this shape: our last final made +0.150 SOL and ranked 175th while the
paid cutoff sat at +6.076 SOL. The signals were not the binding constraint,
size was. So this build rides the harness order cap (1% of real reserve)
from the first probe and pyramids hard, but only into positions that have
already proved profit with flow still coming in. A position that never
proves itself stays at probe size and exits on the same rules as before.

- Probe: young curve, 42-46 SOL real reserve, broad buying over 90 slots
  (8+ buyers, 8+ buy trades, no wallet over 45% of buy volume, net flow
  positive, latest trade a buy). Stake rides the 1%-of-reserve order cap.
- Pyramid: up to 5 adds, each gated on a higher unrealised-profit rung,
  positive 45-slot flow and reserve at/above entry. Allowed total cost is
  probe + 3x proven profit, capped at 3.0 SOL per position. Each add also
  rides the per-order cap, which grows as the curve's reserve grows.
- Exits: harvest at 78 SOL reserve (ahead of completion), take-profit
  +160%, trailing stop armed at +60% keeping 70% of peak ratio, stop-loss
  -28%, reserve-shock exit under 80% of peak reserve while not in profit,
  4000-slot time limit.
- Coverage: small round trips on liquid older coins when fill pace lags,
  so the 20-coin round-trip guardrail holds inside a 6h final.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

# --- Strategy parameters (named constants, one per line) ---
PROBE_STAKE_MILLI = 460
COVERAGE_STAKE_MILLI = 15
MAX_POSITION_MILLI = 3000
MAX_EXPOSURE_MILLI = 8000
MAX_OPEN_SELF = 5
MAX_ENTRIES_PER_MINT = 2
MAX_PROBES_PER_SLOT = 1
BRAKE_EQUITY_MILLI = 7000
ENTRY_RESERVE_MIN_SOL = 42
ENTRY_RESERVE_MAX_SOL = 46
ENTRY_AGE_MAX_SLOTS = 650
FLOW_WINDOW_SLOTS = 90
MIN_BUYERS = 8
MIN_BUY_TRADES = 8
MIN_NET_FLOW_MILLI = 1
MAX_TOP_BUYER_PCT = 45
REENTRY_COOLDOWN_SLOTS = 300
ADD_MAX_COUNT = 5
ADD_GATES_PCT = (10, 25, 45, 70, 100)
ADD_PROFIT_MULT_PCT = 300
ADD_MIN_GAP_SLOTS = 25
ADD_MIN_ROOM_MILLI = 80
# Pyramid adds may not push total cost exposure past this share of live
# equity, so a drawdown shrinks add headroom instead of letting adds
# re-lever a smaller account back to the flat MAX_EXPOSURE_MILLI cap.
ADD_MAX_EXPOSURE_EQUITY_PCT = 85
HARVEST_RESERVE_SOL = 78
TAKE_PROFIT_PCT = 260
# Tightened from 72 (-28%) to 73 (-27%): probes now ride the order cap,
# so each point of adverse move costs more SOL than in the prior build;
# cutting one point earlier caps single-probe loss without touching the
# profit-side exits (harvest / take-profit / trail) that carry the upside.
STOP_LOSS_PCT = 73
TRAIL_ARM_PCT = 160
TRAIL_KEEP_PCT = 70
RESERVE_SHOCK_PCT = 80
MAX_HOLD_SLOTS = 4000
COVERAGE_FILL_PACE_SLOTS = 850
COVERAGE_MIN_RESERVE_SOL = 6
COVERAGE_MIN_AGE_SLOTS = 600
COVERAGE_HOLD_SLOTS = 6
BUY_SLIPPAGE_BPS = 2000
SELL_SLIPPAGE_BPS = 10000

SOL = 1_000_000_000
MILLI = 1_000_000


class Tape:
    """Recent trades for one mint plus peak marks, pruned to a causal window."""

    __slots__ = ("trades", "created_slot", "peak_reserve", "peak_price")

    def __init__(self, created_slot):
        self.trades = []  # (slot, signed_lamports, user, is_buy)
        self.created_slot = created_slot
        self.peak_reserve = 0
        self.peak_price = 0.0


tapes = {}
book = {}  # mint -> position metadata
entries_done = {}
last_exit_slot = {}
traded_mints = set()
start_slot = None
fills_seen = 0


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def flow(tape, now, window):
    """Net flow, buy/sell volume, buy trades, distinct buyers, top buyer."""
    net = buy_vol = sell_vol = buy_trades = 0
    buyers = {}
    for slot, signed, user, is_buy in tape.trades:
        if slot <= now - window:
            continue
        net += signed
        if is_buy:
            buy_vol += signed
            buy_trades += 1
            buyers[user] = buyers.get(user, 0) + signed
        else:
            sell_vol -= signed
    top = max(buyers.values()) if buyers else 0
    return net, buy_vol, sell_vol, buy_trades, len(buyers), top


def ingest(state, batch):
    now = batch["slot"]
    touched = []
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            tapes[mint] = Tape(e["slot"])
            touched.append(mint)
            continue
        tape = tapes.get(mint)
        if tape is None:
            tape = tapes[mint] = Tape(None)
        if e["event"] == "TradeEvent":
            amount = int(e["sol_amount"])
            is_buy = bool(e["is_buy"])
            tape.trades.append((e["slot"], amount if is_buy else -amount,
                                e.get("user", ""), is_buy))
            curve = state.curves.get(mint)
            if curve is not None:
                tape.peak_reserve = max(tape.peak_reserve, curve.real_quote_reserves)
                tape.peak_price = max(tape.peak_price, price_of(curve))
            cutoff = now - 1500
            if tape.trades and tape.trades[0][0] <= cutoff:
                tape.trades = [t for t in tape.trades if t[0] > cutoff]
            touched.append(mint)
    return touched


def pending_mints(state, side):
    return {p.order["mint"] for p in state.pending.values() if p.order["side"] == side}


def position_value(state, mint):
    holding = state.positions.get(mint)
    curve = state.curves.get(mint)
    if holding is None or curve is None:
        return 0
    return int(holding.token_amount * price_of(curve))


def equity(state):
    return state.cash + sum(position_value(state, m) for m in state.positions)


def exposure(state):
    return sum(h.cost_lamports for h in state.positions.values())


def place_buy(state, orders, mint, stake_milli, kind, free):
    """Append a buy sized at min(stake, order cap, exposure room)."""
    room = MAX_EXPOSURE_MILLI * MILLI - exposure(state)
    amount = min(stake_milli * MILLI, state.max_buy_lamports(mint), room)
    tx = state.tx_fee_lamports()
    if amount < 10 * MILLI or free < amount + tx:
        return free, False
    orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                   "max_slippage_bps": BUY_SLIPPAGE_BPS})
    curve = state.curves.get(mint)
    book[mint] = {
        "kind": kind,
        "entry_slot": state.slot,
        "entry_reserve": curve.real_quote_reserves if curve else 0,
        "peak_ratio": 1.0,
        "adds": 0,
        "last_add_slot": state.slot,
        "intent": True,
    }
    return free - amount - tx, True


def decide_exits(state, orders, pending_sell):
    selling = set()
    now = state.slot
    order_cap = state.hello["caps"]["max_orders_per_batch"]
    for mint in sorted(state.positions):
        if mint in pending_sell or len(orders) >= order_cap:
            continue
        curve = state.curves.get(mint)
        holding = state.positions[mint]
        if curve is None or curve.complete or holding.cost_lamports <= 0:
            continue
        m = book.setdefault(mint, {
            "kind": "probe", "entry_slot": now,
            "entry_reserve": curve.real_quote_reserves,
            "peak_ratio": 1.0, "adds": 0, "last_add_slot": now, "intent": False,
        })
        ratio = position_value(state, mint) / holding.cost_lamports
        m["peak_ratio"] = max(m["peak_ratio"], ratio)
        held = now - m["entry_slot"]
        tape = tapes.get(mint)
        sell = False
        if m["kind"] == "coverage":
            sell = held >= COVERAGE_HOLD_SLOTS
        elif curve.real_quote_reserves >= HARVEST_RESERVE_SOL * SOL:
            sell = True
        elif ratio * 100 >= TAKE_PROFIT_PCT:
            sell = True
        elif ratio * 100 <= STOP_LOSS_PCT:
            sell = True
        elif (m["peak_ratio"] * 100 >= TRAIL_ARM_PCT
              and ratio <= m["peak_ratio"] * TRAIL_KEEP_PCT / 100):
            sell = True
        elif (tape is not None and tape.peak_reserve > 0
              and curve.real_quote_reserves * 100 <= tape.peak_reserve * RESERVE_SHOCK_PCT
              and ratio < 1.05):
            sell = True
        elif held >= MAX_HOLD_SLOTS:
            sell = True
        if sell and holding.token_amount > 0:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": holding.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            selling.add(mint)
            last_exit_slot[mint] = now
    return selling


def decide_adds(state, orders, pending_buy, selling, free):
    """Pyramid only into proved profit; size earned, never assumed."""
    now = state.slot
    order_cap = state.hello["caps"]["max_orders_per_batch"]
    for mint in sorted(state.positions):
        if mint in pending_buy or mint in selling or len(orders) >= order_cap:
            continue
        m = book.get(mint)
        curve = state.curves.get(mint)
        holding = state.positions[mint]
        if m is None or curve is None or curve.complete or m["kind"] == "coverage":
            continue
        if m["adds"] >= ADD_MAX_COUNT or now - m["last_add_slot"] < ADD_MIN_GAP_SLOTS:
            continue
        profit = position_value(state, mint) - holding.cost_lamports
        if profit <= 0:
            continue
        gate = ADD_GATES_PCT[min(m["adds"], len(ADD_GATES_PCT) - 1)]
        if profit * 100 < holding.cost_lamports * gate:
            continue
        tape = tapes.get(mint)
        if tape is not None and flow(tape, now, 45)[0] <= 0:
            continue  # never add into a stall
        if curve.real_quote_reserves < m["entry_reserve"]:
            continue
        extended_cap = PROBE_STAKE_MILLI * MILLI + profit * ADD_PROFIT_MULT_PCT // 100
        room = min(extended_cap, MAX_POSITION_MILLI * MILLI) - holding.cost_lamports
        if room < ADD_MIN_ROOM_MILLI * MILLI:
            continue
        equity_room = equity(state) * ADD_MAX_EXPOSURE_EQUITY_PCT // 100 - exposure(state)
        amount = min(room, state.max_buy_lamports(mint),
                     MAX_EXPOSURE_MILLI * MILLI - exposure(state), equity_room)
        tx = state.tx_fee_lamports()
        if amount < ADD_MIN_ROOM_MILLI * MILLI or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        m["adds"] += 1
        m["last_add_slot"] = now
        free -= amount + tx
    return free


def probe_candidates(state, touched):
    now = state.slot
    scored = []
    for mint in sorted(set(touched)):
        if mint in state.positions:
            continue
        curve = state.curves.get(mint)
        tape = tapes.get(mint)
        if curve is None or tape is None or curve.complete or not tape.trades:
            continue
        if entries_done.get(mint, 0) >= MAX_ENTRIES_PER_MINT:
            continue
        if now - last_exit_slot.get(mint, -10**9) < REENTRY_COOLDOWN_SLOTS:
            continue
        reserve = curve.real_quote_reserves
        if not ENTRY_RESERVE_MIN_SOL * SOL <= reserve <= ENTRY_RESERVE_MAX_SOL * SOL:
            continue
        if tape.created_slot is None or now - tape.created_slot > ENTRY_AGE_MAX_SLOTS:
            continue
        if not tape.trades[-1][3]:
            continue  # latest trade must be a buy
        net, buy_vol, _sell, buy_trades, buyers, top = flow(tape, now, FLOW_WINDOW_SLOTS)
        if (buyers >= MIN_BUYERS and buy_trades >= MIN_BUY_TRADES
                and net >= MIN_NET_FLOW_MILLI * MILLI and buy_vol > 0
                and top * 100 <= buy_vol * MAX_TOP_BUYER_PCT):
            scored.append((-net, mint))
    scored.sort()
    return [mint for _neg_net, mint in scored]


def coverage_candidate(state, touched, pending_buy, selling):
    now = state.slot
    best = None
    for mint in sorted(set(touched)):
        if mint in state.positions or mint in pending_buy or mint in selling:
            continue
        curve = state.curves.get(mint)
        tape = tapes.get(mint)
        if curve is None or tape is None or curve.complete:
            continue
        if curve.real_quote_reserves < COVERAGE_MIN_RESERVE_SOL * SOL:
            continue
        if tape.created_slot is not None and now - tape.created_slot <= COVERAGE_MIN_AGE_SLOTS:
            continue
        net, _b, _s, _t, buyers, _top = flow(tape, now, 60)
        if net <= 0 or buyers < 3:
            continue
        key = (0 if mint in traded_mints else 1, net, mint)
        if best is None or key > best[0]:
            best = (key, mint)
    return best[1] if best else None


def on_batch(state, batch):
    global start_slot, fills_seen
    now = batch["slot"]
    if start_slot is None:
        start_slot = now
    for f in batch["fills"]:
        mint = f["mint"]
        if f.get("status") == "filled":
            fills_seen += 1
            traded_mints.add(mint)
            m = book.get(mint)
            if m is not None and f.get("side") == "buy" and m.get("intent"):
                m["intent"] = False
                m["entry_slot"] = now
                entries_done[mint] = entries_done.get(mint, 0) + 1
            if f.get("side") == "sell" and mint not in state.positions:
                book.pop(mint, None)
        elif f.get("status") == "rejected":
            m = book.get(mint)
            if m is not None and m.get("intent") and mint not in state.positions:
                book.pop(mint, None)
    touched = ingest(state, batch)
    orders = []
    pending_buy = pending_mints(state, "buy")
    pending_sell = pending_mints(state, "sell")
    selling = decide_exits(state, orders, pending_sell)
    free = state.free_cash_lamports()
    free = decide_adds(state, orders, pending_buy, selling, free)

    order_cap = state.hello["caps"]["max_orders_per_batch"]
    open_count = state.committed_position_count()
    if (open_count < MAX_OPEN_SELF
            and equity(state) >= BRAKE_EQUITY_MILLI * MILLI
            and exposure(state) < MAX_EXPOSURE_MILLI * MILLI):
        placed = 0
        for mint in probe_candidates(state, touched):
            if placed >= MAX_PROBES_PER_SLOT or open_count >= MAX_OPEN_SELF:
                break
            if mint in pending_buy or mint in selling or len(orders) >= order_cap:
                continue
            free, ok = place_buy(state, orders, mint, PROBE_STAKE_MILLI, "probe", free)
            if ok:
                placed += 1
                open_count += 1

    desired_fills = (now - start_slot) // COVERAGE_FILL_PACE_SLOTS
    if (fills_seen < desired_fills
            and state.committed_position_count() < MAX_OPEN_SELF
            and equity(state) >= BRAKE_EQUITY_MILLI * MILLI
            and len(orders) < order_cap):
        mint = coverage_candidate(state, touched, pending_buy, selling)
        if mint is not None:
            place_buy(state, orders, mint, COVERAGE_STAKE_MILLI, "coverage", free)
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
