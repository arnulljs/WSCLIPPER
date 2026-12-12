#!/usr/bin/env python3
"""Long video -> captioned 9:16 clips with hook text, 3D emoji pops, optional sound effects.
Gaming: --layout stack --facecam x,y,w,h puts the facecam on top and gameplay below.
Pacing: --tighten shrinks dead air, --cold-open replays the best line first as a teaser.
Long VODs: transcription runs in resumable 20-min chunks and picking runs per 25-min window, best clips first.
Music videos: --music 4:26- cuts on scene changes, rotates your --hooks/--captions, exports silent clips for the official sound.

  python clipper.py <url-or-file> [more...] [--pick-only] [--sfx] [--bleep] [--capcut]

Stages: download -> transcribe -> pick (OpenCode) -> render.
Every stage skips when its output already exists, so re-running resumes,
and you can hand-edit picks.json between runs.
"""
import argparse, glob, json, os, re, shutil, subprocess, sys, urllib.request
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
EMOJI_DIR = HERE / "assets" / "emoji"
EMOJI_URL = "https://raw.githubusercontent.com/googlefonts/noto-emoji/main/{}/png/512/emoji_u{}.png"  # Apache 2.0
AUDIO_EXT = {".mp3", ".wav", ".ogg", ".m4a"}
# Root -> masked form. Also matches inside longer words (fucking -> F*CKING). Add your own.
SWEARS = {"fuck": "f*ck", "shit": "sh*t", "bitch": "b*tch", "cunt": "c*nt", "dick": "d*ck",
          "pussy": "p*ssy", "cock": "c*ck", "asshole": "a**hole", "bastard": "b*stard"}
SWEAR_RE = re.compile("|".join(SWEARS), re.I)


def sh(*cmd, **kw):
    cmd = [str(c) for c in cmd]
    print(">", " ".join(cmd)[:160])
    return subprocess.run(cmd, check=True, **kw)


def write_cache(path, text):
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def slug(s, n=40, tail=True):  # tail keeps a URL's video id; hooks keep their start
    s = re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")
    return (s[-n:] if tail else s[:n].strip("-")) or "clip"


# 1. DOWNLOAD --------------------------------------------------------------
def download(src, work, res=1080):
    if Path(src).exists():
        return Path(src).resolve()
    out = work / "source.mp4"
    if not out.exists():  # yt-dlp resumes a half-finished download on re-run
        host = urlsplit(src).hostname or ""
        reddit = host == "reddit.com" or host.endswith(".reddit.com") or host == "redd.it"
        browser = os.environ.get("CLIPPER_REDDIT_BROWSER", "").strip() if reddit else ""
        auth = ["--cookies-from-browser", browser] if browser else []
        try:
            sh(sys.executable, "-m", "yt_dlp", *auth, "-f", f"bv*[height<={res}]+ba/b[height<={res}]/b",
               "--merge-output-format", "mp4", "--write-info-json", "-o", out, "--", src)
        except subprocess.CalledProcessError:
            message = ("Reddit download failed. See the yt-dlp error above. If Reddit requires authentication, "
                       "use a signed-in browser with CLIPPER_REDDIT_BROWSER or supply the original video as an MP4."
                       if reddit else "Video download failed. See the yt-dlp error above.")
            raise SystemExit(message) from None
    return out.resolve()


def source_title(video, work):
    """Title + channel (from yt-dlp's info file, else the file name): tells whisper and the AI who is in the video."""
    info = work / "source.info.json"
    if info.exists():
        j = json.loads(info.read_text(encoding="utf-8"))
        return f"{j.get('title', '')} - {j.get('uploader') or j.get('channel') or ''}".strip(" -")
    return re.sub(r"\[[^\]]*\]|[_]+", " ", Path(video).stem).strip()


def duration(video):
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(video)],
                       capture_output=True, text=True)
    return float(r.stdout.strip() or 0)


# 2. TRANSCRIBE ------------------------------------------------------------
def transcribe(video, work, size, gpu, chunk=1200, prompt=None):
    """Whisper in 20-minute chunks, each saved as it finishes: a crash or Ctrl+C mid-VOD loses one chunk at most."""
    wj = work / "words.json"
    if not wj.exists():
        total = duration(video)
        cdir = work / "chunks"
        cdir.mkdir(exist_ok=True)
        starts = list(range(0, max(int(total), 1), chunk))
        model, words, lines = None, [], []
        for k, t0 in enumerate(starts):
            cf = cdir / f"{k:03}.json"
            if not cf.exists():
                if model is None:
                    from faster_whisper import WhisperModel
                    model = WhisperModel(size, device="cuda" if gpu else "cpu", compute_type="int8")
                wav = cdir / "part.wav"
                sh("ffmpeg", "-y", "-loglevel", "error", "-ss", t0, "-t", chunk, "-i", video, "-vn", "-ac", "1", "-ar", "16000", wav)
                segs, _ = model.transcribe(str(wav), word_timestamps=True, vad_filter=True, initial_prompt=prompt)
                cw, cl = [], []
                for sg in segs:
                    cl.append(f"[{t0 + sg.start:.1f}-{t0 + sg.end:.1f}] {sg.text.strip()}")
                    cw += [{"w": w.word.strip(), "s": round(t0 + w.start, 2), "e": round(t0 + w.end, 2)} for w in sg.words]
                write_cache(cf, json.dumps({"words": cw, "lines": cl}))
                wav.unlink(missing_ok=True)
                print(f"  transcribed {t0 // 60:.0f}-{min(t0 + chunk, total) // 60:.0f} min  ({k + 1}/{len(starts)})")
            d = json.loads(cf.read_text(encoding="utf-8"))
            words += d["words"]
            lines += d["lines"]
        if not words:
            print(f"  no speech found in {video}")
        (work / "transcript.txt").write_text("\n".join(lines), encoding="utf-8")
        write_cache(wj, json.dumps(words))  # written last = stage done
    return json.loads(wj.read_text(encoding="utf-8"))


def splice(words, new, s0, e0):
    """Replace the words between s0 and e0 with a better transcription of that stretch."""
    return sorted([w for w in words if not s0 <= w["s"] < e0] + new, key=lambda w: w["s"])


def refine_words(video, work, picks, words, size, gpu, prompt=None, *, lyrics=False):
    """Re-transcribe only the picked moments with a big model: accurate captions without running it on the whole VOD."""
    rdir, model = work / ("lyrics" if lyrics else "refined"), None
    rdir.mkdir(exist_ok=True)
    for p in picks:
        s0, e0 = max(float(p["start"]) - 1, 0), float(p["end"]) + 1
        cf = rdir / f"{s0:.1f}-{e0:.1f}.json"
        if not cf.exists():
            if model is None:
                from faster_whisper import WhisperModel
                print(f"  transcribing source audio with {size} for {'lyrics' if lyrics else 'captions'}", flush=True)
                model = WhisperModel(size, device="cuda" if gpu else "cpu", compute_type="int8")
            wav = rdir / "part.wav"
            sh("ffmpeg", "-y", "-loglevel", "error", "-ss", s0, "-t", e0 - s0, "-i", video, "-vn", "-ac", "1", "-ar", "16000", wav)
            segs, _ = model.transcribe(str(wav), word_timestamps=True, vad_filter=not lyrics, initial_prompt=prompt)
            write_cache(cf, json.dumps([{"w": w.word.strip(), "s": round(s0 + w.start, 2), "e": round(s0 + w.end, 2)}
                                        for sg in segs for w in sg.words]))
            wav.unlink(missing_ok=True)
        words = splice(words, json.loads(cf.read_text(encoding="utf-8")), s0, e0)
    return words


# 3. PICK ------------------------------------------------------------------
TEXT_RULES = """- "hook": on-screen text, max 12 words, descriptive and curiosity-driven, no emojis, no swear words
- "caption": the post caption, may use 1-3 emojis, no swear words. End it with 2-4 SPECIFIC hashtags people search for:
  the person's name (#jasontheween), the game or show (#gta6), one niche tag (#gta6gameplay). Lowercase, no spaces.
  No generic tags like #fyp #viral #foryou (platform tags are added at posting)
"""
PROMPT = """Read {tfile} in this folder. It is a timestamped transcript ([start-end] in seconds) of a video.
It covers seconds {w0:.0f}-{w1:.0f} of a {dur:.0f}-second video. Video title: {title}
Pick up to {n} of the best standalone moments for TikTok / Reels / Shorts. Rules:
- call people by their real names from the title or transcript (e.g. the streamer's name), never "guy", "man" or "streamer"
- the transcript is speech-to-text and has mistakes: read misheard words as what was most likely said
- each is {lo}-{hi} seconds long
- starts on a strong hook: no "so", "and", "um", no starting mid-thought
- ends on a payoff or punchline, not mid-sentence
- makes sense to someone with zero context
- no two moments overlap
{text_rules}- "emojis": 2-5 emoji pops placed exactly on the funniest beats (punchline words, reactions); "t" = seconds on the transcript's timeline
- "score": 1-10, how likely it goes viral with viewers who don't know these people; be harsh, most moments are 4-6
- "sfx": {sfx_rule}
- "cold_open": {cold_rule}
{loud}{brief}Reply with ONLY a JSON array, no prose, no code fences, like:
[{{"start": 123.4, "end": 160.2, "hook": "when your old dog escapes with a tiny jockey on his back", "caption": "post caption", "emojis": [{{"t": 131.0, "e": "\U0001F602"}}, {{"t": 150.2, "e": "\U0001F480"}}], "sfx": [{{"t": 140.5, "name": "record-scratch"}}], "cold_open": {{"start": 151.0, "end": 154.2}}, "score": 7, "why": "one short reason"}}]
"""
SFX_NONE = "leave empty: []"
SFX_SOME = ("0-3 sound effects on comedic beats (never on top of the punchline words themselves); "
            "\"name\" must be one of: {}")
