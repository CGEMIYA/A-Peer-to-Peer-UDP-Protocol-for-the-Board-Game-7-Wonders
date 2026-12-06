"""
Resource trading (RFC 7.9)

RESOURCE_QUERY -> RESOURCE_OFFER -> RESOURCE_BUY. Prices come from public state only,
so buyer and seller always agree. Left neighbour = seat-1, right = seat+1.
"""
import threading
import time
from collections import Counter
from dataclasses import dataclass

import cards as db
from game_setup import resolve_neighbors
from protocol import T_RESOURCE_TIMEOUT, MsgType

BASE_PRICE = 2
DISCOUNT_PRICE = 1
TURNS_PER_AGE = 6


def turn_index(age, turn):
    # 1..18: position of (age, turn) in the whole game
    return (age - 1) * TURNS_PER_AGE + turn


def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def _effects(p):
    for c in p.built:
        yield from c.effects
    for s in p.get_built_stages():
        yield from s.effects


# ---- prices ----
def unit_price(buyer, resource, side):
    # Coins per unit when buying from the "LEFT" / "RIGHT" neighbour
    for e in _effects(buyer):
        if e["kind"] == "trade_discount" and resource in e["resources"] and side in e["sides"]:
            return DISCOUNT_PRICE
    return BASE_PRICE


# ---- supply ----
def seller_supply(seller):
    """
    (fixed Counter, [option tuples]) the seller may sell. Either/or cards marked
    sellable=False (Caravansery, Forum, Alexandria stages) are not for sale
    """
    fixed, choices = seller.production
    return Counter(fixed), [tuple(opts) for opts, sellable in choices if sellable]


def max_units(seller, resource):
    fixed, choices = seller_supply(seller)
    return fixed.get(resource, 0) + sum(1 for opts in choices if resource in opts)


def _covers(remaining, choices):
    # Can the either/or producers (one unit each) cover `remaining`?
    remaining = {r: n for r, n in remaining.items() if n > 0}

    def assign(i):
        if not any(remaining.values()):
            return True
        if i == len(choices):
            return False
        if assign(i + 1):                      # this producer unused
            return True
        for r in choices[i]:
            if remaining.get(r, 0) > 0:
                remaining[r] -= 1
                ok = assign(i + 1)
                remaining[r] += 1
                if ok:
                    return True
        return False

    return assign(0)


def can_supply(seller, wanted):
    # Can the seller jointly supply {resource: qty}? (an either/or card gives ONE unit)
    fixed, choices = seller_supply(seller)
    return _covers({r: n - fixed.get(r, 0) for r, n in wanted.items()}, choices)


# ---- planning ----
@dataclass(frozen=True)
class Purchase:
    from_seat: int
    side: str            # "LEFT" or "RIGHT", relative to the buyer
    resource: str
    qty: int
    unit_price: int

    @property
    def total(self):
        return self.qty * self.unit_price


@dataclass(frozen=True)
class Plan:
    purchases: tuple = ()

    @property
    def coins(self):
        return sum(p.total for p in self.purchases)

    def bought_payload(self):
        # the resources_bought list of ACTION_ANNOUNCE.cost_paid
        return [{"from_seat": p.from_seat, "resource": p.resource, "qty": p.qty}
                for p in self.purchases]


def plan_purchase(need, buyer, left=None, right=None):
    """
    Cheapest Plan covering `need` {resource: qty}, or None if impossible. Own production is
    free, the rest is bought from left/right (PlayerState or None). Small exhaustive search
    """
    demand = []
    for r in db.RESOURCES:
        demand += [r] * max(0, int(need.get(r, 0)))

    own_fixed, own_choices_all = buyer.production
    own_fixed = Counter(own_fixed)
    own_choices = [tuple(o) for o, _ in own_choices_all]
    used_own = [False] * len(own_choices)

    sides = []
    for side, p in (("LEFT", left), ("RIGHT", right)):
        if p is not None:
            f, ch = seller_supply(p)
            sides.append((side, p, f, ch, [False] * len(ch)))

    best = {"cost": float("inf"), "picks": None}
    picks = []

    def dfs(i, cost):
        if cost >= best["cost"]:               # cannot beat the best plan so far
            return
        if i == len(demand):
            best["cost"], best["picks"] = cost, list(picks)
            return
        r = demand[i]
        if own_fixed[r] > 0:                   # a free unit of exactly r is never worse
            own_fixed[r] -= 1
            dfs(i + 1, cost)
            own_fixed[r] += 1
            return
        tried = set()
        for j, opts in enumerate(own_choices):
            if not used_own[j] and r in opts and opts not in tried:
                tried.add(opts)
                used_own[j] = True
                dfs(i + 1, cost)
                used_own[j] = False
        for side, p, f, ch, used in sides:
            price = unit_price(buyer, r, side)
            if f[r] > 0:
                f[r] -= 1
                picks.append((side, p.seat, r, price))
                dfs(i + 1, cost + price)
                picks.pop()
                f[r] += 1
            tried = set()
            for j, opts in enumerate(ch):
                if not used[j] and r in opts and opts not in tried:
                    tried.add(opts)
                    used[j] = True
                    picks.append((side, p.seat, r, price))
                    dfs(i + 1, cost + price)
                    picks.pop()
                    used[j] = False

    dfs(0, 0)
    if best["picks"] is None:
        return None
    agg = Counter(best["picks"])
    return Plan(tuple(Purchase(seat, side, res, qty, price)
                      for (side, seat, res, price), qty in sorted(
                          agg.items(), key=lambda kv: (kv[0][1], kv[0][2]))))


