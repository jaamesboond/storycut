"""Tests for the 29 Nov 2026 improvement pass: screen reading, size budget, no-facecam
layout, facecam liveness, titles, stream-copy cuts and render ordering."""

import os
import shutil
import subprocess
import tempfile
import threading
import unittest

import numpy as np

from storycut import vision, render, frame, live


class BannerRules(unittest.TestCase):
    def test_chicken_dinner_is_win(self):
        ev = vision.banner_events(10.0, ["WINNER WINNER", "CHICKEN DINNER!"])
        self.assertIn("win", [e[2] for e in ev])

    def test_leaderboard_hash_one_is_not_a_win(self):
        ev = vision.banner_events(5.0, ["#1 Ranked", "Grace"])
        self.assertNotIn("win", [e[2] for e in ev])

    def test_name_containing_ace_is_not_a_wipe(self):
        ev = vision.banner_events(5.0, ["Spacebar", "aceman77"])
        self.assertEqual([], [e for e in ev if e[2] == "wipe"])
        ev2 = vision.banner_events(5.0, ["ACE"])
        self.assertIn("wipe", [e[2] for e in ev2])

    def test_feed_and_kill_phrases(self):
        ev = vision.banner_events(1.0, ["You knocked out Enemy", "X eliminated Y"])
        labels = [e[2] for e in ev]
        self.assertIn("kill", labels)
        self.assertIn("feed", labels)

    def test_one_event_per_label_per_frame(self):
        ev = vision.banner_events(1.0, ["eliminated", "eliminated", "knocked"])
        self.assertEqual(1, sum(1 for e in ev if e[2] == "feed"))


def _item(x, y, w, h, text, conf=0.9):
    return ([[x, y], [x + w, y], [x + w, y + h], [x, y + h]], text, conf)


class Counters(unittest.TestCase):
    def test_label_then_number_same_line(self):
        items = [_item(10, 10, 80, 20, "Eliminations"), _item(95, 11, 15, 18, "3")]
        c = vision.find_counters(items)
        self.assertIn("kills", c)
        self.assertEqual(95, c["kills"][0])

    def test_number_on_other_line_is_ignored(self):
        items = [_item(10, 10, 80, 20, "Remaining"), _item(95, 80, 15, 18, "55")]
        self.assertNotIn("alive", vision.find_counters(items))

    def test_label_with_number_in_one_item(self):
        c = vision.find_counters([_item(0, 0, 100, 20, "Kills 4")])
        self.assertIn("kills", c)

    def test_num_fixes_ocr_letters(self):
        self.assertEqual(10, vision._num("1O"))
        self.assertIsNone(vision._num("abc"))

    def test_kill_tracker_is_debounced(self):
        k = vision.CounterTracker("kills")
        out = []
        for t, v in [(0, 2), (1, 2), (2, 3), (3, 2), (4, 3), (5, 3)]:
            out += k.update(t, v)
        # 3 read once then 2 then 3 twice: exactly one +1 kill event
        self.assertEqual(1, len(out))
        self.assertEqual("kill", out[0][2])
        self.assertEqual("kills 2->3", out[0][3])

    def test_kill_reset_gives_no_event(self):
        k = vision.CounterTracker("kills")
        out = []
        for t, v in [(0, 9), (1, 9), (2, 0), (3, 0), (4, 12), (5, 12)]:
            out += k.update(t, v)
        self.assertEqual([], out)

    def test_alive_dropped_leading_digit_is_a_misread(self):
        a = vision.CounterTracker("alive")
        out = []
        for t, v in [(0, 17), (1, 17), (100, 7), (101, 7), (200, 11), (201, 11), (300, 1), (301, 1)]:
            out += a.update(t, v)
        self.assertEqual([], [e for e in out if e[2] in ("win", "endgame")])

    def test_alive_dropped_trailing_digit_is_a_misread(self):
        a = vision.CounterTracker("alive")
        out = []
        for t, v in [(0, 60), (1, 60), (300, 6), (301, 6)]:
            out += a.update(t, v)
        self.assertEqual([], out)

    def test_alive_too_fast_drop_is_a_misread(self):
        a = vision.CounterTracker("alive")
        out = []
        for t, v in [(0, 30), (1, 30), (5, 9), (6, 9)]:
            out += a.update(t, v)
        self.assertEqual([], out)
        self.assertEqual(30, a.value)

    def test_alive_endgame_and_win(self):
        a = vision.CounterTracker("alive")
        out = []
        for t, v in [(0, 20), (1, 20), (60, 16), (61, 16), (120, 9), (121, 9), (180, 6), (181, 6),
                     (300, 2), (301, 2), (400, 1), (401, 1)]:
            out += a.update(t, v)
        self.assertEqual(["endgame", "endgame", "endgame", "win"], [e[2] for e in out])


