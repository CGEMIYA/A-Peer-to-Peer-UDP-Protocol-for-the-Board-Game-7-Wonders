SCIENCE_SYMBOLS = ["TABLET", "COMPASS", "GEAR"]

CATEGORIES = ["military", "treasury", "wonder", "civilian",
              "scientific", "commercial", "guilds"]

class PlayerState:
    def __init__(self, seat, coins=0, built=None, wonder=None,
                 stages_built=0, military_vp=0, defeat_tokens=0):
        self.seat = seat                      # their seat number in the ring
        self.coins = coins                    # coins left at the end
        if built is None:
            built = []
        self.built = built                    # list of cards they built
        self.wonder = wonder                  # their wonder board (or None)
        self.stages_built = stages_built      # how many wonder stages are done
        self.military_vp = military_vp        # total of war tokens (+1/+3/+5/-1)
        self.defeat_tokens = defeat_tokens    # how many -1 tokens they have

    def get_built_stages(self):
        if self.wonder is None:
            return []
        return list(self.wonder.stages[0:self.stages_built])


def resolve_neighbors(seat, ring_seats, disconnected=[]):
    live = []
    for s in sorted(ring_seats):
        if s == seat or s not in disconnected:
            live.append(s)

    # Step 2: if I am alone, I have no neighbors.
    if len(live) < 2:
        return None, None

    my_position = live.index(seat)
    left = live[(my_position - 1) % len(live)]
    right = live[(my_position + 1) % len(live)]
    return left, right



def fixed_vp(thing):

    total = 0
    for effect in thing.effects:                 
        if effect["kind"] == "vp":               
            total = total + effect["amount"]      
    return total


def count_things(effect, owner, left, right):
    what = effect["what"]                       
    count = 0

    for who in effect["scope"]:                 
        if who == "SELF":
            player = owner
        elif who == "LEFT":
            player = left
        else:
            player = right

        if player is None:                       
            continue

        if what == "WONDER_STAGE":                
            count = count + player.stages_built
        elif what == "DEFEAT_TOKEN":              
            count = count + player.defeat_tokens
        else:                                     
            for card in player.built:
                if card.color in what:
                    count = count + 1
    return count


def per_card_vp(card, owner, left, right):
    total = 0
    for effect in card.effects:
        if effect["kind"] == "per_card":          # (reads a dict)
            how_many = count_things(effect, owner, left, right)
            total = total + how_many * effect["vp"]   # (reads a dict)
    return total

def score_military(p):
    return p.military_vp


def score_treasury(p):
    if p.coins < 0:
        return 0
    return p.coins // 3


def score_wonder(p):
    total = 0
    for stage in p.get_built_stages():
        total = total + fixed_vp(stage)
    return total


def score_civilian(p):
    total = 0
    for card in p.built:
        if card.color == "BLUE":
            total = total + fixed_vp(card)
    return total


def science_total(tablets, compasses, gears):
    smallest = min(tablets, compasses, gears)
    return tablets * tablets + compasses * compasses + gears * gears + 7 * smallest


def collect_science_effects(p, extra_cards):
    all_effects = []
    for card in p.built:
        for effect in card.effects:
            all_effects.append(effect)
    for stage in p.get_built_stages():
        for effect in stage.effects:
            all_effects.append(effect)
    for card in extra_cards:
        for effect in card.effects:
            all_effects.append(effect)
    return all_effects


def score_scientific(p, extra_cards=[]):
    tablets = 0
    compasses = 0
    gears = 0
    wildcards = 0

    for effect in collect_science_effects(p, extra_cards):
        if effect["kind"] == "science":                   # (reads a dict)
            symbol = effect["symbol"]                     # (reads a dict)
            if symbol == "TABLET":
                tablets = tablets + 1
            elif symbol == "COMPASS":
                compasses = compasses + 1
            else:
                gears = gears + 1
        elif effect["kind"] == "science_any":             # (reads a dict)
            wildcards = wildcards + 1

    best = 0
    for a in range(wildcards + 1):
        for b in range(wildcards - a + 1):
            c = wildcards - a - b
            score = science_total(tablets + a, compasses + b, gears + c)
            if score > best:
                best = score
    return best


def score_commercial(p, left, right):
    total = 0
    for card in p.built:
        if card.color == "YELLOW":
            total = total + per_card_vp(card, p, left, right)
    return total


def score_guilds(p, left, right, extra_cards=[]):
    total = 0
    for card in p.built:
        if card.color == "PURPLE":
            total = total + per_card_vp(card, p, left, right)
    for card in extra_cards:
        total = total + per_card_vp(card, p, left, right)
    return total


def has_copy_guild(p):
    for stage in p.get_built_stages():
        for effect in stage.effects:
            if effect["kind"] == "copy_neighbor_guild":   # (reads a dict)
                return True
    return False


