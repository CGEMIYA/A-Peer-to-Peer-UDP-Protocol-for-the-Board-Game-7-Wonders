"""7WD wire format (RFC 7WD-1 sections 5, 8, 10).

Header (32 bytes, network byte order):
    Ver(1) Type(1) Flags(1) Reserved(1) SessionID(16) SenderPeerID(2)
    PayloadLength(2) Seq(4) Ack(4)
followed by a compact UTF-8 JSON payload.
"""
import hashlib
import json
import secrets
import struct
from dataclasses import dataclass, field
from enum import IntEnum

# ----------------------------------------------------------------- constants
VERSION = 1
HEADER_FMT = "!BBBB16sHHII"
HEADER_SIZE = struct.calcsize(HEADER_FMT)
assert HEADER_SIZE == 32
MAX_DATAGRAM = 1200            # Section 5
LOBBY_SENTINEL = 0xFFFF        # Sender Peer ID used during the Lobby Phase
LOBBY_PORT = 7777
MIN_PLAYERS = 3
MAX_PLAYERS = 7
WINDOW_SIZE = 4                # Section 6.1

# Flags (bit 0 = least significant bit -- see TODO_MISSING.md, "ambiguities")
FLAG_ACK = 0x01
FLAG_RETRANSMIT = 0x02

# Timing parameters, Section 10 (seconds)
T_ACK_DELAY = 0.050
RTO_INIT = 0.200
RTO_MAX = 3.2
RETRY_MAX = 6
T_JOIN_TIMEOUT = 10.0
T_SEED_TIMEOUT = 10.0
T_TURN_TIMEOUT = 8.0
T_RESOURCE_TIMEOUT = 5.0
T_SCORE_TIMEOUT = 10.0
T_LOBBY_ANNOUNCE_INTERVAL = 2.0
T_LOBBY_STALE = 6.0
T_LOBBY_QUIET = 3.0
T_LOBBY_TIMEOUT = 120.0


class MsgType(IntEnum):
    LOBBY_PRESENCE = 0x01
    LOBBY_LEAVE = 0x02
    LOBBY_START_VOTE = 0x03
    LOBBY_START_ACK = 0x04
    HELLO = 0x05
    HELLO_ACK = 0x06
    SEED_COMMIT = 0x07
    SEED_REVEAL = 0x08
    RING_CONFIRM = 0x09
    CARD_COMMIT = 0x0A
    CARD_REVEAL = 0x0B
    ACTION_ANNOUNCE = 0x0C
    HAND_PASS = 0x0D
    RESOURCE_QUERY = 0x0E
    RESOURCE_OFFER = 0x0F
    RESOURCE_BUY = 0x10
    AGE_END = 0x11
    SCORE_REPORT = 0x12
    GAME_END = 0x13
    ERROR = 0x14
    PING = 0x15
    PONG = 0x16
    DISCONNECT = 0x17
    DIRECT_MESSAGE = 0x18
    GROUP_MESSAGE = 0x19


LOBBY_TYPES = frozenset({MsgType.LOBBY_PRESENCE, MsgType.LOBBY_LEAVE,
                         MsgType.LOBBY_START_VOTE, MsgType.LOBBY_START_ACK})

# "Reliable? = no / best-effort" rows of the Section 8.1 catalog.
# These bypass the ARQ layer (seq = 0, never ACKed, never retransmitted).
UNRELIABLE_TYPES = LOBBY_TYPES | {MsgType.PING, MsgType.PONG, MsgType.DISCONNECT}

# Types that are sent to one peer (everything else is a broadcast).
DIRECTED_TYPES = frozenset({MsgType.HELLO, MsgType.HELLO_ACK, MsgType.HAND_PASS,
                            MsgType.RESOURCE_QUERY, MsgType.RESOURCE_OFFER,
                            MsgType.RESOURCE_BUY, MsgType.PING, MsgType.PONG,
                            MsgType.DIRECT_MESSAGE})


def is_reliable(msg_type):
    return msg_type not in UNRELIABLE_TYPES


def type_name(msg_type):
    try:
        return MsgType(msg_type).name
    except ValueError:
        return "UNKNOWN(0x%02X)" % msg_type


class MalformedPacket(Exception):
    """Datagram or payload does not follow the RFC (maps to MALFORMED_MESSAGE)."""


class PayloadTooLarge(Exception):
    pass


