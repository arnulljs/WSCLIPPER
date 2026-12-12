#!/usr/bin/env python3
"""Clipper Studio: drop a long video + a campaign brief, approve clips, post once a day.

  python studio.py          ->  opens http://127.0.0.1:8765
  On Azure (see azure/): the same file runs the web page, and `--worker-once` runs one clipping job.

Flow: brief -> AI turns it into clipper settings (you can edit) -> clipper.py renders ->
you approve/reject (or autopilot approves) -> approved clips are scheduled one per day per platform, via Zernio
(2 accounts free), Blotato
(paid, auto-posts) or as a manual daily to-do list (free).
Everything lives in .\\studio\\ next to this file. Only listens on this computer.
"""
import hmac, json, os, queue, re, shutil, signal, subprocess, sys, tempfile, threading, time, urllib.error, urllib.parse, urllib.request, uuid, webbrowser
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from flask import Flask, abort, jsonify, request, send_from_directory

ROOT = Path(__file__).resolve().parent
DATA = Path(os.environ.get("STUDIO_DATA", ROOT / "studio"))
JOBS = DATA / "jobs"
SETTINGS = DATA / "settings.json"
LEDGER = DATA / "schedule.json"
BLOTATO = os.environ.get("BLOTATO_BASE", "https://backend.blotato.com/v2")
ZERNIO = os.environ.get("ZERNIO_BASE", "https://zernio.com/api/v1")
BUFFER = "https://api.buffer.com"
BUFFER_LOCK = threading.Lock()
PLATFORMS = ["tiktok", "instagram", "youtube"]
LOCK = threading.Lock()  # ponytail: one lock for all JSON files; fine for one user
TASKS = queue.Queue()
ACTIVE_CLIPS = set()
AZ_CONN = os.environ.get("AZURE_STORAGE_CONNECTION_STRING", "")  # set = running on Azure
AZ_SHARE, AZ_QUEUE = os.environ.get("AZURE_SHARE", "clipdata"), os.environ.get("AZURE_QUEUE", "clips")
GCP_JOB = os.environ.get("GCP_JOB", "")  # projects/<p>/locations/<r>/jobs/<name>: set = running on Google Cloud Run
GCS_BUCKET = os.environ.get("GCS_BUCKET", "")
CLOUD_JOB = bool(AZ_CONN or GCP_JOB)  # clipping runs as a separate cloud job, not in this process
PASSWORD = os.environ.get("STUDIO_PASSWORD", "")

DEFAULT_SETTINGS = {"model": "opencode/big-pickle", "amd": None, "top": 10, "post_time": "07:00", "post_time2": "",
                    "buffer_key": "", "buffer_channels": [], "buffer_media_base": "",
                    "r2_account_id": "", "r2_bucket": "", "r2_access_key": "", "r2_secret_key": "", "r2_public_base": "",
                    "poster": "zernio", "post_key": "", "accounts": {}, "tiktok_privacy": "PUBLIC_TO_EVERYONE",
                    "autopilot": False, "platform_tags": {"tiktok": "#fyp", "youtube": "#shorts", "instagram": "#reels"}}  # autopilot: brief -> clip -> approve -> schedule with no clicks
DEFAULT_CONFIG = {
    "campaign": "campaign", "content_type": "talk", "music_range": "", "clip_length": "15-45",
    "platforms": ["tiktok", "instagram"], "official_sound_required": False, "watermark_required": False,
    "caption_must": [], "caption_suffix": "", "caption_ban": [], "on_screen_lines": [], "caption_lines": [],
    "allow_sfx": False, "allow_emojis": True, "allow_subtitles": True, "cold_open": False, "tighten": 0, "hook_whole_clip": True,
    "music_lyrics": True, "lyric_reference": False, "music_keep_audio": False, "graphic_position": "above", "graphic_width": 0.0,
    "layout": "stack", "facecam": "", "frame": "auto", "whole": False, "sponsored": True, "picking_brief": "", "manual_steps": [], "audience": "",
}

BRIEF_PROMPT = """Read brief.txt in this folder. It is a campaign brief for posting short clips (TikTok/Reels/Shorts) of a long video.
Turn it into settings for an automatic clipping tool. Reply with ONLY one JSON object, no prose, no code fences:
{
 "campaign": "short-name-with-dashes",
 "content_type": "talk" | "music" | "gaming",      // music = clipping a music video; gaming = streamer gameplay with facecam; else talk
 "music_range": "",                                 // music only: part of the file allowed, like "4:26-" or "0:08-3:05"; "" = whole file
 "clip_length": "15-45",                            // seconds lo-hi; respect any minimum length; music ~12-20
 "platforms": ["tiktok","instagram"],               // only from tiktok/instagram/youtube, only where posts count for this campaign
 "official_sound_required": false,                  // true if an official platform sound must be attached / only official audio allowed
 "watermark_required": false,                       // true if a provided watermark/logo must be on every clip
 "graphic_position": "above",                       // "separator" for a required logo strip between facecam and gameplay; "above", "auto", or "middle_left" otherwise
 "graphic_width": 0.0,                               // requested fraction of total frame width; 0.333 for a one-third-wide watermark; 0 uses the default
 "caption_must": [],                                // short exact strings EVERY post caption must contain (e.g. "#ad", "#JoKoy", a URL). Only what the brief requires
 "caption_ban": [],                                 // names/words the brief forbids mentioning
 "on_screen_lines": [],                             // ONLY if the brief requires picking from approved on-screen lines: list them exactly. else []
 "lyric_reference": false,                         // true when on_screen_lines are song lyrics to sync to the original audio
 "music_keep_audio": false,                        // true when the exported clip must preserve performance audio, including when the official sound is muted in the app
 "caption_lines": [],                               // music only: 5 original post captions that meet every caption rule (accurate, no hype, required tags)
 "allow_sfx": false,                                // false if the brief bans added music/sounds/sfx or requires official audio only
 "allow_emojis": true,
 "cold_open": false,                                // true only if the brief encourages restructuring to put the best line first; false if it demands original context
 "tighten": 0,                                      // 0.6-0.8 if the brief asks to cut dead air / tight pacing; else 0
 "hook_whole_clip": true,                           // keep on-screen hook text up the whole clip
 "layout": "stack",                                 // stack (default) = finds the facecam and stacks it over the gameplay, else blur; crop ONLY for one person talking to camera with no gameplay; blur = several people or full-frame visuals
 "picking_brief": "",                               // concise bullet rules for choosing moments, writing the on-screen hook and the post caption. No payout/analytics admin
 "manual_steps": [],                                // things a human must still do: attach official sound, screen-record analytics, keep likes visible, submit links...
 "audience": ""                                     // one line on any country/tier audience requirement
}
"""


# ---------------------------------------------------------------- storage
def load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)  # atomic: a crash never leaves half a file


def settings():
    return {**DEFAULT_SETTINGS, **load(SETTINGS, {})}


def job_path(jid):
    if not re.fullmatch(r"[0-9a-f]{8}", jid):
        abort(404)
    return JOBS / jid


def get_job(jid):
    j = load(job_path(jid) / "job.json", None)
    if j is None:
        abort(404)
    return j


def put_job(j):
    save(JOBS / j["id"] / "job.json", j)


def update_job(jid, **kw):
    with LOCK:
        j = get_job(jid)
        j.update(kw)
        put_job(j)
        return j


# ---------------------------------------------------------------- AI: brief -> config
def last_json_obj(text, key):
    dec, found = json.JSONDecoder(), None
    for i, c in enumerate(text):
        if c == "{":
            try:
                v, _ = dec.raw_decode(text, i)
            except ValueError:
                continue
            if isinstance(v, dict) and key in v:
                found = v
    return found


def strip_comments(text):  # models sometimes echo the // comments from the template
    return re.sub(r'(?m)(^|[^:"\\])//[^\n]*', r"\1", text)


def clean_config(c):
    out = {**DEFAULT_CONFIG}
    for k, v in (c or {}).items():
        if k in out and (type(v) is type(out[k]) or (k == "tighten" and isinstance(v, (int, float)))):
            out[k] = v
    out["platforms"] = [p for p in out["platforms"] if p in PLATFORMS] or ["tiktok", "instagram"]
    out["campaign"] = re.sub(r"[^a-z0-9-]+", "-", out["campaign"].lower()).strip("-") or "campaign"
    if out["content_type"] not in ("talk", "music", "gaming"):
        out["content_type"] = "talk"
    if out["layout"] not in ("crop", "blur", "stack"):
        out["layout"] = "stack"
    if out["graphic_position"] not in ("auto", "above", "middle_left", "separator"):
        out["graphic_position"] = "above"
    width = (c or {}).get("graphic_width")
    if type(width) in (int, float) and 0 <= width <= 0.5:
        out["graphic_width"] = float(width)
    if not re.fullmatch(r"auto(?:[+-](?:0(?:\.\d+)?|1(?:\.0+)?))?|0(?:\.\d+)?|1(?:\.0+)?", out["frame"]):
        out["frame"] = "auto"
    if not re.fullmatch(r"\d+-\d+", out["clip_length"]):
        out["clip_length"] = "15-45"
    if out["official_sound_required"]:
        out["allow_sfx"] = False
    return out


def analyze(jid):
    d = JOBS / jid
    if not (d / "brief.txt").read_text(encoding="utf-8").strip():
        return configured(jid, no_brief_config(get_job(jid)), "No brief: posting the clip as-is (not marked as a paid partnership).")
    (d / "brief_prompt.txt").write_text(BRIEF_PROMPT, encoding="utf-8")
    exe, cfg = shutil.which("opencode"), None
    if exe:
        cmd = [exe, "run", "-m", settings()["model"], "Read brief_prompt.txt in this folder and follow it exactly."]
        for _ in range(2):
            try:
                r = subprocess.run(cmd, cwd=d, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                   timeout=600, env={**os.environ, "NO_COLOR": "1"})
                cfg = last_json_obj(strip_comments(r.stdout), "content_type")
            except subprocess.TimeoutExpired:
                pass
            if cfg:
                break
    note = "" if cfg else ("The AI couldn't read the brief (is OpenCode installed and logged in?). "
                           "Defaults are filled in: edit them below.")
    configured(jid, cfg and clean_config(cfg), note)


def no_brief_config(j):
    """No campaign: own clips, uploaded as they are."""
    s = settings()
    return {**DEFAULT_CONFIG, "campaign": re.sub(r"[^a-z0-9]+", "-", Path(j.get("name") or "clip").stem.lower())[:40].strip("-") or "clip",
            "content_type": "gaming", "layout": "stack",  # stack finds a facecam, or falls back to blur (nothing cut off)
            "platforms": [p for p in PLATFORMS if s["accounts"].get(p) or (p == "tiktok" and buffer_choices(s))]
                         or ["tiktok", "youtube"], "sponsored": False}


def configured(jid, cfg, note):
    """cfg None = the AI failed: defaults to edit by hand, and autopilot waits."""
    j = update_job(jid, config=cfg or clean_config(None), status="configured", note=note)
    d = JOBS / jid
    if cfg and settings()["autopilot"]:
        if j["config"]["watermark_required"] and not ((d / "watermark.png").exists() or j.get("graphics")):
            update_job(jid, note="Autopilot paused: this campaign needs its watermark or logo.")
        else:
            begin(jid)


# ---------------------------------------------------------------- clipping
def has_amf():
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=30)
        return "h264_amf" in r.stdout
    except (OSError, subprocess.TimeoutExpired):
        return False


