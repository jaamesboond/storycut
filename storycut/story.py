"""STORY-CUT logic: grow each excitement peak into a full story window.

A good clip is not the loudest second, it is setup -> build -> payoff:
  * walk BACK from the peak, sentence by sentence, to where the situation
    starts (stop at a long silence / scene break, or when the setup budget
    is used up);
  * walk FORWARD to include the reaction and the payoff (stop at a long
    silence after the reaction, or when the window reaches its target);
  * snap both ends to sentence boundaries so nobody is cut mid-word;
  * optionally squeeze dead air inside the window.

Pure Python, unit-tested.
"""

from __future__ import annotations

import bisect
import re
from typing import List, Optional, Sequence

from .models import Peak, Sentence, Window, Word

_END_RE = re.compile(r"[.!?…]+[\"')\]]*$")


def sentences_from_words(words: Sequence[Word], gap: float = 0.8, max_len: float = 15.0) -> List[Sentence]:
    """Group words into sentences on end punctuation, pauses >= gap, or length > max_len."""
    out: List[Sentence] = []
    cur: List[Word] = []
    for i, w in enumerate(words):
        if cur:
            pause = w.start - cur[-1].end
            too_long = (w.end - cur[0].start) > max_len
            if pause >= gap or too_long:
                out.append(_mk(cur))
                cur = []
        cur.append(w)
        if _END_RE.search(w.text.strip()):
            out.append(_mk(cur))
            cur = []
    if cur:
        out.append(_mk(cur))
    return out


def _mk(ws: List[Word]) -> Sentence:
    return Sentence(start=ws[0].start, end=ws[-1].end,
                    text=" ".join(w.text.strip() for w in ws).strip(), words=list(ws))


def silence_gaps(sentences: Sequence[Sentence], min_gap: float = 4.0) -> List[tuple]:
    """(start, end) of speech-free gaps of at least min_gap seconds between sentences."""
    gaps = []
    for a, b in zip(sentences, sentences[1:]):
        if b.start - a.end >= min_gap:
            gaps.append((a.end, b.start))
    return gaps


def expand_window(peak: Peak, sentences: Sequence[Sentence], *, target: float = 60.0,
                  max_len: float = 180.0, min_len: float = 20.0, setup_share: float = 0.6,
                  break_gap: float = 6.0, payoff_min: float = 6.0, media_end: Optional[float] = None,
                  scene_cuts: Sequence[float] = ()) -> Window:
    """Grow a peak into a story window snapped to sentence boundaries.

    setup_share: fraction of the target spent BEFORE the peak (setup + build).
    break_gap:   a speech-free gap this long before the peak is treated as the
                 start of the situation (scene break) once min setup is reached.
    payoff_min:  always keep at least this many seconds after the peak (reaction).
    """
    t = peak.t
    if not sentences:
        s = max(0.0, t - target * setup_share)
        e = t + target * (1 - setup_share)
        if media_end is not None:
            e = min(e, media_end)
        return Window(start=s, end=e, peak=peak, setup_start=s, payoff_end=e)

    starts = [s.start for s in sentences]
    # sentence containing (or just before) the peak
    i = max(0, bisect.bisect_right(starts, t) - 1)

    setup_budget = target * setup_share
    min_setup = min(10.0, setup_budget)

    # --- walk back (setup) ---
    j = i
    while j > 0:
        prev, cur = sentences[j - 1], sentences[j]
        gap = cur.start - prev.end
        used = t - cur.start
        if used >= setup_budget:
            break
        if gap >= break_gap and used >= min_setup:
            break  # the situation starts after this pause
        if _crosses_cut(prev.start, cur.start, scene_cuts) and used >= min_setup:
            break
        if t - prev.start > max_len * setup_share:
            break
        j -= 1
    start = sentences[j].start

    # --- walk forward (payoff) ---
    k = i
    end = max(sentences[i].end, t + 1.0)
    n = len(sentences)
    while k + 1 < n:
        nxt = sentences[k + 1]
        gap = nxt.start - sentences[k].end
        after_peak = sentences[k].end - t
        length = nxt.end - start
        if length > max_len:
            break
        if after_peak >= payoff_min:
            if length > target:
                break
            if gap >= break_gap:
                break
        k += 1
        end = max(end, sentences[k].end)

    # guarantee a minimum reaction after the peak even if nobody talks
    end = max(end, t + payoff_min)

    # pad short windows symmetrically-ish
    if end - start < min_len:
        need = min_len - (end - start)
        start = max(0.0, start - need * 0.5)
        end = end + need * 0.5

    start = max(0.0, start - 0.3)   # tiny lead-in so the first word is not clipped
    end = end + 0.5
    if media_end is not None:
        end = min(end, media_end)
    if end - start > max_len:
        # keep the peak, trim the setup first
        start = max(start, end - max_len)
    return Window(start=round(start, 2), end=round(end, 2), peak=peak,
                  setup_start=round(start, 2), payoff_end=round(end, 2))


