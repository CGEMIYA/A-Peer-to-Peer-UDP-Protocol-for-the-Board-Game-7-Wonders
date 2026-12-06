"""
Draft engine: 3 Ages, 6 turns each (RFC 7.7 - 7.9)

Per turn: choose -> CARD_COMMIT -> barrier -> CARD_REVEAL -> trade -> ACTION_ANNOUNCE
-> barrier + resolve -> HAND_PASS (turns 1-5; turn 6 discards the last card)
Age I and III pass left, Age II passes right
Hash input: SHA256(utf8(card_id) + utf8(action) + utf8(nonce_hex)), lowercase hex
"""
import dataclasses
import hashlib
import hmac
import secrets
import threading
import time
import traceback
from dataclasses import dataclass

import cards as db
import trading as tr
from game_setup import card_lookup, resolve_neighbors
from protocol import MIN_PLAYERS, T_RESOURCE_TIMEOUT, T_TURN_TIMEOUT, MsgType
from scoring import count_things

TURNS_PER_AGE = tr.TURNS_PER_AGE
ACTIONS = ("BUILD", "WONDER_STAGE", "DISCARD")
PASS_DIRECTION = {1: "LEFT", 2: "RIGHT", 3: "LEFT"}   # which neighbour receives my hand


def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


# ---- commitments ----
def make_commitment(card_id: str, action: str, nonce: str) -> str:
    return hashlib.sha256((card_id + action + nonce).encode("utf-8")).hexdigest()


def verify_commitment(commitment: str, card_id: str, action: str, nonce: str) -> bool:
    if not all(isinstance(x, str) for x in (commitment, card_id, action, nonce)):
        return False
    return hmac.compare_digest(make_commitment(card_id, action, nonce), commitment)


# ---- legal options ----
@dataclass(frozen=True)
class Realization:
    # How an action would be paid for
    kind: str                 # chain | free | own | buy | pass | stage | discard
    coins: int = 0            # total coins leaving the purse (card coin cost + purchases)
    plan: tr.Plan = tr.Plan()

    def cost_paid(self):
        return {"coins": self.coins, "resources_bought": self.plan.bought_payload()}


def neighbors_of(setup, players, seat, dead=()):
    # (left, right) PlayerStates, skipping disconnected seats (RFC 11.3)
    l, r = resolve_neighbors(seat, range(setup.k), dead)
    by_seat = {p.seat: p for p in players.values()}
    return by_seat.get(l), by_seat.get(r)


def has_free_build(p):
    # Olympia A stage 2: one free build per Age
    return any(e["kind"] == "free_build_each_age" for s in p.get_built_stages() for e in s.effects)


def build_realization(p, card, left, right, free_available=False):
    # Cheapest way for p to BUILD card, or None if it cannot
    if p.has_built(card.name):
        return None                                     # same card twice is illegal
    if p.can_chain(card):
        return Realization("chain")
    coin_cost = card.cost.get("coins", 0)
    need = {r: n for r, n in card.cost.items() if r != "coins"}
    plan = tr.plan_purchase(need, p, left, right)
    best = None
    if plan is not None and coin_cost + plan.coins <= p.coins:
        total = coin_cost + plan.coins
        kind = "free" if total == 0 else ("buy" if plan.purchases else "own")
        best = Realization(kind, total, plan)
    if free_available and (best is None or best.coins > 0):
        return Realization("pass")
    return best


def stage_realization(p, left, right):
    stage = p.next_stage
    if stage is None:
        return None
    plan = tr.plan_purchase(stage.cost, p, left, right)
    if plan is None or plan.coins > p.coins:
        return None
    return Realization("stage", plan.coins, plan)


def evaluate_hand(p, hand, age, left, right, free_used=()):
    # {card_name: {"BUILD": Realization|None, "WONDER_STAGE": ..., "DISCARD": ...}}
    free_ok = has_free_build(p) and (p.peer_id, age) not in free_used
    stage = stage_realization(p, left, right)
    out = {}
    for card in hand:
        if card.name not in out:
            out[card.name] = {"BUILD": build_realization(p, card, left, right, free_ok),
                              "WONDER_STAGE": stage,
                              "DISCARD": Realization("discard")}
    return out


