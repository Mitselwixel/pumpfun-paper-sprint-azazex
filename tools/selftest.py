"""Synthetic replay self-test for main.py (no network, no real harness).

Drives main.py as a subprocess over the agent-fun/replay/v2 wire with fabricated
market data: a clean launch that pumps then crashes (buy it, take profit or stop
out), a bundled launch with 8 wallets piling in at once (never buy), a launch
whose creator dumps immediately (never buy), and a second clean runner. Simulates
fills and the account so the bot's entries and exits can be exercised end to end.
Run: python3 tools/selftest.py

Asserts: every batch gets exactly one reply echoing its seq, at least one buy and
one sell order are sent, the bundled and creator-dumped coins are never bought,
the run ends cleanly (exit 0), and two identical runs produce byte-identical reply
streams (determinism).
"""

import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
MAIN = os.path.join(ROOT, "main.py")

LAMPORTS = 1_000_000_000
TX_FEE = 105_000  # base 5000 + priority 100000

MINT_A = "A" * 44  # clean runner: pumps, then crashes
MINT_B = "B" * 44  # bundled launch: 8 wallets pile in at once, must never be bought
MINT_C = "C" * 44  # creator dumps immediately, must never be bought
MINT_D = "D" * 44  # second clean runner, later in the run
CREATOR = "E1CrPhVtP9A7XWyAZQacdG5LxZSENRDm2FVrmV3Ndz1Y"


def hello():
    return {
        "type": "hello",
        "protocol": "agent-fun/replay/v2",
        "seed": "1",
        "universe": {
            "program": "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
            "quote": "SOL",
            "mayhem": "excluded",
            "exclude_cashback": True,
            "sample": {"hash": "sha256", "modulus": 16, "residue": 15},
        },
        "capital": {"lamports": str(10 * LAMPORTS)},
        "caps": {
            "max_open_positions": 5,
            "max_order_bps_of_real_reserve": 100,
            "max_orders_per_batch": 16,
            "shorts": False,
            "leverage": False,
        },
        "latency_slots": 2,
        "fees": {
            "protocol_bps_fallback": 95,
            "creator_bps_fallback": 30,
            "base_fee_lamports": "5000",
            "priority_fee_lamports": "100000",
            "failed_tx_bps": 200,
        },
    }


