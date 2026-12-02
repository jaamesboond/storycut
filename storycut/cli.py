"""Command line interface.

    storycut find  INPUT  [options]     find ranked story windows
    storycut render SRC --from-report out/candidates.json --rank 1 [layout options]
    storycut live URL|FILE [options]    follow a live stream and emit full stories as they close
    storycut layout SRC [--start S --duration D]  show the detected camera / face / game area
    storycut ui [--host 0.0.0.0] [--port 8770]   web dashboard (phone-friendly PWA)
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import __version__
from .chat import parse_ts


def _ts(s: str) -> float:
    t = parse_ts(s)
    if t is None:
        raise argparse.ArgumentTypeError(f"bad time: {s} (use seconds or HH:MM:SS)")
    return t


def report_segments(cand: dict, start: float, end: float, override: bool = False):
    """The pieces a report candidate keeps (a condensed story or a chicken-dinner recap), in
    source time, or None to render the window whole. A manual --start/--end wins."""
    if override:
        return None
    keep = cand.get("keep_pieces") if cand.get("condensed") or len(cand.get("keep_pieces") or []) > 1 else None
    if not keep or len(keep) < 2:
        return None
    return [[max(start, float(a)), min(end, float(b))] for a, b in keep if float(b) > start and float(a) < end]


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="storycut", description="Find full-story clip windows in long streams.")
    p.add_argument("--version", action="version", version=f"storycut {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    f = sub.add_parser("find", help="analyse a file or VOD URL and rank story windows")
    f.add_argument("input", help="local video/audio file, or a YouTube/Twitch/Kick VOD URL")
    f.add_argument("-o", "--out", default="storycut_out", help="output folder (default storycut_out)")
    f.add_argument("--start", type=_ts, default=0.0, help="analyse from this time (s or HH:MM:SS)")
    f.add_argument("--duration", type=_ts, default=None, help="analyse this long (s or HH:MM:SS)")
    f.add_argument("--model", default="small", help="faster-whisper model: tiny/base/small/medium (default small)")
    f.add_argument("--language", default=None, help="force language code, e.g. en, hi, ur (default auto)")
    f.add_argument("--chat", default=None, help="chat replay file (yt-dlp live_chat.json, Twitch JSON, or timestamps)")
    f.add_argument("--top", type=int, default=5, help="how many windows to output")
    f.add_argument("--target", type=float, default=60.0, help="target story length in seconds (default 60)")
    f.add_argument("--max-len", type=float, default=180.0, help="hard max story length (default 180)")
    f.add_argument("--min-gap", type=float, default=90.0, help="min seconds between peaks")
    f.add_argument("--scenes", action="store_true", help="also use ffmpeg scene-change detection (slower)")
    f.add_argument("--vision", choices=["off", "motion", "auto"], default="off",
                   help="read the screen: motion = keyframe motion curve (cheap, ~1/8 of real time); "
                        "auto = motion + OCR of HUD kill/alive counters and WIN/ELIMINATED banners around "
                        "candidates (pip install storycut[visual]). Finds quiet clutches and keeps whole fights")
    f.add_argument("--no-trim", action="store_true", help="do not compute dead-air trimmed pieces")
    f.add_argument("--cut", action="store_true", help="also cut each window to clipNN.mp4")
    f.add_argument("--no-srt", action="store_true", help="do not write clipNN.srt captions")
    f.add_argument("--llm", action="store_true", help="LLM re-rank (needs STORYCUT_LLM=gemini and GEMINI_API_KEY)")
    f.add_argument("-q", "--quiet", action="store_true")

    r = sub.add_parser("render", help="render one window as a vertical split-screen Short")
    r.add_argument("src", help="source video file (same file that was analysed)")
    r.add_argument("--from-report", required=True, help="candidates.json written by `find`")
    r.add_argument("--rank", type=int, default=1)
    r.add_argument("--words", default=None, help="words.json (default: next to the report)")
    r.add_argument("--start", type=_ts, default=None, help="override window start (source time)")
    r.add_argument("--end", type=_ts, default=None, help="override window end (source time)")
    r.add_argument("--facecam", default=None,
                   help="auto (find the streamer camera), none, or a crop W:H:X:Y / x,y,w,h in source pixels")
    r.add_argument("--gameplay", default=None, help="auto (cut letterbox bars) or a crop W:H:X:Y / x,y,w,h")
    r.add_argument("--captions", default="clean", choices=("clean", "box", "karaoke", "pop", "minimal"),
                   help="caption style (default clean = white bold, black outline, no box)")
    r.add_argument("--caption-pos", default="seam", choices=("seam", "top", "middle", "lower-third"),
                   help="where captions sit (default seam = on the camera/gameplay join)")
    r.add_argument("--no-track", action="store_true", help="do not follow the face inside the camera box")
    r.add_argument("--max-zoom", type=float, default=1.5, help="how far face tracking may zoom in (default 1.5)")
    r.add_argument("--loudnorm", action="store_true", help="normalise loudness to -14 LUFS (Shorts/TikTok level)")
    r.add_argument("--thumb", action="store_true", help="also save the most expressive face frame as <out>.jpg")
    r.add_argument("--hook", default=None,
                   help="hook text for the first 3 s; use | for line breaks; auto = best local hook line")
    r.add_argument("--end-text", default=None, help="question shown in the last 2 s; use | for line breaks")
    r.add_argument("--watermark", default=None, help="PNG logo for the bottom-right corner")
    r.add_argument("--font", default="Poppins ExtraBold")
    r.add_argument("--crf", type=int, default=23)
    r.add_argument("--preset", default="superfast", help="x264 preset (default superfast: fastest that kept quality in our benchmark)")
    r.add_argument("--maxrate", default="6M", help="peak bitrate cap so a 60 s Short stays under 50 MB ('' = no cap)")
    r.add_argument("--threads", type=int, default=0, help="encoder threads (0 = auto)")
    r.add_argument("--max-mb", type=float, default=50.0, help="hard size budget for the whole file in MB (0 = none)")
    r.add_argument("--fill", choices=["blur", "crop", "bars"], default="blur",
                   help="layout without a facecam: blur (no black bars), crop (fill 9:16), bars (letterbox)")
    r.add_argument("--aspect", choices=["9:16", "1:1", "16:9"], default="9:16",
                   help="output shape: 9:16 Short (default), 1:1 square feed post, 16:9 landscape (source frame)")
    r.add_argument("--jump-cuts", action="store_true",
                   help="cut filler words (um, uh, hesitant matlab/yaani) and quiet pauses inside the clip; "
                        "a pause is cut only when the audio is quiet too, the peak is never cut")
    r.add_argument("--keep-fillers", action="store_true", help="with --jump-cuts: cut only pauses, keep filler words")
    r.add_argument("--max-silence", type=float, default=1.0, help="with --jump-cuts: pauses longer than this are shortened")
    r.add_argument("--punch-in", default=None, metavar="auto|T1,T2",
                   help="subtle zoom on the gameplay: auto = the peak + strongest reactions, or output seconds")
    r.add_argument("--punch-amount", type=float, default=0.12, help="zoom amount for --punch-in (max 0.25, default 0.12)")
    r.add_argument("--highlight", action="store_true", help="colour counts (3, 1v4, ace), reaction words and --keywords")
    r.add_argument("--keywords", default="", help="comma list of extra words to highlight, e.g. names")
    r.add_argument("--progress", choices=["top", "bottom"], default=None, help="thin progress bar on this edge")
    r.add_argument("--hook-first", action="store_true",
                   help="show the strongest short line near the payoff first (1-2.5 s), then the story")
    r.add_argument("-o", "--out", default=None)

    lv = sub.add_parser("live", help="follow a live stream (Twitch/YouTube/Kick) or a growing file in real time")
    lv.add_argument("input", help="live channel/stream URL, a file another recorder is writing (--follow), "
                                  "or a local file to replay as if live (testing)")
    lv.add_argument("-o", "--out", default="storycut_live", help="output folder; reuse it to resume after a restart")
    lv.add_argument("--model", default="base", help="faster-whisper model (default base; tiny for weak CPUs)")
    lv.add_argument("--language", default=None, help="force language code, e.g. en, hi, ur")
    lv.add_argument("--transcribe", choices=("auto", "all", "gated"), default="auto",
                    help="all = transcribe everything; gated = only around spikes; auto = decide from CPU speed")
    lv.add_argument("--threads", type=int, default=0, help="whisper CPU threads (0 = all)")
    lv.add_argument("--target", type=float, default=60.0, help="target story length in seconds")
    lv.add_argument("--max-len", type=float, default=180.0)
    lv.add_argument("--min-score", type=float, default=5.5, help="emit stories scoring at least this (default 5.5)")
    lv.add_argument("--min-gap", type=float, default=60.0, help="seconds between two emitted peaks")
    lv.add_argument("--chat", default="auto", help="auto (Twitch IRC for twitch URLs), off, or a growing chat file")
    lv.add_argument("--follow", action="store_true", help="input is a .ts/.mkv/.flv file still being written")
    lv.add_argument("--from-edge", type=float, default=-1.0, metavar="S",
                    help="with --follow: start S seconds before the file's current end (join at the live edge)")
    lv.add_argument("--speed", type=float, default=1.0, help="replay speed for local files (0 = as fast as possible)")
    lv.add_argument("--wait", type=float, default=0.0, help="minutes to keep checking an offline channel")
    lv.add_argument("--max-minutes", type=float, default=0.0, help="stop after this much stream time")
    lv.add_argument("--keep-min", type=float, default=45.0, help="minutes of recorded pieces kept on disk (0 = all)")
    lv.add_argument("--cut", action="store_true", help="cut each story to clipNN.mp4 + .srt as soon as it closes")
    lv.add_argument("--render", action="store_true", help="also render a 9:16 split-screen Short for each story")
    lv.add_argument("--facecam", default=None, help="auto, none or a crop W:H:X:Y for --render")
    lv.add_argument("--gameplay", default=None, help="auto or a crop W:H:X:Y for --render")
    lv.add_argument("--captions", default="clean", choices=("clean", "box", "karaoke", "pop", "minimal"),
                    help="caption style for --render")
    lv.add_argument("--hook", default=None, help="hook text for --render")
    lv.add_argument("--name", default=None, help="streamer name for titles (auto from the stream for URLs)")
    lv.add_argument("--game", default=None, help="game name for titles (auto from the stream title when it can)")
    lv.add_argument("--no-condense", action="store_true",
                    help="do not reach back for a long story's plan line (old 60 s style windows)")
    lv.add_argument("--lookback", type=float, default=600.0, help="how far back a long story's setup may start (s)")
    lv.add_argument("--stall", type=float, default=0.0, help="no new recorded piece for this many s = stalled "
                                                              "(0 = max(60, 8 x piece length))")
    lv.add_argument("--live-check", type=float, default=120.0, help="ask yt-dlp if the stream is still live every N s")
    lv.add_argument("--nice", type=int, default=10, help="niceness of the cut/render worker (0 = same as analysis)")
    lv.add_argument("--vision", choices=["auto", "motion", "off"], default="auto",
                    help="read the screen: auto = motion + OCR of kill counter/alive/banners when "
                         "rapidocr-onnxruntime is installed, motion = picture activity only, off")
    lv.add_argument("--max-mb", type=float, default=50.0, help="hard size budget per Short in MB (0 = none)")
    lv.add_argument("--fill", choices=["blur", "crop", "bars"], default="blur",
                    help="layout when there is no facecam: blur (gameplay over a blurred copy, no black "
                         "bars), crop (fill the 9:16 frame), bars (old letterbox)")
    lv.add_argument("--render-lock", default=None,
                    help="flock this file around every render (share it with other render jobs)")
    lv.add_argument("--no-backfill", action="store_true", help="do not transcribe skipped chunks later")
    lv.add_argument("-q", "--quiet", action="store_true")

    ly = sub.add_parser("layout", help="find the streamer camera, the face and the game area in a video")
    ly.add_argument("src")
    ly.add_argument("--start", type=_ts, default=0.0)
    ly.add_argument("--duration", type=_ts, default=60.0)

    u = sub.add_parser("ui", help="open the web dashboard (works on phones too)")
    u.add_argument("--jobs", default="storycut_jobs", help="folder for jobs and results (default storycut_jobs)")
    u.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 to open it from your phone on the same Wi-Fi")
    u.add_argument("--port", type=int, default=8770)
    u.add_argument("--no-demo", action="store_true", help="do not add the bundled demo job")
    u.add_argument("--export-icons", metavar="DIR", default=None, help="write the logo + PNG app icons to DIR and exit")

    se = sub.add_parser("search", help="find every time a phrase was said (CTRL+F for a stream)")
    se.add_argument("words", help="words.json from find/live, or its output folder")
    se.add_argument("query", help="phrase; end with * for a prefix (clutch* finds clutched)")
    se.add_argument("--context", type=float, default=4.0, help="seconds of words shown around each hit")

    ex = sub.add_parser("export", help="editor timeline (EDL), YouTube chapters and post copy from a result folder")
    ex.add_argument("folder", help="output folder of find or live (holds candidates.json)")
    ex.add_argument("--name", default=None, help="streamer name for titles/tags (only what you know is true)")
    ex.add_argument("--game", default=None, help="game for tags, e.g. 'PUBG Mobile'")
    ex.add_argument("--credit", default=None, help="credit line, e.g. @creator (default = --name)")
    ex.add_argument("--fps", type=int, default=30, help="EDL / XML frame rate (default 30)")
    ex.add_argument("--media", default=None,
                    help="path of the source video for the XML timelines (default: the analysed input name)")
    ex.add_argument("--width", type=int, default=1920, help="source width for the XML timelines")
    ex.add_argument("--height", type=int, default=1080, help="source height for the XML timelines")

    a = p.parse_args(argv)

    if a.cmd == "search":
        import json as _json
        from .models import Word
        from .post import search_words
        path = a.words if a.words.endswith(".json") else os.path.join(a.words, "words.json")
        try:
            d = _json.load(open(path, encoding="utf-8"))
        except (OSError, ValueError) as e:
            print(f"storycut: cannot read {path}: {e}", file=sys.stderr)
            return 2
        ws = [Word(float(x["start"]), float(x["end"]), str(x["text"]), float(x.get("prob", 1.0)))
              for x in (d.get("words", []) if isinstance(d, dict) else d)]
        hits = search_words(ws, a.query, context=a.context, offset=float(d.get("offset", 0.0)) if isinstance(d, dict) else 0.0)
        for h in hits:
            print(f"{h['hms']}  {h['text']}")
        print(f"{len(hits)} hit(s) for {a.query!r}", file=sys.stderr)
        return 0 if hits else 1

    if a.cmd == "export":
        import json as _json
        from .post import post_copy, to_chapters, to_edl, to_fcpxml, to_xmeml
        path = os.path.join(a.folder, "candidates.json")
        try:
            d = _json.load(open(path, encoding="utf-8"))
        except (OSError, ValueError) as e:
            print(f"storycut: cannot read {path}: {e}", file=sys.stderr)
            return 2
        cands = d.get("candidates", [])
        if not cands:
            print("storycut: no candidates to export", file=sys.stderr)
            return 1
        src = d.get("meta", {}).get("input_name", "source")
        media = os.path.abspath(a.media) if a.media else src
        m = d.get("meta", {})
        full = (float(m.get("offset", 0.0)) + float(m["analysed_seconds"])) if m.get("analysed_seconds") else None
        files = {"timeline.edl": to_edl(cands, src, fps=a.fps),
                 "timeline.fcpxml": to_fcpxml(cands, media, fps=a.fps, width=a.width, height=a.height, duration=full),
                 "timeline.xml": to_xmeml(cands, media, fps=a.fps, width=a.width, height=a.height, duration=full),
                 "chapters.txt": to_chapters(cands, d.get("meta", {}).get("analysed_seconds"))}
        posts = [post_copy(c, name=a.name, game=a.game, credit=a.credit) for c in cands]
        for name, text in files.items():
            with open(os.path.join(a.folder, name), "w", encoding="utf-8") as f:
                f.write(text + "\n")
        with open(os.path.join(a.folder, "posts.json"), "w", encoding="utf-8") as f:
            _json.dump(posts, f, ensure_ascii=False, indent=2)
        print(f"wrote timeline.edl + timeline.fcpxml (Final Cut / Resolve) + timeline.xml (Premiere) "
              f"({len(cands)} clips), chapters.txt, posts.json -> {a.folder}")
        if not files["chapters.txt"]:
            print("  (no chapters: YouTube needs 3+ moments at least 10 s apart)")
        return 0

    if a.cmd == "ui":
        from .ui.server import export_icons, serve
        if a.export_icons:
            for n in export_icons(a.export_icons):
                print(os.path.join(a.export_icons, n))
            return 0
        serve(jobs=a.jobs, host=a.host, port=a.port, demo=not a.no_demo)
        return 0

    if a.cmd == "layout":
        from .frame import cv2_module, detect_layout
        res = detect_layout(a.src, a.start, a.duration)
        fmt = lambda b: "-" if not b else f"{b[2]}:{b[3]}:{b[0]}:{b[1]}"  # noqa: E731  (W:H:X:Y like --facecam)
        print(f"face finder : {'OpenCV' if cv2_module() else 'skin-colour fallback (pip install opencv-python-headless for better results)'}")
        print(f"facecam     : {fmt(res['facecam'])}")
        print(f"face        : {fmt(res['face'])}")
        print(f"gameplay    : {fmt(res['gameplay'])}")
        if res.get("facecam"):
            print(f"camera type : {'boxed webcam' if res.get('framed') else 'cut-out (tracking may widen into the game)'}")
            if res.get("banner_y") is not None:
                print(f"overlay     : banner under the camera from y={res['banner_y']} (cropped out)")
        return 0

    if a.cmd == "live":
        from .live import LiveOptions, run_live
        lo = LiveOptions(out_dir=a.out, model=a.model, language=a.language, transcribe=a.transcribe,
                         threads=a.threads, target=a.target, max_len=a.max_len, min_score=a.min_score,
                         min_gap=a.min_gap, chat=a.chat, follow=a.follow, speed=a.speed, wait_live=a.wait,
                         max_minutes=a.max_minutes, keep_min=a.keep_min, cut=a.cut or a.render, render=a.render,
                         facecam=a.facecam, gameplay=a.gameplay, hook=a.hook, captions=a.captions,
                         name=a.name, game=a.game, condense=not a.no_condense, lookback=a.lookback,
                         stall=a.stall, live_check=a.live_check, nice=a.nice, backfill=not a.no_backfill,
                         log=not a.quiet, vision=a.vision, max_mb=a.max_mb or 0.0, fill=a.fill,
                         render_lock=a.render_lock, from_edge=a.from_edge)
        res = run_live(a.input, lo)
        for c in res["stories"]:
            print(f"#{c['rank']}  {c['score']:>4}/10  {c['start_hms']} -> {c['end_hms']}  ({c['duration']:.0f}s)  "
                  f"{c['title']}")
        return 0

    if a.cmd == "find":
        from .pipeline import FindOptions, find
        opts = FindOptions(out_dir=a.out, start=a.start, duration=a.duration, model=a.model,
                           language=a.language, chat=a.chat, top=a.top, target=a.target, max_len=a.max_len,
                           min_gap=a.min_gap, scenes=a.scenes, trim=not a.no_trim, cut=a.cut,
                           srt=not a.no_srt, llm=a.llm, log=not a.quiet, vision=a.vision)
        data = find(a.input, opts)
        for c in data["candidates"]:
            print(f"#{c['rank']}  {c['score']:>4}/10  {c['start_hms']} -> {c['end_hms']}  ({c['duration']:.0f}s)  "
                  f"peak {c['peak_hms']}")
        return 0

    if a.cmd == "render":
        from .render import load_words, render
        with open(a.from_report, "r", encoding="utf-8") as fh:
            rep = json.load(fh)
        cand = next((c for c in rep["candidates"] if c["rank"] == a.rank), None)
        if cand is None:
            print(f"rank {a.rank} not in report", file=sys.stderr)
            return 2
        words_path = a.words or os.path.join(os.path.dirname(os.path.abspath(a.from_report)), "words.json")
        words, _ = load_words(words_path)
        s = a.start if a.start is not None else cand["start"]
        e = a.end if a.end is not None else cand["end"]
        out = a.out or os.path.join(os.path.dirname(os.path.abspath(a.from_report)), f"short_rank{a.rank}.mp4")
        segs = report_segments(cand, s, e, override=a.start is not None or a.end is not None)
        hook = a.hook
        if hook == "auto":
            from .post import hook_variants
            hv = hook_variants(cand, words=[w for w in words if s <= w.start <= e])
            hook = hv[0] if hv else None
        punch = a.punch_in
        if punch and punch != "auto":
            punch = [float(x) for x in punch.split(",") if x.strip()]
        peak = cand.get("peak")
        render(a.src, s, e, words, out, segments=segs, facecam=a.facecam, gameplay=a.gameplay, hook=hook,
               end_text=a.end_text, watermark=a.watermark, crf=a.crf, font=a.font,
               preset=a.preset, maxrate=a.maxrate or None, threads=a.threads, captions=a.captions,
               caption_pos=a.caption_pos, track=not a.no_track, loudnorm=a.loudnorm, thumbnail=a.thumb,
               max_zoom=a.max_zoom, max_mb=a.max_mb or None, fill=a.fill, aspect=a.aspect,
               jump=a.jump_cuts, fillers=not a.keep_fillers, max_silence=a.max_silence, punch=punch,
               punch_amount=a.punch_amount, peaks=[float(peak)] if peak is not None and s <= float(peak) <= e else [],
               highlight=a.highlight, keywords=[k.strip() for k in a.keywords.split(",") if k.strip()],
               progress=a.progress, teaser="auto" if a.hook_first else None)
        print(out)
        try:
            with open(out + ".layout.json", encoding="utf-8") as fh:
                for n in json.load(fh).get("notes", []):
                    print("  " + n)
        except OSError:
            pass
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
