#!/usr/bin/env python3
"""Nexrank1 link resolver prototype.

Purpose: accept a public Facebook / Instagram / Meta Ad Library / YouTube URL,
ask yt-dlp for metadata, then stream only small mono audio to the visitor's
browser. The existing Nexrank1 page then runs Whisper in the browser, so this
server never stores the video and never needs a paid transcription API.

Stdlib only. Requires yt-dlp and ffmpeg on PATH.
Run behind HTTPS (Caddy/Nginx) in production. Never expose this raw port.
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

SECRET = os.environ.get("RESOLVER_SECRET", "").encode()
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "https://nexrank1.com")
MAX_DURATION = int(os.environ.get("MAX_DURATION_SECONDS", "1800"))  # 30 min
MAX_AUDIO_BYTES = int(os.environ.get("MAX_AUDIO_BYTES", str(40 * 1024 * 1024)))
TOKEN_TTL = 600
YTDLP = os.environ.get("YTDLP_BIN", "yt-dlp")
FFMPEG = os.environ.get("FFMPEG_BIN", "ffmpeg")
COOKIES_FILE = os.environ.get("YTDLP_COOKIES_FILE", "")  # optional, server-only
SEMAPHORE = threading.BoundedSemaphore(int(os.environ.get("MAX_CONCURRENT", "2")))
RATE = {}
RATE_LOCK = threading.Lock()

ALLOWED_HOSTS = {
    "facebook.com", "www.facebook.com", "m.facebook.com", "fb.watch",
    "instagram.com", "www.instagram.com",
    "youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be",
    "youtube-nocookie.com", "www.youtube-nocookie.com",
}

def validate_url(raw: str) -> str:
    if not isinstance(raw, str) or len(raw) > 2048:
        raise ValueError("Invalid link")
    u = urlparse(raw.strip())
    if u.scheme != "https" or u.username or u.password:
        raise ValueError("Only a normal https link is allowed")
    host = (u.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise ValueError("Only Facebook, Instagram, Meta Ad Library and YouTube links are allowed")
    try:
        ipaddress.ip_address(host)
        raise ValueError("IP links are not allowed")
    except ValueError as e:
        if str(e) == "IP links are not allowed":
            raise
    if "facebook.com" in host and u.path.startswith("/ads/library"):
        if not re.search(r"(^|&)id=\d+", u.query):
            raise ValueError("Meta Ad Library link must contain the single ad id")
    return raw.strip()

def sign(payload: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode().rstrip("=")
    sig = hmac.new(SECRET, body.encode(), hashlib.sha256).hexdigest()
    return body + "." + sig

def verify(token: str) -> dict:
    body, sig = token.rsplit(".", 1)
    expected = hmac.new(SECRET, body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise ValueError("Bad token")
    payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    if payload.get("exp", 0) < int(time.time()):
        raise ValueError("Token expired, paste the link again")
    payload["url"] = validate_url(payload["url"])
    return payload

def ytdlp_base():
    cmd = [YTDLP, "--no-playlist", "--no-warnings", "--socket-timeout", "20",
           "--retries", "2", "--fragment-retries", "2"]
    if COOKIES_FILE:
        cmd += ["--cookies", COOKIES_FILE]
    return cmd

def probe(url: str) -> dict:
    cmd = ytdlp_base() + ["-J", "--skip-download", url]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    except subprocess.TimeoutExpired:
        raise RuntimeError("Platform took too long. Try again or upload the video.")
    if out.returncode != 0:
        err = (out.stderr or "").lower()
        if "login" in err or "cookies" in err or "not available" in err:
            raise RuntimeError("This link needs login on the platform side. Upload the video instead.")
        raise RuntimeError("Could not read this link. It may be private, removed, or blocked.")
    info = json.loads(out.stdout)
    if info.get("is_live"):
        raise RuntimeError("Live streams are not supported")
    duration = info.get("duration")
    if duration and duration > MAX_DURATION:
        raise RuntimeError("Video is longer than 30 minutes")
    return {"title": info.get("title") or "Video", "duration": duration,
            "extractor": info.get("extractor_key") or info.get("extractor")}

def stream_audio(url: str, wfile):
    """yt-dlp best audio -> ffmpeg 16kHz mono mp3 -> HTTP response."""
    dl = subprocess.Popen(
        ytdlp_base() + ["-f", "bestaudio/best", "-o", "-", url],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    ff = subprocess.Popen(
        [FFMPEG, "-hide_banner", "-loglevel", "error", "-i", "pipe:0",
         "-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "32k",
         "-f", "mp3", "pipe:1"],
        stdin=dl.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if dl.stdout:
        dl.stdout.close()
    sent = 0
    try:
        while True:
            chunk = ff.stdout.read(65536)
            if not chunk:
                break
            sent += len(chunk)
            if sent > MAX_AUDIO_BYTES:
                raise RuntimeError("Audio too large")
            wfile.write(chunk)
    finally:
        for p in (ff, dl):
            try:
                p.kill()
            except Exception:
                pass
    return sent

class Handler(BaseHTTPRequestHandler):
    server_version = "Nexrank1Resolver/0.1"
    def log_message(self, fmt, *args):  # do not log URLs or tokens
        pass
    def cors(self):
        self.send_header("Access-Control-Allow-Origin", ALLOWED_ORIGIN)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Vary", "Origin")
    def json_reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code); self.cors()
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def rate_ok(self):
        ip = self.client_address[0]
        now = int(time.time())
        with RATE_LOCK:
            hits = [t for t in RATE.get(ip, []) if now - t < 3600]
            if len(hits) >= 20:
                return False
            hits.append(now); RATE[ip] = hits; return True
    def do_OPTIONS(self):
        self.send_response(204); self.cors(); self.end_headers()
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            return self.json_reply(200, {"ok": True})
        if parsed.path != "/audio":
            return self.json_reply(404, {"error": "Not found"})
        if not SECRET:
            return self.json_reply(500, {"error": "Server not configured"})
        try:
            payload = verify(parse_qs(parsed.query).get("token", [""])[0])
        except Exception as e:
            return self.json_reply(400, {"error": str(e)})
        if not SEMAPHORE.acquire(timeout=5):
            return self.json_reply(429, {"error": "Busy, try again in a minute"})
        try:
            self.send_response(200); self.cors()
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            stream_audio(payload["url"], self.wfile)
        except Exception:
            pass  # headers already sent; browser sees a short/failed audio blob
        finally:
            SEMAPHORE.release()
    def do_POST(self):
        if urlparse(self.path).path != "/resolve":
            return self.json_reply(404, {"error": "Not found"})
        if not SECRET:
            return self.json_reply(500, {"error": "Server not configured"})
        if not self.rate_ok():
            return self.json_reply(429, {"error": "Too many links this hour"})
        try:
            length = min(int(self.headers.get("Content-Length", "0")), 8192)
            data = json.loads(self.rfile.read(length) or b"{}")
            url = validate_url(data.get("url", ""))
            if not SEMAPHORE.acquire(timeout=5):
                return self.json_reply(429, {"error": "Busy, try again in a minute"})
            try:
                meta = probe(url)
            finally:
                SEMAPHORE.release()
            token = sign({"url": url, "exp": int(time.time()) + TOKEN_TTL})
            return self.json_reply(200, {"ok": True, **meta, "audio_path": "/audio?token=" + token})
        except ValueError as e:
            return self.json_reply(400, {"error": str(e)})
        except RuntimeError as e:
            return self.json_reply(422, {"error": str(e)})
        except Exception:
            return self.json_reply(500, {"error": "Resolver failed"})

if __name__ == "__main__":
    if not SECRET:
        raise SystemExit("Set RESOLVER_SECRET first")
    ThreadingHTTPServer(("127.0.0.1", int(os.environ.get("PORT", "8787"))), Handler).serve_forever()
