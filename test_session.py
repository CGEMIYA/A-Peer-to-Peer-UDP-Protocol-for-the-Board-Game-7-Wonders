"""
Network integration for GameSession over real localhost 
Run: python -m unittest test_session -v
"""

import hashlib
import threading
import unittest

import seed_ceremony as sc
from game_session import GameSession
from logger import VerboseLog
from protocol import MsgType
from test_net import make_meshes


def run_all(sessions, timeout=3.0):
    results = {}
    threads = []
    for s in sessions:
        t = threading.Thread(target=lambda s=s: results.__setitem__(s.my_id, s.run_setup(timeout)))
        t.start()
        threads.append(t)
    for t in threads:
        t.join(30)
    return results


def make_sessions(meshes):
    return [GameSession(m, m.manifest, VerboseLog(False, "P%d" % m.my_id)) for m in meshes]


def wait_for(cond, timeout=5.0):
    import time
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


class TestSessionSetup(unittest.TestCase):
    def tearDown(self):
        for m in getattr(self, "meshes", []):
            m.close()

    def test_all_peers_derive_identical_game(self):
        self.meshes, _ = make_meshes(4)
        sessions = make_sessions(self.meshes)
        self.assertEqual(run_all(sessions), {1: True, 2: True, 3: True, 4: True})
        setups = [s.setup for s in sessions]
        self.assertTrue(all(x == setups[0] for x in setups))
        for s in sessions:
            me = s.players[s.my_id]
            self.assertEqual(len(me.hand), 7)
            self.assertEqual(me.hand, s.setup.hand(1, me.seat))
            self.assertEqual(me.wonder, s.setup.wonders[me.seat])
        self.assertEqual(len({s.public_log.digest() for s in sessions}), 1)

    def test_silent_peer_is_dropped_and_rest_still_agree(self):
        self.meshes, holes = make_meshes(3, extra_blackholes=1)     # peer 4 never answers
        self.addCleanup(lambda: [h.close() for h in holes])
        sessions = make_sessions(self.meshes)
        self.assertEqual(run_all(sessions, timeout=1.0), {1: True, 2: True, 3: True})
        self.assertTrue(all(s.setup.ring.__len__() == 3 and 4 not in s.setup.ring for s in sessions))
        self.assertTrue(all(s.setup == sessions[0].setup for s in sessions))

    def test_too_few_peers_aborts(self):
        self.meshes, holes = make_meshes(2, extra_blackholes=1)     # 2 live < min_players
        self.addCleanup(lambda: [h.close() for h in holes])
        res = run_all(make_sessions(self.meshes), timeout=0.8)
        self.assertEqual(res, {1: False, 2: False})

    def test_cheating_reveal_is_caught_and_excluded(self):
        self.meshes, _ = make_meshes(4)
        rogue = self.meshes[3]
        honest = make_sessions(self.meshes[:3])
        # rogue commits to one nonce and reveals another
        rogue.broadcast(MsgType.SEED_COMMIT, {"commitment": sc.commitment_of(b"\x01" * 32)})
        rogue.broadcast(MsgType.SEED_REVEAL, {"nonce": ("02" * 32)})
        res = run_all(honest, timeout=3.0)
        self.assertEqual(res, {1: True, 2: True, 3: True})
        self.assertTrue(all(4 not in s.setup.ring for s in honest))
        self.assertTrue(wait_for(lambda: any(p["code"] == "COMMITMENT_MISMATCH"
                                             for s in honest for _, p in s.errors)))


def make_sessions_with_consensus(meshes):
    from consensus import ConsensusManager
    out = []
    for m in meshes:
        cm = ConsensusManager(m.my_id, [m.my_id] + m.live_peers(), m, verbose=False)
        cm.attach(m)
        out.append(GameSession(m, m.manifest, VerboseLog(False, "P%d" % m.my_id), cm))
    return out


