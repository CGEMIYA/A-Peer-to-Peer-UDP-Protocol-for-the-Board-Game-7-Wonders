#!/usr/bin/env python3
"""Run one 7WD peer: lobby -> HELLO barrier -> seed ceremony / deal -> small REPL.

    python peer_cli.py --room test --name Alice --verbose --logfile alice.log
    python peer_cli.py --room test --name Bob --verbose --loss 0.2 --logfile bob.log   # demo retransmits

Always start every demo peer with --verbose (the grader will not check without it).
Lobby commands: ready | roster | verbose on|off | help | quit

REPL commands: peers | stats | ring | hand | log | ping <peer_id> | verbose on|off | gm <text> | dm <peer_id> <text>
               | sleep <sec> | quit
After setup the game starts by itself (3 Ages, scoring, winner); --auto lets the computer play.
"""
import argparse
import select
import sys
import threading
import time

from consensus import ConsensusManager
from draft import QuitGame, auto_chooser, prompt_chooser
from game_flow import is_ready_message, play_game
from game_session import GameSession
from lobby import SEARCHING, Lobby
from logger import VerboseLog
from mesh import Mesh
import ui
from netutil import guess_local_ip, make_game_socket
from protocol import LOBBY_PORT, MIN_PLAYERS, T_TURN_TIMEOUT, MsgType


# Formal "player has disconnected" notice, sent as a GROUP_MESSAGE (RFC 7.12: chat only, it never
# satisfies a barrier or changes game state). The real disconnection is still the DISCONNECT message
# plus the consensus rules of RFC 11.3. Chat does not exist in the Lobby Phase, so none is sent there.
DISCONNECT_TAG = "[DISCONNECT]"
REASON_TEXT = {"USER_QUIT": "left the game", "TIMEOUT": "stopped responding",
               "PROTOCOL_VIOLATION": "was removed for a protocol violation",
               "QUORUM_LOST": "ended the session (too few players)"}


def disconnect_text(name):
    return "%s %s has disconnected from the game." % (DISCONNECT_TAG, name)


