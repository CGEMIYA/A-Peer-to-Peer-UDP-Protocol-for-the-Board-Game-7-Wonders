import os
import socket
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from channel import Channel                                    # noqa: E402
from lobby import CLOSED, GAVE_UP, Lobby, Manifest, PeerInfo   # noqa: E402
from logger import VerboseLog                                  # noqa: E402
from mesh import Mesh                                          # noqa: E402
from netutil import make_game_socket                           # noqa: E402
from protocol import (FLAG_ACK, HEADER_SIZE, MalformedPacket, MsgType, Packet,  # noqa: E402
                      PayloadTooLarge, decode, encode, lobby_id, validate_payload)

SID = lobby_id("test-room")
FAST = dict(ack_delay=0.01, rto_init=0.05, rto_max=0.2, retry_max=15, rto_floor=0.03)
QUIET = FAST.copy()


def make_meshes(n, loss=0.0, timers=FAST, extra_blackholes=0):
    socks = [make_game_socket("127.0.0.1") for _ in range(n)]
    holes = [make_game_socket("127.0.0.1") for _ in range(extra_blackholes)]   # never read
    allsocks = socks + holes
    peers = {i + 1: PeerInfo(i + 1, "x%d" % i, "p%d" % (i + 1), "127.0.0.1",
                             s.getsockname()[1]) for i, s in enumerate(allsocks)}
    meshes = []
    for i, s in enumerate(socks):
        m = Mesh(Manifest(SID, i + 1, peers), s, VerboseLog(False, "P%d" % (i + 1)),
                 loss=loss, timers=timers)
        m.start()
        meshes.append(m)
    return meshes, holes


class TestPacket(unittest.TestCase):
    def test_header_is_32_bytes_and_roundtrips(self):
        p = Packet(MsgType.HELLO, SID, 3, {}, 0, 1, 0)
        raw = encode(p)
        self.assertEqual(len(raw), HEADER_SIZE + 2)
        q = decode(raw)
        self.assertEqual((q.msg_type, q.sender_id, q.seq, q.payload), (MsgType.HELLO, 3, 1, {}))
        self.assertEqual(q.session_id, SID)

    def test_bare_ack(self):
        raw = encode(Packet(MsgType.HELLO, SID, 1, {}, FLAG_ACK, 0, 5, bare_ack=True))
        self.assertEqual(len(raw), HEADER_SIZE)
        self.assertTrue(decode(raw).bare_ack)

    def test_malformed(self):
        with self.assertRaises(MalformedPacket):
            decode(b"short")
        good = encode(Packet(MsgType.GROUP_MESSAGE, SID, 1, {"text": "hi"}))
        with self.assertRaises(MalformedPacket):
            decode(good[:-1])                         # length mismatch
        with self.assertRaises(MalformedPacket):
            validate_payload(MsgType.CARD_COMMIT, {"age": 1})

    def test_too_large(self):
        with self.assertRaises(PayloadTooLarge):
            encode(Packet(MsgType.GROUP_MESSAGE, SID, 1, {"text": "x" * 1300}))


class TestChannelUnit(unittest.TestCase):
    def test_dedup_and_reorder(self):
        sent, delivered = [], []
        ch = Channel(2, ("h", 1), SID, 1, lambda p, a: sent.append(p),
                     lambda pid, p: delivered.append(p.seq), lambda pid: None, **FAST)
        mk = lambda s: Packet(MsgType.GROUP_MESSAGE, SID, 2, {"text": "m"}, 0, s, 0)
        ch.on_packet(mk(2))                           # out of order -> buffered
        self.assertEqual(delivered, [])
        ch.on_packet(mk(1))                           # releases 1 then 2, in order
        self.assertEqual(delivered, [1, 2])
        ch.on_packet(mk(1))                           # duplicate: re-ACK, no redelivery
        self.assertEqual(delivered, [1, 2])
        self.assertTrue(sent and sent[-1].bare_ack and sent[-1].ack == 2)

    def test_window_limit(self):
        sent = []
        ch = Channel(2, ("h", 1), SID, 1, lambda p, a: sent.append(p),
                     lambda *a: None, lambda pid: None, **FAST)
        for i in range(10):
            ch.send(MsgType.GROUP_MESSAGE, {"text": str(i)})
        self.assertEqual(len(sent), 4)                # only 4 in flight
        ch.on_packet(Packet(MsgType.GROUP_MESSAGE, SID, 2, {}, FLAG_ACK, 0, 2, bare_ack=True))
        self.assertEqual(len(sent), 6)                # window slid by 2