def clipper_args(j, s):
    c, d = j["config"], JOBS / j["id"]
    args = [sys.executable, str(ROOT / "clipper.py"), j["source"], "--work", str(d / "work"),
            "--len", c["clip_length"], "--model", s["model"], "--top", str(s["top"])]
    if j.get("name") and not re.match(r"https?://", j["source"]):  # uploads: the original file name carries the title
        title = re.sub(r"[_ ]*\d{8,}[_ ]*", " ", Path(j["name"]).stem).strip()  # drop yt-dlp's [video id]
        args += ["--context", f"{title} ({c['campaign']})"]
    if s["amd"] if s["amd"] is not None else has_amf():
        args.append("--amd")
    if c["hook_whole_clip"]:
        args += ["--hook-secs", "0"]
    if not c["allow_emojis"]:
        args.append("--no-emoji")
    if j.get("revision_of"):
        args.append("--use-picks")
    if not c.get("allow_subtitles", True):
        args.append("--no-subs")
    if c["watermark_required"] and (d / "watermark.png").exists():
        args += ["--watermark", str(d / "watermark.png")]
    for graphic in j.get("graphics", []):
        path = str(d / "graphics" / graphic["file"])
        args += ["--graphic", path]
        if graphic.get("chromakey"):
            args += ["--key-graphic", path]
    args += ["--graphic-position", c.get("graphic_position", "above" if j.get("graphics") else "auto")]
    if c.get("graphic_width"):
        args += ["--graphic-width", str(c["graphic_width"])]
    if c["content_type"] == "music":
        (d / "hooks.txt").write_text("\n".join(c["on_screen_lines"]), encoding="utf-8")
        (d / "captions.txt").write_text("\n".join(c["caption_lines"]), encoding="utf-8")
        args += ["--music", c["music_range"] or "0-", "--no-caps", "--layout", c["layout"]]
        if c["layout"] == "stack":
            cam = c["facecam"] if re.fullmatch(r"[\d.]+,[\d.]+,[\d.]+,[\d.]+", c["facecam"]) else "auto"
            args += ["--facecam", cam]
        args += ["--frame", c.get("frame", "auto")]
        if c.get("music_lyrics", True):
            args.append("--lyrics")
        if c.get("music_keep_audio") or not c["official_sound_required"]:
            args.append("--keep-audio")
        if c.get("lyric_reference") and c["on_screen_lines"]:
            args += ["--lyric-reference", str(d / "hooks.txt")]
        elif c["on_screen_lines"]:
            args += ["--hooks", str(d / "hooks.txt")]
        if c["caption_lines"]:
            args += ["--captions", str(d / "captions.txt")]
        return args
    brief = c["picking_brief"]
    if c["on_screen_lines"]:
        brief += "\nThe on-screen hook MUST be one of these approved lines (small variations ok):\n" + \
                 "\n".join(f"- {l}" for l in c["on_screen_lines"])
    if brief.strip():
        (d / "picking_brief.txt").write_text(brief, encoding="utf-8")
        args += ["--brief", str(d / "picking_brief.txt")]
    if c["layout"] == "stack":  # no box typed in -> clipper finds the facecam (or falls back to blur)
        cam = c["facecam"] if re.fullmatch(r"[\d.]+,[\d.]+,[\d.]+,[\d.]+", c["facecam"]) else "auto"
        args += ["--layout", "stack", "--facecam", cam]
    else:
        args += ["--layout", c["layout"]]
    args += ["--frame", c.get("frame", "auto")]
    if c["whole"]:
        args.append("--whole")
    if c["tighten"]:
        args += ["--tighten", str(c["tighten"])]
    if c["cold_open"]:
        args.append("--cold-open")
    if c["content_type"] == "gaming":
        args.append("--loud")
    if c["allow_sfx"] and (ROOT / "sfx").is_dir():
        args += ["--sfx", str(ROOT / "sfx")]
    if c["caption_must"]:
        args += ["--caption-must", ",".join(c["caption_must"])]
    if c["caption_ban"]:
        args += ["--caption-ban", ",".join(c["caption_ban"])]
    return args


REVISION_SETTINGS = {"layout", "facecam", "frame", "allow_emojis", "allow_sfx", "allow_subtitles",
                     "music_lyrics", "lyric_reference", "music_keep_audio", "graphic_position", "graphic_width", "caption_suffix",
                     "cold_open", "tighten", "hook_whole_clip"}
REVISION_BRIEF_SETTINGS = {"campaign", "platforms", "sponsored", "official_sound_required", "watermark_required",
                           "caption_must", "caption_ban", "on_screen_lines", "caption_lines", "picking_brief",
                           "manual_steps", "audience", "clip_length", "music_range"}


class RevisionError(ValueError):
    pass


class ClippingCancelled(Exception):
    pass


def check_clipping(jid):
    if get_job(jid)["status"] != "clipping":
        raise ClippingCancelled()


def stop_clip_process(process):
    if os.name == "nt":
        result = subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True,
                                creationflags=subprocess.CREATE_NO_WINDOW, timeout=10)
        if result.returncode and process.poll() is None:
            raise RuntimeError("Windows could not stop the clipping process tree.")
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait(timeout=10)


def clipping_process(jid, args, timeout=None, capture_output=False, **kwargs):
    check_clipping(jid)
    if capture_output:
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if os.name != "nt":
        kwargs["start_new_session"] = True
    deadline = time.monotonic() + timeout if timeout else None
    with subprocess.Popen(args, **kwargs) as process:
        try:
            while True:
                check_clipping(jid)
                if deadline and time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(args, timeout)
                try:
                    out, err = process.communicate(timeout=0.5)
                    check_clipping(jid)
                    return subprocess.CompletedProcess(args, process.returncode, out, err)
                except subprocess.TimeoutExpired:
                    continue
        except (ClippingCancelled, subprocess.TimeoutExpired):
            stop_clip_process(process)
            raise


def prepare_revision(j, s, log):
    from clipper import duration, slug

    d = JOBS / j["id"]
    work = d / "work"
    if (work / "picks.json").is_file():
        return j
    parent = get_job(j["revision_of"])
    prior = revision_work(parent)
    picks = load(prior / "picks.json", [])
    if not picks:
        raise ValueError("The original job has no saved clip picks.")
    total = duration(j["source"])
    if total <= 0:
        raise ValueError("Could not read the original video.")
    work.mkdir(exist_ok=True)
    for name in ("transcript.txt", "words.json", "source.info.json", "facecam.json"):
        cached = prior / name
        if cached.is_file():
            shutil.copyfile(cached, work / name)
    if j["config"]["content_type"] != "music" and (
            j["config"]["whole"] or total <= 1.5 * int(j["config"]["clip_length"].split("-")[1])
    ) and not parent.get("revision_of") and not parent.get("imported_work"):
        from clipper import whole_pick
        picks = [whole_pick(picks, total)]
        picks[0]["end"] = total
    updated_brief = (d / "brief.txt").read_text(encoding="utf-8") if j.get("brief_changed") else None
    allowed = REVISION_SETTINGS | REVISION_BRIEF_SETTINGS if updated_brief is not None else REVISION_SETTINGS
    snapshot = {"request": j["adjustment"], "source_seconds": total, "settings": j["config"], "updated_brief": updated_brief,
                "picks": picks[:parent.get("render_top", s["top"]) or None], "clips": parent["clips"],
                "graphics": [g["name"] for g in j.get("graphics", [])]}
    save(work / "revision_input.json", snapshot)
    prompt = f"""Read revision_input.json and use transcript.txt if present. Revise the existing video edit according
to the request. Keep the original moments, order, captions and effects unless the request asks to change them.
If updated_brief is present, apply its explicit campaign requirements to the allowed settings and every retained clip.
Keep requirements that the updated brief and request leave in place. Graphics changes are already applied by Studio.
Use the current caption from clips for any retained clip whose caption was edited. Keep the campaign's required
caption terms, watermark, audio rules and other requirements. Output JSON only with these keys:
{{"picks": [{{"start": 0, "end": 15, "hook": "on-screen headline", "caption": "social caption"}}],
  "settings": {{}}, "summary": "what changed"}}
Return the full revised picks array for clip changes, or null to keep the current picks and rerender
with the requested settings, including when those settings are already saved. All start/end times are absolute seconds.
Copy applicable fields (emojis, sfx, cold_open, score, song_at) from existing picks when keeping them.
Remove whole from a pick when changing its start/end. Only return necessary setting changes.
Supported settings: {", ".join(sorted(allowed))}. layout is crop, blur or stack. In stack layout,
frame controls the bottom gameplay crop while facecam controls the top crop. Keep layout as stack when adjusting
only the bottom. Set frame to "auto-0.15" to show more of the left side relative to automatic framing, or
"auto+0.15" to show more of the right. For a fixed crop, "0" is left, "0.5" is center, "1" is right.
For "shift more to the left", decrease the existing frame value or its automatic offset by about 0.15.
For audio-synced song lyrics set music_lyrics and allow_subtitles to true. The renderer transcribes the
original audio and measures word timing, so these changes do not require transcript.txt or edits to picks.
Set music_keep_audio to true when the video must retain its original sound. This works even when
official_sound_required is true. Muting the official sound in the posting app does not mute the rendered video.
For hashtags that must appear at the very end, set caption_suffix to the required hashtags in order.
Set lyric_reference to true when the existing on_screen_lines are the song's lyrics. The renderer then
uses those lines as transcription reference and omits the old static lyric hook.
For fixed logos above the video set graphic_position to "above". This uses a separate, consistent header
above the footage, outside the picture, without changing layout or clip cuts. Use "auto" only if the
user asks for per-clip placement. In stack layout use "separator" to place the logo in a dedicated strip
between facecam and gameplay when it must stay off both panels. Use "middle_left" for a watermark inside the footage away from corners,
captions and the right-side buttons. graphic_width is a fraction of the full frame width, 0 for default,
0.333 for one-third, up to 0.5. Return null picks for rendering-only changes. tighten is seconds
between 0 and 3 (0 disables). If an edit cannot be represented, say so in the summary. If none of the requested
changes can be represented, return an empty picks array and say why in the summary.
"""
    if j["adjustment"]:
        (work / "revision_prompt.txt").write_text(prompt, encoding="utf-8")
        exe = shutil.which("opencode")
        if not exe:
            raise ValueError("OpenCode is required to revise a job.")
        log.write("Asking OpenCode to revise the saved picks and editing settings.\n")
        log.flush()
        response = clipping_process(j["id"], [exe, "run", "-m", s["model"], "Read revision_prompt.txt and follow it exactly."],
                                    cwd=work, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                    timeout=900, env={**os.environ, "NO_COLOR": "1"})
        log.write(response.stderr)
        result = last_json_obj(response.stdout, "picks") or {}
    else:
        captions = {clip_["file"]: clip_.get("caption", "") for clip_ in parent["clips"]}
        revised_picks = []
        for i, pick in enumerate(snapshot["picks"], 1):
            name = f"{i:02}_{slug(pick.get('hook', ''), tail=False)}.mp4"
            revised_picks.append({**pick, "caption": captions.get(name, pick.get("caption", ""))})
        result = {"picks": revised_picks, "summary": "Updated the overlays and kept the existing edit."}
    revised = result.get("picks")
    if "picks" in result and revised is None and isinstance(result.get("settings"), dict):
        revised = snapshot["picks"]
    if not isinstance(revised, list) or not revised:
        summary = result.get("summary")
        raise RevisionError(str(summary or "OpenCode did not return usable revised clips.")[:500])
    original_ranges = {(p.get("start"), p.get("end")): bool(p.get("whole")) for p in picks}
    for pick in revised:
        if (not isinstance(pick, dict) or type(pick.get("start")) not in (int, float)
                or type(pick.get("end")) not in (int, float) or not 0 <= pick["start"] < pick["end"] <= total
                or not isinstance(pick.get("hook"), str) or not isinstance(pick.get("caption"), str)):
            raise ValueError("OpenCode returned an invalid clip range, hook, or caption.")
        # Keep the renderer's existing cut for retained moments and honor explicit new cuts.
        pick["whole"] = original_ranges.get((pick["start"], pick["end"]), True)
        for field in ("emojis", "sfx"):
            if field in pick and (not isinstance(pick[field], list) or
                                  any(not isinstance(item, dict) for item in pick[field])):
                raise ValueError(f"OpenCode returned invalid {field} for a clip.")
    proposed = result.get("settings")
    changes = {k: v for k, v in proposed.items() if k in allowed} if isinstance(proposed, dict) else {}
    if type(changes.get("frame")) in (int, float):
        changes["frame"] = str(changes["frame"])
    if "tighten" in changes and (type(changes["tighten"]) not in (int, float) or not 0 <= changes["tighten"] <= 3):
        del changes["tighten"]
    config = clean_config({**j["config"], **changes})
    if config["watermark_required"] and not (j.get("graphics") or (d / "watermark.png").is_file()):
        raise RevisionError("The updated campaign requires a logo or watermark. Add one in the revision form.")
    if config["content_type"] == "music":
        from clipper import clock
        start, end = (config["music_range"] + "-").split("-")[:2]
        lo, hi = clock(start) or 0, clock(end) or total
        if any(p["start"] < lo or p["end"] > hi for p in revised):
            raise ValueError("A revision moved a clip outside the campaign's allowed music range.")
        for pick in revised:
            pick["song_at"] = round(pick["start"] - lo, 1)
        original = parent["config"]
        if ((prior / "lyrics").is_dir() and revision_source(parent) == Path(j["source"])
                and config.get("lyric_reference") == original.get("lyric_reference")
                and config.get("on_screen_lines") == original.get("on_screen_lines")):
            shutil.copytree(prior / "lyrics", work / "lyrics", dirs_exist_ok=True)
    j = update_job(j["id"], config=config, revision_summary=str(result.get("summary") or "")[:500])
    save(work / "picks.json", revised)
    return j


