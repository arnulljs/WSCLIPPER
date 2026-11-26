# Clipper: project notes for Claude Code

Owner: Arnold, a student in the Philippines (Asia/Manila), clipping for Whop Content Rewards campaigns.
Windows PC, AMD RX 6700 XT, VS Code. Project folder: `Z:\VSCODE\CLIPPER`. Uses a free OpenCode model (`opencode/big-pickle`).

## What this is

Long video in -> short 9:16 clips out -> scheduled posting once per day per platform.

- `clipper.py`: the CLI pipeline. Download (yt-dlp) -> transcribe (faster-whisper, 20-min resumable chunks) ->
  pick moments (`opencode run`, 25-min windows, scored, merged) -> render (ffmpeg + ASS captions).
  Every stage skips if its output exists, so re-running resumes. `python clipper.py --selftest` must print `selftest ok`.
- `studio.py` + `studio.html`: Flask web app ("Clipper Studio"). Paste a video + campaign brief -> OpenCode turns the brief
  into a settings JSON (user can edit) -> runs clipper.py -> user approves clips -> each approval takes the next free day per
  platform. Posting via Zernio API (first 2 accounts free), Blotato API (paid), or a free manual to-do list. `python studio.py --selftest`.
- Oracle Cloud Always Free (the current cloud target: no card hold Arnold can't cover): `oracle/deploy.ps1` (from the PC:
  scp code + settings, ssh) runs `oracle/setup.sh` on an Ubuntu Ampere A1 VM: venv, deno, opencode, systemd `clipper`
  service (Studio local mode, clips in-process), Tailscale serve for access. Never run on a real VM yet.
- Google Cloud (serverless, unused: needs a US$50 card hold): `gcp/deploy.ps1` (Cloud Build image, Cloud Run service = web app
  0-1 instance with `--no-cpu-throttling`, Cloud Run job `--clip-job <id>` 4 vCPU/16 GiB started per video via the Run API,
  Cloud Storage bucket mounted at /data, browser uploads via a resumable upload session). Env: GCP_JOB, GCS_BUCKET.
- Azure (serverless, kept but unused: no Azure account): `Dockerfile`, `.github/workflows/image.yml` (builds ghcr.io image), `azure/deploy.ps1`
  (Container Apps: web app scales to zero, event-driven job `--worker-once` 4 vCPU/8 GiB pulls from an Azure Storage queue,
  Azure Files share mounted at /data, browser uploads straight to the share via SAS in 4 MiB ranges). Password via STUDIO_PASSWORD.
- Campaign presets: `*.cmd` + `*-brief.txt` / hooks / captions files (jokoy, charlie, preme, bbno-minecraft, bbno-miku, gaming).

## Key clipper.py flags

`--brief` `--len 15-40` `--model` `--amd` (h264_amf) `--pick-only` `--layout crop|blur|stack --facecam x,y,w,h|auto` (auto = OpenCV Haar face detector, falls back to blur) `--loud`
`--tighten [s]` `--cold-open` `--caption-must "a,b"` `--caption-ban "a,b"` `--watermark png` `--music RANGE --hooks --captions`
`--keep-audio` `--no-caps` `--no-subs` `--no-emoji` `--sfx` `--bleep` `--hook-secs 0` `--top N` `--res 720` `--work DIR`.
Outputs in `work\<name>\clips\`: mp4s, `captions.txt` (human), `clips.jsonl` (for studio).

## Decisions already made (don't undo without asking)

- Clips are human-approved by default. Arnold asked (2026-11-18) for an opt-in "autopilot" setting that auto-approves and
  schedules everything; clips missing a required caption tag still wait for a human.
- Music-video campaigns (bbno$) export silent by default: the official in-app sound must be the only audio. No API can attach
  official sounds, so TikTok posts go in as drafts and Instagram stays manual for those campaigns.
- TikTok posts via Blotato/Zernio are marked branded content (paid promotion disclosure) for campaign jobs.
  Jobs with no brief (own clips, posted as-is) have `sponsored: false` and are not marked.
- Swear words are censored in captions/hooks by default.
- Many campaigns require mostly Tier 1 audiences; a PH-based account may not qualify. Keep flagging this, don't work around it.

## Not yet verified on real infrastructure

- The Docker image build and the real Google Cloud / Azure deploys were never run (tested only with fakes/mocks).
- Real Blotato and Zernio API calls (mocked in tests; Zernio's TikTok `commercialContentType`/`draft` placement is from docs only). Real OpenCode output quality on long briefs.
- `--amd` encoding (no AMD GPU in the test environment).

## Style

Arnold prefers short, direct answers and ready-to-paste PowerShell commands. Keep code minimal; keep the selftests passing.
