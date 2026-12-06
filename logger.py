# Verbose logging for 7WD.
#   --verbose            print every message this peer sends/receives (also: 'verbose on|off' at runtime)
#   --log-file <name>    write the log to a file; add --also-console to ALSO print it to the terminal
#                        (the rubric wants verbose output on the console during the demo)
import json
import threading
import time

from protocol import LOBBY_SENTINEL, type_name


def _ts():
    t = time.time()
    return time.strftime("%H:%M:%S", time.localtime(t)) + ".%03d" % (int(t * 1000) % 1000)


class VerboseLog:
    def __init__(self, enabled=False, name="", file=None, echo=False):
        # file: optional open text file. echo=True prints to the terminal as well as the file.
        self.enabled = enabled
        self.name = name
        self.file = file
        self.echo = echo
        self.names = {}                  # peer_id -> display name (filled in after the lobby closes)
        self._lock = threading.Lock()

    def set(self, on):
        self.enabled = bool(on)
        self.event("verbose mode %s" % ("ON" if on else "OFF"))

    def _print(self, line):
        with self._lock:
            if self.file is not None:
                print(line, file=self.file, flush=True)
            if self.file is None or self.echo:
                print(line, flush=True)

    def event(self, text):
        # Always printed (state changes, failures, warnings)
        self._print("[%s] [%s] ** %s" % (_ts(), self.name, text))

    def info(self, text):
        # Same as event(), but only shown while verbose mode is ON (keeps the normal screen clean)
        if self.enabled:
            self.event(text)

    def _who(self, pid):
        return "%s(P%s)" % (self.names.get(pid, "?"), pid)

    def packet(self, direction, pkt, addr, peer=None, note=""):
        """One sent/received datagram, e.g.
        [23:11:40.512] [Bob] SEND -> Tina(P2) 172.18.0.5:62850 | HAND_PASS | RELIABLE | seq=3 ack=2 flags=ACK | from=Bob(P1) | {payload}
        """
        if not self.enabled:
            return
        flags = "|".join(n for b, n in ((1, "ACK"), (2, "RETRANSMIT")) if pkt.flags & b) or "-"
        if pkt.bare_ack:
            name, rel = "BARE_ACK", "ACK-ONLY"
        else:
            name = type_name(pkt.msg_type)
            rel = "RELIABLE" if pkt.seq > 0 else "UNRELIABLE"
        lobby = pkt.sender_id == LOBBY_SENTINEL
        sender = "LOBBY(0xFFFF)" if lobby else self._who(pkt.sender_id)
        if direction == "SEND":
            arrow = "SEND ->"
            other = "LOBBY-BROADCAST" if lobby else (self._who(peer) if peer is not None else "?")
        else:
            arrow = "RECV <-"
            other = "LOBBY" if lobby else (self._who(peer) if peer is not None else "?")
        body = "" if pkt.bare_ack else " | " + json.dumps(pkt.payload, separators=(",", ":"))
        self._print("[%s] [%s] %s %s %s:%d | %-16s | %-10s | seq=%d ack=%d flags=%s | from=%s%s%s" % (
            _ts(), self.name, arrow, other, addr[0], addr[1], name, rel,
            pkt.seq, pkt.ack, flags, sender, body, note))
