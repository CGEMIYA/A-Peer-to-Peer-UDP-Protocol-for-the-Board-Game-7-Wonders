"""
The append-only, session-wide record of every publicly visible event, rebuilt
identically by every peer from broadcast messages

"""

import hashlib
import json
from collections import Counter, namedtuple

import cards as db
from game_setup import card_lookup
from player_state import PlayerState
from scoring import CATEGORIES, validate_report_shape

# ---- result codes ----
OK = "OK"
DUPLICATE = "DUPLICATE"              # already logged for this (peer, age, turn): ignore
MALFORMED = "MALFORMED_MESSAGE"      # bad shape / unknown card
OUT_OF_PHASE = "OUT_OF_PHASE"        # turn went backwards, unknown peer
VIOLATION = "PROTOCOL_VIOLATION"     # illegal action (e.g. unchained zero-cost build)

# error_code values (RFC 8.2) carried by the ERROR message. The RFC says
# "PROTOCOL_VIOLATION" in 7.8/11.2 but that is not in the error_code enum, so an
# illegal action is reported as MALFORMED_MESSAGE with a descriptive `detail`.
_ERROR_CODE = {MALFORMED: "MALFORMED_MESSAGE", OUT_OF_PHASE: "OUT_OF_PHASE",
               VIOLATION: "MALFORMED_MESSAGE"}

ACTIONS = ("BUILD", "WONDER_STAGE", "DISCARD")
AGE_END_TURN = 7       # sort position of an AGE_END entry (after turn 6)
SCORE_AGE = 4          # sort position of SCORE_REPORT entries (after Age III)
_KIND_ORDER = {"ACTION": 0, "AGE_END": 1, "SCORE": 2}


class Result(namedtuple("Result", "status detail")):
    @property
    def ok(self):
        return self.status == OK

    @property
    def error_code(self):
        """ERROR code to broadcast, or None if nothing needs reporting."""
        return _ERROR_CODE.get(self.status)


def _is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def _covers(need: dict, fixed: Counter, choices) -> bool:
    """Can `fixed` producers plus either/or `choices` (list of option tuples,
    one unit each) cover the resource needs?"""
    remaining = {r: n - fixed.get(r, 0) for r, n in need.items() if n - fixed.get(r, 0) > 0}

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


