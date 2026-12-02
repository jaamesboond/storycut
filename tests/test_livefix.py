"""Tests for the fixes from the first real live test (NickEh30 GTA stream, 27 Nov 2026):
worker queue, transcript backfill, stream-end detection, story-aware condense, facecam
headroom/banner, stream-copy cuts, clean titles and the 50 MB size cap."""

import inspect
import os
import subprocess
import tempfile
import threading
import time
import unittest

import numpy as np

from storycut import frame, live, render, story
from storycut.models import Peak, Sentence, Window, Word

from test_live import FakeTranscriber, SessionTests, make_session


def feed(s, seconds, chunk=6, db=-35.0, tick=False):
    rng = np.random.default_rng(1)
    for a in range(0, seconds, chunk):
        n = min(chunk, seconds - a)
        audio = (rng.standard_normal(live.SR * n) * 10 ** (db / 20)).astype(np.float32)
        s._append(audio, {"file": f"x{a}.ts", "src": f"/nope/x{a}.ts", "src_off": 0.0, "part": 0, "dur": float(n)})
        if tick:
            s.tick()


# 1) cut + render never block the analysis ------------------------------------------------

class WorkerQueueTests(unittest.TestCase):
    def test_submit_returns_at_once_and_drain_finishes_in_order(self):
        done = []

        class S:
            o = live.LiveOptions(render=False)

            def cut(self, rank, render=False):
                time.sleep(0.3)
                done.append(rank)

            def save_state(self):
                pass

            def event(self, *a, **k):
                pass

        w = live.CutWorker(S())
        w.start()
        t0 = time.time()
        for r in (1, 2, 3):
            w.submit(r)
        self.assertLess(time.time() - t0, 0.1)      # the analysis thread is free immediately
        w.drain(timeout=10)
        self.assertEqual(done, [1, 2, 3])

    def test_story_found_while_cut_is_stuck(self):
        with tempfile.TemporaryDirectory() as d:
            s = make_session(d, min_score=0.0, cut=True)
            gate = threading.Event()
            started = []

            def slow_cut(rank, render=False):
                started.append(rank)
                gate.wait(20)

            s.cut = slow_cut
            words = [Word(t, t + 0.4, "talk") for t in np.arange(0, 400, 0.6)]
            words += [Word(301.0, 301.5, "no"), Word(301.5, 302.0, "way")]
            s.transcriber = FakeTranscriber(sorted(words, key=lambda w: w.start))
            loud = [-35.0] * 300 + [-6.0] * 8 + [-35.0] * 60
            t0 = time.time()
            SessionTests._feed(None, s, loud)        # would hang for 20 s if the cut ran inline
            self.assertLess(time.time() - t0, 15)
            self.assertEqual(len(s.emitted), 1)
            self.assertIsNotNone(s.worker)
            gate.set()
            s.worker.drain(timeout=10)
            self.assertEqual(started, [1])


# 2) skipped transcript chunks are backfilled --------------------------------------------

class BackfillTests(unittest.TestCase):
    def test_gap_is_filled_when_idle(self):
        with tempfile.TemporaryDirectory() as d:
            s = make_session(d)
            feed(s, 240)
            s.done_iv = [[0.0, 60.0], [150.0, 239.0]]          # 60..150 was skipped (slow whisper)
            s.transcriber = FakeTranscriber([Word(t, t + 0.3, "x") for t in range(0, 240, 2)])
            for _ in range(10):
                if not s.backfill():
                    break
            self.assertEqual(s.gaps(), [])
            offs = [o for o, _ in s.transcriber.calls]
            self.assertTrue(all(60 <= o < 150 for o in offs), offs)
            self.assertTrue(any(60 <= w.start < 150 for w in s.words))

    def test_audio_gone_is_reported_as_lost(self):
        with tempfile.TemporaryDirectory() as d:
            s = make_session(d)
            feed(s, 240)
            s.done_iv = [[100.0, 239.0]]
            s.audio = s.audio[100 * live.SR:]                   # pruned from RAM, pieces not on disk
            s.audio_t0 = 100.0
            s.transcriber = FakeTranscriber([])
            for _ in range(10):
                if not s.backfill():
                    break
            self.assertEqual(s.gaps(), [])
            self.assertAlmostEqual(sum(b - a for a, b in s.lost), 100.0, delta=1.0)


# 3) the end of a stream is detected ----------------------------------------------------