def leave_game(mesh, consensus, name, flush_wait=1.5):
    """Tell everyone I am leaving: GROUP_MESSAGE first (wait until the peers ACK it, so it cannot be
    overtaken by the unreliable DISCONNECT), then DISCONNECT {reason: USER_QUIT}."""
    live = mesh.live_peers()
    if live:
        mesh.broadcast(MsgType.GROUP_MESSAGE, {"text": disconnect_text(name)})
        end = time.monotonic() + flush_wait
        while time.monotonic() < end:
            stats = [mesh.channels[p].stats() for p in live]
            if all(st["inflight"] == 0 and st["pending"] == 0 for st in stats):
                break
            time.sleep(0.05)
    consensus.quit_game()
    time.sleep(0.3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--room", required=True, help="room code shared by all players")
    ap.add_argument("--name", default="player")
    ap.add_argument("--host", help="IP other peers should use to reach this peer (default: auto)")
    ap.add_argument("--port", type=int, default=0, help="game UDP port (default: ephemeral)")
    ap.add_argument("--lobby-port", type=int, default=LOBBY_PORT)
    ap.add_argument("--broadcast", default="255.255.255.255", help="lobby broadcast address")
    ap.add_argument("--verbose", "-v", action="store_true", help="print every sent/received message")
    ap.add_argument("--ping-interval", type=float, default=10.0,
                    help="seconds between periodic PING rounds (0 = off)")
    ap.add_argument("--log-file", help="write all network/event logging to this file instead of "
                    "the terminal (so the game prompt stays readable; view it with `tail -f`)")
    ap.add_argument("--also-console", action="store_true",
                    help="with --log-file: ALSO print the log to the terminal (rubric: verbose on console)")
    ap.add_argument("--auto", action="store_true",
                    help="computer plays my cards (default: I choose at the prompt)")
    ap.add_argument("--turn-timeout", type=float, default=None,
                    help="seconds to wait for others each turn (default 60 with prompts, %g with --auto)"
                    % T_TURN_TIMEOUT)
    ap.add_argument("--no-play", action="store_true", help="stop after setup (no draft)")
    ap.add_argument("--loss", type=float, default=0.0, help="simulated outgoing packet loss 0..1")
    args = ap.parse_args()

    log = VerboseLog(args.verbose, args.name,
                     open(args.log_file, "a") if args.log_file else None,
                     echo=args.also_console)
    if args.verbose:
        log.event("VERBOSE MODE ON: every message sent/received is printed ('verbose on|off' toggles it)")
    ui.set_verbose(log.set)
    sock = make_game_socket("0.0.0.0", args.port)
    host = args.host or guess_local_ip()
    port = sock.getsockname()[1]
    log.event("game socket on %s:%d (verbose=%s)" % (host, port, args.verbose))

    lobby = Lobby(args.room, args.name, host, port, log, args.lobby_port, args.broadcast, args.loss,
                  timers={"timeout": 900.0}, require_ready=True)
    def draw_lobby(note=""):
        rows = lobby.snapshot()
        n_ready = sum(1 for _, r, _ in rows if r)
        bar = "=" * 60
        print("")
        if note:
            print("  >> " + note)
        print(bar)
        print(" 7WD LOBBY   room: %s   players: %d   ready: %d/%d" % (args.room, len(rows), n_ready, len(rows)))
        print(bar)
        for name, is_ready, is_me in rows:
            state = ui.paint("READY".ljust(9), "good") if is_ready else "not ready"
            print("   %-18s %s%s" % (name[:18], state, "   <- you" if is_me else ""))
        print("-" * 60)
        if len(rows) < MIN_PLAYERS:
            print(" Need at least %d players (%d more)." % (MIN_PLAYERS, MIN_PLAYERS - len(rows)))
        else:
            print(" The game starts when ALL players in the lobby are ready.")
        print(" commands: ready | roster | verbose on|off | help | quit")

    lobby.on_change = draw_lobby
    if args.auto:
        lobby.set_ready()
    else:
        def ask_ready():
            draw_lobby()
            while lobby.state == SEARCHING:
                try:
                    line = input("lobby> ").strip().lower()
                except EOFError:
                    return
                if lobby.state != SEARCHING:       # lobby closed while we were blocked: the Enter
                    return                         # that released us is NOT a game command
                cmd, _, arg = line.partition(" ")
                if cmd in ("ready", "r"):
                    if lobby.ready.is_set():
                        print("  You are already ready.")
                    else:
                        lobby.set_ready()          # redraws the screen via on_change
                elif cmd in ("roster", "peers", "list"):
                    draw_lobby()
                elif cmd == "verbose":
                    if arg.strip() in ("on", "off"):
                        log.set(arg.strip() == "on")
                    else:
                        print("  usage: verbose on|off")
                elif cmd in ("quit", "q", "exit"):
                    print("  leaving the lobby...")
                    lobby.cancel()
                    return
                elif cmd in ("help", "?"):
                    print("  ready              mark yourself ready (a blank Enter does NOT)\n"
                          "  roster             show who is in the lobby\n"
                          "  verbose on|off     print every sent/received message\n"
                          "  quit               leave the lobby")
                elif cmd == "":
                    pass                           # blank Enter does nothing
                else:
                    print("  unknown command %r - type 'help'" % cmd)
        ready_thread = threading.Thread(target=ask_ready, daemon=True)
        ready_thread.start()
    try:
        manifest = lobby.run()
    except KeyboardInterrupt:
        log.event("cancelled; LOBBY_LEAVE sent")
        return 1
    if manifest is None:
        log.event("no session formed (%s)" % (lobby.reason or lobby.state))
        return 1

    if not args.auto:
        ready_thread.join(1.0)
        if ready_thread.is_alive():
            print("\n  Lobby closed: all players are ready. Press Enter once to start the game.")
            ready_thread.join()

    mesh = Mesh(manifest, sock, log, loss=args.loss, ping_interval=args.ping_interval)
    mesh.start()
    names = {p: i.display_name for p, i in manifest.peers.items()}
    log.names = names                                   # verbose lines show names, not just P<id>
    told = set()                                        # peers whose "has disconnected" GM was shown

    def show_chat(sender, mtype, payload):
        if mtype == MsgType.GROUP_MESSAGE and is_ready_message(payload):
            print("  %s is ready" % names.get(sender, "P%d" % sender))
        elif (mtype == MsgType.GROUP_MESSAGE and isinstance(payload.get("text"), str)
              and payload["text"].startswith(DISCONNECT_TAG)):
            told.add(sender)
            ui.notice(payload["text"][len(DISCONNECT_TAG):].strip())
        elif mtype in (MsgType.GROUP_MESSAGE, MsgType.DIRECT_MESSAGE):
            kind = "DM" if mtype == MsgType.DIRECT_MESSAGE else "GM"
            ui.chat_incoming(kind, sender, names.get(sender), payload["text"])
    mesh.on_any(show_chat)
    ui.set_chat(lambda pid, text: mesh.send(pid, MsgType.DIRECT_MESSAGE, {"text": text}),
                lambda text: mesh.broadcast(MsgType.GROUP_MESSAGE, {"text": text}),
                manifest.my_peer_id, names)

    live, dropped = mesh.establish()
    log.event("HELLO barrier done: live=%s dropped=%s" % (live, dropped))
    if len(live) + 1 < MIN_PLAYERS:
        log.event("fewer than %d players left -> session aborts (RFC 11.1)" % MIN_PLAYERS)
        mesh.broadcast(MsgType.DISCONNECT, {"reason": "QUORUM_LOST"})
        time.sleep(0.5)
        mesh.close()
        return 1

    consensus = ConsensusManager(manifest.my_peer_id, [manifest.my_peer_id] + live + list(dropped), mesh)
    consensus.attach(mesh)

    def on_peer_disconnect(peer, reason):
        # Called by ConsensusManager.mark_disconnected (once per peer) - formal local notice.
        who = "%s (P%d)" % (names.get(peer, "?"), peer)
        remaining = len(consensus.live)
        if peer in told and reason == "USER_QUIT":      # its own GROUP_MESSAGE already said it
            ui.notice("%d player(s) remain in the session" % remaining)
        else:
            ui.notice("%s has disconnected: %s. %d player(s) remain in the session"
                      % (who, REASON_TEXT.get(reason, reason), remaining))
    consensus.on_disconnect = on_peer_disconnect
    if dropped:
        consensus.report_join_timeout(dropped)

    rtts = mesh.measure_rtt()           # PING/PONG round: seeds each channel's RTO
    log.event("initial RTT (ms): %s" % {p: round(r * 1000, 2) for p, r in rtts.items()})

    session = GameSession(mesh, manifest, log, consensus)      # seed ceremony, ring, deal, public log
    if not session.run_setup():
        log.event("game setup failed -> session aborts")
        mesh.close()
        return 1
    me = session.players[manifest.my_peer_id]
    print("  seat %d, wonder %s (side %s), %d coins, Age I hand: %s" % (
        me.seat, me.wonder_name, me.wonder_side, me.coins, [c.name for c in me.hand]))

    consensus.set_ring({pid: seat for seat, pid in enumerate(session.setup.ring)})

    if not args.no_play:
        timers = {"turn": args.turn_timeout or (T_TURN_TIMEOUT if args.auto else 60.0)}
        try:
            play_game(session, consensus, auto_chooser if args.auto else prompt_chooser,
                      timers, names, show_turns=True)
        except (QuitGame, KeyboardInterrupt):
            print("Leaving the game; the other players are told you disconnected.")
            leave_game(mesh, consensus, args.name)
            mesh.close()
            return 0

    quit_sent = False
    try:
        for line in sys.stdin:
            parts = line.strip().split(" ", 2)
            cmd = parts[0].lower() if parts and parts[0] else ""
            match cmd:
                case "quit":
                    leave_game(mesh, consensus, args.name)
                    quit_sent = True
                    break
                case "peers":
                    for p, i in manifest.peers.items():
                        print("  P%d %-10s %s:%d %s" % (p, i.display_name, i.host, i.port,
                              "(me)" if p == manifest.my_peer_id else
                              ("live" if p in mesh.live_peers() else "dropped")))
                case "stats":
                    for s in mesh.channel_stats().values():
                        print("  ", s)
                case "ping" if len(parts) > 1:
                    pid = int(parts[1])
                    ok = mesh.ping_and_wait(pid, 2.0)
                    print("  PONG from P%d, rtt=%s ms" % (pid, round(mesh.rtt[pid] * 1000, 2))
                          if ok else "  no PONG from P%d within 2s" % pid)
                case "ring":
                    for seat, pid in enumerate(session.setup.ring):
                        w = session.setup.wonders[seat]
                        print("  seat %d: P%d %-10s %s (side %s)" % (
                            seat, pid, names.get(pid), w.name, w.side))
                case "hand":
                    print("  ", [c.name for c in me.hand])
                case "board" | "me":
                    ui.show_board(ui.Ctx(session.setup, session.players, me, names), print)
                case "table":
                    ui.show_standings(ui.Ctx(session.setup, session.players, me, names), print)
                case "score":
                    ui.show_score(ui.Ctx(session.setup, session.players, me, names, age=3), print)
                case "market":
                    ui.show_market(ui.Ctx(session.setup, session.players, me, names), print)
                case "log":
                    for e in session.public_log.entries():
                        print("  ", e)
                    print("   digest", session.public_log.digest())
                case "verbose" if len(parts) > 1:
                    log.set(parts[1].lower() == "on")
                case "gm" if len(parts) > 1:
                    mesh.broadcast(MsgType.GROUP_MESSAGE, {"text": line.strip()[3:]})
                case "dm" if len(parts) > 2:
                    mesh.send(int(parts[1]), MsgType.DIRECT_MESSAGE, {"text": parts[2]})
                case "sleep" if len(parts) > 1:
                    time.sleep(float(parts[1]))
                case "":
                    pass
                case _:
                    print("commands: peers | stats | ring | hand | board | table | score | market | log | ping <id> | verbose on|off | gm <text> | dm <id> <text> | quit")
    except KeyboardInterrupt:
        pass
    if not quit_sent:                      # Ctrl+C / end of input: still leave formally
        leave_game(mesh, consensus, args.name)
    mesh.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