class TestSeedBarrierConsensus(unittest.TestCase):

    def tearDown(self):
        for m in getattr(self, "meshes", []):
            m.close()

    def test_missing_seed_commit_marks_disconnected_and_sends_timeout_error(self):
        self.meshes, holes = make_meshes(3, extra_blackholes=1)
        self.addCleanup(lambda: [h.close() for h in holes])
        sessions = make_sessions_with_consensus(self.meshes)
        self.assertEqual(run_all(sessions, timeout=1.0), {1: True, 2: True, 3: True})
        for s in sessions:
            self.assertEqual(s.consensus.disconnected.get(4), "TIMEOUT")
        self.assertTrue(wait_for(lambda: all(
            any(p["code"] == "TIMEOUT" for _, p in s.errors) for s in sessions)))

    def test_bad_reveal_marks_disconnected_protocol_violation(self):
        self.meshes, _ = make_meshes(4)
        rogue = self.meshes[3]
        honest = make_sessions_with_consensus(self.meshes[:3])
        rogue.broadcast(MsgType.SEED_COMMIT, {"commitment": sc.commitment_of(b"\x01" * 32)})
        rogue.broadcast(MsgType.SEED_REVEAL, {"nonce": ("02" * 32)})
        self.assertEqual(run_all(honest, timeout=3.0), {1: True, 2: True, 3: True})
        for s in honest:
            self.assertEqual(s.consensus.disconnected.get(4), "PROTOCOL_VIOLATION")


class TestPublicLogOverNetwork(unittest.TestCase):
    def setUp(self):
        self.meshes, _ = make_meshes(3)
        self.sessions = make_sessions(self.meshes)
        run_all(self.sessions)

    def tearDown(self):
        for m in self.meshes:
            m.close()

    def test_announcements_reach_everyone_and_logs_match(self):
        a, b, c = self.sessions
        a.announce_action({"action": "DISCARD", "age": 1, "turn": 1})
        b.announce_action({"action": "DISCARD", "age": 1, "turn": 1})
        c.announce_action({"action": "DISCARD", "age": 1, "turn": 1})
        self.assertTrue(wait_for(lambda: all(len(s.public_log) == 3 for s in self.sessions)))
        self.assertEqual(len({s.public_log.digest() for s in self.sessions}), 1)

    def test_zero_cost_unchained_build_raises_error_for_everyone(self):
        a = self.sessions[0]
        seat = a.setup.seat_of(a.my_id)
        bad = {"action": "BUILD", "age": 2, "turn": 1, "card_id": "Temple",
               "cost_paid": {"coins": 0, "resources_bought": []}}
        self.meshes[0].broadcast(MsgType.ACTION_ANNOUNCE, bad)       # a non-conforming client
        others = self.sessions[1:]
        self.assertTrue(wait_for(lambda: all(
            any(p["code"] == "MALFORMED_MESSAGE" and p["offending_peer"] == seat
                and "chain_from" in p["detail"] for _, p in s.errors) for s in self.sessions)))
        self.assertTrue(all(len(s.public_log) == 0 for s in others))   # not appended

    def test_own_illegal_announce_is_refused_locally(self):
        with self.assertRaises(ValueError):
            self.sessions[0].announce_action({"action": "BUILD", "age": 2, "turn": 1,
                                              "card_id": "Temple",
                                              "cost_paid": {"coins": 0, "resources_bought": []}})

    def test_announce_before_setup_finished_is_replayed(self):
        meshes, _ = make_meshes(3)
        try:
            sessions = make_sessions(meshes)
            # P1 finishes setup late: P2/P3's early announcements must not be lost.
            meshes[1].broadcast(MsgType.ACTION_ANNOUNCE, {"action": "DISCARD", "age": 1, "turn": 1})
            self.assertTrue(wait_for(lambda: len(sessions[0]._pending) == 1))
            run_all(sessions)
            self.assertTrue(wait_for(lambda: len(sessions[0].public_log) == 1))
        finally:
            for m in meshes:
                m.close()


if __name__ == "__main__":
    unittest.main()