# ---- validation ----
def validate_payment(buyer, cost, left, right, paid, bought, chained=False):
    """
    Check the cost_paid of an announced BUILD / WONDER_STAGE
    Returns (problem or None, sales) with sales = {seller_seat: coins received}
    0 coins and nothing bought is not judged here: the Public Log decides chain / free builds
    """
    sales = {}
    if not _is_int(paid) or paid < 0 or not isinstance(bought, list):
        return "malformed cost_paid", sales
    if paid == 0 and not bought:
        return None, sales
    if chained:
        return "card is chained (free) but coins/resources were paid", sales

    nbrs = {}
    if left is not None:
        nbrs[left.seat] = ("LEFT", left)
    if right is not None:
        nbrs[right.seat] = ("RIGHT", right)

    wanted = {}                       # seat -> Counter(resource -> qty)
    bought_total = Counter()
    problem = None
    for b in bought:
        if not (isinstance(b, dict) and _is_int(b.get("qty")) and b["qty"] > 0
                and b.get("resource") in db.RESOURCES):
            return "malformed resources_bought entry %r" % (b,), sales
        seat = b.get("from_seat")
        if seat not in nbrs:
            problem = problem or "bought from seat %r, which is not a neighbour" % (seat,)
            continue
        side, _ = nbrs[seat]
        sales[seat] = sales.get(seat, 0) + b["qty"] * unit_price(buyer, b["resource"], side)
        wanted.setdefault(seat, Counter())[b["resource"]] += b["qty"]
        bought_total[b["resource"]] += b["qty"]
    if problem:
        return problem, sales

    for seat, w in wanted.items():
        if not can_supply(nbrs[seat][1], dict(w)):
            return "seat %d cannot supply %s" % (seat, dict(w)), sales

    expected = cost.get("coins", 0) + sum(sales.values())
    if paid != expected:
        return "paid %d coins, expected %d" % (paid, expected), sales
    need = {r: n - bought_total[r] for r, n in cost.items() if r != "coins"}
    if plan_purchase(need, buyer) is None:
        return "resource cost not covered by own production plus purchases", sales
    if paid > buyer.coins:
        return "paid %d coins but only has %d" % (paid, buyer.coins), sales
    return None, sales


