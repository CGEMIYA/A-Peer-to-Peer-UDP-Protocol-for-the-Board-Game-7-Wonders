"""Lobby Phase (RFC Sections 7.1-7.4): presence gossip, roster, start vote/ack.

Usage:
    lobby = Lobby(room_code, name, game_host, game_port, log)
    manifest = lobby.run()      # blocks; returns Manifest, or None (gave up / cancelled)

"""
import random
import select
import threading
import time
from dataclasses import dataclass

from netutil import make_lobby_socket
from protocol import (LOBBY_PORT, LOBBY_SENTINEL, LOBBY_TYPES, MAX_PLAYERS, MIN_PLAYERS,
                      T_LOBBY_ANNOUNCE_INTERVAL, T_LOBBY_QUIET, T_LOBBY_STALE,
                      T_LOBBY_TIMEOUT, MalformedPacket, MsgType, Packet, decode, encode,
                      lobby_id, new_lobby_peer_id, participants_hash, validate_payload)

SEARCHING, CLOSED, GAVE_UP, CANCELLED = "SEARCHING", "CLOSED", "GAVE_UP", "CANCELLED"
LINGER_SECONDS = 8.0       


@dataclass
class PeerInfo:
    peer_id: int           
    lobby_peer_id: str
    display_name: str
    host: str
    port: int


@dataclass
class Manifest:
    session_id: bytes
    my_peer_id: int
    peers: dict           


def derive_manifest(session_id, my_lobby_id, entries):
    """peer_id 1..k assigned by sorting lobby_peer_id ascending (Section 7.4)."""
    peers, mine = {}, None
    for i, lid in enumerate(sorted(entries), start=1):
        e = entries[lid]
        peers[i] = PeerInfo(i, lid, e["display_name"], e["host"], e["port"])
        if lid == my_lobby_id:
            mine = i
    return Manifest(session_id, mine, peers)


