import os

import cards as db
import trading as tr
from game_setup import card_lookup, resolve_neighbors
from military import LOSS_POINTS, WIN_POINTS, battle_points
from scoring import CATEGORIES, compute_all_scores, score_scientific

PASS_DIRECTION = {1: "LEFT", 2: "RIGHT", 3: "LEFT"}
# Card/wonder effects the draft engine does not act on yet (shown honestly in the UI).
NOT_IMPLEMENTED = {"build_from_discard", "play_last_card"}
COLOR_ORDER = ["BROWN", "GREY", "BLUE", "YELLOW", "GREEN", "RED", "PURPLE"]

if os.name == "nt":
    os.system("")                          # switches on ANSI handling in Windows terminals

_ANSI = {"BROWN": "33", "GREY": "90", "BLUE": "94", "YELLOW": "93", "GREEN": "92",
         "RED": "91", "PURPLE": "95", "good": "92", "bad": "91", "warn": "93",
         "head": "96", "dim": "2"}


def paint(text, key):
    return "\033[%sm%s\033[0m" % (_ANSI[key], text)


def ctag(color):
    return paint("[%s]" % color, color)


# text helpers
def fmt_cost(cost):
    if not cost:
        return "free"
    parts = []
    if cost.get("coins"):
        parts.append("%dc" % cost["coins"])
    parts += ["%d %s" % (n, r) for r, n in cost.items() if r != "coins"]
    return " + ".join(parts)


def _resource_group(resources):
    s = set(resources)
    if s == set(db.RAW):
        return "raw materials"
    if s == set(db.MANUFACTURED):
        return "manufactured goods"
    return "/".join(resources)


def describe_effect(e):
    k = e["kind"]
    if k == "produce":
        txt = "makes " + " + ".join("%d %s" % (n, r) for r, n in e["resources"].items())
    elif k == "produce_choice":
        txt = "makes " + " or ".join(e["options"]) + " (one per turn)"
        if not e["sellable"]:
            txt += ", NOT sold to neighbours"
    elif k == "vp":
        txt = "+%d VP" % e["amount"]
    elif k == "shields":
        txt = "+%d shield%s (ATTACK)" % (e["amount"], "" if e["amount"] == 1 else "s")
    elif k == "science":
        txt = "science symbol %s" % e["symbol"]
    elif k == "science_any":
        txt = "science wildcard (counts as the best symbol)"
    elif k == "coins":
        txt = "+%d coins when built" % e["amount"]
    elif k == "trade_discount":
        sides = " & ".join(s.lower() for s in e["sides"])
        txt = "buy %s from %s neighbour for 1c" % (_resource_group(e["resources"]), sides)
    elif k == "per_card":
        what = e["what"]
        if what == "WONDER_STAGE":
            what_txt = "wonder stage"
        elif what == "DEFEAT_TOKEN":
            what_txt = "defeat token"
        else:
            what_txt = "/".join(c.lower() for c in what) + " card"
        names = {"SELF": "yours", "LEFT": "left's", "RIGHT": "right's"}
        scope = ", ".join(names[s] for s in e["scope"])
        gains = []
        if e["coins"]:
            gains.append("+%dc now" % e["coins"])
        if e["vp"]:
            gains.append("+%d VP at end" % e["vp"])
        txt = "%s per %s (%s)" % (" and ".join(gains), what_txt, scope)
    elif k == "build_from_discard":
        txt = "build a card from the discard pile for free"
    elif k == "free_build_each_age":
        txt = "one free build per Age"
    elif k == "play_last_card":
        txt = "play the 7th card of each Age"
    elif k == "copy_neighbor_guild":
        txt = "copy a neighbour's guild card"
    else:
        txt = k
    if k in NOT_IMPLEMENTED:
        txt += " [not in engine yet]"
    return txt


def describe_effects(effects):
    return "; ".join(describe_effect(e) for e in effects) or "-"


