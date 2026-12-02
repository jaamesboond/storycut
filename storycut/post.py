"""After the clips are found: search, editor timelines, chapters and post copy.

Ideas that paid tools sell (keyword search "CTRL+F for video", XML/EDL export to an editor,
auto titles + descriptions + hashtags, VOD chapters) re-done locally, offline, no AI key:

* search_words   - find every time a phrase was said (case/punctuation-insensitive, all scripts)
* to_edl         - CMX3600 EDL of the chosen clips (Premiere, Resolve, Final Cut via import)
* to_chapters    - YouTube chapter list for the full VOD ("00:00 Intro" first, >= 10 s apart)
* to_fcpxml      - FCPXML 1.9 timeline (Final Cut Pro, DaVinci Resolve)
* to_xmeml       - FCP7 XML timeline (Adobe Premiere Pro "Import", Resolve)
* post_copy      - title, description, 3 hashtags and 10-15 search tags per clip, only from
                   what was said / what the HUD verified (no invented names or counts)
* title_variants / hook_variants - several titles and short hook lines to A/B, from the same
                   verified facts and the strongest spoken line (no AI model)
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Sequence
from urllib.parse import quote
from xml.sax.saxutils import escape as _x

from .models import Word
from .report import fmt_hms
from .signals import cue_events, is_profane, normalize


# --------------------------------------------------------------------------- search

def search_words(words: Sequence[Word], query: str, context: float = 4.0, offset: float = 0.0) -> List[dict]:
    """Every place `query` (one or more words) was said. Returns [{t, hms, text}] where text is
    the words within +-context seconds. Matching ignores case and punctuation; a trailing '*'
    matches a word prefix (``clutch*`` finds clutched / clutches)."""
    q = [x for x in normalize(query).split() if x]
    if not q:
        return []
    prefix = query.strip().endswith("*")
    toks = [normalize(w.text).replace(" ", "") for w in words]
    hits = []
    last = -1e9
    for i in range(len(toks) - len(q) + 1):
        ok = True
        for j, qq in enumerate(q):
            tk = toks[i + j]
            if j == len(q) - 1 and prefix:
                ok = tk.startswith(qq.rstrip("*"))
            else:
                ok = tk == qq
            if not ok:
                break
        if not ok:
            continue
        t = words[i].start
        if t - last < 1.0:
            continue
        last = t
        ctx = " ".join(w.text.strip() for w in words if t - context <= w.start <= t + context)
        hits.append({"t": round(t + offset, 2), "hms": fmt_hms(t + offset), "text": ctx})
    return hits


# --------------------------------------------------------------------------- EDL

def _tc(sec: float, fps: int) -> str:
    f = int(round(max(0.0, sec) * fps))
    h, f = divmod(f, 3600 * fps)
    m, f = divmod(f, 60 * fps)
    s, f = divmod(f, fps)
    return f"{h:02d}:{m:02d}:{s:02d}:{f:02d}"


def to_edl(candidates: Sequence[dict], source_name: str, fps: int = 30, title: str = "storycut") -> str:
    """CMX3600 EDL: one event per clip (or per keep-piece of a trimmed clip), laid end to end
    on the record side. Clip titles go in comments so the editor shows them."""
    reel = re.sub(r"[^A-Za-z0-9]", "", source_name)[:8].upper() or "AX"
    out = [f"TITLE: {title}", "FCM: NON-DROP FRAME", ""]
    rec = 0.0
    n = 0
    for c in candidates:
        pieces = c.get("keep_pieces") or [[c["start"], c["end"]]]
        for a, b in pieces:
            n += 1
            d = float(b) - float(a)
            out.append(f"{n:03d}  {reel:<8} AA/V  C        {_tc(a, fps)} {_tc(b, fps)} {_tc(rec, fps)} {_tc(rec + d, fps)}")
            out.append(f"* FROM CLIP NAME: {source_name}")
            label = c.get("title") or c.get("label") or f"clip {c.get('rank', n)}"
            out.append(f"* COMMENT: #{c.get('rank', '?')} {c.get('score', '')}/10 {label}")
            out.append("")
            rec += d
    return "\n".join(out)


# --------------------------------------------------------------------------- XML timelines

def _pieces(candidates: Sequence[dict]) -> List[tuple]:
    """(source_in, source_out, label) for every keep-piece, in clip order."""
    out = []
    for c in candidates:
        label = c.get("title") or c.get("label") or f"clip {c.get('rank', len(out) + 1)}"
        for a, b in (c.get("keep_pieces") or [[c["start"], c["end"]]]):
            if float(b) > float(a):
                out.append((float(a), float(b), f"#{c.get('rank', '?')} {label}"))
    return out


def _fr(sec: float, fps: int) -> int:
    return int(round(max(0.0, sec) * fps))


def to_fcpxml(candidates: Sequence[dict], media: str, fps: int = 30, width: int = 1920, height: int = 1080,
              title: str = "storycut clips", duration: Optional[float] = None) -> str:
    """FCPXML 1.9: one project whose spine holds every clip (or keep-piece) end to end, each an
    asset-clip pointing into the original file. Marker on each clip = its title."""
    ps = _pieces(candidates)
    dur = duration or (max((b for _, b, _ in ps), default=0.0) + 1.0)
    t = lambda s: f"{_fr(s, fps)}/{fps}s"  # noqa: E731
    url = "file://" + quote(media if media.startswith("/") else media)
    name = media.rsplit("/", 1)[-1]
    clips, rec = [], 0.0
    for a, b, label in ps:
        d = _fr(b, fps) - _fr(a, fps)
        clips.append(f'        <asset-clip ref="r2" name="{_x(label, {chr(34): "&quot;"})}" offset="{_fr(rec, fps)}/{fps}s" '
                     f'start="{t(a)}" duration="{d}/{fps}s" format="r1" tcFormat="NDF">\n'
                     f'          <marker start="{t(a)}" duration="1/{fps}s" value="{_x(label, {chr(34): "&quot;"})}"/>\n'
                     f'        </asset-clip>')
        rec += d / fps
    total = sum(_fr(b, fps) - _fr(a, fps) for a, b, _ in ps)
    return "\n".join([
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<!DOCTYPE fcpxml>",
        '<fcpxml version="1.9">',
        "  <resources>",
        f'    <format id="r1" name="FFVideoFormat{height}p{fps}" frameDuration="1/{fps}s" width="{width}" height="{height}"/>',
        f'    <asset id="r2" name="{_x(name)}" start="0s" duration="{t(dur)}" hasVideo="1" hasAudio="1" format="r1" '
        f'audioSources="1" audioChannels="2">',
        f'      <media-rep kind="original-media" src="{_x(url)}"/>',
        "    </asset>",
        "  </resources>",
        "  <library>",
        '    <event name="storycut">',
        f'      <project name="{_x(title)}">',
        f'        <sequence format="r1" duration="{total}/{fps}s" tcStart="0s" tcFormat="NDF">',
        "          <spine>",
        *["  " + c.replace("\n", "\n  ") for c in clips],
        "          </spine>",
        "        </sequence>",
        "      </project>",
        "    </event>",
        "  </library>",
        "</fcpxml>",
    ])


def to_xmeml(candidates: Sequence[dict], media: str, fps: int = 30, width: int = 1920, height: int = 1080,
             title: str = "storycut clips", duration: Optional[float] = None) -> str:
    """Final Cut Pro 7 XML (xmeml v4), the format Premiere Pro imports: one sequence, a video and an
    audio track with every clip end to end, all pointing into the original file."""
    ps = _pieces(candidates)
    dur = _fr(duration or (max((b for _, b, _ in ps), default=0.0) + 1.0), fps)
    rate = f"<rate><timebase>{fps}</timebase><ntsc>FALSE</ntsc></rate>"
    url = "file://localhost" + quote(media if media.startswith("/") else "/" + media)
    name = media.rsplit("/", 1)[-1]
    file_full = (f'<file id="file-1"><name>{_x(name)}</name><pathurl>{_x(url)}</pathurl>{rate}'
                 f"<duration>{dur}</duration><media><video><samplecharacteristics><width>{width}</width>"
                 f"<height>{height}</height></samplecharacteristics></video>"
                 f"<audio><channelcount>2</channelcount></audio></media></file>")
    vids, auds, rec = [], [], 0
    for i, (a, b, label) in enumerate(ps, 1):
        sin, sout = _fr(a, fps), _fr(b, fps)
        d = sout - sin
        f = file_full if i == 1 else '<file id="file-1"/>'
        common = (f"<name>{_x(label)}</name><enabled>TRUE</enabled><duration>{dur}</duration>{rate}"
                  f"<start>{rec}</start><end>{rec + d}</end><in>{sin}</in><out>{sout}</out>")
        vids.append(f'<clipitem id="clipitem-v{i}">{common}{f}</clipitem>')
        auds.append(f'<clipitem id="clipitem-a{i}">{common}<file id="file-1"/>'
                    f"<sourcetrack><mediatype>audio</mediatype><trackindex>1</trackindex></sourcetrack></clipitem>")
        rec += d
    return "\n".join([
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<!DOCTYPE xmeml>",
        '<xmeml version="4">',
        f'<sequence id="sequence-1"><name>{_x(title)}</name><duration>{rec}</duration>{rate}',
        "<media>",
        f"<video><format><samplecharacteristics><width>{width}</width><height>{height}</height>"
        f"</samplecharacteristics></format><track>",
        *vids,
        "</track></video>",
        "<audio><track>",
        *auds,
        "</track></audio>",
        "</media>",
        "</sequence>",
        "</xmeml>",
    ])


# --------------------------------------------------------------------------- chapters

def to_chapters(candidates: Sequence[dict], total: Optional[float] = None, min_gap: float = 10.0) -> str:
    """YouTube chapters for the full VOD: must start at 00:00 and be >= 10 s apart."""
    items = sorted(candidates, key=lambda c: c["start"])
    lines = ["00:00 Start"]
    last = 0.0
    for c in items:
        t = float(c["start"])
        if t - last < min_gap or (total and t > total - min_gap):
            continue
        name = c.get("title") or c.get("label") or (c.get("transcript", "")[:40] or f"Moment {c.get('rank')}")
        name = re.sub(r"\s+", " ", re.sub(r"[#\n]", "", str(name))).strip()[:60]
        hms = fmt_hms(t)
        lines.append(f"{hms[3:] if hms.startswith('00:') else hms} {name}")
        last = t
    return "\n".join(lines) if len(lines) >= 3 else ""   # YouTube needs 3+ chapters


# --------------------------------------------------------------------------- post copy

_STOP = set("""a an the and or but so to of in on at for with is are was were be been it its this that these those i
you he she we they me him her us them my your our their not no yes just like what when where who how why do did
does done have has had get got go going gonna wanna can could will would should there here then than very really
okay ok oh uh um yeah yo bro hey all one two out up down off over now right well also too into from by about
""".split())

GAME_TAGS: Dict[str, List[str]] = {
    "pubg mobile": ["pubg mobile", "bgmi", "pubg mobile clutch", "pubg mobile highlights"],
    "bgmi": ["bgmi", "pubg mobile", "bgmi clutch"],
    "gta vi": ["gta 6", "gta vi", "gta 6 gameplay"],
    "gta 6": ["gta 6", "gta vi", "gta 6 gameplay"],
    "valorant": ["valorant", "valorant clutch", "valorant highlights"],
    "fortnite": ["fortnite", "fortnite clips"],
    "warzone": ["warzone", "call of duty warzone", "cod warzone"],
    "free fire": ["free fire", "free fire clutch"],
}


def _keywords(text: str, k: int = 6) -> List[str]:
    cnt: Dict[str, int] = {}
    for t in normalize(text).split():
        if len(t) < 3 or t in _STOP or t.isdigit():
            continue
        cnt[t] = cnt.get(t, 0) + 1
    return [w for w, _ in sorted(cnt.items(), key=lambda x: (-x[1], x[0]))[:k]]


def _hashtag(s: str) -> str:
    """#PubgMobile from 'pubg mobile', but names keep their own case (IQ stays #IQ)."""
    parts = [w if any(ch.isupper() for ch in w) else w.capitalize() for w in s.split()]
    return "#" + re.sub(r"[^0-9A-Za-z\u0900-\u097f\u0600-\u06ff]", "", "".join(parts))


