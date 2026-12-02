"""Live mode: follow a live stream (or a growing / local file) and emit FULL-STORY
clip candidates while the stream is still running.

    storycut live https://www.twitch.tv/<channel>        record + analyse a live stream
    storycut live recording.ts --follow                   follow a file another recorder is writing
    storycut live vod.mp4 --speed 4                       replay a file as if it were live (testing)

How it works (CPU-light, made for a small VPS):

  1. A recorder writes the stream as short MPEG-TS pieces (ffmpeg segment muxer).
     If the stream drops it re-resolves the URL and starts a new part; the story
     timeline just continues. Everything lives in the output folder, so after a
     machine restart `storycut live` with the same -o resumes where it stopped.
  2. Each new piece is decoded to 16 kHz mono once: loudness + onset per second.
  3. Speech is transcribed with faster-whisper (tiny/base by default). In `auto`
     mode storycut measures how fast whisper runs; if it can keep up it
     transcribes everything, otherwise it only transcribes the minutes around a
     spike (the setup before it and the payoff after it).
  4. A spike opens a *pending story*. storycut waits until the payoff has
     actually closed (excitement back to normal, a pause in talk, or a time cap)
     and only then grows the window back to the setup, snaps it to sentence
     ends, scores it 0-10 with reasons and emits it. Nothing is cut mid-reaction.
  5. Optional: cut each emitted story to clipNN.mp4 (+ .srt) and render a 9:16
     split-screen Short straight away.

Outputs in the folder: candidates.json (same shape as `find`, plus title,
phases and latency), live.jsonl (event log), words.json, state.json, report.md.
"""

from __future__ import annotations

import csv
import json
import os
import re
import shutil
import signal as _signal
import socket
import subprocess
import queue
import threading
import time
from dataclasses import dataclass, field, asdict
from typing import Callable, Dict, List, Optional

import numpy as np

from . import report, signals, story
from .models import Peak, Window, Word
from .score import score_window

SR = 16000
YTDLP_CANDIDATES = ("yt-dlp", os.path.expanduser("~/.local/bin/yt-dlp"))


# ---------------------------------------------------------------------------
# options + small helpers
# ---------------------------------------------------------------------------

@dataclass
class LiveOptions:
    out_dir: str = "storycut_live"
    model: str = "base"
    language: Optional[str] = None
    transcribe: str = "auto"          # auto | all | gated
    threads: int = 0
    segment: float = 6.0              # recorder piece length (s)
    step: float = 5.0                 # analysis tick (s)
    context_min: float = 15.0         # baseline: last N minutes define "normal"
    keep_min: float = 45.0            # delete recorder pieces older than this (0 = keep all)
    trigger: float = 1.1              # combined-curve value that opens a pending story
    soft_trigger: float = 0.4         # gated mode: transcribe bumps above this so speech cues can count
    close_level: float = 0.35         # payoff closed when excitement stays below this ...
    close_quiet: float = 6.0          # ... for this many seconds
    payoff_min: float = 6.0           # always wait at least this long after the peak
    payoff_max: float = 45.0          # stop waiting for the payoff after this
    target: float = 60.0
    min_len: float = 20.0
    max_len: float = 180.0
    min_gap: float = 60.0             # seconds between emitted peaks
    min_score: float = 5.5            # below this a story is logged as "dropped", not emitted
    cut: bool = False
    render: bool = False
    captions: str = "clean"
    facecam: Optional[str] = None
    gameplay: Optional[str] = None
    hook: Optional[str] = None
    chat: str = "auto"                # auto (Twitch IRC for twitch URLs) | off | path to a growing chat file
    follow: bool = False              # input is a file another program is still writing
    speed: float = 1.0                # replay speed for local files (testing)
    wait_live: float = 0.0            # if the channel is offline, keep checking this many minutes
    max_minutes: float = 0.0          # stop after this much stream time (0 = until it ends)
    name: Optional[str] = None        # streamer name for titles (auto from yt-dlp for URLs)
    game: Optional[str] = None        # game name for titles (auto from the stream title when it can)
    condense: bool = True             # long stories: keep the plan minutes back, condensed to <= max_len
    lookback: float = 600.0           # how far back a long story's plan line may be (s)
    stall: float = 0.0                # recorder: no new piece for this long = stream stalled (0 = auto)
    live_check: float = 120.0         # recorder: ask yt-dlp if the stream is still live every N s
    nice: int = 10                    # cut/render worker niceness (analysis keeps priority)
    backfill: bool = True             # transcribe any skipped chunk once analysis has caught up
    vision: str = "auto"              # read the screen: auto (motion always, OCR if installed) | motion | off
    max_mb: float = 50.0              # hard size budget per Short (manual uploads cap at ~50 MB)
    fill: str = "blur"                # no-facecam layout: blur | crop | bars
    render_lock: Optional[str] = None # flock this file around every render (share with other jobs)
    recap: bool = True                # a chicken dinner story also shows the match's earlier kills
    from_edge: float = -1.0           # --follow: start this many s before the file's end (-1 = from the start)
    log: bool = True
    on_event: Optional[Callable[[dict], None]] = None

    def public(self) -> dict:
        d = asdict(self)
        d.pop("on_event", None)
        return d


def find_ytdlp() -> Optional[str]:
    for c in YTDLP_CANDIDATES:
        p = shutil.which(c) or (c if os.path.isfile(c) and os.access(c, os.X_OK) else None)
        if p:
            return p
    return None


def is_url(s: str) -> bool:
    return bool(re.match(r"^https?://", s or ""))


def twitch_channel(url: str) -> Optional[str]:
    m = re.match(r"^https?://(?:www\.|m\.)?twitch\.tv/([A-Za-z0-9_]{2,25})/?(?:\?.*)?$", url or "")
    return m.group(1).lower() if m and m.group(1).lower() not in ("videos", "directory") else None


def short_title(text: str, n: int = 60) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1].rsplit(" ", 1)[0] + "…"


CATEGORY_BY_CUE = [
    ("funny", {"laugh", "laughing", "i'm dead", "lmao"}),
    ("clutch", {"clutch", "let's go", "lets go", "bach gaya", "bach gaye", "insane"}),
    ("shock", {"no way", "what the", "what just happened", "oh my god", "i can't believe", "bro what",
               "are you serious", "plot twist", "kya hua", "oh bhai"}),
    ("scary", {"jumpscare", "scream", "scared", "help", "run", "bhago"}),
    ("sad", {"i'm crying", "crying", "sad", "rip", "goodbye"}),
    ("fail", {"wasted", "he's dead", "mar gaya", "mar gaye", "nooo", "noo", "no no no", "nahi nahi"}),
]


def categorise(labels) -> str:
    best, hits = "moment", 0
    for cat, keys in CATEGORY_BY_CUE:
        h = sum(1 for x in labels if x in keys)
        if h > hits:
            best, hits = cat, h
    return best


TITLE_VERB = {"funny": "LOSES IT", "clutch": "PULLS IT OFF", "shock": "CAN'T BELIEVE IT", "scary": "GETS SCARED",
              "sad": "BREAKS DOWN", "fail": "GETS DESTROYED", "moment": "WENT CRAZY"}
TITLE_EMOJI = {"funny": "\U0001F602", "clutch": "\U0001F525", "shock": "\U0001F631", "scary": "\U0001F480",
               "sad": "\U0001F622", "fail": "\U0001F480", "moment": "\U0001F525"}
_TOPIC_RE = re.compile(r"\b(heist|bank|gang|cops|police|train|jet|plane|helicopter|boss|mission|chase|car|"
                       r"bugatti|tower|race|prison|zombie|ending|final|boat|robbery|escape)\b", re.I)


def _clean_quote(text: str, n: int = 34) -> str:
    q = re.sub(r"[\"“”]", "", re.sub(r"\s+", " ", text or "")).strip(" ,.-")
    from .signals import is_profane
    q = " ".join(("*" * len(x)) if is_profane(re.sub(r"[^a-z']", "", x.lower())) else x for x in q.split())
    if len(q) <= n:
        return q
    return q[:n].rsplit(" ", 1)[0]