class Story(unittest.TestCase):
    def test_fight_span_chains_events(self):
        ev = [(100, 1, "feed", ""), (115, 2.5, "kill", "kills 0->1"), (130, 2.5, "kill", "kills 1->2"),
              (200, 1, "feed", "")]
        lo, hi = vision.fight_span(ev, None, peak_t=128)
        self.assertEqual((100.0, 130.0), (lo, hi))

    def test_fight_span_none_far_from_peak(self):
        self.assertIsNone(vision.fight_span([(10, 1, "feed", "")], None, peak_t=200))

    def test_fight_span_motion_run_up(self):
        motion = np.ones(300)
        motion[90:100] = 5.0
        lo, _ = vision.fight_span([(100, 1, "feed", "")], motion, peak_t=100)
        self.assertLessEqual(lo, 91)

    def test_summarise_counts_only_hud_kills(self):
        ev = [(1, 2.5, "kill", "kills 0->2"), (2, 2.5, "kill", "you knocked"), (3, 6, "win", "alive 2->1"),
              (4, 1, "endgame", "alive 5->2")]
        s = vision.summarise(ev, 0, 10)
        self.assertEqual(2, s["kills"])
        self.assertTrue(s["win"])
        self.assertEqual(1, s["alive_min"])

    def test_action_share(self):
        m = np.zeros(100)
        m[50:60] = 3
        self.assertAlmostEqual(1.0, vision.action_share(m, 50, 60))
        self.assertIsNone(vision.action_share(None, 0, 10))


class FightHelpers(unittest.TestCase):
    def test_drop_other_fights(self):
        keep = [[0, 10], [40, 60], [100, 160]]
        ev = [(45, 2.5, "kill", "kills 0->1"), (120, 2.5, "kill", "kills 1->2")]
        out = vision.drop_other_fights(keep, ev, (110, 150))
        self.assertEqual([[0, 10], [100, 160]], out)

    def test_extend_to_fight(self):
        self.assertEqual((90.0, 205.0), vision.extend_to_fight(120, 180, (100, 200), 180))
        a, b = vision.extend_to_fight(120, 180, (0, 300), 100)
        self.assertLessEqual(b - a, 100)
        self.assertEqual(305, b)
        self.assertEqual((5.0, 9.0), vision.extend_to_fight(5, 9, None, 60))

    def test_motion_from_keyframes(self):
        fr = np.stack([np.zeros((4, 4)), np.full((4, 4), 10.0), np.full((4, 4), 10.0)])
        m = vision.motion_from_keyframes(fr, [0.0, 2.0, 4.0], 5)
        self.assertEqual(10.0, m[0])
        self.assertEqual(0.0, m[3])

    def test_trim_keeps_quiet_fight(self):
        from storycut.models import Peak, Window, Word
        from storycut import story
        w = Window(start=0.0, end=60.0, peak=Peak(t=55.0, value=1.0))
        words = [Word(start=1.0, end=2.0, text="go"), Word(start=40.0, end=41.0, text="nice"),
                 Word(start=56.0, end=57.0, text="yes")]
        self.assertGreater(len(story.trim_dead_air(w, words)), 1)      # silences cut
        self.assertEqual([[0.0, 60.0]], story.trim_dead_air(w, words, protect=(2.0, 56.0)))


class SizeAndLayout(unittest.TestCase):
    def test_budget_keeps_long_story_under_cap(self):
        for secs in (40, 60, 120, 180):
            rate = render.budget_maxrate(secs, 50)
            v = float(rate.rstrip("M"))
            mb = (v + 0.16) * secs / 8
            self.assertLessEqual(mb, 50.0, (secs, rate))

    def test_budget_never_above_default(self):
        self.assertEqual("6M", render.budget_maxrate(20, 50, "6M"))

    def test_budget_floor(self):
        self.assertEqual("1.2M", render.budget_maxrate(3600, 50))

    def test_no_cam_graph_variants(self):
        g = render.no_cam_graph("[0:v]", "", "")
        self.assertIn("boxblur", g)
        self.assertIn("overlay", g)
        self.assertIn("crop=", render.no_cam_graph("[0:v]", "", "", fill="crop"))
        self.assertIn("color=", render.no_cam_graph("[0:v]", "", "", fill="bars"))


