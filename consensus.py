"""
consensus.py  --  Member 4
RFC 7WD-1 Sections 7.9, 11   (ERROR and DISCONNECT consensus)

"""

import secrets      # secrets.token_hex(8) makes 16 random hex characters
import threading

from protocol import MIN_PLAYERS, T_RESOURCE_TIMEOUT, MsgType

# allowed words
ERROR_CODES = ["COMMITMENT_MISMATCH", "RING_MISMATCH", "AGE_MISMATCH",
               "SCORE_MISMATCH", "MALFORMED_MESSAGE", "OUT_OF_PHASE", "TIMEOUT"]
DISCONNECT_REASONS = ["USER_QUIT", "QUORUM_LOST", "PROTOCOL_VIOLATION", "TIMEOUT"]

MISSED_TURNS_LIMIT = 2  

def check_error_payload(payload):
    """None if the ERROR payload looks fine, otherwise text saying what is wrong."""
    if type(payload) != dict:
        return "payload is not a dict"
    if payload.get("code") not in ERROR_CODES:
        return "unknown error code"
    if type(payload.get("offending_peer")) != int:
        return "offending_peer must be a whole number"
    if type(payload.get("detail")) != str:
        return "detail must be text"
    if "incident_id" in payload:
        incident_id = payload["incident_id"]
        if type(incident_id) != str or len(incident_id) != 16:
            return "incident_id must be 16 hex characters"
        for ch in incident_id:
            if ch not in "0123456789abcdef":
                return "incident_id must be lowercase hex"
    return None



class Incident:

    def __init__(self, incident_id, offender, detail):
        self.incident_id = incident_id
        self.offender = offender
        self.detail = detail
        self.reporters = []             
        self.test_state = "not_started"
        self.attempts = 0
        self.resolved = False          