class Lobby:
    def __init__(self, room_code, display_name, game_host, game_port, log,
                 lobby_port=LOBBY_PORT, broadcast_addr="255.255.255.255",
                 loss=0.0, timers=None, require_ready=False):
        t = timers or {}
        self.t_announce = t.get("announce", T_LOBBY_ANNOUNCE_INTERVAL)
        self.t_stale = t.get("stale", T_LOBBY_STALE)
        self.t_quiet = t.get("quiet", T_LOBBY_QUIET)
        self.t_timeout = t.get("timeout", T_LOBBY_TIMEOUT)
        self.linger = t.get("linger", LINGER_SECONDS)
        self.require_ready = require_ready   # wait for every member to press ready before voting
        self.ready = threading.Event()
        self.session_id = lobby_id(room_code)
        self.my_id = new_lobby_peer_id()
        self.log = log
        self.lobby_port = lobby_port
        self.bcast = (broadcast_addr, lobby_port)
        self.loss = loss
        self.sock = None
        self.state = SEARCHING
        self.reason = ""
        self.roster = {self.my_id: {"display_name": display_name, "host": game_host,
                                    "port": game_port, "last_seen": None, "ready": False}}
        self._changed = 0.0
        self._proposal = None
        self._last_vote = 0.0
        self._votes = {}                
        self._ackers = {}               
        self._forced_deadline = None
        self._final = None               
        self._cancel = threading.Event()
        self.on_change = None            # on_change(note): roster / ready state changed (for the lobby screen)

    # ---------------------------------------------------------------- sending
    def _send(self, msg_type, payload):
        pkt = Packet(int(msg_type), self.session_id, LOBBY_SENTINEL, payload)
        if self.loss and random.random() < self.loss:
            self.log.packet("SEND", pkt, self.bcast, note="  [simulated loss: NOT sent]")
            return
        self.log.packet("SEND", pkt, self.bcast)
        try:
            self.sock.sendto(encode(pkt), self.bcast)
        except OSError as e:
            self.log.event("lobby sendto failed: %s" % e)

    def _presence(self):
        me = self.roster[self.my_id]
        self._send(MsgType.LOBBY_PRESENCE, {
            "lobby_peer_id": self.my_id, "display_name": me["display_name"],
            "host": me["host"], "port": me["port"], "ready": self.ready.is_set()})

    def leave(self):
        """Broadcast LOBBY_LEAVE once (best-effort)."""
        if self.sock:
            self._send(MsgType.LOBBY_LEAVE, {"lobby_peer_id": self.my_id})

    def set_ready(self):
        #The lobby keeps admitting players until everyone is ready
        self.ready.set()
        self.roster[self.my_id]["ready"] = True
        self._changed = time.monotonic()
        if self.sock:
            self._presence()
        self._changed_cb()

    def not_ready(self):
        return [k for k, e in self.roster.items() if not e.get("ready")]

    def cancel(self):
        self._cancel.set()

    def snapshot(self):
        """[(display_name, ready, is_me)] sorted by name, for drawing the lobby screen."""
        return sorted((e["display_name"], bool(e.get("ready")), k == self.my_id)
                      for k, e in list(self.roster.items()))

    def _changed_cb(self, note=""):
        if self.on_change:
            try:
                self.on_change(note)
            except Exception:
                pass

    # ------------------------------------------------------------------- main
    def run(self):
        self.sock = make_lobby_socket(self.lobby_port)
        t0 = time.monotonic()
        self._changed = t0
        last_announce = 0.0
        self.log.info("lobby: searching for players (room hash %s...)" % self.session_id.hex()[:8])
        try:
            while not self._cancel.is_set():
                now = time.monotonic()
                if now - last_announce >= self.t_announce:
                    self._presence()
                    last_announce = now
                self._prune(now)
                self._maybe_propose(now)
                manifest = self._check_closed()
                if manifest:
                    self.state = CLOSED
                    self.log.event("lobby CLOSED with %d peers; I am peer_id %d"
                                   % (len(manifest.peers), manifest.my_peer_id))
                    threading.Thread(target=self._linger, args=(t0,), daemon=True).start()
                    return manifest
                if self._check_timeout(now, t0):
                    return None
                self._poll(0.05, now)
            self.state = CANCELLED
            self.leave()
            self.sock.close()
            return None
        except BaseException:
            self.leave()
            raise

    def _linger(self, _t0):
        end = time.monotonic() + self.linger
        last = 0.0
        while time.monotonic() < end:
            now = time.monotonic()
            if now - last >= self.t_announce:
                self._presence()
                last = now
            self._poll(0.05, now)
        try:
            self.sock.close()
        except OSError:
            pass

    def _give_up(self, reason):
        self.state, self.reason = GAVE_UP, reason
        self.log.event("lobby: giving up - %s" % reason)
        self.leave()
        self.sock.close()
        return True

    def _check_timeout(self, now, t0):
        """T_LOBBY_TIMEOUT: force one final vote, or give up (Section 7.4)."""
        if self._forced_deadline is None:
            if now - t0 >= self.t_timeout:
                parts = sorted(self.roster)
                if self.require_ready and self.not_ready() and len(parts) >= MIN_PLAYERS:
                    return False
                if MIN_PLAYERS <= len(parts) <= MAX_PLAYERS:
                    self.log.event("lobby: T_LOBBY_TIMEOUT - forcing final START_VOTE")
                    self._propose(parts, now)
                    self._forced_deadline = now + self.t_timeout
                else:
                    return self._give_up("not enough players found (%d < %d)"
                                         % (len(parts), MIN_PLAYERS))
        elif now >= self._forced_deadline:
            return self._give_up("forced proposal did not reach full agreement")
        return False


    def _prune(self, now):
        stale = [k for k, e in self.roster.items()
                 if k != self.my_id and now - e["last_seen"] > self.t_stale]
        for k in stale:
            name = self.roster[k]["display_name"]
            del self.roster[k]
            self._changed = now
            self.log.info("lobby: pruned stale peer %s..." % k[:8])
            self._changed_cb("%s dropped out of the lobby (timed out)" % name)


    def _maybe_propose(self, now):
        parts = sorted(self.roster)
        if self._final is not None:
            return
        # reliability by re-proposal: repeat the vote until everyone has ACKed
        if (self._proposal is not None and now - self._last_vote >= self.t_quiet
                and (self._forced_deadline is not None or parts == self._proposal)):
            self._propose(self._proposal, now)
            return
        if self.require_ready and self.not_ready():
            return
        if (MIN_PLAYERS <= len(parts) <= MAX_PLAYERS and now - self._changed >= self.t_quiet
                and parts != self._proposal):
            self._propose(parts, now)

    def _propose(self, parts, now):
        self._proposal = list(parts)
        self._last_vote = now
        h = participants_hash(parts)
        self._votes[h] = list(parts)
        self._send(MsgType.LOBBY_START_VOTE, {"participants": list(parts)})
        self._ack(h)       

    def _ack(self, h):
      
        self._ackers.setdefault(h, set()).add(self.my_id)
        self._send(MsgType.LOBBY_START_ACK, {"participants_hash": h, "lobby_peer_id": self.my_id})

    def _check_closed(self):
        mine = self._my_participants()
        for h, parts in self._votes.items():
            if parts != mine:
                continue
            ackers = self._ackers.get(h, set())
            if set(parts) <= ackers or len(ackers) >= len(parts):
                self._final = list(parts)
                return derive_manifest(self.session_id, self.my_id,
                                       {k: self.roster[k] for k in parts})
        return None

    def _my_participants(self):
        return self._final if self._final is not None else sorted(self.roster)

    # --------------------------------------------------------------- receiving
    def _poll(self, timeout, now):
        try:
            r, _, _ = select.select([self.sock], [], [], timeout)
            if not r:
                return
            data, addr = self.sock.recvfrom(4096)
        except ConnectionResetError:
            return
        except (OSError, ValueError):
            return
        try:
            pkt = decode(data)
            if pkt.msg_type not in LOBBY_TYPES:
                return
            validate_payload(pkt.msg_type, pkt.payload)
        except MalformedPacket as e:
            self.log.event("lobby: malformed datagram from %s:%d: %s" % (addr[0], addr[1], e))
            return
        if pkt.session_id != self.session_id or pkt.sender_id != LOBBY_SENTINEL:
            return                          
        p = pkt.payload
        if p.get("lobby_peer_id") == self.my_id:
            return                          
        self.log.packet("RECV", pkt, addr)
        if pkt.msg_type == MsgType.LOBBY_PRESENCE:
            self._on_presence(p, now)
        elif pkt.msg_type == MsgType.LOBBY_LEAVE:
            gone = self.roster.pop(p["lobby_peer_id"], None) if self._final is None else None
            if gone is not None:
                self._changed = now
                self.log.info("lobby: peer %s... left" % p["lobby_peer_id"][:8])
                self._changed_cb("%s left the lobby" % gone["display_name"])
        elif pkt.msg_type == MsgType.LOBBY_START_VOTE:
            self._on_vote(p)
        elif pkt.msg_type == MsgType.LOBBY_START_ACK:
            key = p.get("lobby_peer_id") or "%s:%d" % addr
            self._ackers.setdefault(p["participants_hash"], set()).add(key)

    def _on_presence(self, p, now):
        if self._final is not None:
            return
        lid = p["lobby_peer_id"]
        new = {"display_name": p["display_name"], "host": p["host"], "port": int(p["port"]),
               "ready": bool(p.get("ready", False))}
        old = self.roster.get(lid)
        changed = old is None or any(old[k] != new[k] for k in new)
        note = ""
        if changed:
            self._changed = now
            if old is None:
                note = "%s joined the lobby" % new["display_name"]
                self.log.info("lobby: peer %s... (%s) joined; roster size %d"
                              % (lid[:8], new["display_name"], len(self.roster) + 1))
            elif old["ready"] != new["ready"]:
                note = "%s is %s" % (new["display_name"], "READY" if new["ready"] else "not ready")
                self.log.info("lobby: " + note)
        new["last_seen"] = now
        self.roster[lid] = new
        if changed:
            self._changed_cb(note)       # after the roster is updated, so the screen is current

    def _on_vote(self, p):
        parts = p["participants"]
        if not isinstance(parts, list) or not all(isinstance(x, str) for x in parts):
            return
        h = participants_hash(parts)
        self._votes[h] = list(parts)
        if parts == self._my_participants():   
            self._ack(h)                        
