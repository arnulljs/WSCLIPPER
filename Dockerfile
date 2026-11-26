# One image, two roles:
#   web page:  default command
#   clip job:  Google Cloud Run job args ["--clip-job", <id>] (set per run by the web page) / Azure args ["--worker-once"]
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg nodejs npm fonts-dejavu-core ca-certificates libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/* && npm install -g opencode-ai && npm cache clean --force
# yt-dlp needs a JavaScript runtime (deno) for YouTube
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt azure-storage-queue azure-storage-file-share
COPY clipper.py studio.py studio.html ./
# /data = the cloud storage (Cloud Storage bucket / Azure Files share): jobs, settings, schedule, whisper models, opencode login
ENV STUDIO_DATA=/data HF_HOME=/data/hf STUDIO_HOST=0.0.0.0 PYTHONUNBUFFERED=1
EXPOSE 8765
ENTRYPOINT ["sh", "-c", "mkdir -p /data ~/.local/share/opencode && cp /data/opencode/auth.json ~/.local/share/opencode/ 2>/dev/null; exec python studio.py --no-browser \"$@\"", "studio"]
