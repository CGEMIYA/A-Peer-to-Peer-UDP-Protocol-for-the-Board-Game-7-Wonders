"""Full-mesh peer layer (RFC Section 4): ONE UDP game socket, one Channel per peer.

API for the other members
-------------------------
    mesh = Mesh(manifest, sock, log, on_channel_failed=cb, on_malformed=cb)
    mesh.start()
    live, dropped = mesh.establish()            # HELLO / HELLO_ACK barrier (7.5)

    mesh.send(peer_id, MsgType.X, {...})        # directed
    mesh.broadcast(MsgType.X, {...})            # N-1 unicast sends to live peers
    mesh.on(MsgType.X, handler)                 # handler(sender_id, msg_type, payload)
    mesh.on_any(handler)                        # same, every message type
    got, missing = mesh.wait_all(MsgType.X, peers, timeout, match=lambda p: ...)
    mesh.live_peers(); mesh.drop_peer(pid)      # drop_peer = mark DISCONNECTED
    mesh.ping(pid); mesh.measure_rtt(); mesh.ping_and_wait(pid, timeout)   # PING/PONG (Sec. 10)

Handlers run on ONE dispatcher thread, in per-channel order, so they may call
send()/broadcast() freely but should not block for long.
Reliable types go through the ARQ Channel; unreliable ones (PING, PONG,
DISCONNECT, LOBBY_*) are sent once with seq = 0 (see protocol.UNRELIABLE_TYPES).
"""
import queue
import random
import select
import threading
import time
import traceback

from channel import Channel
from protocol import (T_JOIN_TIMEOUT, MalformedPacket, MsgType, Packet, PayloadTooLarge,
                      decode, encode, is_reliable, validate_payload)


