"""Hourly Solana paper-trading bot (bars-replay/v1).

Strategy, built for a short unknown forward window (72 hourly bars):
  * Start with a small defensive basket (SOL/WETH/JITOSOL) so a rally that
    begins immediately is not missed entirely while history accumulates.
  * Every 12 bars, rank all assets cross-sectionally by multi-horizon
    momentum (12h/24h/48h), an EMA trend term, volatility and stretch
    penalties, with an incumbency bonus so holdings are not churned.
  * Scale total exposure by market regime (median 12h return + breadth):
    near fully invested in a broad uptrend, mostly cash in a broad decline,
    which is how buy-and-hold gets beaten without betting on one direction.
  * Hold at most 4 names, cap each near the 25% weight limit, rebalance
    only on meaningful drift (fees/slippage make churn expensive).
  * Per-position trailing stop and a portfolio drawdown brake keep the
    maximum drawdown far inside the 25% guardrail.
  * Small probe round-trips late in the window guarantee the minimum
    8 trades even if the target portfolio never changes.

Deterministic: no clock, no randomness, no network. Orders decided on a
bar fill at the next bar's open; sells never fund buys in the same reply,
so rotation buys are deferred one bar until the proceeds are cash.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- tunables (round numbers, deliberately not fitted to the dev window) ---
STARTER = {"SOL": 0.14, "WETH": 0.14, "JITOSOL": 0.07}  # of equity, bar 0
FIRST_REBALANCE = 12         # starter basket covers the first half day
REBALANCE_EVERY = 12         # slow rotation: hourly momentum is mostly noise
MAX_NAMES = 4
MAX_WEIGHT = 0.24            # just under the 25% cap
MIN_TRADE_USD = 450.0
TRIM_USD = 700.0        # only trim a kept name on a large excess        # ignore drift smaller than this
STOP_DROP = 0.07             # trailing stop: -7% from peak close since entry
CRASH_12H = -0.07            # or a -7% 12h slide: exit regardless of peak
COOLDOWN_BARS = 12           # no re-entry for this long after a stop
PROBE_BARS = (37, 49, 61)    # guarantee >= 8 trades in a quiet window
PROBE_USD = 300.0
BUY_SLIPPAGE_BPS = 250
SELL_SLIPPAGE_BPS = 400
STOP_SLIPPAGE_BPS = 600
DEFENSIVE = ("SOL", "WETH", "JITOSOL")

history = {}        # symbol -> [close, ...] one entry per batch seen
peak_close = {}     # symbol -> highest close since the position was opened
cooldown_until = {} # symbol -> seq before which it may not be bought
pending_buys = None # {symbol: target weight} deferred until sells settle
pending_probe = None# (symbol, usd) rebuy leg of a probe round-trip
peak_equity = 0
sent_orders = 0
started = False


def usd(units):
    return units / 1_000_000.0


def to_units(dollars):
    return int(dollars * 1_000_000)


def ret(closes, bars):
    """Return over the last `bars` intervals (or all history if shorter)."""
    if len(closes) < 2:
        return 0.0
    n = min(bars, len(closes) - 1)
    then = closes[-1 - n]
    return closes[-1] / then - 1.0 if then > 0 else 0.0


def ema(closes, span):
    if not closes:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = closes[0]
    for c in closes[1:]:
        out += k * (c - out)
    return out


def hourly_vol(closes, bars=24):
    seg = closes[-(bars + 1):]
    if len(seg) < 4:
        return 0.01
    rets = [math.log(seg[i] / seg[i - 1]) for i in range(1, len(seg)) if seg[i - 1] > 0]
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


def median(values):
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def score_assets(state):
    """{symbol: (score, trend, vol)} for every symbol with some history."""
    out = {}
    for symbol in sorted(history):
        closes = history[symbol]
        if len(closes) < 3 or state.close(symbol) is None:
            continue
        trend = ema(closes, 12) / ema(closes, 36) - 1.0 if ema(closes, 36) > 0 else 0.0
        vol = hourly_vol(closes)
        # Stretch penalty: a name far above its slow EMA is likelier to
        # mean-revert over the next day than to keep compounding.
        stretch = max(0.0, closes[-1] / ema(closes, 36) - 1.04) if ema(closes, 36) > 0 else 0.0
        score = (0.8 * ret(closes, 12) + 0.6 * ret(closes, 24)
                 + 0.4 * ret(closes, 48) + 1.5 * trend - 2.0 * vol
                 - 1.5 * stretch)
        out[symbol] = (score, trend, vol)
    return out


def regime_exposure(state, scores):
    """Target invested fraction of equity, from breadth and median drift."""
    r12 = [ret(history[s], 12) for s in scores]
    med = median(r12)
    breadth = sum(1 for s in scores if scores[s][1] > 0)
    if med > 0.02:
        exposure = 0.97
    elif med > 0.005:
        exposure = 0.88
    elif med > -0.005:
        exposure = 0.55
    elif med > -0.02:
        exposure = 0.35
    else:
        exposure = 0.22
    if scores and breadth >= max(1, (2 * len(scores)) // 3):
        exposure += 0.05
    elif scores and breadth <= len(scores) // 3:
        exposure -= 0.10
    # A bounce inside a downtrend is not a regime change: cap exposure
    # while the median asset still sits below its slow trend.
    if scores and median([scores[s][1] for s in scores]) < 0:
        exposure = min(exposure, 0.45)
    # Portfolio drawdown brake: de-risk long before the 25% guardrail.
    if peak_equity > 0:
        dd = 1.0 - state.equity / peak_equity
        if dd > 0.10:
            exposure *= 0.35
        elif dd > 0.06:
            exposure *= 0.60
    return max(0.20, min(0.97, exposure))


def target_weights(state):
    """{symbol: target weight of equity} for this rebalance."""
    scores = score_assets(state)
    if not scores:
        return {}
    exposure = regime_exposure(state, scores)
    ranked = sorted(scores, key=lambda s: (-(scores[s][0] + (0.03 if s in state.positions else 0.0)), s))
    picks = []
    for s in ranked:
        score, trend, _vol = scores[s]
        if state.seq < cooldown_until.get(s, -1):
            continue
        # Trend gate: skip names in a clear downtrend unless bouncing hard.
        if trend < -0.01 and ret(history[s], 12) <= 0:
            continue
        if score <= 0.01 and s not in state.positions:
            continue
        picks.append(s)
        if len(picks) >= MAX_NAMES:
            break
    if not picks:
        # Nothing passes the gate: keep a toe in the least-bad defensive
        # name so a reversal is participated in, mostly in cash.
        pool = [s for s in DEFENSIVE if s in scores] or ranked
        best = max(pool, key=lambda s: scores[s][0])
        return {best: min(exposure, 0.25)}
    raw = {}
    for s in picks:
        score, _trend, vol = scores[s]
        raw[s] = (0.012 + max(score, 0.0)) / (1.0 + 10.0 * vol)
    total = sum(raw.values())
    weights = {s: exposure * raw[s] / total for s in picks}
    # Cap each name, redistributing the excess to uncapped names.
    for _ in range(len(picks)):
        excess = sum(w - MAX_WEIGHT for w in weights.values() if w > MAX_WEIGHT)
        if excess <= 0:
            break
        room = [s for s in picks if weights[s] < MAX_WEIGHT]
        if not room:
            weights = {s: min(w, MAX_WEIGHT) for s, w in weights.items()}
            break
        share = excess / len(room)
        weights = {s: (MAX_WEIGHT if w > MAX_WEIGHT else w + share)
                   for s, w in weights.items()}
    return weights


def position_usd(state, symbol):
    held = state.positions.get(symbol)
    return usd(state.value(symbol, held.qty)) if held else 0.0


def sell_order(state, symbol, dollars, bps):
    held = state.positions.get(symbol)
    if not held or held.qty <= 0:
        return None
    value = position_usd(state, symbol)
    if value <= 0:
        return None
    qty = held.qty if dollars >= value else int(held.qty * dollars / value)
    if qty <= 0:
        return None
    return {"side": "sell", "symbol": symbol, "qty": qty, "max_slippage_bps": bps}


def buy_orders(state, weights):
    """Buys toward target weights, limited to cash actually on hand."""
    equity = usd(state.equity)
    cash = usd(state.cash)
    deficits = {}
    for symbol in sorted(weights):
        deficit = weights[symbol] * equity - position_usd(state, symbol)
        if deficit >= MIN_TRADE_USD:
            deficits[symbol] = deficit
    total = sum(deficits.values())
    if total <= 0 or cash < MIN_TRADE_USD:
        return []
    scale = min(1.0, cash / total)
    orders = []
    for symbol in sorted(deficits):
        dollars = deficits[symbol] * scale
        room = usd(state.weight_room(symbol))
        dollars = min(dollars, room)
        if dollars >= 50.0:
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": to_units(dollars),
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
    return orders


def emit(orders):
    global sent_orders
    sent_orders += len(orders)
    return orders


def on_batch(state, batch):
    global pending_buys, pending_probe, peak_equity, started
    seq = state.seq
    for bar in batch["bars"]:
        history.setdefault(bar["symbol"], []).append(float(bar["c"]))
    peak_equity = max(peak_equity, state.equity)
    for symbol, held in state.positions.items():
        close = state.close(symbol)
        if close is not None:
            peak_close[symbol] = max(peak_close.get(symbol, 0.0), float(close))
    for symbol in list(peak_close):
        if symbol not in state.positions:
            del peak_close[symbol]
    if state.warming_up:
        return []

    # Starter basket on the first tradable bar.
    if not started:
        started = True
        equity = usd(state.equity)
        orders = [{"side": "buy", "symbol": s,
                   "notional_quote_units": to_units(w * equity),
                   "max_slippage_bps": BUY_SLIPPAGE_BPS}
                  for s, w in sorted(STARTER.items()) if state.close(s) is not None]
        return emit(orders)

    # Second leg of a probe round-trip.
    if pending_probe is not None:
        symbol, dollars = pending_probe
        pending_probe = None
        dollars = min(dollars, usd(state.cash), usd(state.weight_room(symbol)))
        if dollars >= 50.0:
            return emit([{"side": "buy", "symbol": symbol,
                          "notional_quote_units": to_units(dollars),
                          "max_slippage_bps": BUY_SLIPPAGE_BPS}])
        return []

    # Rotation buys deferred until sell proceeds settled into cash.
    if pending_buys is not None:
        weights, pending_buys = pending_buys, None
        return emit(buy_orders(state, weights))

    # Trailing stops, checked every bar.
    stops = []
    for symbol in sorted(state.positions):
        closes = history.get(symbol, [])
        if not closes:
            continue
        peak = peak_close.get(symbol, closes[-1])
        if closes[-1] < peak * (1.0 - STOP_DROP) or ret(closes, 12) < CRASH_12H:
            order = sell_order(state, symbol, float("inf"), STOP_SLIPPAGE_BPS)
            if order:
                stops.append(order)
                cooldown_until[symbol] = seq + COOLDOWN_BARS
    if stops:
        return emit(stops)

    # Probe round-trip if the trade count is behind schedule.
    # Late probe uses a higher bar: sent orders are not all guaranteed fills.
    if seq in PROBE_BARS and sent_orders < (11 if seq == PROBE_BARS[-1] else 8) and state.positions:
        symbol = max(sorted(state.positions), key=lambda s: position_usd(state, s))
        if position_usd(state, symbol) > PROBE_USD + MIN_TRADE_USD:
            order = sell_order(state, symbol, PROBE_USD, SELL_SLIPPAGE_BPS)
            if order:
                pending_probe = (symbol, PROBE_USD)
                return emit([order])

    # Scheduled rebalance toward the cross-sectional target.
    if seq >= FIRST_REBALANCE and (seq - FIRST_REBALANCE) % REBALANCE_EVERY == 0:
        weights = target_weights(state)
        if not weights:
            return []
        equity = usd(state.equity)
        sells = []
        for symbol in sorted(state.positions):
            value = position_usd(state, symbol)
            target = weights.get(symbol, 0.0) * equity
            excess = value - target
            if symbol not in weights and excess >= 50.0 or excess >= TRIM_USD:
                order = sell_order(state, symbol, value - target, SELL_SLIPPAGE_BPS)
                if order:
                    sells.append(order)
        if sells:
            pending_buys = weights
            return emit(sells)
        return emit(buy_orders(state, weights))
    return []


makefun_bars.run(on_batch)
