"""Optional render helper: vertical split-screen Short with transparent word-timed
captions and beeped profanity.

Layout (1440x2560):
    +-----------------------+
    |   facecam  1440x1040  |   <- crop of the streamer's camera
    +-----------------------+   <- captions float on this seam (no box)
    |                       |
    |  gameplay  1440x1520  |   <- crop of the game area (no letterbox bars)
    |                       |
    +-----------------------+

Without --facecam the gameplay is scaled to the full width and centred on a
dark background. Output: H.264 High, yuv420p, AAC, +faststart.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import List, Optional, Sequence

from .models import Word
from .signals import is_profane

W, H = 1440, 2560
TOP_H = 1040
BOT_H = H - TOP_H


def _ass_time(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _ass_escape(text: str) -> str:
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ")


CAPTION_PRESETS = ("clean", "box", "karaoke", "pop", "minimal")
CAPTION_POSITIONS = ("seam", "top", "middle", "lower-third")
ACCENT_BGR = "52DE4A"  # parrot green #4ade52 in ASS byte order (BBGGRR)


ASPECTS = {"9:16": (1440, 2560, 1040), "1:1": (1440, 1440, 560), "16:9": (1920, 1080, 0)}
"""canvas (width, height, camera-panel height) per output shape. 16:9 keeps the source frame whole."""


def canvas_for(aspect: str = "9:16") -> tuple:
    if aspect not in ASPECTS:
        raise ValueError(f"unknown aspect {aspect!r}; use one of {', '.join(ASPECTS)}")
    return ASPECTS[aspect]


def caption_y(pos: str, split: bool = True, canvas: Optional[tuple] = None) -> int:
    """Vertical centre of the caption line for a named position (default 1440x2560 canvas)."""
    cw, ch, top = canvas or (W, H, TOP_H)
    lower = round(ch * 1900 / 2560)
    if pos == "seam":
        return top if (split and top) else lower
    return {"top": round(ch * 420 / 2560), "middle": ch // 2, "lower-third": lower}.get(
        pos, top if (split and top) else lower)


MAX_LINE_SECS = 4.0   # a caption line never stays longer than this
HL_BGR = "00D7FF"      # gold #FFD700 (BBGGRR) for highlighted words on white/clear captions
HL_BOX_BGR = "0000CC"  # dark red for highlighted words on the white box preset


def _style(name, font, size, bold, primary, outline_col, back, border, outline, shadow):
    return (f"Style: {name},{font},{size},&H00{primary},&H00{primary},&H00{outline_col},&H{back},{bold},0,0,0,"
            f"100,100,0,0,{border},{outline},{shadow},8,60,60,0")


def build_ass(words: Sequence[Word], hook: Optional[str] = None, hook_secs: float = 3.0,
              caption_y: Optional[int] = None, font: str = "Poppins ExtraBold", size: int = 86,
              end_text: Optional[str] = None, clip_len: Optional[float] = None, beep_label: str = "[beep]",
              preset: str = "clean", position: str = "seam", split: bool = True,
              canvas: Optional[tuple] = None, highlight: bool = False, keywords: Sequence[str] = ()) -> str:
    """ASS subtitles for the Short.

    Presets (all word-timed from the transcript, swears shown as [beep]):
      clean   - white bold, black outline, no background (the ClipHunt look)
      box     - black text on a white box
      karaoke - a short line where the word being spoken lights up in parrot green
      pop     - one or two big words at a time that pop in
      minimal - small lowercase text with a soft outline

    canvas: (width, height, camera height) from canvas_for(); font sizes scale with it.
    highlight: colour counts (3, 1v4, ace), strong reaction words and `keywords` (names).
    """
    if preset not in CAPTION_PRESETS:
        raise ValueError(f"unknown caption preset {preset!r}; use one of {', '.join(CAPTION_PRESETS)}")
    cw, chh, _top = canvas or (W, H, TOP_H)
    if canvas:
        size = max(24, int(round(size * min(cw, chh) / 1440)))
    y = caption_y if caption_y is not None else globals()["caption_y"](position, split, canvas)
    W_, B_ = "FFFFFF", "000000"
    styles = {
        "clean": _style("Cap", font, size, -1, W_, B_, "00000000", 1, 7, 0),
        "box": _style("Cap", font, int(size * 0.85), -1, B_, W_, "00FFFFFF", 3, 16, 0),
        "karaoke": _style("Cap", font, size, -1, W_, B_, "00000000", 1, 7, 0),
        "pop": _style("Cap", font, int(size * 1.45), -1, W_, B_, "00000000", 1, 9, 0),
        "minimal": _style("Cap", font, int(size * 0.66), 0, W_, B_, "80000000", 1, 3, 2),
    }
    head = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {cw}
PlayResY: {chh}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
{styles[preset]}
{_style("Hook", font, int(size * 1.15), -1, W_, B_, "00000000", 1, 8, 0)}

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    at = f"{{\\an5\\pos({cw // 2},{y})}}"
    ev: List[str] = []
    start_caps = 0.0
    if hook:
        lines = _ass_escape(hook).replace("|", "\\N")
        ev.append(f"Dialogue: 1,{_ass_time(0)},{_ass_time(hook_secs)},Hook,,0,0,0,,{at}{lines}")
        start_caps = hook_secs
    shown = [Word(w.start, w.end, beep_label if is_profane(w.text) else w.text, w.prob)
             for w in words if w.end > start_caps]

    def case(t: str) -> str:
        return t.lower() if preset == "minimal" else t.upper()

    hl = set()
    if highlight:
        from .edit import highlight_set
        hl = {id(shown[i]) for i in highlight_set(shown, keywords)}
    hcol = HL_BOX_BGR if preset == "box" else HL_BGR
    base = B_ if preset == "box" else W_   # back to the style colour (\r would also undo pop's zoom)

    def wt(x: Word) -> str:
        t = _ass_escape(case(x.text))
        return f"{{\\c&H{hcol}&}}{t}{{\\c&H{base}&}}" if id(x) in hl else t

    def line(a, b, text, layer=0, min_len=0.3):
        a = max(a, start_caps)
        if b <= a:
            return
        b = min(b, a + MAX_LINE_SECS)   # whisper sometimes stretches a word over a long pause
        ev.append(f"Dialogue: {layer},{_ass_time(a)},{_ass_time(max(b, a + min_len))},Cap,,0,0,0,,{at}{text}")

    if preset == "karaoke":
        groups = _groups(shown, 4)
        for g in groups:
            for i, w in enumerate(g):
                nxt = g[i + 1].start if i + 1 < len(g) else w.end
                parts = []
                for j, x in enumerate(g):
                    t = _ass_escape(case(x.text))
                    parts.append(f"{{\\c&H{ACCENT_BGR}&\\fscx108\\fscy108}}{t}{{\\r}}" if j == i else wt(x))
                last = i + 1 == len(g)  # inside a line, each word lasts until the next one starts
                line(w.start if i else g[0].start, w.end if last else nxt, " ".join(parts),
                     min_len=0.3 if last else 0.0)
    elif preset == "pop":
        for g in _groups(shown, 2, max_chars=14):
            t = " ".join(wt(x) for x in g)
            line(g[0].start, g[-1].end, "{\\fscx55\\fscy55\\t(0,90,\\fscx108\\fscy108)\\t(90,150,\\fscx100\\fscy100)}" + t)
    else:
        for g in _groups(shown, 3, max_chars=26 if preset != "minimal" else 34):
            line(g[0].start, g[-1].end, " ".join(wt(x) for x in g))
    if end_text and clip_len:
        ev.append(f"Dialogue: 2,{_ass_time(max(0, clip_len - 2))},{_ass_time(clip_len)},Hook,,0,0,0,,{at}"
                  f"{_ass_escape(end_text).replace('|', chr(92) + 'N')}")
    return head + "\n".join(ev) + "\n"


def _groups(words: Sequence[Word], n: int, max_gap: float = 0.6, max_chars: int = 20) -> List[List[Word]]:
    """Consecutive words in groups of up to n that fit on one line (max_chars)."""
    out: List[List[Word]] = []
    for w in words:
        if (out and len(out[-1]) < n and w.start - out[-1][-1].end <= max_gap
                and len(" ".join(x.text for x in out[-1] + [w])) <= max_chars):
            out[-1].append(w)
        else:
            out.append([w])
    return out


def beep_ranges(words: Sequence[Word], pad: float = 0.05) -> List[tuple]:
    return [(max(0.0, w.start - pad), w.end + pad) for w in words if is_profane(w.text)]


LOUDNORM = "loudnorm=I=-14:TP=-1.5:LRA=11"  # Shorts/TikTok loudness target


def audio_filter(ranges: Sequence[tuple], beep_db: float = -8.0, loudnorm: bool = False,
                 src: str = "0:a") -> str:
    """Mute profane words and lay a 1 kHz tone over them; optionally normalise loudness to
    -14 LUFS. Returns a filter_complex fragment that reads [src] (default [0:a]) and writes [aout]."""
    tail = f",{LOUDNORM},aresample=48000" if loudnorm else ""
    if not ranges:
        return f"[{src}]{LOUDNORM},aresample=48000[aout]" if loudnorm else f"[{src}]anull[aout]"
    cond = "+".join(f"between(t,{a:.3f},{b:.3f})" for a, b in ranges)
    gain = 10 ** (beep_db / 20)
    return (f"[{src}]volume='if({cond},0,1)':eval=frame[am];"
            f"sine=f=1000:sample_rate=48000,volume='if({cond},{gain:.3f},0)':eval=frame[bp];"
            f"[am][bp]amix=inputs=2:duration=first:normalize=0{tail}[aout]")


DEFAULT_PRESET = "superfast"


DEFAULT_MAXRATE = "6M"   # 6 Mbit/s video + 160 kbit/s audio: a busy 60 s Short stays under ~47 MB


def size_cap_mb(seconds: float, maxrate: Optional[str] = DEFAULT_MAXRATE, audio_kbps: int = 160) -> float:
    """Upper bound of the file size (MB) for a clip of this length at the given maxrate."""
    if not maxrate:
        return float("inf")
    v = float(str(maxrate).rstrip("Mm")) * 1e6
    return (v + audio_kbps * 1000) * seconds / 8 / 1e6 * 1.02   # +2 % container overhead


def budget_maxrate(seconds: float, max_mb: Optional[float] = 50.0, maxrate: Optional[str] = DEFAULT_MAXRATE,
                   audio_kbps: int = 160) -> Optional[str]:
    """Peak video bitrate so the WHOLE file stays under max_mb whatever its length (a 2-minute
    story at 6M was 94.6 MB; manual uploads cap at ~50 MB). Never above maxrate, never below
    1.2M (below that 1440p looks broken; such a long clip should be split instead)."""
    caps = []
    if maxrate:
        caps.append(float(str(maxrate).rstrip("Mm")))
    if max_mb and seconds > 0:
        total = max_mb * 8.0 * 0.92 / seconds          # Mbit/s for the whole file, 8 % margin
        caps.append(max(1.2, total - audio_kbps / 1000.0))
    if not caps:
        return None
    return f"{min(caps):.2f}".rstrip("0").rstrip(".") + "M"


def encode_args(preset: str = DEFAULT_PRESET, crf: int = 23, maxrate: Optional[str] = "7M",
                threads: int = 0) -> list:
    """One-pass encode straight to an upload-ready file (no ultrafast master + second re-encode).
    CRF keeps quality constant; maxrate/bufsize cap busy scenes so a 60 s Short stays under 50 MB
    (7M gave 52 MB on a busy 1080p60 GTA stream; 6M keeps the cap at ~47 MB)."""
    a = ["-c:v", "libx264", "-profile:v", "high", "-pix_fmt", "yuv420p", "-preset", preset, "-crf", str(crf)]
    if maxrate:
        rate = float(maxrate.rstrip("Mm"))
        a += ["-maxrate", maxrate, "-bufsize", f"{rate * 1.5:g}M"]
    if threads:
        a += ["-threads", str(threads)]
    return a + ["-g", "60", "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-movflags", "+faststart"]


def parse_box(spec: Optional[str]):
    """'W:H:X:Y' (ffmpeg crop order) or 'x,y,w,h' -> (x, y, w, h). 'auto'/'none'/'' pass through."""
    if spec is None:
        return None
    spec = str(spec).strip().lower()
    if spec in ("", "none", "off", "no"):
        return None
    if spec == "auto":
        return "auto"
    if "," in spec:
        x, y, w, h = (int(float(v)) for v in spec.split(","))
    else:
        w, h, x, y = (int(float(v)) for v in spec.split(":"))
    return x, y, w, h


def _crop(spec) -> str:
    x, y, w, h = parse_box(spec) if isinstance(spec, str) else spec
    return f"crop={w}:{h}:{x}:{y}"


def resolve_layout(src: str, start: float, end: float, facecam=None, gameplay=None, track: bool = True,
                   max_zoom: float = 1.5, cam_aspect: Optional[float] = None) -> dict:
    """Turn facecam/gameplay options into concrete crops. 'auto' runs the frame analysis
    (storycut.frame: needs numpy; OpenCV optional). Returns
    {'facecam': box|None, 'gameplay': box|None, 'track': dict|None, 'notes': [...]}"""
    cam, game = parse_box(facecam), parse_box(gameplay)
    info = {"facecam": None, "gameplay": None, "track": None, "notes": [], "cam_bounds": None}
    bounds = None
    need = cam == "auto" or game == "auto" or (track and cam not in (None,))
    fr = None
    if need:
        try:
            from . import frame as fr  # numpy needed
            if fr.np is None:
                raise ImportError("numpy")
        except ImportError:
            fr = None
            info["notes"].append("numpy missing: auto layout and face tracking are off")
    if cam == "auto" or game == "auto":
        if fr is None:
            cam = None if cam == "auto" else cam
            game = None if game == "auto" else game
        else:
            # the layout does not change within a stream, so look at a wider window: a long
            # cutscene inside a short clip would otherwise hide the camera's movement
            a0 = max(0.0, start - 20.0)
            lay = fr.detect_layout(src, a0, max(end - a0 + 20.0, 60.0), samples=24)
            info["notes"].append(f"auto layout via {lay['method']}")
            if cam == "auto":
                cam = lay["facecam"]
                bounds = lay.get("cam_bounds")
                info["cam_bounds"] = bounds
                if lay.get("banner_y") is not None:
                    info["notes"].append(f"overlay banner under the camera at y={lay['banner_y']}: cropped out")
                if cam is not None and lay.get("framed") is False:
                    info["notes"].append("cut-out camera: tracking window may widen into the game")
                if cam is None:
                    info["notes"].append("no streamer camera found: full-width gameplay layout")
            if game == "auto" or (game is None and parse_box(facecam) == "auto"):
                game = lay["gameplay"]
    info["facecam"], info["gameplay"] = cam, game
    if cam and track and fr is not None:
        tr = fr.track_face(src, start, end - start, cam, cam_aspect or W / TOP_H, max_zoom=max_zoom, bounds=bounds)
        if tr["found"]:
            info["track"] = tr
            info["notes"].append(f"face tracked in {tr['found']}/{tr['samples']} samples, "
                                 f"{len(tr['keys'])} keyframes")
        else:
            info["notes"].append("face not found inside the camera box: static crop")
    return info


def render(src: str, start: float, end: float, words_abs: Sequence[Word], out: str, *,
           facecam: Optional[str] = None, gameplay: Optional[str] = None, hook: Optional[str] = None,
           end_text: Optional[str] = None, watermark: Optional[str] = None, crf: int = 23,
           preset: str = DEFAULT_PRESET, font: str = "Poppins ExtraBold", maxrate: Optional[str] = DEFAULT_MAXRATE,
           threads: int = 0, scale_flags: Optional[str] = None, captions: str = "clean",
           caption_pos: str = "seam", track: bool = True, loudnorm: bool = False,
           thumbnail: bool = False, max_zoom: float = 1.5,
           segments: Optional[Sequence[Sequence[float]]] = None, nice: int = 0,
           max_mb: Optional[float] = 50.0, fill: str = "blur", aspect: str = "9:16",
           jump: bool = False, fillers: bool = True, max_silence: float = 1.0,
           punch=None, punch_amount: float = 0.12, peaks: Sequence[float] = (),
           highlight: bool = False, keywords: Sequence[str] = (), progress: Optional[str] = None,
           teaser=None) -> str:
    """Render [start, end] of src into a Short. words_abs use the source timeline.

    facecam / gameplay: 'W:H:X:Y', 'x,y,w,h', 'auto' or None. With a facecam the face is
    tracked (smoothly) inside it unless track=False. Writes <out>.layout.json with what was
    detected, and <out>.jpg (most expressive face frame) when thumbnail=True.

    segments: optional list of (a, b) source-time pieces inside [start, end] to keep; the
    Short is their concatenation (a condensed story: setup + build + payoff with the
    middle dropped). Captions, beeps and face tracking follow the condensed timeline.
    nice: run ffmpeg with this niceness so a live analysis keeps priority.
    max_mb: hard size budget for the whole file (default 50 MB, the manual-upload limit).
    fill: no-facecam layout. 'blur' (default) = gameplay mildly cropped to ~48 % of the frame
    height over a blurred, darkened copy of itself (no black bars); 'crop' = gameplay cropped
    to fill the whole frame (only for centred action); 'bars' = old letterbox.

    aspect: '9:16' (1440x2560, default), '1:1' (1440x1440: camera 560 high over gameplay; no
    camera = whole 16:9 frame over a blurred fill) or '16:9' (1920x1080: the source frame as it
    is, with captions, beeps, zoom). jump: cut filler words and quiet pauses (edit.jump_cuts;
    the peak +-3 s and `peaks` are protected). punch: None, 'auto' (peaks + strongest reactions)
    or output-time seconds to zoom into the gameplay by punch_amount (max 0.25). highlight:
    colour counts / reaction words / `keywords` in the captions. progress: None, 'top' or
    'bottom' progress bar. teaser: None, 'auto' or a (a, b) source range shown FIRST (hook-first;
    the story then plays in order, the teaser line included).
    """
    from . import edit as ed
    cw, chh, top_h = canvas_for(aspect)
    land = top_h == 0
    segs = clean_segments(segments, start, end)
    notes_extra = []
    if jump:
        prot = [(p - 3.0, p + 3.0) for p in peaks]
        quiet = None
        try:
            from .media import extract_audio, read_wav
            wav = os.path.abspath(out) + ".jump.wav"
            extract_audio(src, wav, start=segs[0][0], duration=segs[-1][1] - segs[0][0])
            smp, sr = read_wav(wav)
            os.remove(wav)
            quiet = ed.quiet_checker(smp, sr, [w for w in words_abs if segs[0][0] <= w.start <= segs[-1][1]],
                                     offset=segs[0][0])
        except Exception as e:  # no audio: only filler words are cut
            notes_extra.append(f"jump cuts: audio level unavailable ({e}); pauses kept")
        before = sum(b - a for a, b in segs)
        segs = ed.snap(ed.jump_cuts(words_abs, segs, fillers=fillers, max_silence=max_silence, quiet=quiet,
                                    protect=prot), segs[0][0])
        notes_extra.append(f"jump cuts: {before:.1f}s -> {sum(b - a for a, b in segs):.1f}s in {len(segs)} pieces")
    if teaser == "auto":
        teaser = ed.pick_teaser(words_abs, start, end, peak=peaks[0] if peaks else None)
        notes_extra.append(f"hook-first teaser {teaser[0]:.1f}-{teaser[1]:.1f}s" if teaser
                           else "hook-first: no strong line found, story order kept")
    elif teaser:
        teaser = (float(teaser[0]), float(teaser[1]))
    seq = ([tuple(teaser)] if teaser else []) + list(segs)
    clip_len = sum(b - a for a, b in seq)
    rel = remap_words(words_abs, seq)
    out = os.path.abspath(out)
    work = os.path.dirname(out) or "."
    lay = resolve_layout(src, start, end, None if land else facecam, gameplay if gameplay is not None else
                         ("auto" if land and facecam == "auto" else None),
                         track=track and not land, max_zoom=max_zoom, cam_aspect=cw / top_h if top_h else None)
    cam, game, tr = (None if land else lay["facecam"]), lay["gameplay"], lay["track"]
    if tr and len(seq) > 1:
        tr = dict(tr, keys=remap_keys(tr["keys"], seq, start))
    ptimes: List[float] = []
    if punch == "auto":
        pk = [t for t in (ed.to_output_time(p, seq[1:] if teaser else seq) for p in peaks) if t is not None]
        off = (teaser[1] - teaser[0]) if teaser else 0.0
        ptimes = ed.punch_times(rel, [p + off for p in pk], clip_len)
    elif punch:
        ptimes = sorted(float(x) for x in punch)
    ass_name = os.path.basename(out) + ".ass"
    with open(os.path.join(work, ass_name), "w", encoding="utf-8") as f:
        f.write(build_ass(rel, hook=hook, end_text=end_text, clip_len=clip_len, font=font, preset=captions,
                          position=caption_pos if not land or caption_pos != "seam" else "lower-third",
                          split=bool(cam), canvas=(cw, chh, top_h), highlight=highlight, keywords=keywords))

    gp = _crop(game) + "," if game else ""
    sf = f":flags={scale_flags}" if scale_flags else ""
    # Speed: the input is seeked (-ss before -i) so only the needed seconds are decoded, and the frame
    # rate is dropped to 30 BEFORE cropping/scaling so 60 fps sources are not scaled twice as often.
    groups: List[List[tuple]] = ([[seq[0]]] if teaser else [])
    main = list(segs)
    if len(main) > 6:
        groups.append(main)              # many jump-cut pieces: one input + select (auto-editor style)
    else:
        groups += [[p] for p in main]    # few pieces: one seeked input each
    inputs: List[str] = []
    pre = ""
    for i, g in enumerate(groups):
        a0, b0 = g[0][0], g[-1][1]
        inputs += ["-ss", f"{max(0.0, a0):.3f}", "-t", f"{b0 - a0:.3f}", "-i", os.path.abspath(src)]
        if len(g) == 1:
            pre += f"[{i}:v]fps=30,setpts=PTS-STARTPTS[cv{i}];[{i}:a]asetpts=PTS-STARTPTS[ca{i}];"
        else:
            h = 1 / 60
            cond = "+".join(f"gte(t,{a - a0 - h:.4f})*lt(t,{b - a0 - h:.4f})" for a, b in g)
            acond = "+".join(f"gte(t,{a - a0:.4f})*lt(t,{b - a0:.4f})" for a, b in g)
            pre += (f"[{i}:v]fps=30,select='{cond}',setpts=N/30/TB[cv{i}];"
                    f"[{i}:a]aresample=48000,asetnsamples=n=160,aselect='{acond}',asetpts=N/SR/TB[ca{i}];")
    if len(groups) > 1:
        n = len(groups)
        pre += "".join(f"[cv{i}][ca{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=1[catv][cata];"
        head, alabel = "[catv]", "cata"
    else:
        head, alabel = "[cv0]", "ca0"
    if land:
        zp = "," + ed.punch_filter(ptimes, cw, chh, punch_amount) if ptimes else ""
        v = (pre + f"{head}{gp}scale={cw}:{chh}:force_original_aspect_ratio=decrease{sf},"
             f"pad={cw}:{chh}:(ow-iw)/2:(oh-ih)/2:color=0x101418,setsar=1{zp},ass={ass_name}[v1]")
    elif cam:
        bot_h = chh - top_h
        zp = "," + ed.punch_filter(ptimes, cw, bot_h, punch_amount) if ptimes else ""
        if tr:
            from .frame import tracked_crop
            top = f"[fa]{tracked_crop(tr)},scale={cw}:{top_h}{sf}[top];"
        else:
            top = (f"[fa]{_crop(cam)},scale={cw}:{top_h}:force_original_aspect_ratio=increase{sf},"
                   f"crop={cw}:{top_h}[top];")
        v = (pre + f"{head}split=2[fa][fb];" + top +
             f"[fb]{gp}scale={cw}:{bot_h}:force_original_aspect_ratio=increase{sf},crop={cw}:{bot_h}{zp}[bot];"
             f"[top][bot]vstack=inputs=2,setsar=1,ass={ass_name}[v1]")
    else:
        v = pre + no_cam_graph(head, gp, sf, fill, canvas=(cw, chh), punch=ptimes, punch_amount=punch_amount) + \
            f",ass={ass_name}[v1]"
    nin = len(groups)
    if progress:
        v += ";" + ed.progress_graph("v1", "v1p", cw, chh, clip_len, where=progress)
        vl = "v1p"
    else:
        vl = "v1"
    if watermark:
        inputs += ["-i", os.path.abspath(watermark)]
        v += (f";[{nin}:v]scale={round(200 * cw / 1440)}:-1,format=rgba,colorchannelmixer=aa=0.85[wm];"
              f"[{vl}][wm]overlay=W-w-40:H-h-60[vout]")
    else:
        v += f";[{vl}]null[vout]"
    graph = v + ";" + audio_filter(beep_ranges(rel), loudnorm=loudnorm, src=alabel)
    cmd = (["nice", "-n", str(int(nice))] if nice and shutil.which("nice") else []) + [
        "ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", graph, "-map", "[vout]", "-map", "[aout]",
        "-t", f"{clip_len:.3f}", *encode_args(preset=preset, crf=crf, maxrate=budget_maxrate(clip_len, max_mb, maxrate),
                                              threads=threads),
        out]
    subprocess.run(cmd, check=True, cwd=work)
    meta = {"aspect": aspect, "size": [cw, chh], "facecam": cam, "gameplay": game, "captions": captions,
            "fill": None if cam else fill,
            "maxrate": budget_maxrate(clip_len, max_mb, maxrate), "caption_pos": caption_pos,
            "segments": [[round(a, 2), round(b, 2)] for a, b in seq], "duration": round(clip_len, 2),
            "teaser": list(teaser) if teaser else None, "punch_in": ptimes, "highlight": highlight,
            "progress": progress, "jump_cuts": jump,
            "loudnorm": loudnorm, "notes": lay["notes"] + notes_extra,
            "track": {k: tr[k] for k in ("w", "h", "keys", "found", "samples")} if tr else None}
    if thumbnail:
        try:
            from .frame import pick_thumbnail
            meta["thumbnail"] = pick_thumbnail(out, 0.0, clip_len, out[:-4] + ".jpg",
                                               region=(0, 0, cw, top_h) if cam else None)
        except Exception as e:  # numpy missing or decode error: the Short itself is fine
            meta["notes"].append(f"thumbnail skipped: {e}")
    with open(out + ".layout.json", "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=1)
    return out


FG_H = 1240   # no-facecam layout: gameplay height (~48 % of 2560) after a mild side crop (keeps ~65 % width)


def no_cam_graph(head: str, gp: str, sf: str, fill: str = "blur", canvas: Optional[tuple] = None,
                 punch: Sequence[float] = (), punch_amount: float = 0.12) -> str:
    """Filter graph (ending in an unlabeled video stream) for a clip without a streamer camera.
    blur: 16:9 gameplay is cropped at the sides only as much as needed to reach FG_H tall at
    full width (1440x1240 from 16:9: keeps the middle ~65 % of the width), over a blurred,
    darkened, zoomed copy that fills the rest of the frame. The blur runs on a tiny copy, so it
    costs almost nothing. On a square canvas the whole 16:9 frame is kept (1440x810).
    punch: output times for a subtle zoom into the gameplay (edit.punch_filter)."""
    from .edit import punch_filter
    cw, chh = (canvas or (W, H))[:2]
    square = chh <= cw * 1.2
    fg_h = round(cw * 9 / 16) if square else FG_H
    y_off = 0 if square else -120

    def zp(w, h):
        return "," + punch_filter(punch, w, h, punch_amount) if punch else ""

    if fill == "bars":
        return (f"{head}{gp}scale={cw}:-2{sf},setsar=1[g];color=c=0x101418:s={cw}x{chh}:r=30[bg];"
                f"[bg][g]overlay=(W-w)/2:(H-h)/2:shortest=1")
    if fill == "crop":
        return (f"{head}{gp}scale={cw}:{chh}:force_original_aspect_ratio=increase{sf},crop={cw}:{chh},setsar=1"
                + zp(cw, chh))
    bw, bh = (144, 256) if not square else (144, 144)
    return (f"{head}{gp}split=2[ga][gb];"
            f"[ga]scale=-2:{fg_h}{sf},crop='min(iw,{cw})':{fg_h},scale={cw}:{fg_h},setsar=1{zp(cw, fg_h)}[fg];"
            f"[gb]scale={bw}:{bh}:force_original_aspect_ratio=increase,crop={bw}:{bh},boxblur=6:2,"
            f"eq=brightness=-0.18:saturation=0.8,scale={cw}:{chh},setsar=1[bgf];"
            f"[bgf][fg]overlay=0:(H-h)/2{y_off:+d}:shortest=1")


def clean_segments(segments, start: float, end: float) -> List[tuple]:
    """Sorted, clipped to [start, end], merged when touching; [(start, end)] if none given."""
    if not segments:
        return [(float(start), float(end))]
    out: List[list] = []
    for a, b in sorted((float(a), float(b)) for a, b in segments):
        a, b = max(a, start), min(b, end)
        if b - a < 0.2:
            continue
        if out and a <= out[-1][1] + 0.05:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [tuple(x) for x in out] or [(float(start), float(end))]


def remap_words(words_abs: Sequence[Word], segs: Sequence[tuple]) -> List[Word]:
    """Source-time words -> output-time words of the concatenated segments."""
    out, acc = [], 0.0
    for a, b in segs:
        for w in words_abs:
            if w.start >= a and w.end <= b:
                out.append(Word(w.start - a + acc, w.end - a + acc, w.text, w.prob))
        acc += b - a
    return sorted(out, key=lambda w: w.start)


def remap_keys(keys, segs: Sequence[tuple], start: float) -> list:
    """Face-tracking keyframes (t relative to start) -> output timeline of the segments."""
    out, acc = [], 0.0
    for a, b in segs:
        for k in keys:
            t = start + k[0]
            if a <= t <= b:
                out.append((round(acc + t - a, 2), *k[1:]))
        acc += b - a
    return out or [(0.0, *keys[0][1:])]


def load_words(path: str) -> tuple:
    with open(path, "r", encoding="utf-8") as f:
        d = json.load(f)
    off = float(d.get("offset", 0.0))
    words = [Word(w["start"] + off, w["end"] + off, w["text"], w.get("prob", 1.0)) for w in d["words"]]
    return words, off