class Mesh:
    def __init__(self, manifest, sock, log, loss=0.0, on_channel_failed=None,
                 on_malformed=None, timers=None, ping_interval=0.0):
        self.manifest = manifest
        self.my_id = manifest.my_peer_id
        self.sock = sock
        self.log = log
        self.loss = loss                      # simulated outgoing loss (demo/testing)
        self._on_channel_failed = on_channel_failed
        self._on_malformed = on_malformed
        self._dropped = set()
        self._handlers = {}
        self._any_handlers = []
        self._inbox = queue.Queue()
        self._history = []                    # (sender, msg_type, payload) for wait_all
        self._cond = threading.Condition()
        self._running = threading.Event()
        self._threads = []
        self.ping_interval = ping_interval    # seconds between PING rounds; 0 = off
        self._ping_lock = threading.Lock()
        self._ping_sent = {}                  # (peer_id, sent_at_ms) -> monotonic send time
        self._last_ping_ms = 0
        self.rtt = {}                         # peer_id -> last measured RTT (seconds)
        self._pong_event = threading.Event()  # set on every PONG, used by measure_rtt
        self.channels = {}
        self._addr_peer = {}
        for pid, info in manifest.peers.items():
            if pid == self.my_id:
                continue
            addr = (info.host, info.port)
            self._addr_peer[addr] = pid
            self.channels[pid] = Channel(pid, addr, manifest.session_id, self.my_id,
                                         self._transmit, self._on_deliver,
                                         self._channel_failed, **(timers or {}))

    # -------------------------------------------------------------- lifecycle
    def start(self):
        self._running.set()
        targets = [self._recv_loop, self._timer_loop, self._dispatch_loop]
        if self.ping_interval > 0:
            targets.append(self._ping_loop)
        for target in targets:
            t = threading.Thread(target=target, daemon=True)
            t.start()
            self._threads.append(t)

    def close(self):
        self._running.clear()
        for t in self._threads:
            t.join(timeout=1.0)
        try:
            self.sock.close()
        except OSError:
            pass

    # ---------------------------------------------------------------- peers
    def live_peers(self):
        return sorted(p for p in self.channels if p not in self._dropped)

    def drop_peer(self, peer_id):
        """Mark a peer DISCONNECTED locally: stop sending, ignore its traffic."""
        if peer_id in self.channels and peer_id not in self._dropped:
            self._dropped.add(peer_id)
            self.channels[peer_id].abort()
            self.log.event("peer %d dropped from live set" % peer_id)

    def channel_stats(self):
        out = {}
        for p, c in self.channels.items():
            st = c.stats()
            r = self.rtt.get(p)
            st["last_rtt_ms"] = None if r is None else round(r * 1000, 2)
            out[p] = st
        return out

    # --------------------------------------------------------------- sending
    def send(self, peer_id, msg_type, payload=None):
        """Send one message to one peer. Returns False if it could not be queued."""
        payload = {} if payload is None else payload
        ch = self.channels.get(peer_id)
        if ch is None or peer_id in self._dropped:
            return False
        if is_reliable(msg_type):
            return ch.send(msg_type, payload)
        pkt = Packet(int(msg_type), self.manifest.session_id, self.my_id, payload)
        encode(pkt)                                    # size check
        self._transmit(pkt, ch.addr)
        return True

    def broadcast(self, msg_type, payload=None, to=None):
        """N-1 unicast sends. Returns the list of peers the message was queued for."""
        sent = []
        for pid in (self.live_peers() if to is None else to):
            if self.send(pid, msg_type, payload):
                sent.append(pid)
        return sent

    def _transmit(self, pkt, addr):
        peer = self._addr_peer.get(addr)
        try:
            data = encode(pkt)
        except PayloadTooLarge as e:
            self.log.event("not sent: %s" % e)
            return
        if self.loss and random.random() < self.loss:
            self.log.packet("SEND", pkt, addr, peer, "  [simulated loss: NOT sent]")
            return
        self.log.packet("SEND", pkt, addr, peer)
        try:
            self.sock.sendto(data, addr)
        except OSError as e:
            self.log.event("sendto %s failed: %s" % (addr, e))

    # ------------------------------------------------------------- receiving
    def on(self, msg_type, handler):
        self._handlers.setdefault(int(msg_type), []).append(handler)

    def on_any(self, handler):
        self._any_handlers.append(handler)

    def _recv_loop(self):
        while self._running.is_set():
            try:
                r, _, _ = select.select([self.sock], [], [], 0.05)
                if not r:
                    continue
                data, addr = self.sock.recvfrom(4096)
            except ConnectionResetError:
                continue
            except (OSError, ValueError):
                if not self._running.is_set():
                    break
                continue
            try:
                pkt = decode(data)
            except MalformedPacket as e:
                self.log.event("malformed datagram from %s:%d: %s" % (addr[0], addr[1], e))
                self._fire_malformed(None, addr, str(e))
                continue
            sender = pkt.sender_id
            if pkt.session_id != self.manifest.session_id or sender not in self.channels:
                self.log.event("ignored datagram from %s:%d (wrong session or unknown "
                               "sender id %d)" % (addr[0], addr[1], sender))
                continue
            self.log.packet("RECV", pkt, addr, sender)
            if sender in self._dropped:
                continue
            # PING/PONG are answered right here (not via the dispatcher queue) so the
            # measured RTT reflects the network, not how busy the game thread is.
            if pkt.msg_type == MsgType.PING:
                self._handle_ping(sender, pkt.payload)
            elif pkt.msg_type == MsgType.PONG:
                self._handle_pong(sender, pkt.payload)
            self.channels[sender].on_packet(pkt)

    def _timer_loop(self):
        while self._running.is_set():
            now = time.monotonic()
            for ch in list(self.channels.values()):
                ch.tick(now)
            time.sleep(0.01)

    def _on_deliver(self, peer_id, pkt):
        self._inbox.put((peer_id, pkt))

    def _channel_failed(self, peer_id):
        self.log.event("CHANNEL TO PEER %d FAILED after RETRY_MAX timeouts. This alone does NOT "
                       "disconnect it session-wide (RFC 6.3 / 11.3)." % peer_id)
        if self._on_channel_failed:
            self._on_channel_failed(peer_id)

    def _fire_malformed(self, sender, addr, reason):
        if self._on_malformed:
            try:
                self._on_malformed(sender, addr, reason)
            except Exception:
                traceback.print_exc()

    def _dispatch_loop(self):
        while self._running.is_set():
            try:
                sender, pkt = self._inbox.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                validate_payload(pkt.msg_type, pkt.payload)
            except MalformedPacket as e:
                self.log.event("malformed message from peer %d: %s" % (sender, e))
                self._fire_malformed(sender, self.channels[sender].addr, str(e))
                continue
            with self._cond:
                self._history.append((sender, pkt.msg_type, pkt.payload))
                self._cond.notify_all()
            if pkt.msg_type == MsgType.HELLO:
                self.send(sender, MsgType.HELLO_ACK, {})
            for h in list(self._handlers.get(pkt.msg_type, ())) + list(self._any_handlers):
                try:
                    h(sender, pkt.msg_type, pkt.payload)
                except Exception:
                    traceback.print_exc()

    # ------------------------------------------------ PING / PONG (Section 10)
    def _handle_ping(self, sender, payload):
        """Echo the PING's sent_at_ms back, unmodified, in a PONG (directed, unreliable)."""
        if isinstance(payload, dict) and "sent_at_ms" in payload:
            self.send(sender, MsgType.PONG, {"echo_sent_at_ms": payload["sent_at_ms"]})

    def _handle_pong(self, sender, payload):
        """Match the echoed value to our PING, record the RTT, and seed the channel RTO."""
        echo = payload.get("echo_sent_at_ms") if isinstance(payload, dict) else None
        with self._ping_lock:
            t0 = self._ping_sent.pop((sender, echo), None)
        if t0 is None:
            return                                  # unsolicited / stale PONG: ignore
        rtt = time.monotonic() - t0
        self.rtt[sender] = rtt
        self.channels[sender].add_rtt_sample(rtt)   # Section 10: seed RTO from measured RTT
        self._pong_event.set()

    def ping(self, peer_id):
        """Send one PING to one peer. Returns False if the peer is unknown/dropped."""
        if peer_id not in self.channels or peer_id in self._dropped:
            return False
        with self._ping_lock:
            now = time.monotonic()
            # wire value is a millisecond counter, forced strictly increasing so two PINGs
            # in the same millisecond can never be confused with each other
            ms = max(int(time.time() * 1000), self._last_ping_ms + 1)
            self._last_ping_ms = ms
            self._ping_sent[(peer_id, ms)] = now
            for k in [k for k, v in self._ping_sent.items() if now - v > 30.0]:
                del self._ping_sent[k]              # forget PINGs that never got a PONG
        return self.send(peer_id, MsgType.PING, {"sent_at_ms": ms})

    def ping_all(self):
        return [p for p in self.live_peers() if self.ping(p)]

    def measure_rtt(self, timeout=1.0):
        """PING every live peer once and wait (up to timeout) for the PONGs.

        Call after establish() to seed each channel's RTO. Returns {peer_id: rtt_seconds}
        for the peers that answered. Silence is NOT treated as a failure here (PING/PONG
        are best-effort; see RFC 7.9 for how PING is used in the TIMEOUT consensus).
        """
        peers = self.ping_all()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not all(p in self.rtt for p in peers):
            self._pong_event.wait(0.05)
            self._pong_event.clear()
        return {p: self.rtt[p] for p in peers if p in self.rtt}

    def ping_and_wait(self, peer_id, timeout):
        """PING one peer and wait for its PONG. True if it answered in time.

        Building block for the Section 7.9 corroboration step (Member 4's consensus code)."""
        if not self.ping(peer_id):
            return False
        end = time.monotonic() + timeout
        with self._ping_lock:                       # the PING we just sent = newest pending key
            pending = [k for k in self._ping_sent if k[0] == peer_id]
        key = max(pending, key=lambda k: k[1]) if pending else None
        while time.monotonic() < end:
            with self._ping_lock:
                if key not in self._ping_sent:
                    return True
            time.sleep(0.01)
        return False

    def _ping_loop(self):
        nxt = time.monotonic() + self.ping_interval
        while self._running.is_set():
            if time.monotonic() >= nxt:
                self.ping_all()
                nxt = time.monotonic() + self.ping_interval
            time.sleep(0.05)

    # ------------------------------------------------------- barrier helpers
    def collect(self, msg_type, peers=None, match=None):
        """Everything received so far for msg_type: {sender: payload} (first match wins)."""
        peers = set(self.live_peers() if peers is None else peers)
        got = {}
        with self._cond:
            for sender, t, payload in self._history:
                if (t == msg_type and sender in peers and sender not in got
                        and (match is None or match(payload))):
                    got[sender] = payload
        return got

    def wait_all(self, msg_type, peers=None, timeout=None, match=None):
        """Barrier: wait for one matching msg_type from every peer in `peers`.

        Returns (got, missing). Messages that arrived before the call count too.
        `match(payload) -> bool` lets callers filter, e.g. by (age, turn).
        """
        peers = list(self.live_peers() if peers is None else peers)
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while True:
                got = {}
                for sender, t, payload in self._history:
                    if (t == msg_type and sender in peers and sender not in got
                            and (match is None or match(payload))):
                        got[sender] = payload
                if len(got) == len(peers):
                    return got, []
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return got, [p for p in peers if p not in got]
                self._cond.wait(remaining if remaining is None else min(remaining, 0.25))

    # ----------------------------------------------------- HELLO (Section 7.5)
    def establish(self, timeout=T_JOIN_TIMEOUT):
        """Send HELLO to everyone, wait for HELLO_ACK from everyone (or timeout).

        Peers that never answered are dropped. Returns (live_peers, dropped_peers);
        the caller must abort the session if len(live)+1 < MIN_PLAYERS.
        """
        peers = self.live_peers()
        for p in peers:
            self.send(p, MsgType.HELLO, {})
        _, missing = self.wait_all(MsgType.HELLO_ACK, peers, timeout)
        for m in missing:
            self.drop_peer(m)
        return self.live_peers(), missing