class FakeProc:
    """Stands in for ffmpeg: never exits until killed."""

    def __init__(self, *a, **k):
        self.returncode = None
        self.ev = threading.Event()

    def wait(self, timeout=None):
        if not self.ev.wait(timeout):
            raise subprocess.TimeoutExpired("ffmpeg", timeout)
        self.returncode = 255
        return 255

    def poll(self):
        return self.returncode

    def send_signal(self, sig):
        self.ev.set()

    def kill(self):
        self.ev.set()


class StreamEndTests(unittest.TestCase):
    def test_stalled_input_ends_cleanly(self):
        with tempfile.TemporaryDirectory() as d:
            s = make_session(d, stall=3.0)
            r = live.Recorder(s, "replay.mp4", s.o)
            r.popen = FakeProc
            t0 = time.time()
            r.run()
            self.assertLess(time.time() - t0, 12)
            self.assertTrue(r.finished)
            self.assertIsNone(r.error)
            self.assertIn("stopped", r.ended)

    def test_live_status_ended_stops_recorder(self):
        with tempfile.TemporaryDirectory() as d:
            s = make_session(d, stall=100.0, live_check=1.0)
            orig = live.resolve_stream
            live.resolve_stream = lambda url, check_live=True: {"urls": ["http://example.invalid/a.m3u8"]}
            try:
                r = live.Recorder(s, "https://www.youtube.com/watch?v=abc", s.o)
                r.popen = FakeProc
                r.status_fn = lambda url: "was_live"
                t0 = time.time()
                r.run()
            finally:
                live.resolve_stream = orig
            self.assertLess(time.time() - t0, 15)
            self.assertTrue(r.finished)
            self.assertIsNone(r.error)
            self.assertTrue(r.ended)
            self.assertTrue(any(e["kind"] == "ended" for e in s.events))

    def test_resolve_refuses_a_vod_after_the_stream_ended(self):
        orig = live.find_ytdlp, live.live_status
        live.find_ytdlp = lambda: "/bin/true"
        live.live_status = lambda url, timeout=60.0: "was_live"
        try:
            with self.assertRaises(live.NotLive):
                live.resolve_stream("https://www.youtube.com/watch?v=abc")
        finally:
            live.find_ytdlp, live.live_status = orig

    def test_pending_story_is_closed_on_end(self):
        with tempfile.TemporaryDirectory() as d:
            s = make_session(d, min_score=0.0)
            words = [Word(t, t + 0.4, "talk") for t in np.arange(0, 400, 0.6)]
            s.transcriber = FakeTranscriber(words)
            SessionTests._feed(None, s, [-35.0] * 300 + [-6.0] * 8 + [-30.0] * 4)
            self.assertIsNotNone(s.pending)
            s.shutdown()
            self.assertEqual(len(s.emitted), 1)
            self.assertEqual(s.emitted[0]["closed_because"], "stream ended")


# 4) long stories keep their setup, condensed to <= max_len ------------------------------

def sents_of(rows):
    return [Sentence(t, t + 3.0, txt, [Word(t, t + 3.0, txt)]) for t, txt in rows]


