"""On-screen game events: what the picture says happened, not only what was heard.

Audio and transcript find loud moments. A clutch can be quiet (a pro caster talking calmly,
a streamer concentrating), so storycut also reads the screen:

* motion  - cheap, always on: how much the picture changes each second (fights, flicks,
            explosions move the picture; desk talk and menus do not). numpy only.
* OCR     - optional (``pip install rapidocr-onnxruntime``): reads HUD counters and banners.
            - kill counters ("Eliminations 3", "Kills", "Elims", "K"): every verified +1 is a
              ``kill`` event. The counter box is found once with full OCR, then only that tiny
              box is re-read (recognition only), so it costs milliseconds per sample.
            - alive counters ("Remaining", "Alive", "Players left"): endgame and wins.
            - banners/kill feed words: ELIMINATED, KNOCKED, WINNER WINNER CHICKEN DINNER,
              VICTORY (ROYALE), CHAMPION, ACE, SQUAD WIPED, #1 ...
            Full-frame OCR is rate limited: it runs when the middle of the picture changes
            suddenly (a banner appears) or every ``full_every`` seconds.

Everything is returned as events ``(time, weight, label, text)`` so it plugs into the same
curve machinery as transcript cues, plus a per-second motion curve. All counts that come out
of this module are what the HUD showed; callers may print them in titles as "verified".
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

# --------------------------------------------------------------------------- text rules

# (regex on normalised OCR text, weight, label). Weight ~ how strongly it marks a moment.
BANNER_RULES: List[Tuple[re.Pattern, float, str]] = [
    (re.compile(r"winner ?winner|chicken ?dinner|victory ?royale"), 6.0, "win"),
    (re.compile(r"squad ?wiped|team ?wiped|team ?eliminated|wiped out"), 3.5, "wipe"),
    (re.compile(r"you ?(?:eliminated|knocked|killed|finished)|double ?kill|triple ?kill|"
                r"quadra ?kill|penta ?kill|multi ?kill|killing ?spree|rampage"), 2.5, "kill"),
    (re.compile(r"\beliminated\b|\bknocked\b|\bknocked out\b|\bheadshot\b"), 1.0, "feed"),
    (re.compile(r"you ?(?:died|were eliminated)|eliminated ?by|\bspectating\b"), 1.5, "death"),
]
# whole-item words only (a leaderboard "#1" or a name containing "ace" must not count)
EXACT_RULES: Dict[str, Tuple[float, str]] = {
    "victory": (5.0, "win"), "champion": (5.0, "win"), "champions": (5.0, "win"), "booyah": (5.0, "win"),
    "ace": (3.5, "wipe"), "clutch": (3.0, "clutch"), "defeat": (1.5, "death"),
}

KILL_LABELS = ("eliminations", "eliminaton", "elims", "kills", "kill", "kos", "takedowns", "frags")
ALIVE_LABELS = ("remaining", "alive", "players left", "left", "survivors")

_NORM = re.compile(r"[^a-z0-9#: ]+")


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", _NORM.sub(" ", (text or "").lower())).strip()


# words of lobby / menu / friend-list screens: there "Ace" is a rank tier and "Eliminated"
# a stats column, not an event (29 Nov TMG test: the friend list's "Ace" became a "squad wipe")
MENU_WORDS = ("settings", "inventory", "invite", "quick invite", "add friend", "friends", "clan",
              "workshop", "theme", "season", "lobby", "ready", "start", "career", "statistics",
              "collections", "rating", "team rank", "basic info", "idle", "online", "matchmaking")


def is_menu(items: Sequence[str]) -> bool:
    hits = sum(1 for it in items for m in MENU_WORDS if re.search(rf"\b{m}\b", it))
    return hits >= 2


def banner_events(t: float, texts: Sequence[str]) -> List[tuple]:
    """Keyword events in one frame's OCR text (one event per label per frame). Menu and lobby
    screens give none."""
    items = [norm(x) for x in texts]
    if is_menu(items):
        return []
    joined = " | ".join(items)
    out, seen = [], set()
    for rx, w, label in BANNER_RULES:
        if label in seen:
            continue
        m = rx.search(joined)
        if m:
            seen.add(label)
            out.append((t, w, label, m.group(0)))
    # PMGC-style broadcasts: the win is a "<TEAM> WWCD HIGHLIGHTS" graphic. A bare "WWCD" is the
    # column header of the live team scoreboard and must not count.
    if "win" not in seen and "wwcd" in items and any("highlight" in it for it in items):
        seen.add("win")
        out.append((t, 6.0, "win", "wwcd highlights"))
    for it in items:
        if it in EXACT_RULES and EXACT_RULES[it][1] not in seen:
            w, label = EXACT_RULES[it]
            seen.add(label)
            out.append((t, w, label, it))
    return out


def _num(s: str) -> Optional[int]:
    s = (s or "").strip()
    for a, b in (("O", "0"), ("o", "0"), ("D", "0"), ("Q", "0"), ("\u53e3", "0"), ("I", "1"), ("l", "1"), ("|", "1")):
        s = s.replace(a, b)
    m = re.fullmatch(r"\d{1,3}", s)
    return int(m.group(0)) if m else None


def find_counters(items: Sequence[tuple]) -> Dict[str, tuple]:
    """Locate HUD counters in full-frame OCR items [(box4pts, text, conf), ...].
    Returns {'kills': (x, y, w, h), 'alive': (x, y, w, h)} for the NUMBER next to each label
    (same text line: number right of the label, or the label text itself ending in a number)."""
    out: Dict[str, tuple] = {}
    boxes = []
    for pts, text, conf in items:
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        boxes.append((min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys), str(text), float(conf)))
    for kind, labels in (("kills", KILL_LABELS), ("alive", ALIVE_LABELS)):
        for x, y, w, h, text, conf in boxes:
            n = norm(text)
            lab = next((lb for lb in labels if n == lb or n.startswith(lb + " ")), None)
            if lab is None:
                continue
            tail = n[len(lab):].strip()
            if tail and _num(tail) is not None:     # "eliminations 3" read as one item
                out.setdefault(kind, (x + w * len(lab) / max(1, len(n)), y, w * (1 - len(lab) / max(1, len(n))), h))
                break
            # number on the same line, just right of the label
            best = None
            for x2, y2, w2, h2, t2, _ in boxes:
                if _num(t2) is None:
                    continue
                same_line = abs((y2 + h2 / 2) - (y + h / 2)) < max(h, h2) * 0.6
                gap = x2 - (x + w)
                if same_line and -h <= gap <= 4 * h:
                    if best is None or gap < best[0]:
                        best = (gap, (x2, y2, w2, h2))
            if best:
                out.setdefault(kind, best[1])
                break
    return out


@dataclass
class CounterTracker:
    """Debounced HUD counter: a new value counts only after it was read twice in a row and
    is a plausible step (kills go up by 1-4 at a time, never down inside a match). A drop
    to a small number means a new match: the baseline resets without an event."""
    kind: str = "kills"
    value: Optional[int] = None
    _cand: Optional[int] = None
    _cand_n: int = 0
    history: List[tuple] = field(default_factory=list)

    def update(self, t: float, v: Optional[int]) -> List[tuple]:
        if v is None:
            return []
        if v == self.value:
            self._cand, self._cand_n = None, 0
            return []
        if v == self._cand:
            self._cand_n += 1
        else:
            self._cand, self._cand_n = v, 1
        if self._cand_n < 2:
            return []
        old, self.value = self.value, v
        self._cand, self._cand_n = None, 0
        self.history.append((t, v))
        if old is None:
            return []
        if self.kind == "kills":
            if 1 <= v - old <= 4:
                return [(t, 2.5 * (v - old), "kill", f"kills {old}->{v}")]
            return []        # reset (new match) or a misread: no event
        # alive: fewer players left; the last few alive are the endgame. OCR on a small HUD
        # digit often drops the leading "1" (17 -> 7, 11 -> 1 on the 29 Nov TMG test): a value
        # that is the old one minus its first digit, or a drop faster than players can die
        # (more than ~4 + 1 per 10 s), is a misread. Keep the old value.
        dt = t - (self.history[-2][0] if len(self.history) >= 2 else t - 60.0)
        so, sv = str(old), str(v)
        dropped_digit = len(so) > len(sv) and (so.endswith(sv) or so.startswith(sv))
        if v < old and (dropped_digit or old - v > 4 + dt / 10.0):
            self.history.pop()
            self.value = old
            return []
        if v < old and v <= 10:
            w = 1.0 + (10 - v) * 0.25
            if v == 1:
                return [(t, 6.0, "win", f"alive {old}->1")]
            return [(t, w, "endgame", f"alive {old}->{v}")]
        return []


# --------------------------------------------------------------------------- OCR backend

_OCR = None


def ocr_engine():
    """RapidOCR (onnxruntime) if installed, else None. One CPU thread: it runs beside whisper."""
    global _OCR
    if _OCR is None:
        try:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore
            _OCR = RapidOCR(intra_op_num_threads=1, inter_op_num_threads=1)
        except Exception:
            _OCR = False
    return _OCR or None


def ocr_available() -> bool:
    return ocr_engine() is not None


def ocr_items(img) -> List[tuple]:
    eng = ocr_engine()
    if eng is None or img is None:
        return []
    try:
        res, _ = eng(np.ascontiguousarray(img[..., ::-1]))   # RGB -> BGR
    except Exception:
        return []
    return [(r[0], r[1], r[2]) for r in (res or []) if r and r[2] >= 0.5]


def ocr_number(img, box) -> Optional[int]:
    """Recognition-only read of a tiny counter box (milliseconds)."""
    eng = ocr_engine()
    if eng is None:
        return None
    x, y, w, h = (int(round(v)) for v in box)
    pad = max(2, h // 3)
    side = max(pad, int(w * 0.6), h)      # numbers change width (7 -> 17): keep both digits in the crop
    crop = img[max(0, y - pad):y + h + pad, max(0, x - side):x + w + side]
    if crop.size == 0:
        return None
    try:
        res, _ = eng(np.ascontiguousarray(crop[..., ::-1]), use_det=False, use_cls=False, use_rec=True)
    except Exception:
        return None
    if not res:
        return None
    r = res[0]
    text = r[0] if isinstance(r[0], str) else (r[1] if len(r) > 1 else "")
    return _num(re.sub(r"[^0-9OoDQIl|\u53e3]", "", str(text)))


# --------------------------------------------------------------------------- scanning

def decode(src: str, start: float, dur: float, fps: float = 2.0, width: int = 640, nice: int = 0):
    """RGB frames [N,h,w,3] of src[start:start+dur] at fps. Accurate seek, small frames."""
    from .frame import probe_size
    sw, sh = probe_size(src)
    h = int(round(sh * width / sw / 2)) * 2
    cmd = (["nice", "-n", str(nice)] if nice else []) + [
        "ffmpeg", "-v", "error", "-ss", f"{max(0.0, start):.3f}", "-t", f"{dur:.3f}", "-i", src,
        "-an", "-vf", f"fps={fps},scale={width}:{h}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    raw = subprocess.run(cmd, capture_output=True).stdout
    n = len(raw) // (width * h * 3)
    if n == 0:
        return np.zeros((0, h, width, 3), np.uint8)
    return np.frombuffer(raw[: n * width * h * 3], dtype=np.uint8).reshape(n, h, width, 3)


def keyframe_motion(src: str, start: float = 0.0, dur: Optional[float] = None, width: int = 160,
                    nice: int = 0, timeout: float = 3600.0) -> np.ndarray:
    """Cheap whole-file motion curve: decode ONLY keyframes (``-skip_frame nokey``, ~1 every
    1-4 s in stream recordings) at thumbnail size and take the picture change between them.
    A 4-hour 1080p60 recording costs minutes, not hours, because no other frame is decoded.
    Returns a per-second curve (len = dur) on the [start, start+dur] timeline; seconds between
    keyframes get the value of the following keyframe."""
    from .frame import probe_size
    sw, sh = probe_size(src)
    h = max(2, int(round(sh * width / sw / 2)) * 2)
    cmd = (["nice", "-n", str(nice)] if nice else []) + ["ffmpeg", "-v", "info", "-hide_banner",
           "-skip_frame", "nokey", "-ss", f"{max(0.0, start):.3f}"]
    if dur:
        cmd += ["-t", f"{dur:.3f}"]
    cmd += ["-i", src, "-an", "-vf", f"scale={width}:{h},showinfo", "-fps_mode", "passthrough",
            "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except (subprocess.SubprocessError, OSError):
        return np.zeros(0)
    times = [float(m.group(1)) for m in re.finditer(rb"pts_time:\s*([0-9.]+)", r.stderr)]
    n = len(r.stdout) // (width * h)
    if n == 0:
        return np.zeros(0)
    fr = np.frombuffer(r.stdout[: n * width * h], dtype=np.uint8).reshape(n, h, width).astype(np.float32)
    times = times[:n] if len(times) >= n else list(np.linspace(0, dur or n * 2.0, n))
    length = int(dur) if dur else int(times[-1]) + 1
    return motion_from_keyframes(fr, times, length)


def motion_from_keyframes(frames, times, length: int) -> np.ndarray:
    """Per-second curve from keyframe thumbnails [N,h,w] and their times (s, clip timeline)."""
    out = np.zeros(max(0, length))
    prev_t = 0.0
    for i in range(1, len(frames)):
        d = float(np.abs(frames[i] - frames[i - 1]).mean())
        a, b = int(max(0.0, prev_t)), int(min(length, max(prev_t + 1, times[i])))
        out[a:b] = np.maximum(out[a:b], d)
        prev_t = times[i]
    return out


def _small(f):
    g = f[::4, ::4].astype(np.float32)
    return 0.299 * g[..., 0] + 0.587 * g[..., 1] + 0.114 * g[..., 2]


class Scanner:
    """Incremental screen reader. Call scan(src, a, b) on consecutive ranges; it keeps the
    counter boxes and trackers between calls so a live stream can be scanned minute by minute.

    events: [(t, weight, label, text)] in source seconds; motion: {second: value}."""

    def __init__(self, ocr: bool = True, fps: float = 2.0, full_every: float = 20.0,
                 burst_gap: float = 6.0, width: int = 960, nice: int = 0):
        self.use_ocr = bool(ocr) and ocr_available()
        self.fps, self.full_every, self.burst_gap, self.width, self.nice = fps, full_every, burst_gap, width, nice
        self.events: List[tuple] = []
        self.motion: Dict[int, float] = {}
        self.boxes: Dict[str, tuple] = {}
        self.trackers = {"kills": CounterTracker("kills"), "alive": CounterTracker("alive")}
        self.last_full = -1e9
        self.ocr_calls = 0
        self.scanned_to = 0.0
        self._prev = None
        self._band_ref = None
        self._miss = 0

    def scan(self, src: str, a: float, b: float, shift: float = 0.0) -> List[tuple]:
        """Read src[a:b] (source seconds). Events/motion are stored at (source time - shift),
        so a live session can keep everything on its stream timeline."""
        frames = decode(src, a, b - a, fps=self.fps, width=self.width, nice=self.nice)
        new: List[tuple] = []
        for i, f in enumerate(frames):
            t = a + i / self.fps - shift
            new += self.feed(t, f)
        self.scanned_to = max(self.scanned_to, a - shift + len(frames) / self.fps)
        return new

    def feed(self, t: float, f) -> List[tuple]:
        """One frame (RGB, ~640 px wide) at source time t."""
        g = _small(f)
        new: List[tuple] = []
        if self._prev is not None and self._prev.shape == g.shape:
            m = float(np.abs(g - self._prev).mean())
            s = int(t)
            self.motion[s] = max(self.motion.get(s, 0.0), m)
        self._prev = g
        if not self.use_ocr:
            return new
        h = g.shape[0]
        band = g[int(h * 0.15):int(h * 0.75)]
        jump = 0.0
        if self._band_ref is not None and self._band_ref.shape == band.shape:
            jump = float(np.abs(band - self._band_ref).mean())
        self._band_ref = band if self._band_ref is None else 0.7 * self._band_ref + 0.3 * band
        due = t - self.last_full >= self.full_every or (jump > 18.0 and t - self.last_full >= self.burst_gap)
        if due:
            self.last_full = t
            items = ocr_items(f)
            self.ocr_calls += 1
            new += banner_events(t, [x[1] for x in items])
            found = find_counters(items)
            if found:
                self.boxes.update(found)
                self._miss = 0
            for kind, box in found.items():
                for x2, y2, w2, h2, txt in [(*_bbox(p), tx) for p, tx, _ in items]:
                    if abs(x2 - box[0]) < 3 and abs(y2 - box[1]) < 3:
                        new += self.trackers[kind].update(t, _num(txt))
        else:
            for kind, box in list(self.boxes.items()):
                v = ocr_number(f, box)
                self.ocr_calls += 1
                if v is None:
                    self._miss += 1
                    if self._miss > 60:      # HUD gone (replay, menu, other layout): find it again
                        self.boxes.clear()
                        self._miss = 0
                    continue
                new += self.trackers[kind].update(t, v)
        self.events += new
        return new

    def motion_curve(self, n: int, start: int = 0) -> np.ndarray:
        c = np.zeros(max(0, n))
        for s, v in self.motion.items():
            if start <= s < start + n:
                c[s - start] = v
        return c


def _bbox(pts):
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)


# --------------------------------------------------------------------------- story helpers

def fight_span(events: Sequence[tuple], motion: Optional[np.ndarray], peak_t: float, *,
               lookback: float = 150.0, lookahead: float = 40.0, gap: float = 25.0,
               offset: float = 0.0, win_gap: float = 100.0) -> Optional[Tuple[float, float]]:
    """The fight around a peak: chain kill/feed/wipe/win events (and busy-motion seconds)
    that are at most `gap` s apart, starting from the event nearest the peak.
    Returns (start, end) in the same timeline as events (offset subtracted), or None."""
    # a win banner / WWCD replay graphic stays up and is read again every few seconds: only the
    # first reading of a run is the win moment, the rest is replay and must not stretch the fight
    wins_all = sorted(e[0] - offset for e in events if e[2] == "win")
    repeat = {t for i, t in enumerate(wins_all) if i and t - wins_all[i - 1] <= 10.0}
    fe = sorted(e[0] - offset for e in events
                if e[2] in ("kill", "feed", "wipe", "clutch", "win", "endgame", "death")
                and not (e[2] == "win" and e[0] - offset in repeat))
    if repeat:
        # kills read during a replay (the graphic's own counter) are not part of the live fight
        runs = [t for t in wins_all if t not in repeat]
        def in_replay(t):
            return any(r < t <= r + 10.0 * 20 and any(abs(t - q) <= 10.0 for q in wins_all if q > r)
                       for r in runs)
        fe = [t for t in fe if t in runs or not in_replay(t)]
    fe = [t for t in fe if peak_t - lookback <= t <= peak_t + lookahead]
    if not fe:
        return None
    # a peak inside a win replay (the graphic read again every few seconds) belongs to that win
    for r in sorted(t for t in wins_all if t not in repeat):
        run_end = r
        for q in wins_all:
            if q > run_end and q - run_end <= 10.0:
                run_end = q
        if r <= peak_t <= run_end + 10.0 and r in fe:
            peak_t = r
            break
    near = min(fe, key=lambda t: abs(t - peak_t))
    if abs(near - peak_t) > gap * 1.5:
        return None
    wins = sorted(e[0] - offset for e in events if e[2] in ("win", "wipe"))
    lo = hi = near
    first = True
    for t in sorted((x for x in fe if x < near), reverse=True):
        # a win banner / broadcast WWCD graphic can come up to a minute after the last kill: the
        # final fight still belongs to it (27 Nov PMGC: the AKG win story started after the fight)
        g = win_gap if first and any(abs(lo - w) < 1.0 for w in wins) else gap
        if lo - t <= g:
            lo = t
            first = False
        else:
            break
    for t in (x for x in fe if x > near):
        if t - hi <= gap:
            hi = t
        else:
            break
    # busy motion right before the first kill is the run-up of the same fight
    if motion is not None and len(motion):
        base = float(np.median(motion)) if len(motion) > 30 else 0.0
        i = int(lo) - 1
        steps = 0
        while i > 0 and i < len(motion) and steps < 30 and motion[i] > base * 1.3:
            i -= 1
            steps += 1
        lo = min(lo, float(i + 1))
    return float(lo), float(hi)


def action_share(motion: Optional[np.ndarray], a: float, b: float) -> Optional[float]:
    """Share of seconds in [a, b] with above-median motion (None without motion data)."""
    if motion is None or len(motion) < 30:
        return None
    seg = motion[max(0, int(a)):max(0, int(b))]
    if len(seg) == 0:
        return None
    return float((seg > np.median(motion)).mean())


def summarise(events: Sequence[tuple], a: float, b: float) -> dict:
    """Verified on-screen facts inside [a, b]: kills (HUD steps), feed lines, win banner."""
    ev = [e for e in events if a <= e[0] <= b]
    kills = 0
    for e in ev:
        if e[2] == "kill" and e[3].startswith("kills "):
            o, n = e[3][6:].split("->")
            kills += int(n) - int(o)
    tot = [int(e[3][6:].split("->")[1]) for e in ev if e[2] == "kill" and e[3].startswith("kills ")]
    return {"kills": kills, "kills_total": max(tot) if tot else None, "win": any(e[2] == "win" for e in ev),
            "wipe": any(e[2] == "wipe" for e in ev), "feed": sum(1 for e in ev if e[2] == "feed"),
            "death": any(e[2] == "death" for e in ev),
            "alive_min": min((int(e[3].split("->")[1]) for e in ev if e[3].startswith("alive ")), default=None)}


FIGHT_LABELS = ("kill", "feed", "wipe", "clutch", "win", "endgame", "death")


def match_recap(events: Sequence[tuple], start: float, end: float, max_len: float, *,
                lookback: float = 420.0, before: float = 14.0, after: float = 6.0) -> Optional[List[list]]:
    """A chicken dinner is the end of a whole match: the kills that got the team there are
    minutes earlier (29 Nov TMG test: kills at 6:30, 6:48, 8:18, WIN at 11:17, and the win story
    showed none of them). For a window [start, end] holding a win banner, return condensed
    pieces: a short piece around each earlier kill of the same match, then the window itself,
    at most max_len seconds in total (the oldest kill pieces go first). None when there is
    nothing earlier to add."""
    wins = [e[0] for e in events if e[2] == "win" and start <= e[0] <= end]
    if not wins:
        return None
    lb = start - lookback
    prev = [e[0] for e in events if e[2] == "win" and lb <= e[0] < start - 60.0]
    if prev:
        lb = max(prev) + 30.0            # the previous match ended there
    kills = sorted(e[0] for e in events if e[2] in ("kill", "wipe", "clutch") and lb <= e[0] < start - 3.0)
    if not kills:
        return None
    pieces: List[list] = []
    for t in kills:
        a, b = max(lb, t - before), min(start, t + after)
        if pieces and a <= pieces[-1][1] + 4.0:
            pieces[-1][1] = max(pieces[-1][1], b)
        else:
            pieces.append([a, b])
    final = [float(start), float(end)]
    room = max_len - (end - start)
    while pieces and sum(b - a for a, b in pieces) > room:
        pieces.pop(0)
    if not pieces:
        return None
    return [[round(a, 2), round(b, 2)] for a, b in pieces] + [final]


def drop_other_fights(keep: Sequence[Sequence[float]], events: Sequence[tuple],
                      fight: Optional[Tuple[float, float]], margin: float = 8.0) -> List[list]:
    """A condensed story keeps pieces from minutes back (the plan line). A piece that ends
    before this fight starts but has its OWN kills/feed lines is a different fight: stitching it
    in tells a false story (27 Nov test). Drop those pieces; keep talk-only setup pieces."""
    if not keep or not fight:
        return [list(k) for k in keep]
    fa = fight[0]
    out = []
    for a, b in keep:
        if b < fa - margin and any(a <= e[0] <= b and e[2] in FIGHT_LABELS for e in events):
            continue
        out.append([a, b])
    return out or [list(keep[-1])]


def extend_to_fight(start: float, end: float, fight: Optional[Tuple[float, float]], max_len: float,
                    limit: Optional[float] = None, lead: float = 10.0, tail: float = 5.0,
                    win_at: Optional[float] = None, final_lead: float = 60.0) -> Tuple[float, float]:
    """Widen [start, end] so the whole fight (plus `lead` s of run-up and `tail` s of payoff)
    is inside, never beyond max_len (then the fight end wins over the run-up)."""
    if not fight:
        return start, end
    fa, fb = fight
    if win_at is not None and abs(fa - win_at) < 1.0:
        # the screen showed the win but no kill before it (a broadcast spectating another
        # player): the final fight is the minute before the win graphic, keep it in the story
        lead = max(lead, final_lead)
    a = min(start, max(0.0, fa - lead))
    b = max(end, fb + tail)
    if limit is not None:
        b = min(b, limit)
    if b - a > max_len:
        a = max(a, b - max_len)
        if a > fa:                     # cannot hold it all: keep the decisive end
            a = max(start, b - max_len)
    return float(a), float(b)


def first_win(events: Sequence[tuple], a: float, b: float, offset: float = 0.0) -> Optional[float]:
    """Time of the first win reading in [a, b] (events timeline minus offset), or None."""
    ws = sorted(e[0] - offset for e in events if e[2] == "win" and a <= e[0] - offset <= b)
    return ws[0] if ws else None