def clip(jid):
    check_clipping(jid)
    j, d = get_job(jid), JOBS / jid
    s = settings()
    with open(d / "log.txt", "w", encoding="utf-8") as log:
        if j.get("revision_of"):
            try:
                j = prepare_revision(j, s, log)
            except (ValueError, subprocess.TimeoutExpired) as ex:
                note = str(ex) if not isinstance(ex, subprocess.TimeoutExpired) else "OpenCode timed out. Retry the revision."
                with LOCK:
                    current = get_job(jid)
                    if current["status"] != "clipping":
                        raise ClippingCancelled()
                    current.update(status="failed", note=f"Revision could not be applied: {note}")
                    put_job(current)
                return
            s = {**s, "top": 0}
        args = clipper_args(j, s)
        log.write("> " + " ".join(args) + "\n\n")
        log.flush()
        r = clipping_process(jid, args, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                             env={**os.environ, "PYTHONUNBUFFERED": "1"})
    lines = (d / "work" / "clips" / "clips.jsonl")
    clips = [json.loads(l) for l in lines.read_text(encoding="utf-8").splitlines() if l.strip()] if lines.exists() else []
    with LOCK:
        j = get_job(jid)
        if j["status"] != "clipping":
            raise ClippingCancelled()
        old = {c["file"]: c for c in j.get("clips", [])}
        j["clips"] = [{**c, "state": old.get(c["file"], {}).get("state", "pending")} for c in clips]
        j["render_top"] = s["top"]
        j["status"] = "review" if clips else "failed"
        j["note"] = "" if clips else f"Clipping failed (exit code {r.returncode}). See the log."
        put_job(j)
    if settings()["autopilot"] and not j.get("revision_of"):
        for c in clips:  # a missing required tag or an AI-less fallback caption waits for a human
            if not c.get("needs_review"):
                decide(jid, c["file"], "approve")


def begin(jid, config=None):
    with LOCK:
        job = get_job(jid)
        if job["status"] in ("clipping", "cancelling"):
            raise ValueError("Clipping is already active for this job.")
        put_job({**job, "config": config if config is not None else job["config"], "status": "clipping", "note": ""})
    try:
        enqueue("clip", jid)
    except Exception:
        with LOCK:
            current = get_job(jid)
            if current["status"] in ("clipping", "cancelling"):
                if current["status"] == "cancelling":
                    job.update(status="cancelled", note="Clipping cancelled.")
                put_job(job)
        raise


def gcp(method, url, body=None, headers=None):
    """Google API call as this Cloud Run service's own account (token from the metadata server). -> (headers, json)"""
    tok = json.loads(urllib.request.urlopen(urllib.request.Request(
        "http://metadata.google.internal/computeMetadata/v1/instance/service-account/token",
        headers={"Metadata-Flavor": "Google"}), timeout=10).read())["access_token"]
    req = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.headers, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Google {e.code}: {e.read().decode(errors='replace')[:300]}")


def enqueue(kind, jid):
    if kind == "clip" and AZ_CONN:
        from azure.storage.queue import QueueClient
        QueueClient.from_connection_string(AZ_CONN, AZ_QUEUE).send_message(jid)
    elif kind == "clip" and GCP_JOB:  # one Cloud Run job execution per video; it exits when the clips are done
        gcp("POST", f"https://run.googleapis.com/v2/{GCP_JOB}:run",
            {"overrides": {"containerOverrides": [{"args": ["--clip-job", jid]}]}})
    else:
        TASKS.put((kind, jid))


def worker_once():
    """Azure job entry: take one clipping request off the queue, run it, exit."""
    from azure.storage.queue import QueueClient
    q = QueueClient.from_connection_string(AZ_CONN, AZ_QUEUE)
    msg = q.receive_message(visibility_timeout=60)
    if not msg:
        return print("queue empty")
    q.delete_message(msg)  # at most once: a crash shows as a stuck job you restart, not an endless retry loop
    run_clip(msg.content)


def run_clip(jid):
    """Cloud job entry (Azure queue or Google Cloud Run job): clip one video, record any crash on the job."""
    with LOCK:
        if jid in ACTIVE_CLIPS:
            return
        ACTIVE_CLIPS.add(jid)
    print("clipping job", jid)
    try:
        clip(jid)
    except ClippingCancelled:
        with LOCK:
            j = get_job(jid)
            if j["status"] == "cancelling":
                j.update(status="cancelled", note="Clipping cancelled. Start again to reuse completed work.")
                put_job(j)
    except Exception as e:
        update_job(jid, status="failed", note=f"clip crashed: {e}")
    finally:
        with LOCK:
            ACTIVE_CLIPS.discard(jid)


def worker():
    while True:
        kind, jid = TASKS.get()
        try:
            (analyze if kind == "analyze" else run_clip)(jid)
        except Exception as e:  # keep the worker alive; show the error on the job
            update_job(jid, status="failed", note=f"{kind} crashed: {e}")


# ---------------------------------------------------------------- posting: Blotato (paid) or Zernio (2 accounts free)
def bl(method, path, body=None, extra=None, provider=None):
    s = settings()
    provider = provider or s["poster"]
    if provider != s["poster"]:
        raise ValueError(f"Restore the {provider} provider and its key to manage this post.")
    zr = provider == "zernio"
    auth = {"Authorization": "Bearer " + s["post_key"]} if zr else {"blotato-api-key": s["post_key"]}
    req = urllib.request.Request((ZERNIO if zr else BLOTATO) + path, method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={**auth, **(extra or {}), "Content-Type": "application/json",
                                          "User-Agent": "clipper-studio"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{s['poster']} {e.code}: {e.read().decode(errors='replace')[:300]}")


def bl_upload(file):
    if settings()["poster"] == "zernio":
        up = bl("POST", "/media/presign", {"filename": file.name, "contentType": "video/mp4", "size": file.stat().st_size})
    else:
        up = bl("POST", "/media/uploads", {"filename": file.name})
    with open(file, "rb") as f:
        req = urllib.request.Request(up.get("uploadUrl") or up["presignedUrl"], data=f, method="PUT",
                                     headers={"Content-Length": str(file.stat().st_size), "Content-Type": "video/mp4"})
        urllib.request.urlopen(req, timeout=600).close()
    return up["publicUrl"]


def caption_for(platform, caption, s, suffix=""):
    """The clip's caption plus this platform's own tags (Settings), skipping any it already has."""
    ending = re.findall(r"#\w+", suffix)
    ending_tags = {tag.casefold() for tag in ending}
    have = {t.lower() for t in re.findall(r"#\w+", caption)} | ending_tags
    extra = [t for t in re.findall(r"#\w+", s["platform_tags"].get(platform, "")) if t.lower() not in have]
    if ending:
        caption = re.sub(r"\s*#\w+", lambda m: "" if m[0].strip().casefold() in ending_tags else m[0], caption)
    return " ".join(filter(None, [caption.strip(), *extra, *ending]))


def yt_title(clip_):
    return re.sub(r"[<>]", "", clip_["hook"] or clip_["caption"])[:95] or "clip"


def zernio_post(platform, acct, cfg, clip_, s, media, when):
    p = {"platform": platform, "accountId": acct}
    body = {"content": caption_for(platform, clip_["caption"], s, cfg.get("caption_suffix", "")), "mediaItems": [{"type": "video", "url": media}], "platforms": [p],
            "scheduledFor": when}
    if platform == "tiktok":
        body["tiktokSettings"] = {"privacy_level": s["tiktok_privacy"], "allow_comment": True, "allow_duet": True,
                                  "allow_stitch": True, "content_preview_confirmed": True, "express_consent_given": True,
                                  "commercialContentType": "brand_content" if cfg.get("sponsored", True) else "none",  # campaign = paid partnership
                                  "draft": cfg["official_sound_required"]}  # add the official sound in the app
    elif platform == "youtube":
        p["platformSpecificData"] = {"title": yt_title(clip_), "visibility": "public", "madeForKids": False}
    return body  # instagram: a single video is posted as a Reel


def target(platform, cfg, clip_, s):
    if platform == "tiktok":
        return {"targetType": "tiktok", "privacyLevel": s["tiktok_privacy"], "disabledComments": False,
                "disabledDuet": False, "disabledStitch": False, "isYourBrand": False, "isAiGenerated": False,
                # paid campaign clips are promotions of someone else's brand -> disclose as branded content
                "isBrandedContent": cfg.get("sponsored", True),
                # official sound can't be attached by API: land it in TikTok drafts, add the sound in the app
                "isDraft": cfg["official_sound_required"]}
    if platform == "instagram":
        return {"targetType": "instagram", "mediaType": "reel", "shareToFeed": True}
    return {"targetType": "youtube", "title": yt_title(clip_), "privacyStatus": "public",
            "shouldNotifySubscribers": False, "isMadeForKids": False}


# ---------------------------------------------------------------- daily schedule
def buffer_api(query, variables=None):
    key = settings()["buffer_key"]
    if not key:
        raise ValueError("Save a Buffer API key first.")
    req = urllib.request.Request(BUFFER, data=json.dumps({"query": query, "variables": variables or {}}).encode(),
                                 headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=45) as response:
        try:
            result = json.load(response)
        except ValueError as ex:
            raise RuntimeError("Buffer returned an unreadable response.") from ex
    if result.get("errors"):
        raise ValueError(result["errors"][0]["message"])
    return result["data"]


class BufferQueueFull(ValueError):
    pass


def buffer_post_action(action, input_type, payload):
    result = buffer_api(
        f"mutation ($input: {input_type}!) {{ {action}(input: $input) {{ "
        "__typename ... on PostActionSuccess { post { id } } ... on MutationError { message } } }",
        {"input": payload})[action]
    if result.get("__typename") == "LimitReachedError":
        raise BufferQueueFull(result.get("message") or "Buffer queue limit reached.")
    if not result.get("post"):
        raise ValueError(result.get("message") or "Buffer returned no post ID.")
    return result["post"]["id"]


def buffer_choices(s):
    return [c for c in s["buffer_channels"] if c["id"]] if s["buffer_key"] else []


def buffer_slot(ledger, channels, s, now=None):
    # Group by day, then channel, then time. Advance the starting channel each day.
    now = now or datetime.now().astimezone()
    rows = [e for e in ledger if e.get("provider") == "buffer"]
    candidates = []
    for index, channel in enumerate(channels):
        own = [e for e in rows if e["account_id"] == channel["id"]]
        slot = next_free(own, "tiktok", s, now)
        candidates.append((slot, index, channel))
    first_day = min(slot.date() for slot, _, _ in candidates)
    anchor = min((date.fromisoformat(e.get("rotation_day", e["when"][:10])) for e in rows), default=first_day)
    slot, _, channel = min(candidates, key=lambda c: (
        c[0].date(), (c[1] - (c[0].date() - anchor).days) % len(channels), c[0]))
    return slot, channel, anchor


def buffer_media_token(jid, file, expires, key):
    return hmac.new(key.encode(), json.dumps([jid, file, expires]).encode(), "sha256").hexdigest()


R2_SETTINGS = ("r2_account_id", "r2_bucket", "r2_access_key", "r2_secret_key", "r2_public_base")


def r2_enabled(s):
    return all(s.get(k) for k in R2_SETTINGS)


def r2_upload(entry, s):
    try:
        import boto3
        from botocore.config import Config
    except ImportError as ex:
        raise ValueError("Install the updated Clipper requirements to enable R2.") from ex
    clip = JOBS / entry["job"] / "work" / "clips" / entry["file"]
    if not clip.is_file():
        raise ValueError("The original rendered MP4 is missing.")
    key = f"clipper/{entry['job']}/{entry['id']}/{clip.name}"
    client = boto3.client("s3", endpoint_url=f"https://{s['r2_account_id']}.r2.cloudflarestorage.com",
                          region_name="auto", aws_access_key_id=s["r2_access_key"],
                          aws_secret_access_key=s["r2_secret_key"],
                          config=Config(signature_version="s3v4", connect_timeout=10, read_timeout=45,
                                        retries={"max_attempts": 2}))
    client.upload_file(str(clip), s["r2_bucket"], key, ExtraArgs={"ContentType": "video/mp4"})
    url = s["r2_public_base"].rstrip("/") + "/" + urllib.parse.quote(key, safe="/")
    request_ = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "Clipper-Studio/1.0"})
    with urllib.request.urlopen(request_, timeout=20) as response:
        if response.headers.get_content_type() != "video/mp4" or response.headers.get("Content-Length") != str(clip.stat().st_size):
            raise ValueError("R2 public URL did not return the uploaded MP4. Check the bucket's public domain.")
    return url


