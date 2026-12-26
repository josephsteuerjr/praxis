"""Cold reads and publication must keep strict single-revision checks."""
import unittest
import memory_provenance as mp
from test_fast_provenance_1212 import event


class PublicationGuard(unittest.TestCase):
    def test_single_revision_does_not_skip_rank_validation(self):
        for key, value in [("revision_order", float("inf")), ("observed_at", 10 ** 320)]:
            row = event(1, "1")
            row["meta"][key] = value
            with self.subTest(key=key), self.assertRaises(OverflowError):
                mp.current_conversation_events([row])
