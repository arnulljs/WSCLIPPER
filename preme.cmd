@echo off
rem Preme x Deen x AB campaign preset. Save the campaign watermark next to this file as preme-watermark.png.
rem   preme "https://kick.com/preme/videos/<id>" --pick-only
rem   preme Z:\preme\vod.mp4
rem Extra flags (e.g. --top 25, --layout crop) are passed through and override the preset.
python "%~dp0clipper.py" --brief "%~dp0preme-brief.txt" --watermark "%~dp0preme-watermark.png" --layout blur --len 20-60 --tighten 0.8 --loud --hook-secs 0 --top 15 --caption-must "Preme" --caption-ban "Drake" --model opencode/big-pickle --amd %*