def consumes_free_pass(p, card, age, paid, bought, free_used, chained):
    # Mirror of PublicLog._check_free: does this announced BUILD use Olympia's free build?
    if chained or paid > 0 or bought or not card.cost:
        return False
    if card.cost.get("coins", 0) == 0:
        need = {r: n for r, n in card.cost.items() if r != "coins"}
        if tr.plan_purchase(need, p) is not None:
            return False                                # own production pays for it
    return has_free_build(p) and (p.peer_id, age) not in free_used


# ---- turn resolution ----
def _parse_cost(payload):
    cp = payload.get("cost_paid")
    if cp is None:
        return 0, [], None
    if not isinstance(cp, dict):
        return 0, [], "cost_paid is not an object"
    paid, bought = cp.get("coins", 0), cp.get("resources_bought", [])
    if not _is_int(paid) or paid < 0 or not isinstance(bought, list):
        return 0, [], "malformed cost_paid"
    return paid, bought, None


def resolve_turn(setup, players, dead, age, turn, actions, free_used, reveals=None):
    """
    Apply one turn's ACTION_ANNOUNCEs to every PlayerState (no network, deterministic)
    actions = {peer_id: payload} that the Public Log accepted
    Computed from the start-of-turn state, applied in 3 phases (pay, act, sellers paid),
    so the result does not depend on message order
    Returns (problems, discarded): [(peer_id, text)], [Card]
    """
    reveals = reveals or {}
    by_seat = {p.seat: p for p in players.values()}
    problems, discarded, ops, consumed = [], [], [], []

    for peer in sorted((q for q in actions if q in players), key=lambda q: players[q].seat):
        p, pl = players[peer], actions[peer]
        left, right = neighbors_of(setup, players, p.seat, dead)
        act = pl.get("action")
        op = {"p": p, "peer": peer, "action": act, "paid": 0, "sales": {}, "gain": 0}
        if act == "DISCARD":
            op["card_id"] = reveals.get(peer)
        elif act in ("BUILD", "WONDER_STAGE"):
            paid, bought, bad = _parse_cost(pl)
            if bad:
                problems.append((peer, bad))
            if act == "BUILD":
                try:
                    card = card_lookup(pl["card_id"], age)
                except (KeyError, TypeError):
                    problems.append((peer, "unknown card %r" % (pl.get("card_id"),)))
                    continue
                chained = p.can_chain(card)
                cost = card.cost
                if consumes_free_pass(p, card, age, paid, bought, free_used, chained):
                    consumed.append((peer, age))
                owner_view = dataclasses.replace(p, built=p.built + [card])
                op["gain"] = sum(
                    count_things(e, owner_view, left, right) * e["coins"]
                    for e in card.effects if e["kind"] == "per_card" and e["coins"])
                op["card"] = card
            else:
                stage = p.next_stage
                if stage is None:
                    problems.append((peer, "wonder is already complete"))
                    continue
                if pl.get("stage_index") != p.stages_built + 1:
                    problems.append((peer, "stage_index %r, expected %d"
                                     % (pl.get("stage_index"), p.stages_built + 1)))
                chained, cost = False, stage.cost
            problem, sales = tr.validate_payment(p, cost, left, right, paid, bought, chained)
            if problem:
                problems.append((peer, problem))
            op["paid"], op["sales"] = paid, sales
        else:
            problems.append((peer, "unknown action %r" % (act,)))
            continue
        ops.append(op)

    for op in ops:                                       # phase 1: everybody pays
        p = op["p"]
        p.pay_coins(min(op["paid"], p.coins))
    for op in ops:                                       # phase 2: cards / stages / discards
        p, act = op["p"], op["action"]
        if act == "BUILD":
            p.build_card(op["card"], 0)
            p.gain_coins(op["gain"])
        elif act == "WONDER_STAGE":
            p.build_wonder_stage(0)
        else:
            p.discard_for_coins()
            if op.get("card_id"):
                try:
                    discarded.append(card_lookup(op["card_id"], age))
                except KeyError:
                    pass
    for op in ops:                                       # phase 3: sellers get their coins
        for seat, amount in op["sales"].items():
            by_seat[seat].gain_coins(amount)
    free_used.update(consumed)
    return problems, discarded


