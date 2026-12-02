"""0.4.0 editing features: jump cuts, punch-in, highlight captions, progress bar, hook-first,
1:1 / 16:9 output, FCPXML / Premiere XML export, title and hook variants."""
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET

import numpy as np

from storycut import edit, post, render
from storycut.models import Word


def W(items):
    return [Word(a, b, t) for a, b, t in items]


class Fillers(unittest.TestCase):
    def test_hard_and_soft_fillers(self):
        ws = W([(0, 0.3, "um"), (0.4, 0.8, "matlab"), (1.3, 1.6, "go"), (1.7, 2.0, "matlab"), (2.05, 2.3, "ye")])
        self.assertTrue(edit.is_filler(ws, 0))
        self.assertTrue(edit.is_filler(ws, 1))        # pause after it = hesitation
        self.assertFalse(edit.is_filler(ws, 2))
        self.assertFalse(edit.is_filler(ws, 3))       # no pause: it means "meaning"
        self.assertTrue(edit.is_filler(W([(0, 0.2, "Uhhh,")]), 0))
        self.assertTrue(edit.is_filler(W([(0, 0.2, "उम्म")]), 0))


class JumpCuts(unittest.TestCase):
    WS = W([(0.0, 0.5, "okay"), (0.6, 0.9, "um"), (1.0, 1.5, "push"), (5.0, 5.5, "now"), (5.6, 6.0, "go"),
            (12.0, 12.5, "no"), (12.6, 13.0, "way")])

    def test_fillers_only_without_audio(self):
        segs = edit.jump_cuts(self.WS, [(0.0, 14.0)])
        self.assertEqual(2, len(segs))                  # only the "um" is gone, pauses kept
        self.assertLess(segs[0][1], 0.62)
        self.assertGreater(segs[1][0], 0.88)

    def test_quiet_pauses_cut_loud_kept(self):
        loud = (6.0, 12.0)                              # a wordless gunfight 6-12 s
        quiet = lambda a, b: not (a < loud[1] and b > loud[0])  # noqa: E731
        segs = edit.jump_cuts(self.WS, [(0.0, 14.0)], quiet=quiet)
        kept = sum(b - a for a, b in segs)
        self.assertLess(kept, 14.0 - 3.0)              # the 1.5-5.0 pause went
        self.assertTrue(any(a <= 8.0 <= b for a, b in segs))   # the fight stayed
        self.assertFalse(any(a <= 3.0 <= b for a, b in segs))

    def test_protect(self):
        segs = edit.jump_cuts(self.WS, [(0.0, 14.0)], quiet=lambda a, b: True, protect=[(2.0, 4.0)])
        self.assertTrue(any(a <= 3.0 <= b for a, b in segs))

    def test_swears_are_beeped_not_cut(self):
        ws = W([(0, 0.3, "um"), (0.5, 0.8, "shit")])
        segs = edit.jump_cuts(ws, [(0.0, 1.0)])
        self.assertTrue(any(a <= 0.6 <= b for a, b in segs))

    def test_quiet_checker(self):
        sr = 16000
        t = np.arange(sr * 6) / sr
        x = np.zeros_like(t)
        x[: sr * 2] = 0.3 * np.sin(2 * np.pi * 200 * t[: sr * 2])      # speech 0-2 s
        x[sr * 4:] = 0.5 * np.sign(np.sin(2 * np.pi * 90 * t[sr * 4:]))  # loud game 4-6 s
        q = edit.quiet_checker(x, sr, W([(0.2, 0.6, "a"), (1.0, 1.5, "b")]), offset=10.0)
        self.assertTrue(q(12.2, 13.8))
        self.assertFalse(q(14.2, 15.8))
        self.assertFalse(q(10.2, 11.5))

    def test_snap_and_output_time(self):
        s = edit.snap([(10.01, 10.52), (11.0, 11.012)], 10.0)
        self.assertEqual([(10.0, 10.5333)], s)          # tiny piece dropped, edges on 1/30 grid
        self.assertAlmostEqual(2.5, edit.to_output_time(12.5, [(0, 1), (11, 13)]))
        self.assertIsNone(edit.to_output_time(5, [(0, 1)]))


