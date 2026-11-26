# clipper

Long video in, finished 9:16 clips out: word-by-word captions, a hook banner, 3D emoji pops on the funny beats, censored swear words, and optional sound effects.

| Stage | Tool | Output (in `work/<name>/`) |
|---|---|---|
| 1. Download | yt-dlp (or a local file) | `source.mp4` |
| 2. Transcribe | faster-whisper (local, free) | `transcript.txt`, `words.json` |
| 3. Pick moments | `opencode run` with your free model | `picks.json` (moments, hooks, captions, emoji + sfx timings) |
| 4. Render | ffmpeg | `clips/NN_hook.mp4`, `clips/captions.txt` |

Each stage skips if its output exists, so re-running the same command resumes. To redo a stage, delete its output file (e.g. delete `picks.json` to get fresh picks).

## Clipper Studio (the easy way)

### Three TikTok channels with Buffer

Connect the accounts in Buffer. In Studio Settings, enter the Buffer API key, click **Load Buffer TikTok channels**, choose channels 1–3, set both daily times, and save.

Automatic routing assigns each eligible clip to one channel. It fills both remaining times on channel 1, then channel 2, then channel 3. The next day starts at channel 2, followed by 3 and 1. With autopilot off, choose a **TikTok destination** on any clip before approving it. Sponsored clips and clips requiring an official sound use the existing publishing flow.