class CondenseTests(unittest.TestCase):
    def heist_rows(self):
        rows = [(10.0, "Okay we got to plan this. I'm about to pull off the greatest heist with the bugatti.")]
        filler = ["driving around the city for a while.", "look at that sunset over there.",
                  "chat says hello to everyone.", "we drive past the beach again."]
        t = 20.0
        k = 0
        while t < 400:
            if k % 8 == 4:
                rows.append((t, "the bugatti is parked near the bank for the heist."))
            else:
                rows.append((t, filler[k % len(filler)]))
            t += 6.0
            k += 1
        rows += [(401.0, "Oh my god the cops! No way!"), (405.0, "We got away with the heist!")]
        rows += [(410.0 + i * 4, "that was crazy.") for i in range(5)]
        return rows

    def test_long_story_keeps_the_plan_and_fits(self):
        sents = sents_of(self.heist_rows())
        w = story.story_window(Peak(t=402.0, value=3.0), sents, target=60, max_len=180, media_end=440)
        self.assertLessEqual(w.start, 10.5)                 # starts at the plan line
        self.assertTrue(w.keep)
        total = sum(b - a for a, b in w.keep)
        self.assertLessEqual(total, 180.5)
        self.assertGreaterEqual(total, 60.0)
        self.assertAlmostEqual(w.keep[0][0], w.start, places=1)   # setup kept
        self.assertAlmostEqual(w.keep[-1][1], w.end, places=1)    # payoff kept
        self.assertTrue(any(a <= 402 <= b for a, b in w.keep))    # peak kept
        for (a1, b1), (a2, b2) in zip(w.keep, w.keep[1:]):
            self.assertLess(b1, a2)

    def test_short_story_unchanged(self):
        rows = [(t, "just chatting about stuff.") for t in range(0, 300, 5)]
        rows += [(280.0, "no way bro what")]
        sents = sents_of(sorted(rows))
        a = story.expand_window(Peak(t=281, value=3), sents, target=60, max_len=180, media_end=300)
        b = story.story_window(Peak(t=281, value=3), sents, target=60, max_len=180, media_end=300)
        self.assertEqual((a.start, a.end), (b.start, b.end))
        self.assertFalse(b.keep)

    def test_render_concatenates_segments(self):
        calls = []
        orig = render.resolve_layout, render.subprocess.run
        render.resolve_layout = lambda *a, **k: {"facecam": None, "gameplay": None, "track": None, "notes": []}
        render.subprocess.run = lambda cmd, **k: calls.append(cmd)
        try:
            with tempfile.TemporaryDirectory() as d:
                words = [Word(5, 5.5, "setup"), Word(50, 50.5, "middle"), Word(100, 100.5, "payoff")]
                render.render("in.mp4", 0, 110, words, os.path.join(d, "o.mp4"),
                              segments=[[0, 20], [45, 55], [90, 110]], nice=5)
        finally:
            render.resolve_layout, render.subprocess.run = orig
        cmd = calls[0]
        self.assertEqual(cmd[:3], ["nice", "-n", "5"])
        self.assertEqual(cmd.count("-i"), 3)                 # one seeked input per piece
        g = cmd[cmd.index("-filter_complex") + 1]
        self.assertIn("concat=n=3:v=1:a=1", g)
        ts = [cmd[i + 1] for i, x in enumerate(cmd) if x == "-t"]
        self.assertEqual(ts[-1], "50.000")                    # output = 20 + 10 + 20 s
        rel = render.remap_words(words, render.clean_segments([[0, 20], [45, 55], [90, 110]], 0, 110))
        self.assertEqual([round(w.start, 1) for w in rel], [5.0, 25.0, 40.0])


# 5) facecam: head room, no banner, less zoom on cut-out cams ----------------------------

class FacecamTests(unittest.TestCase):
    def frames(self):
        rng = np.random.default_rng(3)
        xx, yy = np.meshgrid(np.arange(480), np.arange(270))
        f = np.zeros((8, 270, 480, 3), np.uint8)
        for i in range(8):                                                 # smooth, moving game
            ph = rng.uniform(0, 6.3)
            f[i] = (128 + 90 * np.sin(xx / 35.0 + ph) * np.cos(yy / 50.0 - ph))[..., None].astype(np.uint8)
        for y in range(60, 210):                                           # static cut-out person:
            half = int(30 + 25 * np.sin((y - 60) / 150 * np.pi) + 8 * np.sin(y / 5.0))   # wavy outline
            f[:, y, max(0, 60 - half):60 + half] = 120
        band = np.zeros((20, 120, 3), np.uint8)
        band[::2] = 250                                                    # text-like banner rows
        f[:, 200:220, 0:120] = band
        return f

    def test_headroom_and_banner(self):
        fr = self.frames()
        face = (35, 100, 50, 55)
        rect = (0, 95, 120, 130)          # flood fill: starts on the forehead, runs into the banner
        r = frame.refine_facecam(fr, rect, face, (0, 0, 480, 270))
        x, y, w, h = r["facecam"]
        self.assertLess(y, 95)                                # room above the head
        self.assertLessEqual(y + h, 201)                      # banner cut off
        self.assertGreater(y + h, face[1] + face[3])          # face itself stays in
        self.assertEqual(r["banner"] is not None, True)

    def test_cutout_cam_may_widen(self):
        fr = self.frames()
        r = frame.refine_facecam(fr, (0, 95, 120, 100), (35, 100, 50, 55), (0, 0, 480, 270))
        self.assertFalse(r["framed"])
        self.assertGreater(r["bounds"][2], r["facecam"][2])  # less zoom: window may use more width

    def test_track_face_uses_bounds(self):
        ww_small = frame.fit_window((0, 0, 120, 100), 1440 / 1040, 50, max_zoom=1.5)
        ww_big = frame.fit_window((0, 0, 180, 100), 1440 / 1040, 50, max_zoom=1.5)
        self.assertGreaterEqual(ww_big[0], ww_small[0])
        self.assertIn("bounds", inspect.signature(frame.track_face).parameters)