class ConsensusManager:
    def __init__(self, my_id, all_ids, net, on_disconnect=None, verbose=True,
                 t_resource_timeout=T_RESOURCE_TIMEOUT, run_async=True):
        """
        my_id              : my own peer_id
        all_ids            : peer_ids of everybody in the session (including me)
        net                : the Mesh (see top of file)
        on_disconnect      : optional function(peer_id, reason), called when a
                             peer is removed (hand passing, scoring, ... can react)
        t_resource_timeout : seconds to wait for a PONG per attempt (RFC: 5)
        run_async          : True = suspect tests run in their own thread
                             (always True in the real game; tests set False)
        """
        self.my_id = my_id
        self.live = list(all_ids)       # peers still in the game (includes me)
        self.disconnected = {}          # peer_id -> reason
        self.net = net
        self.on_disconnect = on_disconnect
        self.verbose = verbose
        self.t_resource_timeout = t_resource_timeout
        self.run_async = run_async
        self.aborted = False            # True when fewer than 3 peers remain

        self.lock = threading.RLock()   # protects everything below
        self.missed_turns = {}          # peer_id -> consecutive missed barriers
        self.incidents = {}             # incident_id -> Incident

        self.seat_of_peer = {}          # peer_id -> seat (filled by set_ring)
        self.peer_of_seat = {}          # seat -> peer_id


    def log(self, text):
        logger = getattr(self.net, "log", None)
        if logger is not None:
            logger.event("consensus: " + text)       # Member 1's verbose logger
        elif self.verbose:
            print("[CONSENSUS peer " + str(self.my_id) + "] " + text)

    def attach(self, mesh):
        """Connect this manager to the Mesh: ERROR and DISCONNECT messages are
        routed to us, and the mesh reports failed channels / malformed packets
        to us.  (The two callbacks are set directly on the mesh object because
        Mesh only accepts them in its constructor. Member 1 could add a
        set_callbacks() method to make this cleaner.)"""
        mesh.on(MsgType.ERROR,
                lambda sender, mtype, payload: self.handle_error(sender, payload))
        mesh.on(MsgType.DISCONNECT,
                lambda sender, mtype, payload: self.handle_disconnect(sender, payload))
        mesh._on_channel_failed = self.on_channel_failed
        mesh._on_malformed = self.on_malformed

    def set_ring(self, seat_of_peer):
        """After RING_CONFIRM agrees: {peer_id: seat}. ERROR.offending_peer is a
        SEAT on the wire, so we convert."""
        with self.lock:
            self.seat_of_peer = dict(seat_of_peer)
            self.peer_of_seat = {}
            for peer in seat_of_peer:
                self.peer_of_seat[seat_of_peer[peer]] = peer

    def _to_wire(self, peer):
        if peer in self.seat_of_peer:
            return self.seat_of_peer[peer]
        return peer

    def _from_wire(self, number):
        if len(self.peer_of_seat) > 0:
            return self.peer_of_seat.get(number)
        return number

    def other_live_peers(self):
        others = []
        for peer in self.live:
            if peer != self.my_id:
                others.append(peer)
        return others

    def disconnected_seats(self):
        """Seats of disconnected peers, for scoring.py / military.py (they work
        with seats, not peer_ids)."""
        seats = []
        for peer in self.disconnected:
            if peer in self.seat_of_peer:
                seats.append(self.seat_of_peer[peer])
        return seats


    def send_error(self, code, offending_peer, detail, incident_id=None):
        """Broadcast an ERROR (reliable). Which code to use:
          COMMITMENT_MISMATCH : a reveal does not match its commitment
          RING_MISMATCH       : a RING_CONFIRM disagrees with mine
          AGE_MISMATCH        : an AGE_END shield count disagrees
          SCORE_MISMATCH      : a SCORE_REPORT disagrees
          MALFORMED_MESSAGE   : a message with missing/wrong fields
          OUT_OF_PHASE        : a message that arrived at the wrong time
          TIMEOUT             : someone missed a barrier or did not answer
        """
        if code not in ERROR_CODES:
            raise ValueError("unknown error code: " + str(code))
        payload = {"code": code,
                   "offending_peer": self._to_wire(offending_peer),
                   "detail": detail}
        if incident_id is not None:
            payload["incident_id"] = incident_id
        self.log("SENDING ERROR " + code + " about peer " + str(offending_peer) +
                 ": " + detail)
        self.net.broadcast(MsgType.ERROR, payload)

    def report_result(self, code, offending_peer, detail):
        """Convenience for other members' modules. seed_ceremony.py returns the
        strings "COMMITMENT_MISMATCH", "OUT_OF_PHASE", "MALFORMED_MESSAGE"
        (and "OK" / "DUPLICATE"). Pass that string here: real error codes are
        broadcast as ERROR, everything else is ignored. Returns True if sent."""
        if code in ERROR_CODES:
            self.send_error(code, offending_peer, detail)
            return True
        return False

    def on_malformed(self, sender, addr, reason):
        """Mesh calls this when a datagram or payload is malformed.
        `sender` is None when even the header was unreadable (then we cannot
        say who sent it, so we only log)."""
        with self.lock:
            if sender is not None and sender in self.live:
                self.send_error("MALFORMED_MESSAGE", sender, reason)
            else:
                self.log("malformed datagram from " + str(addr) + ": " + str(reason))

    def handle_error(self, sender, payload):
        """An ERROR arrived. Must NEVER crash us, whatever it contains."""
        try:
            with self.lock:
                problem = check_error_payload(payload)
                if problem is not None:
                    # Only log. Answering with another ERROR could start an
                    # endless back-and-forth between two peers.
                    self.log("ignored bad ERROR from " + str(sender) + ": " + problem)
                    return
                offender = self._from_wire(payload["offending_peer"])
                self.log("RECEIVED ERROR " + payload["code"] + " from peer " +
                         str(sender) + " about " + str(offender) + ": " + payload["detail"])

                # Only a TIMEOUT that carries an incident_id is part of 7.9.
                if payload["code"] == "TIMEOUT" and "incident_id" in payload:
                    if offender is not None:
                        self._handle_incident_report(sender, offender,
                                                     payload["incident_id"],
                                                     payload["detail"])
        except Exception as problem:
            self.log("error while handling an ERROR (ignored): " + str(problem))

    def mark_disconnected(self, peer, reason):
        """Remove a peer from the game. Returns True if newly removed.
        This is the ONE place where a peer becomes DISCONNECTED."""
        with self.lock:
            if peer == self.my_id or peer in self.disconnected:
                return False
            if reason not in DISCONNECT_REASONS:
                reason = "TIMEOUT"
            if peer in self.live:
                self.live.remove(peer)
            self.disconnected[peer] = reason
            self.log("PEER " + str(peer) + " MARKED DISCONNECTED (" + reason + ")")

            self.net.drop_peer(peer)                 # stop sending to it
            if self.on_disconnect is not None:
                self.on_disconnect(peer, reason)

            for incident in self.incidents.values():
                if incident.offender == peer:
                    incident.resolved = True

            # Fewer live peers can complete OTHER incidents (fewer to wait for).
            self._recheck_incidents()

            # RFC 11.1 / 11.3: not enough players left -> abort.
            if len(self.live) < MIN_PLAYERS and not self.aborted:
                self.aborted = True
                self.log("ONLY " + str(len(self.live)) + " PEERS LEFT, ABORTING SESSION")
                self.net.broadcast(MsgType.DISCONNECT, {"reason": "QUORUM_LOST"})
            return True

    def quit_game(self):
        """I am leaving on purpose: tell everyone."""
        self.log("I am quitting")
        self.net.broadcast(MsgType.DISCONNECT, {"reason": "USER_QUIT"})

    def handle_disconnect(self, sender, payload):
        """A DISCONNECT arrived. The RFC payload is only {"reason": ...}, so the
        SENDER is the one leaving. We never act on an optional "offending_peer"
        field about a third peer: each peer reaches its own conclusion."""
        if type(payload) != dict or payload.get("reason") not in DISCONNECT_REASONS:
            self.log("ignored bad DISCONNECT from " + str(sender))
            return
        about = payload.get("offending_peer")
        if about is not None and about != sender:
            self.log("peer " + str(sender) + " announced that peer " + str(about) +
                     " is disconnected (informational only, not acting on it)")
            return
        self.mark_disconnected(sender, payload["reason"])

    # ---------------- Case A: everybody can see it --------------------------
    def report_turn_barrier(self, committed):
        """Call after each CARD_COMMIT barrier (everyone committed, or
        T_TURN_TIMEOUT = 8 s passed). `committed` = list of peer_ids whose
        CARD_COMMIT I received, e.g. list(got) from mesh.wait_all().

        Missing ONE barrier = ERROR TIMEOUT only. Missing TWO IN A ROW =
        DISCONNECTED (RFC 11.3). A commit in between resets the counter."""
        with self.lock:
            for peer in self.other_live_peers():
                if peer in committed:
                    self.missed_turns[peer] = 0
                else:
                    misses = self.missed_turns.get(peer, 0) + 1
                    self.missed_turns[peer] = misses
                    self.send_error("TIMEOUT", peer,
                                    "missed CARD_COMMIT barrier (" + str(misses) + " in a row)")
                    if misses >= MISSED_TURNS_LIMIT:
                        self.mark_disconnected(peer, "TIMEOUT")

    def report_seed_missing(self, peer):
        """A SEED_COMMIT or SEED_REVEAL did not arrive within T_SEED_TIMEOUT.
        These barriers happen once, so ONE miss is enough."""
        with self.lock:
            self.send_error("TIMEOUT", peer, "missed SEED_COMMIT/SEED_REVEAL barrier")
            self.mark_disconnected(peer, "TIMEOUT")

    def report_seed_reveal_mismatch(self, peer, detail):
        """SHA256(nonce) in a SEED_REVEAL does not match the SEED_COMMIT.
        Everybody sees the same two messages, so everybody disconnects it."""
        with self.lock:
            self.send_error("COMMITMENT_MISMATCH", peer, detail)
            self.mark_disconnected(peer, "PROTOCOL_VIOLATION")

    def report_score_missing(self, peer):
        """No SCORE_REPORT within T_SCORE_TIMEOUT. ONE miss is enough.
        (Also call ScoreCollector.drop(seat) in scoring.py.)"""
        with self.lock:
            self.send_error("TIMEOUT", peer, "missed SCORE_REPORT barrier")
            self.mark_disconnected(peer, "TIMEOUT")

    def report_join_timeout(self, missing_peers):
        """HELLO/HELLO_ACK not completed within T_JOIN_TIMEOUT. mesh.establish()
        returns these as its 'dropped' list. If fewer than 3 remain, the
        session aborts (RFC 11.1)."""
        with self.lock:
            for peer in missing_peers:
                self.mark_disconnected(peer, "TIMEOUT")

    def start_incident(self, offender, detail):
        """I (the asker) got no RESOURCE_OFFER, even after re-sending the
        RESOURCE_QUERY once. I may NOT disconnect the neighbor myself.
        Start the corroboration procedure. Returns the new incident_id."""
        with self.lock:
            incident_id = secrets.token_hex(8)          # 8 bytes = 16 hex chars
            incident = Incident(incident_id, offender, detail)
            incident.test_state = "silent"              # my own failed tries count
            incident.reporters.append(self.my_id)
            self.incidents[incident_id] = incident
            self.log("NEW INCIDENT " + incident_id + " about peer " + str(offender))
            self.send_error("TIMEOUT", offender, detail, incident_id)
            self._check_consensus(incident)
            return incident_id

    def on_channel_failed(self, peer):
        """Mesh calls this when MY channel to `peer` hit RETRY_MAX. The RFC says
        this alone must not disconnect the peer (its other channels may be
        fine), so we use the same corroboration procedure."""
        with self.lock:
            if peer not in self.live:
                return
            self.log("WARNING: my channel to peer " + str(peer) +
                     " failed (RETRY_MAX). I will never send on it again.")
            for incident in self.incidents.values():
                if incident.offender == peer and not incident.resolved:
                    return                               # one open incident is enough
            self.start_incident(peer, "RETRY_MAX exceeded on my channel")

    def _handle_incident_report(self, sender, offender, incident_id, detail):
        """Someone's ERROR(TIMEOUT, incident_id) arrived. (lock already held)"""
        if sender not in self.live or sender == offender:
            return
        if offender == self.my_id:
            self.log("peer " + str(sender) + " claims that I am silent (incident " +
                     incident_id + ")")
            return
        if offender not in self.live:
            return                                       # already disconnected

        if incident_id in self.incidents:
            incident = self.incidents[incident_id]
            if incident.offender != offender:
                self.log("ignored report: incident_id reused for a different peer")
                return
        else:
            incident = Incident(incident_id, offender, detail)
            self.incidents[incident_id] = incident

        if sender not in incident.reporters:
            incident.reporters.append(sender)

        # First time I hear about it: run MY OWN test.
        if incident.test_state == "not_started":
            incident.test_state = "pinging"
            self._start_test(incident)

        self._check_consensus(incident)

    def _start_test(self, incident):
        if self.run_async:
            t = threading.Thread(target=self._run_test, args=(incident,), daemon=True)
            t.start()
        else:
            self._run_test(incident)

    def _run_test(self, incident):
        """MY OWN test: PING the suspect, wait up to 5 s; if no PONG, try ONE
        more time (RFC 7.9). Runs in its own thread, never holds the lock while
        waiting."""
        offender = incident.offender
        answered = False
        for attempt in (1, 2):
            with self.lock:
                if incident.resolved or offender not in self.live:
                    return
                incident.attempts = attempt
            self.log("incident " + incident.incident_id + ": PING attempt " +
                     str(attempt) + " to peer " + str(offender))
            if self.net.ping_and_wait(offender, self.t_resource_timeout):
                answered = True
                break

        with self.lock:
            if incident.resolved:
                return
            if answered:
                incident.test_state = "answered"
                self.log("incident " + incident.incident_id + ": peer " + str(offender) +
                         " ANSWERED my ping, so I will NOT back up the claim")
                return
            incident.test_state = "silent"
            if self.my_id not in incident.reporters:
                incident.reporters.append(self.my_id)
            self.log("incident " + incident.incident_id + ": peer " + str(offender) +
                     " is silent for me too, echoing the ERROR")
            self.send_error("TIMEOUT", offender, incident.detail, incident.incident_id)
            self._check_consensus(incident)

    def _check_consensus(self, incident):
        """Disconnect the offender once EVERY other live peer has reported the
        SAME incident_id (including me). (lock already held)"""
        if incident.resolved or incident.offender not in self.live:
            return
        for peer in self.live:
            if peer == incident.offender:
                continue                         # the suspect cannot vouch for itself
            if peer not in incident.reporters:
                return                           # still waiting for this one
        self.log("incident " + incident.incident_id + ": EVERY live peer agrees, "
                 "peer " + str(incident.offender) + " is gone")
        offender = incident.offender
        incident.resolved = True
        self.mark_disconnected(offender, "TIMEOUT")
        # Courtesy announcement (extra optional field, nobody must rely on it).
        self.net.broadcast(MsgType.DISCONNECT,
                           {"reason": "TIMEOUT",
                            "offending_peer": self._to_wire(offender)})

    def _recheck_incidents(self):
        for incident in list(self.incidents.values()):
            self._check_consensus(incident)

