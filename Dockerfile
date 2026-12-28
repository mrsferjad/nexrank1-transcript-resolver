FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
    && pip install --no-cache-dir -U yt-dlp faster-whisper \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /app
RUN python3 -c "from faster_whisper import WhisperModel; WhisperModel('base.en', device='cpu', compute_type='int8', download_root='/app/models')" \
    && chmod -R a+rX /app/models
COPY resolver.py .
ENV HF_HOME=/tmp/hf WHISPER_MODEL=base.en WHISPER_DOWNLOAD_ROOT=/app/models
USER nobody
EXPOSE 8787
CMD ["python3", "resolver.py"]