def _crosses_cut(a: float, b: float, cuts: Sequence[float]) -> bool:
    return any(a < c < b for c in cuts)


def trim_dead_air(window: Window, words: Sequence[Word], max_gap: float = 2.5, pad: float = 0.4,
                  protect: Optional[Sequence[float]] = None) -> List[List[float]]:
    """Split the window into keep-pieces, dropping speech-free stretches longer than max_gap.

    The peak second is always kept (action can happen without speech), so a
    silent stretch that contains the peak is kept whole. So is any silence that overlaps
    `protect` = (start, end) of the fight the screen showed: a quiet clutch is the story,
    not dead air.
    """
    inside = [w for w in words if w.end > window.start and w.start < window.end]
    if not inside:
        return [[window.start, window.end]]
    pieces: List[List[float]] = []
    cur_s = window.start
    last_end = window.start
    for w in inside:
        in_fight = bool(protect) and last_end < protect[1] and w.start > protect[0]
        if w.start - last_end > max_gap and not (last_end <= window.peak.t <= w.start) and not in_fight:
            pieces.append([cur_s, min(window.end, last_end + pad)])
            cur_s = max(window.start, w.start - pad)
        last_end = max(last_end, w.end)
    pieces.append([cur_s, window.end])
    # drop zero/negative pieces and round
    return [[round(a, 2), round(b, 2)] for a, b in pieces if b - a > 0.3]


def merge_overlaps(windows: List[Window], max_overlap: float = 0.3) -> List[Window]:
    """Drop windows that overlap a better-scored window by more than max_overlap of the shorter one."""
    kept: List[Window] = []
    for w in sorted(windows, key=lambda x: -x.score):
        ok = True
        for k in kept:
            ov = min(w.end, k.end) - max(w.start, k.start)
            if ov > 0 and ov / max(1e-9, min(w.duration, k.duration)) > max_overlap:
                ok = False
                break
        if ok:
            kept.append(w)
    return kept


def window_text(window: Window, words: Sequence[Word]) -> str:
    return " ".join(w.text.strip() for w in words if w.start >= window.start and w.end <= window.end).strip()


# ---------------------------------------------------------------------------
# long stories: find the real setup minutes back, then condense
# ---------------------------------------------------------------------------

PLAN_RE = re.compile(
    r"\b(here'?s what (i'?m|we'?re) gonna|the plan|plan (is|this)|heist|mission|random event|"
    r"(i'?m|we'?re|we are|i am) (gonna|going to|about to) (try|do|pull|rob|steal|go|get|make|see|find|start)|"
    r"(i'?m|we'?re) about to|let'?s (try|do|go|see|rob|steal)|watch this|trying to|step one|"
    r"the idea is|challenge|we need to|i wanna|i want to)\b", re.I)

_STOP = set("""the a an and or but so to of in on at for with this that these those is are was were be been am
i you he she it we they me my your our his her their them us do did does doing done have has had
just like yeah okay ok oh uh um no yes not what why how when where who there here then than now
gonna wanna gotta going get got can could would should will dont don't im i'm it's thats that's
right really very much more some any all one two out up down off over too also let's lets go
know cause start find area feel there's they're trying fuck fucking shit mark think thing things
something anything nothing guys gonna about little because maybe actually literally good great
look looks looking wait hold okay yeah want need make made take come came back where what's
we're you're didn't doesn't isn't can't won't i've we've i'll it'll he's she's being even still
well sure kind pretty said says tell give gave keep kept went goes call here's that'll""".split())


