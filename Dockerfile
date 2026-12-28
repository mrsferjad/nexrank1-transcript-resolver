FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates \
 && pip install --no-cache-dir -U yt-dlp \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY resolver.py .
USER nobody
EXPOSE 8787
CMD ["python3", "resolver.py"]
