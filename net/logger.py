"""Verbose-mode logging. Togglable at runtime via VerboseLog.set(True/False)."""
import json
import threading
import time

from protocol import LOBBY_SENTINEL, type_name


def _ts():
    t = time.time()
    return time.strftime("%H:%M:%S", time.localtime(t)) + ".%03d" % (int(t * 1000) % 1000)


class VerboseLog:
    def __init__(self, enabled=False, name=""):
        self.enabled = enabled
        self.name = name
        self._lock = threading.Lock()

    def set(self, on):
        self.enabled = bool(on)
        self.event("verbose mode %s" % ("ON" if on else "OFF"))

    def _print(self, line):
        with self._lock:
            print(line, flush=True)

    def event(self, text):
        """Always printed (state changes, failures, warnings)."""
        self._print("[%s] [%s] ** %s" % (_ts(), self.name, text))

    def packet(self, direction, pkt, addr, peer=None, note=""):
        """Print one sent/received datagram. direction is 'SEND' or 'RECV'."""
        if not self.enabled:
            return
        flags = "|".join(n for b, n in ((1, "ACK"), (2, "RTX")) if pkt.flags & b) or "-"
        name = "BARE_ACK" if pkt.bare_ack else type_name(pkt.msg_type)
        arrow = "->" if direction == "SEND" else "<-"
        sender = "LOBBY" if pkt.sender_id == LOBBY_SENTINEL else "P%d" % pkt.sender_id
        who = " (peer %s)" % peer if peer is not None else ""
        body = "" if pkt.bare_ack else " " + json.dumps(pkt.payload, separators=(",", ":"))
        self._print("[%s] [%s] %s %s %s:%d%s | %-16s | from=%s seq=%d ack=%d flags=%s |%s%s" % (
            _ts(), self.name, direction, arrow, addr[0], addr[1], who, name,
            sender, pkt.seq, pkt.ack, flags, body, note))