def post_copy(c: dict, name: Optional[str] = None, game: Optional[str] = None, credit: Optional[str] = None) -> dict:
    """Title + description + 3 hashtags + 10-15 tags for one candidate. Facts (kills, win) are
    used only when the screen reader verified them; names only when the user gave them."""
    facts = c.get("facts") or {}
    who = (name or "").strip()
    title = (c.get("title") or "").strip()
    if not title:
        k = max(facts.get("kills_total") or 0, facts.get("kills", 0))
        if facts.get("win") and k >= 2:
            title = f"{who or 'Squad'} Takes the CHICKEN DINNER With {k} Kills"
        elif facts.get("kills", 0) >= 3:
            title = f"{who or 'Player'} Drops {facts['kills']} Kills in One Fight"
        else:
            title = (c.get("label") or f"Moment at {c.get('peak_hms', '')}").strip()
    title = title[:100]
    kws = _keywords(c.get("transcript", ""))
    gtags = GAME_TAGS.get((game or "").lower(), [game.lower()] if game else [])
    tags: List[str] = []
    for t in ([who.lower()] if who else []) + gtags + ([f"{who.lower()} {gtags[0]}"] if who and gtags else []):
        if t and t not in tags:
            tags.append(t)
    if facts.get("win"):
        tags += [x for x in ("chicken dinner", "winner winner chicken dinner") if x not in tags]
    if facts.get("kills", 0) >= 2:
        tags.append("clutch")
    for k in kws:
        if len(tags) >= 15:
            break
        if k not in tags:
            tags.append(k)
    for filler in ("gaming clips", "shorts", "gaming shorts", "best moments"):
        if len(tags) >= 10:
            break
        if filler not in tags:
            tags.append(filler)
    tags = tags[:15]
    hashtags = []
    for h in ([who] if who else []) + ([gtags[0]] if gtags else []) + ["shorts"]:
        tag = _hashtag(h)
        if len(tag) > 1 and tag.lower() not in [x.lower() for x in hashtags]:
            hashtags.append(tag)
    hashtags = hashtags[:3]
    lines = [title]
    bits = []
    if facts.get("kills"):
        bits.append(f"{facts['kills']} kills on the HUD")
    if facts.get("win"):
        bits.append("ends with the win")
    if bits:
        txt = ", ".join(bits)
        lines.append(txt[:1].upper() + txt[1:] + ".")
    if c.get("setup_line"):
        lines.append(f'"{c["setup_line"][:120]}"')
    if credit or who:
        lines.append(f"Original: {credit or who}")
    lines.append(" ".join(hashtags))
    return {"rank": c.get("rank"), "title": title, "description": "\n".join(lines), "hashtags": hashtags,
            "tags": tags, "title_variants": title_variants(c, name=name, game=game, base=title),
            "hook_variants": hook_variants(c), "start_hms": c.get("start_hms"), "end_hms": c.get("end_hms")}


