import unittest

from src.modeling import synchrony


class SynchronyTests(unittest.TestCase):
    def test_tiny_groups_zero_and_opposite_net(self):
        for moves in ([1]*4+[0]*20, [1]*5+[-10], [1]*6+[-3]*2, [-1]*4+[1]*3):
            self.assertFalse(synchrony.vote(moves)["vote"])
        self.assertTrue(synchrony.vote([-1]*4+[1]*2)["vote"])