# Required payload fields per message (Section 8.3). Presence check only.
_R = {
    MsgType.LOBBY_PRESENCE: ("lobby_peer_id", "display_name", "host", "port"),
    MsgType.LOBBY_LEAVE: ("lobby_peer_id",),
    MsgType.LOBBY_START_VOTE: ("participants",),
    MsgType.LOBBY_START_ACK: ("participants_hash",),
    MsgType.SEED_COMMIT: ("commitment",),
    MsgType.SEED_REVEAL: ("nonce",),
    MsgType.RING_CONFIRM: ("seat", "wonder_board", "wonder_side"),
    MsgType.CARD_COMMIT: ("age", "turn", "commitment"),
    MsgType.CARD_REVEAL: ("age", "turn", "action", "nonce"),
    MsgType.ACTION_ANNOUNCE: ("action", "age", "turn"),
    MsgType.HAND_PASS: ("age", "turn", "cards"),
    MsgType.RESOURCE_QUERY: ("resource", "qty"),
    MsgType.RESOURCE_OFFER: ("resource", "qty_available", "price_per_unit"),
    MsgType.RESOURCE_BUY: ("resource", "qty", "coins"),
    MsgType.AGE_END: ("age", "shields"),
    MsgType.SCORE_REPORT: ("military", "treasury", "wonder", "civilian",
                           "scientific", "commercial", "guilds", "total"),
    MsgType.GAME_END: ("winner_seat", "final_scores"),
    MsgType.ERROR: ("code", "offending_peer", "detail"),
    MsgType.PING: ("sent_at_ms",),
    MsgType.PONG: ("echo_sent_at_ms",),
    MsgType.DISCONNECT: ("reason",),
    MsgType.DIRECT_MESSAGE: ("text",),
    MsgType.GROUP_MESSAGE: ("text",),
}


def validate_payload(msg_type, payload):
    """Raise MalformedPacket if the type is unknown or a required field is missing."""
    try:
        MsgType(msg_type)
    except ValueError:
        raise MalformedPacket("unknown message type 0x%02X" % msg_type)
    if not isinstance(payload, dict):
        raise MalformedPacket("payload is not a JSON object")
    missing = [f for f in _R.get(msg_type, ()) if f not in payload]
    if missing:
        raise MalformedPacket("%s missing field(s): %s" % (type_name(msg_type), ", ".join(missing)))


# -------------------------------------------------------------------- packet
@dataclass
class Packet:
    msg_type: int
    session_id: bytes
    sender_id: int
    payload: dict = field(default_factory=dict)
    flags: int = 0
    seq: int = 0
    ack: int = 0
    bare_ack: bool = False      # ACK-flagged, empty payload, seq 0

    @property
    def is_ack(self):
        return bool(self.flags & FLAG_ACK)

    @property
    def is_retransmit(self):
        return bool(self.flags & FLAG_RETRANSMIT)


def encode(pkt):
    body = b"" if pkt.bare_ack else json.dumps(
        pkt.payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if HEADER_SIZE + len(body) > MAX_DATAGRAM:
        raise PayloadTooLarge("datagram would be %d bytes (> %d)"
                              % (HEADER_SIZE + len(body), MAX_DATAGRAM))
    header = struct.pack(HEADER_FMT, VERSION, int(pkt.msg_type), pkt.flags & 0xFF, 0,
                         pkt.session_id, pkt.sender_id, len(body), pkt.seq, pkt.ack)
    return header + body


def decode(data):
    if len(data) < HEADER_SIZE:
        raise MalformedPacket("datagram shorter than 32-byte header (%d bytes)" % len(data))
    ver, mtype, flags, _rsv, sid, sender, plen, seq, ack = struct.unpack(
        HEADER_FMT, data[:HEADER_SIZE])
    if ver != VERSION:
        raise MalformedPacket("unsupported version %d" % ver)
    body = data[HEADER_SIZE:]
    if plen != len(body):
        raise MalformedPacket("payload length %d does not match actual %d" % (plen, len(body)))
    bare = bool(flags & FLAG_ACK) and seq == 0 and plen == 0
    if plen == 0:
        payload = {}
    else:
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise MalformedPacket("payload is not valid UTF-8 JSON: %s" % e)
        if not isinstance(payload, dict):
            raise MalformedPacket("payload is not a JSON object")
    return Packet(mtype, sid, sender, payload, flags, seq, ack, bare)


# ------------------------------------------------------------ lobby helpers
def lobby_id(room_code):
    """128-bit lobby_id = session_id = SHA256(room_code)[0:16] (Section 7.2)."""
    return hashlib.sha256(room_code.encode("utf-8")).digest()[:16]


def new_lobby_peer_id():
    return secrets.token_hex(16)          # 128-bit, 32 lowercase hex chars


def participants_hash(participants):
    """SHA256 hex of the participants list.

    The RFC does not pin down the serialization; we hash the compact JSON
    array of the list exactly as sent in LOBBY_START_VOTE.
    """
    blob = json.dumps(list(participants), separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()
