@echo off
rem Charlie Berens campaign preset. Examples:
rem   charlie Z:\charlie\*.mp4 --pick-only
rem   charlie Z:\charlie\*.mp4
rem Any extra flags you add (e.g. --layout blur, -n 8) are passed through and override the preset.
python "%~dp0clipper.py" --brief "%~dp0charlie-brief.txt" --len 15-45 --tighten --cold-open --hook-secs 0 --caption-must "Charlie Berens,tour,charlieberens.com" --model opencode/big-pickle --amd %*