def story_title(w: Window, words: List[Word], cues: List[tuple], offset: float = 0.0,
                name: Optional[str] = None, game: Optional[str] = None, facts: Optional[dict] = None,
                used: Optional[List[str]] = None) -> dict:
    """A clean, postable title built from what was actually said, no AI needed:
    NAME + CAPS verb for the kind of moment + what it was about (heist, gang, cops...) or the
    shout, plus one emoji. Max 70 characters, no hashtags, swears masked.
    The old debug label ('"NO WAY" after: <setup line>') stays in 'label'."""
    near = [e for e in cues if w.peak.t - 6 <= e[0] <= w.peak.t + 12]
    after = [e for e in cues if w.peak.t - 6 <= e[0] <= w.end]
    labels = [e[2] for e in after]
    cat = categorise(labels)
    shout = ""
    strong = sorted((e for e in near if e[2] not in ("swear",)), key=lambda e: -e[1])
    if strong:
        shout = strong[0][2]
    # the setup line: last full sentence that ends before the peak
    sents = story.sentences_from_words([x for x in words if w.start <= x.start <= w.peak.t])
    setup_line = ""
    for s in reversed(sents):
        if len(s.text.split()) >= 4:
            setup_line = s.text
            break
    if shout and setup_line:
        label = f'"{shout.upper()}" after: {short_title(setup_line, 48)}'
    elif shout:
        label = f'"{shout.upper()}" ({cat})'
    elif setup_line:
        label = short_title(setup_line, 60)
    else:
        label = f"{cat.capitalize()} at {report.fmt_hms(w.peak.t + offset)}"
    # what the story is about: the most-said topic word in the whole window
    alltext = " ".join(x.text for x in words if w.start <= x.start <= w.end)
    topics: Dict[str, int] = {}
    for m in _TOPIC_RE.finditer(alltext):
        k = m.group(1).lower()
        topics[k] = topics.get(k, 0) + 1
    order = re.sub(r"^\\b\(|\)\\b$", "", _TOPIC_RE.pattern).split("|")
    pri = lambda k: (topics[k], -(order.index(k) if k in order else 99))
    topic = max(topics, key=pri) if topics else ""
    who = (name or "").strip()
    if not who and not shout and not setup_line and not topic:
        title = f"Moment at {report.fmt_hms(w.peak.t + offset)}"
    else:
        verb = TITLE_VERB.get(cat, "WENT CRAZY")
        subj = who or "Streamer"
        if topic:
            about = {"heist": "the Heist", "bank": "the Bank Job", "gang": "the Gang", "cops": "the Cops",
                     "police": "the Cops", "ending": "the Ending", "final": "the Final"}.get(topic, f"the {topic}")
            prep = "at" if topic in ("tower", "bank", "prison") else "during"
            title = f"{subj} {verb} {prep} {about}"
            if shout and shout not in ("laugh", "swear") and len(title) + len(shout) + 3 <= 60:
                title += f' "{_clean_quote(shout.upper(), 20)}"'
        elif shout and shout not in ("laugh", "swear"):
            title = f'{subj} {verb} "{_clean_quote(shout.upper(), 24)}"'
        else:
            q = _clean_quote(setup_line)
            latin = sum(c.isascii() for c in q) / max(1, len(q))
            # titles are English: a quote in another script (or nothing left after cleaning)
            # must not leave "WENT CRAZY:  in" behind (29 Nov TMG test)
            title = f"{subj} {verb}: {q}" if q and latin >= 0.8 and len(q.split()) >= 3 else f"{subj} {verb}"
        if game and game.lower() not in title.lower() and len(title) + len(game) + 4 <= 66:
            title += f" in {game}"
        title = title[:66].rstrip(" :,") + " " + TITLE_EMOJI.get(cat, "")
        title = title.strip()
    # verified on-screen facts beat transcript guesses: counts only when the HUD showed them
    f = facts or {}
    who = (name or "").strip() or "Streamer"
    fact_title = None
    if f.get("win") and max(f.get("kills_total") or 0, f.get("kills", 0)) >= 2:
        # the HUD's own number at the end of the match ("Eliminations 5"), not just the steps seen
        fact_title = f"{who} Takes the CHICKEN DINNER With {max(f.get('kills_total') or 0, f['kills'])} Kills"
    elif f.get("win"):
        fact_title = f"{who} WINS IT in the Final Circle"
    elif f.get("kills", 0) >= 3:
        fact_title = f"{who} Drops {f['kills']} Kills in One Fight"
    elif f.get("wipe"):
        fact_title = f"{who} WIPES the Whole Squad"
    elif f.get("kills", 0) == 2:
        fact_title = f"{who} Gets a Quick DOUBLE Kill"
    if fact_title:
        cat = "clutch" if f.get("win") or f.get("kills", 0) >= 2 or f.get("wipe") else cat
        if game and game.lower() not in fact_title.lower() and len(fact_title) + len(game) + 4 <= 66:
            fact_title += f" in {game}"
        title = fact_title[:66] + " " + TITLE_EMOJI.get(cat, "")
    title = unique_title(title.strip(), used or [], setup_line=setup_line, shout=shout, when=w.peak.t + offset)
    return {"title": title, "label": label, "category": cat, "shout": shout, "setup_line": setup_line,
            "topic": topic, "facts": f}


def _title_key(t: str) -> str:
    return re.sub(r"[^a-z0-9 ]", "", (t or "").lower()).strip()


def unique_title(title: str, used: List[str], setup_line: str = "", shout: str = "", when: float = 0.0) -> str:
    """Never post the same title twice in one stream (the 27 Nov test had one title 6x).
    First try the setup line as the hook, then a different angle word, then the stream time."""
    keys = {_title_key(u) for u in used}
    # also refuse near-duplicates: same words except the quote
    stems = {_title_key(re.sub(r'"[^"]*"', "", u)) for u in used}
    def ok(t):
        return _title_key(t) not in keys and _title_key(re.sub(r'"[^"]*"', "", t)) not in stems
    if ok(title):
        return title
    emoji = title[-1] if title and ord(title[-1]) > 0x2000 else ""
    base = title[:-1].strip() if emoji else title
    base_noq = re.sub(r'\s*"[^"]*"', "", base).strip(" :")
    alts = []
    if setup_line:
        alts.append(f"{base_noq.split(':')[0]}: {_clean_quote(setup_line, 30)}")
    for tag in ("AGAIN", "One More Time", "Round 2", "Not Again", "Back at It"):
        alts.append(f"{base_noq} {tag}")
    alts.append(f"{base_noq} ({report.fmt_hms(when)})")
    for a in alts:
        cand = (a[:66].rstrip(" :,") + (" " + emoji if emoji else "")).strip()
        if ok(cand):
            return cand
    return f"{base_noq[:50]} #{len(used) + 1} {emoji}".strip()


def story_phases(w: Window, combined: np.ndarray, level: float = 0.2) -> dict:
    """setup -> build -> peak -> payoff boundaries (stream seconds)."""
    t = int(w.peak.t)
    a = int(w.start)
    build = a
    for i in range(min(t, len(combined) - 1), a, -1):
        if combined[i] < level:
            build = i
            break
    build = max(float(w.start), min(float(build), w.peak.t - 1.0))
    return {"setup": [w.start, build], "build": [build, max(float(build), w.peak.t - 1.0)],
            "peak": [max(w.start, w.peak.t - 1.0), min(w.end, w.peak.t + 2.0)],
            "payoff": [min(w.end, w.peak.t + 2.0), w.end]}


# ---------------------------------------------------------------------------
# audio decoding of one piece
# ---------------------------------------------------------------------------

def decode_audio(src: str, start: Optional[float] = None, duration: Optional[float] = None) -> np.ndarray:
    cmd = ["ffmpeg", "-v", "error", "-nostdin"]
    if start is not None:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", src]
    if duration is not None:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode != 0 and not r.stdout:
        raise RuntimeError(r.stderr.decode("utf-8", "replace").strip()[-300:] or "ffmpeg decode failed")
    return np.frombuffer(r.stdout, dtype=np.int16).astype(np.float32) / 32768.0


def probe_duration(path: str) -> Optional[float]:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        return float(r.stdout.strip().splitlines()[0])
    except (ValueError, IndexError):
        return None


# ---------------------------------------------------------------------------
# recorder: stream / replay -> numbered MPEG-TS pieces
# ---------------------------------------------------------------------------

class NotLive(Exception):
    pass


def resolve_stream(url: str, check_live: bool = True) -> dict:
    """Ask yt-dlp for the live stream's media URLs. Raises NotLive when offline."""
    exe = find_ytdlp()
    if not exe:
        raise RuntimeError("yt-dlp not found (pip install yt-dlp)")
    st = live_status(url) if check_live else None
    if st in ("was_live", "post_live", "not_live"):
        # after a drop yt-dlp would happily hand back the VOD: that is not the live stream any more
        raise NotLive(f"stream status is {st}")
    r = subprocess.run([exe, "-f", "best/bestvideo+bestaudio", "-g", "--no-playlist", "--no-warnings", url],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=120)
    urls = [x for x in r.stdout.splitlines() if x.startswith("http")]
    if r.returncode != 0 or not urls:
        err = (r.stderr or "").strip()
        if re.search(r"not (currently )?live|offline|is not live|will begin|no video formats", err, re.I):
            raise NotLive(err[-200:])
        raise RuntimeError(err[-300:] or "yt-dlp could not resolve the stream")
    return {"urls": urls[:2]}


def live_status(url: str, timeout: float = 60.0) -> Optional[str]:
    """yt-dlp's live_status for a URL: is_live / was_live / post_live / not_live / is_upcoming.
    None when it cannot tell (network, bot check)."""
    exe = find_ytdlp()
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "--skip-download", "--no-playlist", "--no-warnings", "--print", "%(live_status)s", url],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None
    out = (r.stdout or "").strip().splitlines()
    if out and out[-1] in ("is_live", "was_live", "post_live", "not_live", "is_upcoming"):
        return out[-1]
    err = r.stderr or ""
    if re.search(r"not (currently )?live|offline|is not live|has ended|will begin", err, re.I):
        return "not_live"
    return None