def get_copyable_guilds(left, right):
    names = []
    cards = []
    for neighbor in [left, right]:
        if neighbor is None:
            continue
        for card in neighbor.built:
            if card.color == "PURPLE" and card.name not in names:
                names.append(card.name)
                cards.append(card)

    ordered = []
    for name in sorted(names):
        for card in cards:
            if card.name == name:
                ordered.append(card)
    return ordered


def best_guild_and_science(p, left, right):
    options = [[]]
    if has_copy_guild(p):
        for card in get_copyable_guilds(left, right):
            options.append([card])

    best_guild = 0
    best_science = 0
    best_sum = -1
    for extra in options:
        g = score_guilds(p, left, right, extra)
        s = score_scientific(p, extra)
        if g + s > best_sum or (g + s == best_sum and s > best_science):
            best_sum = g + s
            best_guild = g
            best_science = s
    return best_guild, best_science


def calculate_final_score(p, left, right):
    guilds, scientific = best_guild_and_science(p, left, right)

    report = {}
    report["military"] = score_military(p)
    report["treasury"] = score_treasury(p)
    report["wonder"] = score_wonder(p)
    report["civilian"] = score_civilian(p)
    report["scientific"] = scientific
    report["commercial"] = score_commercial(p, left, right)
    report["guilds"] = guilds

    total = 0
    for name in CATEGORIES:
        total = total + report[name]
    report["total"] = total
    return report


def compute_all_scores(players, ring_seats, disconnected=[]):
    results = {}
    for seat in ring_seats:
        if seat in disconnected:
            continue                       # disconnected players get no score
        left_seat, right_seat = resolve_neighbors(seat, ring_seats, disconnected)

        left = None
        if left_seat is not None:
            left = players[left_seat]
        right = None
        if right_seat is not None:
            right = players[right_seat]

        results[seat] = calculate_final_score(players[seat], left, right)
    return results

def validate_report_shape(report):
    if type(report) != dict:
        return False
    for name in CATEGORIES + ["total"]:
        if name not in report:
            return False
        value = report[name]
        if type(value) != int:         # (also rejects True/False)
            return False
    return True


def verify_score_report(received, computed):
    if not validate_report_shape(received):
        return ["malformed report"]

    problems = []

    their_sum = 0
    for name in CATEGORIES:
        their_sum = their_sum + received[name]
    if received["total"] != their_sum:
        problems.append("total " + str(received["total"]) +
                        " != sum of categories " + str(their_sum))

    for name in CATEGORIES + ["total"]:
        if received[name] != computed[name]:
            problems.append(name + ": reported " + str(received[name]) +
                            ", computed " + str(computed[name]))
    return problems


def determine_winner(scores, coins):
    best_total = -999999
    best_coins = -999999

    for seat in scores:
        total = scores[seat]["total"]
        if total > best_total or (total == best_total and coins[seat] > best_coins):
            best_total = total
            best_coins = coins[seat]

    tied = []
    for seat in sorted(scores):
        if scores[seat]["total"] == best_total and coins[seat] == best_coins:
            tied.append(seat)
    return tied[0], tied


def build_game_end(scores, coins):
    winner, tied = determine_winner(scores, coins)
    final_scores = []
    for seat in sorted(scores):
        final_scores.append({"seat": seat,
                             "total": scores[seat]["total"],
                             "coins": coins[seat]})
    return {"winner_seat": winner, "final_scores": final_scores}


class ScoreCollector:

    def __init__(self, my_seat, live_seats, computed, coins):
        self.my_seat = my_seat
        self.live = list(live_seats)    # players we are still waiting for
        self.computed = computed        # MY calculation of everyone's score
        self.coins = coins              # needed for the tie-break
        self.received = {}              # seat -> report they sent
        self.mismatches = {}            # seat -> list of problems found
        self.game_end_sent = False      # makes sure GAME_END is sent only once

    def add_report(self, seat, report):
        if seat not in self.live:
            return []                   # unknown or dropped player: ignore
        if seat in self.received:       # a duplicate (e.g. resent packet)
            if seat in self.mismatches:
                return self.mismatches[seat]
            return []
        self.received[seat] = report
        problems = verify_score_report(report, self.computed[seat])
        if len(problems) > 0:
            self.mismatches[seat] = problems
        return problems

    def missing(self):
        waiting = []
        for seat in sorted(self.live):
            if seat not in self.received:
                waiting.append(seat)
        return waiting

    def drop(self, seat):
        if seat in self.live:
            self.live.remove(seat)
        if seat in self.received:
            del self.received[seat]
        if seat in self.mismatches:
            del self.mismatches[seat]

    def all_agree(self):
        return len(self.missing()) == 0 and len(self.mismatches) == 0

    def try_game_end(self):
        if self.game_end_sent or not self.all_agree():
            return None
        self.game_end_sent = True

        live_scores = {}
        live_coins = {}
        for seat in self.live:
            live_scores[seat] = self.computed[seat]
            live_coins[seat] = self.coins[seat]
        return build_game_end(live_scores, live_coins)