# 6) stream-copy source cuts ------------------------------------------------------------

class StreamCopyTests(unittest.TestCase):
    def test_copy_cmd_has_no_reencode(self):
        cmd = live.copy_cut_cmd("list.txt", "out.mp4")
        s = " ".join(cmd)
        self.assertIn("-c copy", s)
        self.assertNotIn("libx264", s)

    def test_cut_uses_pieces_and_records_offset(self):
        with tempfile.TemporaryDirectory() as d:
            s = make_session(d, nice=0)
            for i in range(10):
                p = os.path.join(s.seg_dir, f"p000_{i:05d}.ts")
                open(p, "wb").close()
                s.pieces.append({"file": os.path.basename(p), "src": p, "src_off": 0.0, "part": 0, "dur": 6.0,
                                 "tl": 6.0 * i})
            s.emitted.append({"rank": 1, "start": 14.0, "end": 40.0, "peak": 30.0, "files": {},
                              "keep_pieces": [[14.0, 20.0], [30.0, 40.0]], "condensed": False, "wall_end": time.time(), "score": 7.0})
            calls = []
            orig = live.subprocess.run

            def fake_run(cmd, **k):
                calls.append(cmd)
                open(cmd[-1], "wb").close()

            live.subprocess.run = fake_run
            s.write_outputs = lambda: None
            try:
                c = s.cut(1, render=False)
            finally:
                live.subprocess.run = orig
            self.assertEqual(len(calls), 1)
            self.assertIn("copy", calls[0])
            self.assertNotIn("libx264", calls[0])
            self.assertAlmostEqual(c["clip_offset"], 2.0)     # first covering piece starts at 12 s
            self.assertIn("delay_clip", c)


# 7) clean titles -----------------------------------------------------------------------

class TitleTests(unittest.TestCase):
    def test_clean_postable_title(self):
        txt = "okay here's the plan we rob the bank with the bugatti. the heist starts now. what the fuck"
        words = [Word(i * 0.5, i * 0.5 + 0.4, t) for i, t in enumerate(txt.split())]
        w = Window(start=0, end=30, peak=Peak(t=8, value=3))
        t = live.story_title(w, words, [(8.5, 2.0, "laugh")], name="NickEh30", game="GTA 6")
        self.assertNotIn("after:", t["title"])
        self.assertNotIn('"LAUGH"', t["title"])
        self.assertTrue(t["title"].startswith("NickEh30 "))
        self.assertIn("Heist", t["title"])
        self.assertLessEqual(len(t["title"]), 70)
        self.assertNotIn("#", t["title"])
        self.assertNotIn("fuck", t["title"].lower())
        self.assertIn("after:", t["label"])                   # old debug text kept for the report

    def test_non_latin_setup_line_never_leaves_an_empty_quote(self):
        words = [Word(i * 0.6, i * 0.6 + 0.4, t) for i, t in enumerate("بھائی یہ کیا ہو گیا یار".split())]
        w = Window(start=0, end=20, peak=Peak(t=6, value=2))
        t = live.story_title(w, words, [], name="TMG MARKHOR", game="PUBG Mobile")["title"]
        self.assertNotIn(":", t)
        self.assertNotIn("  ", t)
        self.assertTrue(t.startswith("TMG MARKHOR "))

    def test_double_kill_fact_title(self):
        w = Window(start=0, end=40, peak=Peak(t=10, value=2))
        t = live.story_title(w, [], [], name="TMG MARKHOR", facts={"kills": 2})["title"]
        self.assertIn("DOUBLE", t)

    def test_game_from_stream_title(self):
        self.assertEqual(live.game_from_title("NickEh30 plays GTA 6! (Day 9)"), "GTA 6")
        self.assertEqual(live.game_from_title("ranked grind valorant"), "Valorant")
        self.assertIsNone(live.game_from_title("just chatting"))


# 8) a 60 s Short stays under 50 MB -----------------------------------------------------

class SizeTests(unittest.TestCase):
    def test_default_cap(self):
        default = inspect.signature(render.render).parameters["maxrate"].default
        self.assertLessEqual(render.size_cap_mb(60, default), 50.0)
        self.assertGreater(render.size_cap_mb(60, "7M"), 50.0)    # the old cap could pass 50 MB


if __name__ == "__main__":
    unittest.main()
