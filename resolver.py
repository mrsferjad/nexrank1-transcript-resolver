#!/usr/bin/env python3
import base64, hashlib, hmac, json, os, re, subprocess, tempfile, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

SECRET = os.environ.get('RESOLVER_SECRET', '')
ALLOWED_ORIGIN = os.environ.get('ALLOWED_ORIGIN', 'https://nexrank1.com')
TOKEN_TTL = 900
MAX_DURATION = 20 * 60
ALLOWED_HOSTS = ('facebook.com','fb.watch','instagram.com','meta.com','youtube.com','youtu.be')
SEMAPHORE = threading.BoundedSemaphore(2)
RATE = {}
RATE_LOCK = threading.Lock()
MODELS = {}
MODELS_LOCK = threading.Lock()
LANGS = {'en':'en','english':'en','ur':'ur','urdu':'ur','hi':'hi','hindi':'hi','es':'es','spanish':'es','ar':'ar','arabic':'ar','zh':'zh','chinese':'zh'}

def b64e(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')
def b64d(text):
    return base64.urlsafe_b64decode(text + '=' * (-len(text) % 4))
def sign(payload):
    body = b64e(json.dumps(payload, separators=(',',':')).encode())
    sig = hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
    return body + '.' + sig
def verify(token):
    body, sig = token.rsplit('.', 1)
    expected = hmac.new(SECRET.encode(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise ValueError('Bad token')
    payload = json.loads(b64d(body))
    if int(payload.get('exp', 0)) < int(time.time()):
        raise ValueError('Token expired, generate the transcript again')
    return payload
def validate_url(url):
    url = (url or '').strip()
    parsed = urlparse(url)
    host = (parsed.hostname or '').lower()
    if parsed.scheme not in ('http','https') or not any(host == h or host.endswith('.' + h) for h in ALLOWED_HOSTS):
        raise ValueError('Only public Facebook, Instagram, Meta or YouTube links are supported here. Upload the video instead.')
    return url
def yt_dlp_args():
    return ['yt-dlp','--no-playlist','--no-warnings','--socket-timeout','30']
def probe(url):
    proc = subprocess.run(yt_dlp_args() + ['-J','--skip-download',url], capture_output=True, text=True, timeout=90)
    if proc.returncode != 0:
        err = (proc.stderr or '').lower()
        if 'login' in err or 'private' in err or 'sign in' in err:
            raise RuntimeError('This link needs login on the platform side. Upload the video instead.')
        raise RuntimeError('That link could not be read. Make sure the post is public, or upload the video.')
    info = json.loads(proc.stdout)
    duration = info.get('duration')
    if duration and duration > MAX_DURATION:
        raise RuntimeError('That video is longer than 20 minutes. Please use a shorter clip.')
    return {'title': info.get('title'), 'duration': duration, 'extractor': info.get('extractor_key')}
def stream_audio(url, out):
    yt = subprocess.Popen(yt_dlp_args() + ['-f','bestaudio/best','-o','-',url], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    ff = subprocess.Popen(['ffmpeg','-hide_banner','-loglevel','error','-i','pipe:0','-vn','-ac','1','-ar','16000','-b:a','48k','-f','mp3','pipe:1'], stdin=yt.stdout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    yt.stdout.close()
    while True:
        chunk = ff.stdout.read(65536)
        if not chunk:
            break
        out.write(chunk)
    ff.wait(timeout=300)
    yt.wait(timeout=30)
def get_model(language):
    name = 'base.en' if language == 'en' else 'base'
    with MODELS_LOCK:
        if name not in MODELS:
            from faster_whisper import WhisperModel
            MODELS[name] = WhisperModel(name, device='cpu', compute_type='int8', download_root=os.environ.get('WHISPER_DOWNLOAD_ROOT','/app/models'))
        return MODELS[name]
def decode_audio(path):     import numpy as np     proc = subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-i',path,'-vn','-ac','1','-ar','16000','-f','s16le','pipe:1'], capture_output=True, timeout=300)     if proc.returncode != 0 or len(proc.stdout) < 3200:         raise RuntimeError('That media could not be read. Upload the video instead.')     return np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0 def transcribe_file(path, language='en', translate=False):
    model = get_model(language)
    segments, info = model.transcribe(decode_audio(path), language=None if language == 'en' else language, task='translate' if translate else 'transcribe', beam_size=5, vad_filter=True, condition_on_previous_text=False)
    out = []
    for s in segments:
        text = ' '.join((s.text or '').split())
        if text:
            out.append({'start': round(s.start, 2), 'end': round(s.end, 2), 'text': text})
    return out
def download_audio(url, directory):
    meta = probe(url)
    path = os.path.join(directory, 'audio.mp3')
    with open(path, 'wb') as f:
        stream_audio(url, f)
    if os.path.getsize(path) < 1000:
        raise RuntimeError('No audio could be downloaded from that link. Upload the video instead.')
    return path, meta

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass
    def cors(self):
        self.send_header('Access-Control-Allow-Origin', ALLOWED_ORIGIN)
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Vary', 'Origin')
    def json_reply(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code); self.cors()
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def rate_ok(self):
        ip = self.client_address[0]
        now = int(time.time())
        with RATE_LOCK:
            hits = [t for t in RATE.get(ip, []) if now - t < 3600]
            if len(hits) >= 30:
                return False
            hits.append(now); RATE[ip] = hits; return True
    def do_OPTIONS(self):
        self.send_response(204); self.cors(); self.end_headers()
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == '/health':
            return self.json_reply(200, {'ok': True, 'transcribe': True})
        if parsed.path != '/audio':
            return self.json_reply(404, {'error': 'Not found'})
        if not SECRET:
            return self.json_reply(500, {'error': 'Server not configured'})
        try:
            payload = verify(parse_qs(parsed.query).get('token', [''])[0])
        except Exception as e:
            return self.json_reply(400, {'error': str(e)})
        if not SEMAPHORE.acquire(timeout=5):
            return self.json_reply(429, {'error': 'Busy, try again in a minute'})
        try:
            self.send_response(200); self.cors()
            self.send_header('Content-Type', 'audio/mpeg')
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            stream_audio(payload['url'], self.wfile)
        except Exception:
            pass
        finally:
            SEMAPHORE.release()
    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ('/resolve', '/transcribe', '/transcribe-upload'):
            return self.json_reply(404, {'error': 'Not found'})
        if not SECRET:
            return self.json_reply(500, {'error': 'Server not configured'})
        if not self.rate_ok():
            return self.json_reply(429, {'error': 'Too many links this hour'})
        if not SEMAPHORE.acquire(timeout=5):
            return self.json_reply(429, {'error': 'Busy, try again in a minute'})
        try:
            if path == '/transcribe-upload':
                length = min(int(self.headers.get('Content-Length', '0')), 200 * 1024 * 1024)
                raw = self.rfile.read(length)
                ctype = self.headers.get('Content-Type', '')
                boundary = ctype.split('boundary=')[-1].strip().encode()
                parts = raw.split(b'--' + boundary)
                file_bytes = b''; language = 'en'; translate = False
                for part in parts:
                    if b'name="file"' in part:
                        file_bytes = part.split(b'\r\n\r\n', 1)[-1].rstrip(b'\r\n')
                    elif b'name="language"' in part:
                        language = LANGS.get(part.split(b'\r\n\r\n', 1)[-1].strip().decode(errors='ignore').lower(), 'en')
                    elif b'name="translate"' in part:
                        translate = b'true' in part.lower()
                if len(file_bytes) < 1000:
                    return self.json_reply(400, {'error': 'Choose a video or audio file first.'})
                with tempfile.TemporaryDirectory() as td:
                    fpath = os.path.join(td, 'upload.bin')
                    with open(fpath, 'wb') as f:
                        f.write(file_bytes)
                    segs = transcribe_file(fpath, language, translate)
                return self.json_reply(200, {'ok': True, 'segments': segs, 'text': ' '.join(s['text'] for s in segs)})
            length = min(int(self.headers.get('Content-Length', '0')), 8192)
            data = json.loads(self.rfile.read(length) or b'{}')
            url = validate_url(data.get('url', ''))
            if path == '/transcribe':
                language = LANGS.get(str(data.get('language') or 'en').lower(), 'en')
                with tempfile.TemporaryDirectory() as td:
                    apath, meta = download_audio(url, td)
                    segs = transcribe_file(apath, language, bool(data.get('translate')))
                return self.json_reply(200, {'ok': True, 'title': meta.get('title'), 'duration': meta.get('duration'), 'segments': segs, 'text': ' '.join(s['text'] for s in segs)})
            meta = probe(url)
            token = sign({'url': url, 'exp': int(time.time()) + TOKEN_TTL})
            return self.json_reply(200, {'ok': True, **meta, 'audio_path': '/audio?token=' + token})
        except ValueError as e:
            return self.json_reply(400, {'error': str(e)})
        except RuntimeError as e:
            return self.json_reply(422, {'error': str(e)})
        except Exception as e:
            return self.json_reply(500, {'error': 'Transcription failed: ' + str(e)})
        finally:
            SEMAPHORE.release()

if __name__ == '__main__':
    if not SECRET:
        raise SystemExit('Set RESOLVER_SECRET first')
    ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('PORT', '8787'))), Handler).serve_forever()
