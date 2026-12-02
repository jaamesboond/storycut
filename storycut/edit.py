"""Editing helpers that clip tools sell as AI features, done locally with plain rules.

Nothing here calls a model or a web service. Everything works from the word timestamps
faster-whisper already gave us, the audio loudness, and ffmpeg filters.

* jump_cuts      - drop filler words ("um", "uh", hesitant "matlab"/"yaani") and silent pauses
                   inside a clip (OpusClip "remove filler words", auto-editor silence cutting).
                   A pause is cut only when the AUDIO is quiet too, so a wordless gunfight is
                   never treated as dead air.
* punch_times /
  punch_filter   - subtle zoom-in on the peak and the strongest reactions (max 25 %, default 12 %).
* highlight_set  - which caption words get the accent colour (counts, reaction words, names).
* progress_graph - thin progress bar along the top or bottom edge.
* pick_teaser    - the strongest short line near the payoff, to show first (hook-first).
"""

from __future__ import annotations

import re
from typing import Callable, Iterable, List, Optional, Sequence, Tuple

from .models import Word
from .signals import CUE_PHRASES, cue_events, is_profane, normalize

Seg = Tuple[float, float]

# --------------------------------------------------------------------------- fillers

# Always fillers (hesitation sounds) in English, Roman Hindi/Urdu, Devanagari, Urdu script.
FILLERS = {
    "um", "umm", "ummm", "uh", "uhh", "uhhh", "uhm", "uhmm", "erm", "er", "err", "hmm", "hmmm", "hm",
    "mm", "mmm", "mhm", "ehm", "aa", "aaa", "aaaa", "amm", "ammm",
    "उम", "उम्म", "अ", "आ", "हम्म", "अम्म",
    "ام", "اممم", "آ", "ہمم",
}
# Words that are fillers only when the speaker hesitates after them ("matlab... ", "like... ").
SOFT_FILLERS = {"matlab", "yaani", "yani", "like", "basically", "so", "मतलब", "यानी", "مطلب", "یعنی"}


def _tok(text: str) -> str:
    return normalize(text).replace(" ", "").replace("'", "")


def is_filler(words: Sequence[Word], i: int, pause: float = 0.35) -> bool:
    """words[i] is a filler: a hesitation sound, or a soft filler followed by a pause."""
    t = _tok(words[i].text)
    if not t:
        return False
    if t in FILLERS or re.fullmatch(r"(u+m+|u+h+|h+m+|e+r+m*|a{2,}|m{2,})", t):
        return True
    if t in SOFT_FILLERS:
        nxt = words[i + 1].start if i + 1 < len(words) else None
        return nxt is not None and nxt - words[i].end >= pause
    return False


# --------------------------------------------------------------------------- quiet audio

def quiet_checker(samples, sr: int, words: Sequence[Word], offset: float = 0.0, drop_db: float = 12.0,
                  floor_db: float = -42.0, frame: float = 0.05) -> Callable[[float, float], bool]:
    """Return quiet(a, b): True when the audio between source times a and b is clearly below the
    speech level (90th percentile at least drop_db under the median level of the spoken parts) or
    under floor_db. samples start at source time `offset`. Needs numpy."""
    import numpy as np
    n = max(1, int(sr * frame))
    k = len(samples) // n
    if k == 0:
        return lambda a, b: False
    x = np.asarray(samples[: k * n], dtype=np.float32).reshape(k, n)
    db = 20 * np.log10(np.sqrt((x ** 2).mean(axis=1)) + 1e-9)
    idx = [int((w.start - offset) / frame) for w in words]
    spoken = [db[i] for i in idx if 0 <= i < k]
    speech = float(np.median(spoken)) if spoken else float(np.percentile(db, 75))
    thr = max(floor_db, speech - drop_db)

    def quiet(a: float, b: float) -> bool:
        i, j = int((a - offset) / frame), int((b - offset) / frame)
        i, j = max(0, i), min(k, j)
        if j <= i:
            return False
        return float(np.percentile(db[i:j], 90)) < thr

    return quiet


# --------------------------------------------------------------------------- jump cuts

def _subtract(segs: Sequence[Seg], drops: Sequence[Seg], min_piece: float) -> List[Seg]:
    out: List[Seg] = []
    drops = sorted(drops)
    for a, b in segs:
        cur = a
        for x, y in drops:
            if y <= cur or x >= b:
                continue
            if x > cur:
                out.append((cur, x))
            cur = max(cur, y)
        if b > cur:
            out.append((cur, b))
    return [(round(a, 3), round(b, 3)) for a, b in out if b - a >= min_piece]


