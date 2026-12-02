"""render --from-report keeps a condensed story's pieces."""
import unittest

from storycut.cli import report_segments


class ReportSegmentsTests(unittest.TestCase):
    def test_recap_pieces_are_kept(self):
        c = {"keep_pieces": [[484.0, 504.0], [629.2, 703.1]], "condensed": True}
        self.assertEqual([[484.0, 504.0], [629.2, 703.1]], report_segments(c, 484.0, 703.1))

    def test_whole_window_when_single_piece(self):
        self.assertIsNone(report_segments({"keep_pieces": [[1.0, 9.0]]}, 1.0, 9.0))

    def test_manual_override_renders_whole(self):
        c = {"keep_pieces": [[0, 5], [10, 20]], "condensed": True}
        self.assertIsNone(report_segments(c, 0, 20, override=True))


if __name__ == "__main__":
    unittest.main()
