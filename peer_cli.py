#!/usr/bin/env python3
"""Run one 7WD peer: lobby -> HELLO barrier -> seed ceremony / deal -> small REPL.

    python peer_cli.py --room cs-netwk-w3 --name Alice --verbose
    python peer_cli.py --room cs-netwk-w3 --name Bob --verbose --loss 0.2   # demo retransmits

REPL commands: peers | stats | ring | hand | log | ping <peer_id> | verbose on|off | gm <text> | dm <peer_id> <text>
               | sleep <sec> | quit
(the draft turns themselves are Member 3's engine, not wired in here yet.)
"""
import argparse
import sys
import time

from game_session import GameSession
from lobby import Lobby
from logger import VerboseLog
from mesh import Mesh
from netutil import guess_local_ip, make_game_socket
from protocol import LOBBY_PORT, MIN_PLAYERS, MsgType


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
    ap.add_argument("--loss", type=float, default=0.0, help="simulated outgoing packet loss 0..1")
    args = ap.parse_args()

    log = VerboseLog(args.verbose, args.name)
    sock = make_game_socket("0.0.0.0", args.port)
    host = args.host or guess_local_ip()
    port = sock.getsockname()[1]
    log.event("game socket on %s:%d (verbose=%s)" % (host, port, args.verbose))

    lobby = Lobby(args.room, args.name, host, port, log, args.lobby_port, args.broadcast, args.loss)
    try:
        manifest = lobby.run()
    except KeyboardInterrupt:
        log.event("cancelled; LOBBY_LEAVE sent")
        return 1
    if manifest is None:
        log.event("no session formed (%s)" % (lobby.reason or lobby.state))
        return 1

    mesh = Mesh(manifest, sock, log, loss=args.loss, ping_interval=args.ping_interval)
    mesh.start()
    names = {p: i.display_name for p, i in manifest.peers.items()}

    def show_chat(sender, mtype, payload):
        if mtype in (MsgType.GROUP_MESSAGE, MsgType.DIRECT_MESSAGE):
            kind = "DM" if mtype == MsgType.DIRECT_MESSAGE else "GM"
            print("[chat/%s] P%d (%s): %s" % (kind, sender, names.get(sender), payload["text"]))
    mesh.on_any(show_chat)

    live, dropped = mesh.establish()
    log.event("HELLO barrier done: live=%s dropped=%s" % (live, dropped))
    if len(live) + 1 < MIN_PLAYERS:
        log.event("fewer than %d players left -> session aborts (RFC 11.1)" % MIN_PLAYERS)
        mesh.close()
        return 1

    rtts = mesh.measure_rtt()           # PING/PONG round: seeds each channel's RTO
    log.event("initial RTT (ms): %s" % {p: round(r * 1000, 2) for p, r in rtts.items()})

    session = GameSession(mesh, manifest, log)      # seed ceremony, ring, deal, public log
    if not session.run_setup():
        log.event("game setup failed -> session aborts")
        mesh.close()
        return 1
    me = session.players[manifest.my_peer_id]
    print("  seat %d, wonder %s (side %s), %d coins, Age I hand: %s" % (
        me.seat, me.wonder_name, me.wonder_side, me.coins, [c.name for c in me.hand]))

    try:
        for line in sys.stdin:
            parts = line.strip().split(" ", 2)
            cmd = parts[0].lower() if parts and parts[0] else ""
            match cmd:
                case "quit":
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
                    print("commands: peers | stats | ring | hand | log | ping <id> | verbose on|off | gm <text> | dm <id> <text> | quit")
    except KeyboardInterrupt:
        pass
    time.sleep(0.3)
    mesh.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
