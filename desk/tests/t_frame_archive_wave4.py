"""Cheap version of the large archive probe; wall-clock medians belong in the report."""
from pathlib import Path
import sys
import unittest


class FrameArchive(unittest.TestCase):
    def test_repeat_and_edit_reach_the_voice_with_current_life_and_reuse_unchanged_parsing(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'qa'))
        try:
            from frame_archive_wave4 import run
        finally:
            sys.path.pop(0)
        result = run(60, repeats=1)
        self.assertEqual(result['background_rows'], 60)
        self.assertEqual([r['phase'] for r in result['turns']], ['first', 'repeat', 'edit', 'repeat_edited'])
        for row in result['turns'][1:]:
            self.assertGreaterEqual(row['calls']['mirror_batch_hits'], 30)
            self.assertGreater(row['calls']['mirror_batch_misses'], 0)
            self.assertGreater(row['message_chars'], 0)


if __name__ == '__main__':
    unittest.main()