def buffer_assets(entry, s):
    due = datetime.fromisoformat(entry["when"]).astimezone(timezone.utc).isoformat()
    if entry.get("r2_media_url"):
        return [{"video": {"url": entry["r2_media_url"]}}], due
    if r2_enabled(s):
        try:
            entry["r2_media_url"] = r2_upload(entry, s)
        except Exception as ex:
            raise ValueError(f"R2 media upload or public URL check failed: {ex}") from ex
        return [{"video": {"url": entry["r2_media_url"]}}], due
    base = s["buffer_media_base"].rstrip("/")
    if urllib.parse.urlsplit(base).scheme != "https" or not urllib.parse.urlsplit(base).hostname:
        raise ValueError("Set the public HTTPS Studio media URL in Settings.")
    expires = int(datetime.fromisoformat(entry["when"]).timestamp()) + 86400
    token = buffer_media_token(entry["job"], entry["file"], expires, s["buffer_key"])
    url = (f"{base}/buffer-media/{entry['job']}/{urllib.parse.quote(entry['file'], safe='')}"
           f"?expires={expires}&token={token}")
    return [{"video": {"url": url}}], due


def buffer_submit(entry, s):
    assets, due = buffer_assets(entry, s)
    return buffer_post_action("createPost", "CreatePostInput", {
        "channelId": entry["account_id"], "text": entry["caption"], "mode": "customScheduled",
        "schedulingType": "automatic", "dueAt": due, "assets": assets,
    })


def drain_buffer():
    if not BUFFER_LOCK.acquire(blocking=False):
        return
    try:
        s = settings()
        if not s["buffer_key"]:
            return
        with LOCK:
            rows = sorted(load(LEDGER, []), key=lambda e: e["when"])
        blocked = set()
        for e in rows:
            if e.get("provider") != "buffer" or e["status"] != "waiting":
                continue
            if e["account_id"] in blocked:
                continue
            with LOCK:
                ledger = load(LEDGER, [])
                current = next((row for row in ledger if row["id"] == e["id"]), None)
                if not current or current["status"] != "waiting":
                    continue
                active = sum(row.get("provider") == "buffer" and row.get("account_id") == current["account_id"]
                             and row["status"] in ("scheduled", "submitting", "uncertain") for row in ledger)
                if active >= 10:
                    continue
                now = datetime.now().astimezone()
                if datetime.fromisoformat(current["when"]) <= now + timedelta(minutes=1):
                    own = [row for row in ledger if row.get("provider") == "buffer"
                           and row.get("account_id") == current["account_id"] and row["id"] != current["id"]]
                    current["when"] = next_free(own, "tiktok", s, now).isoformat(timespec="minutes")
                current["status"] = "submitting"
                save(LEDGER, ledger)
            try:
                current.update(status="scheduled", submission=buffer_submit(current, s), error="")
            except BufferQueueFull as ex:
                current.update(status="waiting", error=str(ex))
                blocked.add(current["account_id"])
            except urllib.error.HTTPError as ex:
                if ex.code in (400, 401, 403, 404, 422):
                    current.update(status="failed", error=f"Buffer rejected the request (HTTP {ex.code}).")
                elif ex.code == 429:
                    current.update(status="waiting", error="Buffer rate limit reached.")
                    blocked.add(current["account_id"])
                else:
                    current.update(status="uncertain", error=f"Check Buffer before retrying (HTTP {ex.code}).")
            except ValueError as ex:
                current.update(status="failed", error=str(ex))
            except Exception as ex:
                current.update(status="uncertain", error=f"Check Buffer for this post before retrying. {ex}")
            with LOCK:
                save(LEDGER, [current if row["id"] == current["id"] else row for row in load(LEDGER, [])])
    finally:
        BUFFER_LOCK.release()


def migrate_buffer_media():
    s = settings()
    if not r2_enabled(s) or not s["buffer_key"] or not BUFFER_LOCK.acquire(blocking=False):
        return
    try:
        for row in load(LEDGER, []):
            if (row.get("provider") != "buffer" or row["status"] != "scheduled" or not row.get("submission")
                    or row.get("r2_media_url")):
                continue
            due = datetime.fromisoformat(row["when"])
            if due <= datetime.now(timezone.utc) + timedelta(minutes=2):
                continue
            try:
                url = r2_upload(row, s)
                if due <= datetime.now(timezone.utc) + timedelta(minutes=2):
                    continue
                buffer_post_action("editPost", "EditPostInput", {"id": row["submission"],
                                   "assets": [{"video": {"url": url}}]})
                update = {"r2_media_url": url, "migration_error": ""}
            except Exception as ex:
                update = {"migration_error": f"R2 migration pending: {ex}"}
            with LOCK:
                ledger = load(LEDGER, [])
                for current in ledger:
                    if current["id"] == row["id"] and current["submission"] == row["submission"]:
                        current.update(update)
                        save(LEDGER, ledger)
                        break
    finally:
        BUFFER_LOCK.release()


def schedule_buffer(jid, clip_, s, channel_id="", caption=None):
    channels = buffer_choices(s)
    if channel_id:
        channels = [c for c in channels if c["id"] == channel_id]
    if not channels:
        raise ValueError("Select a configured Buffer TikTok channel.")
    with LOCK:
        ledger = load(LEDGER, [])
        existing = next((e for e in ledger if e.get("provider") == "buffer" and e["job"] == jid
                         and e["file"] == clip_["file"] and e["status"] != "failed"), None)
        if existing:
            return existing
        when, channel, anchor = buffer_slot(ledger, channels, s)
        entry = {"id": uuid.uuid4().hex[:8], "job": jid, "campaign": get_job(jid)["config"]["campaign"],
                 "file": clip_["file"], "platform": "tiktok", "provider": "buffer",
                 "account_id": channel["id"], "account_name": channel["name"], "when": when.isoformat(timespec="minutes"),
                 "rotation_day": anchor.isoformat(),
                 "caption": caption if caption is not None else caption_for("tiktok", clip_["caption"], s),
                 "status": "waiting", "url": "", "error": "", "submission": ""}
        ledger.append(entry)
        save(LEDGER, ledger)
    drain_buffer()
    return next((e for e in load(LEDGER, []) if e["id"] == entry["id"]), entry)


def uses_buffer(cfg, s):
    return ("tiktok" in cfg["platforms"] and bool(buffer_choices(s))
            and not cfg.get("official_sound_required") and not cfg.get("sponsored", True))


def next_free(ledger, platform, s, now=None):
    """Earliest free slot for this platform: each day has 1 or 2 post times (post_time, post_time2), filled in order."""
    now = now or datetime.now().astimezone()
    times = sorted({t for t in (s["post_time"], s.get("post_time2") or "") if t})
    used = [e["when"][:16] for e in ledger if e["platform"] == platform and e["status"] != "failed"]
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    while True:
        d = day.strftime("%Y-%m-%d")
        if sum(u.startswith(d) for u in used) < len(times):  # a day holds as many posts as it has times
            for t in times:
                slot = day.replace(hour=int(t[:2]), minute=int(t[3:5]))
                if slot > now + timedelta(minutes=10) and slot.strftime("%Y-%m-%dT%H:%M") not in used:
                    return slot
        day += timedelta(days=1)


def post_targets(cfg, s):
    """Auto-posting: every connected account. Manual mode: the platforms the brief named (your to-do list)."""
    connected = [p for p in PLATFORMS if s["accounts"].get(p)]
    targets = connected if s["post_key"] and connected else cfg["platforms"]
    return list(dict.fromkeys([*targets, "tiktok"])) if uses_buffer(cfg, s) else targets


def schedule_clip(jid, clip_, platforms=None, captions=None, buffer_channel="", legacy_entry=None):
    """Each platform takes its next free day at the post time. captions: {platform: final text} skips adding tags."""
    s, j = settings(), get_job(jid)
    cfg, f = clip_post_config(j, clip_), JOBS / jid / "work" / "clips" / clip_["file"]
    auto, media = bool(s["post_key"]), None
    out = []
    for platform in platforms or post_targets(cfg, s):
        supplied = (captions or {}).get(platform)
        post_s = {**s, "platform_tags": {}} if supplied else s
        text = caption_for(platform, supplied or clip_["caption"], post_s, cfg.get("caption_suffix", ""))
        if platform == "tiktok" and not legacy_entry and uses_buffer(cfg, s):
            out.append(schedule_buffer(jid, clip_, s, buffer_channel, text))
            continue
        acct = (legacy_entry or {}).get("account_id") or s["accounts"].get(platform)
        if auto and not acct:
            continue  # auto-posting with no account connected there: skip it, no manual to-do row
        with LOCK:
            ledger = load(LEDGER, [])
            when = next_free([row for row in ledger if row.get("provider") != "buffer"], platform, s)
            e = {"id": uuid.uuid4().hex[:8], "job": jid, "campaign": cfg["campaign"], "file": clip_["file"],
                 "platform": platform, "when": when.isoformat(timespec="minutes"), "caption": text,
                 "status": "manual", "url": "", "error": "", "submission": "",
                 "provider": s["poster"], "account_id": acct or ""}
            ledger.append(e)
            save(LEDGER, ledger)
        # Instagram can't take an official sound through the API: that one stays a manual post
        if auto and acct and not (platform == "instagram" and cfg["official_sound_required"]):
            try:
                media = media or bl_upload(f)
                utc = when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
                if s["poster"] == "zernio":
                    r = bl("POST", "/posts", zernio_post(platform, acct, cfg, {**clip_, "caption": text}, post_s, media, utc),
                           {"Idempotency-Key": e["id"]})
                    sub = r.get("post", {}).get("_id", "")
                else:
                    r = bl("POST", "/posts", {"post": {"accountId": acct,
                                                       "content": {"text": text, "mediaUrls": [media], "platform": platform},
                                                       "target": target(platform, cfg, clip_, s)},
                                              "scheduledTime": utc})
                    sub = r.get("postSubmissionId", "")
                e.update(status="scheduled", submission=sub)
            except Exception as ex:
                e.update(status="failed", error=str(ex))
            with LOCK:
                ledger = load(LEDGER, [])
                save(LEDGER, [e if x["id"] == e["id"] else x for x in ledger])
        out.append(e)
    return out