# context
class Ctx:

    def __init__(self, setup, players, me, names=None, age=None, turn=None,
                 dead=(), discard_pile=()):
        self.setup, self.players, self.me = setup, players, me
        self.names, self.age, self.turn = names or {}, age, turn
        self.dead, self.discard_pile = set(dead), list(discard_pile)
        self.by_seat = {p.seat: p for p in players.values()}
        l, r = resolve_neighbors(me.seat, range(setup.k), self.dead)
        self.left, self.right = self.by_seat.get(l), self.by_seat.get(r)

    def name(self, p):
        return self.names.get(p.peer_id, "P%d" % p.peer_id)

    def seat_name(self, seat):
        p = self.by_seat.get(seat)
        return self.name(p) if p else "seat %d" % seat

    def side_name(self, side):
        p = self.left if side == "LEFT" else self.right
        return "%s (%s)" % (side, self.name(p)) if p else side

    @classmethod
    def from_view(cls, v):
        return cls(v.setup, v.players, v.me, v.names, v.age, v.turn,
                   v.dead or (), v.discard_pile or ())


# board pieces
def production_text(p):
    fixed, choices = p.production
    parts = ["%d %s" % (n, r) for r, n in sorted(fixed.items())]
    for opts, sellable in choices:
        parts.append("(" + "/".join(opts) + (")" if sellable else ")*"))
    return ", ".join(parts) or "nothing"


def discount_text(p):
    out = []
    for c in list(p.built) + p.get_built_stages():
        for e in c.effects:
            if e["kind"] == "trade_discount":
                out.append("%s from %s" % (_resource_group(e["resources"]),
                                           "+".join(s.lower() for s in e["sides"])))
    return "; ".join(out) or "none (everything costs 2c)"


def science_text(p):
    t = c = g = w = 0
    for src in list(p.built) + p.get_built_stages():
        for e in src.effects:
            if e["kind"] == "science":
                t += e["symbol"] == "TABLET"
                c += e["symbol"] == "COMPASS"
                g += e["symbol"] == "GEAR"
            elif e["kind"] == "science_any":
                w += 1
    if not (t or c or g or w):
        return "none"
    return "TABLET %d, COMPASS %d, GEAR %d%s = %d pts" % (
        t, c, g, (", wild %d" % w) if w else "", score_scientific(p))


def stage_lines(p, ctx=None):
    lines = []
    for s in p.wonder.stages:
        done = s.index <= p.stages_built
        mark = paint("[X]", "good") if done else "[ ]"
        lines.append("   %s stage %d  cost %-22s -> %s" % (
            mark, s.index, fmt_cost(s.cost), describe_effects(s.effects)))
    return lines


def tableau_lines(p):
    by_color = {}
    for c in p.built:
        by_color.setdefault(c.color, []).append(c.name)
    lines = []
    for col in COLOR_ORDER:
        if col in by_color:
            lines.append("   %s %s" % (ctag(col) + " " * (9 - len(col) - 2),
                                       ", ".join(by_color[col])))
    return lines or ["   (nothing built yet)"]


def show_board(ctx, out=print):
    """My own full board: wonder, stages, tableau, resources, trade prices, science."""
    me = ctx.me
    out(paint("== YOUR BOARD: %s ==" % ctx.name(me), "head"))
    out("  Wonder  : %s (side %s)   stages %d/%d   coins %d   military tokens %+d" % (
        me.wonder_name, me.wonder_side, me.stages_built, len(me.wonder.stages),
        me.coins, me.military_vp))
    for line in stage_lines(me):
        out(line)
    out("  Makes   : %s     (* = not sold to neighbours)" % production_text(me))
    out("  Shields : %d   (attack strength)" % me.shields)
    out("  Trading : %s" % discount_text(me))
    out("  Science : %s" % science_text(me))
    out("  Built   : %d card(s)" % len(me.built))
    for line in tableau_lines(me):
        out(line)


def show_player(ctx, p, out=print, title=None):
    out(paint("== %s: %s ==" % (title or "PLAYER", ctx.name(p)), "head"))
    out("  Wonder %s (%s) stages %d/%d | coins %d | shields %d | tokens %+d" % (
        p.wonder_name, p.wonder_side, p.stages_built, len(p.wonder.stages),
        p.coins, p.shields, p.military_vp))
    out("  Makes  : %s" % production_text(p))
    out("  Science: %s" % science_text(p))
    for line in tableau_lines(p):
        out(line)