def content_words(text: str) -> set:
    return {w for w in re.findall(r"[a-z']+", (text or "").lower()) if len(w) >= 4 and w not in _STOP}


STRONG_RE = re.compile(
    r"\b(heist|the plan|plan (is|this)|here'?s what (i'?m|we'?re) gonna|mission|random event|challenge|"
    r"greatest|about to pull|step one|the idea is|trying to (leave|escape|get|find|rob|steal|beat|finish|catch))\b",
    re.I)


def _block_words(sentences: Sequence[Sentence], i: int, n: int = 4) -> set:
    return content_words(" ".join(s.text for s in sentences[i:i + n]))


def find_story_start(peak_t: float, sentences: Sequence[Sentence], *, lookback: float = 600.0,
                     min_back: float = 20.0, scene_gap: float = 60.0, near: float = 120.0,
                     recur: float = 240.0, hop: float = 150.0, not_before: float = 0.0) -> Optional[float]:
    """Where a long story really starts: its plan / intent line ("I'm about to pull off the
    greatest heist", "trying to leave the gang", "here's what I'm gonna do").

    1. The earliest STRONG plan line in the last `lookback` seconds whose topic words keep
       coming back: at least once in the `recur` seconds before the peak and at least once
       every `hop` seconds on the way there (the streamer is still on that plan).
    2. Else the earliest plan line of any kind within `near` seconds before the peak.
    No speech-free gap of `scene_gap` seconds may sit in between (a scene change). None when
    nothing qualifies: then the normal setup walk-back is used."""
    lo = max(not_before, peak_t - lookback)
    allsent = [s for s in sentences if lo <= s.start <= peak_t + 15]
    if not allsent:
        return None
    reach = lo
    for x, y in zip(allsent, allsent[1:]):
        if y.start <= peak_t and y.start - x.end >= scene_gap:
            reach = y.start
    cand = [i for i, s in enumerate(allsent) if reach <= s.start <= peak_t - min_back]
    # distinctive words only: a word said in many sentences ("know", "guys") says nothing
    # generic words: said often OUTSIDE the stretch we are looking at (so a story's own key
    # word, said again and again during that story, still counts as its topic)
    outside = [x for x in sentences if x.start < reach or x.start > peak_t + 15]
    df: dict = {}
    for x in outside:
        for w in content_words(x.text):
            df[w] = df.get(w, 0) + 1
    lim = max(2, 0.03 * len(outside))
    rare = lambda ws: {w for w in ws if df.get(w, 0) <= lim}
    for i in cand:  # 1) strong plan lines, earliest first
        if not STRONG_RE.search(allsent[i].text):
            continue
        topic = rare(_block_words(allsent, i))
        if len(topic) < 2:
            continue
        last = allsent[i].start
        cont = True
        for s in allsent[i + 1:]:
            if s.start > peak_t + 15:
                break
            ws = rare(content_words(s.text))
            if ws & topic:
                last = max(last, s.start) if s.start <= peak_t else last
                topic |= ws
            elif s.start <= peak_t and s.start - last > hop:
                cont = False
                break
        if cont and peak_t - last <= recur and last > allsent[i].start + 20:
            return allsent[i].start
    for i in cand:  # 2) any plan line close to the peak
        if peak_t - allsent[i].start <= near and PLAN_RE.search(allsent[i].text):
            return allsent[i].start
    return None


