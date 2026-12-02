# Changelog

## 0.4.0 (2026-12-02)

Editing features that paid clip tools sell, done locally with plain rules (no API key, no
model download beyond faster-whisper, no upload):

* **`--aspect 9:16|1:1|16:9`**: square feed posts (camera 560 px over gameplay, or the whole
  16:9 frame over a blurred fill) and landscape (source frame with captions, beeps, zoom).
* **`--jump-cuts`**: removes filler words (um/uh/hmm, Devanagari and Urdu-script fillers, and
  hesitant "matlab"/"yaani"/"like" only when a pause follows) and shortens pauses longer than
  `--max-silence` (default 1 s). A pause is cut only when the audio there is quiet compared with
  the speech, so a wordless fight is never taken for dead air; the peak +-3 s is protected;
  swear words are beeped, not cut. Many pieces render from one input with `select` (no A/V
  drift: edges snapped to the frame grid). `--keep-fillers` cuts pauses only.
* **`--punch-in auto|T1,T2`**: subtle zoom on the gameplay at the peak and the strongest
  reactions (default 12 %, capped at 25 %, eased in and out).
* **`--highlight` / `--keywords`**: caption words that carry the moment (counts like 3 / 1v4 /
  ace / kills, strong reaction words, names you pass) turn gold (dark red on the box preset).
* **`--progress top|bottom`**: thin parrot-green progress bar.
* **`--hook-first`**: the strongest short reaction line near the payoff (<= 2.5 s) plays first,
  then the story in order. `--hook auto` picks a hook caption the same way.
* **Editor XML**: `storycut export` now also writes `timeline.fcpxml` (FCPXML 1.9, Final Cut
  Pro / DaVinci Resolve) and `timeline.xml` (FCP7 XML, Premiere Pro import). New `--media`,
  `--width`, `--height`. Checked for structure in tests; not yet opened in each editor.
* **Title and hook variants**: posts.json gets `title_variants` (fact title, quote title, kill
  title, keyword title, all < 70 chars) and `hook_variants` (<= 5 words). Same honesty rule:
  counts and wins only from the screen reader, names only when you pass them, quotes only
  from what was said, no line that ends in a cut-off swear.
* 197 tests.

Also in this release (fix pass, 29 Nov):

* **Screen reading** (`--vision off|motion|auto`): keyframe motion curve plus local OCR
  (RapidOCR, optional `storycut[visual]`) of the HUD kill counter, alive counter and banners
  (WINNER WINNER CHICKEN DINNER, VICTORY, ELIMINATED, SQUAD WIPED, ACE). Debounced counters;
  misreads (dropped leading/trailing digit, impossible drops) rejected; lobby/menu screens give
  no events. A kill or win read from the screen opens a story even when nobody shouts.
* **Fight-in-window**: the window grows until the whole fight is inside; condensed stories never
  stitch in an older, different fight. Late screen events (OCR lagging the audio) still open stories.
* **Chicken-dinner recap**: a win story gets short pieces around the same match's earlier kills
  (stops at the previous win), so one Short tells kill → kill → win.
* **Scoring**: screen facts score like reactions (kill +0.6 each, win +3, wipe +1), a win or wipe
  after the peak counts as the payoff; new hook score.
* **Live speed**: stream-copy cuts (0.7–8 s), a separate render worker (best score first) so
  analysis never waits on rendering, shared `--render-lock` (flock, also waits for other x264
  jobs), transcription bounded to the story after a catch-up (no more 10-minute stalls),
  `--from-edge S` for `--follow`.
* **Size cap**: `--max-mb` (default 50) sets the bitrate so a Short fits; `render --from-report`
  now renders a condensed story's pieces instead of the whole window.
* **Facecam**: liveness test (a photo in a broadcast card is frozen, then jumps) stops false
  cams; boxed corner cams found from their borders when no face is seen (streamer looking down);
  with no facecam `--fill blur|crop|bars` (default blur, never black bars).
* **Titles**: fact titles only from what the HUD showed ("Takes the CHICKEN DINNER With 5 Kills",
  "WIPES the Whole Squad", "Gets a Quick DOUBLE Kill"), unique per run, no broken quotes.
* **Urdu/Hindi**: Devanagari normalisation, Urdu-script and Devanagari cues, "clip that" voice command.
* New commands: `storycut search` (word search in the transcript) and `storycut export`
  (CMX3600 EDL, YouTube chapters, posts.json with title/description/hashtags/tags).