def standings_lines(ctx):
    lines = ["  %-4s %-12s %-22s %5s %7s %6s %s" % (
        "seat", "player", "wonder", "coins", "shields", "tokens",
        " ".join(c.ljust(6) for c in COLOR_ORDER))]
    for seat in sorted(ctx.by_seat):
        p = ctx.by_seat[seat]
        tag = " (you)" if p is ctx.me else (" (gone)" if seat in ctx.dead else "")
        counts = " ".join(str(p.count_color(c)).ljust(6) for c in COLOR_ORDER)
        lines.append("  %-4d %-12s %-22s %5d %7d %+6d %s%s" % (
            seat, ctx.name(p)[:12], "%s %s %d/%d" % (p.wonder_name, p.wonder_side,
                                                     p.stages_built, len(p.wonder.stages)),
            p.coins, p.shields, p.military_vp, counts, tag))
    return lines


def show_standings(ctx, out=print):
    out(paint("== TABLE ==", "head"))
    for line in standings_lines(ctx):
        out(line)
    out("  tokens = war tokens earned so far; the colour columns count built cards")


# trading
def market_lines(ctx):
    """What each neighbour can sell me and what I would pay (the auto-trade price list)."""
    me = ctx.me
    lines = []
    for side, nb in (("LEFT", ctx.left), ("RIGHT", ctx.right)):
        if nb is None:
            continue
        fixed, choices = tr.seller_supply(nb)
        items = []
        for r in db.RESOURCES:
            n = tr.max_units(nb, r)
            if n:
                star = "*" if fixed.get(r, 0) < n else ""
                items.append("%s x%d%s @%dc" % (r, n, star, tr.unit_price(me, r, side)))
        lines.append("  %-5s %-10s sells: %s" % (side, ctx.name(nb)[:10], ", ".join(items) or "nothing"))
    return lines


def show_market(ctx, out=print):
    out(paint("== TRADE MARKET (prices for YOU) ==", "head"))
    out("  You make: %s" % production_text(ctx.me))
    out("  Your discounts: %s" % discount_text(ctx.me))
    for line in market_lines(ctx):
        out(line)
    out("  * = either/or producer: only one of its options per turn. Trades are automatic:")
    out("    when you build, the cheapest purchase plan is chosen and RESOURCE_QUERY/OFFER/BUY run for you.")


def purchase_lines(plan, ctx):
    return ["buy %d %s from %s @%dc = %dc" % (
        p.qty, p.resource, ctx.side_name(p.side), p.unit_price, p.total) for p in plan.purchases]


def realization_text(r, ctx, card=None):
    if r is None:
        return None
    me = ctx.me
    if r.kind == "chain":
        src = [n for n in (card.chain_from if card else ()) if me.has_built(n)]
        return "FREE (chain from %s)" % (", ".join(src) or "a built card")
    if r.kind == "pass":
        return "FREE (Olympia: one free build per Age)"
    if r.kind == "discard":
        return "+3 coins"
    bits = purchase_lines(r.plan, ctx)
    own_coin = r.coins - r.plan.coins
    if own_coin:
        bits.insert(0, "pay %dc to the bank" % own_coin)
    if not bits:
        if card is not None and not card.cost:
            return "FREE"
        return "FREE (your own production covers it)"
    head = "AUTO-TRADE " if r.plan.purchases else ""
    return "%s%s => total %dc (you have %d)" % (head, "; ".join(bits), r.coins, me.coins)


def why_not(card_or_stage, ctx, is_stage=False):
    """Short reason a BUILD / STAGE is impossible."""
    me = ctx.me
    if not is_stage and me.has_built(card_or_stage.name):
        return "already built"
    cost = card_or_stage.cost
    need = {r: n for r, n in cost.items() if r != "coins"}
    blockers = [r for r, n in need.items()
                if tr.plan_purchase({r: n}, me, ctx.left, ctx.right) is None]
    if blockers:
        return "not enough %s (your production + what neighbours sell falls short)" % ", ".join(blockers)
    plan = tr.plan_purchase(need, me, ctx.left, ctx.right)
    total = cost.get("coins", 0) + (plan.coins if plan else 0)
    return "needs %dc, you have %d" % (total, me.coins)


# military
def war_outcome(mine, other, age):
    pts = battle_points(mine, other, age)
    if pts > 0:
        return paint("WIN %+d" % pts, "good")
    if pts < 0:
        return paint("LOSE %+d" % pts, "bad")
    return "TIE  0"