def stream_info(url: str, timeout: float = 60.0) -> dict:
    """Channel name and stream title (for clean titles). Empty dict when unknown."""
    exe = find_ytdlp()
    if not exe:
        return {}
    try:
        r = subprocess.run([exe, "--skip-download", "--no-playlist", "--no-warnings", "--print",
                            "%(channel)s\t%(title)s", url], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return {}
    line = (r.stdout or "").strip().splitlines()
    if not line or "\t" not in line[-1]:
        return {}
    ch, ti = line[-1].split("\t", 1)
    return {"channel": None if ch in ("NA", "") else ch, "title": ti}


GAMES = ["GTA 6", "GTA VI", "GTA 5", "Fortnite", "Valorant", "Warzone", "Call of Duty", "PUBG", "BGMI", "Minecraft",
         "Tekken 8", "Apex", "Rainbow Six", "Elden Ring", "Roblox", "Counter-Strike", "CS2"]


def game_from_title(title: str) -> Optional[str]:
    for g in GAMES:
        if re.search(r"\b" + re.escape(g).replace(r"\ ", r"\s*") + r"\b", title or "", re.I):
            return "GTA 6" if g.upper() in ("GTA VI", "GTA 6") else g
    return None


class Recorder(threading.Thread):
    """Runs ffmpeg's segment muxer, restarting on drops. Each run is a new 'part'."""

    def __init__(self, session: "LiveSession", source: str, opts: LiveOptions, start_offset: float = 0.0):
        super().__init__(daemon=True)
        self.s, self.source, self.o = session, source, opts
        self.start_offset = start_offset    # for local replays after a resume
        self.proc: Optional[subprocess.Popen] = None
        self.stop_ev = threading.Event()
        self.finished = False               # source ended for good
        self.ended: Optional[str] = None    # why the stream ended (clean end)
        self.error: Optional[str] = None
        self.popen = subprocess.Popen       # replaceable in tests
        self.status_fn = live_status

    def _cmd(self, part: int) -> List[str]:
        d = self.s.seg_dir
        out = os.path.join(d, f"p{part:03d}_%05d.ts")
        lst = os.path.join(d, f"p{part:03d}.csv")
        base = ["ffmpeg", "-v", "error", "-nostdin", "-y"]
        if is_url(self.source):
            info = resolve_stream(self.source)
            inp = []
            for u in info["urls"]:
                inp += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "10",
                        "-rw_timeout", "20000000", "-i", u]
            maps = ["-map", "0:v:0?", "-map", f"{len(info['urls']) - 1}:a:0?"]
        else:
            inp = []
            if self.o.speed and self.o.speed > 0:  # (replays)
                inp += ["-readrate", f"{self.o.speed:g}"]
            if self.start_offset > 0:
                inp += ["-ss", f"{self.start_offset:.3f}"]
            inp += ["-i", self.source]
            maps = ["-map", "0:v:0?", "-map", "0:a:0?"]
        return base + inp + maps + ["-c", "copy", "-f", "segment", "-segment_time", f"{self.o.segment:g}",
                                    "-reset_timestamps", "1", "-segment_format", "mpegts",
                                    "-segment_list", lst, "-segment_list_type", "csv", out]

    def _newest_piece_mtime(self, part: int) -> Optional[float]:
        d = self.s.seg_dir
        best = None
        try:
            for n in os.listdir(d):
                if n.startswith(f"p{part:03d}_") and n.endswith(".ts"):
                    m = os.path.getmtime(os.path.join(d, n))
                    best = m if best is None or m > best else best
        except OSError:
            return None
        return best

    def _watch(self, part: int):
        """Wait for ffmpeg; kill it when the stream stalls (no piece grows for `stall` s) or
        when yt-dlp says the stream is over. Returns 'exit' | 'stall' | 'ended'."""
        stall = self.o.stall or max(60.0, 8 * self.o.segment)
        started = time.time()
        last_check = time.time()
        live = is_url(self.source)
        while True:
            try:
                self.proc.wait(timeout=2.0)
                return "exit"
            except subprocess.TimeoutExpired:
                pass
            if self.stop_ev.is_set():
                return "exit"
            m = self._newest_piece_mtime(part)
            ref = m if m is not None else started
            if time.time() - ref > stall:
                self._kill()
                return "stall"
            if live and self.o.live_check and time.time() - last_check >= self.o.live_check:
                last_check = time.time()
                st = self.status_fn(self.source)
                if st in ("was_live", "post_live", "not_live"):
                    self._kill()
                    return "ended"

    def _kill(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.send_signal(_signal.SIGINT)
                self.proc.wait(10)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass

    def _end(self, why: str):
        """The stream is over: not an error when we recorded something."""
        self.finished = True
        self.ended = why
        self.s.event("ended", detail=why)

    def run(self):
        waited = 0.0
        recorded = False
        while not self.stop_ev.is_set():
            part = self.s.next_part()
            try:
                cmd = self._cmd(part)
            except NotLive as e:
                if recorded:
                    self._end(f"stream is over ({str(e)[:120]})")
                    return
                if waited >= self.o.wait_live * 60:
                    self.error = "channel is not live"
                    self.s.event("offline", detail=str(e)[:200])
                    self.finished = True
                    return
                self.s.event("waiting", detail="not live yet, checking again in 60 s")
                self.stop_ev.wait(60)
                waited += 60
                continue
            except Exception as e:  # resolve error: retry a few times
                self.s.event("error", detail=str(e)[:300])
                self.stop_ev.wait(30)
                waited += 30
                if waited > max(600, self.o.wait_live * 60):
                    if recorded:
                        self._end(f"stream could not be reached again ({str(e)[:120]})")
                    else:
                        self.error = str(e)[:300]
                        self.finished = True
                    return
                continue
            self.s.event("recording", part=part)
            with open(os.path.join(self.s.dir, "ffmpeg.log"), "ab") as log:
                self.proc = self.popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log)
                how = self._watch(part)
            rc = self.proc.returncode
            if self._newest_piece_mtime(part) is not None:
                recorded = True
                waited = 0.0
            if self.stop_ev.is_set():
                return
            if not is_url(self.source):
                if how == "stall":
                    self._end("input stopped producing data")
                    return
                self.finished = True
                if rc not in (0, None, 255):
                    self.error = f"ffmpeg exited with {rc}"
                return
            if how == "ended":
                self._end("yt-dlp reports the stream has ended")
                return
            # live stream dropped (ad break, network, end of stream, stall): resolve again;
            # resolve_stream raises NotLive once the stream is over
            self.s.event("dropped", part=part, detail=f"ffmpeg {'stalled' if how == 'stall' else f'exited with {rc}'}; reconnecting")
            self.stop_ev.wait(5)

    def stop(self):
        self.stop_ev.set()
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.send_signal(_signal.SIGINT)   # lets ffmpeg close the last piece cleanly
                self.proc.wait(10)
            except Exception:
                self.proc.kill()


# ---------------------------------------------------------------------------
# optional live chat (Twitch IRC, anonymous, read-only) or a growing text file
# ---------------------------------------------------------------------------

class TwitchChat(threading.Thread):
    def __init__(self, channel: str, clock: Callable[[], float]):
        super().__init__(daemon=True)
        self.channel, self.clock = channel, clock
        self.counts: Dict[int, int] = {}
        self.clip_calls: List[float] = []
        self.stop_ev = threading.Event()
        self.ok = False

    def run(self):
        while not self.stop_ev.is_set():
            try:
                sock = socket.create_connection(("irc.chat.twitch.tv", 6667), timeout=15)
                sock.sendall(f"NICK justinfan{int(time.time()) % 90000 + 10000}\r\nJOIN #{self.channel}\r\n".encode())
                buf = b""
                self.ok = True
                while not self.stop_ev.is_set():
                    try:
                        data = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not data:
                        break
                    buf += data
                    *lines, buf = buf.split(b"\r\n")
                    for ln in lines:
                        if ln.startswith(b"PING"):
                            sock.sendall(b"PONG :tmi.twitch.tv\r\n")
                        elif b" PRIVMSG " in ln:
                            t = self.clock()
                            self.counts[int(t)] = self.counts.get(int(t), 0) + 1
                            msg = ln.split(b" :", 1)[-1].decode("utf-8", "replace").lower()
                            if re.search(r"\bclip (it|that|this)\b|^clip\b", msg):
                                self.clip_calls.append(t)
                sock.close()
            except OSError:
                self.ok = False
            self.stop_ev.wait(10)


class FileChat:
    """A growing file with one timestamp (stream seconds) per line, optionally
    followed by the message. Lets any chat logger feed storycut."""

    def __init__(self, path: str):
        self.path, self.pos = path, 0
        self.counts: Dict[int, int] = {}
        self.clip_calls: List[float] = []
        self.ok = os.path.exists(path)

    def poll(self):
        if not os.path.exists(self.path):
            return
        with open(self.path, "r", encoding="utf-8", errors="replace") as f:
            f.seek(self.pos)
            for ln in f:
                parts = re.split(r"[,\t ]", ln.strip(), maxsplit=1)
                try:
                    t = float(parts[0])
                except (ValueError, IndexError):
                    continue
                self.counts[int(t)] = self.counts.get(int(t), 0) + 1
                if len(parts) > 1 and re.search(r"\bclip (it|that|this)\b", parts[1].lower()):
                    self.clip_calls.append(t)
            self.pos = f.tell()
        self.ok = True


# ---------------------------------------------------------------------------
# whisper wrapper (model loaded once, measures its own speed)
# ---------------------------------------------------------------------------

class Transcriber:
    def __init__(self, model: str, language: Optional[str], threads: int = 0):
        self.model_name, self.language, self.threads = model, language, threads
        self._m = None
        self.rtf = None   # processing seconds per audio second (lower = faster)

    def _model(self):
        if self._m is None:
            try:
                from faster_whisper import WhisperModel
            except ImportError as e:  # pragma: no cover
                raise RuntimeError("faster-whisper is not installed: pip install faster-whisper") from e
            self._m = WhisperModel(self.model_name, device="cpu", compute_type="int8", cpu_threads=self.threads or 0)
        return self._m

    def __call__(self, audio: np.ndarray, offset: float) -> List[Word]:
        if len(audio) < SR // 2:
            return []
        t0 = time.time()
        segs, _info = self._model().transcribe(audio, language=self.language, word_timestamps=True,
                                               vad_filter=True, beam_size=1, condition_on_previous_text=False)
        out = []
        for seg in segs:
            for w in (seg.words or []):
                if w.word.strip():
                    out.append(Word(start=round(w.start + offset, 2), end=round(w.end + offset, 2),
                                    text=w.word.strip(), prob=round(float(w.probability), 3)))
        dt = time.time() - t0
        r = dt / max(1.0, len(audio) / SR)
        self.rtf = r if self.rtf is None else 0.7 * self.rtf + 0.3 * r
        return out


# ---------------------------------------------------------------------------
# interval helpers for "which seconds are transcribed"
# ---------------------------------------------------------------------------

def add_interval(iv: List[List[float]], a: float, b: float) -> List[List[float]]:
    out = sorted(iv + [[a, b]])
    merged: List[List[float]] = []
    for s, e in out:
        if merged and s <= merged[-1][1] + 0.01:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return merged