class Facecam(unittest.TestCase):
    def test_liveness_photo_vs_camera(self):
        rng = np.random.default_rng(1)
        n = 12
        frames = np.zeros((n, 120, 160, 3), dtype=np.uint8)
        box = (10, 10, 40, 40)
        # camera: small change every sample
        for i in range(n):
            frames[i, 10:50, 10:50] = 100 + rng.integers(-6, 7, (40, 40, 3))
        cam = frame.liveness(frames, box)
        # photo: frozen, then one big jump
        ph = np.zeros_like(frames)
        ph[:, 10:50, 10:50] = 100
        ph[n // 2:, 10:50, 10:50] = 220
        photo = frame.liveness(ph, box)
        self.assertGreater(cam, 0.8)
        self.assertLess(photo, 0.2)


class Titles(unittest.TestCase):
    def test_unique_title_never_repeats(self):
        used = []
        for _ in range(8):
            t = live.unique_title("TMG MARKHOR WENT CRAZY in PUBG Mobile \U0001F631", used, when=60.0 * len(used))
            self.assertNotIn(t, used)
            used.append(t)
        self.assertEqual(len(used), len(set(used)))

    def test_near_duplicate_quote_is_refused(self):
        used = ['Streamer LOST IT "NO WAY"']
        t = live.unique_title('Streamer LOST IT "OH MY GOD"', used)
        self.assertNotEqual(t, 'Streamer LOST IT "OH MY GOD"')

    def test_fact_title_only_with_verified_counts(self):
        from storycut.models import Peak, Window
        w = Window(start=0.0, end=40.0, peak=Peak(t=30.0, value=1.0), score=7.0)
        t = live.story_title(w, [], [], name="IQ", game="PUBG Mobile", facts={"win": True, "kills": 5})
        self.assertIn("CHICKEN DINNER With 5 Kills", t["title"])
        t2 = live.story_title(w, [], [], name="IQ", facts={"win": False, "kills": 0})
        self.assertNotIn("Kills", t2["title"])


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg")
class StreamCopy(unittest.TestCase):
    def test_copy_cut_starts_on_keyframe(self):
        d = tempfile.mkdtemp()
        try:
            src = os.path.join(d, "src.ts")
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=10",
                            "-f", "lavfi", "-i", "sine=f=440", "-t", "20", "-c:v", "libx264", "-preset",
                            "ultrafast", "-g", "20", "-c:a", "aac", "-f", "mpegts", src], check=True)
            k = live.keyframe_before(src, 9.0)
            self.assertIsNotNone(k)
            self.assertLessEqual(k, 9.05)
            self.assertGreaterEqual(k, 6.9)
            out = os.path.join(d, "cut.mp4")
            lead = live.copy_cut_file(src, out, 9.0, 14.0)
            self.assertTrue(os.path.getsize(out) > 1000)
            self.assertGreaterEqual(lead, 0.0)
            self.assertLess(lead, 2.2)
        finally:
            shutil.rmtree(d, ignore_errors=True)


class RenderOrder(unittest.TestCase):
    def test_best_score_first(self):
        class S:
            emitted = [{"rank": 1, "score": 5.0}, {"rank": 2, "score": 9.0}, {"rank": 3, "score": 7.0}]
            o = type("O", (), {"render_lock": None})()
            done = []
            def event(self, *a, **k): pass
            def save_state(self): pass
            def render_clip(self, r): self.done.append(r)
        s = S()
        w = live.RenderWorker(s)
        for r in (1, 2, 3):
            w.submit(r)
        w.start()
        w.drain(10)
        self.assertEqual([2, 3, 1], s.done)

    def test_render_lock_without_path_is_free(self):
        with live.render_lock(None):
            pass

    def test_render_lock_writes_pid(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "RENDER.lock")
        orig = live.other_encoders
        live.other_encoders = lambda *a, **k: []
        try:
            with live.render_lock(p):
                with open(p) as f:
                    self.assertIn(str(os.getpid()), f.read())
        finally:
            live.other_encoders = orig
            shutil.rmtree(d, ignore_errors=True)