def war_lines(ctx, extra_shields=0):
    age = ctx.age or 1
    me = ctx.me
    mine = me.shields + extra_shields
    lines = []
    for side, nb in (("LEFT", ctx.left), ("RIGHT", ctx.right)):
        if nb is None:
            continue
        need = ""
        if mine <= nb.shields:
            need = "  (need +%d shield%s to win)" % (nb.shields - mine + 1,
                                                   "" if nb.shields - mine + 1 == 1 else "s")
        lines.append("  vs %-5s %-10s %d vs %d  -> %s%s" % (
            side, ctx.name(nb)[:10], mine, nb.shields, war_outcome(mine, nb.shields, age), need))
    return lines


def show_war(ctx, out=print):
    age = ctx.age or 1
    out(paint("== MILITARY (if Age %d ended now) ==" % age, "head"))
    out("  Win pays +%d VP this Age, a loss costs %d, a tie 0. Your shields: %d, war tokens so far: %+d"
        % (WIN_POINTS[age], LOSS_POINTS, ctx.me.shields, ctx.me.military_vp))
    for line in war_lines(ctx):
        out(line)


def military_table(results, ctx, age, out=print):
    out(paint("== AGE %d MILITARY RESULTS ==" % age, "head"))
    out("  %-4s %-12s %7s  %-18s %-18s %6s %7s" % (
        "seat", "player", "shields", "vs left", "vs right", "pts", "tokens"))
    for seat in sorted(results):
        r = results[seat]
        p = ctx.by_seat[seat]

        def cell(opp, pts):
            if opp is None:
                return "-"
            return "%s %+d" % (ctx.seat_name(opp)[:10], pts)
        out("  %-4d %-12s %7d  %-18s %-18s %+6d %+7d%s" % (
            seat, ctx.name(p)[:12], r["shields"],
            cell(r["left_seat"], r["vs_left"]), cell(r["right_seat"], r["vs_right"]),
            r["points"], p.military_vp, "  <- you" if p is ctx.me else ""))


# score
def show_score(ctx, out=print):
    out(paint("== PROJECTED SCORE (if the game ended now) ==", "head"))
    try:
        scores = compute_all_scores(ctx.by_seat, list(range(ctx.setup.k)), sorted(ctx.dead))
    except Exception as exc:                      # presentation must never crash the game
        out("  (could not compute: %s)" % exc)
        return
    cols = CATEGORIES + ["total"]
    out("  %-12s" % "player" + "".join("%11s" % c[:10] for c in cols))
    for seat in sorted(scores):
        p = ctx.by_seat[seat]
        out("  %-12s" % (ctx.name(p)[:11] + ("*" if p is ctx.me else "")) +
            "".join("%11d" % scores[seat][c] for c in cols))
    out("  (* = you; treasury counts coins/3, military counts tokens earned so far)")


def show_wonder(ctx, out=print):
    from draft import stage_realization           # lazy: draft imports ui lazily too
    me = ctx.me
    out(paint("== WONDER: %s side %s ==" % (me.wonder_name, me.wonder_side), "head"))
    for line in stage_lines(me):
        out(line)
    nxt = me.next_stage
    if nxt is None:
        out("  Wonder complete.")
    else:
        r = stage_realization(me, ctx.left, ctx.right)
        out("  Next (stage %d): %s" % (nxt.index, realization_text(r, ctx) if r
                                       else "not possible now - " + why_not(nxt, ctx, True)))


def show_discards(ctx, out=print):
    out(paint("== DISCARD PILE (%d) ==" % len(ctx.discard_pile), "head"))
    out("  " + (", ".join(c.name for c in ctx.discard_pile) or "empty"))


# ---------------------------------------------------------------- the turn screen
def _card_block(i, card, opts, ctx):
    b, w = opts["BUILD"], opts["WONDER_STAGE"]
    lines = ["  %d) %-20s %s  cost: %s" % (i, card.name, ctag(card.color), fmt_cost(card.cost)),
             "       effect : %s" % describe_effects(card.effects)]
    if card.chain_from:
        lines.append("       chain  : free if you built %s" % " or ".join(card.chain_from))
    if card.chain_to:
        lines.append("       unlocks: %s (free later)" % ", ".join(card.chain_to))
    lines.append("       BUILD  : %s" % (realization_text(b, ctx, card) if b
                                        else paint("not possible - " + why_not(card, ctx), "dim")))
    shields = sum(e["amount"] for e in card.effects if e["kind"] == "shields")
    if b and shields:
        lines.append("       ATTACK : shields %d -> %d" % (ctx.me.shields, ctx.me.shields + shields))
        lines += ["       " + l.strip() for l in war_lines(ctx, shields)]
    return lines