def jump_cuts(words: Sequence[Word], segments: Sequence[Seg], *, fillers: bool = True,
              max_silence: float = 1.0, pad: float = 0.15, quiet: Optional[Callable[[float, float], bool]] = None,
              protect: Iterable[Seg] = (), min_piece: float = 0.3) -> List[Seg]:
    """Keep-pieces (source time) after removing filler words and silent pauses.

    * a filler word is removed with the quiet gap around it;
    * a pause between two words longer than max_silence is shortened to `pad` on each side, but
      ONLY when quiet(a, b) says the audio is quiet there (no quiet checker = pauses are kept);
    * nothing inside a `protect` range (the peak, the fight) is ever removed.
    """
    segs = [(float(a), float(b)) for a, b in segments]
    if not segs:
        return []
    lo, hi = segs[0][0], segs[-1][1]
    ws = sorted((w for w in words if w.end > lo and w.start < hi), key=lambda w: w.start)
    prot = [(float(a), float(b)) for a, b in protect]

    def free(a: float, b: float) -> bool:
        return all(b <= x or a >= y for x, y in prot)

    drops: List[Seg] = []
    for i, w in enumerate(ws):
        if fillers and is_filler(ws, i):
            a = w.start - 0.03
            b = w.end + 0.03
            if i + 1 < len(ws) and quiet and ws[i + 1].start - w.end < 1.5 and quiet(w.end, ws[i + 1].start):
                b = max(b, ws[i + 1].start - 0.06)
            if free(a, b) and not is_profane(w.text):
                drops.append((a, b))
    if quiet is not None and max_silence > 0:
        for p, q in zip(ws, ws[1:]):
            gap = q.start - p.end
            if gap <= max_silence:
                continue
            a, b = p.end + pad, q.start - pad
            if b - a > 0.2 and free(a, b) and quiet(a, b):
                drops.append((a, b))
    return _subtract(segs, drops, min_piece) or segs


def snap(segs: Sequence[Seg], origin: float, fps: float = 30.0) -> List[Seg]:
    """Move piece edges onto the frame grid (relative to origin) so video frame counts and audio
    sample counts of every piece agree; many small pieces otherwise drift A/V apart."""
    out = []
    for a, b in segs:
        a2 = origin + round((a - origin) * fps) / fps
        b2 = origin + round((b - origin) * fps) / fps
        if b2 - a2 >= 1 / fps:
            out.append((round(a2, 4), round(b2, 4)))
    return out


def to_output_time(t: float, segs: Sequence[Seg]) -> Optional[float]:
    """Source time -> output time of the concatenated pieces (first piece that contains it)."""
    acc = 0.0
    for a, b in segs:
        if a <= t <= b:
            return acc + t - a
        acc += b - a
    return None


# --------------------------------------------------------------------------- punch-in zoom

MAX_PUNCH = 0.25   # never more than 1.25x: the tight crops that hide the HUD look bad


def punch_times(words_out: Sequence[Word], peaks_out: Sequence[float] = (), clip_len: float = 0.0,
                min_weight: float = 2.0, min_gap: float = 4.0, limit: int = 5) -> List[float]:
    """Output-time moments for a punch-in: the given peaks first, then the strongest reaction
    cues ("no way", "clip that", "let's go", ...), at least min_gap apart."""
    cands = [(99.0, float(p)) for p in peaks_out if 0 <= p <= (clip_len or 1e9)]
    cands += [(w, t) for t, w, _ in cue_events(list(words_out)) if w >= min_weight]
    out: List[float] = []
    for _, t in sorted(cands, key=lambda x: (-x[0], x[1])):
        if clip_len and not (0.3 <= t <= clip_len - 0.3):
            continue
        if all(abs(t - u) >= min_gap for u in out):
            out.append(round(t, 2))
        if len(out) >= limit:
            break
    return sorted(out)


def zoom_expr(times: Sequence[float], amount: float = 0.12, ramp: float = 0.2, hold: float = 1.4,
              lead: float = 0.15) -> str:
    """ffmpeg expression of t: 1 normally, rising to 1+amount over `ramp` s just before each
    time, held for `hold` s, easing back out. Commas are safe inside single quotes."""
    amount = max(0.0, min(MAX_PUNCH, float(amount)))
    if not times or amount <= 0:
        return "1"
    env = []
    for p in times:
        a = p - lead - ramp
        b = p - lead + hold
        env.append(f"clip((t-{a:.3f})/{ramp:.3f},0,1)*clip(({b + ramp:.3f}-t)/{ramp:.3f},0,1)")
    e = env[0]
    for x in env[1:]:
        e = f"max({e},{x})"
    return f"(1+{amount:.3f}*{e})"


