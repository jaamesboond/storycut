import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from storycut.models import Word
from storycut import post, signals


def W(pairs):
    return [Word(t, t + 0.4, x) for t, x in pairs]


CANDS = [
    {"rank": 1, "score": 8.1, "start": 100.0, "end": 160.0, "start_hms": "00:01:40", "end_hms": "00:02:40",
     "peak_hms": "00:02:20", "keep_pieces": [[100.0, 120.0], [130.0, 160.0]], "title": "IQ WINS IT",
     "transcript": "rotate rotate final circle clutch clutch let's go", "facts": {"win": True, "kills": 4}},
    {"rank": 2, "score": 6.0, "start": 400.0, "end": 450.0, "start_hms": "00:06:40", "end_hms": "00:07:30",
     "keep_pieces": [], "label": "NO WAY after the push", "transcript": "no way bro", "facts": {}},
    {"rank": 3, "score": 5.5, "start": 900.0, "end": 950.0, "start_hms": "00:15:00", "end_hms": "00:15:50",
     "transcript": "", "facts": {}},
]


class Search(unittest.TestCase):
    def test_phrase_and_prefix(self):
        ws = W([(1, "He"), (2, "clutched"), (3, "it!"), (10, "Clip"), (11, "that"), (20, "clutch")])
        self.assertEqual(1, len(post.search_words(ws, "clip that")))
        self.assertEqual(2, len(post.search_words(ws, "clutch*")))
        self.assertEqual(1, len(post.search_words(ws, "CLUTCH")))
        self.assertEqual([], post.search_words(ws, "   "))

    def test_offset(self):
        h = post.search_words(W([(5, "ace")]), "ace", offset=100)
        self.assertEqual(105, h[0]["t"])

    def test_clip_command_is_a_strong_cue(self):
        ev = signals.cue_events(W([(1, "clip"), (2, "that")]))
        self.assertTrue(any(e[2] == "clip that" and e[1] >= 4 for e in ev))


class Exports(unittest.TestCase):
    def test_edl_events_and_timecodes(self):
        edl = post.to_edl(CANDS[:2], "match.ts", fps=30)
        lines = [l for l in edl.splitlines() if l[:3].isdigit()]
        self.assertEqual(3, len(lines))                  # 2 keep pieces + 1 whole clip
        self.assertIn("00:01:40:00 00:02:00:00 00:00:00:00 00:00:20:00", lines[0])
        self.assertTrue(lines[2].split()[-1] == "00:01:40:00")   # record side laid end to end
        self.assertIn("FCM: NON-DROP FRAME", edl)

    def test_chapters_start_at_zero_and_need_three(self):
        ch = post.to_chapters(CANDS)
        self.assertTrue(ch.startswith("00:00 "))
        self.assertEqual(4, len(ch.splitlines()))
        self.assertEqual("", post.to_chapters(CANDS[:1]))

    def test_post_copy_uses_only_verified_facts(self):
        p = post.post_copy(CANDS[0], name="IQ", game="PUBG Mobile")
        self.assertLessEqual(len(p["hashtags"]), 3)
        self.assertTrue(10 <= len(p["tags"]) <= 15)
        self.assertIn("bgmi", p["tags"])
        self.assertIn("#IQ", p["hashtags"])
        self.assertIn("#PubgMobile", p["hashtags"])
        self.assertIn("4 kills on the HUD", p["description"])
        q = post.post_copy(CANDS[1])
        self.assertNotIn("kills", q["description"].lower())
        self.assertNotIn("chicken dinner", q["tags"])
        self.assertEqual(len(q["tags"]), len(set(q["tags"])))

    def test_hook_points(self):
        pts, why = post.hook_points(0.0, W([(0.5, "yo")]), [(1.0, 0.8, "yo")], [(2.0, 2.5, "kill", "")])
        self.assertEqual(1.0, pts)
        self.assertEqual(0.0, post.hook_points(0.0, W([(9, "late")]), [], None)[0])


class Cli(unittest.TestCase):
    def test_search_and_export_commands(self):
        d = tempfile.mkdtemp()
        try:
            with open(os.path.join(d, "words.json"), "w") as f:
                json.dump({"offset": 0, "words": [{"start": 3, "end": 3.4, "text": "clutch"}]}, f)
            with open(os.path.join(d, "candidates.json"), "w") as f:
                json.dump({"meta": {"input_name": "x.ts", "analysed_seconds": 2000}, "candidates": CANDS}, f)
            env = dict(os.environ, PYTHONPATH=os.pathsep.join([os.getcwd()] + sys.path))
            r = subprocess.run([sys.executable, "-m", "storycut", "search", d, "clutch"], capture_output=True,
                               text=True, env=env)
            self.assertEqual(0, r.returncode, r.stderr)
            self.assertIn("00:00:03", r.stdout)
            r = subprocess.run([sys.executable, "-m", "storycut", "export", d, "--name", "IQ", "--game",
                                "PUBG Mobile"], capture_output=True, text=True, env=env)
            self.assertEqual(0, r.returncode, r.stderr)
            for f in ("timeline.edl", "chapters.txt", "posts.json"):
                self.assertTrue(os.path.exists(os.path.join(d, f)), f)
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
