"""Deep-washout mean-reversion bot for hourly Solana bars (paper only).

Unlike a trend follower, this bot waits for capitulation: an asset at
least 4% below its 36h high after a run of down closes, which then shows
stabilisation (a non-down close and a positive 2h return) while the broad
tape is not in freefall. It buys that washout at 13% of equity per asset,
at most four positions, at most three entries per asset with a 10-bar
cooldown, and exits on a +3.2% snap-back, a -2.2% stop, a trailing
give-back, or a 20-bar time stop. Two consecutive stops halt new buying.
A late, small relative-strength sleeve only exists to reach the 8-trade
guardrail if washouts never came. Deterministic, stdlib only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SIZE_FRAC = 0.13
FLOOR_FRAC = 0.08
MAX_POSITIONS = 4
MAX_ENTRIES_PER_ASSET = 3
WASHOUT_MIN = 0.04        # >=4% below the 36h high before it is a washout
STILL_CHEAP = 0.03        # and still >=3% below that high at entry
MARKET_12H_FLOOR = -0.05  # broad tape worse than -5%/12h = freefall, skip
ASSET_6H_FLOOR = -0.06    # asset still crashing >6%/6h = falling knife
TAKE_PROFIT = 0.032
STOP_LOSS = -0.022
TRAIL_ARM = 0.02
TRAIL_GIVEBACK = 0.012
TIME_STOP_BARS = 20
COOLDOWN_BARS = 10
FLOOR_START_SEQ = 40
MIN_TRADES = 8
MAX_SLIPPAGE_BPS = 200

closes_by_symbol = {}
held_since = {}
best_ratio = {}
buys_used = {}
rest_until = {}
sent = 0
stop_streak = 0
buying_halted = False


def change(closes, bars):
    if len(closes) <= bars:
        return None
    return closes[-1] / closes[-1 - bars] - 1.0


def median_of(values):
    vals = sorted(values)
    if not vals:
        return None
    mid = len(vals) // 2
    return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2.0


def tape_change(bars):
    vals = []
    for closes in closes_by_symbol.values():
        c = change(closes, bars)
        if c is not None:
            vals.append(c)
    return median_of(vals)


def down_closes(closes, bars):
    """How many of the last `bars` hourly closes were down closes."""
    count = 0
    for i in range(1, bars + 1):
        if closes[-i] < closes[-i - 1]:
            count += 1
    return count


def sized_buy(state, symbol, frac, reserved):
    spend = min(
        int(state.equity * frac),
        state.weight_room(symbol),
        int((state.cash - reserved) * 0.95),
    )
    floor = max(int(state.hello["fees"]["min_notional_quote_units"]), 50_000_000)
    if spend < floor:
        return None
    return {
        "side": "buy",
        "symbol": symbol,
        "notional_quote_units": spend,
        "max_slippage_bps": MAX_SLIPPAGE_BPS,
    }


def on_batch(state, batch):
    global sent, stop_streak, buying_halted
    for bar in batch["bars"]:
        closes_by_symbol.setdefault(bar["symbol"], []).append(int(bar["c"]))
    if state.warming_up:
        return []
    seq = state.seq
    orders = []
    exiting = set()

    for symbol in sorted(state.positions):
        holding = state.positions[symbol]
        if holding.cost <= 0:
            continue
        ratio = state.value(symbol, holding.qty) / holding.cost
        best_ratio[symbol] = max(best_ratio.get(symbol, ratio), ratio)
        held_since.setdefault(symbol, seq)
        pnl = ratio - 1.0
        if pnl <= STOP_LOSS:
            why = "stop"
        elif pnl >= TAKE_PROFIT:
            why = "snap"
        elif best_ratio[symbol] - 1.0 >= TRAIL_ARM and best_ratio[symbol] - ratio >= TRAIL_GIVEBACK:
            why = "trail"
        elif seq - held_since[symbol] >= TIME_STOP_BARS:
            why = "time"
        else:
            why = None
        if why:
            orders.append({
                "side": "sell",
                "symbol": symbol,
                "qty": holding.qty,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            exiting.add(symbol)
            rest_until[symbol] = seq + COOLDOWN_BARS
            held_since.pop(symbol, None)
            best_ratio.pop(symbol, None)
            if why == "stop":
                stop_streak += 1
                if stop_streak >= 2:
                    buying_halted = True
            elif pnl > 0:
                stop_streak = 0
    sent += len(orders)
    open_slots = MAX_POSITIONS - (len(state.positions) - len(exiting))

    picks = []  # (score, symbol, frac); deeper washout scores higher
    tape12 = tape_change(12)
    if not buying_halted and (tape12 is None or tape12 > MARKET_12H_FLOOR):
        for symbol, closes in closes_by_symbol.items():
            if symbol in state.positions or symbol in exiting:
                continue
            if buys_used.get(symbol, 0) >= MAX_ENTRIES_PER_ASSET:
                continue
            if seq < rest_until.get(symbol, 0) or len(closes) < 14:
                continue
            window = closes[-36:]
            high = max(window)
            depth = 1.0 - closes[-1] / high
            if depth < WASHOUT_MIN:
                continue
            # capitulation shape: several down closes in the last six,
            # then stabilisation instead of another leg down
            if down_closes(closes, 6) < 3:
                continue
            if closes[-1] < closes[-2]:
                continue
            two_h = change(closes, 2)
            six_h = change(closes, 6)
            if two_h is None or two_h <= 0.003:
                continue
            if six_h is not None and six_h <= ASSET_6H_FLOOR:
                continue
            # Bounce discipline: price must have lifted 0.3%-3% off its
            # 12h low (stabilised, not still pinned to the low) while
            # remaining at least STILL_CHEAP below the 36h high, so the
            # snap-back has not already happened without us.
            low12 = min(closes[-12:])
            bounce = closes[-1] / low12 - 1.0
            if not (0.003 <= bounce <= 0.03) or depth < STILL_CHEAP:
                continue
            picks.append((depth, symbol, SIZE_FRAC))

    if sent + len(picks) < MIN_TRADES and seq >= FLOOR_START_SEQ and not buying_halted:
        if tape12 is None or tape12 > -0.04:
            ranked = []
            for symbol, closes in closes_by_symbol.items():
                c24 = change(closes, min(24, len(closes) - 1)) if len(closes) > 12 else None
                if c24 is not None:
                    ranked.append((c24, symbol))
            ranked.sort(reverse=True)
            chosen = {symbol for _, symbol, _ in picks}
            for c24, symbol in ranked:
                if sent + len(picks) >= MIN_TRADES:
                    break
                closes = closes_by_symbol[symbol]
                if symbol in state.positions or symbol in exiting or symbol in chosen:
                    continue
                if buys_used.get(symbol, 0) >= MAX_ENTRIES_PER_ASSET:
                    continue
                high = max(closes[-24:]) if len(closes) >= 24 else max(closes)
                if closes[-1] / high > 0.99:
                    continue  # at the high: no chase, even for the floor
                picks.append((0.0, symbol, FLOOR_FRAC))

    picks.sort(reverse=True)
    reserved = 0
    for _, symbol, frac in picks:
        if open_slots <= 0:
            break
        order = sized_buy(state, symbol, frac, reserved)
        if order is None:
            continue
        reserved += order["notional_quote_units"]
        orders.append(order)
        buys_used[symbol] = buys_used.get(symbol, 0) + 1
        open_slots -= 1
        sent += 1
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)
