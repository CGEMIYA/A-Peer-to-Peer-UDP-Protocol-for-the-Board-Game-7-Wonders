"""
Game setup from the shared seed

Nothing here is transmitted; RING_CONFIRM just cross-checks it
"""

import hashlib
from dataclasses import dataclass

import cards as db
from prng import DeterministicRNG
from protocol import MAX_PLAYERS, MIN_PLAYERS

HAND_SIZE = 7


def _sha(*parts: bytes) -> bytes:
    h = hashlib.sha256()
    for p in parts:
        h.update(p)
    return h.digest()


def _enc(s: str) -> bytes:
    return s.encode("utf-8")


def resolve_neighbors(seat, ring_seats, disconnected=()):
    """
    (left_seat, right_seat) of `seat`, skipping disconnected seats.
    Returns (None, None) if no other live seat remains. The one implementation used by
    GameSetup, military.py and scoring.py
    """
    live = [s for s in sorted(ring_seats) if s == seat or s not in disconnected]
    if len(live) < 2:
        return None, None
    i = live.index(seat)
    return live[(i - 1) % len(live)], live[(i + 1) % len(live)]


# ---- lookups ----
_CARDS_BY_KEY = {(c.name, c.age): c for c in db.ALL_CARDS}
_WONDERS_BY_KEY = {(w.name, w.side): w for w in db.WONDERS}
WONDER_NAMES = sorted({w.name for w in db.WONDERS})
GUILD_BY_NAME = {c.name: c for c in db.GUILD_CARDS}


def card_lookup(name: str, age: int) -> db.Card:
    """
    card_id strings are names; a few (Glassworks, Loom, Press) exist in two
    Ages, so the Age disambiguates.
    """
    return _CARDS_BY_KEY[(name, age)]


def wonder_lookup(name: str, side: str) -> db.Wonder:
    return _WONDERS_BY_KEY[(name, side)]


# ---- derivations ----
def derive_ring(seed: bytes, peer_ids) -> list:
    # Peer ids in seat order: sort by SHA256
    for p in peer_ids:
        if not 1 <= p <= 255:
            raise ValueError(f"peer_id {p} out of range 1..255")
    return sorted(peer_ids, key=lambda p: _sha(seed, bytes([p])))


def derive_wonders(seed: bytes, k: int, both_sides: bool = True) -> list:
    # List of k Wonder objects, index = seat.
    ordered = sorted(WONDER_NAMES, key=lambda n: _sha(seed, _enc(n)))[:k]
    out = []
    for name in ordered:
        side = "A"
        if both_sides:
            side = "B" if _sha(seed, _enc(name), b"side")[-1] & 1 else "A"
        out.append(wonder_lookup(name, side))
    return out


def derive_guilds(seed: bytes, k: int) -> list:
    #The k+2 guild Cards in play this session
    names = sorted(GUILD_BY_NAME, key=lambda n: _sha(seed, _enc(n)))[: k + 2]
    return [GUILD_BY_NAME[n] for n in names]


def build_age_deck(age: int, k: int, guilds=()) -> list:
    #Unshuffled canonical deck for an Age and k players (7*k cards)
    pool = {1: db.AGE_1_CARDS, 2: db.AGE_2_CARDS, 3: db.AGE_3_CARDS}[age]
    deck = []
    for c in sorted(pool, key=lambda c: c.name):
        deck.extend([c] * c.counts[k])
    if age == 3:
        deck.extend(sorted(guilds, key=lambda c: c.name))
        deck.sort(key=lambda c: c.name)
    if len(deck) != HAND_SIZE * k:
        raise ValueError(f"Age {age} deck has {len(deck)} cards, expected {HAND_SIZE * k}")
    return deck


# ---- result object ----
@dataclass(frozen=True)
class GameSetup:
    seed: bytes
    ring: tuple          # peer_ids in seat order; index = seat
    wonders: tuple       # Wonder per seat
    guilds: tuple        # the k+2 guild Cards
    decks: dict          # {1|2|3: tuple of Cards (full shuffled deck)}

    @property
    def k(self) -> int:
        return len(self.ring)

    def seat_of(self, peer_id: int) -> int:
        return self.ring.index(peer_id)

    def peer_at(self, seat: int) -> int:
        return self.ring[seat % self.k]

    def left_seat(self, seat: int, dead=()) -> int:
        # Left neighbour = seat-1. `dead` = seats to skip (disconnected peers)
        return resolve_neighbors(seat, range(self.k), dead)[0]

    def right_seat(self, seat: int, dead=()) -> int:
        return resolve_neighbors(seat, range(self.k), dead)[1]

    def hand(self, age: int, seat: int) -> list:
        # The seat's initial 7-card hand for an Age (list of Cards)
        deck = self.decks[age]
        return list(deck[HAND_SIZE * seat: HAND_SIZE * seat + HAND_SIZE])

    def ring_confirm_payload(self, peer_id: int) -> dict:
        #Payload of this peer's RING_CONFIRM 
        seat = self.seat_of(peer_id)
        w = self.wonders[seat]
        return {"seat": seat, "wonder_board": w.name, "wonder_side": w.side}

    def check_ring_confirm(self, peer_id: int, payload: dict) -> bool:
        """True if another peer's RING_CONFIRM matches our own derivation.
            False -> broadcast ERROR { code: RING_MISMATCH }."""
        try:
            return payload == self.ring_confirm_payload(peer_id)
        except ValueError:  # peer not in our ring
            return False


def derive_game_setup(seed: bytes, peer_ids, both_sides: bool = True) -> GameSetup:
    #Everything every peer must compute identically from the shared seed.
    peer_ids = list(peer_ids)
    k = len(peer_ids)
    if not MIN_PLAYERS <= k <= MAX_PLAYERS:
        raise ValueError(f"need {MIN_PLAYERS}..{MAX_PLAYERS} players, got {k}")
    if len(set(peer_ids)) != k:
        raise ValueError("duplicate peer_ids")
    ring = derive_ring(seed, peer_ids)
    wonders = derive_wonders(seed, k, both_sides)
    guilds = derive_guilds(seed, k)
    rng = DeterministicRNG(seed)
    decks = {}
    for age in (1, 2, 3):
        deck = build_age_deck(age, k, guilds)
        rng.shuffle(deck)
        decks[age] = tuple(deck)
    return GameSetup(seed, tuple(ring), tuple(wonders), tuple(guilds), decks)