class TestMesh(unittest.TestCase):
    def test_reliable_in_order_under_loss(self):
        (a, b), _ = make_meshes(2, loss=0.2)
        got = []
        b.on(MsgType.GROUP_MESSAGE, lambda s, t, p: got.append(int(p["text"])))
        for i in range(100):
            a.broadcast(MsgType.GROUP_MESSAGE, {"text": str(i)})
        end = time.time() + 30
        while len(got) < 100 and time.time() < end:
            time.sleep(0.05)
        a.close(); b.close()
        self.assertEqual(got, list(range(100)))       # exactly once, in order

    def test_channel_failure_reported(self):
        failed = []
        socks = [make_game_socket("127.0.0.1"), make_game_socket("127.0.0.1")]
        peers = {i + 1: PeerInfo(i + 1, "x", "p", "127.0.0.1", s.getsockname()[1])
                 for i, s in enumerate(socks)}
        m = Mesh(Manifest(SID, 1, peers), socks[0], VerboseLog(False, "P1"),
                 on_channel_failed=failed.append, timers=dict(FAST, retry_max=4))
        m.start()
        m.send(2, MsgType.GROUP_MESSAGE, {"text": "hello?"})
        end = time.time() + 5
        while not failed and time.time() < end:
            time.sleep(0.05)
        m.close(); socks[1].close()
        self.assertEqual(failed, [2])

    def test_hello_barrier_drops_silent_peer(self):
        meshes, holes = make_meshes(3, extra_blackholes=1)     # peer 4 never answers
        res = {}
        ths = [threading.Thread(target=lambda m=m: res.__setitem__(
            m.my_id, m.establish(timeout=2.0))) for m in meshes]
        [t.start() for t in ths]; [t.join() for t in ths]
        for m in meshes:
            m.close()
        for s in holes:
            s.close()
        for pid, (live, missing) in res.items():
            self.assertEqual(missing, [4])
            self.assertEqual(live, sorted({1, 2, 3} - {pid}))

    def test_unreliable_ping_not_acked(self):
        (a, b), _ = make_meshes(2)
        got = []
        b.on(MsgType.PING, lambda s, t, p: got.append(p))
        a.send(2, MsgType.PING, {"sent_at_ms": 1})
        time.sleep(0.3)
        self.assertEqual(len(got), 1)
        self.assertEqual(a.channels[2].stats()["next_seq"], 1)   # consumed no sequence number
        a.close(); b.close()


class TestPingPong(unittest.TestCase):
    def test_pong_echoes_and_rtt_recorded(self):
        (a, b), _ = make_meshes(2)
        got = []
        a.on(MsgType.PONG, lambda s, t, p: got.append(p))
        self.assertTrue(a.ping(2))
        end = time.time() + 2
        while 2 not in a.rtt and time.time() < end:
            time.sleep(0.01)
        self.assertIn(2, a.rtt)
        self.assertLess(a.rtt[2], 0.5)
        self.assertEqual(len(got), 1)
        self.assertIn("echo_sent_at_ms", got[0])
        self.assertEqual(a.channels[2].stats()["next_seq"], 1)   # PING/PONG used no seq numbers
        self.assertIsNotNone(a.channels[2].stats()["srtt"])      # RTO estimate seeded
        a.close(); b.close()

    def test_measure_rtt_all_peers(self):
        meshes, _ = make_meshes(3)
        res = meshes[0].measure_rtt(timeout=2.0)
        self.assertEqual(sorted(res), [2, 3])
        for m in meshes:
            m.close()

    def test_ping_and_wait_detects_silent_peer(self):
        meshes, holes = make_meshes(2, extra_blackholes=1)       # peer 3 never answers
        self.assertTrue(meshes[0].ping_and_wait(2, 1.0))
        self.assertFalse(meshes[0].ping_and_wait(3, 0.3))
        for m in meshes:
            m.close()
        for s in holes:
            s.close()

    def test_unsolicited_pong_ignored(self):
        (a, b), _ = make_meshes(2)
        b.send(1, MsgType.PONG, {"echo_sent_at_ms": 12345})
        time.sleep(0.2)
        self.assertNotIn(2, a.rtt)
        a.close(); b.close()


class TestLobby(unittest.TestCase):
    T = dict(announce=0.3, stale=1.5, quiet=0.8, timeout=6.0, linger=1.0)

    def _run(self, n, room, results, timers=None, base_port=40000):
        lobbies = []
        for i in range(n):
            lb = Lobby(room, "P%d" % i, "127.0.0.1", base_port + i, VerboseLog(False, "L%d" % i),
                       lobby_port=7790, broadcast_addr="127.255.255.255", timers=timers or self.T)
            lobbies.append(lb)
        ths = [threading.Thread(target=lambda lb=lb, i=i: results.__setitem__(i, lb.run()))
               for i, lb in enumerate(lobbies)]
        [t.start() for t in ths]
        [t.join(timeout=30) for t in ths]
        return lobbies

    def test_three_peers_converge(self):
        res = {}
        lobbies = self._run(3, "room-a", res)
        self.assertTrue(all(lb.state == CLOSED for lb in lobbies))
        ids = {i: sorted(p.lobby_peer_id for p in m.peers.values()) for i, m in res.items()}
        self.assertEqual(len({tuple(v) for v in ids.values()}), 1)    # identical rosters
        # manifest peer_ids 1..3 are assigned by ascending lobby_peer_id, same everywhere
        for i, m in res.items():
            self.assertEqual([m.peers[k].lobby_peer_id for k in (1, 2, 3)], ids[i])
            self.assertEqual(m.peers[m.my_peer_id].lobby_peer_id, lobbies[i].my_id)
        time.sleep(1.5)

    def test_gives_up_with_too_few(self):
        res = {}
        lobbies = self._run(2, "room-b", res, timers=dict(self.T, timeout=2.0))
        self.assertTrue(all(lb.state == GAVE_UP for lb in lobbies))
        self.assertTrue(all(r is None for r in res.values()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
