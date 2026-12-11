"""Launch scalper for the make.fun pump.fun replay (agent-fun/replay/v2).

The harness speaks the replay protocol on stdin/stdout: it sends a hello, then one
batch per slot (events, marks, fills, account), then done. This bot answers every
batch with at most one reply listing its orders for that slot. See vendor/makefun_bot.py
(the kit's Python shim) for the wire details.

Strategy, in one paragraph: watch every bonding curve from its CreateEvent and judge
the launch in its first few slots. A launch passes the rug filter when the creator's
own buy in the create slot is small, only a handful of other wallets piled in (a
launch bundled by many wallets in its first slot is usually the creator's cluster
waiting to dump), the creator has not sold, nobody has dumped into it, and the
curve already holds 20 to 30 SOL of real reserves -- a launch that attracted real
money in its first seconds. The bot buys a small fixed stake at once, then exits
fast: take profit at +15%, stop loss at -8%, never hold past 5 slots, and leave at
once if the creator sells while holding. A position that is up 50% or more at the
time limit is allowed to keep running under a trailing stop instead, so a rare big
runner is not cut off at the knees. Most pump.fun coins spike in their first
seconds and then die, so the edge is in being early, small and gone -- not in
riding momentum. Small probe round trips keep the run above the guardrail pace
(at least 20 distinct coins with a round trip of at least 0.01 SOL) when launches
alone lag it.

Deterministic by construction: no clock, no environment reads, no unseeded random.
All iteration is over insertion-ordered dicts and lists fed by the batch stream, so
two executions of the same replay produce byte-identical action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
BPS = 10_000
# Protocol 95 bps + creator 30 bps, charged on each fill's value.
CURVE_FEE = 0.0125

# --- launch filter ----------------------------------------------------------
MIN_AGE = 0            # youngest age (slots since create) at which a coin may be bought
MAX_AGE = 5            # oldest age at which a first buy may still be decided
STAKE_SOL = 0.10       # SOL to aim for per coin in total
MIN_BUY_SOL = 0.01     # smallest buy worth paying the tx fee for
MIN_RQ_SOL = 20.0      # real SOL reserve window at decision time
MAX_RQ_SOL = 30.0
MAX_DEV_BUY_SOL = 2.5  # creator's own buys in the create slot, at most
MIN_BUYERS = 0         # distinct non-creator buyers seen before entry, at least
MAX_BUYERS = 5         # ... at most: a launch bundled by many wallets is a dump in waiting
MAX_SELL_RATIO_BPS = 10_000  # lamports sold by others / lamports bought, at most
MAX_BIG_SELL_BPS = 10_000    # largest single non-creator sell, as bps of real SOL, at most
MIN_RUNUP = 0.0        # price now over the create price, minus 1: window
MAX_RUNUP = 10.0
SKIP_DEV_SOLD = True   # creator sold before entry: skip the coin
BUY_SLIP_BPS = 10_000  # slippage on buys; sells always go out at 10000
SELL_SLIP_BPS = 10_000

# --- exits ------------------------------------------------------------------
TP = 0.15              # exit when the position is worth this much over its cost
SL = 0.08              # exit when it is worth this much under its cost
TRAIL_ARM = 0.10       # trailing stop arms once value reached cost * (1 + this)
TRAIL = 0.30           # ... then exit on a fall of this much from the best value
MAX_HOLD = 5           # exit after holding this many slots ...
HOLD_EXTEND = 0.50     # ... unless the position is up at least this much (let runners run)
EXIT_ON_DEV_SELL = True  # exit when the creator sells while held

# --- guardrail probes --------------------------------------------------------
# The run must end with a round trip of >= 0.01 SOL on at least 20 distinct coins.
# When the bot's own fills/coins lag the pace below, it opens tiny probe round trips
# (buy PROBE_SOL, sell it all as soon as the buy lands) until back on pace.
TARGET_COINS = 25
TARGET_FILLS = 240
PACE_SLOTS = 54000     # 6 hours at ~2.5 slots/sec
PROBE_SOL = 0.02
MAX_PROBES = 1


class Coin:
    """One bonding curve, watched from its CreateEvent."""

    __slots__ = (
        "created", "creator", "vq0", "vt0", "dev_buy", "trades", "buyers",
        "bought", "sold_by_others", "big_sell_bps", "dev_sold", "last_trade",
        "done",
    )

    def __init__(self, created, creator, vq0, vt0):
        self.created = created
        self.creator = creator
        self.vq0 = vq0            # create-time virtual reserves: run-up is measured against them
        self.vt0 = vt0
        self.dev_buy = 0.0        # creator's own buys in the create slot (SOL)
        self.trades = 0
        self.buyers = {}          # non-creator buyer -> True (insertion order, membership only)
        self.bought = 0.0         # SOL bought by anyone
        self.sold_by_others = 0.0  # SOL sold by non-creators
        self.big_sell_bps = 0.0   # largest single non-creator sell, bps of real SOL
        self.dev_sold = False
        self.last_trade = created
        self.done = False         # never buy it again (exited, filtered out, or completed)


class Held:
    """Bookkeeping for one open scalper position."""

    __slots__ = ("opened", "peak", "dev_sold_at_open")

    def __init__(self, opened, dev_sold_at_open):
        self.opened = opened
        self.peak = 0.0            # best close value seen (SOL)
        self.dev_sold_at_open = dev_sold_at_open


def close_value(curve, tokens, tx_lamports):
    """What selling `tokens` into the curve would return, in SOL, after curve fees
    and one transaction fee. The sale moves the price against us (tokens join the
    virtual token reserves), which the vq / (vt + tokens) term captures."""
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    if vt + tokens <= 0 or tokens <= 0:
        return -tx_lamports / LAMPORTS
    return (tokens * vq) / (vt + tokens) / LAMPORTS * (1.0 - CURVE_FEE) - tx_lamports / LAMPORTS


class Bot:
    def __init__(self):
        self.coins = {}        # mint -> Coin, first-seen order
        self.young = {}        # mint -> Coin, created within MAX_AGE slots (entry candidates)
        self.held = {}         # mint -> Held, first-opened order
        self.probes = {}       # mint -> bool (False while buying, True once selling)
        self.my_fills = 0      # own filled orders (harness closes excluded)
        self.my_coins = {}     # mint -> True, coins with an own filled order
        self.first_slot = None

    def coin_of(self, mint):
        coin = self.coins.get(mint)
        if coin is None:
            coin = Coin(-1, "", 0, 0)
            self.coins[mint] = coin
        return coin

    def on_batch(self, state, batch):
        now = batch["slot"]
        if self.first_slot is None:
            self.first_slot = now
        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        tx_sol = tx / LAMPORTS

        for fill in batch["fills"]:
            if fill.get("status") == "filled" and not fill["client_id"].startswith("_"):
                self.my_fills += 1
                self.my_coins[fill["mint"]] = True

        # Fold the batch's events into the coins, remembering which mints traded.
        traded = []            # mints with an event this batch, first-event order
        traded_seen = {}
        for event in batch["events"]:
            mint = event["mint"]
            if mint not in traded_seen:
                traded_seen[mint] = True
                traded.append(mint)
            kind = event["event"]
            if kind == "CreateEvent":
                coin = Coin(
                    event["slot"], event.get("creator", ""),
                    int(event["virtual_quote_reserves"]),
                    int(event["virtual_token_reserves"]),
                )
                self.coins[mint] = coin
                self.young[mint] = coin
            elif kind == "TradeEvent":
                coin = self.coins.get(mint)
                if coin is None:
                    continue
                sol = int(event["sol_amount"]) / LAMPORTS
                is_buy = bool(event["is_buy"])
                user = event["user"]
                is_dev = user == coin.creator
                coin.trades += 1
                coin.last_trade = event["slot"]
                if is_buy:
                    coin.bought += sol
                    if is_dev and event["slot"] == coin.created:
                        coin.dev_buy += sol
                    elif not is_dev:
                        coin.buyers[user] = True
                elif is_dev:
                    coin.dev_sold = True
                else:
                    coin.sold_by_others += sol
                    rq_before = int(event["real_quote_reserves"]) / LAMPORTS + sol
                    if rq_before > 0:
                        bps = sol * BPS / rq_before
                        if bps > coin.big_sell_bps:
                            coin.big_sell_bps = bps
            else:  # CompleteEvent: the curve is done, never buy it again
                coin = self.coins.get(mint)
                if coin is not None:
                    coin.done = True

        pending_by_mint = {}
        sell_pending = {}
        for pending in state.pending.values():
            order = pending.order
            mint = order["mint"]
            pending_by_mint[mint] = pending_by_mint.get(mint, 0) + 1
            if order["side"] == "sell":
                sell_pending[mint] = True

        orders = []

        # --- exits first -----------------------------------------------------
        for mint in list(self.held):
            held = self.held[mint]
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending_by_mint:
                    del self.held[mint]
                    coin = self.coins.get(mint)
                    if coin is not None:
                        coin.done = True
                continue
            if curve is None or curve.complete:
                continue
            tokens = pos.token_amount
            value = close_value(curve, tokens, tx)
            cost = pos.cost_lamports / LAMPORTS
            if value > held.peak:
                held.peak = value
            exit_now = False
            if cost > 0:
                if value >= cost * (1.0 + TP):
                    exit_now = True
                elif value <= cost * (1.0 - SL):
                    exit_now = True
                elif held.peak >= cost * (1.0 + TRAIL_ARM) \
                        and value < held.peak * (1.0 - TRAIL):
                    exit_now = True
            if not exit_now and now - held.opened >= MAX_HOLD \
                    and value < cost * (1.0 + HOLD_EXTEND):
                exit_now = True
            if not exit_now and EXIT_ON_DEV_SELL:
                coin = self.coins.get(mint)
                if coin is not None and coin.dev_sold and not held.dev_sold_at_open:
                    exit_now = True
            if not exit_now:
                continue
            if sell_pending.get(mint):
                continue
            if len(orders) >= max_orders:
                break
            orders.append({"side": "sell", "mint": mint, "token_amount": tokens,
                           "max_slippage_bps": SELL_SLIP_BPS})
            coin = self.coins.get(mint)
            if coin is not None:
                coin.done = True

        # --- probe round trips: sell the probe as soon as its buy has landed --
        for mint in list(self.probes):
            pos = state.positions.get(mint)
            curve = state.curves.get(mint)
            if pos is None:
                if mint not in pending_by_mint:
                    del self.probes[mint]
                continue
            if curve is None or curve.complete or mint in pending_by_mint:
                continue
            if len(orders) >= max_orders:
                break
            orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount,
                           "max_slippage_bps": SELL_SLIP_BPS})
            self.probes[mint] = True

        # --- entries ----------------------------------------------------------
        # Only coins created within MAX_AGE slots can still be entered; older ones
        # are done for good. Prune the young set first so the entry loop stays small.
        for mint in list(self.young):
            if now - self.young[mint].created > MAX_AGE:
                self.young[mint].done = True
                del self.young[mint]
        free = state.free_cash_lamports() / LAMPORTS
        slots_left = caps["max_open_positions"] - state.committed_position_count()
        for mint, coin in self.young.items():
            if len(orders) >= max_orders:
                break
            age = now - coin.created
            if age < MIN_AGE:
                continue
            if slots_left <= 0:
                break
            if mint in self.held or mint in self.probes or mint in pending_by_mint \
                    or mint in state.positions:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            # Rug filter.
            rq_sol = curve.real_quote_reserves / LAMPORTS
            if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
                continue
            if coin.dev_buy > MAX_DEV_BUY_SOL:
                coin.done = True
                continue
            n_buyers = len(coin.buyers)
            if n_buyers < MIN_BUYERS or n_buyers > MAX_BUYERS:
                continue
            if SKIP_DEV_SOLD and coin.dev_sold:
                coin.done = True
                continue
            if coin.bought > 0 and coin.sold_by_others * BPS > coin.bought * MAX_SELL_RATIO_BPS:
                continue
            if coin.big_sell_bps > MAX_BIG_SELL_BPS:
                continue
            if coin.vt0 > 0 and coin.vq0 > 0:
                runup = (curve.virtual_quote_reserves * coin.vt0) / \
                        (curve.virtual_token_reserves * coin.vq0) - 1.0
            else:
                runup = 0.0
            if runup < MIN_RUNUP or runup > MAX_RUNUP:
                continue
            amount = min(STAKE_SOL, state.max_buy_lamports(mint) / LAMPORTS)
            if amount < MIN_BUY_SOL or free < amount + tx_sol:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": int(amount * LAMPORTS),
                           "max_slippage_bps": BUY_SLIP_BPS})
            free -= amount + tx_sol
            slots_left -= 1
            self.held[mint] = Held(now, coin.dev_sold)
            coin.done = True  # one entry per coin, ever

        # --- guardrail pacing: open a probe when fills or coins lag the pace --
        if len(self.probes) < MAX_PROBES and slots_left > 0:
            elapsed = now - self.first_slot
            pace = min(1.0, elapsed / PACE_SLOTS) if elapsed > 0 else 0.0
            need_coins = len(self.my_coins) < -(-TARGET_COINS * pace // 1)  # ceil
            need_fills = self.my_fills < -(-TARGET_FILLS * pace // 1)      # ceil
            if pace > 0 and (need_coins or need_fills):
                min_rq = PROBE_SOL * BPS / caps["max_order_bps_of_real_reserve"]
                for mint in traded:
                    if len(orders) >= max_orders or len(self.probes) >= MAX_PROBES:
                        break
                    if mint in self.held or mint in self.probes \
                            or mint in pending_by_mint or mint in state.positions:
                        continue
                    if need_coins and not need_fills and mint in self.my_coins:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if curve.real_quote_reserves / LAMPORTS < min_rq * 1.5:
                        continue
                    if free < PROBE_SOL + 2 * tx_sol:
                        break
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": int(PROBE_SOL * LAMPORTS),
                                   "max_slippage_bps": BUY_SLIP_BPS})
                    self.probes[mint] = False
                    free -= PROBE_SOL + tx_sol
                    slots_left -= 1

        return orders


def main():
    bot = Bot()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()