class ScriptsAndLatePeaks(unittest.TestCase):
    def test_normalize_keeps_devanagari_and_urdu_words(self):
        from storycut import signals
        self.assertEqual("भाई", signals.normalize("भाई!"))
        self.assertEqual("بھائی", signals.normalize("بھائی"))
        self.assertTrue(signals.is_profane("मादरचोद"))

    def test_native_script_cues(self):
        from storycut import signals
        from storycut.models import Word
        ws = [Word(i, i + 0.5, t) for i, t in enumerate(["मर", "गया", "یا", "اللہ"])]
        labels = [e[2] for e in signals.cue_events(ws)]
        self.assertIn("मर गया", labels)
        self.assertIn("یا اللہ", labels)

    def _session(self, events, emitted=(), scanned_to=500.0):
        s = live.LiveSession.__new__(live.LiveSession)
        s.vision = type("V", (), {"events": list(events)})()
        s.emitted, s.dropped = list(emitted), []
        s.scanned_to, s.tl_end = scanned_to, scanned_to + 5
        s.o = live.LiveOptions()
        return s

    def test_late_kill_opens_a_story(self):
        s = self._session([(395.0, 2.5, "kill", "kills 2->3"), (300.0, 1.0, "feed", "x")])
        p = s._late_screen_peak(0, np.zeros(600), last_peak=-1e9)
        self.assertIsNotNone(p)
        self.assertEqual(395.0, p["peak"])
        # the same events are not reported twice
        self.assertIsNone(s._late_screen_peak(0, np.zeros(600), last_peak=-1e9))

    def test_late_kill_inside_emitted_story_is_ignored(self):
        s = self._session([(395.0, 2.5, "kill", "kills 2->3")], emitted=[{"start": 380.0, "end": 430.0}])
        self.assertIsNone(s._late_screen_peak(0, np.zeros(600), last_peak=-1e9))

    def test_feed_only_is_not_strong(self):
        s = self._session([(395.0, 1.0, "feed", "eliminated")])
        self.assertIsNone(s._late_screen_peak(0, np.zeros(600), last_peak=-1e9))


if __name__ == "__main__":
    unittest.main()


class RecapTests(unittest.TestCase):
    EV = [(390.0, 2.5, "kill", "kills 2->3"), (408.0, 2.5, "kill", "kills 3->4"),
          (498.0, 2.5, "kill", "kills 4->5"), (677.0, 6.0, "win", "chicken dinner")]

    def test_win_story_gets_the_matchs_kills(self):
        keep = vision.match_recap(self.EV, 635.0, 703.0, 180.0)
        self.assertIsNotNone(keep)
        self.assertEqual([635.0, 703.0], keep[-1])
        self.assertTrue(any(a <= 390 <= b for a, b in keep))
        self.assertTrue(any(a <= 498 <= b for a, b in keep))
        self.assertLessEqual(sum(b - a for a, b in keep), 180.0)

    def test_recap_stops_at_the_previous_match(self):
        ev = [(100.0, 2.5, "kill", "kills 0->1"), (200.0, 6.0, "win", "chicken dinner")] + \
             [(e[0] + 300, e[1], e[2], e[3]) for e in self.EV]
        keep = vision.match_recap(ev, 935.0, 1003.0, 180.0, lookback=900.0)
        self.assertFalse(any(a <= 100 <= b for a, b in keep))

    def test_recap_fits_max_len(self):
        keep = vision.match_recap(self.EV, 635.0, 703.0, 90.0)
        self.assertLessEqual(sum(b - a for a, b in keep), 90.0)
        self.assertTrue(any(a <= 498 <= b for a, b in keep))     # newest kill kept, oldest dropped

    def test_no_win_no_recap(self):
        self.assertIsNone(vision.match_recap(self.EV[:3], 480.0, 520.0, 180.0))

    def test_summary_has_hud_total(self):
        self.assertEqual(5, vision.summarise(self.EV, 0, 700)["kills_total"])


