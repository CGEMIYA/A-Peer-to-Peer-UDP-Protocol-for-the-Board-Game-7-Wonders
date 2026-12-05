from scoring import resolve_neighbors

# Points for WINNING a battle, by Age. Losing is always -1.
WIN_POINTS = {1: 1, 2: 3, 3: 5}
LOSS_POINTS = -1


# ==========================================================================
# STEP 1: COUNT SHIELDS
# ==========================================================================
def count_shields(p):
    total = 0

    # Shields printed on built cards.
    for card in p.built:
        for effect in card.effects:
            if effect["kind"] == "shields":        
                total = total + effect["amount"]      

    # Shields printed on built wonder stages.
    for stage in p.get_built_stages():
        for effect in stage.effects:
            if effect["kind"] == "shields":        
                total = total + effect["amount"]   

    return total



def battle_points(my_shields, other_shields, age):
    if my_shields > other_shields:
        return WIN_POINTS[age]
    elif my_shields < other_shields:
        return LOSS_POINTS
    else:
        return 0

def resolve_military(players, ring_seats, age, disconnected=[]):
    shields = {}
    for seat in ring_seats:
        if seat not in disconnected:
            shields[seat] = count_shields(players[seat])

    results = {}
    for seat in ring_seats:
        if seat in disconnected:
            continue

        left_seat, right_seat = resolve_neighbors(seat, ring_seats, disconnected)

        vs_left = 0
        vs_right = 0
        if left_seat is not None:
            vs_left = battle_points(shields[seat], shields[left_seat], age)
        if right_seat is not None:
            vs_right = battle_points(shields[seat], shields[right_seat], age)

        # How many battles did I lose? (Needed for Strategists Guild.)
        defeats = 0
        if vs_left == LOSS_POINTS:
            defeats = defeats + 1
        if vs_right == LOSS_POINTS:
            defeats = defeats + 1

        result = {}
        result["shields"] = shields[seat]
        result["left_seat"] = left_seat
        result["right_seat"] = right_seat
        result["vs_left"] = vs_left
        result["vs_right"] = vs_right
        result["points"] = vs_left + vs_right
        result["defeats"] = defeats
        results[seat] = result

    return results


def apply_military_results(players, results):
    for seat in results:
        players[seat].military_vp = players[seat].military_vp + results[seat]["points"]
        players[seat].defeat_tokens = players[seat].defeat_tokens + results[seat]["defeats"]



def build_age_end(p, age):
    """The contents of MY AGE_END message: {"age": 1, "shields": 3}."""
    return {"age": age, "shields": count_shields(p)}


def verify_age_end(received, my_computed_shields, expected_age):
    if type(received) != dict:
        return ["malformed: not a dict"]
    if "age" not in received or "shields" not in received:
        return ["malformed: missing age or shields"]
    if type(received["age"]) != int or type(received["shields"]) != int:
        return ["malformed: age and shields must be whole numbers"]

    problems = []
    if received["age"] != expected_age:
        problems.append("age " + str(received["age"]) +
                        " but expected " + str(expected_age))
    if received["shields"] != my_computed_shields:
        problems.append("shields: reported " + str(received["shields"]) +
                        ", computed " + str(my_computed_shields))
    return problems


def error_code_for(problems):
    """Pick the ERROR code for a non-empty problem list."""
    if len(problems) > 0 and problems[0].startswith("malformed"):
        return "MALFORMED_MESSAGE"
    return "AGE_MISMATCH"



class AgeEndCollector:
    def __init__(self, age, live_seats, computed_shields):
        self.age = age
        self.live = list(live_seats)
        self.computed_shields = computed_shields  
        self.received = {}                       
        self.mismatches = {}      
                         
    def add_report(self, seat, report):
        if seat not in self.live:
            return []
        if seat in self.received:                  # duplicate (resent packet)
            if seat in self.mismatches:
                return self.mismatches[seat]
            return []
        self.received[seat] = report
        problems = verify_age_end(report, self.computed_shields[seat], self.age)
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

    def is_complete(self):
        """True when every live player has sent an AGE_END."""
        return len(self.missing()) == 0