def refresh_buffer():
    if not settings()["buffer_key"]:
        return
    for e in load(LEDGER, []):
        if e.get("provider") != "buffer" or e["status"] != "scheduled" or not e["submission"]:
            continue
        if datetime.fromisoformat(e["when"]) > datetime.now(timezone.utc):
            continue
        try:
            post = buffer_api("query ($id: PostId!) { post(input: {id: $id}) { status externalLink } }",
                              {"id": e["submission"]})["post"]
            status = {"sent": "published", "error": "failed"}.get((post or {}).get("status"))
            if not status:
                continue
            with LOCK:
                rows = load(LEDGER, [])
                for row in rows:
                    if row["id"] == e["id"] and row["submission"] == e["submission"] and row["status"] == "scheduled":
                        row.update(status=status, url=post.get("externalLink") or "",
                                   error="Buffer could not publish this post." if status == "failed" else "")
                        save(LEDGER, rows)
                        break
        except (OSError, ValueError, RuntimeError) as ex:
            print("Buffer status refresh failed:", ex)


def buffer_worker():
    while True:
        try:
            refresh_buffer()
            drain_buffer()
            migrate_buffer_media()
        except Exception as ex:
            print("Buffer queue check failed:", ex)
        time.sleep(60)


def refresh_statuses():
    s = settings()
    if not s["post_key"]:
        return
    with LOCK:
        ledger = load(LEDGER, [])
    ledger = [e for e in ledger if e.get("provider") != "buffer"]
    for e in ledger:
        if e["status"] == "scheduled" and e["submission"]:
            try:
                r = bl("GET", f"/posts/{e['submission']}", provider=e.get("provider"))
            except Exception as ex:
                e["error"] = str(ex)
                continue
            if "post" in r:  # zernio
                p = r["post"]
                pl = (p.get("platforms") or [{}])[0]
                st = {"partial": "failed"}.get(p.get("status"), p.get("status"))
                r = {"status": st, "publicUrl": pl.get("platformPostUrl", ""),
                     "errorMessage": str(pl.get("error") or pl.get("errorMessage") or "")}
            st = r.get("status")
            if st in ("published", "failed"):
                e.update(status=st, url=r.get("publicUrl", ""), error=r.get("errorMessage", ""))
    with LOCK:
        cur = {x["id"]: x for x in load(LEDGER, [])}
        cur.update({e["id"]: e for e in ledger if e["id"] in cur})
        if s["poster"] == "zernio":  # Zernio posts Studio lost track of: show queued ones (deletable) and published ones
            try:
                known = {x["submission"] for x in cur.values()}
                for p in bl("GET", "/posts?limit=100").get("posts", []):
                    if p["_id"] not in known and p.get("status") in ("scheduled", "published") and p.get("scheduledFor"):
                        pl = (p.get("platforms") or [{}])[0]
                        when = datetime.fromisoformat(p["scheduledFor"].replace("Z", "+00:00")).astimezone()
                        cur[p["_id"][-8:]] = {"id": p["_id"][-8:], "job": "", "file": "", "campaign": "not from Studio (found in Zernio)",
                                              "platform": pl.get("platform", "?"),
                                              "when": when.isoformat(timespec="minutes"), "status": p["status"],
                                              "submission": p["_id"], "caption": p.get("content", ""),
                                              "url": pl.get("platformPostUrl") or "", "error": ""}
            except Exception as ex:
                print("zernio queue sync failed:", ex)
        save(LEDGER, list(cur.values()))


# ---------------------------------------------------------------- web
app = Flask(__name__)


@app.before_request
def auth():  # the Azure URL is public: everything sits behind one password
    if request.endpoint == "buffer_media":
        return
    a = request.authorization
    if PASSWORD and not (a and hmac.compare_digest(a.password or "", PASSWORD)):
        return "Password required", 401, {"WWW-Authenticate": 'Basic realm="Clipper Studio"'}


def safe_name(n):
    """Windows/URL-safe upload name that keeps the START of long titles (the streamer's name is usually first)."""
    stem, ext = os.path.splitext(re.sub(r"[^\w.\- ]", "_", n or "video.mp4"))
    return (stem[:76] + ext[:8]) or "video.mp4"


@app.get("/api/jobs/<jid>/upload-url")
def upload_url(jid):
    """In the cloud the browser uploads straight into storage (no app timeouts or request-size limits, no double copy)."""
    if GCS_BUCKET:  # a resumable upload session: the browser PUTs the whole file to this one-off URL
        from urllib.parse import quote
        name = safe_name(request.args.get("name"))
        job_path(jid)
        h, _ = gcp("POST", f"https://storage.googleapis.com/upload/storage/v1/b/{GCS_BUCKET}/o"
                           f"?uploadType=resumable&name={quote(f'jobs/{jid}/{name}', safe='')}", {},
                   {"Origin": f"https://{request.host}"})  # the session only accepts the browser's PUT from this origin
        return jsonify(url=h["Location"], name=name, kind="gcs")
    if not AZ_CONN:
        return jsonify(url="")
    from azure.storage.fileshare import FileSasPermissions, generate_file_sas
    job_path(jid)
    name = safe_name(request.args.get("name"))
    kv = dict(x.split("=", 1) for x in AZ_CONN.split(";") if "=" in x)
    sas = generate_file_sas(kv["AccountName"], AZ_SHARE, ["jobs", jid, name], kv["AccountKey"],
                            permission=FileSasPermissions(create=True, write=True),
                            expiry=datetime.now(timezone.utc) + timedelta(hours=12))
    from urllib.parse import quote
    return jsonify(url=f"https://{kv['AccountName']}.file.core.windows.net/{AZ_SHARE}/jobs/{jid}/{quote(name)}?{sas}", name=name)


@app.post("/api/jobs/<jid>/uploaded")
def uploaded(jid):
    name = safe_name(request.args.get("name"))
    if not (job_path(jid) / name).is_file():
        return jsonify(error="Upload didn't arrive."), 400
    update_job(jid, source=str(job_path(jid) / name), name=name, status="analyzing")
    enqueue("analyze", jid)
    return jsonify(ok=True)


@app.get("/")
def index():
    return send_from_directory(ROOT, "studio.html")


@app.get("/api/state")
def state():
    s = settings()
    jobs = sorted((load(p, {}) for p in JOBS.glob("*/job.json")), key=lambda j: j.get("created", ""), reverse=True)
    for j in jobs:
        if j.get("status") == "review" and j.get("clips"):
            j["revision_needs_source"] = revision_source(j) is None
    return jsonify(settings={**s, "post_key": "", "buffer_key": "", "has_buffer_key": bool(s["buffer_key"]),
                             "r2_access_key": "", "r2_secret_key": "", "has_r2_keys": bool(s["r2_access_key"] and s["r2_secret_key"]),
                             "r2_enabled": r2_enabled(s),
                             "has_key": bool(s["post_key"])},
                   jobs=jobs, schedule=sorted(load(LEDGER, []), key=lambda e: e["when"]), busy=TASKS.qsize())


@app.post("/api/jobs")
def new_job():
    multipart = request.mimetype == "multipart/form-data"
    b = request.form if multipart else request.get_json(force=True)
    brief, src = (b.get("brief") or "").strip(), (b.get("source") or "").strip().strip('"')
    if src and not re.match(r"https?://", src) and not Path(src).is_file():
        return jsonify(error=f"File not found on this computer: {src}"), 400
    try:
        graphics = read_graphics(request.files.getlist("graphics"), request.form.getlist("key_graphics")) if multipart else []
    except ValueError as ex:
        return jsonify(error=str(ex)), 400
    jid = uuid.uuid4().hex[:8]
    d = JOBS / jid
    d.mkdir(parents=True)
    (d / "brief.txt").write_text(brief, encoding="utf-8")
    if graphics:
        (d / "graphics").mkdir()
        for entry, image in graphics:
            (d / "graphics" / entry["file"]).write_bytes(image)
    put_job({"id": jid, "created": datetime.now().isoformat(timespec="seconds"), "source": src,
             "name": b.get("name") or (Path(src).name if src else ""), "status": "waiting-video" if not src else "analyzing",
             "config": None, "clips": [], "note": "", "graphics": [entry for entry, _ in graphics]})
    if src:
        enqueue("analyze", jid)
    return jsonify(id=jid)


def read_graphics(files, keyed=()):
    import cv2
    import numpy as np

    if len(files) > 4:
        raise ValueError("Choose up to four graphics.")
    from clipper import GRAPHIC_VIDEO_EXT

    graphics = []
    for i, upload_ in enumerate(files):
        name = Path(upload_.filename or "").name
        ext = Path(name).suffix.lower()
        video = ext in GRAPHIC_VIDEO_EXT
        if not video and ext not in (".png", ".jpg", ".jpeg", ".webp"):
            raise ValueError("Choose a PNG, JPEG, WebP, MP4, MOV or WebM.")
        limit = 32 if video else 8
        data = upload_.stream.read(limit * 1024 * 1024 + 1)
        if not data or len(data) > limit * 1024 * 1024:
            raise ValueError(f"{name} must be between 1 byte and {limit} MB.")
        if video:
            with tempfile.TemporaryDirectory() as tmp:
                probe = Path(tmp) / ("overlay" + ext)
                probe.write_bytes(data)
                try:
                    result = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                             "-show_entries", "stream=codec_type", "-of", "csv=p=0", str(probe)],
                                            capture_output=True, text=True, timeout=15)
                except (OSError, subprocess.TimeoutExpired) as ex:
                    raise ValueError(f"Could not open the overlay video {name}.") from ex
                if result.returncode or not any(line.strip().rstrip(",") == "video" for line in result.stdout.splitlines()):
                    raise ValueError(f"Could not read a video track in {name}.")
            graphics.append(({"file": uuid.uuid4().hex + ext, "name": name, "video": True,
                              "chromakey": str(i) in keyed}, data))
            continue
        try:
            image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_UNCHANGED)
            if image is None:
                raise ValueError()
            h, w = image.shape[:2]
            if max(h, w) > 1200:
                scale = 1200 / max(h, w)
                image = cv2.resize(image, (max(1, round(w * scale)), max(1, round(h * scale))),
                                   interpolation=cv2.INTER_AREA)
            ok, encoded = cv2.imencode(".png", image)
            if not ok:
                raise ValueError()
        except (ValueError, cv2.error) as ex:
            raise ValueError(f"Could not read the image {name}.") from ex
        graphics.append(({"file": uuid.uuid4().hex + ".png", "name": name}, encoded.tobytes()))
    return graphics


