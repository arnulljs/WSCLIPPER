@echo off
rem bbno$ x Hatsune Miku remix music video (official YouTube video only).
rem   bbno-miku "https://youtu.be/ZGp-tDSn7Go" --pick-only
rem Extra flags (e.g. --layout blur, --music 0:08-3:05) are passed through and override the preset.
python "%~dp0clipper.py" --music 0- --len 12-20 --hooks "%~dp0bbno-miku-hooks.txt" --captions "%~dp0bbno-miku-captions.txt" --hook-secs 0 --no-caps --amd %*
