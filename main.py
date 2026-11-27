#!/usr/bin/env python3
"""Momentum breakout paper bot for the pump.fun replay sprint.

Strategy, in one paragraph: watch every new bonding curve from its
CreateEvent, and buy the coins that are still rising on their 20th
trade — price up at least 15% on both the 10th trade and creation,
with buys dominating recent volume.  The first pump is usually the
creator buying and selling back, so a coin still rising at trade 20
has buyers beyond the creator.  The trigger is judged per trade, as
each trade arrives, so an entry is never priced at the top of a
batch's move, and a buy is never retried after the price runs away.
Size is capped by the harness (1% of real reserves per batch), so
entries scale in over a few batches up to a fixed target stake, but
only while the price stays near the entry price.  Every position is
then managed by three hard rules: a stop loss at 80% of cost, a
trailing exit once a position has run 35% up (sell if it gives back
18% from its peak), and a time exit that frees the slot when a coin
goes nowhere.  At most five positions are open at once, and a coin is
never bought twice, so the bot keeps rotating through fresh coins
across the 24 hour window.

Protocol: agent-fun/replay/v2, newline-delimited JSON on stdin/stdout.
The grader runs ``python3 -P -s main.py`` with ``PYTHONHASHSEED=0`` and
executes the entry twice; the two action logs must match byte for byte.
This file is therefore fully deterministic: no clock, no environment,
no unseeded randomness, no floats in any decision (all price and
proceeds comparisons are integer cross-multiplications), and every
iteration follows insertion order only.
"""

import json
import re
import sys

PROTOCOL = "agent-fun/replay/v2"
MAX_HARNESS_LINE_BYTES = 1_048_576
MAX_BOT_LINE_BYTES = 65_536
LAMPORTS_PER_SOL = 1_000_000_000

# --- Strategy parameters (lamports unless noted) ---------------------------
# Entry: sustained rise, not the first pump. A coin triggers only on its
# 20th trade, when its price is at least 15% above both its 10th-trade
# price and its create price, with buys dominating recent volume. The
# first pump is usually the creator buying and selling back; a coin
# still rising at trade 20 has buyers beyond the creator.
ENTRY_TRADE = 20              # the trade on which the entry is judged
ENTRY_SUSTAIN_NUM = 115       # price >= 115/100 of the 10th-trade price
ENTRY_SUSTAIN_DEN = 100
ENTRY_MIN_CREATE_NUM = 115    # ... and >= 115/100 of the create price
ENTRY_MIN_CREATE_DEN = 100
ENTRY_BUY_SHARE_NUM = 3       # buys must be >= 3/5 of recent volume
ENTRY_BUY_SHARE_DEN = 5
ENTRY_MAX_MULT_NUM = 3          # never buy once the price is past 3x
ENTRY_MAX_MULT_DEN = 1          # create: the move has run away already
ENTRY_WINDOW_TRADES = 10      # trades the buy-share window looks back over
ENTRY_MIN_CAP = 20_000_000    # 0.02 SOL: smallest first buy worth sending
TARGET_LAMPORTS = 300_000_000  # 0.30 SOL: target stake per coin
SCALE_IN_MIN_CAP = 10_000_000  # 0.01 SOL: smallest top-up worth sending
SCALE_IN_WINDOW_SLOTS = 900   # top-ups only this soon after the first buy
# Top-ups only while the price is still near the entry price (a band
# around it): adding size while the price runs away only lifts the
# blended cost toward the top, which is what the first version did.
SCALE_IN_LOW_NUM = 9           # lower edge: price >= 9/10 of entry
SCALE_IN_LOW_DEN = 10
SCALE_IN_HIGH_NUM = 11         # upper edge: price <= 11/10 of entry
SCALE_IN_HIGH_DEN = 10
STOP_NUM = 4                  # hard stop: sell when proceeds <= 4/5 of cost
STOP_DEN = 5
TRAIL_PEAK_NUM = 135          # trailing arm: proceeds reached 135/100 of cost
TRAIL_PEAK_DEN = 100
TRAIL_DROP_NUM = 82           # ... then fell to 82/100 of that peak
TRAIL_DROP_DEN = 100
TIME_EXIT_SLOTS = 1500        # a position that never runs up is freed
TIME_EXIT_PEAK_NUM = 135      # ... once it has been held this long without
TIME_EXIT_PEAK_DEN = 100      # its peak proceeds reaching 135/100 of cost
CANDIDATE_MAX_AGE_SLOTS = 3600  # coins older than this never trigger
MAX_BUY_ATTEMPTS = 3          # rejected/failed buys retried this often
MAX_SLIPPAGE_BPS = 500        # 5%: buys filling worse than this are refused
# Exits must execute: a stop loss refused for slippage leaves the bot
# holding a falling coin, so sells take the widest slippage allowed.
SELL_SLIPPAGE_BPS = 10_000
CASH_BUFFER = 50_000_000      # 0.05 SOL kept back for future tx fees