class PublicLog:
    def __init__(self, setup):
        self.setup = setup                    # GameSetup: ring, wonders, decks
        self._entries = []
        self._keys = set()                    # (kind, seat, age, turn) already logged
        self._last = {}                       # seat -> (age, turn) of last ACTION
        self._built = {s: [] for s in range(setup.k)}      # seat -> [Card] in build order
        self._stages = {s: 0 for s in range(setup.k)}      # seat -> stages completed
        self._free_pass_used = set()          # (seat, age) Olympia free builds used

    # ---- recording ----
    def record_action(self, peer_id, payload) -> Result:
        """Validate and append one ACTION_ANNOUNCE from `peer_id`."""
        if peer_id not in self.setup.ring:
            return Result(OUT_OF_PHASE, "peer %r is not in the ring" % (peer_id,))
        seat = self.setup.seat_of(peer_id)
        if not isinstance(payload, dict):
            return Result(MALFORMED, "payload is not an object")
        action, age, turn = payload.get("action"), payload.get("age"), payload.get("turn")
        if action not in ACTIONS:
            return Result(MALFORMED, "unknown action %r" % (action,))
        if not (_is_int(age) and 1 <= age <= 3 and _is_int(turn) and 1 <= turn <= 6):
            return Result(MALFORMED, "age/turn out of range: %r/%r" % (age, turn))
        if ("ACTION", seat, age, turn) in self._keys:
            return Result(DUPLICATE, "seat %d already announced age %d turn %d" % (seat, age, turn))
        if seat in self._last and (age, turn) < self._last[seat]:
            return Result(OUT_OF_PHASE, "seat %d announced age %d turn %d after %r"
                          % (seat, age, turn, self._last[seat]))

        entry = {"kind": "ACTION", "seat": seat, "age": age, "turn": turn, "action": action}
        if action == "BUILD":
            res = self._check_build(seat, age, payload, entry)
        elif action == "WONDER_STAGE":
            res = self._check_stage(seat, payload, entry)
        else:
            res = Result(OK, "")
        if not res.ok:
            return res

        self._entries.append(entry)
        self._keys.add(("ACTION", seat, age, turn))
        self._last[seat] = (age, turn)
        return Result(OK, "")

    def record_age_end(self, peer_id, payload) -> Result:
        """Append an AGE_END shield checkpoint (cross-checking is military.py's job)."""
        if peer_id not in self.setup.ring:
            return Result(OUT_OF_PHASE, "peer %r is not in the ring" % (peer_id,))
        seat = self.setup.seat_of(peer_id)
        age = payload.get("age") if isinstance(payload, dict) else None
        shields = payload.get("shields") if isinstance(payload, dict) else None
        if not (_is_int(age) and 1 <= age <= 3 and _is_int(shields) and shields >= 0):
            return Result(MALFORMED, "bad AGE_END payload")
        if ("AGE_END", seat, age, AGE_END_TURN) in self._keys:
            return Result(DUPLICATE, "seat %d already sent AGE_END %d" % (seat, age))
        self._entries.append({"kind": "AGE_END", "seat": seat, "age": age,
                              "turn": AGE_END_TURN, "shields": shields})
        self._keys.add(("AGE_END", seat, age, AGE_END_TURN))
        return Result(OK, "")

    def record_score_report(self, peer_id, payload) -> Result:
        if peer_id not in self.setup.ring:
            return Result(OUT_OF_PHASE, "peer %r is not in the ring" % (peer_id,))
        seat = self.setup.seat_of(peer_id)
        if not validate_report_shape(payload):
            return Result(MALFORMED, "bad SCORE_REPORT payload")
        if ("SCORE", seat, SCORE_AGE, 0) in self._keys:
            return Result(DUPLICATE, "seat %d already sent SCORE_REPORT" % seat)
        entry = {"kind": "SCORE", "seat": seat, "age": SCORE_AGE, "turn": 0}
        entry.update({name: payload[name] for name in CATEGORIES + ["total"]})
        self._entries.append(entry)
        self._keys.add(("SCORE", seat, SCORE_AGE, 0))
        return Result(OK, "")

    # ----------------------------------------------------- validation (BUILD)
    def _check_build(self, seat, age, payload, entry) -> Result:
        name = payload.get("card_id")
        paid = payload.get("cost_paid")
        if not isinstance(name, str):
            return Result(MALFORMED, "BUILD without card_id")
        try:
            card = card_lookup(name, age)
        except KeyError:
            return Result(MALFORMED, "unknown card %r for age %d" % (name, age))
        if not (isinstance(paid, dict) and _is_int(paid.get("coins")) and paid["coins"] >= 0
                and isinstance(paid.get("resources_bought"), list)):
            return Result(MALFORMED, "bad cost_paid")
        bought = []
        for b in paid["resources_bought"]:
            if not (isinstance(b, dict) and b.get("from_seat") in range(self.setup.k)
                    and b.get("resource") in db.RESOURCES and _is_int(b.get("qty"))
                    and b["qty"] > 0):
                return Result(MALFORMED, "bad resources_bought entry %r" % (b,))
            bought.append({"from_seat": b["from_seat"], "resource": b["resource"], "qty": b["qty"]})

        if card not in self.setup.decks[age]:
            return Result(VIOLATION, "%s is not in this session's Age %d deck" % (name, age))
        if name in self.built_names(seat):
            return Result(VIOLATION, "seat %d already built %s" % (seat, name))

        coins = paid["coins"]
        chained = any(n in self.built_names(seat) for n in card.chain_from)
        if not chained:
            if coins == 0 and not bought:
                problem = self._check_free(seat, age, card)
                if problem:
                    return Result(VIOLATION, problem)
            elif coins < card.cost.get("coins", 0):
                return Result(VIOLATION, "%s costs %d coin(s), cost_paid has %d"
                              % (name, card.cost["coins"], coins))

        entry.update({"card_id": name,
                      "cost_paid": {"coins": coins, "resources_bought": bought}})
        self._built[seat].append(card)
        return Result(OK, "")

    def _check_free(self, seat, age, card):
        # Reason why a zero-cost, unchained BUILD is illegal, or none if it is fine
        if not card.cost:
            return None                                              # costs nothing
        if card.cost.get("coins", 0) == 0:
            need = {r: n for r, n in card.cost.items() if r != "coins"}
            fixed, choices = self.tableau(seat).production
            if _covers(need, fixed, [opts for opts, _ in choices]):
                return None                                          # own production pays
        wonder = self.setup.wonders[seat]
        has_free = any(e["kind"] == "free_build_each_age"
                       for s in wonder.stages[: self._stages[seat]] for e in s.effects)
        if has_free and (seat, age) not in self._free_pass_used:
            self._free_pass_used.add((seat, age))
            return None                                              # Olympia free build
        return ("zero-cost BUILD of %s: chain_from %s not built earlier by seat %d, and its "
                "cost is not covered by its own production" % (card.name, list(card.chain_from), seat))

    def _check_stage(self, seat, payload, entry) -> Result:
        idx = payload.get("stage_index")
        total = len(self.setup.wonders[seat].stages)
        if not _is_int(idx):
            return Result(MALFORMED, "WONDER_STAGE without stage_index")
        if idx != self._stages[seat] + 1 or idx > total:
            return Result(VIOLATION, "seat %d announced stage %d but has built %d of %d"
                          % (seat, idx, self._stages[seat], total))
        entry["stage_index"] = idx
        self._stages[seat] += 1
        return Result(OK, "")

    # ---- queries ----
    def entries(self):
        # All entries in order
        return sorted((dict(e) for e in self._entries),
                      key=lambda e: (e["age"], e["turn"], e["seat"], _KIND_ORDER[e["kind"]]))

    def __len__(self):
        return len(self._entries)

    def digest(self) -> str:
        # SHA-256 over the canonical log: equal digests <=> identical logs
        blob = json.dumps(self.entries(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def built_names(self, seat):
        return [c.name for c in self._built[seat]]

    def stages_built(self, seat):
        return self._stages[seat]

    def tableau(self, seat) -> PlayerState:
        """
        A PlayerState rebuilt from the log: wonder, built cards, stages.
        Coins are NOT reconstructed m
        Military_vp/defeat_tokens are filled in by military.py.
        """
        p = PlayerState(peer_id=self.setup.peer_at(seat), seat=seat,
                        wonder=self.setup.wonders[seat])
        p.built = list(self._built[seat])
        p.stages_built = self._stages[seat]
        return p

    def tableaux(self) -> dict:
        """{seat: PlayerState} for everyone, ready for military.py / scoring.py."""
        return {s: self.tableau(s) for s in range(self.setup.k)}
