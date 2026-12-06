"""
Runs a whole game after GameSession.run_setup().

    Age I -> AGE_END + military -> Age II -> AGE_END + military -> Age III
          -> AGE_END + military -> SCORE_REPORT -> verify -> GAME_END -> winner

"""
from draft import DraftEngine, auto_chooser
from military import (AgeEndCollector, apply_military_results, build_age_end,
                      error_code_for, resolve_military)
from player_state import players_by_seat
from protocol import MIN_PLAYERS, T_SCORE_TIMEOUT, MsgType
from scoring import CATEGORIES, ScoreCollector, build_game_end, compute_all_scores
import ui


READY_TEXT = "READY"     # sent as a GROUP_MESSAGE: no new message type, so the RFC catalog is unchanged


def is_ready_message(payload):
    return isinstance(payload, dict) and payload.get("text") == READY_TEXT


def ready(mesh, names=None, out=print, poll=2.0):
    """
    Broadcast READY, then wait until every live peer has done the same.
    Peers that drop meanwhile stop being
    waited for. False if fewer than MIN_PLAYERS remain.
    """
    names = names or {}
    mesh.broadcast(MsgType.GROUP_MESSAGE, {"text": READY_TEXT})
    shown = None
    while True:
        peers = mesh.live_peers()
        got, missing = mesh.wait_all(MsgType.GROUP_MESSAGE, peers, poll, match=is_ready_message)
        if not missing:
            return True
        if len(peers) + 1 < MIN_PLAYERS:
            return False
        if missing != shown:
            shown = missing
            out("Waiting for: " + ", ".join(names.get(p, "P%d" % p) for p in missing))


def _live_seats(setup, dead):
    return [s for s in range(setup.k) if s not in dead]


def end_of_age(engine, age, out=print, names=None):
    #AGE_END exchange, then resolve and apply this Age's war tokens
    session, setup, mesh = engine.session, engine.setup, engine.mesh
    by_seat = players_by_seat(session.players)
    with engine.state_lock:
        dead = engine.dead_seats()
        live = _live_seats(setup, dead)
        computed = {s: by_seat[s].shields for s in live}
    mine = build_age_end(engine.me, age)
    collector = AgeEndCollector(age, live, computed)
    collector.add_report(engine.me.seat, mine)
    session.public_log.record_age_end(session.my_id, mine)
    mesh.broadcast(MsgType.AGE_END, mine)

    got, missing = mesh.wait_all(MsgType.AGE_END, mesh.live_peers(), engine.t_turn,
                                 match=lambda pl: isinstance(pl, dict) and pl.get("age") == age)
    for peer, payload in got.items():
        seat = setup.seat_of(peer)
        session.public_log.record_age_end(peer, payload)
        problems = collector.add_report(seat, payload)
        if problems:
            engine._report(error_code_for(problems), peer, "AGE_END: " + "; ".join(problems))
    for peer in missing:
        engine._report("TIMEOUT", peer, "no AGE_END for age %d" % age)

    # Resolution uses MY computed shields (public state), so it never waits on a peer.
    with engine.state_lock:
        dead = engine.dead_seats()
        results = resolve_military(by_seat, list(range(setup.k)), age, sorted(dead))
        apply_military_results(by_seat, results)
    r = results.get(engine.me.seat)
    if r:
        out("Age %d military: %d shield(s); %+d vs left, %+d vs right (total war tokens %+d)"
            % (age, r["shields"], r["vs_left"], r["vs_right"], engine.me.military_vp))
    ctx = ui.Ctx(setup, session.players, engine.me, names or engine.names, age,
                 dead=engine.dead_seats())
    ui.military_table(results, ctx, age, out)


def final_scoring(engine, consensus=None, names=None, out=print):
    #SCORE_REPORT exchange, verification, GAME_END. Returns the GAME_END payload if all peers agree, else None.
    session, setup, mesh = engine.session, engine.setup, engine.mesh
    names = names or {}
    by_seat = players_by_seat(session.players)
    with engine.state_lock:
        dead = engine.dead_seats()
        live = _live_seats(setup, dead)
        scores = compute_all_scores(by_seat, list(range(setup.k)), sorted(dead))
        coins = {s: by_seat[s].coins for s in live}
    my_seat = engine.me.seat
    mine = {name: scores[my_seat][name] for name in CATEGORIES + ["total"]}

    collector = ScoreCollector(my_seat, live, scores, coins)
    collector.add_report(my_seat, mine)
    session.public_log.record_score_report(session.my_id, mine)
    mesh.broadcast(MsgType.SCORE_REPORT, mine)

    got, missing = mesh.wait_all(MsgType.SCORE_REPORT, mesh.live_peers(), T_SCORE_TIMEOUT)
    for peer, payload in got.items():
        session.public_log.record_score_report(peer, payload)
        problems = collector.add_report(setup.seat_of(peer), payload)
        if problems:
            engine._report("SCORE_MISMATCH", peer, "SCORE_REPORT: " + "; ".join(problems))
    for peer in missing:
        collector.drop(setup.seat_of(peer))
        if consensus is not None:
            consensus.report_score_missing(peer)
        else:
            engine._report("TIMEOUT", peer, "no SCORE_REPORT", drop=True)

    end = collector.try_game_end()
    if end is None:
        out("Scores do NOT agree across peers - see ERROR messages. My own calculation:")
        end = build_game_end({s: scores[s] for s in live}, coins)
        agreed = False
    else:
        mesh.broadcast(MsgType.GAME_END, end)
        agreed = True
    print_scoreboard(setup, scores, coins, end, names, agreed, out)
    return end if agreed else None


def print_scoreboard(setup, scores, coins, end, names, agreed, out=print):
    cols = CATEGORIES + ["total"]
    out("\nFINAL SCORES" + ("" if agreed else " (UNVERIFIED)"))
    out("  %-22s" % "player" + "".join("%11s" % c[:10] for c in cols) + "   coins")
    for row in end["final_scores"]:
        seat = row["seat"]
        pid = setup.peer_at(seat)
        label = "seat %d %s" % (seat, names.get(pid, "P%d" % pid))
        out("  %-22s" % label[:22] + "".join("%11d" % scores[seat][c] for c in cols)
            + "%8d" % coins[seat])
    w = end["winner_seat"]
    out("WINNER: seat %d %s (%d points)" % (w, names.get(setup.peer_at(w), "P%d" % setup.peer_at(w)),
                                            scores[w]["total"]))


def play_game(session, consensus=None, chooser=None, timers=None, names=None, out=print,
              show_turns=False):
    # Play three Ages and the final scoring. Returns the GAME_END dict if all peers agree, else None.
    engine = DraftEngine(session, chooser or auto_chooser, consensus, timers)
    engine.names = names or {}
    if show_turns:                                  # per-turn "what happened" report (UI only)
        engine.reporter = ui.TurnReporter(engine.names, out)
    for age in (1, 2, 3):
        out("\n=== AGE %d ===" % age)
        if not engine.play_age(age):
            out("Session aborted (fewer than 3 live players).")
            return None
        end_of_age(engine, age, out, names)
    return final_scoring(engine, consensus, names, out)