def show_turn(ctx, view, out=print):
    me, age = ctx.me, ctx.age
    to_side = PASS_DIRECTION[age]
    from_side = "RIGHT" if to_side == "LEFT" else "LEFT"
    out("")
    out(paint("=" * 12 + " AGE %d - TURN %d/6 " % (age, ctx.turn) + "=" * 12, "head"))
    out("  Hand passes %s this Age (you receive from %s)." % (to_side, from_side))
    out("  YOU %s | %s (%s) stage %d/%d | coins %d | shields %d | tokens %+d" % (
        ctx.name(me), me.wonder_name, me.wonder_side, me.stages_built, len(me.wonder.stages),
        me.coins, me.shields, me.military_vp))
    out("  Makes: %s | Trade: %s" % (production_text(me), discount_text(me)))
    for side, nb in (("LEFT", ctx.left), ("RIGHT", ctx.right)):
        if nb is not None:
            out("  %-5s %-10s coins %d | shields %d | stage %d/%d | makes: %s" % (
                side, ctx.name(nb)[:10], nb.coins, nb.shields, nb.stages_built,
                len(nb.wonder.stages), production_text(nb)))
    out(paint("  -- market (you pay) --", "dim"))
    for line in market_lines(ctx):
        out(line)
    out(paint("  -- war if Age %d ended now --" % age, "dim"))
    for line in war_lines(ctx):
        out(line)
    out(paint("  -- your hand --", "dim"))
    for i, card in enumerate(view.hand):
        for line in _card_block(i, card, view.options[card.name], ctx):
            out(line)
    nxt = me.next_stage
    if nxt is None:
        out("  WONDER : complete")
    else:
        w = next(iter(view.options.values()))["WONDER_STAGE"] if view.options else None
        out("  WONDER stage %d (cost %s -> %s):" % (nxt.index, fmt_cost(nxt.cost),
                                                   describe_effects(nxt.effects)))
        out("       W      : %s" % (realization_text(w, ctx) if w
                                    else paint("not possible - " + why_not(nxt, ctx, True), "dim")))
    out("  D = discard any card for +3 coins.")
    out("  Type '<index> <B|W|D>' to play, or 'help' for more screens. Chat: 'dm <id> <text>' / 'gm <text>'. 'verbose on|off' toggles message logging.")


HELP = """  commands (they only show info, nothing is sent):
    <index> <B|W|D>   play card: Build / Wonder stage / Discard   e.g. '2 b'
    hand              show this turn screen again
    me                your board (wonder stages, tableau, science, trade prices)
    left | right      a neighbour's board
    table             everyone's coins / shields / cards by colour
    market            what neighbours sell you and at what price
    war               shield comparison with both neighbours
    score             projected score if the game ended now
    wonder            wonder stages and the cost to build the next one
    discards          cards in the discard pile
    verbose on|off    print (or stop printing) every message sent/received by this peer
    quit              leave the game (asks to confirm; the others carry on without you)

  chat (sent to other players; never affects the game):
    dm <peer_id> <text>   direct message to one player   e.g. 'dm 2 nice build'
    gm <text>             message to everyone
    peers                 list peer ids"""


# ---- chat (DIRECT_MESSAGE / GROUP_MESSAGE, RFC 7WD-1 Section 7.12) ----
# peer_cli wires this up with set_chat(). Chat is display/transport only: it is never
# a barrier, never part of the Public Log and never changes game state.
_chat = {"dm": None, "gm": None, "me": None, "names": {}}
_prompting = [None]          # prompt text currently waiting for input, if any
_hooks = {"verbose": None}   # set_verbose(): runtime toggle of the RFC verbose mode (local only)


def set_verbose(toggle):
    """toggle(on: bool) switches verbose message logging on/off (peer_cli wires VerboseLog.set)."""
    _hooks["verbose"] = toggle


def notice(text, out=print):
    """A formal system notice (e.g. a player disconnected), without wrecking a waiting prompt."""
    out("\n" + paint("*** %s ***" % text, "warn"))
    if _prompting[0]:
        print(_prompting[0], end="", flush=True)


