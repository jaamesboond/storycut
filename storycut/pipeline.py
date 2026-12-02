"""End-to-end: media -> signals -> peaks -> story windows -> scores -> outputs."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional

import numpy as np

from . import chat as chatmod
from . import media, report, rerank, signals, story
from .models import Window
from .score import score_window
from .transcribe import transcribe


@dataclass
class FindOptions:
    out_dir: str = "storycut_out"
    start: float = 0.0
    duration: Optional[float] = None
    model: str = "small"
    language: Optional[str] = None
    chat: Optional[str] = None
    top: int = 5
    candidates: int = 12
    target: float = 60.0
    max_len: float = 180.0
    min_len: float = 20.0
    min_gap: float = 90.0
    scenes: bool = False
    trim: bool = True
    cut: bool = False
    srt: bool = True
    llm: bool = False
    weights: dict = field(default_factory=dict)
    vision: str = "off"           # off | motion (keyframe motion curve) | auto (+ OCR around candidates)
    nice: int = 19                # niceness for the screen-reading decoders
    log: bool = True
    progress: Optional[Callable[[str, float], None]] = None  # (stage, 0..1) for the dashboard


def _log(opts: FindOptions, msg: str, frac: Optional[float] = None) -> None:
    if opts.log:
        print(f"[storycut] {msg}", flush=True)
    if opts.progress is not None:
        try:
            opts.progress(msg, frac if frac is not None else -1.0)
        except Exception:  # a broken progress hook must never kill a job
            pass


def downsample(curve, max_points: int = 900) -> List[float]:
    """Max-pool a per-second curve to at most max_points values (keeps peaks visible)."""
    a = np.asarray(curve, dtype=float)
    if len(a) == 0:
        return []
    if len(a) <= max_points:
        return [round(float(x), 3) for x in a]
    step = int(np.ceil(len(a) / max_points))
    pad = (-len(a)) % step
    if pad:
        a = np.concatenate([a, np.full(pad, a[-1])])
    return [round(float(x), 3) for x in a.reshape(-1, step).max(axis=1)]


def curve_payload(combined, parts: dict, offset: float = 0.0, max_points: int = 900) -> dict:
    """JSON-ready excitement curve (combined + each signal) for charts."""
    n = len(combined)
    pts = downsample(combined, max_points)
    step = n / len(pts) if pts else 1.0
    return {"offset": offset, "seconds": n, "step": round(step, 3), "combined": pts,
            "parts": {k: downsample(v, max_points) for k, v in parts.items()}}


def find(input_path: str, opts: FindOptions) -> dict:
    os.makedirs(opts.out_dir, exist_ok=True)
    chat_path = opts.chat
    if media.is_url(input_path):
        _log(opts, "downloading with yt-dlp ...", 0.02)
        got = media.download(input_path, os.path.join(opts.out_dir, "download"))
        input_path, chat_path = got["media"], chat_path or got["chat"]

    total = media.probe_duration(input_path)
    dur = opts.duration if opts.duration else max(0.0, total - opts.start)
    dur = min(dur, total - opts.start)
    tag = f"{Path(input_path).stem}_{int(opts.start)}_{int(dur)}"
    wav = os.path.join(opts.out_dir, f"{tag}.wav")
    if not os.path.exists(wav):
        _log(opts, f"extracting audio {opts.start:.0f}s + {dur:.0f}s ...", 0.05)
        media.extract_audio(input_path, wav, start=opts.start, duration=dur)
    samples, sr = media.read_wav(wav)
    n = int(len(samples) // sr)

    _log(opts, f"transcribing with faster-whisper ({opts.model}) ...", 0.12)
    words = transcribe(wav, model_size=opts.model, language=opts.language,
                       cache_path=os.path.join(opts.out_dir, f"{tag}.words.json"))
    _log(opts, f"{len(words)} words", 0.7)

    loud = signals.rms_per_second(samples, sr)
    onset = signals.onset_per_second(samples, sr)
    cues = signals.cue_events(words)
    curves = {"loud": loud, "onset": onset, "cues": signals.events_to_curve(cues, n),
              "speech": signals.speech_curve(words, n)}
    used = ["loudness", "onsets", "transcript cues", "speech density"]

    if chat_path and os.path.exists(chat_path):
        offs = chatmod.load_chat_offsets(chat_path)
        c = chatmod.chat_curve(offs, n, start=opts.start)
        if c.sum() > 0:
            curves["chat"] = c
            used.append(f"chat ({int(c.sum())} msgs)")

    cuts: List[float] = []
    if opts.scenes and media.has_video(input_path):
        _log(opts, "detecting scene changes ...", 0.75)
        cuts = media.scene_cuts(input_path, start=opts.start, duration=dur)
        curves["scene"] = signals.events_to_curve([(t, 1.0) for t in cuts], n, spread=1)
        used.append(f"scene cuts ({len(cuts)})")

    motion = None
    if opts.vision in ("motion", "auto") and media.has_video(input_path):
        from . import vision as _v
        _log(opts, "reading the screen: keyframe motion ...", 0.76)
        mo = _v.keyframe_motion(input_path, opts.start, dur, nice=opts.nice)
        if len(mo) and (mo > 0).sum() >= 30:
            motion = np.zeros(n)
            motion[: min(n, len(mo))] = mo[:n]
            curves["motion"] = motion
            used.append("screen motion (keyframes)")

    curves = {k: (np.asarray(v)[:n] if v is not None else None) for k, v in curves.items()}
    combined, parts = signals.combine(curves, opts.weights)
    n_cand = opts.candidates * (2 if motion is not None else 1)
    peaks = signals.find_peaks(combined, top_k=n_cand, min_gap=opts.min_gap, parts=parts)
    _log(opts, f"{len(peaks)} peaks", 0.85)

    sentences = story.sentences_from_words(words)
    ocr_on = False
    if opts.vision == "auto" and motion is not None:
        from . import vision as _v
        ocr_on = _v.ocr_available()
        if not ocr_on:
            _log(opts, "OCR not installed (pip install storycut[visual]): motion only")
        else:
            used.append("screen OCR (HUD counters, banners)")
    windows: List[Window] = []
    for i, p in enumerate(peaks):
        w = story.expand_window(p, sentences, target=opts.target, max_len=opts.max_len, min_len=opts.min_len,
                                media_end=float(n), scene_cuts=cuts)
        ge, fight = None, None
        if motion is not None:
            ge = []
            if ocr_on:
                _log(opts, f"reading HUD around candidate {i + 1}/{len(peaks)} ...", 0.86 + 0.1 * i / max(1, len(peaks)))
                sc = _v.Scanner(ocr=True, fps=1.0, nice=opts.nice)
                a0 = max(0.0, w.start - opts.max_len * 0.5)
                sc.scan(input_path, opts.start + a0, opts.start + min(float(n), w.end + 20.0), shift=opts.start)
                ge = sc.events
            fight = _v.fight_span(ge, motion, p.t, lookback=opts.max_len * 0.8)
            wa = _v.first_win(ge, (fight or (p.t, p.t))[0] - 1.0, (fight or (p.t, p.t))[1] + 1.0) if ge else None
            w.start, w.end = _v.extend_to_fight(w.start, w.end, fight, opts.max_len, limit=float(n), win_at=wa)
            if wa is not None and fight is not None:
                fight = (w.start, fight[1])    # the minute kept before a lone win is protected from trimming
        w.text = story.window_text(w, words)
        if opts.trim:
            w.keep = story.trim_dead_air(w, words, protect=fight)
        score_window(w, combined, parts, words, cues, game_events=ge, motion=motion)
        windows.append(w)

    windows = story.merge_overlaps(windows)
    windows.sort(key=lambda w: -w.score)
    if opts.llm:
        windows = rerank.rerank(windows)
    windows = windows[: opts.top]

    meta = {"input_name": Path(input_path).name, "offset": opts.start, "analysed_seconds": n,
            "signals": used, "model": opts.model, "target": opts.target, "max_len": opts.max_len,
            "tool": "storycut"}
    data = report.to_json(windows, meta, offset=opts.start)
    report.write_json(os.path.join(opts.out_dir, "candidates.json"), data)
    with open(os.path.join(opts.out_dir, "report.md"), "w", encoding="utf-8") as f:
        f.write(report.to_markdown(data))

    for rank, w in enumerate(windows, 1):
        if opts.srt:
            with open(os.path.join(opts.out_dir, f"clip{rank:02d}.srt"), "w", encoding="utf-8") as f:
                f.write(report.window_srt(w, words))
        if opts.cut:
            out = os.path.join(opts.out_dir, f"clip{rank:02d}.mp4")
            a, b = w.start + opts.start, w.end + opts.start
            if media.has_video(input_path):
                media.cut_clip(input_path, out, a, b)
            else:
                out = out[:-4] + ".m4a"
                media._run(["ffmpeg", "-y", "-v", "error", "-i", input_path, "-ss", f"{a:.3f}", "-to", f"{b:.3f}",
                            "-c:a", "aac", "-b:a", "160k", out])
    # words for the render step (relative to chunk start)
    report.write_json(os.path.join(opts.out_dir, "curve.json"), curve_payload(combined, parts, opts.start))
    report.write_json(os.path.join(opts.out_dir, "words.json"),
                      {"offset": opts.start, "words": [w.to_dict() for w in words]})
    _log(opts, f"done -> {os.path.join(opts.out_dir, 'report.md')}", 1.0)
    return data
