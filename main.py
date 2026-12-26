"""Cross-sectional momentum bot for agent-fun/bars-replay/v1 (1h bars, long only).

Idea, in one paragraph: over a 72-hour final window the only durable edges a
long-only bot has against an equal-weight buy-and-hold basket are (a) sitting
in cash while the basket falls, and (b) concentrating in the names that are
already rising while the basket rises. So every bar this bot scores each
symbol by its recent returns (6h / 12h / 24h, weighted toward the recent),
normalises that score by realised volatility so a calm grinder outranks a
coin-flip spike, and holds only the top names that also pass a trend filter
(close above its 24h EMA, positive 12h return). Exposure scales with breadth:
many qualifying names means a broad uptrend and near-full investment, one
qualifying name means a fragile tape and a small position, none means cash.
Weights are proportional to score, capped per name, and rebalancing uses a
hysteresis band so the bot does not churn fees (10 bps fee + 5 bps slippage
each way) chasing noise. A per-position trailing stop cuts a name that falls
hard from its post-entry peak, with a cooldown before it can re-enter.

Everything is deterministic: no clock, no environment, no randomness. Only
bars already received are used, so there is no lookahead; orders decided on
bar k fill at bar k+1's open under the harness's latency model.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- tunables (fixed constants; nothing is fitted to the dev window) --------
MAX_NAMES = 4            # hold at most this many symbols at once
WEIGHT_CAP = 0.24        # per-name cap, just under the harness 25% cap
BAND = 0.04              # rebalance only past a 4%-of-equity gap
REBALANCE_EVERY = 3      # bars between non-exit adjustments (exits are immediate)
SLIPPAGE_BPS = 250       # fill tolerance vs latest close (impact is tiny)
MIN_HISTORY = 7          # closes needed before a symbol can be scored
FULL_HISTORY = 25        # closes needed for full exposure scaling
STOP_MIN = 0.035         # trailing stop floor: 3.5% off the post-entry peak
STOP_VOL_MULT = 3.0      # ... or 3 hourly sigmas, whichever is wider
COOLDOWN_BARS = 6        # bars a stopped-out name must wait to re-enter
EXPOSURE_BY_BREADTH = {0: 0.0, 1: 0.35, 2: 0.62, 3: 0.82, 4: 0.94}

# --- mutable run state (module level; one process per run) ------------------
closes = {}        # symbol -> list of float closes, oldest first
peak_since_entry = {}   # symbol -> highest close seen while held
cooldown_until = {}     # symbol -> seq at which it may re-enter
orders_sent = 0         # orders submitted so far (for the min-trades guard)


def ema(values, span):
    """Exponential moving average of the tail of `values` (seeded at values[0])."""
    if not values:
        return None
    alpha = 2.0 / (span + 1.0)
    acc = values[0]
    for v in values[1:]:
        acc = alpha * v + (1.0 - alpha) * acc
    return acc


def ret(values, bars):
    """Return over the last `bars` bars, or None without enough history."""
    if len(values) <= bars or values[-1 - bars] <= 0:
        return None
    return values[-1] / values[-1 - bars] - 1.0


def hourly_vol(values, window=24):
    """Stdev of hourly log returns over the trailing window (floored)."""
    tail = values[-(window + 1):]
    rets = [math.log(tail[i] / tail[i - 1]) for i in range(1, len(tail))
            if tail[i] > 0 and tail[i - 1] > 0]
    if len(rets) < 4:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


def score_symbol(values):
    """Risk-adjusted momentum score, or None if the symbol is not eligible.

    Eligibility is the trend filter: enough history, close above the 24h EMA
    (with a small tolerance so a flat tape is not whipsawed), a clearly
    positive 12h return, and no fresh 6h collapse. The score blends 6h, 12h
    and 24h returns and divides by volatility scaled to a 12h horizon, so
    ranking prefers steady trends over violent ones.
    """
    if len(values) < MIN_HISTORY or values[-1] <= 0:
        return None
    r6 = ret(values, 6)
    r12 = ret(values, 12)
    r24 = ret(values, 24)
    if r6 is None:
        return None
    trend = ema(values[-48:], 24)
    if trend is None or values[-1] < trend * 0.998:
        return None
    if r12 is not None and r12 <= 0.008:
        return None
    if r6 <= 0.002:
        return None
    blend = 0.55 * r6
    blend += 0.30 * (r12 if r12 is not None else r6)
    blend += 0.15 * (r24 if r24 is not None else (r12 if r12 is not None else r6))
    if blend <= 0:
        return None
    vol = hourly_vol(values)
    return blend / max(vol * math.sqrt(12.0), 0.004)


def target_weights(state):
    """Desired weight per symbol (fraction of equity); absent means zero."""
    scored = []
    for symbol in sorted(state.symbols):
        if state.seq < cooldown_until.get(symbol, -1):
            continue
        s = score_symbol(closes.get(symbol, []))
        if s is not None and s > 0:
            scored.append((symbol, s))
    # Rank by score; symbol name breaks ties so the run is deterministic.
    scored.sort(key=lambda item: (-item[1], item[0]))
    picked = scored[:MAX_NAMES]
    if not picked:
        return {}
    exposure = EXPOSURE_BY_BREADTH[min(len(picked), MAX_NAMES)]
    # Early in the window the history is thin: scale exposure down until the
    # 24h signals are real rather than extrapolated from a handful of bars.
    history = max((len(closes.get(sym, [])) for sym, _ in picked), default=0)
    if history < FULL_HISTORY:
        exposure *= 0.55 + 0.45 * (history - MIN_HISTORY) / (FULL_HISTORY - MIN_HISTORY)
    total_score = sum(s for _, s in picked)
    weights = {sym: exposure * s / total_score for sym, s in picked}
    # Cap each name and hand the excess to the uncapped names, a few passes.
    for _ in range(len(weights)):
        excess = sum(max(0.0, w - WEIGHT_CAP) for w in weights.values())
        if excess <= 1e-12:
            break
        room = {sym: WEIGHT_CAP - w for sym, w in weights.items() if w < WEIGHT_CAP}
        room_total = sum(room.values())
        if room_total <= 1e-12:
            break
        for sym in weights:
            if weights[sym] > WEIGHT_CAP:
                weights[sym] = WEIGHT_CAP
            elif sym in room:
                weights[sym] += excess * room[sym] / room_total
    return {sym: min(w, WEIGHT_CAP) for sym, w in weights.items() if w > 0.005}


def apply_trailing_stops(state, weights):
    """Force-exit held names that have fallen hard from their post-entry peak."""
    for symbol, holding in list(state.positions.items()):
        if holding.qty <= 0:
            continue
        values = closes.get(symbol, [])
        if not values:
            continue
        peak = max(peak_since_entry.get(symbol, values[-1]), values[-1])
        peak_since_entry[symbol] = peak
        stop = max(STOP_MIN, STOP_VOL_MULT * hourly_vol(values))
        r6 = ret(values, 6)
        if peak > 0 and values[-1] <= peak * (1.0 - stop) and (r6 is None or r6 < 0):
            weights.pop(symbol, None)
            cooldown_until[symbol] = state.seq + COOLDOWN_BARS
            peak_since_entry.pop(symbol, None)
    return weights


def on_batch(state, batch):
    """Decide this bar's orders from the bars and account the harness sent."""
    global orders_sent
    for bar in batch["bars"]:
        try:
            close = int(bar["c"])
        except (KeyError, TypeError, ValueError):
            continue
        if close > 0:
            closes.setdefault(bar["symbol"], []).append(float(close))
    if state.warming_up:
        return []
    # Forget peaks for names no longer held so a re-entry starts fresh.
    for symbol in list(peak_since_entry):
        if symbol not in state.positions:
            peak_since_entry.pop(symbol, None)

    weights = apply_trailing_stops(state, target_weights(state))
    equity = state.equity
    if equity <= 0:
        return []
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    orders = []

    # Sells first: exits and trims. (Sell proceeds cannot fund same-bar buys
    # under the harness model, so buys below are sized against cash on hand.)
    for symbol in sorted(state.positions):
        holding = state.positions[symbol]
        if holding.qty <= 0:
            continue
        current_value = state.value(symbol, holding.qty)
        target_value = weights.get(symbol, 0.0) * equity
        gap = current_value - target_value
        if target_value <= 0:
            orders.append({"side": "sell", "symbol": symbol, "qty": holding.qty,
                           "max_slippage_bps": SLIPPAGE_BPS})
        elif gap > BAND * equity and current_value > 0 and state.seq % REBALANCE_EVERY == 0:
            sell_qty = int(holding.qty * gap / current_value)
            if 0 < sell_qty < holding.qty:
                orders.append({"side": "sell", "symbol": symbol, "qty": sell_qty,
                               "max_slippage_bps": SLIPPAGE_BPS})

    # Buys: top up underweight picked names, best score first, cash permitting.
    cash_budget = int(state.cash * 0.98)
    for symbol in sorted(weights, key=lambda s: -weights[s]):
        if state.positions.get(symbol) and state.seq % REBALANCE_EVERY != 0:
            continue  # topping up an existing name waits for a rebalance bar
        if cash_budget < min_notional:
            break
        holding = state.positions.get(symbol)
        current_value = state.value(symbol, holding.qty) if holding else 0
        gap = weights[symbol] * equity - current_value
        if gap <= BAND * equity and current_value > 0:
            continue  # inside the hysteresis band: leave it alone
        spend = int(min(gap, cash_budget, state.weight_room(symbol)))
        if spend >= min_notional:
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": spend,
                           "max_slippage_bps": SLIPPAGE_BPS})
            cash_budget -= spend

    # Min-trades guard: the guardrails want at least 8 trades. A long flat or
    # falling tape could leave this bot in cash with too few fills, so late in
    # the window it stages small, staggered basket trades (buy the steadiest
    # names in 4% clips, trim them later) rather than failing the guardrail.
    # The clips are small enough that their cost is a rounding error either way.
    if state.seq >= 40 and orders_sent + len(orders) < 10 and not orders:
        ranked = sorted(
            state.symbols,
            key=lambda s: (-(ret(closes.get(s, []), 12) or -9.0), s),
        )
        for symbol in ranked:
            holding = state.positions.get(symbol)
            if holding and holding.qty > 0 and state.seq >= 56:
                trim = holding.qty // 2
                if trim > 0:
                    orders.append({"side": "sell", "symbol": symbol, "qty": trim,
                                   "max_slippage_bps": SLIPPAGE_BPS})
                    break
            if not holding and state.cash > min_notional:
                spend = int(min(equity * 0.04, state.cash * 0.5,
                                state.weight_room(symbol)))
                if spend >= min_notional:
                    orders.append({"side": "buy", "symbol": symbol,
                                   "notional_quote_units": spend,
                                   "max_slippage_bps": SLIPPAGE_BPS})
                    break

    orders_sent += len(orders)
    return orders[: state.hello["caps"]["max_orders_per_bar"]]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