_MINT_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")
_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9-][A-Za-z0-9_-]{0,63}")
_U64_RE = re.compile(r"0|[1-9][0-9]{0,19}")
U64_MAX = 2**64 - 1


class ProtocolError(Exception):
    """The harness sent something this bot cannot follow."""


class OrderError(Exception):
    """The bot tried to send something the harness would refuse."""


def ceil_div(a, b):
    """Ceiling division for non-negative ints."""
    return -(-a // b)


def sell_quote_out(tokens, vq, vt):
    """Quote a sell of ``tokens`` returns before fees (constant product)."""
    return (tokens * vq) // (vt + tokens)


class Coin:
    """One bonding curve, tracked from its CreateEvent."""

    __slots__ = (
        "mint", "created_slot", "create_vq", "create_vt", "trades",
        "buy_vol", "sell_vol", "recent", "last_vq", "last_vt",
        "fee_bps", "creator_bps", "trigger", "px10_vq", "px10_vt",
    )

    def __init__(self, mint, slot, vq, vt):
        self.mint = mint
        self.created_slot = slot
        self.create_vq = vq
        self.create_vt = vt
        self.trades = 0
        self.buy_vol = 0
        self.sell_vol = 0
        # Last few trades as (is_buy, sol_amount), oldest first.
        self.recent = []
        self.last_vq = vq
        self.last_vt = vt
        # Fee bps from the mint's latest TradeEvent; None until one is seen.
        self.fee_bps = None
        self.creator_bps = None
        # Entry trigger, set by the first trade that meets the entry
        # conditions: (mult_num, mult_den, real_quote_reserves, slot).
        # It is recorded per trade, as the trade arrives: judging the
        # trigger after a whole batch has been applied would price the
        # entry at the batch's last trade, which is the top of the move.
        self.trigger = None
        # Reserves at the 10th trade: the sustained-rise entry compares
        # the 20th-trade price against this.
        self.px10_vq = None
        self.px10_vt = None

    def note_trade(self, is_buy, sol_amount, vq, vt, fee_bps=None, creator_bps=None):
        self.trades += 1
        if is_buy:
            self.buy_vol += sol_amount
        else:
            self.sell_vol += sol_amount
        self.recent.append((is_buy, sol_amount))
        if len(self.recent) > ENTRY_WINDOW_TRADES:
            self.recent.pop(0)
        self.last_vq = vq
        self.last_vt = vt
        if self.trades == 10:
            self.px10_vq = vq
            self.px10_vt = vt
        if fee_bps is not None:
            self.fee_bps = fee_bps
        if creator_bps is not None:
            self.creator_bps = creator_bps

    def price_multiple_num_den(self):
        """Current price over create price, as (numerator, denominator)."""
        return self.last_vq * self.create_vt, self.last_vt * self.create_vq

    def recent_buy_share_num_den(self):
        """Buy share of the recent window's volume, as (num, den)."""
        buy = 0
        total = 0
        for is_buy, amount in self.recent:
            total += amount
            if is_buy:
                buy += amount
        return buy, total


class Position:
    """One open position, with the cost basis tracked from its fills."""

    __slots__ = (
        "mint", "tokens", "cost", "bought", "first_buy_slot",
        "peak_proceeds", "buy_fills",
    )

    def __init__(self, mint, tokens, cost, slot):
        self.mint = mint
        self.tokens = tokens
        # Lamports spent: buy fills' quote plus their tx fees.
        self.cost = cost
        self.bought = cost
        self.first_buy_slot = slot
        self.peak_proceeds = 0
        self.buy_fills = 0


class Bot:
    """Protocol state plus strategy state, kept current per batch."""

    def __init__(self, hello):
        self.hello = hello
        self.caps = hello["caps"]
        self.fees = hello["fees"]
        self.tx_fee = int(self.fees["base_fee_lamports"]) + int(
            self.fees["priority_fee_lamports"]
        )
        self.cash = int(hello["capital"]["lamports"])
        self.slot = -1
        self.seq = -1
        # Curves by mint, insertion order: [vq, vt, rq, rt, slot, complete].
        self.curves = {}
        # Coins by mint, insertion order.
        self.coins = {}
        # Open positions by mint, insertion order.
        self.positions = {}
        # Orders sent and not yet reported, by client_id, send order.
        self.pending = {}
        self._used_ids = set()
        self._next_id = 1
        # Mints already decided (bought, sold, skipped, stale), by mint.
        self.decided = {}
        # Rejected/failed buy attempts per mint.
        self.buy_attempts = {}
        # Entry triggers that fired while applying this batch's events,
        # in firing order; decide() acts on them.
        self.new_triggers = []
        # Counters for the stderr summary at done.
        self.buys = 0
        self.sells = 0
        self.realized = 0

    # --- protocol helpers -------------------------------------------------

    def client_id(self):
        while True:
            cid = "o%d" % self._next_id
            self._next_id += 1
            if cid not in self._used_ids:
                self._used_ids.add(cid)
                return cid

    def max_buy_lamports(self, mint):
        curve = self.curves.get(mint)
        if curve is None or curve[5]:
            return 0
        return curve[2] * self.caps["max_order_bps_of_real_reserve"] // 10_000

    def committed_position_count(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def free_cash_lamports(self):
        free = self.cash
        for order in self.pending.values():
            free -= self.tx_fee
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def sell_proceeds(self, mint, tokens):
        """Lamports a sell of ``tokens`` would net now, fees included.

        Fee bps follow the mint's latest TradeEvent, as the harness
        prices the fill; before any trade is seen, the hello fallbacks
        apply.
        """
        curve = self.curves.get(mint)
        if curve is None or curve[5]:
            return 0
        vq, vt = curve[0], curve[1]
        if vq <= 0 or vt <= 0 or tokens <= 0:
            return 0
        quote = sell_quote_out(tokens, vq, vt)
        if quote <= 0:
            return 0
        coin = self.coins.get(mint)
        fee_bps = (
            coin.fee_bps
            if coin is not None and coin.fee_bps is not None
            else int(self.fees["protocol_bps_fallback"])
        )
        creator_bps = (
            coin.creator_bps
            if coin is not None and coin.creator_bps is not None
            else int(self.fees["creator_bps_fallback"])
        )
        fee = ceil_div(quote * fee_bps, 10_000) + ceil_div(
            quote * creator_bps, 10_000
        )
        proceeds = quote - fee - self.tx_fee
        return proceeds if proceeds > 0 else 0

    # --- batch application -------------------------------------------------

    def apply_fills(self, batch):
        for fill in batch["fills"]:
            cid = fill["client_id"]
            order = self.pending.pop(cid, None)
            status = fill["status"]
            mint = fill["mint"]
            if cid.startswith("_"):
                # A harness close (complete / flatten / write-off).
                self.positions.pop(mint, None)
                self.decided[mint] = "closed"
                continue
            if order is None:
                continue
            if order["side"] == "buy":
                if status == "filled":
                    quote = int(fill["quote_lamports"])
                    tx = int(fill["tx_fee_lamports"])
                    pos = self.positions.get(mint)
                    if pos is None:
                        pos = Position(mint, 0, 0, fill["slot"])
                        self.positions[mint] = pos
                    pos.cost += quote + tx
                    pos.bought += quote
                    pos.buy_fills += 1
                    if pos.buy_fills == 1:
                        pos.first_buy_slot = fill["slot"]
                    self.buys += 1
                    self.decided[mint] = "bought"
                else:
                    # Not filled. A buy refused because the price ran
                    # away (max_slippage) must not be chased: retrying
                    # it re-enters at the pumped price, which is how the
                    # first version bought tops. Only a seeded tx failure
                    # or a briefly-full position book is worth retrying.
                    reason = fill.get("reason")
                    if status == "failed" or reason == "max_open_positions":
                        attempts = self.buy_attempts.get(mint, 0) + 1
                        self.buy_attempts[mint] = attempts
                        if attempts >= MAX_BUY_ATTEMPTS:
                            self.decided[mint] = "buy_failed"
                    else:
                        self.decided[mint] = "buy_rejected"
            else:  # sell
                if status == "filled":
                    pos = self.positions.pop(mint, None)
                    if pos is not None:
                        self.realized += int(fill["quote_lamports"]) - pos.cost
                    self.sells += 1
                    self.decided[mint] = "sold"
                # A rejected/failed sell leaves the position open; the
                # exit rule fires again on the next batch.

    def apply_account(self, account):
        self.cash = int(account["cash_lamports"])
        seen = set()
        for entry in account["positions"]:
            tokens = int(entry["token_amount"])
            if tokens <= 0:
                continue
            mint = entry["mint"]
            seen.add(mint)
            pos = self.positions.get(mint)
            if pos is None:
                # A position the fills did not account for (defensive).
                self.positions[mint] = Position(
                    mint, tokens, int(entry["cost_lamports"]), self.slot
                )
            else:
                pos.tokens = tokens
        for mint in list(self.positions):
            if mint not in seen:
                # No longer held (closed by the harness between batches).
                self.positions.pop(mint, None)
                if mint not in self.decided:
                    self.decided[mint] = "closed"

    def apply_marks(self, batch):
        for mark in batch["marks"]:
            mint = mark["mint"]
            slot = mark["slot"]
            curve = self.curves.get(mint)
            if curve is not None and slot < curve[4]:
                continue
            self.curves[mint] = [
                int(mark["virtual_quote_reserves"]),
                int(mark["virtual_token_reserves"]),
                int(mark["real_quote_reserves"]),
                int(mark["real_token_reserves"]),
                slot,
                False if curve is None else curve[5],
            ]

    def apply_events(self, batch):
        self.new_triggers = []
        for event in batch["events"]:
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                vq = int(event["virtual_quote_reserves"])
                vt = int(event["virtual_token_reserves"])
                # A CreateEvent carries no real_quote_reserves: nothing
                # has been bought yet, so the real quote reserve is 0.
                self.curves[mint] = [
                    vq, vt, 0,
                    int(event["real_token_reserves"]), event["slot"], False,
                ]
                if mint not in self.coins:
                    self.coins[mint] = Coin(mint, event["slot"], vq, vt)
            elif kind == "TradeEvent":
                vq = int(event["virtual_quote_reserves"])
                vt = int(event["virtual_token_reserves"])
                curve = self.curves.get(mint)
                if curve is None:
                    self.curves[mint] = [
                        vq, vt, int(event["real_quote_reserves"]),
                        int(event["real_token_reserves"]), event["slot"], False,
                    ]
                else:
                    curve[0] = vq
                    curve[1] = vt
                    curve[2] = int(event["real_quote_reserves"])
                    curve[3] = int(event["real_token_reserves"])
                    curve[4] = event["slot"]
                coin = self.coins.get(mint)
                if coin is None:
                    coin = Coin(mint, event["slot"], vq, vt)
                    self.coins[mint] = coin
                coin.note_trade(
                    event["is_buy"], int(event["sol_amount"]), vq, vt,
                    int(event["fee_basis_points"]),
                    int(event["creator_fee_basis_points"]),
                )
                # Judge the entry trigger on this trade, as it arrives:
                # waiting until the batch is fully applied would price
                # the entry at the batch's last trade instead. The entry
                # is judged once, on the 20th trade: the price must be
                # up 15% on both the 10th trade and creation, with buys
                # dominating recent volume.
                if (
                    coin.trigger is None
                    and mint not in self.decided
                    and mint not in self.positions
                    and coin.trades == ENTRY_TRADE
                    and coin.px10_vq is not None
                    and event["slot"] - coin.created_slot <= CANDIDATE_MAX_AGE_SLOTS
                ):
                    sustained = (
                        vq * coin.px10_vt * ENTRY_SUSTAIN_DEN
                        >= vt * coin.px10_vq * ENTRY_SUSTAIN_NUM
                    )
                    above_create = (
                        vq * coin.create_vt * ENTRY_MIN_CREATE_DEN
                        >= vt * coin.create_vq * ENTRY_MIN_CREATE_NUM
                    )
                    buy_num, buy_den = coin.recent_buy_share_num_den()
                    buys_dominate = (
                        buy_den > 0
                        and buy_num * ENTRY_BUY_SHARE_DEN
                        >= buy_den * ENTRY_BUY_SHARE_NUM
                    )
                    if sustained and above_create and buys_dominate:
                        coin.trigger = (
                            vq, vt,
                            int(event["real_quote_reserves"]),
                            event["slot"],
                        )
                        self.new_triggers.append((mint, coin.trigger))
                    else:
                        self.decided[mint] = "no_momentum"
            else:  # CompleteEvent
                curve = self.curves.get(mint)
                if curve is None:
                    self.curves[mint] = [0, 0, 0, 0, event["slot"], True]
                else:
                    curve[5] = True

    # --- strategy -----------------------------------------------------------

    def decide(self, batch):
        orders = []
        free = self.free_cash_lamports()
        slots_left = self.caps["max_open_positions"] - self.committed_position_count()
        max_orders = self.caps["max_orders_per_batch"]

        def spend(amount):
            nonlocal free
            free -= amount + self.tx_fee

        def ordered_in_reply(mint, side):
            # Orders appended in this reply are not in self.pending yet
            # (record_orders runs after decide returns), so a second
            # check for the same mint in the same reply must look here
            # or the bot sends the same buy once per event in the batch.
            for order in orders:
                if order["mint"] == mint and order["side"] == side:
                    return True
            return False

        # 1. Exits first: they free position slots for fresh entries.
        for mint, pos in list(self.positions.items()):
            if len(orders) >= max_orders:
                break
            if self._sell_pending(mint) or ordered_in_reply(mint, "sell"):
                continue
            proceeds = self.sell_proceeds(mint, pos.tokens)
            if proceeds <= 0 or pos.cost <= 0:
                continue
            if proceeds > pos.peak_proceeds:
                pos.peak_proceeds = proceeds
            sell = False
            if proceeds * STOP_DEN <= pos.cost * STOP_NUM:
                sell = True  # hard stop
            elif (
                pos.peak_proceeds * TRAIL_PEAK_DEN >= pos.cost * TRAIL_PEAK_NUM
                and proceeds * TRAIL_DROP_DEN <= pos.peak_proceeds * TRAIL_DROP_NUM
            ):
                sell = True  # trailing exit
            elif (
                self.slot - pos.first_buy_slot > TIME_EXIT_SLOTS
                and pos.peak_proceeds * TIME_EXIT_PEAK_DEN
                < pos.cost * TIME_EXIT_PEAK_NUM
            ):
                sell = True  # never ran up: free the slot for fresh coins
            if sell:
                orders.append({
                    "side": "sell",
                    "client_id": self.client_id(),
                    "mint": mint,
                    "token_amount": str(pos.tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
                spend(0)

        # 2. Top-ups on open positions still running up.
        for mint, pos in list(self.positions.items()):
            if len(orders) >= max_orders:
                break
            if pos.bought >= TARGET_LAMPORTS:
                continue
            if (
                self._buy_pending(mint)
                or self._sell_pending(mint)
                or ordered_in_reply(mint, "buy")
                or ordered_in_reply(mint, "sell")
            ):
                continue
            if self.slot - pos.first_buy_slot > SCALE_IN_WINDOW_SLOTS:
                continue
            coin = self.coins.get(mint)
            if coin is None:
                continue
            # Only add while the price is still near the entry price:
            # entry price is cost/tokens, current price is last_vq/last_vt.
            if pos.tokens <= 0 or pos.cost <= 0:
                continue
            near_low = (
                coin.last_vq * pos.tokens * SCALE_IN_LOW_DEN
                >= coin.last_vt * pos.cost * SCALE_IN_LOW_NUM
            )
            near_high = (
                coin.last_vq * pos.tokens * SCALE_IN_HIGH_DEN
                <= coin.last_vt * pos.cost * SCALE_IN_HIGH_NUM
            )
            if not (near_low and near_high):
                continue
            cap = self.max_buy_lamports(mint)
            if cap < SCALE_IN_MIN_CAP:
                continue
            amount = min(cap, TARGET_LAMPORTS - pos.bought, free - CASH_BUFFER)
            if amount < SCALE_IN_MIN_CAP:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.client_id(),
                "mint": mint,
                "quote_lamports": str(amount),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            spend(amount)

        # 3. Fresh entries, in the order their triggers fired this batch.
        for mint, trigger in self.new_triggers:
            if len(orders) >= max_orders or slots_left <= 0:
                break
            if mint in self.decided or mint in self.positions:
                continue
            if self._buy_pending(mint) or ordered_in_reply(mint, "buy"):
                continue
            coin = self.coins.get(mint)
            if coin is None:
                continue
            # Do not chase a move that ran away inside the batch, and do
            # not enter a trigger whose price has already faded below
            # the entry floor by decision time.
            mult_num, mult_den = coin.price_multiple_num_den()
            if (
                mult_num * ENTRY_MAX_MULT_DEN
                > mult_den * ENTRY_MAX_MULT_NUM
                or mult_num * ENTRY_MIN_CREATE_DEN
                < mult_den * ENTRY_MIN_CREATE_NUM
            ):
                self.decided[mint] = "ran_away"
                continue
            trigger_cap = trigger[2] * self.caps["max_order_bps_of_real_reserve"] // 10_000
            cap = min(self.max_buy_lamports(mint), trigger_cap)
            if cap < ENTRY_MIN_CAP:
                continue
            amount = min(cap, TARGET_LAMPORTS, free - CASH_BUFFER)
            if amount < ENTRY_MIN_CAP:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.client_id(),
                "mint": mint,
                "quote_lamports": str(amount),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            spend(amount)
            slots_left -= 1

        return orders

    def _sell_pending(self, mint):
        for order in self.pending.values():
            if order["mint"] == mint and order["side"] == "sell":
                return True
        return False

    def _buy_pending(self, mint):
        for order in self.pending.values():
            if order["mint"] == mint and order["side"] == "buy":
                return True
        return False

    # --- wire ---------------------------------------------------------------

    def validate_orders(self, orders):
        cap = self.caps["max_orders_per_batch"]
        if len(orders) > cap:
            raise OrderError(
                "batch %d: %d orders over max_orders_per_batch (%d)"
                % (self.seq, len(orders), cap)
            )
        for i, order in enumerate(orders):
            where = "batch %d order %d" % (self.seq, i)
            if not isinstance(order, dict):
                raise OrderError("%s: expected a dict" % where)
            side = order.get("side")
            if side not in ("buy", "sell"):
                raise OrderError("%s: bad side %r" % (where, side))
            allowed = (
                ("side", "client_id", "mint", "quote_lamports", "max_slippage_bps")
                if side == "buy"
                else ("side", "client_id", "mint", "token_amount", "max_slippage_bps")
            )
            for key in order:
                if key not in allowed:
                    raise OrderError("%s: unknown key %r" % (where, key))
            mint = order.get("mint")
            if not isinstance(mint, str) or not _MINT_RE.fullmatch(mint):
                raise OrderError("%s: bad mint %r" % (where, mint))
            amount_key = "quote_lamports" if side == "buy" else "token_amount"
            amount = order.get(amount_key)
            if not isinstance(amount, str) or not _U64_RE.fullmatch(amount):
                raise OrderError("%s: bad %s %r" % (where, amount_key, amount))
            if int(amount) > U64_MAX:
                raise OrderError("%s: %s over u64" % (where, amount_key))
            bps = order.get("max_slippage_bps")
            if type(bps) is not int or not 0 <= bps <= 10_000:
                raise OrderError("%s: bad max_slippage_bps %r" % (where, bps))
            cid = order.get("client_id")
            if not isinstance(cid, str) or not _CLIENT_ID_RE.fullmatch(cid):
                raise OrderError("%s: bad client_id %r" % (where, cid))

    def record_orders(self, orders):
        for order in orders:
            self.pending[order["client_id"]] = order


def encode_reply(seq, orders):
    return json.dumps(
        {"type": "reply", "seq": seq, "orders": orders},
        separators=(",", ":"), ensure_ascii=False,
    )


def run():
    bot = None
    batches = 0
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        if len(line) > MAX_HARNESS_LINE_BYTES + 1:
            raise ProtocolError("input line over %d bytes" % MAX_HARNESS_LINE_BYTES)
        try:
            msg = json.loads(line.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise ProtocolError("input line is not JSON") from None
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if bot is not None:
                raise ProtocolError("a second hello")
            if msg.get("protocol") != PROTOCOL:
                raise ProtocolError("harness speaks %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                raise ProtocolError("a batch before hello")
            bot.seq = msg["seq"]
            bot.slot = msg["slot"]
            bot.apply_fills(msg)
            bot.apply_account(msg["account"])
            bot.apply_marks(msg)
            bot.apply_events(msg)
            orders = bot.decide(msg)
            bot.validate_orders(orders)
            text = encode_reply(msg["seq"], orders)
            if len(text.encode("utf-8")) > MAX_BOT_LINE_BYTES:
                raise OrderError("reply over %d bytes" % MAX_BOT_LINE_BYTES)
            bot.record_orders(orders)
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
            batches += 1
        elif kind == "done":
            if bot is None:
                raise ProtocolError("done before hello")
            bot.apply_account(msg["account"])
            cash = bot.cash
            start = int(bot.hello["capital"]["lamports"])
            sys.stderr.write(
                "done: batches=%d buys=%d sells=%d realized_lamports=%d "
                "final_cash_lamports=%d net_lamports=%d\n"
                % (batches, bot.buys, bot.sells, bot.realized, cash, cash - start)
            )
            return 0
        else:
            raise ProtocolError("unknown message type %r" % (kind,))
    if bot is None:
        raise ProtocolError("input ended before hello")
    raise ProtocolError("input ended before done (after %d batches)" % batches)


if __name__ == "__main__":
    sys.exit(run())