def set_chat(send_dm, send_gm, my_id, names):
    """send_dm(peer_id, text) / send_gm(text) do the actual network send."""
    _chat.update(dm=send_dm, gm=send_gm, me=my_id, names=names)


def chat_incoming(kind, sender, name, text, out=print):
    """Show a received chat line without wrecking a prompt that is waiting for input."""
    out("\n" + paint("[chat/%s] P%s (%s): %s" % (kind, sender, name, text), "good"))
    if _prompting[0]:
        print(_prompting[0], end="", flush=True)


def _ask(inp, prompt):
    _prompting[0] = prompt
    try:
        return inp(prompt)
    finally:
        _prompting[0] = None


def _handle_chat(line, out):
    """Handle 'dm <id> <text>' / 'gm <text>' / 'peers' / 'verbose on|off'. True if the line was handled."""
    words = line.strip().split(None, 2)
    cmd = words[0].lower() if words else ""
    if cmd == "verbose":                       # local switch, nothing is sent on the network
        arg = words[1].lower() if len(words) > 1 else ""
        if _hooks["verbose"] is None:
            out("  verbose mode is not available here")
        elif arg in ("on", "off"):
            _hooks["verbose"](arg == "on")
        else:
            out("  usage: verbose on|off")
        return True
    if cmd not in ("dm", "gm", "peers"):
        return False
    if _chat["dm"] is None:
        out("  chat is not available here")
        return True
    names, me = _chat["names"], _chat["me"]
    if cmd == "peers":
        for pid, nm in sorted(names.items()):
            out("  P%d %s%s" % (pid, nm, " (you)" if pid == me else ""))
    elif cmd == "gm":
        text = line.strip()[2:].strip()
        if not text:
            out("  usage: gm <text>")
        else:
            _chat["gm"](text)
            out("  [chat/GM sent]")
    else:
        try:
            pid, text = int(words[1]), words[2]
        except (IndexError, ValueError):
            out("  usage: dm <peer_id> <text>   (see 'peers')")
            return True
        if pid == me or pid not in names:
            out("  no such peer to message (see 'peers')")
        else:
            _chat["dm"](pid, text)
            out("  [chat/DM to P%d sent]" % pid)
    return True


def prompt_turn(view, inp=input, out=print):
    ctx = Ctx.from_view(view)
    show_turn(ctx, view, out)
    screens = {
        "me": lambda: show_board(ctx, out), "board": lambda: show_board(ctx, out),
        "left": lambda: show_player(ctx, ctx.left, out, "LEFT NEIGHBOUR") if ctx.left else out("  no left neighbour"),
        "right": lambda: show_player(ctx, ctx.right, out, "RIGHT NEIGHBOUR") if ctx.right else out("  no right neighbour"),
        "table": lambda: show_standings(ctx, out), "players": lambda: show_standings(ctx, out),
        "market": lambda: show_market(ctx, out), "trade": lambda: show_market(ctx, out),
        "war": lambda: show_war(ctx, out), "attack": lambda: show_war(ctx, out),
        "score": lambda: show_score(ctx, out),
        "wonder": lambda: show_wonder(ctx, out),
        "discards": lambda: show_discards(ctx, out),
        "hand": lambda: show_turn(ctx, view, out),
        "help": lambda: out(HELP), "?": lambda: out(HELP),
    }
    letters = {"B": "BUILD", "W": "WONDER_STAGE", "D": "DISCARD"}
    while True:
        line = _ask(inp, "choose> ")
        if line.strip().lower() in ("quit", "exit"):
            if _ask(inp, "  Leave the game? Others continue without you. (y/N): ").strip().lower() == "y":
                from draft import QuitGame
                raise QuitGame()
            continue
        if _handle_chat(line, out):
            continue
        parts = line.split()
        if not parts:
            continue
        if parts[0].lower() in screens:
            screens[parts[0].lower()]()
            continue
        try:
            card = view.hand[int(parts[0])]
            action = letters[parts[1].upper()]
        except (ValueError, IndexError, KeyError):
            out("  type '<index> <B|W|D>' (e.g. '2 b') or 'help'")
            continue
        o = view.options[card.name]
        if action != "DISCARD" and o[action] is None:
            is_stage = action == "WONDER_STAGE"
            out("  not possible: " + why_not(me_stage(ctx) if is_stage else card, ctx, is_stage))
            continue
        what = {"BUILD": "BUILD " + card.name,
                "WONDER_STAGE": "tuck %s under wonder stage %d" % (card.name, ctx.me.stages_built + 1),
                "DISCARD": "DISCARD %s (+3 coins)" % card.name}[action]
        detail = realization_text(o[action], ctx, card) if action != "DISCARD" else None
        out("  -> %s%s" % (what, ("  [" + detail + "]") if detail else ""))
        ans = _ask(inp, "  Enter = confirm, anything else = choose again: ").strip()
        if ans == "":
            return card.name, action