# ---- choosers ----
@dataclass
class TurnView:
    age: int
    turn: int
    me: object            # my PlayerState
    hand: list            # list[Card]
    options: dict         # evaluate_hand() output
    setup: object = None          # extra context for the terminal UI (ui.py)
    players: dict = None
    dead: tuple = ()
    names: dict = None
    discard_pile: list = None


def _card_value(card):
    v = 0.0
    for e in card.effects:
        k = e["kind"]
        if k == "vp":
            v += e["amount"]
        elif k == "shields":
            v += 1.5 * e["amount"]
        elif k in ("science", "science_any"):
            v += 4
        elif k == "produce":
            v += 2 * sum(e["resources"].values())
        elif k == "produce_choice":
            v += 2.5
        elif k == "coins":
            v += 0.5 * e["amount"]
        elif k == "per_card":
            v += 3 + e["vp"]
        else:
            v += 1
    return v


def auto_chooser(view):
    # Automatic player: best affordable build, else a wonder stage, else discard
    best, best_score = None, None
    for card in view.hand:
        r = view.options[card.name]["BUILD"]
        if r is not None:
            score = _card_value(card) - 0.7 * r.coins
            if best_score is None or score > best_score:
                best, best_score = (card.name, "BUILD"), score
    if best:
        return best
    cheapest = min(view.hand, key=_card_value)
    if view.options[cheapest.name]["WONDER_STAGE"] is not None:
        return cheapest.name, "WONDER_STAGE"
    return cheapest.name, "DISCARD"


class QuitGame(Exception):
    """Raised by a chooser when the player types 'quit' at the prompt."""


def prompt_chooser(view):
    # Terminal chooser (full board / trading / war screens live in ui.py)
    if view.setup is not None:
        import ui
        return ui.prompt_turn(view)
    return _basic_prompt(view)


def _chat_line(line):
    try:
        import ui
        return ui._handle_chat(line, print)
    except ImportError:
        return False


def _basic_prompt(view):
    # Minimal fallback: type <hand index> <B|W|D>
    print("\nAge %d turn %d - %d coins" % (view.age, view.turn, view.me.coins))
    for i, c in enumerate(view.hand):
        o = view.options[c.name]
        print("  %d) %-20s %-7s build:%s stage:%s" % (
            i, c.name, c.color,
            "-" if o["BUILD"] is None else "%s(%dc)" % (o["BUILD"].kind, o["BUILD"].coins),
            "-" if o["WONDER_STAGE"] is None else "%dc" % o["WONDER_STAGE"].coins))
    while True:
        try:
            line = input("choose <index> <B|W|D> (or 'quit'): ")
            if line.strip().lower() == "quit":
                raise QuitGame()
            if _chat_line(line):
                continue
            idx, act = line.split()
            card = view.hand[int(idx)]
            action = {"B": "BUILD", "W": "WONDER_STAGE", "D": "DISCARD"}[act.upper()]
            if action == "DISCARD" or view.options[card.name][action] is not None:
                return card.name, action
        except (ValueError, IndexError, KeyError):
            pass
        print("  not possible, try again")