* Broadcast wins: the "<TEAM> WWCD HIGHLIGHTS" graphic counts as a win (a bare WWCD scoreboard
  column does not); repeated readings are treated as the replay; the final fight joins a win
  graphic up to 100 s later.
* Day 2 PMGC ground truth: 4 of 6 chicken dinners found as whole or near-whole stories (+1 near
  miss), the NARUTO 1v3 clutch still missed. See README.
* [docs/COMPARISON.md](docs/COMPARISON.md): sourced comparison with other clip tools.
* 175 tests.

## 0.3.0 (2026-11-27)

* New **live mode**: `storycut live <url|file>` records Twitch / YouTube / Kick
  (yt-dlp + ffmpeg, 6 s pieces, auto-reconnect) or follows a growing file, and
  posts full-story candidates (setup → build → peak → payoff, 0–10 with reasons)
  a few seconds after each payoff closes. Cheap loudness/onset/chat signals run
  on everything; whisper runs on everything only if the CPU keeps up, otherwise
  only around spikes (`--transcribe auto|all|gated`, `--model tiny|base`).
  Twitch chat spikes and "clip it" calls are read anonymously. Optional `--cut`
  and `--render` per story. Resumes after a crash or restart from its folder.
  Readable titles from the quote + setup line, category guess, latency.
* Dashboard **Live** tab: start/stop sessions, status, pending spike, stories as
  they appear with preview, Cut clip / Render 9:16, activity log. Live sessions
  resume when the dashboard restarts.
* **Minimal redesign**: neutral light and dark themes (follows the system or
  pick one), one parrot-green accent, no glow; new logo and app icons; README visuals
  and social preview redrawn.
* **Faster render**: one pass straight to an upload-ready file (input seek, fps
  drop before scaling, single decode, `-preset superfast -crf 23 -maxrate 7M
  -bufsize 14M`), new `--preset`, `--maxrate`, `--threads` options. See README
  for the benchmark.
* **Facecam auto + face tracking**: `--facecam auto` finds the streamer camera
  (stable, alive face on a still overlay near an edge; OpenCV face detector if
  installed, numpy skin-colour finder otherwise), crops it to its true edges,
  and follows the face with median + exponential smoothing and a dead zone;
  `--gameplay auto` cuts letterbox bars. New `storycut layout` command prints
  what was found. `--no-track`, `--max-zoom`. Crops also accept `x,y,w,h`.
* **Caption presets**: `--captions clean|box|karaoke|pop|minimal` and
  `--caption-pos seam|top|middle|lower-third`; karaoke highlights the spoken word
  in parrot green. Picker with previews in dashboard Settings.
* `--loudnorm` (-14 LUFS), `--thumb` (most expressive face frame as a JPG),
  `<out>.layout.json` with the detected layout.
* Hindi/Urdu/Nepali swear list (Roman, Devanagari, Urdu script, whole-word
  match) for auto-beep; Hindi words no longer prefix-match (no more "salad"
  beeps). Exported SRT files now mask swears as `[beep]` by default.
* Credit: by **Ty Yb** ([Instagram](https://www.instagram.com/tayyabtufail)),
  in the README, dashboard footer and About, and package metadata.
* 74 tests.

## 0.2.1 (2026-11-27)

* Dashboard: fixed horizontal overflow on phones (grid columns can shrink,
  long job names and details now truncate instead of widening the page).

## 0.2.0 (2026-11-23)

* New **dashboard**: `storycut ui` starts a local neon web app (standard library
  only): new job form, live progress, excitement-curve chart with story windows,
  score badges, setup/build/peak/payoff timeline, story detail with reasons,
  transcript, clip preview and cut / SRT / 9:16 render buttons, settings.
* Installable **PWA** (manifest, service worker, app icons); mobile-first layout;
  `--host 0.0.0.0` shows the LAN link so a phone can use a PC as the engine.
* New **logo** (`storycut/ui/static/logo.svg`) and app icons
  (`storycut ui --export-icons DIR`).
* `find` now saves `curve.json` (downsampled excitement curve) and reports
  progress to a callback.
* Bundled demo job (sanitised results from the 30-minute test run).
* Tests for the dashboard helpers and an in-process server test (33 tests total).
* README: quick start, dashboard, Android/Termux notes, honest comparison.

## 0.1.0 (2026-11-23)

* First release: `find` (faster-whisper transcript, loudness, onsets, reaction
  cues incl. Hindi/Urdu, optional chat and scene changes), story-window
  expansion, 0–10 scoring with reasons, SRT export, `--cut`, optional Gemini
  re-rank, and `render` for 1440x2560 split-screen Shorts with beeped profanity.