def missing(iv: List[List[float]], a: float, b: float) -> List[List[float]]:
    gaps, cur = [], a
    for s, e in sorted(iv):
        if e <= cur:
            continue
        if s >= b:
            break
        if s > cur:
            gaps.append([cur, min(s, b)])
        cur = max(cur, e)
    if cur < b:
        gaps.append([cur, b])
    return [g for g in gaps if g[1] - g[0] >= 0.5]


# ---------------------------------------------------------------------------
# the session
# ---------------------------------------------------------------------------

class CutWorker(threading.Thread):
    """Cuts and renders found stories on its own thread, one at a time, so the analysis loop
    never waits for ffmpeg (the 27 Nov live test lost 6 minutes of transcript to that)."""

    def __init__(self, session: "LiveSession"):
        super().__init__(daemon=True)
        self.s = session
        self.q: "queue.Queue[Optional[int]]" = queue.Queue()
        self.busy: Optional[int] = None
        self.renderer: Optional["RenderWorker"] = None

    def submit(self, rank: int):
        self.q.put(rank)

    def run(self):
        # cuts are seconds (stream copy) and always go first; renders run on a second thread
        # so a 7-minute render never delays the next story's clip
        if self.s.o.render and self.renderer is None:
            self.renderer = RenderWorker(self.s)
            self.renderer.start()
        while True:
            rank = self.q.get()
            if rank is None:
                self.q.task_done()
                if self.renderer is not None:
                    self.renderer.drain()
                return
            self.busy = rank
            try:
                self.s.cut(rank, render=False)
                if self.renderer is not None:
                    self.renderer.submit(rank)
            except Exception as e:
                self.s.event("error", detail=f"cut #{rank} failed: {e}")
            finally:
                self.busy = None
                self.s.save_state()
                self.q.task_done()

    def drain(self, timeout: Optional[float] = None):
        """Finish everything queued, then stop."""
        self.q.put(None)
        self.join(timeout)


class RenderWorker(threading.Thread):
    """Renders cut clips one at a time, best story first when several wait (a backlog must
    not starve the strongest moment), each under the shared render lock."""

    def __init__(self, session: "LiveSession"):
        super().__init__(daemon=True)
        self.s = session
        self.waiting: List[int] = []
        self.cv = threading.Condition()
        self.closed = False
        self.busy: Optional[int] = None

    def submit(self, rank: int):
        with self.cv:
            self.waiting.append(rank)
            self.cv.notify()

    def _next(self) -> Optional[int]:
        with self.cv:
            while not self.waiting and not self.closed:
                self.cv.wait(5.0)
            if not self.waiting:
                return None
            def sc(r):
                c = next((x for x in self.s.emitted if x["rank"] == r), {})
                return -(c.get("score") or 0.0), r
            self.waiting.sort(key=sc)
            return self.waiting.pop(0)

    def run(self):
        while True:
            rank = self._next()
            if rank is None:
                return
            self.busy = rank
            try:
                with render_lock(self.s.o.render_lock, self.s.event, rank):
                    self.s.render_clip(rank)
            except Exception as e:
                self.s.event("error", detail=f"render #{rank} failed: {e}")
            finally:
                self.busy = None
                self.s.save_state()

    def drain(self, timeout: Optional[float] = None):
        with self.cv:
            self.closed = True
            self.cv.notify()
        self.join(timeout)