# ---- engine ----
class DraftEngine:
    def __init__(self, session, chooser=None, consensus=None, timers=None):
        """
        session   = GameSession after a successful run_setup()
        chooser   = fn(TurnView) -> (card_name, action), default auto_chooser
        consensus = optional ConsensusManager (barrier misses, incidents, drops)
        timers    = {"turn": s, "resource": s} overrides (tests)
        """
        self.session, self.mesh, self.log = session, session.mesh, session.log
        self.setup, self.players, self.me_id = session.setup, session.players, session.my_id
        self.me = self.players[self.me_id]
        self.chooser = chooser or auto_chooser
        self.consensus = consensus
        t = timers or {}
        self.t_turn = t.get("turn", T_TURN_TIMEOUT)
        self.state_lock = threading.RLock()
        self.free_used = set()               # {(peer_id, age)} Olympia free builds used
        self.discard_pile = []               # Cards discarded so far (public via CARD_REVEAL)
        self.aborted = False
        self.names = {}                      # peer_id -> display name (set by play_game, UI only)
        self.reporter = None                 # optional ui.TurnReporter (UI only)
        self.history = []                    # (age, turn, action) of my own moves
        self._ann = {}                       # (age, turn) -> {sender: ACTION_ANNOUNCE payload}
        self._ann_cv = threading.Condition()
        self.desk = tr.TradeDesk(self.mesh, self.setup, self.players, self.me_id,
                                 self.dead_seats, self.state_lock, self.log, self._report,
                                 timeout=t.get("resource", T_RESOURCE_TIMEOUT))
        # registered after GameSession's handler: the Public Log has judged it before mine runs
        self.mesh.on(MsgType.ACTION_ANNOUNCE, self._on_announce)

    # ---- helpers ----
    def dead_seats(self):
        live = set(self.mesh.live_peers()) | {self.me_id}
        return {self.setup.seat_of(p) for p in self.setup.ring if p not in live}

    def _report(self, code, peer, detail, drop=False):
        self.log.event("%s about P%s: %s" % (code, peer, detail))
        if self.consensus is not None:
            self.consensus.send_error(code, peer, detail)
            if drop:
                self.consensus.mark_disconnected(peer, "PROTOCOL_VIOLATION")
        else:
            seat = self.setup.seat_of(peer) if peer in self.setup.ring else peer
            self.session.send_error(code, seat, detail)
            if drop:
                self.mesh.drop_peer(peer)

    def _check_alive(self):
        if self.consensus is not None and getattr(self.consensus, "aborted", False):
            self.aborted = True
        if len(self.mesh.live_peers()) + 1 < MIN_PLAYERS:
            self.aborted = True
        return not self.aborted

    def _on_announce(self, sender, mtype, payload):
        age, turn = payload.get("age"), payload.get("turn")
        if not (_is_int(age) and _is_int(turn)):
            return
        with self._ann_cv:
            self._ann.setdefault((age, turn), {}).setdefault(sender, payload)
            self._ann_cv.notify_all()

    def _wait_announces(self, age, turn, peers):
        end = time.monotonic() + self.t_turn
        with self._ann_cv:
            while True:
                got = {p: pl for p, pl in self._ann.get((age, turn), {}).items() if p in peers}
                rem = end - time.monotonic()
                if len(got) == len(peers) or rem <= 0:
                    return got
                self._ann_cv.wait(min(rem, 0.25))

    def _logged_seats(self, age, turn):
        return {e["seat"] for e in self.session.public_log.entries()
                if e["kind"] == "ACTION" and e["age"] == age and e["turn"] == turn}

    # ---- age ----
    def play_age(self, age) -> bool:
        # Play the 6 turns of one Age. False if the session had to abort
        self.me.hand = list(self.setup.hand(age, self.me.seat))
        for turn in range(1, TURNS_PER_AGE + 1):
            if not self._check_alive():
                return False
            self.play_turn(age, turn)
        if self.me.hand:                       # turn 6 rule: the last card is discarded
            self.discard_pile.extend(self.me.hand)
            self.me.hand = []
        return self._check_alive()

    # ---- turn ----
    def play_turn(self, age, turn):
        mesh, me = self.mesh, self.me
        match = lambda pl: isinstance(pl, dict) and pl.get("age") == age and pl.get("turn") == turn
        idx = tr.turn_index(age, turn)

        # choose and commit
        card_name = action = nonce = None
        if me.hand:
            with self.state_lock:
                left, right = neighbors_of(self.setup, self.players, me.seat, self.dead_seats())
                view = TurnView(age, turn, me, list(me.hand),
                                evaluate_hand(me, me.hand, age, left, right, self.free_used),
                                self.setup, self.players, tuple(self.dead_seats()),
                                self.names, list(self.discard_pile))
            card_name, action = self._choose(view)
            nonce = secrets.token_hex(16)
            mesh.broadcast(MsgType.CARD_COMMIT, {
                "age": age, "turn": turn,
                "commitment": make_commitment(card_name, action, nonce)})
        else:
            self.log.event("age %d turn %d: I have no hand, sitting this turn out" % (age, turn))

        # commit barrier
        commits, missing = mesh.wait_all(MsgType.CARD_COMMIT, mesh.live_peers(),
                                         self.t_turn, match)
        if missing:
            self.log.event("age %d turn %d: no CARD_COMMIT from %s" % (age, turn, missing))
        if self.consensus is not None:
            self.consensus.report_turn_barrier(list(commits))

        # reveal and verify
        if card_name is not None:
            mesh.broadcast(MsgType.CARD_REVEAL, {"age": age, "turn": turn, "card_id": card_name,
                                                 "action": action, "nonce": nonce})
        reveals = self._collect_reveals(age, turn, commits, match)

        # trade, announce
        payload = self._act(age, turn, card_name, action) if card_name is not None else None

        # barrier, then everybody applies the same actions in seat order
        expected = [p for p in reveals if p in mesh.live_peers()]
        announced = self._wait_announces(age, turn, expected)
        late = [p for p in expected if p not in announced]
        if late:
            self.log.event("age %d turn %d: no ACTION_ANNOUNCE from %s" % (age, turn, late))
        logged = self._logged_seats(age, turn)
        actions = {}
        if payload is not None:
            actions[self.me_id] = payload
        for peer, pl in announced.items():
            if self.setup.seat_of(peer) not in logged:
                self.log.event("ACTION_ANNOUNCE from P%d was rejected by the Public Log; "
                               "not applied" % peer)
                continue
            self._check_against_reveal(peer, pl, reveals.get(peer))
            actions[peer] = pl
        with self.state_lock:
            card_ids = {p: r[0] for p, r in reveals.items()}
            if card_name is not None:
                card_ids[self.me_id] = card_name
            pre = None
            if self.reporter is not None:
                try:
                    pre = self.reporter.before(self.setup, self.players, self.dead_seats(),
                                               age, turn, actions, self.me_id)
                except Exception:
                    traceback.print_exc()
            problems, discarded = resolve_turn(
                self.setup, self.players, self.dead_seats(), age, turn, actions,
                self.free_used, card_ids)
            if card_name is not None:
                self._remove_from_hand(card_name)
            self.discard_pile.extend(discarded)
            self.desk.state_advanced(idx)
        if pre is not None:
            try:
                self.reporter.after(pre, self.setup, self.players, self.dead_seats(),
                                    age, turn, self.me_id, problems)
            except Exception:
                traceback.print_exc()
        for peer, detail in problems:
            self._report("MALFORMED_MESSAGE", peer, "age %d turn %d: %s" % (age, turn, detail))
        if payload is not None:
            self.history.append((age, turn, payload["action"]))

        # pass the remaining hand (turn 6: the last card is discarded instead)
        if turn < TURNS_PER_AGE:
            self._pass_hand(age, turn, match)

    # ---- steps ----
    def _choose(self, view):
        card_name = action = None
        try:
            card_name, action = self.chooser(view)
        except QuitGame:
            raise
        except Exception:
            traceback.print_exc()
        opts = view.options.get(card_name)
        if opts is None or action not in ACTIONS or opts.get(action) is None:
            if card_name is not None:
                self.log.event("chooser picked an impossible move %r; using auto player"
                               % ((card_name, action),))
            card_name, action = auto_chooser(view)
        return card_name, action

    def _collect_reveals(self, age, turn, commits, match):
        # {peer: (card_id, action)} of the verified reveals of peers that committed
        peers = [p for p in commits if p in self.mesh.live_peers()]
        got, missing = self.mesh.wait_all(MsgType.CARD_REVEAL, peers, self.t_turn, match)
        if missing:
            self.log.event("no CARD_REVEAL from %s" % missing)
        ok = {}
        for peer, rv in got.items():
            card_id, action, nonce = rv.get("card_id"), rv.get("action"), rv.get("nonce")
            if not all(isinstance(x, str) for x in (card_id, action, nonce)) or action not in ACTIONS:
                self._report("MALFORMED_MESSAGE", peer, "bad CARD_REVEAL %r" % (rv,), drop=True)
            elif not verify_commitment(commits[peer]["commitment"], card_id, action, nonce):
                self._report("COMMITMENT_MISMATCH", peer,
                             "CARD_REVEAL of age %d turn %d does not match its CARD_COMMIT"
                             % (age, turn), drop=True)
            else:
                ok[peer] = (card_id, action)
        return ok

    def _act(self, age, turn, card_name, action):
        # Pay for and announce my action; falls back to DISCARD when it cannot be done
        me = self.me
        payload = None
        with self.state_lock:
            left, right = neighbors_of(self.setup, self.players, me.seat, self.dead_seats())
            card = card_lookup(card_name, age)
            free_ok = has_free_build(me) and (me.peer_id, age) not in self.free_used
            if action == "BUILD":
                r = build_realization(me, card, left, right, free_ok)
            elif action == "WONDER_STAGE":
                r = stage_realization(me, left, right)
            else:
                r = None
            stage_index = me.stages_built + 1
        if action != "DISCARD":
            if r is None:
                self.log.event("cannot pay for %s %s any more; discarding instead" % (action, card_name))
            else:
                ok = True
                if r.plan.purchases:
                    ok, silent = self.desk.acquire(age, turn, r.plan)
                    if silent is not None and self.consensus is not None:
                        self.consensus.start_incident(silent, "no RESOURCE_OFFER for age %d "
                                                      "turn %d after a re-sent query" % (age, turn))
                if ok:
                    payload = {"action": action, "age": age, "turn": turn,
                               "cost_paid": r.cost_paid()}
                    if action == "BUILD":
                        payload["card_id"] = card_name
                    else:
                        payload["stage_index"] = stage_index
                else:
                    self.log.event("trade for %s failed; discarding instead" % card_name)
        for attempt in (payload, {"action": "DISCARD", "age": age, "turn": turn}):
            if attempt is None:
                continue
            try:
                self.session.announce_action(attempt)
                return attempt
            except ValueError as e:
                self.log.event("my own %s was refused by the Public Log (%s); discarding"
                               % (attempt["action"], e))
        raise RuntimeError("could not announce even a DISCARD")

    def _check_against_reveal(self, peer, pl, reveal):
        # Announced action must match the revealed one (a downgrade to DISCARD is allowed)
        if reveal is None:
            return
        card_id, action = reveal
        if pl.get("action") not in (action, "DISCARD") or (
                pl.get("action") == "BUILD" and pl.get("card_id") != card_id):
            self._report("COMMITMENT_MISMATCH", peer,
                         "announced %s %s but committed to %s %s" % (
                             pl.get("action"), pl.get("card_id"), action, card_id))

    def _remove_from_hand(self, card_name):
        for i, c in enumerate(self.me.hand):
            if c.name == card_name:
                del self.me.hand[i]
                return

    # ---- hand passing ----
    def _pass_hand(self, age, turn, match):
        me = self.me
        left, right = resolve_neighbors(me.seat, range(self.setup.k), self.dead_seats())
        to_seat, from_seat = (left, right) if PASS_DIRECTION[age] == "LEFT" else (right, left)
        to_peer = None if to_seat is None else self.setup.peer_at(to_seat)
        from_peer = None if from_seat is None else self.setup.peer_at(from_seat)
        if to_peer is not None:
            self.mesh.send(to_peer, MsgType.HAND_PASS, {
                "age": age, "turn": turn, "cards": [c.name for c in me.hand]})
        me.hand = self._receive_hand(age, turn, from_peer, match)

    def _receive_hand(self, age, turn, expected, match):
        end = time.monotonic() + self.t_turn
        sender = payload = None
        while True:
            got = self.mesh.collect(MsgType.HAND_PASS, self.mesh.live_peers(), match)
            if expected in got:
                sender, payload = expected, got[expected]
                break
            if got and (expected is None or expected not in self.mesh.live_peers()):
                sender, payload = next(iter(got.items()))
                break
            if time.monotonic() >= end:
                if got:
                    sender, payload = next(iter(got.items()))
                break
            time.sleep(0.01)
        if payload is None:
            self.log.event("age %d turn %d: no HAND_PASS arrived; I have no hand" % (age, turn))
            return []
        names = payload.get("cards")
        hand = []
        if not isinstance(names, list):
            self._report("MALFORMED_MESSAGE", sender, "HAND_PASS.cards is not a list")
            return []
        for n in names:
            try:
                hand.append(card_lookup(n, age))
            except (KeyError, TypeError):
                self._report("MALFORMED_MESSAGE", sender, "HAND_PASS has unknown card %r" % (n,))
        if len(hand) != TURNS_PER_AGE - turn + 1:
            self.log.event("HAND_PASS from P%s has %d cards, expected %d"
                           % (sender, len(hand), TURNS_PER_AGE - turn + 1))
        return hand