@app.put("/api/jobs/<jid>/video")
def upload_video(jid):
    d = job_path(jid)
    name = safe_name(request.args.get("name"))
    dest = d / f"{jid}_{name}"
    with open(dest, "wb") as f:  # stream to disk; multi-GB VODs never sit in memory
        while chunk := request.stream.read(1 << 20):
            f.write(chunk)
    update_job(jid, source=str(dest), name=name, status="analyzing")
    enqueue("analyze", jid)
    return jsonify(ok=True)


@app.put("/api/jobs/<jid>/watermark")
def upload_watermark(jid):
    (job_path(jid) / "watermark.png").write_bytes(request.get_data())
    return jsonify(ok=True)


@app.post("/api/extract")
def extract():
    f = request.files["file"]
    ext = Path(f.filename).suffix.lower()
    try:
        if ext == ".pdf":
            from pypdf import PdfReader
            text = "\n".join(p.extract_text() or "" for p in PdfReader(f.stream).pages)
        elif ext == ".docx":
            from docx import Document
            text = "\n".join(p.text for p in Document(f.stream).paragraphs)
        else:
            text = f.read().decode("utf-8", errors="replace")
    except ImportError:
        return jsonify(error="Run: pip install pypdf python-docx"), 400
    return jsonify(text=text)


@app.post("/api/jobs/<jid>/config")
def set_config(jid):
    update_job(jid, config=clean_config(request.get_json(force=True)))
    return jsonify(ok=True)


@app.post("/api/jobs/<jid>/start")
def start(jid):
    j = get_job(jid)
    if j["status"] in ("clipping", "cancelling"):
        return jsonify(error="Clipping is already active for this job."), 409
    if j["config"]["watermark_required"] and not ((job_path(jid) / "watermark.png").exists() or j.get("graphics")):
        return jsonify(error="This campaign needs its watermark or logo."), 400
    supplied = (request.get_json(silent=True) or {}).get("facecam")
    config = None
    if supplied:
        valid = isinstance(supplied, str) and re.fullmatch(r"[\d.]+,[\d.]+,[\d.]+,[\d.]+", supplied)
        try:
            x, y, w, h = map(float, supplied.split(",")) if valid else (0, 0, 0, 0)
        except ValueError:
            x, y, w, h = 0, 0, 0, 0
        if j["config"]["layout"] != "stack" or not (0 < w <= 1 - x and 0 < h <= 1 - y):
            return jsonify(error="Enter a valid facecam box as x,y,w,h with fractions between 0 and 1."), 400
        config = {**j["config"], "facecam": supplied}
    try:
        begin(jid, config)
    except ValueError as ex:
        return jsonify(error=str(ex)), 409
    return jsonify(ok=True)


@app.post("/api/jobs/<jid>/cancel")
def cancel_job(jid):
    with LOCK:
        j = get_job(jid)
        if j["status"] not in ("clipping", "cancelling", "cancelled"):
            return jsonify(error="This job is no longer clipping."), 409
        if j["status"] == "clipping":
            if CLOUD_JOB or jid in ACTIVE_CLIPS:
                j.update(status="cancelling", note="Stopping clipping…")
            else:
                j.update(status="cancelled", note="Clipping cancelled. Start again to reuse completed work.")
            put_job(j)
    return jsonify(ok=True)


def revision_work(j):
    if j.get("imported_work"):
        return Path(j["imported_work"])
    work = JOBS / j["id"] / "work"
    name = j.get("name", "")
    if not j.get("source") and name and Path(name).name == name and name not in (".", ".."):
        candidate = ROOT / "work" / name
        if (candidate / "picks.json").is_file():
            return candidate
    return work


def revision_source(j):
    work = revision_work(j)
    source = work / "source.mp4"
    if not source.is_file():
        source = Path(j.get("source") or "")
    return source.resolve() if source.is_file() and (work / "picks.json").is_file() else None


@app.post("/api/jobs/<jid>/revise")
def revise(jid):
    j = get_job(jid)
    multipart = request.mimetype == "multipart/form-data"
    body = request.form if multipart else request.get_json(silent=True) or {}
    prompt = body.get("prompt", "")
    if not isinstance(prompt, str) or len(prompt.strip()) > 4000:
        return jsonify(error="Use an adjustment prompt up to 4,000 characters."), 400
    if j["status"] != "review" or not j["clips"]:
        return jsonify(error="Finish producing the job before revising it."), 400
    source = revision_source(j)
    if not source:
        if not (revision_work(j) / "picks.json").is_file():
            return jsonify(error="This job needs its saved picks to revise the edit."), 400
        supplied = body.get("source")
        if not isinstance(supplied, str) or not Path(supplied.strip().strip('"')).is_file():
            return jsonify(error="Enter the path to this job's original source video on the Studio computer."), 400
        source = Path(supplied.strip().strip('"')).resolve()
    old = JOBS / jid
    original_brief = (old / "brief.txt").read_text(encoding="utf-8") if (old / "brief.txt").is_file() else ""
    brief = body.get("brief", original_brief)
    if not isinstance(brief, str) or len(brief) > 100_000:
        return jsonify(error="Use a campaign brief up to 100,000 characters."), 400
    brief = brief.replace("\r\n", "\n")
    brief_changed = brief != original_brief
    existing = j.get("graphics", [])
    if multipart and "keep_graphics" in body:
        kept = []
        selected = set(body.getlist("retain"))
        keys = set(body.getlist("key_retained"))
        for entry in existing:
            if entry["file"] in selected:
                kept.append({**entry, "chromakey": bool(entry.get("video") and entry["file"] in keys)}
                            if entry.get("video") else entry)
    else:
        kept = existing
    try:
        added = read_graphics(request.files.getlist("graphics"), body.getlist("key_graphics")) if multipart else []
        if len(kept) + len(added) > 4:
            raise ValueError("Keep up to four graphics in the revision.")
    except ValueError as ex:
        return jsonify(error=str(ex)), 400
    if not prompt.strip() and not brief_changed and kept == existing and not added:
        return jsonify(error="Enter an adjustment, edit the brief, or change the overlays."), 400
    if not brief_changed and j["config"]["watermark_required"] and not (kept or added or (old / "watermark.png").exists()):
        return jsonify(error="This campaign needs a logo or watermark."), 400
    new_id = uuid.uuid4().hex[:8]
    d = JOBS / new_id
    d.mkdir(parents=True)
    (d / "brief.txt").write_text(brief, encoding="utf-8")
    if (old / "watermark.png").is_file():
        shutil.copyfile(old / "watermark.png", d / "watermark.png")
    if kept or added:
        (d / "graphics").mkdir()
        for entry in kept:
            shutil.copyfile(old / "graphics" / entry["file"], d / "graphics" / entry["file"])
        for entry, data in added:
            (d / "graphics" / entry["file"]).write_bytes(data)
    put_job({"id": new_id, "created": datetime.now().isoformat(timespec="seconds"),
             "source": str(source), "name": j["name"], "status": "clipping", "config": j["config"],
             "clips": [], "note": "", "revision_of": jid,
             "adjustment": prompt.strip() or ("Apply the updated campaign brief." if brief_changed else ""),
             "brief_changed": brief_changed, "graphics": [*kept, *(entry for entry, _ in added)]})
    try:
        enqueue("clip", new_id)
    except Exception as ex:
        update_job(new_id, status="failed", note=f"Could not queue revision: {ex}")
    return jsonify(id=new_id)


@app.get("/api/jobs/<jid>/brief")
def job_brief(jid):
    get_job(jid)
    path = job_path(jid) / "brief.txt"
    return jsonify(brief=path.read_text(encoding="utf-8") if path.is_file() else "")


@app.get("/api/jobs/<jid>/log")
def log(jid):
    p = job_path(jid) / "log.txt"
    return (p.read_text(encoding="utf-8", errors="replace")[-6000:] if p.exists() else ""), 200, {"Content-Type": "text/plain"}


@app.post("/api/jobs/<jid>/clips/<path:file>")
def review(jid, file):
    b = request.get_json(force=True)
    err, entries = decide(jid, file, b.get("action"), b.get("caption"), b.get("buffer_channel") or "", b.get("sponsored"))
    return (jsonify(error=err), 400) if err else jsonify(ok=True, scheduled=entries)


def clip_post_config(j, clip_, sponsored=None):
    cfg = j["config"]
    return {**cfg, "sponsored": sponsored if type(sponsored) is bool
            else clip_.get("sponsored", cfg.get("sponsored", True))}


def decide(jid, file, action, caption=None, buffer_channel="", sponsored=None):
    with LOCK:
        j = get_job(jid)
        c = next((c for c in j["clips"] if c["file"] == file), None)
        if not c or c["state"] == "approved":
            return "Already approved or not found.", []
        s = settings()
        cfg = clip_post_config(j, c, sponsored)
        if action == "approve" and buffer_channel and (
                not uses_buffer(cfg, s) or buffer_channel not in {ch["id"] for ch in buffer_choices(s)}):
            return "Select a configured Buffer channel for this clip.", []
        if caption is not None:
            c["caption"] = caption
        missing = [m for m in j["config"]["caption_must"] if m.lower() not in c["caption"].lower()]
        if action == "approve" and missing:
            return "Caption is missing: " + ", ".join(missing), []
        c["state"] = {"approve": "approved", "reject": "rejected"}.get(action, c["state"])
        if action == "approve" and type(sponsored) is bool:
            c["sponsored"] = sponsored
        put_job(j)
    return "", (schedule_clip(jid, c, buffer_channel=buffer_channel) if c["state"] == "approved" else [])


@app.get("/media/<jid>/<path:file>")
def media(jid, file):
    return send_from_directory(job_path(jid) / "work" / "clips", file)


@app.get("/thumbnail/<jid>/<file>")
def thumbnail(jid, file):
    d = job_path(jid) / "work"
    clip = d / "clips" / file
    if Path(file).name != file or clip.suffix.lower() != ".mp4" or not clip.is_file():
        abort(404)
    stamp = clip.stat().st_mtime_ns
    name = f"{uuid.uuid5(uuid.NAMESPACE_URL, file).hex}-{stamp}.jpg"
    cache = d / "thumbnails"
    if not (cache / name).is_file():
        try:
            result = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(clip),
                                     "-frames:v", "1", "-vf", "scale=180:-2", "-f", "image2pipe", "-c:v", "mjpeg", "-"],
                                    capture_output=True, timeout=15)
        except (OSError, subprocess.TimeoutExpired):
            abort(404)
        if result.returncode or not result.stdout:
            abort(404)
        cache.mkdir(exist_ok=True)
        temp = cache / (uuid.uuid4().hex + ".tmp")
        try:
            temp.write_bytes(result.stdout)
            try:
                temp.replace(cache / name)
            except PermissionError:
                if not (cache / name).is_file():
                    raise
        finally:
            temp.unlink(missing_ok=True)
    return send_from_directory(cache, name, mimetype="image/jpeg", max_age=3600)


@app.get("/buffer-media/<jid>/<file>")
def buffer_media(jid, file):
    key = settings()["buffer_key"]
    expires = request.args.get("expires", type=int)
    token = request.args.get("token", "")
    if not key or not expires or expires < time.time() or not token.isascii() or not hmac.compare_digest(
            token, buffer_media_token(jid, file, expires, key)):
        abort(404)
    return send_from_directory(job_path(jid) / "work" / "clips", file, mimetype="video/mp4")


def run_buffer_media():
    media_app = Flask("clipper-buffer-media", static_folder=None)
    media_app.add_url_rule("/buffer-media/<jid>/<file>", view_func=buffer_media)
    media_app.run(host="127.0.0.1", port=int(os.environ.get("BUFFER_MEDIA_PORT", 8766)), use_reloader=False)