class Punch(unittest.TestCase):
    def test_times_and_cap(self):
        ws = W([(1, 1.3, "no"), (1.35, 1.6, "way"), (2, 2.2, "no"), (2.3, 2.5, "way"), (9, 9.3, "clip"),
                (9.35, 9.6, "that")])
        ts = edit.punch_times(ws, [5.0], clip_len=12)
        self.assertIn(5.0, ts)
        self.assertTrue(all(abs(a - b) >= 4 for a, b in zip(ts, ts[1:])))
        self.assertIn("0.250", edit.zoom_expr([3.0], amount=0.9))   # never the tight crop
        self.assertEqual("1", edit.zoom_expr([], 0.1))
        f = edit.punch_filter([3.0], 1440, 1520)
        self.assertIn("eval=frame", f)
        self.assertIn("crop=1440:1520", f)
        self.assertEqual("null", edit.punch_filter([], 1440, 1520))


class Captions(unittest.TestCase):
    def test_highlight_set(self):
        ws = W([(0, .2, "he"), (.3, .5, "got"), (.6, .8, "4"), (.9, 1, "kills"), (1.1, 1.3, "1v4"),
                (1.4, 1.6, "clutch"), (1.7, 1.9, "IQ"), (2, 2.2, "shit")])
        hs = edit.highlight_set(ws, keywords=["iq"])
        self.assertEqual({2, 3, 4, 5, 6}, hs)
        hs2 = edit.highlight_set(W([(0, .2, "one"), (.3, .5, "of"), (.6, .8, "two"), (.9, 1, "kills"),
                                    (1.1, 1.3, "2026")]))
        self.assertEqual({2, 3}, hs2)                   # "one of", a year: not counts

    def test_long_word_does_not_hold_caption(self):
        a = render.build_ass(W([(1.0, 18.0, "stream")]))
        self.assertIn("0:00:01.00,0:00:05.00", a)
        self.assertTrue(__import__("storycut.signals", fromlist=["x"]).is_profane("dammit"))

    def test_ass_highlight_colour_and_pop_keeps_zoom(self):
        ws = W([(0, .3, "insane"), (.4, .6, "play")])
        a = render.build_ass(ws, highlight=True)
        self.assertIn("\\c&H" + render.HL_BGR + "&}INSANE", a)
        p = render.build_ass(ws, highlight=True, preset="pop")
        self.assertNotIn("\\r", p.split("[Events]")[1])
        self.assertNotIn(render.HL_BGR, render.build_ass(ws))

    def test_canvas(self):
        self.assertEqual((1920, 1080, 0), render.canvas_for("16:9"))
        self.assertRaises(ValueError, render.canvas_for, "4:3")
        self.assertEqual(round(1080 * 1900 / 2560), render.caption_y("seam", canvas=(1920, 1080, 0)))
        self.assertEqual(560, render.caption_y("seam", canvas=(1440, 1440, 560)))
        a = render.build_ass(W([(0, 1, "hi")]), canvas=(1920, 1080, 0), position="lower-third")
        self.assertIn("PlayResX: 1920", a)
        self.assertIn(",64,", a)                        # 86 px scaled to the shorter side

    def test_progress_graph(self):
        g = edit.progress_graph("v1", "v2", 1440, 2560, 30.0, where="top")
        self.assertIn("s=1440x12", g)
        self.assertIn("t/30.000", g)
        self.assertIn(":y=0", g)


class Teaser(unittest.TestCase):
    def test_pick_teaser_prefers_payoff(self):
        ws = W([(2, 2.3, "no"), (2.35, 2.6, "way"), (20, 20.3, "what"), (20.35, 20.5, "just"),
                (20.55, 20.9, "happened")])
        t = edit.pick_teaser(ws, 0, 30, peak=19.0)
        self.assertTrue(19.0 < t[0] < 20.0 and t[1] - t[0] <= 2.5)
        self.assertIsNone(edit.pick_teaser(W([(1, 2, "hello")]), 0, 10))