Buffer needs a public HTTPS URL for the MP4 until publication. On Windows with Tailscale, launch Studio with `studio.cmd --buffer-media` and point Funnel at the media-only listener with `tailscale funnel --bg --https=8443 8766`. Paste the resulting HTTPS base URL, including its port, into **Public HTTPS Studio media URL**. The listener serves only clips with a valid signed URL, and its URLs expire one day after the scheduled time. Keep Studio and the media endpoint running through publication. [Buffer media requirements](https://developers.buffer.com/guides/hosting-media.html) · [Tailscale Funnel](https://tailscale.com/docs/reference/tailscale-cli/funnel)

Each channel keeps up to ten scheduled posts in Buffer. Extra clips wait in Studio and are sent when the channel queue has room.

### Host Buffer's videos on Cloudflare R2

Install the updated dependencies with `python -m pip install -r requirements.txt`. Create a dedicated R2 bucket for publishing clips, connect a public custom domain, and create an S3 API token with Object Read & Write scoped to that bucket. For testing you can use R2's public development URL.

Enter the account ID, bucket name, public HTTPS base URL, access key ID, and secret access key in **Studio → Settings → Cloudflare R2 media**. Save and leave Studio running through migration. New Buffer posts use R2, and Studio updates the media on existing Buffer posts that are more than two minutes from publication. The original post ID, account, caption, and schedule are kept. In **Schedule**, wait for **Media on R2** on each post before turning off the PC or Funnel. Clips still waiting for a Buffer slot need Studio to keep running.

Keep the bucket URL stable and retain the objects through publication. Clipper does not delete uploaded objects. [R2 public buckets](https://developers.cloudflare.com/r2/buckets/public-buckets/) · [R2 S3 credentials](https://developers.cloudflare.com/r2/api/tokens/)

Double-click `studio.cmd` (or run `python studio.py`). A page opens in your browser:

1. **New:** drop the long video (or paste its path / YouTube / Kick link) and paste or drop the campaign brief (.txt, .pdf, .docx).
2. The AI reads the brief and fills in the settings: clip length, platforms, required caption words, banned words, layout, music mode, what you still have to do by hand. Fix anything wrong, upload the watermark if the campaign needs one, press **Start clipping**.
3. **Review:** watch each clip, edit its caption, Approve or Reject. Approve is refused if the caption is missing a required word.
4. **Schedule:** each approved clip takes the next free day on every platform the brief allows, at your daily post time.
   - **With a Blotato key** (Settings, paid): clips are uploaded and scheduled automatically; posts go out even with your PC off. Check post statuses later to get the post links for Whop.
   - **Without a key** (free): the Schedule tab is a daily to-do list with the file, a Copy caption button and Mark posted.
   - Campaigns that require an official sound: TikTok posts land in your TikTok **drafts** at post time (add the sound in the app, then post); Instagram stays a manual row.

Everything is stored in `studio\` next to the scripts. The page only listens on your own computer.

## Clipper Studio on Azure (serverless)

Runs on **Azure Container Apps**: the page sleeps when you're not using it, and each video wakes a separate 4 vCPU / 8 GiB job that clips it (up to 8 hours per video), then shuts down. Your PC can be off. Videos you drop on the page upload straight into Azure Storage.

**One-time setup**

1. **Put this folder on GitHub** (a private repo is fine). Pushing to `main` makes GitHub build the image for free (`.github/workflows/image.yml`). When the "image" action finishes, open your GitHub profile > Packages > `clipper` > Package settings > change visibility to **Public** (so Azure can pull it; the image holds code only, no keys).
2. **Install the Azure CLI** and sign in: `winget install Microsoft.AzureCLI`, open a new terminal, `az login`.
3. **Deploy:**
   ```powershell
   .\azure\deploy.ps1 -Image ghcr.io/<your-github-name>/clipper:latest -Password "a long password"
   ```
   It prints your site address. Open it, type any username plus your password.

If you're logged in to OpenCode on this PC, the script copies that login to the cloud so the same model works there. If Azure says `RequestDisallowedByPolicy`, your subscription limits regions: add `-Location eastasia` (or another region it allows).

**After changing code:** push to GitHub, wait for the action, then `.\azure\deploy.ps1 -Image ghcr.io/<you>/clipper:latest -Update`.

**Cost:** Container Apps gives every subscription a free monthly grant of 180,000 vCPU-seconds and 360,000 GiB-seconds. The clipping job uses 4 vCPU / 8 GiB, so the grant covers about 8-12 hours of clipping a month (fewer if you leave the page open a lot). Beyond that it bills per second against your credit. Storage bills per GB stored, so delete old videos from the share now and then (Azure portal > storage account > File shares > clipdata > jobs). Check spending in Cost Management.

## Setup (Windows, once)

```powershell
winget install Gyan.FFmpeg          # then open a NEW terminal
winget install Python.Python.3.12
npm i -g opencode-ai                # skip if OpenCode is already installed
pip install -r requirements.txt
opencode models                     # pick a free model, note its provider/model name
python clipper.py --selftest        # should print "selftest ok"
```

Optional sound-effects library (free Freesound account and API key, CC0 sounds only):

```powershell
python get_sfx.py YOUR_FREESOUND_API_KEY    # fills .\sfx with ~20 funny sounds
```

Add your own `.mp3`/`.wav` files to `sfx\` too. The file name is what the AI sees, so name them clearly (`bass-boom.mp3`, `record-scratch.mp3`).

## Use

```powershell
# Pick first, check work\<name>\picks.json, then run again without --pick-only to render
python clipper.py "Z:\jokoy\Dog Halloween Costume.mp4" --brief jokoy-brief.txt --len 15-40 --model opencode/big-pickle --amd --pick-only
python clipper.py "Z:\jokoy\Dog Halloween Costume.mp4" --brief jokoy-brief.txt --len 15-40 --model opencode/big-pickle --amd

# A whole folder
python clipper.py (Get-ChildItem Z:\jokoy\* -Include *.mp4,*.mov -File).FullName --brief jokoy-brief.txt --len 15-40 --model opencode/big-pickle --amd
```

| Flag | What it does |
|---|---|
| `--len 15-40` | Clip length range in seconds |
| `--brief file.txt` | Campaign rules the AI follows for picks, hooks and captions |
| `--hook-secs 8` | How long the hook banner stays up (default 8; `0` = whole clip) |
| `--sfx` | Let the AI place sound effects from `.\sfx` (`--sfx D:\mysounds` for another folder) |
| `--bleep` | Also bleep swear words in the audio (text is always censored) |
| `--no-censor` | Show swear words uncensored in text |
| `--no-subs` | Skip word captions (source already has burned-in subtitles); hook and emojis stay |
| `--layout blur` | Full frame over a blurred background instead of a centre crop |
| `--layout stack --facecam x,y,w,h` | Gaming: facecam on top, gameplay below (see Gaming clips) |
| `--split 0.4` | Share of the height the facecam gets in stack layout |
| `--loud` | Tell the AI where the audio peaks (screams, hype, laughs) |
| `--amd` | Encode on an AMD Radeon GPU (h264_amf) |
| `--capcut` | Also write `_clean.mp4` + `.srt` for polishing in CapCut |
| `-n 8` | Max clips per video |
| `--tighten` | Shrink dead air: pauses over 0.6s are cut down (`--tighten 0.8` to be gentler); pauses after sentence ends get double room so laughs survive |
| `--cold-open` | Let the AI replay the clip's best 2-5s line at the very start as a teaser |
| `--caption-must "a,b,c"` | Flag any post caption missing these terms (in the console and in `captions.txt`) |
| `--caption-ban "a,b"` | Flag captions/hooks containing these terms, and clips where they're spoken |
| `--watermark file.png` | Overlay a campaign watermark on every clip (`--wm-pos 0.5,0.3`, `--wm-width 0.35`, `--wm-opacity 0.9`) |
| `--music RANGE` | Music-video mode (see below); with `--hooks file.txt` and `--captions file.txt` |
| `--top 15` | Render only the 15 best-scored picks (picks are sorted best first) |
| `--res 720` | Download at 720p max (much less disk for long VODs) |

Paths can use wildcards: `python clipper.py Z:\jokoy\*.mp4 ...`

## Gaming clips (facecam + gameplay)

1. Find where the facecam sits (only needed once per streamer, as long as their overlay stays the same):

   ```powershell
   python clipper.py "Z:\gaming\stream.mp4" --find-facecam
   ```

   Open `work\<name>\facecam-grid.png`. Thin lines are 10% steps, the thick red cross marks the middle. Read the cam's left edge, top edge, width and height as fractions. A cam filling the top-right corner, 3 squares wide and 3 tall, is `0.7,0,0.3,0.3`.

2. Pick and render:

   ```powershell
   python clipper.py "Z:\gaming\stream.mp4" --layout stack --facecam 0.7,0,0.3,0.3 --loud --brief gaming-brief.txt --len 20-45 --model opencode/big-pickle --amd --pick-only
   ```

   Then run it again without `--pick-only`. The facecam fills the top 40% and the centre of the gameplay fills the rest; captions sit on the seam and emojis pop in the gameplay area. Change `--split` if the cam should be bigger or smaller.

`--loud` measures the audio and tells the AI where the peaks are, since the best gaming moments are often screams or hype that a transcript alone undersells. For streams with no facecam, use `--layout crop` or `blur` instead.

## Long VODs (multi-hour streams)

Nothing special to switch on; long videos are detected automatically:

- **Transcription** runs in 20-minute chunks saved under `work\<name>\chunks\`. Stop it any time (Ctrl+C) and re-run: finished chunks are kept. A 6-hour VOD on CPU can take an hour or more; `--whisper base` is roughly twice as fast, slightly less accurate.
- **Picking** runs per 25-minute window (overlapping by 1 minute) so the AI never has to read the whole transcript at once. Each window's picks are saved under `work\<name>\win\`; if one window fails, re-running retries only that one. All picks are merged, de-duplicated and sorted best first in `picks.json`.
- **Rendering**: `--top 15` renders only the 15 best. Raise it later and re-run to render more; finished clips are skipped.

Kick VODs download with yt-dlp (`pip install -U "yt-dlp[default,curl-cffi]"`; Kick needs the curl-cffi part). Sub-only VODs won't download; save those another way and pass the file path instead.

## Preme preset

Download the campaign watermark from the brief's Drive link and save it as `preme-watermark.png` next to `clipper.py`. Then:

```powershell
.\preme "https://kick.com/preme/videos/<vod-id>" --pick-only
.\preme "https://kick.com/preme/videos/<vod-id>"
```

It uses `preme-brief.txt`, the blur layout (keeps all three hosts in frame), the watermark centred above the video, gentle tightening, loudness peaks, 20-60s clips, the top 15 picks, and checks that captions mention Preme and never Drake.

## Music-video campaigns (bbno$ presets)

Music videos have no dialogue for the AI to read, so `--music` skips transcription and AI picking entirely:

- `--music 4:26-` uses only that part of the file (`0-` = the whole video, `0:08-3:05` = a range).
- Clips are cut back to back through that range, each `--len` seconds long, starting and ending on scene changes so cuts feel natural.
- On-screen text and post captions rotate through the lines in `--hooks` and `--captions` files (one per line, `#` lines are comments).
- **Clips are exported silent.** These campaigns require the official TikTok/Instagram sound as the only audio, so you attach it in the app. `captions.txt` tells you where in the song each clip starts; set the sound to start there and nudge it until the visuals hit the beat.

```powershell
.\bbno-minecraft "Z:\bbno\content-file.mp4" --pick-only
.\bbno-miku "https://youtu.be/ZGp-tDSn7Go" --pick-only
```

`picks.json` lists every segment; delete the weak ones, change `hook`/`caption` text, then re-run without `--pick-only`.

## Charlie Berens preset

`charlie.cmd` runs the script with the campaign's settings: `charlie-brief.txt`, 15-45s clips, tightened pacing, cold opens, the on-screen narrative for the whole clip, and a check that every caption has "Charlie Berens", a tour mention and the website.

```powershell
.\charlie Z:\charlie\*.mp4 --pick-only     # review picks.json files
.\charlie Z:\charlie\*.mp4                 # render
```

Extra flags pass through (e.g. `--layout blur`, `-n 8`). Remove `--amd` from `charlie.cmd` if your FFmpeg lacks h264_amf.

## Hand-editing picks.json

```json
{"start": 4.7, "end": 38.2,
 "hook": "when your old dog escapes with a tiny jockey on his back",
 "caption": "He was gone for 3 days 😭 Blue in the Face is streaming now #JoKoy #ad",
 "emojis": [{"t": 32.5, "e": "😂"}, {"t": 36.0, "e": "💀"}],
 "sfx": [{"t": 34.0, "name": "record-scratch"}]}
```

All times are seconds on the source video's timeline (same as `transcript.txt`). Emojis and sfx outside the clip are ignored; sfx names must match a file in `sfx\`. After editing, delete that clip's `.mp4` in `clips\` and re-run to re-render it.

## Tuning

- Caption and hook look: the two `Style:` lines in `ASS_HEAD` (font, size, `MarginV` = distance from bottom/top). Colours are `&HBBGGRR`.
- Emoji size, height and duration: `EMOJI_SIZE`, `EMOJI_Y`, `EMOJI_SECS` near the top of the render section.
- Censored words: `SWEARS` at the top of `clipper.py`.

## Credits and rules

Emoji images: Noto Emoji by Google (Apache 2.0), downloaded once into `assets\emoji\`. Sound effects from `get_sfx.py` are CC0 (public domain); sources are listed in `sfx\_sources.txt`.

Check each campaign's brief before using `--sfx`: some ban any added audio. Posting and submitting stay manual on purpose.