@app.post("/api/settings")
def set_settings():
    b, s = request.get_json(force=True), load(SETTINGS, {})
    for k in DEFAULT_SETTINGS:
        if k in b and not (k in ("post_key", "buffer_key", "r2_access_key", "r2_secret_key") and not b[k]):
            s[k] = b[k]
    if any(not isinstance(s.get(k, ""), str) for k in R2_SETTINGS):
        return jsonify(error="Enter valid R2 settings."), 400
    if s.get("r2_account_id") and not re.fullmatch(r"[0-9a-fA-F]{32}", s["r2_account_id"]):
        return jsonify(error="Enter the 32-character Cloudflare account ID."), 400
    if s.get("r2_bucket") and not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", s["r2_bucket"]):
        return jsonify(error="Enter a valid R2 bucket name."), 400
    channels = s.get("buffer_channels", [])
    if (not isinstance(channels, list) or len(channels) > 3
            or any(not isinstance(c, dict) or not isinstance(c.get("id"), str) or not c["id"]
                   or not isinstance(c.get("name"), str) for c in channels)
            or len({c["id"] for c in channels}) != len(channels)):
        return jsonify(error="Choose up to three distinct Buffer TikTok channels."), 400
    for name in ("buffer_media_base", "r2_public_base"):
        base = s.get(name, "")
        try:
            parsed = urllib.parse.urlsplit(base) if isinstance(base, str) else None
        except ValueError:
            parsed = None
        if not parsed or (base and (parsed.scheme != "https" or not parsed.hostname or parsed.username
                                    or parsed.password or parsed.query or parsed.fragment)):
            return jsonify(error="Enter a public HTTPS media URL."), 400
    if b.get("clear_key"):
        s["post_key"] = ""
    for k in ("post_time", "post_time2"):
        if k in s and (k == "post_time" or s[k]) and (
                not isinstance(s[k], str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", s[k])):
            return jsonify(error="Enter valid daily posting times."), 400
    with LOCK:
        save(SETTINGS, s)
    return jsonify(ok=True)


@app.get("/api/accounts")
def accounts():
    zr = settings()["poster"] == "zernio"
    try:
        r = bl("GET", "/accounts" if zr else "/users/me/accounts")
    except Exception as e:
        return jsonify(error=str(e)), 400
    items = r if isinstance(r, list) else r.get("accounts" if zr else "items", [])
    return jsonify(items=[{"id": str(a.get("_id") or a.get("id")), "platform": a.get("platform"),
                           "name": a.get("username") or a.get("displayName") or a.get("name") or a.get("fullname") or str(a.get("_id") or a.get("id"))} for a in items])


@app.post("/api/schedule/refresh")
def refresh():
    refresh_statuses()
    refresh_buffer()
    drain_buffer()
    return jsonify(ok=True)


@app.get("/api/buffer/channels")
def list_buffer_channels():
    try:
        orgs = buffer_api("query { account { organizations { id } } }")["account"]["organizations"]
        items = []
        for org in orgs:
            channels = buffer_api("query ($org: OrganizationId!) { channels(input: {organizationId: $org}) "
                                  "{ id name service } }", {"org": org["id"]})["channels"]
            items.extend({"id": c["id"], "name": c["name"]} for c in channels if c["service"] == "tiktok")
        return jsonify(items=items)
    except (OSError, ValueError, RuntimeError) as ex:
        return jsonify(error=str(ex)), 400


@app.post("/api/schedule/reschedule")
def reschedule_all():
    """Move every post that hasn't gone out to the current post time, same order, one per day per platform."""
    todo = sorted((e for e in load(LEDGER, []) if e["status"] != "published" and e["job"]
                   and e.get("provider") != "buffer"), key=lambda e: e["when"])
    errors, moved = reschedule_buffer()
    errors.extend(f"{e['platform']} {e['when']}: {err}" for e in todo if (err := unschedule(e["id"])))
    gone = {e["id"] for e in load(LEDGER, [])}
    for e in todo:
        if e["id"] in gone:  # couldn't be cancelled: leave it where it is
            continue
        clip_ = next((c for c in get_job(e["job"])["clips"] if c["file"] == e["file"]), None)
        if clip_:
            for n in schedule_clip(e["job"], clip_, [e["platform"]], {e["platform"]: e["caption"]}, legacy_entry=e):
                if n["status"] == "failed":
                    errors.append(f"{n['platform']} {n['when']}: {n['error']}")
                else:
                    moved += 1
    return (jsonify(error="; ".join(errors)), 400) if errors else jsonify(ok=True, moved=moved)


def reschedule_buffer():
    errors, moved = [], 0
    with BUFFER_LOCK, LOCK:
        s, rows = settings(), load(LEDGER, [])
        now = datetime.now().astimezone()
        todo = sorted((r for r in rows if r.get("provider") == "buffer" and r["status"] in ("waiting", "scheduled")
                       and datetime.fromisoformat(r["when"]) > now + timedelta(minutes=1)), key=lambda r: r["when"])
        todo_ids = {r["id"] for r in todo}
        occupied = [r for r in rows if r.get("provider") == "buffer" and r["id"] not in todo_ids]
        for row in todo:
            own = [r for r in occupied if r["account_id"] == row["account_id"]]
            when = next_free(own, "tiktok", s, now).isoformat(timespec="minutes")
            if row["when"] == when:
                occupied.append(row)
                continue
            try:
                if row["status"] == "scheduled":
                    replacement = {**row, "when": when}
                    assets, due = buffer_assets(replacement, s)
                    buffer_post_action("editPost", "EditPostInput", {"id": row["submission"], "dueAt": due,
                                       "mode": "customScheduled", "assets": assets})
                    if replacement.get("r2_media_url"):
                        row.update(r2_media_url=replacement["r2_media_url"], migration_error="")
                row["when"] = when
                save(LEDGER, rows)
                moved += 1
            except (OSError, ValueError, RuntimeError) as ex:
                errors.append(f"Buffer {row['account_name']} {row['when']}: {ex}")
            occupied.append(row)
    return errors, moved


@app.post("/api/jobs/<jid>/clips/<path:file>/schedule")
def schedule_again(jid, file):
    """Put an approved clip back in the schedule on the platforms where it has no post yet (e.g. after a delete)."""
    c = next((c for c in get_job(jid)["clips"] if c["file"] == file and c["state"] == "approved"), None)
    if not c:
        return jsonify(error="Approve the clip first."), 400
    b = request.get_json(silent=True) or {}
    j, s = get_job(jid), settings()
    sponsored = b.get("sponsored")
    cfg = clip_post_config(j, c, sponsored)
    requested = b.get("buffer_channel") or ""
    if requested and (not uses_buffer(cfg, s) or requested not in {ch["id"] for ch in buffer_choices(s)}):
        return jsonify(error="Select a configured Buffer channel for this clip."), 400
    if b.get("move_tiktok"):
        try:
            entry = move_buffer_destination(jid, file, requested, s)
        except (OSError, ValueError, RuntimeError) as ex:
            return jsonify(error=str(ex)), 400
        return jsonify(ok=True, scheduled=[entry])
    rows = [e for e in load(LEDGER, []) if e["job"] == jid and e["file"] == file]
    if not requested and uses_buffer(cfg, s):
        requested = next((e["account_id"] for e in reversed(rows) if e.get("provider") == "buffer"
                          and e["status"] == "failed" and e["account_id"] in {ch["id"] for ch in buffer_choices(s)}), "")
    have = {e["platform"] for e in rows if e["status"] != "failed"}
    if requested and "tiktok" in have:
        return jsonify(error="This clip already has a TikTok entry. Remove the pending entry in Schedule before choosing another account."), 400
    missing = [p for p in post_targets(cfg, s) if p not in have]
    if not missing:
        return jsonify(error="Already in the schedule on every platform."), 400
    if "tiktok" in missing and type(sponsored) is bool:
        with LOCK:
            j = get_job(jid)
            c = next(clip_ for clip_ in j["clips"] if clip_["file"] == file)
            c["sponsored"] = sponsored
            put_job(j)
    return jsonify(ok=True, scheduled=schedule_clip(jid, c, missing, buffer_channel=requested))


def delete_buffer_submission(submission):
    result = buffer_api("mutation ($id: PostId!) { deletePost(input: {id: $id}) { __typename "
                        "... on VoidMutationError { message } } }", {"id": submission})["deletePost"]
    if result["__typename"] != "DeletePostSuccess":
        raise ValueError(result.get("message") or "Buffer did not delete the post.")


def move_buffer_destination(jid, file, destination, s):
    channel = next((c for c in buffer_choices(s) if c["id"] == destination), None)
    if not channel:
        raise ValueError("Choose another Buffer account.")
    with BUFFER_LOCK, LOCK:
        rows = load(LEDGER, [])
        existing = [e for e in rows if e["job"] == jid and e["file"] == file
                    and e["platform"] == "tiktok" and e["status"] != "failed"]
        if len(existing) != 1 or existing[0].get("provider") != "buffer":
            raise ValueError("This action requires one existing Buffer TikTok post.")
        row = existing[0]
        if row["status"] not in ("waiting", "scheduled"):
            raise ValueError("Only pending Buffer posts can change accounts.")
        if row["account_id"] == destination:
            raise ValueError("Choose a different account.")
        when, _, anchor = buffer_slot(rows, [channel], s)
        if row["status"] == "scheduled":
            submission = row.get("submission")
            if not submission or datetime.fromisoformat(row["when"]) <= datetime.now(timezone.utc) + timedelta(minutes=2):
                raise ValueError("This post is too close to publishing to move safely.")
            post = buffer_api("query ($id: PostId!) { post(input: {id: $id}) { status dueAt } }",
                              {"id": submission})["post"]
            if (not post or post["status"] != "scheduled" or not post.get("dueAt")
                    or datetime.fromisoformat(post["dueAt"]) <= datetime.now(timezone.utc) + timedelta(minutes=2)):
                raise ValueError("Buffer no longer shows this post as safely movable.")
            delete_buffer_submission(submission)
        row.update(account_id=destination, account_name=channel["name"], when=when.isoformat(timespec="minutes"),
                   rotation_day=anchor.isoformat(), submission="", status="waiting", error="", migration_error="")
        save(LEDGER, rows)
    drain_buffer()
    return next((e for e in load(LEDGER, []) if e["id"] == row["id"]), row)


@app.post("/api/schedule/<eid>/caption")
def edit_caption(eid):
    err = recaption(eid, (request.get_json(force=True).get("caption") or "").strip())
    return (jsonify(error=err), 400) if err else jsonify(ok=True)


def recaption(eid, caption):
    """New caption for a post that hasn't gone out. Zernio: re-create the post (same time, same video) with it."""
    s, e = settings(), next((x for x in load(LEDGER, []) if x["id"] == eid), None)
    if not e or not caption:
        return "Not found or empty caption."
    if e["status"] == "published":
        return "Already published: edit the caption in the TikTok/YouTube/Instagram app."
    if e.get("provider") == "buffer":
        if e["status"] in ("submitting", "uncertain"):
            return "Check the post in Buffer before editing it."
        try:
            with BUFFER_LOCK, LOCK:
                rows = load(LEDGER, [])
                row = next((r for r in rows if r["id"] == eid), None)
                if not row or row["status"] not in ("waiting", "scheduled", "failed"):
                    return "The post status changed. Refresh the schedule."
                if row["status"] == "scheduled":
                    buffer_post_action("editPost", "EditPostInput", {"id": row["submission"], "text": caption})
                row["caption"] = caption
                save(LEDGER, rows)
        except (OSError, ValueError, RuntimeError) as ex:
            return str(ex)
        return ""
    if e["status"] == "scheduled" and e["submission"]:
        if e.get("provider", s["poster"]) != s["poster"]:
            return "Restore the original publishing provider to edit this post."
        if s["poster"] != "zernio":
            return "Edit this one in your Blotato dashboard."
        if not e["job"]:
            return "This post wasn't made by Studio: delete it and schedule the clip again instead."
        j = get_job(e["job"])
        clip_ = {**next(c for c in j["clips"] if c["file"] == e["file"]), "caption": caption}
        try:
            bl("DELETE", f"/posts/{e['submission']}")
        except RuntimeError as ex:
            if " 404:" not in str(ex):
                return str(ex)
        try:  # deleting also drops Zernio's copy of the video, so upload it again
            media = bl_upload(JOBS / e["job"] / "work" / "clips" / e["file"])
            utc = datetime.fromisoformat(e["when"]).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
            body = zernio_post(e["platform"], e.get("account_id") or s["accounts"][e["platform"]], clip_post_config(j, clip_), clip_,
                               {**s, "platform_tags": {}}, media, utc)  # the edited caption is final: no tags added
            r = bl("POST", "/posts", body, {"Idempotency-Key": uuid.uuid4().hex})
            e.update(submission=r.get("post", {}).get("_id", ""), error="")
        except Exception as ex:
            e.update(status="failed", error=f"re-scheduling with the new caption failed: {ex}")
    e["caption"] = caption
    with LOCK:
        save(LEDGER, [e if x["id"] == eid else x for x in load(LEDGER, [])])
    return "" if e["status"] != "failed" else e["error"]


@app.post("/api/schedule/<eid>/delete")
def delete_post(eid):
    err = unschedule(eid)
    return (jsonify(error=err), 400) if err else jsonify(ok=True)


def unschedule(eid):
    """Remove a not-yet-published post: cancel it at Zernio, then free its day. '' on success, else why not."""
    e = next((x for x in load(LEDGER, []) if x["id"] == eid), None)
    if not e:
        return "Not found."
    if e["status"] == "published":
        return "Already published: delete it in the TikTok/YouTube/Instagram app."
    if e.get("provider") == "buffer":
        try:
            with BUFFER_LOCK, LOCK:
                rows = load(LEDGER, [])
                row = next((r for r in rows if r["id"] == eid), None)
                if not row or row["status"] not in ("waiting", "scheduled", "failed"):
                    return "Check the post in Buffer before removing it."
                if row["status"] == "scheduled":
                    delete_buffer_submission(row["submission"])
                save(LEDGER, [r for r in rows if r["id"] != eid])
        except (OSError, ValueError, RuntimeError) as ex:
            return str(ex)
        return ""
    if e["status"] == "scheduled" and e["submission"]:
        if e.get("provider", settings()["poster"]) != settings()["poster"]:
            return "Restore the original publishing provider to cancel this post."
        if settings()["poster"] != "zernio":
            return "Cancel this one in your Blotato dashboard."
        try:
            bl("DELETE", f"/posts/{e['submission']}")
        except RuntimeError as ex:
            if " 404:" not in str(ex):  # already gone at Zernio is fine
                return str(ex)
    with LOCK:
        save(LEDGER, [x for x in load(LEDGER, []) if x["id"] != eid])
    return ""


@app.post("/api/schedule/<eid>")
def mark(eid):
    b = request.get_json(force=True)
    with LOCK:
        ledger = load(LEDGER, [])
        for e in ledger:
            if e["id"] == eid and e["status"] in ("manual", "failed"):
                e.update(status="published", url=b.get("url", ""))
        save(LEDGER, ledger)
    return jsonify(ok=True)


def import_work(folder, sponsored=False):
    """Turn a finished clipper.py work folder into a Studio job waiting for review, so its clips post without re-rendering."""
    src = Path(folder) / "clips"
    lines = (src / "clips.jsonl").read_text(encoding="utf-8").splitlines() if (src / "clips.jsonl").exists() else []
    clips = [{**json.loads(l), "state": "pending"} for l in lines if l.strip()]
    clips = [c for c in clips if (src / c["file"]).exists()]
    if not clips:
        sys.exit(f"No finished clips in {src.resolve()}")
    jid = uuid.uuid4().hex[:8]
    shutil.copytree(src, JOBS / jid / "work" / "clips")
    name = Path(folder).resolve().name
    (JOBS / jid / "brief.txt").write_text("", encoding="utf-8")
    put_job({"id": jid, "created": datetime.now().isoformat(timespec="seconds"), "source": "", "name": name,
             "imported_work": str(src.parent.resolve()),
             "config": {**no_brief_config({"name": name}), "sponsored": sponsored}, "clips": clips,
             "status": "review", "note": "Imported from clipper.py: approve each clip to schedule it."})
    if settings()["autopilot"]:
        for c in clips:
            decide(jid, c["file"], "approve")
    return jid


def selftest():
    s = {**DEFAULT_SETTINGS, "post_time": "07:00"}
    now = datetime(2026, 11, 13, 15, 0).astimezone()
    led = [{"platform": "tiktok", "when": "2026-11-14T07:00", "status": "scheduled"},
           {"platform": "tiktok", "when": "2026-11-15T07:00", "status": "failed"}]
    assert next_free(led, "tiktok", s, now).strftime("%Y-%m-%d %H:%M") == "2026-11-15 07:00"
    assert next_free(led, "instagram", s, now).strftime("%Y-%m-%d") == "2026-11-14"
    assert next_free([], "tiktok", s, now.replace(hour=6)).strftime("%Y-%m-%d") == "2026-11-13"
    s2 = {**s, "post_time2": "19:00"}  # twice a day: 07:00 and 19:00, filled in order, then the next day
    assert next_free(led, "tiktok", s2, now).strftime("%Y-%m-%d %H:%M") == "2026-11-13 19:00"
    led2 = led + [{"platform": "tiktok", "when": "2026-11-13T19:00", "status": "scheduled"}]
    assert next_free(led2, "tiktok", s2, now).strftime("%Y-%m-%d %H:%M") == "2026-11-14 19:00"
    led3 = led2 + [{"platform": "tiktok", "when": "2026-11-14T19:00", "status": "scheduled"}]
    assert next_free(led3, "tiktok", s2, now).strftime("%Y-%m-%d %H:%M") == "2026-11-15 07:00"
    raw = 'noise {"x":1}\n{"campaign": "Jo Koy!", "content_type": "talk", "tighten": 0.7, // note\n "platforms": ["tiktok","myspace"], "layout": "zoom"}'
    c = clean_config(last_json_obj(strip_comments(raw), "content_type"))
    assert c["campaign"] == "jo-koy" and c["tighten"] == 0.7 and c["platforms"] == ["tiktok"] and c["layout"] == "stack"
    assert clean_config({"official_sound_required": True, "allow_sfx": True})["allow_sfx"] is False
    j = {"id": "abcd1234", "source": "v.mp4", "config": {**DEFAULT_CONFIG, "content_type": "music", "music_range": "4:26-",
                                                         "on_screen_lines": ["a"], "official_sound_required": True}}
    JOBS.joinpath("abcd1234").mkdir(parents=True, exist_ok=True)
    a = clipper_args(j, {**s, "amd": False})
    assert "--music" in a and a[a.index("--music") + 1] == "4:26-" and "--hooks" in a and "--captions" not in a
    assert target("tiktok", j["config"], {"hook": "", "caption": ""}, s)["isDraft"] is True
    assert target("youtube", j["config"], {"hook": "a <b> c", "caption": ""}, s)["title"] == "a b c"
    zt = zernio_post("tiktok", "acc1", j["config"], {"hook": "", "caption": "hi #ad"}, s, "https://m/x.mp4", "2026-11-14T23:00:00Z")
    assert zt["tiktokSettings"]["draft"] is True and zt["tiktokSettings"]["commercialContentType"] == "brand_content"
    assert post_targets({"platforms": ["tiktok", "instagram"]}, {**s, "post_key": "k", "accounts": {"tiktok": 1, "youtube": 2}}) == ["tiktok", "youtube"]
    assert post_targets({"platforms": ["tiktok", "instagram"]}, {**s, "post_key": "", "accounts": {}}) == ["tiktok", "instagram"]
    pt = {**s, "platform_tags": {"tiktok": "#fyp #FYP #gaming", "youtube": "#shorts"}}
    assert caption_for("tiktok", "lol #GTA6 #fyp", pt) == "lol #GTA6 #fyp #gaming" and caption_for("instagram", " hi ", pt) == "hi"
    assert zernio_post("youtube", "a", j["config"], {"hook": "h", "caption": "c"}, pt, "u", "t")["content"] == "c #shorts"
    own = zernio_post("tiktok", "acc1", {**j["config"], "sponsored": False}, {"hook": "", "caption": ""}, s, "u", "t")
    assert own["tiktokSettings"]["commercialContentType"] == "none" and target("tiktok", {**j["config"], "sponsored": False}, {}, s)["isBrandedContent"] is False
    assert zt["platforms"] == [{"platform": "tiktok", "accountId": "acc1"}] and zt["mediaItems"][0]["type"] == "video"
    zy = zernio_post("youtube", "acc2", j["config"], {"hook": "a <b> c", "caption": ""}, s, "u", "t")
    assert zy["platforms"][0]["platformSpecificData"]["title"] == "a b c" and "tiktokSettings" not in zy
    shutil.rmtree(JOBS / "abcd1234")
    assert safe_name("a/b\\c?.mp4") == "a_b_c_.mp4"
    long = safe_name("Jasontheween finds the first 45 minutes of gta 6 renovating his house so long [2123026428270927872].mp4")
    assert long.startswith("Jasontheween finds") and long.endswith(".mp4") and len(long) <= 84
    print("studio selftest ok")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if "--worker-once" in sys.argv:
        sys.exit(worker_once())
    if "--clip-job" in sys.argv:  # Google Cloud Run job execution, started by enqueue()
        sys.exit(run_clip(sys.argv[sys.argv.index("--clip-job") + 1]))
    if "--import" in sys.argv:  # python studio.py --import work\<name> [--sponsored]
        jid = import_work(sys.argv[sys.argv.index("--import") + 1], "--sponsored" in sys.argv)
        sys.exit(print(f"Imported as job {jid}. Open Studio > Jobs to review and approve."))
    JOBS.mkdir(parents=True, exist_ok=True)
    # restart: anything that was mid-task gets requeued
    for p in JOBS.glob("*/job.json"):
        j = load(p, {})
        if j.get("status") == "cancelling" and not CLOUD_JOB:
            update_job(j["id"], status="cancelled", note="Clipping cancelled. Start again to reuse completed work.")
        if j.get("status") in ("analyzing", "clipping"):
            if j["status"] == "analyzing" or not CLOUD_JOB:  # in the cloud the job owns clipping; never double-run it
                TASKS.put(("analyze" if j["status"] == "analyzing" else "clip", j["id"]))
    with LOCK:
        rows = load(LEDGER, [])
        interrupted = [r for r in rows if r.get("provider") == "buffer" and r["status"] == "submitting"]
        for r in interrupted:
            r.update(status="uncertain", error="Studio restarted during submission. Check Buffer before retrying.")
        if interrupted:
            save(LEDGER, rows)
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=buffer_worker, daemon=True).start()
    if "--buffer-media" in sys.argv:
        threading.Thread(target=run_buffer_media, daemon=True).start()
    port = int(os.environ.get("STUDIO_PORT", 8765))
    if "--no-browser" not in sys.argv:
        threading.Timer(1.5, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()
    # ponytail: Flask's built-in server; fine for one user, swap for waitress if others ever share it
    app.run(host=os.environ.get("STUDIO_HOST", "127.0.0.1"), port=port, threaded=True)