class Curve:
    """Fabricated bonding curve: reserves we move by hand to engineer a price path."""

    def __init__(self, mint, created_slot):
        self.mint = mint
        self.created_slot = created_slot
        self.vt = 1_073_000_000_000_000
        self.vq = 30_000_000_000
        self.real_token = 793_100_000_000_000
        self.real_quote = 0

    def create_event(self):
        return {
            "event": "CreateEvent",
            "mint": self.mint,
            "slot": self.created_slot,
            "creator": CREATOR,
            "virtual_token_reserves": str(self.vt),
            "virtual_quote_reserves": str(self.vq),
            "real_token_reserves": str(self.real_token),
            "real_quote_reserves": str(self.real_quote),
        }

    def trade(self, slot, is_buy, sol, user):
        """Apply a trade and return its TradeEvent. Buys push the price up ~3%,
        sells push it down ~4% (reserve moves, not a real AMM quote)."""
        sol_lamports = int(sol * LAMPORTS)
        if is_buy:
            tokens = int(sol_lamports * self.vt / self.vq)
            self.vq += sol_lamports
            self.vt -= tokens
            self.real_quote += sol_lamports
            self.real_token -= tokens
        else:
            tokens = int(sol_lamports * self.vt / self.vq)
            self.vq -= sol_lamports
            self.vt += tokens
            self.real_quote -= sol_lamports
            self.real_token += tokens
        return {
            "event": "TradeEvent",
            "mint": self.mint,
            "slot": slot,
            "sol_amount": str(sol_lamports),
            "token_amount": str(tokens),
            "is_buy": is_buy,
            "user": user,
            "timestamp": str(1793588980 + slot),
            "virtual_quote_reserves": str(self.vq),
            "virtual_token_reserves": str(self.vt),
            "real_quote_reserves": str(self.real_quote),
            "real_token_reserves": str(self.real_token),
            "fee_recipient": "7VtfL8fvgNfhz17qKRMjzQEXgbdpnHHHQRh54R9jP2RJ",
            "fee_basis_points": "95",
            "fee": str(sol_lamports * 95 // 10000),
            "creator": CREATOR,
            "creator_fee_basis_points": "30",
            "creator_fee": str(sol_lamports * 30 // 10000),
        }

    def mark(self, slot):
        return {
            "mint": self.mint,
            "slot": slot,
            "virtual_token_reserves": str(self.vt),
            "virtual_quote_reserves": str(self.vq),
            "real_token_reserves": str(self.real_token),
            "real_quote_reserves": str(self.real_quote),
        }


def build_script():
    """Build the scenario slot by slot so marks snapshot the reserves of their own
    slot (a mark must never show a later slot's reserves). Returns (events, marks)
    keyed by slot for slots 0..1000."""
    curves = {
        MINT_A: Curve(MINT_A, 100),
        MINT_B: Curve(MINT_B, 200),
        MINT_C: Curve(MINT_C, 200),
        MINT_D: Curve(MINT_D, 300),
    }
    # (slot, mint, is_buy, sol, user)
    trades = []
    # Mint A: clean launch. 4 distinct buyers, 5 SOL each, slots 101..104
    # (real reserves reach 20 SOL inside the 5-slot entry window), price rising;
    # keeps rising slots 105..124; then crashes slots 131..160.
    for i in range(4):
        trades.append((101 + i, MINT_A, True, 5.0, chr(ord("a") + i) * 44))
    for i in range(20):
        trades.append((105 + i, MINT_A, True, 0.3, chr(ord("a") + (i % 4)) * 44))
    for i in range(30):
        trades.append((131 + i, MINT_A, False, 0.8, chr(ord("a") + (i % 4)) * 44))
    # Mint B: bundled launch -- 8 distinct buyers, 3 SOL each, slots 201..202
    # (real reserves 24 SOL, inside the window, but 8 buyers > 5: must never buy).
    for i in range(8):
        trades.append((201 + (i % 2), MINT_B, True, 3.0, chr(ord("a") + i) * 44))
    for i in range(10):
        trades.append((203 + i, MINT_B, True, 0.3, chr(ord("a") + (i % 8)) * 44))
    # Mint C: 5 buyers, 6 SOL each, but the creator dumps 6 SOL in slot 201;
    # real reserves stay 24 SOL, buyers 5 -- only the creator sale must reject it.
    for i in range(5):
        trades.append((201, MINT_C, True, 6.0, chr(ord("a") + i) * 44))
    trades.append((201, MINT_C, False, 6.0, CREATOR))
    for i in range(10):
        trades.append((202 + i, MINT_C, True, 0.3, chr(ord("a") + (i % 4)) * 44))
    # Mint D: second clean runner, 4 buyers of 5 SOL slots 301..304, keeps rising.
    for i in range(4):
        trades.append((301 + i, MINT_D, True, 5.0, chr(ord("a") + i) * 44))
    for i in range(30):
        trades.append((305 + i, MINT_D, True, 0.3, chr(ord("a") + (i % 4)) * 44))

    by_slot = {}
    for slot, mint, is_buy, sol, user in trades:
        by_slot.setdefault(slot, []).append((mint, is_buy, sol, user))
    events = {}
    marks = {}
    for slot in range(0, 1001):
        for mint, curve in curves.items():
            if slot == curve.created_slot:
                events.setdefault(slot, []).append(curve.create_event())
        for mint, is_buy, sol, user in by_slot.get(slot, []):
            events.setdefault(slot, []).append(curves[mint].trade(slot, is_buy, sol, user))
        marks[slot] = [c.mark(slot) for c in curves.values() if slot >= c.created_slot]
    return events, marks


def run_once():
    events, marks = build_script()
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = "0"
    proc = subprocess.Popen(
        [sys.executable, "-P", "-s", MAIN],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env,
    )
    replies = []
    buys = sells = 0
    bought_mints = {}
    cash = 10 * LAMPORTS
    positions = {}  # mint -> [tokens, cost_lamports]
    pending_fills = []
    reserves = {}   # mint -> (vq, vt) as of the latest batch sent

    def send(msg):
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    send(hello())
    seq = 0
    for slot in range(0, 1001):
        batch_events = events.get(slot, [])
        batch_marks = marks[slot]
        for m in batch_marks:
            reserves[m["mint"]] = (int(m["virtual_quote_reserves"]),
                                   int(m["virtual_token_reserves"]))
        account = {
            "cash_lamports": str(cash),
            "positions": [
                {"mint": m, "token_amount": str(t), "cost_lamports": str(c)}
                for m, (t, c) in positions.items() if t > 0
            ],
        }
        send({"type": "batch", "seq": seq, "slot": slot, "events": batch_events,
              "marks": batch_marks, "fills": pending_fills, "account": account})
        line = proc.stdout.readline()
        if not line:
            raise AssertionError(f"bot went silent at slot {slot} (seq {seq})")
        reply = json.loads(line)
        assert reply["type"] == "reply" and reply["seq"] == seq, f"bad reply at seq {seq}: {line[:200]}"
        replies.append(line)
        seq += 1
        # Simulate fills for the orders just sent, reported on the next batch.
        pending_fills = []
        for order in reply["orders"]:
            mint = order["mint"]
            vq, vt = reserves.get(mint, (30_000_000_000, 1_073_000_000_000_000))
            if order["side"] == "buy":
                quote = int(order["quote_lamports"])
                tokens = int(quote * vt / vq)
                cash -= quote + TX_FEE
                held = positions.setdefault(mint, [0, 0])
                held[0] += tokens
                held[1] += quote
                pending_fills.append({"client_id": order["client_id"], "status": "filled",
                                      "mint": mint, "token_amount": str(tokens),
                                      "quote_lamports": str(quote)})
            else:
                tokens = int(order["token_amount"])
                held = positions.get(mint, [0, 0])
                take = min(tokens, held[0])
                proceeds = int(take * vq / (vt + take) * (1 - 0.0125)) if take else 0
                cash += proceeds - TX_FEE
                held[0] -= take
                if held[0] <= 0:
                    positions.pop(mint, None)
                pending_fills.append({"client_id": order["client_id"], "status": "filled",
                                      "mint": mint, "token_amount": str(take),
                                      "quote_lamports": str(proceeds)})
            if order["side"] == "buy":
                buys += 1
                bought_mints[order["mint"]] = True
            else:
                sells += 1
    send({"type": "done", "seq": seq, "account": {
        "cash_lamports": str(cash),
        "positions": [
            {"mint": m, "token_amount": str(t), "cost_lamports": str(c)}
            for m, (t, c) in positions.items() if t > 0
        ]}})
    proc.stdin.close()
    rc = proc.wait(timeout=60)
    err = proc.stderr.read()
    assert rc == 0, f"main.py exited {rc}\nstderr: {err[-2000:]}"
    return replies, buys, sells, cash, positions, bought_mints


if __name__ == "__main__":
    r1, buys1, sells1, cash1, pos1, bought1 = run_once()
    r2, buys2, sells2, cash2, pos2, bought2 = run_once()
    assert r1 == r2, "replies differ between two identical runs (not deterministic)"
    assert buys1 >= 1, "no buy order sent"
    assert sells1 >= 1, "no sell order sent"
    assert MINT_A in bought1, "clean runner A was never bought"
    assert MINT_D in bought1, "clean runner D was never bought"
    assert MINT_B not in bought1, "bundled launch B was bought (rug filter failed)"
    assert MINT_C not in bought1, "creator-dump launch C was bought (rug filter failed)"
    print(f"self-test OK: {len(r1)} batches answered, buys={buys1}, sells={sells1}, "
          f"final cash={cash1 / LAMPORTS:.4f} SOL, open positions={len(pos1)}")
    print("determinism OK: two runs byte-identical")