class Timelines(unittest.TestCase):
    CANDS = [{"rank": 1, "start": 100.0, "end": 160.0, "keep_pieces": [[100.0, 120.0], [130.0, 160.0]],
              "title": 'IQ "WINS" & more'},
             {"rank": 2, "start": 400.0, "end": 450.0, "keep_pieces": [], "label": "NO WAY"}]

    def test_fcpxml(self):
        x = post.to_fcpxml(self.CANDS, "/media/my match.mp4", fps=30, duration=3600)
        root = ET.fromstring(x.split("\n", 2)[2])        # skip the xml + doctype lines
        clips = root.findall(".//spine/asset-clip")
        self.assertEqual(3, len(clips))
        self.assertEqual("3000/30s", clips[0].get("start"))
        self.assertEqual("600/30s", clips[1].get("offset"))
        self.assertEqual("3000/30s", root.find(".//sequence").get("duration"))
        self.assertIn("file:///media/my%20match.mp4", x)

    def test_xmeml(self):
        x = post.to_xmeml(self.CANDS, "/media/m.mp4", fps=30)
        root = ET.fromstring(x.split("\n", 2)[2])
        v = root.findall("./sequence/media/video/track/clipitem")
        a = root.findall("./sequence/media/audio/track/clipitem")
        self.assertEqual((3, 3), (len(v), len(a)))
        self.assertEqual(("3000", "3600"), (v[0].findtext("in"), v[0].findtext("out")))
        self.assertEqual("600", v[1].findtext("start"))
        self.assertEqual("file://localhost/media/m.mp4", v[0].find("file/pathurl").text)


class Variants(unittest.TestCase):
    def test_no_invented_counts(self):
        c = {"transcript": "no way bro this is crazy", "facts": {}}
        tv = post.title_variants(c, name="Snax", game="BGMI", base="Snax Moment")
        self.assertFalse(any(ch.isdigit() for t in tv for ch in t))
        self.assertIn('Snax: "NO WAY BRO" | BGMI', tv)
        self.assertEqual(['"NO WAY BRO"'], post.hook_variants(c))
        self.assertTrue(all(len(t) <= 70 for t in tv))

    def test_keyword_title_needs_repeat(self):
        tv = post.title_variants({"transcript": "anyways random words here", "facts": {}}, name="X")
        self.assertFalse(any("Moment" in t for t in tv))
        tv = post.title_variants({"transcript": "heist heist again", "facts": {}}, name="X")
        self.assertIn("X HEIST Moment", tv)

    def test_fact_hooks(self):
        c = {"transcript": "", "facts": {"win": True, "kills": 5}}
        self.assertEqual(["5 KILLS AND THE WIN"], post.hook_variants(c))

    def test_swear_quote_skipped(self):
        self.assertIsNone(post.best_quote(W([(0, .3, "what"), (.3, .6, "the"), (.6, .9, "fuck")])))


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class RenderShapes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = tempfile.mkdtemp()
        cls.src = os.path.join(cls.d, "src.mp4")
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=12",
                        "-f", "lavfi", "-i", "sine=f=300:d=12", "-shortest", "-c:v", "libx264", "-preset",
                        "ultrafast", "-c:a", "aac", cls.src], check=True)
        cls.words = W([(0.5, 0.8, "okay"), (1.0, 1.3, "um"), (1.5, 1.9, "push"), (6.0, 6.3, "no"),
                       (6.35, 6.6, "way"), (9.0, 9.4, "clutch")])

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.d, ignore_errors=True)

    def probe(self, f):
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height,codec_type:format=duration",
                            "-of", "json", f], capture_output=True, text=True, check=True)
        return json.loads(r.stdout)

    def test_square_and_landscape(self):
        for aspect, size in (("1:1", (1440, 1440)), ("16:9", (1920, 1080))):
            out = os.path.join(self.d, f"o{aspect.replace(':', 'x')}.mp4")
            render.render(self.src, 0, 4, self.words, out, aspect=aspect, track=False, highlight=True,
                          progress="bottom", font="DejaVu Sans")
            p = self.probe(out)
            v = [s for s in p["streams"] if s["codec_type"] == "video"][0]
            self.assertEqual(size, (v["width"], v["height"]))

    def test_jump_teaser_punch(self):
        out = os.path.join(self.d, "jt.mp4")
        render.render(self.src, 0, 10, self.words, out, track=False, jump=True, teaser="auto", punch="auto",
                      peaks=[6.2], font="DejaVu Sans")
        with open(out + ".layout.json") as fh:
            meta = json.load(fh)
        self.assertIsNotNone(meta["teaser"])
        self.assertTrue(meta["punch_in"])
        dur = float(self.probe(out)["format"]["duration"])
        self.assertAlmostEqual(meta["duration"], dur, delta=0.15)


if __name__ == "__main__":
    unittest.main()