def punch_filter(times: Sequence[float], w: int, h: int, amount: float = 0.12) -> str:
    """Filter (for a WxH stream) that zooms into the centre at the given output times."""
    z = zoom_expr(times, amount)
    if z == "1":
        return "null"
    return (f"scale=w='trunc({w}*{z}/2)*2':h='trunc({h}*{z}/2)*2':eval=frame,"
            f"crop={w}:{h}:'(iw-{w})/2':'(ih-{h})/2'")


# --------------------------------------------------------------------------- keyword highlight

_COUNT_WORDS = {"one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"}
_COUNT_NOUNS = {"kill", "kills", "knock", "knocks", "knocked", "v", "vs", "enemies", "players", "headshots", "elims"}
_NUM_WORDS = {"double",
              "triple", "quad", "ace", "kill", "kills", "knock", "knocked", "headshot", "win", "solo", "squad", "wipe", "wiped", "dinner", "chicken"}
_CLUTCH = re.compile(r"^\d+v\d+$|^\d+$|^\d+(k|kills?)$|^x\d+$")


def highlight_set(words: Sequence[Word], keywords: Iterable[str] = (), min_weight: float = 1.5) -> set:
    """Indices of words to colour: counts (3, 1v4, double, ace), strong reaction words (single
    words from the cue table with weight >= min_weight, e.g. clutch, insane, noo) and any extra
    keywords (names). Swear words are never highlighted (they show as [beep])."""
    strong = {k for k, v in CUE_PHRASES.items() if " " not in k and v >= min_weight}
    extra = {_tok(k) for k in keywords if _tok(k)}
    out = set()
    for i, w in enumerate(words):
        t = _tok(w.text)
        if not t or is_profane(w.text):
            continue
        nxt = _tok(words[i + 1].text) if i + 1 < len(words) else ""
        if _CLUTCH.match(t) and t.isdigit() and nxt not in _COUNT_NOUNS and len(t) > 2:
            continue   # a year or a price, not a count
        if (_CLUTCH.match(t) or t in _NUM_WORDS or t in strong or t in extra
                or (t in _COUNT_WORDS and nxt in _COUNT_NOUNS)):
            out.add(i)
            if t in _COUNT_WORDS or t.isdigit():
                if nxt in _COUNT_NOUNS:
                    out.add(i + 1)
    return out


# --------------------------------------------------------------------------- progress bar

def progress_graph(src_label: str, out_label: str, w: int, h: int, clip_len: float, where: str = "bottom",
                   thickness: int = 12, color: str = "0x4ade52") -> str:
    """Filter-graph fragment: a bar that grows from left to right over the clip."""
    y = 0 if where == "top" else h - thickness
    d = max(0.1, clip_len)
    return (f"color=c={color}:s={w}x{thickness}:r=30:d={d:.3f}[pbar];"
            f"[{src_label}][pbar]overlay=x='-w+w*t/{d:.3f}':y={y}:eval=frame:eof_action=pass[{out_label}]")


# --------------------------------------------------------------------------- hook-first teaser

def pick_teaser(words: Sequence[Word], start: float, end: float, peak: Optional[float] = None,
                max_len: float = 2.5, min_len: float = 0.8) -> Optional[Seg]:
    """The strongest short spoken moment (source time) to show first: the highest-weight reaction
    cue in the clip, preferring ones at or after the peak (the payoff). None when nothing stands
    out (then the clip is better left in story order)."""
    inside = [w for w in words if w.start >= start and w.end <= end]
    best = None
    for t, wt, label in cue_events(inside):
        if wt < 2.0:
            continue
        bonus = 0.5 if peak is not None and t >= peak - 2 else 0.0
        key = wt + bonus
        if best is None or key > best[0]:
            best = (key, t)
    if best is None:
        return None
    t = best[1]
    a = max(start, t - 0.6)
    ws = [w for w in inside if w.start >= a and w.end <= a + max_len]
    b = min(end, (ws[-1].end if ws else t + 1.0) + 0.25)
    b = min(b, a + max_len)
    if b - a < min_len:
        b = min(end, a + min_len)
    return (round(a, 3), round(b, 3))
