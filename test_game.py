"""
Full-game integration over real localhost
Run: python -m unittest test_game -v
"""

import io
import threading
import unittest

from consensus import ConsensusManager
from draft import auto_chooser
import time

from game_flow import play_game, ready
from test_net import make_meshes
from test_session import make_sessions, run_all


class TestFullGame(unittest.TestCase):
    def test_three_auto_players_finish_and_agree(self):
        meshes, _ = make_meshes(3)
        try:
            sessions = make_sessions(meshes)
            self.assertEqual(run_all(sessions), {1: True, 2: True, 3: True})
            ends, bufs, threads = {}, {}, []
            for s in sessions:
                cm = ConsensusManager(s.my_id, list(s.setup.ring), s.mesh, verbose=False)
                cm.attach(s.mesh)
                cm.set_ring({p: i for i, p in enumerate(s.setup.ring)})
                bufs[s.my_id] = io.StringIO()
                out = lambda text, b=bufs[s.my_id]: b.write(str(text) + "\n")
                t = threading.Thread(target=lambda s=s, cm=cm, out=out: ends.__setitem__(
                    s.my_id, play_game(s, cm, auto_chooser, {"turn": 15.0, "resource": 3.0}, out=out)))
                t.start()
                threads.append(t)
            for t in threads:
                t.join(120)
            self.assertEqual(len(ends), 3)
            first = ends[1]
            self.assertIsNotNone(first)                       # scores verified everywhere
            self.assertTrue(all(e == first for e in ends.values()))
            self.assertEqual(len({s.public_log.digest() for s in sessions}), 1)
            for s in sessions:
                self.assertFalse(s.errors, s.errors)          # nobody raised an ERROR
                self.assertEqual(len([e for e in s.public_log.entries() if e["kind"] == "ACTION"]), 3 * 18)
                self.assertIn("WINNER", bufs[s.my_id].getvalue())
        finally:
            for m in meshes:
                m.close()


class TestReadyBarrier(unittest.TestCase):
    def test_nobody_starts_until_everyone_is_ready(self):
        meshes, _ = make_meshes(3)
        try:
            done = {}
            def go(m):
                ok = ready(m, out=lambda *_: None, poll=0.2)
                done[m.my_id] = (time.monotonic(), ok)
            threads = [threading.Thread(target=go, args=(m,)) for m in meshes[:2]]
            for t in threads:
                t.start()
            time.sleep(1.5)
            self.assertEqual(done, {})                  # two ready, third not yet: still waiting
            late = time.monotonic()
            t3 = threading.Thread(target=go, args=(meshes[2],))
            t3.start()
            for t in threads + [t3]:
                t.join(10)
            self.assertEqual(len(done), 3)
            self.assertTrue(all(ok for _, ok in done.values()))
            self.assertTrue(all(when >= late for when, _ in done.values()))
        finally:
            for m in meshes:
                m.close()


if __name__ == "__main__":
    unittest.main()