def condense(sentences: Sequence[Sentence], start: float, end: float, peak_t: float, budget: float, *,
             curve: Optional[Sequence[float]] = None, curve_offset: float = 0.0, head: float = 18.0,
             build: float = 0.0, pad: float = 0.15) -> List[List[float]]:
    """Squeeze start..end into about budget seconds without losing the story:
    always the setup (first ~head s from start), the build (~build s before the peak) and the
    whole peak + payoff; the rest of the budget goes to the liveliest middle sentences (louder,
    plan lines, reaction cues), kept in order. Returns keep pieces [[a, b], ...]."""
    if end - start <= budget:
        return [[round(start, 2), round(end, 2)]]
    inside = [s for s in sentences if s.end > start and s.start < end]
    must: List[List[float]] = []
    # setup head: whole sentences from the start
    acc_end = start
    for s in inside:
        if s.start - start > head:
            break
        acc_end = max(acc_end, s.end)
    must.append([start, max(acc_end, min(end, start + 6.0))])
    build = build or min(45.0, max(25.0, budget * 0.2))
    tail_from = max(start, peak_t - build)
    for s in inside:  # snap the build start back to a sentence start
        if s.start <= tail_from <= s.end:
            tail_from = s.start
            break
    must.append([tail_from, end])
    used = sum(b - a for a, b in must)
    left = budget - used

    def liveliness(s: Sentence) -> float:
        v = 0.0
        if curve is not None and len(curve):
            a, b = int(max(0, s.start - curve_offset)), int(max(0, s.end - curve_offset)) + 1
            seg = curve[a:b]
            v += float(sum(seg) / max(1, len(seg))) if len(seg) else 0.0
        if PLAN_RE.search(s.text):
            v += 0.8
        if re.search(r"[!?]", s.text):
            v += 0.3
        return v + 0.02 * len(s.text.split())

    middle = [s for s in inside if s.start >= must[0][1] and s.end <= must[1][0]]
    # whole beats, not single words: runs of sentences with short pauses, 3-15 s long
    chunks: List[List[Sentence]] = []
    for s in middle:
        if chunks and s.start - chunks[-1][-1].end < 1.5 and s.end - chunks[-1][0].start <= 15.0:
            chunks[-1].append(s)
        else:
            chunks.append([s])
    picked = []
    score = lambda c: sum(liveliness(x) for x in c) / len(c)
    order = []
    if chunks:   # first the best beat of each quarter of the middle (the arc stays complete) ...
        m0, m1 = chunks[0][0].start, chunks[-1][-1].end
        q = max(1e-6, (m1 - m0) / 4)
        for k in range(4):
            inbin = [c for c in chunks if m0 + k * q <= c[0].start < m0 + (k + 1) * q]
            if inbin:
                order.append(max(inbin, key=score))
        order += [c for c in sorted(chunks, key=lambda c: -score(c)) if c not in order]  # ... then the rest
    for ch in order:
        a, b = ch[0].start - pad, ch[-1].end + pad
        d = b - a
        if 3.0 <= d <= left:
            picked.append([a, b])
            left -= d
    pieces = sorted(must + picked)
    merged: List[List[float]] = []
    for a, b in pieces:
        a, b = max(start, a), min(end, b)
        if merged and a <= merged[-1][1] + 1.0:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [[round(a, 2), round(b, 2)] for a, b in merged if b - a > 0.3]


def story_window(peak: Peak, sentences: Sequence[Sentence], *, target: float = 60.0, max_len: float = 180.0,
                 min_len: float = 20.0, lookback: float = 600.0, media_end: Optional[float] = None,
                 not_before: float = 0.0, curve: Optional[Sequence[float]] = None, curve_offset: float = 0.0,
                 share: float = 0.4) -> Window:
    """expand_window(), but a story whose plan line is minutes before the peak (a heist, a
    mission, a long bit) keeps that setup: the window spans plan -> payoff and its keep pieces
    condense it to between target and max_len seconds (about `share` of the span).
    Short stories come out exactly as expand_window() makes them."""
    base = expand_window(peak, sentences, target=target, max_len=max_len, min_len=min_len, media_end=media_end)
    base.start = max(base.start, not_before)
    st = find_story_start(peak.t, sentences, lookback=lookback, not_before=not_before)
    if st is None or st >= base.start - 10:
        return base
    st = max(not_before, st - 0.3)
    span = base.end - st
    budget = min(max_len, max(target * 1.5, span * share))
    keep = condense(sentences, st, base.end, peak.t, budget, curve=curve, curve_offset=curve_offset)
    return Window(start=round(st, 2), end=base.end, peak=peak, setup_start=round(st, 2),
                  payoff_end=base.end, keep=keep)
