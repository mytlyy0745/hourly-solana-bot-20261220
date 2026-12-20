#!/usr/bin/env python3
"""Hourly Solana momentum-rotation bot for agent-fun/bars-replay/v1.

Protocol: newline-delimited JSON on stdin/stdout. The harness sends one
``hello`` line, then ``batch`` lines (hourly bars, fills, account), then
``done``. For every batch this bot replies with exactly one line
``{"type":"reply","seq":<seq>,"orders":[...]}`` echoing the batch seq.
Orders decided on a batch fill at the next bar's open; buys carry
``notional_quote_units``, sells carry ``qty``, both with
``max_slippage_bps``. Fully deterministic: no clock, no randomness, no
network, no environment reads; identical input gives identical output.

Strategy (72 hourly bars, 7 volatile Solana assets, long-only):
  * Cross-sectional momentum over several horizons (3/6/12/24h returns),
    an EMA trend term, divided by realised volatility, so a calm steady
    climber outranks a coin that merely spiked once.
  * Hold the top names with inverse-volatility weights, capped under the
    25% per-symbol weight cap; gross exposure follows market breadth
    (how many assets are in an uptrend), so a broad sell-off parks most
    of the book in cash / defensive assets instead of riding it down.
  * Every-bar exits: hard stop vs average cost and a trailing stop vs
    the highest close since entry. Rebalance toward targets every few
    bars, and deploy freed cash on the following bar (a sell's proceeds
    cannot fund a buy in the same reply).
  * Trade size is capped by pool depth (c_depth) so modelled price
    impact stays small; slippage tolerance scales with volatility.
  * Drawdown governor: as equity falls from its peak, gross exposure is
    cut in steps, keeping max drawdown well inside the 25% guardrail.
  * With no warm-up history it first buys a diversified basket (close to
    buy-and-hold) and rotates into momentum as bars accumulate, which
    also comfortably clears the minimum-trades guardrail.
Positions left open at the end are flattened by the harness, so winners
are simply held.
"""

import json
import math
import sys

DEFENSIVE = ("JITOSOL", "SOL", "WETH")
MAX_WEIGHT = 0.235          # stay under the 2500 bps cap with headroom
REBALANCE_EVERY = 4         # bars between scheduled rebalances
MIN_TRADE_FRAC = 0.022      # ignore drifts smaller than 2.2% of equity
STOP_LOSS = -0.075          # vs average cost
TRAIL_STOP = -0.095         # vs highest close since entry