def me_stage(ctx):
    return ctx.me.next_stage


# per-turn report
class TurnReporter:
    """Prints what every player did this turn, including the trades that were made."""

    def __init__(self, names=None, out=print):
        self.names, self.out = names or {}, out

    def before(self, setup, players, dead, age, turn, actions, me_id):
        """Call BEFORE resolve_turn (it describes the start-of-turn state)."""
        me = players[me_id]
        ctx = Ctx(setup, players, me, self.names, age, turn, dead)
        coins_before = {p.peer_id: p.coins for p in players.values()}
        lines, income_me = [], []
        for peer in sorted(actions, key=lambda q: players[q].seat):
            pl, p = actions[peer], players[peer]
            who = ctx.name(p) + (" (you)" if peer == me_id else "")
            act = pl.get("action")
            if act == "BUILD":
                try:
                    card = card_lookup(pl["card_id"], age)
                    desc = "built %s %s: %s" % (card.name, ctag(card.color), describe_effects(card.effects))
                except (KeyError, TypeError):
                    desc = "built %r" % (pl.get("card_id"),)
            elif act == "WONDER_STAGE":
                idx = pl.get("stage_index")
                st = p.wonder.stages[idx - 1] if isinstance(idx, int) and 0 < idx <= len(p.wonder.stages) else None
                desc = "built wonder stage %s%s" % (idx, (": " + describe_effects(st.effects)) if st else "")
            elif act == "DISCARD":
                desc = "discarded a card for +3 coins"
            else:
                desc = "did something unrecognised"
            lines.append("  %-14s %s" % (who, desc))
            cp = pl.get("cost_paid") if isinstance(pl.get("cost_paid"), dict) else {}
            bought = cp.get("resources_bought") if isinstance(cp.get("resources_bought"), list) else []
            l, r = resolve_neighbors(p.seat, range(setup.k), set(dead))
            trade_total = 0
            for b in bought:
                try:
                    side = "LEFT" if b["from_seat"] == l else "RIGHT"
                    price = tr.unit_price(p, b["resource"], side)
                    cost = price * b["qty"]
                except (KeyError, TypeError):
                    continue
                trade_total += cost
                seller = ctx.seat_name(b["from_seat"])
                lines.append("      TRADE  bought %d %s from %s (%s) @%dc = %dc" % (
                    b["qty"], b["resource"], seller, side, price, cost))
                if b["from_seat"] == me.seat:
                    income_me.append("%s paid you %dc for %d %s" % (ctx.name(p), cost, b["qty"], b["resource"]))
            bank = cp.get("coins", 0) - trade_total if isinstance(cp.get("coins"), int) else 0
            if bank > 0:
                lines.append("      paid %dc to the bank" % bank)
        return {"lines": lines, "income": income_me, "coins": coins_before}

    def after(self, pre, setup, players, dead, age, turn, me_id, problems=()):
        ctx = Ctx(setup, players, players[me_id], self.names, age, turn, dead)
        out = self.out
        out("-- Age %d turn %d: what happened --" % (age, turn))
        for line in pre["lines"]:
            out(line)
        for line in pre["income"]:
            out(paint("  +  " + line, "good"))
        deltas = []
        for p in sorted(players.values(), key=lambda q: q.seat):
            d = p.coins - pre["coins"].get(p.peer_id, p.coins)
            deltas.append("%s %d (%+d)" % (ctx.name(p), p.coins, d))
        out("  coins: " + " | ".join(deltas))
        for peer, detail in problems:
            out(paint("  !! P%s: %s" % (peer, detail), "bad"))
        show_standings(ctx, out)
