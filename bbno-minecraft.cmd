@echo off
rem bbno$ "Why Am I Like This" Minecraft music video. The music video starts at 4:26 in the content file.
rem   bbno-minecraft "Z:\bbno\content-file.mp4" --pick-only
rem Extra flags (e.g. --layout blur, -n 8) are passed through and override the preset.
python "%~dp0clipper.py" --music 4:26- --len 12-20 --hooks "%~dp0bbno-minecraft-hooks.txt" --captions "%~dp0bbno-minecraft-captions.txt" --hook-secs 0 --no-caps --amd %*