def other_encoders(own_pid: Optional[int] = None) -> List[str]:
    """x264 ffmpeg processes on this machine that are not ours (another render job)."""
    try:
        out = subprocess.run(["pgrep", "-a", "-x", "ffmpeg"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    mine = set()
    try:
        out_c = subprocess.run(["pgrep", "-P", str(own_pid or os.getpid())], capture_output=True, text=True,
                               timeout=10).stdout
        mine = {int(x) for x in out_c.split()}
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    busy = []
    for line in out.splitlines():
        pid = int(line.split()[0]) if line.split() and line.split()[0].isdigit() else -1
        if "libx264" in line and pid not in mine:
            busy.append(line)
    return busy


class render_lock:
    """Be a good neighbour on a shared machine before every render:
      * wait while any other x264 ffmpeg is encoding (another job's render);
      * then take an exclusive flock on `path` and write our PID into it (cleared after).
    No path = no waiting at all (a laptop running only storycut)."""

    def __init__(self, path: Optional[str], log=None, rank=None, poll: float = 15.0):
        self.path, self.log, self.rank, self.f, self.poll = path, log, rank, None, poll

    def __enter__(self):
        if not self.path:
            return self
        import fcntl
        said = False
        while other_encoders():
            if self.log and not said:
                self.log("waiting", rank=self.rank, detail="another render is running on this machine, waiting")
                said = True
            time.sleep(self.poll)
        self.f = open(self.path, "a+")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if self.log:
                self.log("waiting", rank=self.rank, detail=f"render lock {self.path} is busy, waiting")
            fcntl.flock(self.f, fcntl.LOCK_EX)
        self.f.seek(0)
        self.f.truncate()
        self.f.write(f"{os.getpid()} storycut render #{self.rank}\n")
        self.f.flush()
        return self

    def __exit__(self, *a):
        if self.f:
            import fcntl
            try:
                self.f.seek(0)
                self.f.truncate()
            except OSError:
                pass
            fcntl.flock(self.f, fcntl.LOCK_UN)
            self.f.close()
        return False


class VisionWorker(threading.Thread):
    """Reads the screen of the recorded stream a few seconds behind the live edge (motion every
    second, OCR of HUD counters / banners when rapidocr is installed). Runs on its own thread
    at low priority so it never holds up the audio analysis."""

    def __init__(self, session: "LiveSession", chunk: float = 20.0):
        super().__init__(daemon=True)
        from . import vision
        self.s = session
        self.v = vision.Scanner(ocr=session.o.vision == "auto", fps=1.0, nice=19)
        self.chunk = chunk
        self.done_to = 0.0          # stream seconds scanned
        self.errors = 0

    @property
    def events(self):
        return self.v.events

    def _piece_at(self, t: float):
        with self.s.lock:
            for p in self.s.pieces:
                if p["tl"] <= t < p["tl"] + p["dur"] and not p.get("deleted"):
                    return dict(p)
        return None

    def run(self):
        while not self.s.stop_ev.is_set():
            edge = self.s.tl_end - 2.0
            if edge - self.done_to < (self.chunk if not self.s.finished_ingest else 1.0):
                if self.s.finished_ingest:
                    return
                self.s.stop_ev.wait(2.0)
                continue
            p = self._piece_at(self.done_to)
            if p is None:
                with self.s.lock:
                    nxt = [x["tl"] for x in self.s.pieces if x["tl"] > self.done_to and not x.get("deleted")]
                if not nxt:
                    self.s.stop_ev.wait(2.0)
                    continue
                self.done_to = min(nxt)
                continue
            a = self.done_to
            b = min(edge, a + self.chunk, p["tl"] + p["dur"])
            off = p["src_off"] - p["tl"]          # source time = stream time + off
            try:
                for e in self.v.scan(p["src"], a + off, b + off, shift=off):
                    self.s.event("screen", detail=f"{e[2]} '{e[3]}' at {report.fmt_hms(e[0])}")
            except Exception as e:      # a damaged chunk must not stop the screen reading
                self.errors += 1
                if self.errors <= 3:
                    self.s.event("error", detail=f"screen read {report.fmt_hms(a)}: {e}")
            self.done_to = b


class LiveSession:
    def __init__(self, source: str, opts: LiveOptions):
        self.source, self.o = source, opts
        self.dir = os.path.abspath(opts.out_dir)
        self.seg_dir = os.path.join(self.dir, "pieces")
        os.makedirs(self.seg_dir, exist_ok=True)
        self.lock = threading.RLock()
        self.pieces: List[dict] = []        # {file, src, src_off, tl, dur, part}
        self.seen_files = set()
        self.tl_end = 0.0                   # stream seconds decoded so far
        self.follow_base: Optional[float] = None   # --follow --from-edge: file second of stream time 0
        self.loud: List[float] = []
        self.onset: List[float] = []
        self.audio = np.zeros(0, dtype=np.float32)   # rolling audio buffer
        self.audio_t0 = 0.0                 # stream time of audio[0]
        self._carry = np.zeros(0, dtype=np.float32)  # < 1 s left over between pieces
        self.words: List[Word] = []
        self.done_iv: List[List[float]] = []
        self.pending: Optional[dict] = None
        self.scanned_to = 0.0               # stream time the spike scan has reached
        self.emitted: List[dict] = []
        self.dropped: List[dict] = []
        self.events: List[dict] = []
        self.part = -1
        self.status = "starting"
        self.started = time.time()
        self.recorder: Optional[Recorder] = None
        self.chat = None
        self.transcriber = Transcriber(opts.model, opts.language, opts.threads)
        self.mode = "all" if opts.transcribe == "all" else ("gated" if opts.transcribe == "gated" else "auto")
        self.stop_ev = threading.Event()
        self.worker: Optional[CutWorker] = None
        self.wall: List[List[float]] = []    # [stream time, wall clock] when that second arrived
        self.lost: List[List[float]] = []    # stretches that could not be transcribed any more
        self.backfilled = 0.0
        self.vision: Optional[VisionWorker] = None
        self.finished_ingest = False
        self.used_titles: List[str] = []
        self._load_state()
        self.used_titles = [c.get("title", "") for c in self.emitted]

    # ---- persistence -----------------------------------------------------
    @property
    def state_path(self) -> str:
        return os.path.join(self.dir, "state.json")

    def _load_state(self):
        st = _load_json(self.state_path)
        if not st:
            return
        self.pieces = st.get("pieces", [])
        self.seen_files = {p["file"] for p in self.pieces if p.get("file")}
        self.tl_end = st.get("tl_end", 0.0)
        self.follow_base = st.get("follow_base")
        self.scanned_to = self.tl_end
        self.loud, self.onset = st.get("loud", []), st.get("onset", [])
        self.done_iv = st.get("done_iv", [])
        self.part = st.get("part", -1)
        self.emitted = st.get("emitted", [])
        self.dropped = st.get("dropped", [])
        self.wall = st.get("wall", [])
        self.lost = st.get("lost", [])
        wj = _load_json(os.path.join(self.dir, "words.json")) or {}
        self.words = [Word(**w) for w in wj.get("words", [])]
        self.audio_t0 = self.tl_end
        self.event("resumed", detail=f"continuing at {report.fmt_hms(self.tl_end)} with "
                                     f"{len(self.emitted)} stories already found")

    def save_state(self):
        with self.lock:
            st = {"source": self.source, "options": self.o.public(), "pieces": self.pieces, "tl_end": self.tl_end,
                  "follow_base": self.follow_base,
                  "loud": [round(x, 2) for x in self.loud], "onset": [round(x, 5) for x in self.onset],
                  "done_iv": self.done_iv, "part": self.part, "emitted": self.emitted, "dropped": self.dropped[-50:],
                  "wall": self.wall[-2000:], "lost": self.lost, "backfilled": round(self.backfilled, 1),
                  "status": self.status, "updated": time.time()}
            _write_json(self.state_path, st)
            _write_json(os.path.join(self.dir, "words.json"), {"offset": 0.0, "words": [w.to_dict() for w in self.words]})

    def next_part(self) -> int:
        with self.lock:
            self.part += 1
            return self.part

    def event(self, kind: str, **kw):
        ev = {"t": round(time.time(), 2), "kind": kind, "stream_time": round(self.tl_end, 1), **kw}
        self.events.append(ev)
        del self.events[:-300]
        with open(os.path.join(self.dir, "live.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        if self.o.log:
            msg = kw.get("detail") or kw.get("title") or ""
            extra = f" #{kw['rank']} {kw.get('score')}/10" if kind == "story" else ""
            print(f"[storycut live {report.fmt_hms(self.tl_end)}] {kind}{extra} {msg}".rstrip(), flush=True)
        if self.o.on_event:
            try:
                self.o.on_event(ev)
            except Exception:
                pass

    # ---- ingest -----------------------------------------------------------
    def _listed_pieces(self) -> List[tuple]:
        """Pieces ffmpeg has finished (it lists them in pNNN.csv only when closed)."""
        out = []
        for name in sorted(os.listdir(self.seg_dir)):
            if not name.endswith(".csv"):
                continue
            part = int(name[1:4])
            with open(os.path.join(self.seg_dir, name), newline="", encoding="utf-8") as f:
                for row in csv.reader(f):
                    if len(row) >= 3:
                        try:
                            out.append((part, row[0], float(row[1]), float(row[2])))
                        except ValueError:
                            continue
        return out

    def ingest(self) -> int:
        """Decode new pieces. Returns how many seconds were added."""
        added = 0.0
        if self.o.follow:
            added = self._ingest_follow()
        else:
            for part, name, a, b in self._listed_pieces():
                if name in self.seen_files:
                    continue
                path = os.path.join(self.seg_dir, name)
                if not os.path.exists(path):
                    self.seen_files.add(name)
                    continue
                try:
                    audio = decode_audio(path)
                except RuntimeError as e:
                    if "does not contain any stream" not in str(e):   # empty last piece on exit: harmless
                        self.event("error", detail=f"could not decode {name}: {e}")
                    self.seen_files.add(name)
                    continue
                dur = len(audio) / SR if len(audio) else max(0.0, b - a)
                self._append(audio, {"file": name, "src": path, "src_off": 0.0, "part": part, "dur": round(dur, 3)})
                self.seen_files.add(name)
                added += dur
        if added:
            self._prune()
        return added

    def _ingest_follow(self) -> float:
        d = probe_duration(self.source)
        if d is None:
            return 0.0
        if self.follow_base is None:
            # start near the live edge (like joining a stream), not by replaying the whole file
            self.follow_base = max(0.0, d - self.o.from_edge) if self.o.from_edge >= 0 else 0.0
            if self.follow_base:
                self.event("started", detail=f"following from {report.fmt_hms(self.follow_base)} of the file "
                                             f"(stream times below are + that)")
        d -= self.follow_base
        added = 0.0
        # stay a few seconds behind the writer so we never read a half-written frame
        while d - self.tl_end >= self.o.segment + 2:
            a = self.tl_end
            audio = decode_audio(self.source, start=a + self.follow_base, duration=self.o.segment)
            if len(audio) == 0:
                break
            dur = len(audio) / SR
            self._append(audio, {"file": None, "src": os.path.abspath(self.source),
                                 "src_off": round(a + self.follow_base, 3),
                                 "part": 0, "dur": round(dur, 3)})
            added += dur
        return added

    def _append(self, audio: np.ndarray, piece: dict):
        with self.lock:
            piece["tl"] = round(self.tl_end, 3)
            self.pieces.append(piece)
            if len(self.audio) == 0:
                self.audio_t0 = self.tl_end
            self.audio = np.concatenate([self.audio, audio])
            whole = np.concatenate([self._carry, audio])
            n = len(whole) // SR
            if n:
                sec = whole[: n * SR]
                self.loud += [float(x) for x in signals.rms_per_second(sec, SR)]
                self.onset += [float(x) for x in signals.onset_per_second(sec, SR)]
            self._carry = whole[n * SR:]
            self.tl_end += len(audio) / SR
            self.wall.append([round(self.tl_end, 2), round(time.time(), 2)])

    def wall_at(self, t: float) -> Optional[float]:
        """Wall-clock time at which stream second t had been recorded (for delay numbers)."""
        for tl, wc in self.wall:
            if tl >= t:
                return wc
        return None

    def _prune(self):
        """Keep ~context + setup minutes of audio in RAM and keep_min of pieces on disk."""
        keep_s = max(self.o.context_min * 60, self.o.max_len + self.o.payoff_max + 60)
        with self.lock:
            drop = int(max(0.0, (self.tl_end - self.audio_t0) - keep_s) * SR)
            if drop > 0:
                self.audio = self.audio[drop:]
                self.audio_t0 += drop / SR
        if self.o.keep_min > 0 and not self.o.follow:
            limit = self.tl_end - self.o.keep_min * 60
            protect = [(c["start"], c["end"]) for c in self.emitted if not c.get("files", {}).get("clip")] \
                if self.o.cut else []
            for p in self.pieces:
                if p.get("file") and p["tl"] + p["dur"] < limit and not p.get("deleted") \
                        and not any(p["tl"] < e and p["tl"] + p["dur"] > s for s, e in protect):
                    try:
                        os.remove(p["src"])
                    except OSError:
                        pass
                    p["deleted"] = True

    def audio_slice(self, a: float, b: float) -> np.ndarray:
        with self.lock:
            if a >= self.audio_t0 - 0.01:
                ia = int(max(0.0, a - self.audio_t0) * SR)
                ib = int(max(0.0, b - self.audio_t0) * SR)
                return self.audio[ia:ib].copy()
            cover = [dict(p) for p in self.pieces if p["tl"] < b and p["tl"] + p["dur"] > a]
        # already pruned from RAM: decode it again from the pieces still on disk
        out = []
        for p in cover:
            if p.get("deleted") or not os.path.exists(p["src"]):
                return np.zeros(0, dtype=np.float32)
            s0 = max(0.0, a - p["tl"])
            s1 = min(p["dur"], b - p["tl"])
            try:
                out.append(decode_audio(p["src"], start=p.get("src_off", 0.0) + s0, duration=s1 - s0))
            except RuntimeError:
                return np.zeros(0, dtype=np.float32)
        return np.concatenate(out) if out else np.zeros(0, dtype=np.float32)

    # ---- transcription ----------------------------------------------------
    def ensure_transcript(self, a: float, b: float, max_chunk: float = 30.0, from_disk: bool = False):
        a = max(a, 0.0 if from_disk else self.audio_t0)
        b = min(b, self.tl_end)
        for ga, gb in missing(self.done_iv, a, b):
            t = ga
            while t < gb - 0.5:
                e = min(gb, t + max_chunk)
                if e < gb:
                    e = self._quiet_cut(t + max_chunk * 0.6, e)
                audio = self.audio_slice(t, e)
                if len(audio) < (e - t) * SR * 0.5:
                    # gone from RAM and disk: remember it so it is reported, not silently missing
                    with self.lock:
                        self.lost = add_interval(self.lost, t, e)
                        self.done_iv = add_interval(self.done_iv, t, e)
                    t = e
                    continue
                words = self.transcriber(audio, t)
                with self.lock:
                    fresh = [w for w in words if t - 0.05 <= w.start < e]
                    self.words = sorted(self.words + fresh, key=lambda w: w.start)
                    self.done_iv = add_interval(self.done_iv, t, e)
                t = e

    def gaps(self, horizon: Optional[float] = None) -> List[List[float]]:
        """Seconds not transcribed yet in the last `horizon` s (default: the context window)."""
        horizon = horizon or self.o.context_min * 60
        return missing(self.done_iv, max(0.0, self.tl_end - horizon), self.tl_end - 1.0)

    def backfill(self, budget: float = 30.0) -> float:
        """Transcribe the newest skipped chunk (<= budget s). Run when the loop has nothing new
        to do, so a slow whisper only delays the backfill, never the live edge. Returns the
        seconds filled."""
        if not self.o.backfill:
            return 0.0
        g = self.gaps()
        if not g:
            return 0.0
        a, b = g[-1]
        a = max(a, b - budget)
        self.ensure_transcript(a, b, max_chunk=budget, from_disk=True)
        self.backfilled += b - a
        return b - a

    def _quiet_cut(self, lo: float, hi: float) -> float:
        """Cut at the quietest second between lo and hi so no word is split."""
        a, b = int(lo), int(hi)
        if b - a < 1 or b > len(self.loud):
            return hi
        seg = self.loud[a:b]
        return float(a + int(np.argmin(seg)) + 0.5)

    def _decide_mode(self) -> str:
        if self.mode != "auto":
            return self.mode
        r = self.transcriber.rtf
        if r is None:
            return "all"          # measure on the first chunks
        # replays run faster than real time, so whisper has proportionally less time
        load = r * max(1.0, self.o.speed if not is_url(self.source) and not self.o.follow else 1.0)
        return "all" if load < 0.7 else "gated"

    # ---- detection --------------------------------------------------------
    def curves(self):
        n = int(self.tl_end)
        lo = max(0, n - int(self.o.context_min * 60))
        sub = lambda arr: np.asarray(arr[lo:n], dtype=float)
        words = [w for w in self.words if w.start >= lo]
        rel = [Word(w.start - lo, w.end - lo, w.text, w.prob) for w in words]
        cues_rel = signals.cue_events(rel)
        curves = {"loud": sub(self.loud), "onset": sub(self.onset),
                  "cues": signals.events_to_curve(cues_rel, n - lo),
                  "speech": signals.speech_curve(rel, n - lo)}
        if self.chat is not None and getattr(self.chat, "counts", None):
            c = np.zeros(n - lo)
            for t, k in list(self.chat.counts.items()):
                if lo <= t < n:
                    c[t - lo] += k
            for t in list(self.chat.clip_calls):
                if lo <= int(t) < n:
                    c[int(t) - lo] += 8      # chat literally asking for a clip
            if c.sum() > 0:
                curves["chat"] = c
        if self.vision is not None:
            ge = [(e[0] - lo,) + tuple(e[1:]) for e in list(self.vision.events) if lo <= e[0] < n]
            if ge:
                curves["game"] = signals.events_to_curve(ge, n - lo, spread=4)
            mo = self.vision.v.motion_curve(n - lo, lo)
            if (mo > 0).sum() > 30:
                curves["motion"] = mo
        combined, parts = signals.combine(curves)
        return lo, combined, parts

    def game_events(self, lo: float = 0.0):
        if self.vision is None:
            return None
        return [(e[0] - lo,) + tuple(e[1:]) for e in list(self.vision.events)]

    STRONG_SCREEN = ("kill", "win", "wipe", "clutch")

    def _late_screen_peak(self, lo: int, comb, last_peak: float) -> Optional[dict]:
        """The screen reader runs behind the live edge (OCR is slow on a small CPU). A kill or
        WIN it reports for a time the audio detector already passed would never become a
        story: a quiet clutch (27 Nov: NARUTO 1v3, calm caster). Open the story there, unless
        an emitted story or the minimum gap already covers that time."""
        if self.vision is None:
            return None
        evs = list(self.vision.events)
        done = getattr(self, "_screen_done", None)
        if done is None:
            done = self._screen_done = set()
        # an event the audio scan has not passed yet stays for later (the 29 Nov TMG test lost
        # its chicken dinner because events were marked seen before the scan reached them)
        cand = [(i, e) for i, e in enumerate(evs) if i not in done and e[2] in self.STRONG_SCREEN
                and e[0] < self.scanned_to]
        if not cand:
            return None
        covered = [(c["start"], c["end"]) for c in self.emitted] + [(c.get("start", 0), c.get("end", 0))
                                                                    for c in self.dropped if c.get("score", 0) >= 4]
        best = None
        for i, e in sorted(cand, key=lambda ie: (-ie[1][1], ie[1][0])):
            t = float(e[0])
            done.add(i)
            if t < lo or abs(t - last_peak) < self.o.min_gap or any(a <= t <= b for a, b in covered):
                continue
            best = e
            break
        if best is None:
            return None
        i = int(best[0] - lo)
        v = float(comb[i]) if 0 <= i < len(comb) else 0.0
        return {"peak": float(best[0]), "value": max(v, 0.01), "opened": time.time(), "opened_at": self.tl_end,
                "why": f"{best[2]} '{best[3]}'"}

    def tick(self):
        if self.tl_end < 90:          # warm-up: need a baseline of "normal" first
            return
        mode = self._decide_mode()
        now = self.tl_end
        if mode == "all":
            self.ensure_transcript(max(self.audio_t0, now - self.o.context_min * 60), now - 1.0)
        lo, comb, parts = self.curves()
        if len(comb) < 20:
            return
        newest = len(comb) - 3          # ignore the last seconds (smoothing edge)
        last_peak = max((c["peak"] for c in self.emitted), default=-1e9)
        if self.pending is None:
            late = self._late_screen_peak(lo, comb, last_peak)
            if late is not None:
                self.pending = late
                self.event("spike", detail=f"screen {late['why']} at {report.fmt_hms(late['peak'])} "
                                           f"(read {now - late['peak']:.0f}s later), building the story")
                if mode == "gated":
                    self.ensure_transcript(late["peak"] - self.o.target * 0.6 - 20,
                                           min(now, late["peak"] + 30))
                return
            look_from = max(0, int(self.scanned_to - lo) - 3)
            seg = comb[look_from:newest]
            if mode == "gated" and len(seg) and float(seg.max()) >= self.o.soft_trigger:
                # something is building: transcribe it so speech cues can confirm (or not) the moment
                i = int(np.argmax(seg)) + look_from
                if missing(self.done_iv, lo + i - 25, min(now - 1.0, lo + i + 20)):
                    self.ensure_transcript(lo + i - 25, min(now - 1.0, lo + i + 20))
                    lo, comb, parts = self.curves()
                    newest = len(comb) - 3
                    look_from = max(0, int(self.scanned_to - lo) - 3)
                    seg = comb[look_from:newest]
            self.scanned_to = float(lo + newest)
            if len(seg):
                i = int(np.argmax(seg)) + look_from
                t = lo + i
                if comb[i] >= self.o.trigger and t - last_peak >= self.o.min_gap:
                    self.pending = {"peak": float(t), "value": float(comb[i]), "opened": time.time(),
                                    "opened_at": now}
                    self.event("spike", detail=f"peak {comb[i]:.2f} at {report.fmt_hms(t)}, waiting for the payoff")
                    if mode == "gated":   # get the setup words while we wait
                        self.ensure_transcript(t - self.o.target * 0.6 - 20, min(now, t + 30))
            return
        p = self.pending
        pi = int(p["peak"] - lo)
        # a stronger peak a few seconds later is the real peak of the same story
        later = comb[max(0, pi):newest]
        if len(later):
            j = int(np.argmax(later)) + max(0, pi)
            if comb[j] > p["value"] * 1.1 and (lo + j) - p["peak"] <= 20:
                p["peak"], p["value"] = float(lo + j), float(comb[j])
                pi = j
        since = now - p["peak"]
        tail = comb[pi + 1:newest]
        quiet = 0
        for v in tail[::-1]:
            if v < self.o.close_level:
                quiet += 1
            else:
                break
        closed = since >= self.o.payoff_min and (quiet >= self.o.close_quiet or since >= self.o.payoff_max)
        if closed:
            reason = "excitement back to normal" if quiet >= self.o.close_quiet else "payoff time cap"
            self._finish(p, lo, comb, parts, reason)
            self.pending = None
            self.scanned_to = float(lo + newest)

    def _finish(self, p: dict, lo: int, comb: np.ndarray, parts: dict, why: str):
        now = self.tl_end
        setup_from = p["peak"] - self.o.max_len * 0.6 - 10
        # only the story's own seconds: transcribing up to `now` after a long catch-up stalled
        # the loop for 10+ minutes on the 29 Nov TMG test (900 s of audio in one blocking call)
        self.ensure_transcript(setup_from, min(now, p["peak"] + self.o.payoff_max + 20))
        words = [w for w in self.words if w.start >= lo]
        rel_words = [Word(w.start - lo, w.end - lo, w.text, w.prob) for w in words]
        lo2, comb2, parts2 = self.curves()
        if lo2 != lo:
            lo, comb, parts = lo2, comb2, parts2
            rel_words = [Word(w.start - lo, w.end - lo, w.text, w.prob) for w in self.words if w.start >= lo]
        cues = signals.cue_events(rel_words)
        pk_rel = p["peak"] - lo
        idx = int(min(len(comb) - 1, max(0, pk_rel)))
        src = {k: round(float(v[idx]), 2) for k, v in parts.items() if idx < len(v)}
        peak = Peak(t=pk_rel, value=round(float(comb[idx]), 3), sources=src)
        # (the plan line of a long story may be minutes back: those words are already there in
        # "all" mode, and the idle-time backfill fills them in "gated" mode; transcribing 10 min
        # here would stall the live edge again)
        sents = story.sentences_from_words(rel_words)
        prev_end_abs = max([c["end"] for c in self.emitted], default=0.0)
        if self.o.condense:
            w = story.story_window(peak, sents, target=self.o.target, max_len=self.o.max_len, min_len=self.o.min_len,
                                   media_end=float(now - lo), lookback=self.o.lookback,
                                   not_before=max(0.0, prev_end_abs - lo), curve=comb)
        else:
            w = story.expand_window(peak, sents, target=self.o.target, max_len=self.o.max_len,
                                    min_len=self.o.min_len, media_end=float(now - lo))
        w.start = max(w.start, 0.0, (self.audio_t0 - lo) if not self.o.condense else 0.0)
        # never overlap a story that was already posted: start after it (at a sentence start), or merge into it
        prev_end = max([c["end"] for c in self.emitted], default=-1e9) - lo
        if w.start < prev_end:
            if pk_rel <= prev_end + 2:
                self.event("merged", detail=f"spike at {report.fmt_hms(p['peak'])} belongs to the story already posted")
                self.save_state()
                return
            starts = [x.start for x in sents if prev_end <= x.start < pk_rel]
            w.start = starts[0] if starts else prev_end
            if w.end - w.start < self.o.min_len:
                w.end = min(float(now - lo), w.start + self.o.min_len)
        # fight-in-window: the screen says when the fight started (first kill / feed line /
        # busy picture before it); the story must hold all of it plus a little setup
        ge = self.game_events(lo)
        fight = None
        if ge is not None:
            from . import vision as _v
            mo = parts.get("motion")
            raw_mo = self.vision.v.motion_curve(int(now - lo), lo) if self.vision else None
            fight = _v.fight_span(ge, raw_mo, pk_rel, lookback=self.o.max_len * 0.8)
            if fight is not None and not w.keep:
                fa, fb = fight
                need_a = max(0.0, fa - 10.0)
                if need_a < w.start and w.end - need_a <= self.o.max_len:
                    w.start = need_a
                    self.event("fight", detail=f"window starts at the fight ({report.fmt_hms(fa + lo)}) not the shout")
                if fb + 5.0 > w.end and fb + 5.0 - w.start <= self.o.max_len:
                    w.end = min(float(now - lo), fb + 5.0)
        recap = None
        if ge is not None and self.o.recap:
            from . import vision as _v
            recap = _v.match_recap(ge, max(w.start, 0.0), w.end, self.o.max_len,
                                   lookback=min(420.0, max(0.0, w.start)))
            if recap and prev_end > -1e8:
                recap = [pc for pc in recap if pc[0] >= prev_end] or None
                if recap and len(recap) == 1:
                    recap = None
            if recap:
                w.start = recap[0][0]
                w.keep = recap
                self.event("recap", detail=f"chicken dinner: added {len(recap) - 1} earlier kill piece(s) of the match")
        w.text = story.window_text(w, rel_words)
        condensed = bool(w.keep)   # story_window reached back for the plan line and condensed it
        if recap:
            pass
        elif w.keep:   # condensed long story: drop pieces that the overlap rule moved out
            w.keep = [[max(a, w.start), b] for a, b in w.keep if b > w.start + 0.5]
            if ge is not None and fight is not None:   # never stitch an older, different fight in
                from . import vision as _v
                before = len(w.keep)
                w.keep = _v.drop_other_fights(w.keep, ge, fight)
                if len(w.keep) < before:
                    self.event("fight", detail=f"dropped {before - len(w.keep)} piece(s) from an earlier fight")
        else:
            w.keep = story.trim_dead_air(w, rel_words, protect=fight)
        raw_motion = self.vision.v.motion_curve(int(now - lo), lo) if self.vision is not None else None
        if raw_motion is not None and (raw_motion > 0).sum() < 30:
            raw_motion = None
        score_window(w, comb, parts, rel_words, cues, game_events=ge, motion=raw_motion)
        t = story_title(w, rel_words, cues, offset=lo, name=self.o.name, game=self.o.game,
                        facts=w.facts or None, used=self.used_titles)
        ph = story_phases(w, comb)
        item = report.to_json([w], {}, offset=lo)["candidates"][0]
        item.update(t)
        item["phases"] = {k: [round(a + lo, 2), round(b + lo, 2)] for k, (a, b) in ph.items()}
        item["closed_because"] = why
        item["found_at_stream_time"] = round(now, 1)
        item["latency_after_payoff"] = round(max(0.0, now - item["end"]), 1)
        item["found_at"] = time.time()
        item["condensed"] = condensed
        item["output_seconds"] = round(sum(b - a for a, b in w.keep), 1) if w.keep else round(w.duration, 1)
        pw = self.wall_at(item["peak"])
        ew = self.wall_at(item["end"])
        item["wall_peak"] = pw
        item["wall_end"] = ew
        item["delay_found"] = None if ew is None else round(item["found_at"] - ew, 1)
        item["files"] = {}
        if w.score < self.o.min_score:
            item["rank"] = None
            self.dropped.append(item)
            self.event("dropped", detail=f"{item['title']} scored {w.score}/10 (< {self.o.min_score})")
            self.save_state()
            return
        item["rank"] = len(self.emitted) + 1
        item["fight"] = None if fight is None else [round(fight[0] + lo, 1), round(fight[1] + lo, 1)]
        self.emitted.append(item)
        self.used_titles.append(item["title"])
        self.write_outputs()
        self.event("story", rank=item["rank"], score=item["score"], title=item["title"],
                   detail=f"{item['start_hms']} -> {item['end_hms']} ({item['duration']:.0f}s) {item['title']}")
        if self.o.cut or self.o.render:
            if self.worker is None:     # created lazily (unit tests never start one)
                self.worker = CutWorker(self)
                self.worker.start()
            self.worker.submit(item["rank"])
        self.save_state()

    # ---- outputs ----------------------------------------------------------
    def write_outputs(self):
        with self.lock:
            self._write_outputs()

    def _write_outputs(self):
        meta = {"input_name": self.source, "offset": 0.0, "analysed_seconds": int(self.tl_end),
                "signals": ["loudness", "onsets", "transcript cues", "speech density"] +
                           (["live chat"] if self.chat is not None and getattr(self.chat, "ok", False) else []),
                "model": self.o.model, "target": self.o.target, "max_len": self.o.max_len, "tool": "storycut live",
                "live": True, "status": self.status}
        ranked = sorted(self.emitted, key=lambda c: -c["score"])
        data = {"meta": meta, "candidates": self.emitted, "by_score": [c["rank"] for c in ranked]}
        _write_json(os.path.join(self.dir, "candidates.json"), data)
        with open(os.path.join(self.dir, "report.md"), "w", encoding="utf-8") as f:
            f.write(report.to_markdown({"meta": meta, "candidates": self.emitted}))
        n = int(self.tl_end)
        lo = 0
        if n > 2:
            from .pipeline import curve_payload
            lo2, comb, parts = self.curves()
            _write_json(os.path.join(self.dir, "curve.json"), curve_payload(comb, parts, float(lo2)))

    def cut(self, rank: int, render: bool = False) -> dict:
        """Source clip = the recorded pieces joined with stream copy (no re-encode, ready in
        seconds even for 1080p60). Pieces start on keyframes, so the clip starts at the first
        covering piece; clip_offset says where the story starts inside it. The render then
        uses the exact story (and its condensed pieces)."""
        with self.lock:
            c = next(x for x in self.emitted if x["rank"] == rank)
            a, b = c["start"], c["end"]
            cover = [dict(p) for p in self.pieces if p["tl"] < b and p["tl"] + p["dur"] > a and not p.get("deleted")]
            words = [x for x in self.words if a <= x.start <= b]
        out = os.path.join(self.dir, f"clip{rank:02d}.mp4")
        if not cover:
            raise RuntimeError("the recorded pieces for this story were already deleted")
        t0 = time.time()
        nice = ["nice", "-n", str(self.o.nice)] if self.o.nice and shutil.which("nice") else []
        srcs = {p["src"] for p in cover}
        if len(srcs) == 1 and self.o.follow:
            p0 = cover[0]
            s = p0["src_off"] + (a - p0["tl"])
            # stream copy from the keyframe at or before the story start (seconds, not minutes:
            # the 27 Nov test re-encoded here and one cut took 893 s)
            clip_off = copy_cut_file(p0["src"], out, s, s + (b - a), prefix=nice)
        else:
            lst = os.path.join(self.dir, f".concat{rank:02d}.txt")
            with open(lst, "w", encoding="utf-8") as f:
                for p in cover:
                    f.write("file '" + p["src"].replace("'", "'\\''") + "'\n")
            subprocess.run(nice + copy_cut_cmd(lst, out), check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.PIPE)
            try:
                os.remove(lst)
            except OSError:
                pass
            clip_off = max(0.0, a - cover[0]["tl"])
        clip_ready = time.time()
        # only a condensed long story is cut into pieces; a normal story renders whole (in a game,
        # seconds without speech are often the action itself, so no dead-air trim here)
        keep = (c.get("keep_pieces") if c.get("condensed") else None) or [[a, b]]
        segs = [[round(x - a + clip_off, 3), round(y - a + clip_off, 3)] for x, y in keep]
        with self.lock:
            c["files"]["clip"] = os.path.basename(out)
            c["clip_offset"] = round(clip_off, 3)
            c["clip_ready_at"] = round(clip_ready, 2)
            c["cut_seconds"] = round(clip_ready - t0, 1)
            if c.get("wall_end"):
                c["delay_clip"] = round(clip_ready - c["wall_end"], 1)
        w = Window(start=a, end=b, peak=Peak(t=c["peak"], value=0))
        with open(os.path.join(self.dir, f"clip{rank:02d}.srt"), "w", encoding="utf-8") as f:
            f.write(report.window_srt(w, words))
        c["files"]["srt"] = f"clip{rank:02d}.srt"
        self.event("cut", rank=rank, detail=f"{os.path.basename(out)} ({'re-encoded' if self.o.follow and clip_off == 0.0 and len(srcs) == 1 else 'stream copy'}, {c['cut_seconds']}s)")
        with self.lock:
            c["_render_args"] = {"segs": segs, "clip_off": clip_off}
        if render:
            self.render_clip(rank)
        self.write_outputs()
        return c

    def render_clip(self, rank: int) -> dict:
        """Render the cut clip of story #rank into the vertical Short (size-capped)."""
        from .render import render as do_render
        with self.lock:
            c = next(x for x in self.emitted if x["rank"] == rank)
            ra = c.get("_render_args") or {}
            a, b = c["start"], c["end"]
            words = [x for x in self.words if a <= x.start <= b]
        clip_off = ra.get("clip_off", c.get("clip_offset", 0.0))
        segs = ra.get("segs") or [[clip_off, clip_off + (b - a)]]
        out = os.path.join(self.dir, c["files"].get("clip") or f"clip{rank:02d}.mp4")
        clip_ready = c.get("clip_ready_at") or time.time()
        rel = [Word(x.start - a + clip_off, x.end - a + clip_off, x.text, x.prob) for x in words]
        short = os.path.join(self.dir, f"short_rank{rank}.mp4")
        t0 = time.time()
        do_render(out, segs[0][0], segs[-1][1], rel, short, facecam=self.o.facecam, gameplay=self.o.gameplay,
                  hook=self.o.hook, captions=getattr(self.o, "captions", "clean") or "clean",
                  segments=segs if len(segs) > 1 else None, nice=self.o.nice,
                  max_mb=self.o.max_mb, fill=self.o.fill)
        done = time.time()
        with self.lock:
            c["files"]["short"] = os.path.basename(short)
            c["short_ready_at"] = round(done, 2)
            c["render_seconds"] = round(done - t0, 1)
            c["render_wait"] = round(t0 - clip_ready, 1)
            if c.get("wall_end"):
                c["delay_short"] = round(done - c["wall_end"], 1)
            try:
                c["short_mb"] = round(os.path.getsize(short) / 1e6, 1)
            except OSError:
                pass
            try:
                with open(short + ".layout.json", encoding="utf-8") as f:
                    lay = json.load(f)
                c["layout"] = {"facecam": lay.get("facecam"), "fill": lay.get("fill"), "notes": lay.get("notes")}
            except (OSError, ValueError):
                pass
            c.pop("_render_args", None)
        self.event("rendered", rank=rank, detail=f"{os.path.basename(short)} "
                                                 f"({c.get('short_mb')} MB, {c['render_seconds']}s)")
        self.write_outputs()
        return c

    def snapshot(self) -> dict:
        return {"status": self.status, "source": self.source, "stream_seconds": round(self.tl_end, 1),
                "stream_hms": report.fmt_hms(self.tl_end), "mode": self._decide_mode(),
                "whisper_speed": None if self.transcriber.rtf is None else round(1 / max(self.transcriber.rtf, 1e-3), 1),
                "pending": self.pending, "stories": len(self.emitted), "dropped": len(self.dropped),
                "parts": self.part + 1, "chat": bool(self.chat is not None and getattr(self.chat, "ok", False)),
                "events": self.events[-30:]}

    # ---- main loop --------------------------------------------------------
    def run(self) -> dict:
        self.status = "recording"
        if is_url(self.source) and self.o.chat == "auto" and twitch_channel(self.source):
            self.chat = TwitchChat(twitch_channel(self.source), lambda: self.tl_end)
            self.chat.start()
        elif self.o.chat not in ("auto", "off", "", None):
            self.chat = FileChat(self.o.chat)
        if is_url(self.source) and (not self.o.name or not self.o.game):
            info = stream_info(self.source)
            self.o.name = self.o.name or info.get("channel")
            self.o.game = self.o.game or game_from_title(info.get("title", ""))
        if not self.o.follow:
            self.recorder = Recorder(self, self.source, self.o,
                                     start_offset=self.tl_end if not is_url(self.source) else 0.0)
            self.recorder.start()
        if self.o.vision not in ("off", "", None):
            try:
                self.vision = VisionWorker(self)
                self.vision.start()
                from .vision import ocr_available
                ocr_on = self.o.vision == "auto" and ocr_available()
                self.event("vision", detail="screen reading on: motion" + (" + OCR (kill counter, alive, banners)"
                                                                         if ocr_on else " (pip install rapidocr-onnxruntime for HUD/banner OCR)"))
            except Exception as e:
                self.vision = None
                self.event("error", detail=f"screen reading off: {e}")
        self.event("started", detail=f"{self.source} -> {self.dir} (whisper {self.o.model}, mode {self.mode})")
        idle = 0.0
        last_save = time.time()
        try:
            while not self.stop_ev.is_set():
                if isinstance(self.chat, FileChat):
                    self.chat.poll()
                added = self.ingest()
                if added:
                    idle = 0.0
                    self.tick()
                    if self.ingest_pending() == 0 and self.tl_end >= 90:
                        self.backfill()
                else:
                    idle += self.o.step
                    if self.tl_end >= 90 and self.backfill():
                        continue
                if time.time() - last_save > 30:
                    self.save_state()
                    self.write_outputs()
                    last_save = time.time()
                if self.o.max_minutes and self.tl_end >= self.o.max_minutes * 60:
                    self.event("limit", detail="max minutes reached")
                    break
                rec_done = self.recorder is not None and self.recorder.finished
                if rec_done and not added:
                    # pick up the last pieces ffmpeg closed on exit
                    if not self.ingest():
                        break
                if self.o.follow and idle >= max(120.0, self.o.segment * 10):
                    self.event("ended", detail="file stopped growing")
                    break
                if not added:
                    self.stop_ev.wait(self.o.step)
        except KeyboardInterrupt:
            self.event("stopped", detail="Ctrl+C")
        finally:
            self.shutdown()
        return {"stories": self.emitted, "dropped": self.dropped, "dir": self.dir}

    def ingest_pending(self) -> int:
        """How many finished pieces wait to be decoded (0 = analysis is at the live edge)."""
        if self.o.follow:
            return 0
        return sum(1 for _, name, _, _ in self._listed_pieces() if name not in self.seen_files)

    def shutdown(self):
        if self.recorder:
            self.recorder.stop()
        self.ingest()       # the last pieces ffmpeg closed on exit
        self.finished_ingest = True
        if self.vision is not None and self.vision.is_alive():
            self.vision.join(timeout=120)
        if self.chat is not None and hasattr(self.chat, "stop_ev"):
            self.chat.stop_ev.set()
        # close a story that was still waiting for its payoff
        if self.pending is not None and self.tl_end - self.pending["peak"] >= 3:
            lo, comb, parts = self.curves()
            if len(comb) > 5:
                self._finish(self.pending, lo, comb, parts, "stream ended")
            self.pending = None
        self.status = "ended" if not (self.recorder and self.recorder.error) else "error"
        if self.recorder and self.recorder.error:
            self.event("error", detail=self.recorder.error)
        if self.worker is not None:   # finish every queued cut / render before exiting
            self.status = "finishing renders"
            self.write_outputs()
            self.worker.drain()
            self.status = "ended" if not (self.recorder and self.recorder.error) else "error"
        if self.lost:
            self.event("gap", detail=f"{sum(b - a for a, b in self.lost):.0f}s could not be transcribed: "
                                     + ", ".join(f"{report.fmt_hms(a)}-{report.fmt_hms(b)}" for a, b in self.lost[:5]))
        self.write_outputs()
        self.save_state()
        self.event("finished", detail=f"{len(self.emitted)} stories, {len(self.dropped)} dropped")

    def stop(self):
        self.stop_ev.set()


def copy_cut_cmd(concat_list: str, out: str) -> List[str]:
    """Join recorded MPEG-TS pieces into one mp4 without re-encoding."""
    return ["ffmpeg", "-v", "error", "-y", "-f", "concat", "-safe", "0", "-i", concat_list,
            "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-bsf:a", "aac_adtstoasc",
            "-movflags", "+faststart", out]


def keyframe_before(src: str, t: float, window: float = 12.0) -> Optional[float]:
    """Time (seconds from the file start, like -ss) of the last video keyframe at or before t.
    Reads only a few seconds of packets around t, so it is fast on a 9 GB recording."""
    try:
        st = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=start_time", "-of", "csv=p=0", src],
                            capture_output=True, text=True, timeout=30).stdout.strip()
        t0 = float(st or 0.0)
        out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-read_intervals",
                              f"{t0 + max(0.0, t - window):.3f}%{t0 + t + 0.05:.3f}", "-show_entries",
                              "packet=pts_time,flags", "-of", "csv=p=0", src],
                             capture_output=True, text=True, timeout=60).stdout
    except (subprocess.SubprocessError, ValueError, OSError):
        return None
    best = None
    for line in out.splitlines():
        parts = line.strip().split(",")
        if len(parts) < 2 or "K" not in parts[1]:
            continue
        try:
            k = float(parts[0]) - t0
        except ValueError:
            continue
        if k <= t + 0.05 and (best is None or k > best):
            best = k
    return best


def copy_cut_file(src: str, out: str, a: float, b: float, prefix: Optional[List[str]] = None) -> float:
    """Stream-copy src[a:b] into out, starting at the keyframe before a. Returns where the
    story starts inside the clip (a - keyframe). Falls back to an accurate re-encode only if
    no keyframe can be found (returns 0.0 then)."""
    k = keyframe_before(src, a)
    if k is None:
        _cut(src, out, a, b, prefix=prefix)
        return 0.0
    k = max(0.0, k)
    cmd = list(prefix or []) + ["ffmpeg", "-v", "error", "-y", "-ss", f"{k:.3f}", "-i", src, "-t", f"{b - k:.3f}",
                                "-map", "0:v:0?", "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "make_zero",
                                "-movflags", "+faststart", out]
    r = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if r.returncode != 0 or not os.path.exists(out) or os.path.getsize(out) < 1000:
        _cut(src, out, a, b, prefix=prefix)
        return 0.0
    return round(a - k, 3)


def _cut(src: str, out: str, a: float, b: float, prefix: Optional[List[str]] = None):
    """Accurate cut of a followed file (the only case that cannot use whole pieces)."""
    a = max(0.0, a)
    cmd = list(prefix or []) + ["ffmpeg", "-v", "error", "-y", "-ss", f"{max(0.0, a - 5):.3f}", "-i", src, "-ss",
           f"{a - max(0.0, a - 5):.3f}", "-t", f"{b - a:.3f}", "-map", "0:v:0?", "-map", "0:a:0?",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
           "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _load_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _write_json(path: str, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def run_live(source: str, opts: LiveOptions) -> dict:
    s = LiveSession(source, opts)
    return s.run()