# --------------------------------------------------------------------------- variants

def _pseudo_words(text: str) -> List[Word]:
    return [Word(i * 0.4, i * 0.4 + 0.35, t) for i, t in enumerate(text.split())]


_TAIL = {"bro", "yaar", "bhai", "man", "dude", "guys", "re", "yr", "sir", "bhaiya"}


def best_quote(words: Sequence[Word], max_words: int = 5) -> Optional[str]:
    """The strongest reaction phrase said in the clip, in CAPS, as it was said (plus a trailing
    'bro'/'yaar'/'bhai'), e.g. 'NO WAY BRO'. None when nothing stands out or it is a swear."""
    ws = list(words)
    toks = [normalize(w.text).replace(" ", "") for w in ws]
    ev = [e for e in cue_events(ws) if e[1] >= 1.5 and e[2] not in ("laugh", "profanity")]
    if not ev:
        return None
    for t, _, label in sorted(ev, key=lambda e: (-e[1], e[0])):
        lab = normalize(label).split()
        starts = [i for i in range(len(ws) - len(lab) + 1) if toks[i:i + len(lab)] == lab]
        if not starts:
            continue
        i = min(starts, key=lambda k: abs(ws[k].start - t))
        pick = ws[i:i + len(lab)]
        j = i + len(lab)
        while j < len(ws) and len(pick) < max_words and toks[j] in _TAIL:
            pick.append(ws[j])
            j += 1
        if any(is_profane(w.text) for w in pick) or (j < len(ws) and is_profane(ws[j].text)):
            continue   # "WHAT THE ..." with the swear cut off is still the swear
        q = " ".join(re.sub(r"^[^\w']+|[^\w'!?]+$", "", w.text) for w in pick).strip()
        if q:
            return q.upper()
    return None