# ---- network ----
class TradeDesk:
    """
    Answers RESOURCE_QUERY with RESOURCE_OFFER, and buys for me (acquire)
    Handlers run on the mesh dispatcher thread and must not block, so a query for a turn
    I have not resolved yet is parked until state_advanced() is called
    QUERY / OFFER / BUY carry extra `age` and `turn` fields (unknown fields are ignored)
    """

    def __init__(self, mesh, setup, players, my_id, dead_seats, state_lock, log,
                 report=None, timeout=T_RESOURCE_TIMEOUT):
        self.mesh, self.setup, self.players = mesh, setup, players
        self.my_id, self.dead_seats = my_id, dead_seats
        self.state_lock, self.log = state_lock, log
        self._report = report or (lambda code, peer, detail: None)
        self.timeout = timeout
        self._cv = threading.Condition()
        self.applied_idx = 0          # last turn_index whose actions are applied
        self._pending = []            # (sender, payload, idx) queries waiting for state
        self._offers = {}             # (sender, age, turn, resource) -> payload
        self.buys = []                # RESOURCE_BUYs received: (sender, age, turn, payload)
        self.buys_sent = 0
        mesh.on(MsgType.RESOURCE_QUERY, self._on_query)
        mesh.on(MsgType.RESOURCE_OFFER, self._on_offer)
        mesh.on(MsgType.RESOURCE_BUY, self._on_buy)

    # ---- selling ----
    def state_advanced(self, idx):
        # Turn `idx` is applied: answer the queries that were waiting for it
        with self._cv:
            self.applied_idx = max(self.applied_idx, idx)
            due = [q for q in self._pending if self.applied_idx >= q[2] - 1]
            self._pending = [q for q in self._pending if q not in due]
        for sender, payload, _ in due:
            self._answer(sender, payload)

    def _on_query(self, sender, mtype, p):
        res, qty = p.get("resource"), p.get("qty")
        if res not in db.RESOURCES or not _is_int(qty) or qty <= 0:
            self._report("MALFORMED_MESSAGE", sender, "bad RESOURCE_QUERY %r" % (p,))
            return
        if sender not in self.players:
            return
        age, turn = p.get("age"), p.get("turn")
        idx = (turn_index(age, turn)
               if _is_int(age) and _is_int(turn) and 1 <= age <= 3 and 1 <= turn <= TURNS_PER_AGE
               else None)
        with self._cv:
            if idx is not None and self.applied_idx < idx - 1:
                self._pending.append((sender, p, idx))
                return
        self._answer(sender, p)

    def _side_of_me(self, buyer):
        # "LEFT" / "RIGHT" of the buyer I am on, None if not a neighbour
        left, right = resolve_neighbors(buyer.seat, range(self.setup.k), self.dead_seats())
        me = self.players[self.my_id]
        if me.seat == left:
            return "LEFT"
        if me.seat == right:
            return "RIGHT"
        return None

    def _answer(self, sender, p):
        resource = p["resource"]
        with self.state_lock:
            buyer, me = self.players[sender], self.players[self.my_id]
            side = self._side_of_me(buyer)
            qty = max_units(me, resource) if side else 0     # non-neighbours get nothing
            price = unit_price(buyer, resource, side or "LEFT")
        offer = {"resource": resource, "qty_available": qty, "price_per_unit": price}
        for k in ("age", "turn"):
            if k in p:
                offer[k] = p[k]
        self.mesh.send(sender, MsgType.RESOURCE_OFFER, offer)

    def _on_buy(self, sender, mtype, p):
        res, qty, coins = p.get("resource"), p.get("qty"), p.get("coins")
        if res not in db.RESOURCES or not _is_int(qty) or qty <= 0 or not _is_int(coins):
            self._report("MALFORMED_MESSAGE", sender, "bad RESOURCE_BUY %r" % (p,))
            return
        with self.state_lock:
            buyer = self.players.get(sender)
            side = self._side_of_me(buyer) if buyer else None
            ok = bool(side) and qty <= max_units(self.players[self.my_id], res) \
                and coins == qty * unit_price(buyer, res, side)
        if not ok:
            self._report("MALFORMED_MESSAGE", sender,
                         "RESOURCE_BUY %r does not match my offer" % (p,))
            return
        self.buys.append((sender, p.get("age"), p.get("turn"), p))
        self.log.event("P%d bought %d %s from me for %d coins" % (sender, qty, res, coins))

    # ---- buying ----
    def _on_offer(self, sender, mtype, p):
        res, q, price = p.get("resource"), p.get("qty_available"), p.get("price_per_unit")
        if res not in db.RESOURCES or not _is_int(q) or not _is_int(price) or q < 0 or price < 0:
            self._report("MALFORMED_MESSAGE", sender, "bad RESOURCE_OFFER %r" % (p,))
            return
        with self._cv:
            self._offers[(sender, p.get("age"), p.get("turn"), res)] = p
            self._cv.notify_all()

    def _offer(self, peer, age, turn, resource):
        # (a peer that does not echo age/turn is matched on the resource alone)
        return (self._offers.get((peer, age, turn, resource))
                or self._offers.get((peer, None, None, resource)))

    def _wait_offers(self, wanted, age, turn):
        end = time.monotonic() + self.timeout
        with self._cv:
            while any(self._offer(peer, age, turn, pu.resource) is None for pu, peer in wanted):
                rem = end - time.monotonic()
                if rem <= 0:
                    return
                self._cv.wait(min(rem, 0.25))

    def acquire(self, age, turn, plan):
        """
        Run QUERY / OFFER / BUY for `plan`
        Returns (True, None) once RESOURCE_BUY is sent, (False, peer) if that neighbour never
        answered (query re-sent once), (False, None) if an offer disagreed with the plan
        """
        wanted = [(pu, self.setup.peer_at(pu.from_seat)) for pu in plan.purchases]
        for _attempt in (1, 2):                # one retry
            missing = [(pu, peer) for pu, peer in wanted
                       if self._offer(peer, age, turn, pu.resource) is None]
            if not missing:
                break
            for pu, peer in missing:
                self.mesh.send(peer, MsgType.RESOURCE_QUERY, {
                    "resource": pu.resource, "qty": pu.qty, "age": age, "turn": turn})
            self._wait_offers(missing, age, turn)
        for pu, peer in wanted:
            if self._offer(peer, age, turn, pu.resource) is None:
                self.log.event("no RESOURCE_OFFER from P%d for %s" % (peer, pu.resource))
                return False, peer
        for pu, peer in wanted:
            o = self._offer(peer, age, turn, pu.resource)
            if o["qty_available"] < pu.qty or o["price_per_unit"] != pu.unit_price:
                self.log.event("offer from P%d for %s (%s) disagrees with my plan (%d at %d)"
                               % (peer, pu.resource, o, pu.qty, pu.unit_price))
                return False, None
        for pu, peer in wanted:
            self.mesh.send(peer, MsgType.RESOURCE_BUY, {
                "resource": pu.resource, "qty": pu.qty, "coins": pu.total,
                "age": age, "turn": turn})
            self.buys_sent += 1
        return True, None