COLD_OFF = "always null"
COLD_ON = ("the single strongest 2-5 second line INSIDE the moment (after its first 3 seconds), replayed at the very "
           "start as a teaser: {{\"start\": s, \"end\": e}} on the transcript's timeline. It must make sense alone and "
           "must not change what was meant. null if the moment already opens on its best line.")
LOUD = ("Loudest moments in the audio (screaming, hype, big laughs, explosions), seconds: {}. "
        "Strongly consider moments built around these, and check the transcript around each one.\n")
BRIEF = """
CAMPAIGN BRIEF (follow it; where it conflicts with the rules above, the brief wins).
Write each "caption" to satisfy the brief's caption requirements:
{text}

"""


def loud_moments(video, work, top=12, spacing=15):
    """Seconds where the audio peaks (cached in loud.json). Great signal for gaming and reaction content."""
    lj = work / "loud.json"
    if not lj.exists():
        print("  measuring loudness...")
        r = subprocess.run(["ffmpeg", "-nostats", "-i", str(video), "-vn", "-af", "ebur128", "-f", "null", "-"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        per_sec = {}
        for t, m in re.findall(r"t:\s*([\d.]+)\s+TARGET.*?M:\s*(-?[\d.]+)", r.stderr):
            sec = int(float(t))
            per_sec[sec] = max(per_sec.get(sec, -200.0), float(m))
        levels = sorted(per_sec.values())
        floor = levels[len(levels) // 2] + 6 if levels else 0  # at least 6 LU above the typical level
        peaks = []
        for sec, lvl in sorted(per_sec.items(), key=lambda kv: -kv[1]):
            if len(peaks) == top or lvl < floor:
                break
            if all(abs(sec - q) >= spacing for q in peaks):
                peaks.append(sec)
        lj.write_text(json.dumps(sorted(peaks)), encoding="utf-8")
    return json.loads(lj.read_text(encoding="utf-8"))


def last_json_list(text, keys=("start", "end")):
    """Last JSON array of objects that all have these keys, found anywhere in text."""
    dec, found = json.JSONDecoder(), None
    for i, c in enumerate(text):
        if c == "[":
            try:
                v, _ = dec.raw_decode(text, i)
            except ValueError:
                continue
            if isinstance(v, list) and v and all(isinstance(x, dict) and all(k in x for k in keys) for x in v):
                found = v
    return found


def windows(dur, size, overlap=60):
    """Split a long timeline into overlapping windows so each AI call reads a manageable transcript."""
    if dur <= size * 1.5:
        return [(0.0, dur)]
    out, w0 = [], 0.0
    while w0 < dur - overlap:
        out.append((w0, min(w0 + size, dur)))
        w0 += size - overlap
    return out


def merge_picks(lists):
    """All windows' picks, best score first, dropping any that overlap a better one."""
    kept = []
    for p in sorted((p for ps in lists for p in ps), key=lambda p: -float(p.get("score") or 5)):
        try:
            s0, e0 = float(p["start"]), float(p["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if all(e0 <= float(k["start"]) or s0 >= float(k["end"]) for k in kept):
            kept.append(p)
    return kept


def ask_opencode(work, prompt_rel, model, keys=("start", "end")):
    exe = shutil.which("opencode")  # finds opencode.cmd on Windows too
    if not exe:
        return None
    # Short, quote-free message: the real prompt lives in a file (survives Windows .cmd shims).
    cmd = [exe, "run"] + (["-m", model] if model else []) + [f"Read {prompt_rel} in this folder and follow it exactly."]
    print(">", " ".join(cmd))
    try:
        r = subprocess.run(cmd, cwd=work, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=900, env={**os.environ, "NO_COLOR": "1"})
    except subprocess.TimeoutExpired:
        return None
    return last_json_list(r.stdout, keys)


def pick(work, words, a, sfx_names, loud):
    pj = work / "picks.json"
    if pj.exists():
        return json.loads(pj.read_text(encoding="utf-8"))
    dur = words[-1]["e"]
    lines = (work / "transcript.txt").read_text(encoding="utf-8").splitlines()
    wins = windows(dur, a.window)
    extra = BRIEF.format(text=Path(a.brief).read_text(encoding="utf-8").strip()) if a.brief else ""
    sfx_rule = SFX_SOME.format(", ".join(sfx_names)) if sfx_names else SFX_NONE
    lo, hi = map(int, a.len.split("-"))
    wdir = work / "win"
    wdir.mkdir(exist_ok=True)
    results, failed = [], []
    for k, (w0, w1) in enumerate(wins):
        wp = wdir / f"{k:02}_picks.json"
        if not wp.exists():
            span = w1 - w0
            hi_k = min(hi, span)                                   # source already short (pre-cut clip)
            n = max(1, min(a.n if len(wins) == 1 else a.per_window, int(span // hi_k)))
            part = [l for l in lines if w0 <= float(re.match(r"\[([\d.]+)", l).group(1)) < w1]
            (wdir / f"{k:02}.txt").write_text("\n".join(part), encoding="utf-8")
            peaks = [t for t in loud if w0 <= t < w1]
            (wdir / f"{k:02}_prompt.txt").write_text(PROMPT.format(
                text_rules=TEXT_RULES, tfile=f"win/{k:02}.txt", w0=w0, w1=w1, dur=dur, n=n, title=a.title or "unknown", lo=min(lo, hi_k), hi=round(hi_k), brief=extra,
                sfx_rule=sfx_rule, cold_rule=COLD_ON if a.cold_open else COLD_OFF,
                loud=LOUD.format(", ".join(map(str, peaks))) if peaks else ""), encoding="utf-8")
            if len(wins) > 1:
                print(f"  window {k + 1}/{len(wins)}  ({w0 // 60:.0f}-{w1 // 60:.0f} min)")
            got = None
            for _ in range(2):  # free models sometimes ramble; one retry
                got = ask_opencode(work, f"win/{k:02}_prompt.txt", a.model)
                if got:
                    break
            if not got:
                failed.append(k)
                continue
            write_cache(wp, json.dumps(got, indent=2, ensure_ascii=False))
        results.append(json.loads(wp.read_text(encoding="utf-8")))
    if failed:
        ks = ", ".join(f"{k:02}" for k in failed)
        sys.exit(f"\nPicker gave no usable JSON for window(s) {ks}. Re-run to retry just those (finished windows are kept).\n"
                 f"Manual fallback: paste {wdir}\\NN_prompt.txt and {wdir}\\NN.txt into any chat and save the JSON "
                 f"reply as {wdir}\\NN_picks.json.")
    picks = merge_picks(results)
    write_cache(pj, json.dumps(picks, indent=2, ensure_ascii=False))
    return picks


def snap(p, words, dur=None):
    """Snap a pick to word boundaries; None if it's unusable. dur lets a near-silent pick inside the video through."""
    inside = [w for w in words if w["s"] >= float(p["start"]) - 0.3 and w["e"] <= float(p["end"]) + 0.3]
    if p.get("whole"):  # already-cut clip: keep its exact length, silent ends included
        return float(p["start"]), float(p["end"]), inside
    if not inside and not (dur and 0 <= float(p["start"]) < float(p["end"]) <= dur + 1):
        return None  # no speech and not provably inside the video: hallucinated times
    start, end = (inside[0]["s"], inside[-1]["e"] + 0.25) if inside else (0, 0)
    if end - start < 10:  # little talking (gameplay, reactions): keep the picked times, silence included
        start, end = max(0.0, float(p["start"])), float(p["end"])
    if not 10 <= end - start <= 180:  # model hallucinated times
        return None
    return start, end, inside


# 3b. MUSIC VIDEOS (no AI: cut on scene changes) --------------------------
def clock(t):
    """'4:26' / '1:02:03' / '266' -> seconds; '' -> None."""
    t = t.strip()
    if not t:
        return None
    sec = 0.0
    for part in t.split(":"):
        sec = sec * 60 + float(part)
    return sec


def lines_of(path):
    if not path:
        return []
    return [l.strip() for l in Path(path).read_text(encoding="utf-8").splitlines() if l.strip() and not l.startswith("#")]


def music_segments(ms, me, cuts, lo, hi):
    """Back-to-back segments from ms to me, each lo-hi seconds, starting and ending on scene cuts where possible."""
    target, points = (lo + hi) / 2, [c for c in cuts if ms + 1 < c < me - 1] + [me]
    segs, s0 = [], ms
    while me - s0 >= lo:
        ends = [c for c in points if lo <= c - s0 <= hi]
        e = min(ends, key=lambda c: abs(c - s0 - target)) if ends else min(s0 + target, me)
        segs.append((round(s0, 2), round(e, 2)))
        s0 = e
    return segs


def music_picks(video, work, a):
    pj = work / "picks.json"
    if pj.exists():
        return json.loads(pj.read_text(encoding="utf-8"))
    a_, b_ = (a.music + "-").split("-")[:2]
    ms, me = clock(a_) or 0.0, clock(b_) or duration(video)
    sj = work / "scenes.json"
    if not sj.exists():
        print("  finding scene changes...")
        r = subprocess.run(["ffmpeg", "-nostats", "-ss", f"{ms}", "-to", f"{me}", "-i", str(video), "-an",
                            "-vf", "scale=320:-2,select='gt(scene,0.3)',showinfo", "-f", "null", "-"],
                           capture_output=True, text=True, encoding="utf-8", errors="replace")
        sj.write_text(json.dumps([round(ms + float(t), 2) for t in re.findall(r"pts_time:([\d.]+)", r.stderr)]))
    lo, hi = map(int, a.len.split("-"))
    hooks, caps = lines_of(a.hooks), lines_of(a.captions)
    picks = []
    for i, (s0, e) in enumerate(music_segments(ms, me, json.loads(sj.read_text()), lo, hi)):
        picks.append({"start": s0, "end": e, "song_at": round(s0 - ms, 1),
                      "hook": hooks[i % len(hooks)] if hooks else "", "caption": caps[i % len(caps)] if caps else ""})
    write_cache(pj, json.dumps(picks, indent=2, ensure_ascii=False))
    return picks


def mmss(t):
    return f"{int(t // 60)}:{t % 60:04.1f}"


# 4. EDIT PLAN -------------------------------------------------------------
def plan(p, inside, start, end, tighten):
    """Pieces of the clip to play in order, as (a, b) seconds from the clip start:
    an optional cold-open teaser, then the clip with dead air longer than `tighten` shrunk to `tighten`.
    Pauses after a sentence end get twice the room, so laughs and comedic beats survive."""
    segs, a = [], 0.0
    if tighten:
        for w, nxt in zip(inside, inside[1:]):
            room = tighten * (2 if w["w"].rstrip().endswith((".", "!", "?")) else 1)
            if nxt["s"] - w["e"] > room:
                segs.append((a, w["e"] - start + room / 2))
                a = nxt["s"] - start - room / 2
    segs.append((a, end - start))
    try:
        cs, ce = float(p["cold_open"]["start"]) - start, float(p["cold_open"]["end"]) - start
    except (KeyError, TypeError, ValueError):
        return segs
    if 3 <= cs < ce <= end - start and 1.5 <= ce - cs <= 6:
        segs.insert(0, (cs - 0.1, ce + 0.2))
    return segs


def remap(segs, t):
    """Clip time -> output time, using the last piece that contains it (so the main body wins over the teaser)."""
    off, hit = 0.0, None
    for a, b in segs:
        if a <= t < b:
            hit = off + t - a
        off += b - a
    return hit


def remap_words(segs, words, start):
    """Every spoken word in every piece, re-timed to the output (teaser words appear twice, as heard)."""
    out, off = [], 0.0
    for a, b in segs:
        for w in words:
            ws, we = w["s"] - start, w["e"] - start
            if ws < b - 0.05 and we > a + 0.05:  # overlaps this piece; clamp to it
                out.append({**w, "s": off + max(ws, a) - a, "e": off + min(we, b) - a})
        off += b - a
    return out


# 5. RENDER ----------------------------------------------------------------
ASS_HEAD = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,Arial Black,84,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,6,2,2,60,60,{cap_mv},1
Style: Hook,Arial Black,60,&H00000000,&H00000000,&H00FFFFFF,&H00FFFFFF,-1,0,0,0,100,100,0,0,3,18,0,8,90,90,{hook_mv},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
YELLOW = r"{\c&H00FFFF&}"   # ASS colours are BGR
WHITE = r"{\c&HFFFFFF&}"
EMOJI_SIZE, EMOJI_SECS = 230, 1.5

LAYOUTS = {
    # centre crop to 9:16 (works for any source aspect; vertical sources pass through)
    "crop": "crop=w='min(iw,ih*9/16)':h='min(ih,iw*16/9)',scale=1080:1920,setsar=1",
    # full frame over a blurred copy: keeps both speakers in a 2-person podcast
    "blur": "split[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=20[bg];"
            "[b]scale=1080:1920:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1",
}


def stack_filter(facecam, split, pos=0.5):
    """Facecam region (fractions of the frame) on top, gameplay below (pos 0 = left edge, 0.5 = centre, 1 = right)."""
    fx, fy, fw, fh = facecam
    top = round(1920 * split / 2) * 2
    bot = 1920 - top
    return (f"split[a][b];[a]crop=iw*{fw}:ih*{fh}:iw*{fx}:ih*{fy},"
            f"scale=1080:{top}:force_original_aspect_ratio=increase,crop=1080:{top}[cam];"
            f"[b]crop=w='min(iw,ih*1080/{bot})':h='min(ih,iw*{bot}/1080)':x='(iw-ow)*{pos}',scale=1080:{bot}[game];"
            f"[cam][game]vstack,setsar=1"), top


def crop_share(a, ar):
    """Width of the 9:16 crop window as a share of the source width (ar = source width/height)."""
    bot = 1920 - round(1920 * a.split / 2) * 2
    return min(1.0, (1080 / bot if a.layout == "stack" else 9 / 16) / ar)


def best_window(col, share):
    """Crop position (0 = left, 0.5 = centre, 1 = right) that centres the window on where the motion is strongest.
    Motion everywhere -> the weights even out -> centre."""
    import numpy as np
    if share >= 1:
        return 0.5
    e = np.clip(col - np.median(col), 0, None) ** 2  # squared: one busy area (a phone) outweighs scattered chat text
    if e.sum() == 0:
        return 0.5
    c = float((e * (np.arange(len(col)) + 0.5)).sum() / e.sum() / len(col))
    return round(min(max((c - share / 2) / (1 - share), 0), 1), 3)


def focus(video, start, end, a, samples=12):
    """Where the action is in this clip: the part of the frame that changes most (a phone being scrolled,
    a fight on one side), ignoring the facecam. Returns the crop position for layout()."""
    import cv2, numpy as np
    frames = []
    for i in range(samples):
        png = subprocess.run(["ffmpeg", "-loglevel", "error", "-ss", f"{start + (end - start) * (i + 0.5) / samples:.2f}",
                              "-i", str(video), "-frames:v", "1", "-vf", "scale=320:-2", "-f", "image2pipe", "-vcodec", "png", "-"],
                             capture_output=True).stdout
        img = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_GRAYSCALE) if png else None
        if img is not None:
            frames.append(img.astype(np.float32))
    if len(frames) < 3:
        return 0.5
    motion = np.abs(np.diff(np.stack(frames), axis=0)).mean(0)
    h, w = motion.shape
    if a.layout == "stack":
        fx, fy, fw, fh = a.facecam
        motion[int(fy * h):int((fy + fh) * h) + 1, int(fx * w):int((fx + fw) * w) + 1] = 0
    return best_window(motion.mean(0), crop_share(a, w / h))


def layout(a, pos=0.5):
    """(video filter, caption MarginV, hook MarginV, emoji centre y) for the chosen layout."""
    if a.layout == "crop":
        return LAYOUTS["crop"].replace(",scale", f":x='(iw-ow)*{pos}',scale", 1), 560, 230, 1110
    if a.layout != "stack":
        return LAYOUTS[a.layout], 560, 230, 1110
    vf, seam = stack_filter(a.facecam, a.split, pos)
    # captions straddle the seam, hook at the very top, emojis in the gameplay under the captions
    return vf, 1920 - seam - 45, 40, seam + 230


def ts(t, sep="."):
    cs = round(max(t, 0) * 100)
    h, cs = divmod(cs, 360000)
    m, cs = divmod(cs, 6000)
    s, cs = divmod(cs, 100)
    return f"{h}:{m:02}:{s:02}.{cs:02}" if sep == "." else f"{h:02}:{m:02}:{s:02},{cs * 10:03}"


def chunks(words, max_words=3, gap=0.5):
    cur = []
    for w in words:
        if cur and (len(cur) == max_words or w["s"] - cur[-1]["e"] > gap):
            yield cur
            cur = []
        cur.append(w)
    if cur:
        yield cur


def censor(text):
    return SWEAR_RE.sub(lambda m: SWEARS[m.group().lower()], text)


def clean(w, masked=True, upper=True):
    w = re.sub(r"[{}\\\u200d\ufe0f\u2600-\u27bf\U00010000-\U0010ffff]", "", w)  # ASS can't draw colour emoji
    w = (censor(w) if masked else w).strip()
    return w.upper() if upper else w


def captions(words, t0, hook, dur, subs=True, hook_secs=8, masked=True, cap_mv=560, hook_mv=230, hook_caps=True):
    ass = [ASS_HEAD.format(cap_mv=cap_mv, hook_mv=hook_mv)]
    if hook:
        hook_end = dur if hook_secs <= 0 else min(hook_secs, dur)
        ass.append(f"Dialogue: 1,{ts(0)},{ts(hook_end)},Hook,,0,0,0,,{clean(hook, masked, hook_caps)}")
    srt, k = [], 0
    for ch in chunks(words):
        k += 1
        srt.append(f"{k}\n{ts(ch[0]['s'] - t0, ',')} --> {ts(ch[-1]['e'] - t0, ',')}\n{' '.join(clean(w['w'], masked) for w in ch)}\n")
        for i, w in enumerate(ch):  # one event per word so the spoken word lights up
            end = ch[i + 1]["s"] if i + 1 < len(ch) else w["e"]
            text = " ".join(YELLOW + clean(x["w"], masked) + WHITE if x is w else clean(x["w"], masked) for x in ch)
            if subs:
                ass.append(f"Dialogue: 0,{ts(w['s'] - t0)},{ts(end - t0)},Cap,,0,0,0,,{text}")
    return "\n".join(ass) + "\n", "\n".join(srt)


def emoji_png(e):
    """Cached 512px Noto 3D emoji (2D fallback); None if unavailable."""
    code = "_".join(f"{ord(c):04x}" for c in e if ord(c) != 0xFE0F)
    f = EMOJI_DIR / f"{code}.png"
    if code and not f.exists():
        EMOJI_DIR.mkdir(parents=True, exist_ok=True)
        for style in ("3D", "2D"):
            try:
                urllib.request.urlretrieve(EMOJI_URL.format(style, code), f)
                break
            except Exception:
                pass
    return f if code and f.exists() else None


def ffmpeg_cmd(video, start, segs, vfilter, emojis, sfx, bleeps, enc, out, emoji_y=1110, post="", wm=None, audio=True, graphics=()):
    """segs: pieces of the clip (plan()); emojis [(png, t)], sfx [(file, t)], bleeps [(a, b)] use output time.
    Each piece is its own seeked input, so nothing gets buffered in memory while gluing them together.
    wm: (png, centre_x, centre_y, width_px, opacity) watermark under the captions; post: e.g. "ass=x.ass"."""
    dur = sum(b - a for a, b in segs)
    cmd, graph, n = ["ffmpeg", "-y", "-loglevel", "error"], [], len(segs)
    for a, b in segs:
        cmd += ["-ss", f"{start + a:.3f}", "-t", f"{b - a:.3f}", "-i", video]
    idx = n  # next input index
    if n == 1:
        vin, ain, amap = "[0:v]", "[0:a]", "0:a?"
    else:
        graph.append("".join(f"[{j}:v][{j}:a]" for j in range(n)) + f"concat=n={n}:v=1:a=1[cv][ca]")
        vin, ain, amap = "[cv]", "[ca]", "[ca]"
    graph.append(f"{vin}{vfilter}[base]")
    v = "[base]"
    if wm:
        png, cx, cy, width, opacity = wm
        cmd += ["-loop", "1", "-t", f"{dur:.2f}", "-i", png]
        graph.append(f"[{idx}:v]scale={width}:-1,format=rgba,colorchannelmixer=aa={opacity}[wm]")
        graph.append(f"{v}[wm]overlay=x={cx}-w/2:y={cy}-h/2[wmd]")
        v, idx = "[wmd]", idx + 1
    for graphic, cx, cy, width, height, keyed in graphics:
        if Path(graphic).suffix.lower() in GRAPHIC_VIDEO_EXT:
            cmd += ["-stream_loop", "-1", "-t", f"{dur:.3f}"]
        cmd += ["-i", graphic]
        key = "format=yuva444p,chromakey=0x00ff00:0.19:0.07," if keyed else ""
        graph.append(f"[{idx}:v]{key}scale={width}:{height}:force_original_aspect_ratio=decrease,format=rgba[g{idx}]")
        graph.append(f"{v}[g{idx}]overlay=x={cx}-w/2:y={cy}-h/2[gout{idx}]")
        v, idx = f"[gout{idx}]", idx + 1
    graph.append(f"{v}{post or 'null'}[v0]")
    for k, (png, t) in enumerate(emojis, 1):
        cmd += ["-loop", "1", "-t", f"{dur:.2f}", "-i", png]
        pop = f"clip((t-{t:.2f})*7+0.3,0.3,1)"  # grows 30% -> 100% in 0.1s = the "pop"
        graph.append(f"[{idx}:v]scale=w='{EMOJI_SIZE}*{pop}':h=-1:eval=frame[e{k}]")
        graph.append(f"[v{k - 1}][e{k}]overlay=x=(W-w)/2:y={emoji_y}-h/2"
                     f":enable='between(t,{t:.2f},{min(t + EMOJI_SECS, dur):.2f})'[v{k}]")
        idx += 1
    amix = []
    if bleeps:
        on = "+".join(f"between(t,{a:.2f},{b:.2f})" for a, b in bleeps)
        cmd += ["-f", "lavfi", "-t", f"{dur:.2f}", "-i", "sine=frequency=1000:sample_rate=48000"]
        graph.append(f"{ain}volume=0:enable='{on}'[a0]")
        graph.append(f"[{idx}:a]volume='if({on},0.25,0)':eval=frame[b{idx}]")
        amix, idx = ["[a0]", f"[b{idx}]"], idx + 1
    for f, t in sfx:
        cmd += ["-i", f]
        graph.append(f"[{idx}:a]adelay={int(t * 1000)}:all=1,volume=0.8[s{idx}]")
        amix.append(f"[s{idx}]")
        idx += 1
    if amix:
        if not bleeps:
            amix.insert(0, ain)
        graph.append(f"{''.join(amix)}amix=inputs={len(amix)}:normalize=0:duration=first[aout]")
        amap = "[aout]"
    if not audio:  # music campaigns: the platform's official sound gets attached instead
        if n > 1:
            graph.append("[ca]anullsink")
        return cmd + ["-filter_complex", ";".join(graph), "-map", f"[v{len(emojis)}]", "-an",
                      "-t", f"{dur:.2f}", *[x for x in enc if x not in ("-c:a", "aac", "-b:a", "160k")], out]
    return cmd + ["-filter_complex", ";".join(graph), "-map", f"[v{len(emojis)}]", "-map", amap,
                  "-t", f"{dur:.2f}", *enc, out]


# libx264 = CPU. h264_amf = AMD Radeon hardware encoder (RX 6700 XT etc.), several times faster.
CPU_ENC = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"]
AMD_ENC = ["-c:v", "h264_amf", "-quality", "quality", "-rc", "cqp", "-qp_i", "20", "-qp_p", "22"]


def frame_position(frame, automatic):
    if frame.startswith("auto"):
        offset = float(frame[4:] or 0)
        return min(1.0, max(0.0, automatic() + offset))
    return float(frame)


GRAPHIC_VIDEO_EXT = {".mp4", ".mov", ".webm"}


def graphic_input(path, a):
    resolved = Path(path).resolve()
    return resolved, resolved in a.key_graphic


def normalize_keyed_logo(path, work):
    """Remove empty green margins and stabilize the logo's position without dropping animation frames."""
    import cv2
    import numpy as np

    target = (work / f"keyed-{path.stem}.mp4").resolve()
    if target.is_file():
        return target
    capture = cv2.VideoCapture(str(path))
    fps, count = capture.get(cv2.CAP_PROP_FPS), int(capture.get(cv2.CAP_PROP_FRAME_COUNT))
    if fps <= 0 or count <= 0:
        capture.release()
        return path

    def bounds(frame):
        frame = cv2.resize(frame, (min(540, frame.shape[1]), round(frame.shape[0] * min(540, frame.shape[1]) / frame.shape[1])))
        b, g, r = np.moveaxis(frame.astype(np.int16), -1, 0)
        mask = (~((g > 65) & (g > r + 24) & (g > b + 24))).astype(np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
        x, y, w, h = cv2.boundingRect(mask)
        return frame[y:y+h, x:x+w] if w and h else None

    sizes = []
    for i in range(min(16, count)):
        capture.set(cv2.CAP_PROP_POS_FRAMES, i * count // min(16, count))
        ok, frame = capture.read()
        cropped = bounds(frame) if ok else None
        if cropped is not None:
            sizes.append(cropped.shape[:2])
    if not sizes:
        capture.release()
        return path
    scale = min(628 / max(w for _, w in sizes), 180 / max(h for h, _ in sizes))
    capture.set(cv2.CAP_PROP_POS_FRAMES, 0)
    partial = target.with_suffix(".partial.mp4")
    writer = cv2.VideoWriter(str(partial), cv2.VideoWriter_fourcc(*"mp4v"), fps, (640, 192))
    try:
        if not writer.isOpened():
            return path
        while True:
            ok, frame = capture.read()
            if not ok:
                break
            canvas = np.full((192, 640, 3), (0, 255, 0), dtype=np.uint8)
            crop = bounds(frame)
            if crop is not None:
                h, w = crop.shape[:2]
                fit = min(scale, 628 / w, 180 / h)
                w, h = max(1, round(w * fit)), max(1, round(h * fit))
                x, y = (640 - w) // 2, (192 - h) // 2
                canvas[y:y+h, x:x+w] = cv2.resize(crop, (w, h))
            writer.write(canvas)
    finally:
        writer.release()
        capture.release()
    partial.replace(target)
    return target


def haar_detectors(*names):
    import cv2

    if not hasattr(cv2, "CascadeClassifier"):
        raise SystemExit("Clipper needs OpenCV's Haar classifier. Install opencv-python-headless<5 and remove any OpenCV 5 package shadowing it.")
    return [cv2.CascadeClassifier(cv2.data.haarcascades + name) for name in names]


def graphic_placements(video, start, end, vf, a, watermark):
    """Choose fixed side placements from the final framing, preferring quiet regions away from faces."""
    import cv2
    import numpy as np

    seam = round(1920 * a.split / 2) * 2 if a.layout == "stack" else 0
    if seam:
        bands = (seam + 150, max(seam + 300, 1550))
    else:
        bands = (570, 850, 1100, 1540)
    width = round(1080 * a.graphic_width) if a.graphic_width else 244
    height = max(142, round(width * .44))
    if a.graphic_position == "middle_left":
        start_y = seam + 145 if a.layout == "stack" else 590
        positions = [(max(320, width // 2 + 60), start_y + i * (height + 24)) for i in range(4)
                     if start_y + i * (height + 24) + height // 2 < 1500]
    else:
        positions = [(x, y) for y in bands for x in (max(180, width // 2 + 36), min(850, 1020 - width // 2)) if y <= 1660]
    if len(positions) < len(a.graphic):
        if a.graphic_position == "middle_left":
            positions = [(x, y) for x in (280, 800) for y in (max(570, seam + 145), 1290)]
        else:
            width, height = 150, 105
            positions = [(x, y) for y in (min(seam + 110, 1700), min(seam + 230, 1820)) for x in (145, 865)]
    if watermark:
        _, wx, wy, ww, _ = watermark
    samples = []
    for t in (0.16, 0.39, 0.62, 0.85):
        frame = subprocess.run(["ffmpeg", "-loglevel", "error", "-ss", f"{start + (end-start)*t:.3f}",
                                "-i", str(video), "-filter_complex_threads", "1",
                                "-filter_complex", f"[0:v]{vf},scale=270:480,format=gray[image]",
                                "-map", "[image]", "-frames:v", "1", "-f", "rawvideo", "-"],
                               capture_output=True).stdout
        if len(frame) == 270 * 480:
            samples.append(np.frombuffer(frame, np.uint8).reshape(480, 270))
    detector, = haar_detectors("haarcascade_frontalface_default.xml")
    faces = [box for sample in samples for box in detector.detectMultiScale(sample, 1.1, 4, minSize=(20, 20))]
    motion = np.abs(np.diff(np.array(samples, dtype=np.float32), axis=0)).mean(axis=0) if len(samples) > 1 else None

    def score(xy):
        x, y = xy
        left, right = (x - width // 2) // 4, (x + width // 2) // 4
        top, bottom = (y - height // 2) // 4, (y + height // 2) // 4
        face_hits = sum(left < fx+fw+8 and right > fx-8 and top < fy+fh+8 and bottom > fy-8
                        for fx, fy, fw, fh in faces)
        activity = float(motion[top:bottom, left:right].mean()) if motion is not None else 0
        watermark_hit = watermark and abs(x - wx) < (ww + width) / 2 and abs(y - wy) < 190
        return (face_hits, bool(watermark_hit), activity)

    positions.sort(key=score)
    inputs = (graphic_input(path, a) for path in a.graphic)
    return [(path, x, y, width, height, keyed) for (path, keyed), (x, y) in zip(inputs, positions)]


def header_graphics(paths, a, y=98, height=142):
    cell = min(round(1080 * a.graphic_width) + 28 if a.graphic_width else 320, 960 // len(paths))
    first = (1080 - cell * len(paths)) // 2
    return [(path, first + cell * i + cell // 2, y, cell - 28, height, keyed)
            for i, (path, keyed) in enumerate(graphic_input(path, a) for path in paths)]


def stack_separator(vf, split):
    """Make room for the watermark between panels, preserving their aspect ratios and full contents."""
    band = 128
    picture_h = 1920 - band
    top = round(picture_h * split / 2) * 2
    vfilter = (f"{vf},scale=1008:{picture_h},pad=1080:{picture_h}:36:0:black,split[brandtop][brandbottom];"
               f"[brandtop]crop=1080:{top}:0:0,pad=1080:{top + band}:0:0:color=0x111111[brandfirst];"
               f"[brandbottom]crop=1080:{picture_h - top}:0:{top}[brandsecond];"
               "[brandfirst][brandsecond]vstack,setsar=1")
    return vfilter, top, band


def render(video, work, picks, words, a, sfx_files):
    out_dir = work / "clips"
    out_dir.mkdir(exist_ok=True)
    if a.graphic_width and a.key_graphic:
        normalized = {path: normalize_keyed_logo(path, work) for path in a.key_graphic}
        a = argparse.Namespace(**{**vars(a), "graphic": [normalized.get(Path(g).resolve(), g) for g in a.graphic],
                                  "key_graphic": set(normalized.values())})
    manifest = out_dir / "clips.jsonl"
    entries = {entry["file"]: entry for entry in
               (json.loads(line) for line in manifest.read_text(encoding="utf-8").splitlines() if line.strip())} if manifest.exists() else {}
    enc = [*(AMD_ENC if a.amd else CPU_ENC), "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart"]
    masked = not a.no_censor
    vf, cap_mv, hook_mv, emoji_y = layout(a)
    wm = None
    if a.watermark:
        cx, cy = a.wm_pos
        wm = (Path(a.watermark).resolve(), round(1080 * cx), round(1920 * cy), round(1080 * a.wm_width / 2) * 2, a.wm_opacity)
    vdur = duration(video)
    for i, p in enumerate(picks, 1):
        if a.music:
            s0, e0 = float(p["start"]), float(p["end"])
            got = (s0, e0, [w for w in (words or []) if s0 <= w["s"] < w["e"] <= e0])
        else:
            got = snap(p, words, vdur) if words else (float(p["start"]), float(p["end"]), [])
        if not got:
            print(f"  skip pick {i}: bad timestamps {p.get('start')}-{p.get('end')}")
            continue
        start, end, inside = got
        dur = end - start
        name = f"{i:02}_{slug(p.get('hook', ''), tail=False)}"
        filename = f"{name}.mp4"
        if filename in entries and (out_dir / filename).is_file():
            continue
        vf, cap_mv, hook_mv, emoji_y = layout(a)
        if a.layout in ("crop", "stack"):
            pos = frame_position(a.frame, lambda: focus(video, start, end, a))
            vf = layout(a, pos)[0]
            print(f"  framing: {'centre' if pos == 0.5 else f'{pos:.2f}  (0 = left edge, 1 = right edge)'}")
        graphics = []
        clip_wm = wm
        header = a.graphic_position == "above" and bool(a.graphic or wm)
        footer = bool(a.music and a.lyrics and not a.no_subs)
        separator = a.graphic_position == "separator" and a.layout == "stack" and bool(a.graphic or wm)
        if separator:
            vf, top, band = stack_separator(vf, a.split)
            graphics = header_graphics([*a.graphic, *([a.watermark] if wm else [])], a, top + band // 2, band - 16)
            clip_wm = None
            cap_mv = 1920 - (top + band + 75)
            emoji_y = top + band + 225
        elif header:
            graphics = header_graphics([*a.graphic, *([a.watermark] if wm else [])], a)
            clip_wm = None
        elif a.graphic:
            graphics = graphic_placements(video, start, end, vf, a, wm)
        if header or footer:
            top = 196 if header else 0
            picture_h = 1920 - top - (244 if footer else 44)
            picture_w = round(1080 * picture_h / 1920 / 2) * 2
            scale_y = picture_h / 1920
            vf += f",scale={picture_w}:{picture_h},pad=1080:1920:(ow-iw)/2:{top}:color=black,setsar=1"
            cap_mv = 78 if footer else 1920 - round(top + (1920 - cap_mv) * scale_y)
            hook_mv = round(top + hook_mv * scale_y)
            emoji_y = round(top + emoji_y * scale_y)
        segs = plan(p, inside, start, end, a.tighten)
        out_dur = sum(b - a_ for a_, b in segs)
        spoken = remap_words(segs, inside, start)
        hook = "" if footer and a.lyric_reference else p.get("hook", "")
        ass, srt = captions(spoken, 0, hook, out_dur, not a.no_subs, a.hook_secs, masked, cap_mv, hook_mv,
                            not a.no_caps)
        (out_dir / f"{name}.ass").write_text(ass, encoding="utf-8")

        def at(x):  # pick times are on the source timeline -> output time, None if cut or outside
            try:
                t = remap(segs, float(x.get("t")) - start)
            except (TypeError, ValueError):
                return None
            return t if t is not None and t < out_dur - 0.3 else None

        emojis = [] if a.no_emoji else [(png, at(x)) for x in (p.get("emojis") or [])[:6]
                  if at(x) is not None and (png := emoji_png(str(x.get("e", ""))))]
        sfx = [(sfx_files[str(x.get("name", "")).lower()], at(x)) for x in (p.get("sfx") or [])[:4]
               if at(x) is not None and str(x.get("name", "")).lower() in sfx_files]
        bleeps = [(w["s"], w["e"]) for w in spoken if a.bleep and SWEAR_RE.search(w["w"])]
        # cwd=out_dir + relative .ass name dodges Windows "C:\" escaping hell in the ass filter
        partial = f"{name}.partial.mp4"
        sh(*ffmpeg_cmd(video, start, segs, vf, emojis, sfx, bleeps, enc, partial, emoji_y,
                       post=f"ass={name}.ass", wm=clip_wm, audio=not a.music or a.keep_audio, graphics=graphics), cwd=out_dir)
        if a.capcut:  # step 6: clean vertical clip + .srt to import into CapCut for polish
            (out_dir / f"{name}.srt").write_text(srt, encoding="utf-8")
            sh(*ffmpeg_cmd(video, start, segs, vf, [], [], [], enc, f"{name}_clean.mp4", wm=clip_wm, graphics=graphics), cwd=out_dir)
        caption = censor(p.get("caption", "")) if masked else p.get("caption", "")
        missing = [m for m in a.caption_must if m.lower() not in caption.lower()]
        banned = [b for b in a.caption_ban if b.lower() in f"{caption} {p.get('hook', '')}".lower()]
        said = [b for b in a.caption_ban if any(b.lower() in w["w"].lower() for w in spoken)]
        notes = (f"!! MISSING: {', '.join(missing)}\n" if missing else "") + \
                (f"!! BANNED WORD in caption/hook: {', '.join(banned)}\n" if banned else "") + \
                (f"!! spoken in the clip (subtitles show it): {', '.join(said)}\n" if said else "")
        lyrics_missing = bool(a.music and a.lyrics and not a.no_subs and not spoken)
        if lyrics_missing:
            notes += "No lyrics were recognized in this clip. Review its source audio.\n"
        with open(out_dir / "captions.txt", "a", encoding="utf-8") as f:  # copy-paste list for posting
            sound = (f"SOUND: attach the official sound starting at about {mmss(p['song_at'])}, nudge until the visuals "
                     f"hit the beat\n") if "song_at" in p else ""
            f.write(f"{name}.mp4" + (f"  (score {p['score']})" if "score" in p else "") + f"\n{caption}\n{sound}{notes}\n")
        (out_dir / partial).replace(out_dir / filename)
        entries[filename] = {"file": filename, "hook": p.get("hook", ""), "caption": caption,
                                "notes": [n for n in (notes + sound).splitlines() if n], "score": p.get("score"), "needs_review": bool(p.get("needs_review")) or lyrics_missing,
                                "duration": round(out_dur, 1)}
        write_cache(manifest, "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries.values()))
        extras = (f", tightened {dur:.0f}s->{out_dur:.0f}s" if out_dur < dur - 0.5 else "") + \
                 (", cold open" if len(segs) > 1 and segs[0][0] > segs[1][0] else "")
        if notes:
            print("  " + notes.strip().replace("\n", "\n  ") + f"  [{name}]")
        print(f"  done {name}.mp4  ({out_dur:.0f}s, {len(emojis)} emojis, {len(sfx)} sfx, {len(bleeps)} bleeps{extras})")


WHOLE_PROMPT = """Read whole.txt in this folder: the timestamped transcript ([start-end] in seconds) of a {dur:.0f}-second clip
that is ALREADY CUT (it may be empty if nobody talks). Video title: {title}
Write the text for posting this whole clip on TikTok / Reels / Shorts. Rules:
- call people by their real names from the title or transcript (e.g. the streamer's name), never "guy", "man" or "streamer"
- the transcript is speech-to-text and has mistakes: read misheard words as what was most likely said
{text_rules}- "emojis": 0-3 emoji pops on the funniest beats; "t" = seconds into the clip
{brief}Reply with ONLY a JSON array holding one object, no prose, no code fences, like:
[{{"hook": "jasontheween finds the gym in gta 6", "caption": "he really skipped the story for this 😭 #jasontheween #gta6", "emojis": [{{"t": 4.2, "e": "💀"}}]}}]
"""


def whole_text(work, words, a, dur):
    """Hook/caption/emojis for an already-cut clip: no moment picking, so a 13-second clip can't confuse the model."""
    pj = work / "picks.json"
    if pj.exists():
        return json.loads(pj.read_text(encoding="utf-8"))
    (work / "whole.txt").write_text((work / "transcript.txt").read_text(encoding="utf-8") if words else "", encoding="utf-8")
    extra = BRIEF.format(text=Path(a.brief).read_text(encoding="utf-8").strip()) if a.brief else ""
    (work / "whole_prompt.txt").write_text(WHOLE_PROMPT.format(dur=dur, title=a.title or "unknown", text_rules=TEXT_RULES,
                                                               brief=extra), encoding="utf-8")
    got = None
    for _ in range(2):  # free models sometimes ramble; one retry
        got = ask_opencode(work, "whole_prompt.txt", a.model, keys=("hook", "caption"))
        if got:
            break
    if not got:
        print("  !! the AI gave no hook/caption: using the video title as the caption (edit it before posting)")
        got = [{"hook": "", "caption": a.title or "", "needs_review": True}]
    write_cache(pj, json.dumps(got, indent=2, ensure_ascii=False))
    return got


def whole_pick(picks, dur):
    """Already-cut clip: keep all of it, borrow the AI's hook/caption/emojis from its best pick."""
    p = dict(picks[0]) if picks else {"hook": "", "caption": ""}
    p.pop("cold_open", None)
    return {**p, "start": 0, "end": round(dur, 2), "whole": True}


FACE_SHARE = 0.35  # face width / facecam box width; raise it if auto-boxes come out too wide


def stable_face(faces, frames):
    """faces: (frame, cx, cy, w) as frame fractions -> (cx, cy, w) of a face that sits still across frames, else None."""
    def near(f, g):
        return abs(f[1] - g[1]) < 0.06 and abs(f[2] - g[2]) < 0.06 and 0.67 < f[3] / g[3] < 1.5
    best = max(([g for g in faces if near(f, g)] for f in faces), key=lambda c: len({g[0] for g in c}), default=[])
    if len({g[0] for g in best}) < max(4, 0.4 * frames):
        return None  # ponytail: a GTA cutscene face can't sit still for 40% of the samples; a facecam does
    med = lambda i: sorted(g[i] for g in best)[len(best) // 2]
    cx, cy, w = med(1), med(2), med(3)
    return None if w > 0.25 else (cx, cy, w)  # face filling the frame = talking head, not a corner facecam


def facecam_box(faces, frames, frame_ar, box_ar):
    """Estimated box (x,y,w,h) around the stable face; used where no cam border is visible."""
    face = stable_face(faces, frames)
    if not face:
        return None
    cx, cy, w = face
    bw = min(w / FACE_SHARE, 1)
    bh = min(bw * frame_ar / box_ar, 1)
    x = min(max(cx - bw / 2, 0), 1 - bw)
    y = min(max(cy - bh * 0.45, 0), 1 - bh)
    return tuple(round(v, 3) for v in (x, y, bw, bh))


def cam_edges(gx, gy, face, est):
    """Snap the estimated box to the cam's borders: long straight lines that stay put in every sampled frame.
    gx/gy = mean |horizontal/vertical pixel difference| over the frames. A side with no clear line keeps the estimate."""
    import numpy as np
    H, W = gy.shape[0] + 1, gx.shape[1] + 1
    (cx, cy, fw), (x, y, bw, bh) = face, est
    px, py, f = int(cx * W), int(cy * H), max(int(fw * W), 4)
    # median along the line: a cam border runs the whole side, a shirt or headphone edge doesn't
    colp = np.median(gx[max(py - 2 * f, 0):py + 2 * f], axis=0)
    rowp = np.median(gy[:, max(px - 2 * f, 0):px + 2 * f], axis=1)

    def edge(p, lo, hi, fallback):
        lo, hi = max(lo, 0), min(hi, len(p))
        if hi - lo < 3:
            return fallback
        i = lo + int(p[lo:hi].argmax())
        return i + 1 if p[i] > 2.5 * np.median(p) else (0 if lo == 0 else fallback)  # no line up to the frame edge -> edge

    l = edge(colp, px - 6 * f, px - f, round(x * W))
    r = edge(colp, px + f, px + 6 * f, round((x + bw) * W))
    t = edge(rowp, py - 6 * f, py - f // 2, round(y * H))
    b = edge(rowp, py + f // 2, py + 6 * f, round((y + bh) * H))
    box = (l / W, t / H, (r - l) / W, (b - t) / H)
    ok = l < px < r and t < py < b and box[2] <= 0.6 and box[3] <= 0.6
    return tuple(round(v, 3) for v in box) if ok else est


def detect_facecam(video, work, split, samples=24):
    """Find the facecam with OpenCV's bundled face detectors on frames spread through the video. Cached."""
    cache = work / "facecam.json"
    if cache.exists():
        return tuple(json.loads(cache.read_text())["box"] or ()) or None
    import cv2, numpy as np
    dets = haar_detectors("haarcascade_frontalface_alt2.xml", "haarcascade_frontalface_default.xml")
    dur, faces, frames = duration(video), [], []
    for i in range(samples):
        png = subprocess.run(["ffmpeg", "-loglevel", "error", "-ss", f"{dur * (i + 0.5) / samples:.1f}", "-i", str(video),
                              "-frames:v", "1", "-vf", "scale=960:-2", "-f", "image2pipe", "-vcodec", "png", "-"],
                             capture_output=True).stdout
        img = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_GRAYSCALE) if png else None
        if img is None:
            continue
        frames.append(img.astype(np.float32))
        h, w = img.shape
        for d in dets:  # 960px: stream facecams are small; at 640 the face is too few pixels to detect
            for fx, fy, fw, fh in d.detectMultiScale(img, 1.1, 4, minSize=(24, 24)):
                faces.append((i, (fx + fw / 2) / w, (fy + fh / 2) / h, fw / w))
    box = None
    if frames:
        h, w = frames[0].shape
        est = facecam_box(faces, samples, w / h, 1080 / (round(1920 * split / 2) * 2))
        if est:
            st = np.stack(frames)
            gx, gy = np.abs(np.diff(st, axis=2)).mean(0), np.abs(np.diff(st, axis=1)).mean(0)
            box = cam_edges(gx, gy, stable_face(faces, samples), est)
    write_cache(cache, json.dumps({"box": box}))
    return box


def find_facecam(video, work):
    """Save a frame with a 10% grid so you can read the facecam box off it."""
    at = duration(video) / 2
    out = (work / "facecam-grid.png").resolve()
    sh("ffmpeg", "-y", "-loglevel", "error", "-ss", f"{at:.1f}", "-i", video, "-frames:v", "1", "-vf",
       "drawgrid=w=iw/10:h=ih/10:t=2:c=white@0.6,drawgrid=w=iw/2:h=ih/2:t=6:c=red@0.8", out)
    print(f"\nOpen {out}\nThin lines = 10% steps, thick red = 50%. Read the facecam's left edge (x), top edge (y),\n"
          f"width (w) and height (h) as fractions, e.g. a cam in the top-right 30%x30% corner:\n"
          f"  --layout stack --facecam 0.7,0,0.3,0.3")


# --------------------------------------------------------------------------
def selftest():
    words = [{"w": w, "s": i * 0.4, "e": i * 0.4 + 0.3} for i, w in enumerate("one two three four five".split())]
    assert [len(c) for c in chunks(words)] == [3, 2]
    assert ts(59.996) == "0:01:00.00" and ts(3661.5, ",") == "01:01:01,500"
    assert last_json_list('log [read] x\n[{"start": 1, "end": 40, "hook": "h"}]') == [{"start": 1, "end": 40, "hook": "h"}]
    whole_reply = '> build\n-> Read whole.txt\n[{"hook": "h", "caption": "c #xqc", "emojis": []}]'
    assert last_json_list(whole_reply) is None and last_json_list(whole_reply, ("hook", "caption"))[0]["caption"] == "c #xqc"
    long = [{"w": "x", "s": i * 0.5, "e": i * 0.5 + 0.4} for i in range(60)]
    assert snap({"start": 1.1, "end": 20}, long)[0] == 1.0 and snap({"start": 500, "end": 540}, long) is None
    assert snap({"start": 0.9, "end": 29.9}, [{"w": "ok", "s": 0.89, "e": 1.47}])[:2] == (0.9, 29.9)  # one word in 29 s
    assert snap({"start": 0.9, "end": 29.9}, [{"w": "oh", "s": 0.05, "e": 0.69}], 111.7)[:2] == (0.9, 29.9)  # no words inside
    assert snap({"start": 100, "end": 140}, [{"w": "oh", "s": 0.05, "e": 0.69}], 111.7) is None  # past the end
    ass, srt = captions(words, 0, "a {hook} \U0001F602", 10)
    assert ass.count("Cap,,") == 5 and captions(words, 0, "h", 10, subs=False)[0].count("Cap,,") == 0
    assert "Hook,,0,0,0,,A HOOK\n" in ass and ",0:00:08.00,Hook" in ass and srt.startswith("1\n00:00:00,000")
    assert ",0:00:10.00,Hook" in captions(words, 0, "h", 10, hook_secs=0)[0]
    assert clean("Fucking,") == "F*CKING," and clean("shit", masked=False) == "SHIT" and censor("Bullshit!") == "Bullsh*t!"
    cmd = ffmpeg_cmd("v.mp4", 5, [(0, 20)], "null", [("e.png", 2)], [("boom.mp3", 3)], [(1, 1.5)], [], "o.mp4")
    g = cmd[cmd.index("-filter_complex") + 1]
    assert "[a0][b2][s3]amix=inputs=3" in g and "[v0][e1]overlay" in g and cmd[cmd.index("-map") + 1] == "[v1]"
    wp = whole_pick([{"start": 5, "end": 20, "hook": "h", "caption": "c", "cold_open": {"start": 9, "end": 10}}], 31.234)
    assert wp == {"start": 0, "end": 31.23, "hook": "h", "caption": "c", "whole": True} and whole_pick([], 9)["end"] == 9
    assert snap(wp, words) == (0, 31.23, words)
    new = [{"w": "doomscrolling", "s": 0.4, "e": 1.0}]
    assert [w["w"] for w in splice(words, new, 0.3, 1.0)] == ["one", "doomscrolling", "four", "five"]  # no trimming to the first/last spoken word
    import numpy as np
    col = np.ones(100)
    col[70:90] = 10  # a busy phone right of centre
    assert best_window(col, 0.5) == 1.0 and best_window(np.ones(100), 0.5) == 0.5 and best_window(col, 1) == 0.5
    assert "x='(iw-ow)*0.8'" in stack_filter((0, 0, 0.2, 0.2), 0.4, 0.8)[0]
    assert ":x='(iw-ow)*0.3',scale=1080:1920" in layout(argparse.Namespace(layout="crop"), 0.3)[0]
    # cam border test: a 960x540 frame, static cam border at x=211 and y=164/306
    gx, gy = np.full((540, 959), 0.5), np.full((539, 960), 0.5)
    gx[164:306, 210], gy[163, :211], gy[305, :211] = 20, 40, 40
    assert cam_edges(gx, gy, (0.08, 0.45, 0.07), (0, 0.4, 0.17, 0.22)) == (0, 0.304, 0.22, 0.263)
    cam = [(i, 0.85, 0.12, 0.08) for i in range(12)] + [(i, 0.5, 0.5, 0.1) for i in (3, 9)]  # still cam + 2 game faces
    x, y, w, h = facecam_box(cam, 24, 16 / 9, 1080 / 768)
    assert abs(x + w / 2 - 0.85) < 0.01 and y == 0 and abs(w - 0.229) < 0.01 and 0 < h <= 1
    assert facecam_box([(i, 0.5, 0.5, 0.1) for i in (1, 5, 9)], 24, 16 / 9, 1.4) is None  # cutscene faces only
    assert facecam_box([(i, 0.5, 0.4, 0.3) for i in range(24)], 24, 16 / 9, 1.4) is None  # talking head
    assert facecam_box([], 24, 16 / 9, 1.4) is None
    vf, top = stack_filter((0.7, 0, 0.3, 0.3), 0.4)
    assert top == 768 and "crop=iw*0.3:ih*0.3:iw*0.7:ih*0" in vf and "scale=1080:1152" in vf
    assert "60,60,1827,1" not in captions(words, 0, "h", 10)[0] and ",60,60,560,1" in captions(words, 0, "h", 10)[0]
    gap = [{"w": "setup.", "s": 10, "e": 11}, {"w": "then", "s": 14, "e": 15}, {"w": "punch", "s": 15.1, "e": 20}]
    segs = plan({"cold_open": {"start": 15.1, "end": 17}}, gap, 10, 20.25, 0.6)
    assert segs == [(5.0, 7.2), (0.0, 1.6), (3.4, 10.25)] and remap(segs, 5.5) == 2.2 + 1.6 + 2.1
    assert [w["w"] for w in remap_words(segs, gap, 10)] == ["punch", "setup.", "then", "punch"]
    g = ffmpeg_cmd("v.mp4", 10, segs, "null", [], [], [(0.5, 1)], [], "o.mp4", wm=("w.png", 540, 576, 380, 0.9))
    g = g[g.index("-filter_complex") + 1]
    assert "[0:v][0:a][1:v][1:a][2:v][2:a]concat=n=3:v=1:a=1[cv][ca]" in g and "[cv]null[base]" in g and "[ca]volume=0" in g
    assert "[3:v]scale=380:-1" in g and "[base][wm]overlay=x=540-w/2:y=576-h/2[wmd];[wmd]null[v0]" in g and "[4:a]volume" in g
    assert windows(600, 1500) == [(0.0, 600)] and windows(4000, 1500) == [(0.0, 1500), (1440.0, 2940.0), (2880.0, 4000)]
    m = merge_picks([[{"start": 0, "end": 30, "score": 5}, {"start": 40, "end": 70, "score": 9}],
                     [{"start": 60, "end": 90, "score": 8}, {"start": 100, "end": 130}]])
    assert [p["start"] for p in m] == [40, 0, 100]
    assert clock("4:26") == 266 and clock("1:02:03") == 3723 and clock("") is None and mmss(75.5) == "1:15.5"
    assert music_segments(10, 60, [14, 25, 31, 44, 52], 10, 20) == [(10, 25), (25, 44), (44, 60)]
    assert music_segments(0, 25, [], 10, 20) == [(0, 15), (15, 25)]
    g = ffmpeg_cmd("v.mp4", 0, [(0, 5), (6, 9)], "null", [], [], [], ["-c:a", "aac", "-b:a", "160k"], "o.mp4", audio=False)
    assert "-an" in g and "aac" not in g and "[ca]anullsink" in g[g.index("-filter_complex") + 1]
    assert "Hook,,0,0,0,,bbno$ x miku" in captions([], 0, "bbno$ x miku", 10, hook_caps=False)[0]
    print("selftest ok")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("sources", nargs="*", help="URLs or local video files")
    ap.add_argument("-n", type=int, default=5, help="clips per video")
    ap.add_argument("--model", help="OpenCode model, provider/model (see `opencode models`)")
    ap.add_argument("--whisper", default="small", help="model for finding moments in the whole video: tiny/base/small/medium/large-v3")
    ap.add_argument("--caption-model", default="large-v3-turbo",
                    help="model that re-transcribes only the picked clips for the captions ('off' to skip)")
    ap.add_argument("--context", help="who/what is in the video, e.g. 'Jasontheween playing GTA 6' "
                                      "(default: the video title or file name)")
    ap.add_argument("--gpu", action="store_true", help="run whisper on an NVIDIA GPU")
    ap.add_argument("--layout", choices=[*LAYOUTS, "stack"], default="crop",
                    help="crop | blur | stack (gaming: facecam on top, gameplay below; needs --facecam)")
    ap.add_argument("--facecam", type=lambda s: s if s == "auto" else tuple(float(v) for v in s.split(",")),
                    help="facecam box as fractions x,y,w,h (see --find-facecam), e.g. 0.7,0,0.3,0.3, "
                         "or 'auto' to detect it (falls back to blur if no facecam is found)")
    ap.add_argument("--frame", default="auto", help="horizontal crop: auto, auto-0.15 to bias left, "
                                                     "or 0-1 (0 = left edge, 0.5 = centre, 1 = right edge)")
    ap.add_argument("--split", type=float, default=0.4, help="share of the height for the facecam in stack layout")
    ap.add_argument("--find-facecam", action="store_true", help="save a gridded frame to locate the facecam, then stop")
    ap.add_argument("--loud", action="store_true", help="tell the AI where the audio peaks (hype/screams); good for gaming")
    ap.add_argument("--whole", action="store_true", help="source is already cut: one clip of the whole video "
                                                          "(AI still writes the hook and caption)")
    ap.add_argument("--pick-only", action="store_true", help="stop after picks.json so you can review it")
    ap.add_argument("--use-picks", action="store_true", help="render the saved picks.json, including its clip boundaries")
    ap.add_argument("--len", default="30-60", help="clip length range in seconds, e.g. 15-40")
    ap.add_argument("--brief", help="text file with the campaign's rules; steers picks and captions")
    ap.add_argument("--amd", action="store_true", help="encode on an AMD GPU (h264_amf)")
    ap.add_argument("--no-subs", action="store_true", help="skip word captions (source already has burned-in subtitles)")
    ap.add_argument("--hook-secs", type=float, default=8, help="how long the hook text stays on screen (0 = whole clip)")
    ap.add_argument("--sfx", nargs="?", const="sfx", help="folder of sound effects the AI may place (default: ./sfx)")
    ap.add_argument("--bleep", action="store_true", help="also bleep swear words in the audio")
    ap.add_argument("--no-censor", action="store_true", help="show swear words uncensored in text")
    ap.add_argument("--tighten", nargs="?", type=float, const=0.6, default=0,
                    help="shrink pauses longer than N seconds (default 0.6; double after sentence ends)")
    ap.add_argument("--cold-open", action="store_true", help="let the AI replay the best line first as a teaser")
    ap.add_argument("--caption-must", type=lambda s: [x.strip() for x in s.split(",") if x.strip()], default=[],
                    help='comma list that every post caption must contain, e.g. "Charlie Berens,tour,charlieberens.com"')
    ap.add_argument("--caption-ban", type=lambda s: [x.strip() for x in s.split(",") if x.strip()], default=[],
                    help='comma list that must NOT appear in captions/hooks, e.g. "Drake"')
    ap.add_argument("--watermark", help="PNG overlaid on every clip (campaign-required logos)")
    ap.add_argument("--graphic", action="append", default=[], help="Overlay an image or video, up to four")
    ap.add_argument("--key-graphic", action="append", type=lambda p: Path(p).resolve(), default=[],
                    help="Remove the green background from this overlay video")
    ap.add_argument("--graphic-position", choices=["auto", "above", "middle_left", "separator"], default="auto",
                    help="Overlay placement, including a dedicated separator between facecam and gameplay")
    ap.add_argument("--graphic-width", type=float, default=0, help="Target graphic width as a fraction of frame width (0 = automatic)")
    ap.add_argument("--lyrics", action="store_true", help="Transcribe and time lyrics from the source audio in music mode")
    ap.add_argument("--lyric-reference", help="Lyric text file to guide music transcription instead of displaying static lyric hooks")
    ap.add_argument("--wm-pos", type=lambda s: tuple(float(v) for v in s.split(",")), default=(0.5, 0.3),
                    help="watermark centre as fractions x,y of the frame (default 0.5,0.3)")
    ap.add_argument("--wm-width", type=float, default=0.35, help="watermark width as a fraction of the frame width")
    ap.add_argument("--wm-opacity", type=float, default=0.9)
    ap.add_argument("--res", type=int, default=1080, help="max download height (720 saves a lot of disk on long VODs)")
    ap.add_argument("--window", type=int, default=1500, help="seconds of transcript per AI call on long videos")
    ap.add_argument("--per-window", type=int, default=3, help="max picks per window on long videos")
    ap.add_argument("--top", type=int, default=0, help="render only the N best-scored picks (0 = all)")
    ap.add_argument("--music", help='music-video mode: time range of the video to use, e.g. "4:26-" or "0:00-3:10"')
    ap.add_argument("--hooks", help="music mode: text file, one on-screen line per line, rotated across clips")
    ap.add_argument("--captions", help="music mode: text file, one post caption per line, rotated across clips")
    ap.add_argument("--work", help="use this work folder instead of work\\<video name>")
    ap.add_argument("--no-emoji", action="store_true", help="skip emoji pops")
    ap.add_argument("--keep-audio", action="store_true",
                    help="music mode: keep the song in the clip (mute it in the app after attaching the official sound)")
    ap.add_argument("--no-caps", action="store_true", help="keep the hook text's own capitalisation (e.g. bbno$)")
    ap.add_argument("--capcut", action="store_true", help="also write _clean.mp4 + .srt for CapCut")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        return selftest()
    if not a.sources:
        ap.error("give at least one URL or file")
    if a.watermark:
        if not Path(a.watermark).is_file():
            ap.error(f"watermark not found: {a.watermark}")
        x, y = a.wm_pos
        if not (0.15 <= x <= 0.85 and 0.12 <= y <= 0.88):
            print("!! watermark is near the edge of the frame; many campaigns reject that")
    if len(a.graphic) > 4 or any(not Path(graphic).is_file() for graphic in a.graphic):
        ap.error("--graphic takes up to four existing image or video files")
    if not 0 <= a.graphic_width <= 0.5:
        ap.error("--graphic-width must be between 0 and 0.5")
    if any(path not in {Path(g).resolve() for g in a.graphic} or path.suffix.lower() not in GRAPHIC_VIDEO_EXT
           for path in a.key_graphic):
        ap.error("--key-graphic must name an uploaded video overlay")
    if a.layout == "stack" and not (a.facecam == "auto" or (a.facecam and len(a.facecam) == 4)):
        ap.error("--layout stack needs --facecam x,y,w,h or --facecam auto (see --find-facecam)")
    auto_cam = a.layout == "stack" and a.facecam == "auto"
    sfx_files = {}
    if a.sfx:
        d = Path(a.sfx)
        sfx_files = {f.stem.lower(): f.resolve() for f in d.iterdir() if f.suffix.lower() in AUDIO_EXT} if d.is_dir() else {}
        if not sfx_files:
            sys.exit(f"No sound effects found in {d.resolve()} (run get_sfx.py or drop .mp3/.wav files there)")
    sources = [f for s in a.sources for f in
               (sorted(glob.glob(s)) if not re.match(r"https?://", s) and glob.has_magic(s) else [s])]
    if not sources:
        ap.error("no files matched " + " ".join(a.sources))
    for src in sources:
        if not re.match(r"https?://", src) and not Path(src).exists():
            print(f"\n!! File not found: {Path(src).resolve()}\n   (check the path relative to the folder you're running from: {Path.cwd()})")
            continue
        work = Path(a.work) if a.work else Path("work") / slug(Path(src).stem if Path(src).exists() else src)
        work.mkdir(parents=True, exist_ok=True)
        print(f"\n=== {src}  ->  {work}")
        video = download(src, work, a.res)
        a.title = a.context or source_title(video, work)
        hint = a.title[:200]  # whisper spells names and game terms right when it has seen them
        if a.find_facecam:
            find_facecam(video, work)
            continue
        if a.music:
            words, picks = None, music_picks(video, work, a)
        else:
            words = transcribe(video, work, a.whisper, a.gpu, prompt=hint)
            loud = loud_moments(video, work) if a.loud else []
            dur = duration(video)
            # ponytail: anything up to 1.5x the max clip length is treated as already cut
            if a.use_picks:
                picks = json.loads((work / "picks.json").read_text(encoding="utf-8"))
            elif a.whole or dur <= 1.5 * int(a.len.split("-")[1]):
                print(f"already-cut clip ({dur:.0f}s): keeping all of it")
                picks = [whole_pick(whole_text(work, words, a, dur), dur)]
            elif not words:
                sys.exit(f"No speech found in {video}: nothing for the AI to pick moments from.")
            else:
                picks = pick(work, words, a, sorted(sfx_files), loud)
        if a.top:
            picks = picks[:a.top]
        if a.pick_only:
            print(f"Picks saved: {work / 'picks.json'} (edit, then re-run without --pick-only)")
            continue
        if a.music and a.lyrics and not a.no_subs:
            lyric_prompt = " ".join(lines_of(a.lyric_reference))[:650] or None
            words = refine_words(video, work, picks, [], a.caption_model if a.caption_model != "off" else a.whisper,
                                 a.gpu, lyric_prompt, lyrics=True)
        elif words and a.caption_model != "off":
            words = refine_words(video, work, picks, words, a.caption_model, a.gpu, hint)
        if auto_cam:
            a.facecam = detect_facecam(video, work, a.split)
            if not a.facecam and a.graphic_position == "separator" and (a.graphic or a.watermark):
                raise SystemExit("Could not find the facecam for the watermark separator. Set a manual facecam box in Jobs, then retry.")
            a.layout = "stack" if a.facecam else "blur"
            print(f"facecam: {a.facecam} -> stack" if a.facecam else "facecam: none found -> blur layout")
        if a.graphic_position == "separator" and a.layout != "stack" and (a.graphic or a.watermark):
            raise SystemExit("The watermark separator requires Stack layout and a valid facecam box.")
        render(video, work, picks, words, a, sfx_files)
    print("\nAll done. Review every clip before posting.")


if __name__ == "__main__":
    main()
