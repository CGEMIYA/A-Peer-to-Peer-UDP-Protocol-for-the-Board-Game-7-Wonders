"""Reliability layer (RFC Section 6): one Channel per remote peer.

* sliding window of up to WINDOW_SIZE unacknowledged messages
* cumulative ACKs (Ack Number = highest in-order Seq consumed), piggy-backed on
  outgoing data or sent as a bare ACK after T_ACK_DELAY
* out-of-order arrivals are buffered and released to the game layer in order
* duplicates are re-ACKed but never delivered twice
* retransmit with RETRANSMIT flag, RTO doubles up to RTO_MAX, ACK progress resets it
* after RETRY_MAX consecutive timeouts the channel is permanently failed
  (sending direction only; Section 6.3)

The Channel does no socket I/O itself: it calls transmit(pkt, addr) and
deliver(peer_id, pkt); the Mesh drives it with on_packet() and tick().
"""
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass

from protocol import (FLAG_ACK, FLAG_RETRANSMIT, RETRY_MAX, RTO_INIT, RTO_MAX,
                      T_ACK_DELAY, WINDOW_SIZE, MsgType, Packet, encode)


@dataclass
class _Out:
    pkt: Packet
    sent_at: float
    deadline: float
    tries: int = 0


class Channel:
    def __init__(self, peer_id, addr, session_id, my_id, transmit, deliver, on_failed,
                 ack_delay=T_ACK_DELAY, rto_init=RTO_INIT, rto_max=RTO_MAX,
                 retry_max=RETRY_MAX, rto_floor=0.10, window=WINDOW_SIZE):
        self.peer_id = peer_id
        self.addr = addr
        self.session_id = session_id
        self.my_id = my_id
        self._transmit = transmit
        self._deliver = deliver
        self._on_failed = on_failed
        self._ack_delay = ack_delay
        self._rto_max = rto_max
        self._rto_floor = rto_floor
        self._retry_max = retry_max
        self._window = window

        self._lock = threading.RLock()
        # sending side
        self._next_seq = 1
        self._inflight = OrderedDict()       # seq -> _Out
        self._pending = deque()              # (msg_type, payload) waiting for window space
        # receiving side
        self._recv_next = 1                  # next in-order seq expected
        self._recv_buf = {}                  # out-of-order buffer
        self._ack_due = None
        self._last_rx_type = int(MsgType.HELLO)
        # timers
        self._base_rto = rto_init
        self._rto = rto_init
        self._srtt = None
        self._rttvar = None
        self._timeouts = 0
        self.failed = False

    # ------------------------------------------------------------- helpers
    @property
    def ack_num(self):
        return self._recv_next - 1

    def _make(self, msg_type, payload, seq, retransmit):
        flags = (FLAG_ACK if self.ack_num > 0 else 0) | (FLAG_RETRANSMIT if retransmit else 0)
        return Packet(msg_type, self.session_id, self.my_id, payload, flags, seq, self.ack_num)

    def _send_bare_ack(self):
        self._ack_due = None
        if self.ack_num == 0:
            return
        self._transmit(Packet(self._last_rx_type, self.session_id, self.my_id, {},
                              FLAG_ACK, 0, self.ack_num, bare_ack=True), self.addr)

    def _pump(self, now):
        while self._pending and len(self._inflight) < self._window:
            msg_type, payload = self._pending.popleft()
            pkt = self._make(msg_type, payload, self._next_seq, False)
            self._next_seq += 1
            self._inflight[pkt.seq] = _Out(pkt, now, now + self._rto)
            self._ack_due = None                  # ACK is piggy-backed on this packet
            self._transmit(pkt, self.addr)

    # ------------------------------------------------------------- sending
    def send(self, msg_type, payload):
        """Queue a reliable message. Returns False if this channel has failed."""
        encode(Packet(int(msg_type), self.session_id, self.my_id, payload))  # size check
        with self._lock:
            if self.failed:
                return False
            self._pending.append((int(msg_type), payload))
            self._pump(time.monotonic())
        return True

    def abort(self):
        """Stop all sending (peer dropped / disconnected)."""
        with self._lock:
            self.failed = True
            self._inflight.clear()
            self._pending.clear()

    # ------------------------------------------------------------ receiving
    def on_packet(self, pkt, now=None):
        now = time.monotonic() if now is None else now
        deliver = []
        with self._lock:
            if pkt.is_ack:
                self._process_ack(pkt.ack, now)
            if pkt.bare_ack:
                return
            if pkt.seq == 0:                       # unreliable message: no ARQ
                deliver.append(pkt)
            else:
                self._last_rx_type = pkt.msg_type
                if pkt.seq < self._recv_next:      # duplicate: re-ACK, never redeliver
                    self._send_bare_ack()
                elif pkt.seq > self._recv_next + 64:
                    pass                           # far outside any legal window
                else:
                    self._recv_buf.setdefault(pkt.seq, pkt)
                    while self._recv_next in self._recv_buf:
                        deliver.append(self._recv_buf.pop(self._recv_next))
                        self._recv_next += 1
                    if self._recv_buf:             # gap: duplicate ACK right away
                        self._send_bare_ack()
                    elif self._ack_due is None:
                        self._ack_due = now + self._ack_delay
        for p in deliver:                          # outside the lock, in order
            self._deliver(self.peer_id, p)

    def _process_ack(self, ack, now):
        if ack <= 0:
            return
        acked = [s for s in self._inflight if s <= ack]
        if not acked:
            return
        newest = self._inflight[acked[-1]]
        for s in acked:
            del self._inflight[s]
        if newest.tries == 0:                      # Karn's rule: no sample from retransmits
            self.add_rtt_sample(now - newest.sent_at)
        self._timeouts = 0
        self._rto = self._base_rto                 # successful ACK resets the RTO
        self._pump(now)

    # --------------------------------------------------------------- timers
    def add_rtt_sample(self, rtt):
        """Seed/refresh the RTO from a measured RTT (ACK timing or PING/PONG)."""
        with self._lock:
            if self._srtt is None:
                self._srtt, self._rttvar = rtt, rtt / 2
            else:
                self._rttvar = 0.75 * self._rttvar + 0.25 * abs(self._srtt - rtt)
                self._srtt = 0.875 * self._srtt + 0.125 * rtt
            self._base_rto = min(max(self._srtt + 4 * self._rttvar, self._rto_floor),
                                 self._rto_max)
            if self._timeouts == 0:
                self._rto = self._base_rto

    def tick(self, now=None):
        now = time.monotonic() if now is None else now
        just_failed = False
        with self._lock:
            if self._ack_due is not None and now >= self._ack_due:
                self._send_bare_ack()
            if self.failed or not self._inflight:
                return
            expired = [e for e in self._inflight.values() if now >= e.deadline]
            if not expired:
                return
            self._timeouts += 1                    # one timeout event per tick
            if self._timeouts >= self._retry_max:
                self.failed = True
                self._inflight.clear()
                self._pending.clear()
                just_failed = True
            else:
                self._rto = min(self._rto * 2, self._rto_max)
                for e in expired:
                    e.tries += 1
                    e.pkt = self._make(e.pkt.msg_type, e.pkt.payload, e.pkt.seq, True)
                    e.sent_at = now
                    e.deadline = now + self._rto
                    self._transmit(e.pkt, self.addr)
        if just_failed:
            self._on_failed(self.peer_id)

    def stats(self):
        with self._lock:
            return {"peer": self.peer_id, "next_seq": self._next_seq,
                    "inflight": len(self._inflight), "pending": len(self._pending),
                    "ack_num": self.ack_num, "rto": round(self._rto, 3),
                    "timeouts": self._timeouts, "failed": self.failed,
                    "srtt": None if self._srtt is None else round(self._srtt, 4)}