def hook_variants(c: dict, words: Optional[Sequence[Word]] = None, k: int = 3) -> List[str]:
    """Short hook lines (<= 5 words) for the first seconds or a thumbnail. Counts only when the
    screen reader verified them; quotes only from what was said."""
    facts = c.get("facts") or {}
    out: List[str] = []
    kills = max(facts.get("kills_total") or 0, facts.get("kills", 0) or 0)
    if facts.get("win") and kills >= 2:
        out.append(f"{kills} KILLS AND THE WIN")
    elif (facts.get("kills") or 0) >= 3:
        out.append(f"{facts['kills']} KILLS IN ONE FIGHT")
    if facts.get("wipe"):
        out.append("WHOLE SQUAD WIPED")
    q = best_quote(words if words is not None else _pseudo_words(c.get("transcript", "")))
    if q:
        out.append(f'"{q}"')
    res: List[str] = []
    for h in out:
        if h not in res and len(h.strip('"').split()) <= 5:
            res.append(h)
    return res[:k]


def _fit(t: str, n: int = 70) -> str:
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) <= n:
        return t
    return t[:n].rsplit(" ", 1)[0].rstrip(" ,:|")


def title_variants(c: dict, name: Optional[str] = None, game: Optional[str] = None, base: Optional[str] = None,
                   k: int = 4) -> List[str]:
    """Up to k different titles (< 70 chars) to test: the fact title, a quote title, a keyword
    title. Same honesty rule as post_copy: no count or win that the HUD did not show, no name
    the user did not give."""
    who = (name or "").strip()
    g = (game or "").strip()
    facts = c.get("facts") or {}
    out: List[str] = []
    if base:
        out.append(base)
    q = best_quote(_pseudo_words(c.get("transcript", "")))
    if q:
        out.append(f'{who + ": " if who else ""}"{q}"' + (f" | {g}" if g else ""))
    kills = max(facts.get("kills_total") or 0, facts.get("kills", 0) or 0)
    if kills >= 2:
        out.append(f"{who or 'Player'} Gets {kills} Kills" + (f" in {g}" if g else "") +
                   (" and the WIN" if facts.get("win") else ""))
    toks = normalize(c.get("transcript", "")).split()
    kw = [x for x in _keywords(c.get("transcript", ""), 8)
          if x.lower() not in {who.lower(), g.lower()} and toks.count(x) >= 2]   # said twice = the topic
    if kw:
        out.append(f"{who + ' ' if who else ''}{kw[0].upper()} Moment" + (f" in {g}" if g else ""))
    res: List[str] = []
    for t in out:
        t = _fit(t)
        if t and t.lower() not in [x.lower() for x in res]:
            res.append(t)
    return res[:k]


# --------------------------------------------------------------------------- hook

def hook_points(w_start: float, words: Sequence[Word], cue_events: Sequence[tuple],
                game_events: Optional[Sequence[tuple]] = None, first: float = 3.0) -> tuple:
    """0..1 points for the first `first` seconds of the clip (viewers decide in ~3 s):
    speech starts at once, a reaction cue or an on-screen event is in the opening."""
    a, b = w_start, w_start + first
    pts, why = 0.0, []
    if any(a <= x.start <= b for x in words):
        pts += 0.4
        why.append("talks in the first 3 s")
    if any(a <= e[0] <= b for e in cue_events):
        pts += 0.3
        why.append("reaction in the opening")
    if game_events and any(a <= e[0] <= b and e[2] in ("kill", "feed", "wipe", "win", "endgame") for e in game_events):
        pts += 0.3
        why.append("action on screen in the opening")
    return round(min(1.0, pts), 2), why