class ScreenPayoffTests(unittest.TestCase):
    def test_calm_chicken_dinner_is_kept(self):
        from storycut.models import Peak, Window
        from storycut.score import score_window
        n = 800
        comb = np.zeros(n)
        comb[677] = 1.8
        w = Window(start=380.0, end=703.0, peak=Peak(t=677.0, value=1.8))
        motion = np.ones(n)
        score_window(w, comb, {"loud": comb}, [], [], game_events=RecapTests.EV, motion=motion)
        self.assertGreaterEqual(w.score, 6.5, w.reasons)
        self.assertTrue(any("payoff on screen" in r for r in w.reasons))


class MenuTests(unittest.TestCase):
    def test_friend_list_ace_is_not_a_wipe(self):
        texts = ["Old friends are online. Play together!", "Ace", "Crown V", "Quick Invite", "ADD FRIEND",
                 "INVITE TO TEAM", "1 Idle", "THEME", "WORKSHOP"]
        self.assertEqual([], vision.banner_events(10.0, texts))

    def test_in_game_ace_still_counts(self):
        ev = vision.banner_events(10.0, ["Remaining 12", "ACE", "Eliminations 4"])
        self.assertIn("wipe", [e[2] for e in ev])


class BroadcastWinTests(unittest.TestCase):
    def test_wwcd_graphic_is_a_win(self):
        # PMGC broadcast: the win shows as a "<TEAM> WWCD HIGHLIGHTS" graphic, no chicken-dinner text
        ev = vision.banner_events(5.0, ["PUBGMOBILE", "THEGAUNTLET", "DAY2MATCH7/12", "WWCD", "HIGHLIGHTS", "AKG"])
        self.assertIn("win", [e[2] for e in ev])

    def test_scoreboard_wwcd_column_is_not_a_win(self):
        ev = vision.banner_events(5.0, ["Team", "Time", "24:49", "Elims 9", "AKAKG", "MGLZ", "WWCD", "WWCD"])
        self.assertNotIn("win", [e[2] for e in ev])


class WinGapTests(unittest.TestCase):
    def test_final_fight_joins_a_late_win_graphic(self):
        ev = [(3450.0, 2.5, "kill", "k"), (3468.0, 2.5, "kill", "k"), (3480.0, 1.0, "feed", "f"),
              (3540.0, 6.0, "win", "wwcd highlights")]
        lo, hi = vision.fight_span(ev, None, 3540.0)
        self.assertLessEqual(lo, 3450.0)
        self.assertEqual(3540.0, hi)

    def test_plain_gap_still_splits_fights(self):
        ev = [(100.0, 2.5, "kill", "k"), (160.0, 2.5, "kill", "k")]
        lo, hi = vision.fight_span(ev, None, 160.0)
        self.assertEqual(160.0, lo)


class ReplayTests(unittest.TestCase):
    def test_wwcd_replay_does_not_stretch_the_fight(self):
        ev = [(3430.0, 10.0, "kill", "k"), (3438.0, 1.0, "feed", "f"), (3444.0, 1.0, "feed", "f")]
        ev += [(3534.0 + 6 * i, 6.0, "win", "wwcd highlights") for i in range(16)]
        ev += [(3551.0, 5.0, "kill", "kills 1->3"), (3588.0, 7.5, "kill", "kills 4->7")]
        lo, hi = vision.fight_span(ev, None, 3560.0)
        self.assertLessEqual(lo, 3431.0)
        self.assertLessEqual(hi, 3540.0)


class FinalFightLeadTests(unittest.TestCase):
    def test_lone_win_gets_the_minute_before(self):
        a, b = vision.extend_to_fight(139.0, 198.0, (140.0, 140.0), 180.0, win_at=140.0)
        self.assertLessEqual(a, 80.0)

    def test_fight_with_kills_keeps_normal_lead(self):
        a, b = vision.extend_to_fight(139.0, 198.0, (100.0, 140.0), 180.0, win_at=140.0)
        self.assertEqual(90.0, a)


class PeakInReplayTests(unittest.TestCase):
    def test_peak_in_replay_maps_to_the_win(self):
        ev = [(140.0 + 6 * i, 6.0, "win", "wwcd highlights") for i in range(12)]
        span = vision.fight_span(ev, None, 180.0)
        self.assertEqual((140.0, 140.0), span)
        a, b = vision.extend_to_fight(139.0, 198.0, span, 180.0, win_at=140.0)
        self.assertLessEqual(a, 80.0)
