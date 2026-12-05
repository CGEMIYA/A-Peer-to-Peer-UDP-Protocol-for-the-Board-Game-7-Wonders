"""
Per-player state tracking.

Every peer keeps one PlayerState for itself and one for each other peer; the
others are rebuilt from the public ACTION_ANNOUNCE log 
"""

from collections import Counter
from dataclasses import dataclass, field

import cards as db

STARTING_COINS = 3
DISCARD_COINS = 3


@dataclass
class PlayerState:
    peer_id: int
    seat: int
    wonder: db.Wonder
    coins: int = STARTING_COINS
    hand: list = field(default_factory=list)          # private: list[Card]
    built: list = field(default_factory=list)         # public: list[Card], in build order
    stages_built: int = 0                             # public: wonder stages completed
    military_vp: int = 0                              # sum of war tokens (+1/+3/+5 wins, -1 losses)
    defeat_tokens: int = 0                            # number of -1 tokens (Strategists Guild)

    # ---- wonder ----------------------------------------------------------
    @property
    def wonder_name(self) -> str:
        return self.wonder.name

    @property
    def wonder_side(self) -> str:
        return self.wonder.side

    def get_built_stages(self) -> list:
        # Completed wonder stages.
        return list(self.wonder.stages[: self.stages_built])

    @property
    def built_stages(self) -> list:
        return self.get_built_stages()

    @property
    def next_stage(self):
        # The next buildable Stage, or None if the board is complete.
        if self.stages_built >= len(self.wonder.stages):
            return None
        return self.wonder.stages[self.stages_built]

    # ---- queries ----
    def has_built(self, card_name: str) -> bool:
        return any(c.name == card_name for c in self.built)

    def can_chain(self, card: db.Card) -> bool:
        """True if an already-built card makes `card` free (chain_from)."""
        return any(self.has_built(n) for n in card.chain_from)

    def count_color(self, color: str) -> int:
        return sum(1 for c in self.built if c.color == color)

    @property
    def shields(self) -> int:
        # Total military shields from red cards and wonder stages.
        total = 0
        effects = [e for c in self.built for e in c.effects]
        effects += [e for s in self.built_stages for e in s.effects]
        for e in effects:
            if e["kind"] == "shields":
                total += e["amount"]
        return total

    @property
    def production(self):
        """
        fixed = Counter of resources always produced
        choices = list of (options, sellable)
        for either/or producers. Trade-discount and special effects excluded.
        """
        fixed = Counter({self.wonder.starting_resource: 1})
        choices = []
        effects = [e for c in self.built for e in c.effects]
        effects += [e for s in self.built_stages for e in s.effects]
        for e in effects:
            if e["kind"] == "produce":
                fixed.update(e["resources"])
            elif e["kind"] == "produce_choice":
                choices.append((e["options"], e["sellable"]))
        return fixed, choices

    @property
    def science_symbols(self) -> Counter:
        # Fixed science symbols
        out = Counter()
        for c in self.built:
            for e in c.effects:
                if e["kind"] == "science":
                    out[e["symbol"]] += 1
        return out

    @property
    def science_wildcards(self) -> int:
        n = sum(1 for c in self.built for e in c.effects if e["kind"] == "science_any")
        n += sum(1 for s in self.built_stages for e in s.effects if e["kind"] == "science_any")
        return n

    # ---- mutation ----
    def gain_coins(self, n: int) -> None:
        self.coins += n

    def pay_coins(self, n: int) -> None:
        if n > self.coins:
            raise ValueError(f"peer {self.peer_id} cannot pay {n} coins (has {self.coins})")
        self.coins -= n

    def build_card(self, card: db.Card, coins_paid: int = 0) -> None:
        # Record a BUILD: pay coins (card cost + purchases), add card, apply flat coin effects.
        self.pay_coins(coins_paid)
        self.built.append(card)
        for e in card.effects:
            if e["kind"] == "coins":
                self.gain_coins(e["amount"])

    def build_wonder_stage(self, coins_paid: int = 0) -> db.Stage:
        # Record a WONDER_STAGE: advance one stage, apply flat coin effects.
        stage = self.next_stage
        if stage is None:
            raise ValueError("wonder already complete")
        self.pay_coins(coins_paid)
        self.stages_built += 1
        for e in stage.effects:
            if e["kind"] == "coins":
                self.gain_coins(e["amount"])
        return stage

    def discard_for_coins(self) -> None:
        self.gain_coins(DISCARD_COINS)

    def add_military_token(self, value: int) -> None:
        # Record one war token. 
        # (military.apply_military_results does the same thing by updating military_vp / defeat_tokens directly.)
        # so might change later
        self.military_vp += value
        if value < 0:
            self.defeat_tokens += 1

    @property
    def military_score(self) -> int:
        return self.military_vp

    # ---- public view ----
    def public_view(self) -> dict:
        # Everything other peers may know (hand excluded)."""
        return {
            "peer_id": self.peer_id,
            "seat": self.seat,
            "wonder_board": self.wonder.name,
            "wonder_side": self.wonder.side,
            "coins": self.coins,
            "built": [c.name for c in self.built],
            "stages_built": self.stages_built,
            "shields": self.shields,
            "military_vp": self.military_vp,
            "defeat_tokens": self.defeat_tokens,
        }


def create_players(setup) -> dict:
    # PlayerState for every seat of a GameSetup, keyed by peer_id
    return {
        pid: PlayerState(peer_id=pid, seat=seat, wonder=setup.wonders[seat])
        for seat, pid in enumerate(setup.ring)
    }


def players_by_seat(players: dict) -> dict:
    # Same PlayerState objects re-keyed by seat.
    return {p.seat: p for p in players.values()}


def deal_age(setup, players: dict, age: int) -> None:
    # Give each player their 7-card hand for age.
    for pid, p in players.items():
        p.hand = setup.hand(age, p.seat)