def clamp(x, lo, hi):
    return lo if x < lo else hi if x > hi else x


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0))
        self.closes = {s: [] for s in self.symbols}
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}          # symbol -> (qty, cost)
        self.peak_equity = self.equity
        self.entry_peak = {}         # symbol -> highest close since held
        self.order_seq = 0
        self.filled_trades = 0
        self.started = False
        self.cooldown_until = {}     # symbol -> seq before which no rebuy

    # ---------- accounting helpers ----------
    def value(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty <= 0 or int(bar["c"]) <= 0:
            return 0
        m = self.meta[symbol]
        return qty * int(bar["c"]) * 10 ** self.quote_scale // 10 ** (
            m["qty_scale"] + m["price_scale"])

    def held_value(self, symbol):
        pos = self.positions.get(symbol)
        return self.value(symbol, pos[0]) if pos else 0

    def depth_cap(self, symbol, impact_bps):
        """Largest notional (quote units) whose modelled impact is about
        impact_bps, from the latest close depth. None if unknown."""
        bar = self.latest.get(symbol)
        if bar is None or int(bar["c"]) <= 0:
            return 0
        depths = bar.get("c_depth") or []
        if not depths:
            return None
        inv = 0.0
        for d in depths:
            d = int(d)
            if d <= 0:
                return 0
            inv += 1.0 / d
        if inv <= 0:
            return None
        # impact fraction ~= amount_raw * sum(1/depth); quote units share
        # the 6-decimal scale of the depths in this template, but convert
        # generically through quote_scale.
        amount_raw = (impact_bps / 10000.0) / inv
        return int(amount_raw * 10 ** self.quote_scale / 1_000_000)

    # ---------- signal ----------
    def stats(self, symbol):
        closes = self.closes[symbol]
        n = len(closes)
        if n < 2 or closes[-1] <= 0:
            return None
        def ret(k):
            if n <= k:
                k = n - 1
            base = closes[-1 - k]
            return closes[-1] / base - 1.0 if base > 0 else 0.0
        rets = [math.log(closes[i] / closes[i - 1])
                for i in range(max(1, n - 24), n)
                if closes[i] > 0 and closes[i - 1] > 0]
        if rets:
            mean = sum(rets) / len(rets)
            vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
        else:
            vol = 0.02
        vol = clamp(vol, 0.002, 0.20)
        # EMA trend: fast vs slow, seeded from the available history.
        def ema(span):
            a = 2.0 / (span + 1.0)
            e = closes[0]
            for c in closes[1:]:
                e = a * c + (1.0 - a) * e
            return e
        trend = ema(6) / ema(18) - 1.0 if n >= 4 else ret(3)
        momentum = (0.35 * ret(3) + 0.30 * ret(6)
                    + 0.20 * ret(12) + 0.15 * ret(24))
        # Risk-adjusted score; a small absolute-momentum bonus keeps the
        # bot invested in a broad rally instead of hiding in cash.
        score = (momentum + 0.6 * trend) / (vol * 6.0 + 0.02) + momentum
        return {"score": score, "momentum": momentum, "trend": trend,
                "vol": vol, "ret6": ret(6)}

    def targets(self):
        """Target weights {symbol: fraction of equity} for this bar."""
        info = {}
        for s in self.symbols:
            st = self.stats(s)
            if st is not None:
                info[s] = st
        if not info:
            return {}
        history = max(len(self.closes[s]) for s in self.symbols)
        if history < 5:
            # No warm-up: start near buy-and-hold, rotate later.
            w = 0.96 / len(info)
            return {s: w for s in sorted(info)}

        ranked = sorted(info, key=lambda s: (-info[s]["score"], s))
        up = [s for s in ranked
              if info[s]["momentum"] > 0 and info[s]["trend"] > -0.004]
        breadth = len(up) / len(info)

        # Gross exposure from breadth, then the drawdown governor.
        if breadth >= 0.7:
            gross = 0.97
        elif breadth >= 0.45:
            gross = 0.88
        elif breadth >= 0.25:
            gross = 0.62
        else:
            gross = 0.38
        drawdown = 1.0 - self.equity / self.peak_equity if self.peak_equity else 0.0
        if drawdown > 0.16:
            gross = min(gross, 0.30)
        elif drawdown > 0.11:
            gross = min(gross, 0.55)
        elif drawdown > 0.07:
            gross = min(gross, 0.78)

        picks = up[:4]
        if not picks:
            # Nothing trending up: small defensive sleeve only.
            picks = [s for s in DEFENSIVE if s in info][:2] or ranked[:1]
            gross = min(gross, 0.35)
        # Inverse-vol weights tilted by score rank.
        raw = {}
        for i, s in enumerate(picks):
            raw[s] = (1.0 / (info[s]["vol"] + 0.01)) * (1.25 - 0.12 * i)
        total = sum(raw.values())
        weights = {}
        for s in picks:
            weights[s] = min(MAX_WEIGHT, gross * raw[s] / total)
        # Redistribute cap overflow once to uncapped picks.
        overflow = gross - sum(weights.values())
        if overflow > 0.005:
            room = [s for s in picks if weights[s] < MAX_WEIGHT - 1e-9]
            for s in room:
                add = min(MAX_WEIGHT - weights[s], overflow / len(room))
                weights[s] += add
        return weights

    # ---------- order construction ----------
    def slippage_bps(self, symbol):
        st = self.stats(symbol)
        vol_bps = (st["vol"] if st else 0.02) * 10000.0
        return int(clamp(140.0 + 1.6 * vol_bps, 160, 650))

    def next_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def decide(self, seq):
        if seq < self.warmup:
            return []
        equity = max(self.equity, 1)
        orders = []
        sold = set()

        # 1) Every-bar exits: stop-loss and trailing stop.
        for symbol in sorted(self.positions):
            qty, cost = self.positions[symbol]
            if qty <= 0:
                continue
            val = self.held_value(symbol)
            close = self.closes[symbol][-1] if self.closes[symbol] else 0
            peak = self.entry_peak.get(symbol, close)
            pnl = val / cost - 1.0 if cost > 0 else 0.0
            trail = close / peak - 1.0 if peak > 0 else 0.0
            if pnl <= STOP_LOSS or trail <= TRAIL_STOP:
                cap = self.depth_cap(symbol, 180)
                sell_qty = qty
                if cap is not None and 0 < cap < val:
                    sell_qty = max(1, qty * cap // val)
                orders.append({"side": "sell", "client_id": self.next_id(),
                               "symbol": symbol, "qty": str(sell_qty),
                               "max_slippage_bps": self.slippage_bps(symbol)})
                sold.add(symbol)
                # Cooldown: a stopped-out name is usually still falling;
                # block rebuys for 6 bars so the next scheduled rebalance
                # (every 4) cannot immediately re-enter the same decline
                # and pay impact/slippage twice. Other names stay eligible,
                # so trade count and rotation are unaffected.
                self.cooldown_until[symbol] = seq + 6

        # 2) Rebalance on schedule, on the first tradable bar, or when a
        #    previous sell left a large cash pile to redeploy.
        cash_frac = self.cash / equity
        tradable_index = seq - self.warmup
        scheduled = (tradable_index % REBALANCE_EVERY == 0
                     or not self.started
                     or (cash_frac > 0.18 and tradable_index > 0))
        if not scheduled:
            return orders[:16]
        self.started = True
        weights = self.targets()
        if not weights:
            return orders[:16]

        min_trade = max(40 * 10 ** self.quote_scale,
                        int(MIN_TRADE_FRAC * equity))
        # Sells first (they cannot fund buys in this same reply, so buys
        # below are limited to cash already on hand).
        for symbol in sorted(set(self.positions) | set(weights)):
            if symbol in sold:
                continue
            held = self.held_value(symbol)
            target_val = int(weights.get(symbol, 0.0) * equity)
            excess = held - target_val
            if excess > min_trade and held > 0:
                qty = self.positions[symbol][0]
                sell_qty = qty if target_val == 0 else max(
                    1, qty * excess // held)
                cap = self.depth_cap(symbol, 90)
                if cap is not None and 0 < cap < excess:
                    sell_qty = max(1, qty * cap // held)
                orders.append({"side": "sell", "client_id": self.next_id(),
                               "symbol": symbol, "qty": str(sell_qty),
                               "max_slippage_bps": self.slippage_bps(symbol)})
                sold.add(symbol)

        # Buys, best score first, bounded by cash, weight room and depth.
        cash_left = int(self.cash * 0.995)
        ranked_buys = sorted(weights, key=lambda s: (-weights[s], s))
        for symbol in ranked_buys:
            if symbol in sold or cash_left < min_trade:
                continue
            if seq < self.cooldown_until.get(symbol, -1):
                continue
            held = self.held_value(symbol)
            target_val = int(weights[symbol] * equity)
            need = target_val - held
            if need < min_trade:
                continue
            amount = min(need, cash_left)
            cap = self.depth_cap(symbol, 55)
            if cap is not None:
                if cap < min_trade:
                    continue
                amount = min(amount, cap)
            if amount < min_trade:
                continue
            orders.append({"side": "buy", "client_id": self.next_id(),
                           "symbol": symbol,
                           "notional_quote_units": str(amount),
                           "max_slippage_bps": self.slippage_bps(symbol)})
            cash_left -= amount
        return orders[:16]

    # ---------- batch handling ----------
    def on_batch(self, batch):
        for bar in batch.get("bars", []):
            symbol = bar["symbol"]
            if symbol not in self.closes:
                self.closes[symbol] = []
                self.symbols.append(symbol)
            close = int(bar["c"])
            if close <= 0:
                # A zero/negative print is corrupt data, not a -100% move:
                # skip it so it cannot poison momentum/EMA/vol, trigger a
                # spurious stop, or zero out position valuation. The last
                # good bar stays in self.latest for sizing until a valid
                # print arrives.
                continue
            self.closes[symbol].append(close)
            self.latest[symbol] = bar
            if symbol in self.positions and close > self.entry_peak.get(symbol, 0):
                self.entry_peak[symbol] = close
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.peak_equity = max(self.peak_equity, self.equity)
        self.positions = {p["symbol"]: (int(p["qty"]),
                                        int(p["cost_quote_units"]))
                          for p in account["positions"]}
        for symbol in list(self.entry_peak):
            if symbol not in self.positions:
                del self.entry_peak[symbol]
        for symbol in self.positions:
            if symbol not in self.entry_peak and self.closes.get(symbol):
                self.entry_peak[symbol] = self.closes[symbol][-1]
        return self.decide(int(batch["seq"]))


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"],
                                  "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
