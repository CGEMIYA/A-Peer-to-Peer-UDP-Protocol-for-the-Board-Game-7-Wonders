# Connects game-state modules to the network layer.

import threading

import public_log as plog
import seed_ceremony as sc
from game_setup import derive_game_setup
from player_state import create_players, deal_age
from protocol import MIN_PLAYERS, T_SEED_TIMEOUT, MsgType


class GameSession:
    def __init__(self, mesh, manifest, log, consensus=None):
        self.consensus = consensus      # ConsensusManager: seed-barrier misses go through it (RFC 11.3)
        self.mesh = mesh
        self.log = log
        self.my_id = manifest.my_peer_id
        self.setup = None
        self.players = None
        self.public_log = None
        self.errors = []                    # (sender, payload) of every ERROR received
        self._pending = []                  # ACTION_ANNOUNCEs that arrived before setup finished
        self._lock = threading.Lock()
        mesh.on(MsgType.ACTION_ANNOUNCE, self._on_action)
        mesh.on(MsgType.ERROR, self._on_error)

    # ---- ERROR ----
    def send_error(self, code, offending_peer, detail):
        # offending_peer is a seat once the ring exists during the seed ceremony
        self.log.event("ERROR %s offending_peer=%s: %s" % (code, offending_peer, detail))
        self.mesh.broadcast(MsgType.ERROR, {"code": code, "offending_peer": offending_peer,
                                            "detail": detail})

    def _on_error(self, sender, mtype, payload):
        self.errors.append((sender, payload))
        self.log.event("received ERROR from P%d: %s" % (sender, payload))

    # ---- seed ceremony ----
    def run_setup(self, timeout=T_SEED_TIMEOUT) -> bool:
        # Run the full ceremony. False = session cannot continue
        mesh = self.mesh
        c = sc.SeedCeremony(self.my_id, [self.my_id] + mesh.live_peers())

        mesh.broadcast(MsgType.SEED_COMMIT, c.my_commit_payload())
        got, missing = mesh.wait_all(MsgType.SEED_COMMIT, mesh.live_peers(), timeout)
        self._feed(c, got, c.on_commit)
        self._drop_missing(c, missing, "SEED_COMMIT")
        if not self._enough(c):
            return False

        mesh.broadcast(MsgType.SEED_REVEAL, c.my_reveal_payload(),
                       to=[p for p in c.live_peers if p != self.my_id])
        got, missing = mesh.wait_all(MsgType.SEED_REVEAL, [p for p in c.live_peers if p != self.my_id],
                                     timeout)
        self._feed(c, got, c.on_reveal)
        self._drop_missing(c, missing, "SEED_REVEAL")
        if not self._enough(c):
            return False

        seed = c.seed()
        self.setup = derive_game_setup(seed, c.live_peers)
        self.log.event("seed ok; ring=%s; my seat=%d, wonder=%s %s" % (
            list(self.setup.ring), self.setup.seat_of(self.my_id),
            self.setup.wonders[self.setup.seat_of(self.my_id)].name,
            self.setup.wonders[self.setup.seat_of(self.my_id)].side))

        others = [p for p in c.live_peers if p != self.my_id]
        mesh.broadcast(MsgType.RING_CONFIRM, self.setup.ring_confirm_payload(self.my_id), to=others)
        got, missing = mesh.wait_all(MsgType.RING_CONFIRM, others, timeout)
        mismatch = False
        for peer, payload in got.items():
            if not self.setup.check_ring_confirm(peer, payload):
                mismatch = True
                self.send_error("RING_MISMATCH", peer,
                                "RING_CONFIRM %s != my derivation %s"
                                % (payload, self.setup.ring_confirm_payload(peer)))
        self._drop_missing(c, missing, "RING_CONFIRM")
        if mismatch or not self._enough(c):
            return False

        self.players = create_players(self.setup)
        deal_age(self.setup, self.players, 1)
        with self._lock:
            self.public_log = plog.PublicLog(self.setup)
            pending, self._pending = self._pending, []
        for sender, payload in pending:
            self._record(sender, payload)
        self.log.event("setup complete: %d players, Age I dealt" % self.setup.k)
        return True

    def _feed(self, ceremony, got, handler):
        for peer, payload in got.items():
            status = handler(peer, payload)
            if status == sc.COMMITMENT_MISMATCH and self.consensus is not None:
                # so one mismatch is enough: ERROR + DISCONNECTED
                self.consensus.report_seed_reveal_mismatch(
                    peer, "SEED_REVEAL does not match SEED_COMMIT")
                self.mesh.drop_peer(peer)
                ceremony.drop_peer(peer)
            elif status in (sc.COMMITMENT_MISMATCH, sc.MALFORMED_MESSAGE, sc.OUT_OF_PHASE):
                self.send_error(status, peer, "seed ceremony: %s" % status)
                self.mesh.drop_peer(peer)
                ceremony.drop_peer(peer)

    def _drop_missing(self, ceremony, missing, what):
        for peer in missing:
            self.log.event("no %s from P%d within timeout: dropping it (RFC 7.6)" % (what, peer))
            if self.consensus is not None and what in ("SEED_COMMIT", "SEED_REVEAL"):
                self.consensus.report_seed_missing(peer)     # ERROR TIMEOUT + DISCONNECTED
            else:
                self.send_error("TIMEOUT", peer, "missed %s barrier" % what)
            self.mesh.drop_peer(peer)
            ceremony.drop_peer(peer)

    def _enough(self, ceremony):
        if len(ceremony.live_peers) < MIN_PLAYERS:
            self.log.event("only %d live peers (< %d): session aborts (RFC 11.1)"
                           % (len(ceremony.live_peers), MIN_PLAYERS))
            return False
        return True

    # ---- Public Log feed ----
    def _on_action(self, sender, mtype, payload):
        with self._lock:
            if self.public_log is None:
                self._pending.append((sender, payload))
                return
        self._record(sender, payload)

    def _record(self, sender, payload):
        res = self.public_log.record_action(sender, payload)
        if res.status == plog.DUPLICATE:
            return
        if not res.ok:
            self.send_error(res.error_code, self.setup.seat_of(sender)
                            if sender in self.setup.ring else sender, res.detail)

    def announce_action(self, payload):
        """
        Record my own ACTION_ANNOUNCE in the Public Log, then broadcast it
        Raises ValueError if my own announcement would be illegal
        """
        res = self.public_log.record_action(self.my_id, payload)
        if not res.ok:
            raise ValueError("%s: %s" % (res.status, res.detail))
        self.mesh.broadcast(MsgType.ACTION_ANNOUNCE, payload)
