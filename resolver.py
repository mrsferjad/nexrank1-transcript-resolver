#!/usr/bin/env python3
import base64, hashlib, hmac, json, os, re, subprocess, tempfile, threading, time, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse
SECRET=os.environ.get('RESOLVER_SECRET','')
ALLOWED_ORIGIN=os.environ.get('ALLOWED_ORIGIN','https://nexrank1.com')
TOKEN_TTL=900
MAX_DURATION=20*60
ALLOWED_HOSTS=('facebook.com','fb.watch','instagram.com','meta.com','youtube.com','youtu.be')
SEMAPHORE=threading.BoundedSemaphore(1)
RATE={}; RATE_LOCK=threading.Lock(); MODELS={}; MODELS_LOCK=threading.Lock()
LANGS={'en':'en','english':'en','ur':'ur','urdu':'ur','hi':'hi','hindi':'hi','es':'es','spanish':'es','ar':'ar','arabic':'ar','zh':'zh','chinese':'zh'}
LANG_NAMES={'en':'english','ur':'urdu','hi':'hindi','es':'spanish','ar':'arabic','zh':'chinese'}
NO_SPEECH='No speech was found in that media. If it has music only, or the link is restricted, upload the video instead.'
BROWSER_UA='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36'
def b64e(raw):
    return base64.urlsafe_b64encode(raw).decode().rstrip('=')
def b64d(text):
    return base64.urlsafe_b64decode(text+'='*(-len(text)%4))
def sign(payload):
    body=b64e(json.dumps(payload,separators=(',',':')).encode())
    return body+'.'+hmac.new(SECRET.encode(),body.encode(),hashlib.sha256).hexdigest()
def verify(token):
    body,sig=token.rsplit('.',1)
    expected=hmac.new(SECRET.encode(),body.encode(),hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig,expected): raise ValueError('Bad token')
    payload=json.loads(b64d(body))
    if int(payload.get('exp',0))<int(time.time()): raise ValueError('Token expired, generate the transcript again')
    return payload
def validate_url(url):
    url=(url or '').strip(); parsed=urlparse(url); host=(parsed.hostname or '').lower()
    if parsed.scheme not in ('http','https') or not any(host==h or host.endswith('.'+h) for h in ALLOWED_HOSTS):
        raise ValueError('Only public Facebook, Instagram, Meta or YouTube links are supported here. Upload the video instead.')
    return url
def yt_dlp_args():
    return ['yt-dlp','--no-playlist','--no-warnings','--socket-timeout','30','--extractor-args','youtube:player_client=android,ios,tv,web']
def probe(url):
    proc=subprocess.run(yt_dlp_args()+['-J','--skip-download',url],capture_output=True,text=True,timeout=90)
    if proc.returncode!=0:
        err=(proc.stderr or '').lower()
        if 'login' in err or 'private' in err or 'sign in' in err: raise RuntimeError('This link needs login on the platform side. Upload the video instead.')
        raise RuntimeError('That link could not be read. Make sure the post is public, or upload the video.')
    info=json.loads(proc.stdout); duration=info.get('duration')
    if duration and duration>MAX_DURATION: raise RuntimeError('That video is longer than 20 minutes. Please use a shorter clip.')
    return {'title':info.get('title'),'duration':duration,'extractor':info.get('extractor_key')}
def stream_audio(url,out):
    yt=subprocess.Popen(yt_dlp_args()+['-f','bestaudio/best','-o','-',url],stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    ff=subprocess.Popen(['ffmpeg','-hide_banner','-loglevel','error','-i','pipe:0','-vn','-ac','1','-ar','16000','-b:a','48k','-f','mp3','pipe:1'],stdin=yt.stdout,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL)
    yt.stdout.close()
    while True:
        chunk=ff.stdout.read(65536)
        if not chunk: break
        out.write(chunk)
    ff.wait(timeout=300); yt.wait(timeout=30)
def get_model(language):
    name='base.en' if language=='en' else 'base'
    with MODELS_LOCK:
        if name not in MODELS:
            from faster_whisper import WhisperModel
            MODELS[name]=WhisperModel(name,device='cpu',compute_type='int8',cpu_threads=2,download_root=os.environ.get('WHISPER_DOWNLOAD_ROOT','/app/models'))
        return MODELS[name]
def decode_audio(path):
    import numpy as np
    proc=subprocess.run(['ffmpeg','-hide_banner','-loglevel','error','-i',path,'-vn','-ac','1','-ar','16000','-f','s16le','pipe:1'],capture_output=True,timeout=300)
    if proc.returncode!=0 or len(proc.stdout)<3200: raise RuntimeError('That media could not be read. Upload the video instead.')
    return np.frombuffer(proc.stdout,dtype=np.int16).astype(np.float32)/32768.0
def transcribe_file(path,language='en',translate=False):
    model=get_model(language)
    segments,info=model.transcribe(decode_audio(path),language=None if language=='en' else language,task='translate' if translate else 'transcribe',beam_size=5,vad_filter=False,condition_on_previous_text=False)
    out=[]
    for s in segments:
        text=' '.join((s.text or '').split())
        if text: out.append({'start':round(s.start,2),'end':round(s.end,2),'text':text})
    return out
def download_audio(url,directory):
    meta=probe(url); path=os.path.join(directory,'audio.mp3')
    with open(path,'wb') as f: stream_audio(url,f)
    if os.path.getsize(path)<1000: raise RuntimeError('No audio could be downloaded from that link. Upload the video instead.')
    return path,meta
def http_open(url,headers=None,timeout=20):
    req=urllib.request.Request(url,headers=headers or {'User-Agent':BROWSER_UA})
    return urllib.request.urlopen(req,timeout=timeout)
def instagram_code(url):
    host=(urlparse(url).hostname or '').lower()
    if not (host=='instagram.com' or host.endswith('.instagram.com')): return None
    m=re.search(r'/(?:reel|reels|p|tv)/([A-Za-z0-9_-]+)',urlparse(url).path)
    return m.group(1) if m else None
def instagram_embed_download(url,directory):
    code=instagram_code(url)
    if not code: raise RuntimeError('That Instagram link could not be read. Upload the video instead.')
    embed='https://www.instagram.com/reel/'+code+'/embed/captioned/'
    with http_open(embed,{'User-Agent':BROWSER_UA},timeout=20) as resp:
        page=resp.read(5000000).decode('utf-8','ignore')
    m=re.search(r'video_url.{0,12}?(https:.*?)(?:\\"|")',page,re.S)
    if not m: raise RuntimeError('This Instagram reel could not be read. Make sure it is public, or upload the video instead.')
    video_url=m.group(1).replace('\\/','/').replace('&amp;','&')
    video_url=re.sub(r'\\u([0-9a-fA-F]{4})',lambda x: chr(int(x.group(1),16)),video_url)
    path=os.path.join(directory,'instagram.mp4'); total=0
    with http_open(video_url,{'User-Agent':'Mozilla/5.0','Referer':'https://www.instagram.com/'},timeout=20) as resp, open(path,'wb') as f:
        while True:
            chunk=resp.read(262144)
            if not chunk: break
            total+=len(chunk)
            if total>200*1024*1024: raise RuntimeError('That video is too large. Upload a shorter clip instead.')
            f.write(chunk)
    if total<1000: raise RuntimeError('No video could be downloaded from that Instagram link. Upload the video instead.')
    return path
def youtube_id(url):
    parsed=urlparse(url); host=(parsed.hostname or '').lower()
    if host=='youtu.be' or host.endswith('.youtu.be'):
        parts=[p for p in parsed.path.split('/') if p]
        return parts[0] if parts and re.fullmatch(r'[A-Za-z0-9_-]{6,}',parts[0]) else None
    if not (host=='youtube.com' or host.endswith('.youtube.com')): return None
    vid=parse_qs(parsed.query).get('v',[''])[0]
    if re.fullmatch(r'[A-Za-z0-9_-]{6,}',vid or ''): return vid
    m=re.search(r'/(?:shorts|live|embed|v)/([A-Za-z0-9_-]{6,})',parsed.path)
    return m.group(1) if m else None
def vtt_time(parts):
    h=int(parts[0] or 0); return round(h*3600+int(parts[1])*60+int(parts[2])+int((parts[3]+'000')[:3])/1000,2)
def parse_vtt(text):
    out=[]; lines=text.replace('\r','').split('\n'); i=0
    stamp=r'(?:(\d+):)?(\d{1,2}):(\d{2})[.,](\d{1,3})'
    while i<len(lines):
        m=re.match(stamp+r'\s*-->\s*'+stamp,lines[i].strip())
        if not m: i+=1; continue
        start=vtt_time(m.groups()[:4]); end=vtt_time(m.groups()[4:]); i+=1; parts=[]
        while i<len(lines) and lines[i].strip():
            parts.append(re.sub(r'<[^>]+>','',lines[i]).strip()); i+=1
        caption=' '.join(' '.join(parts).split())
        caption=caption.replace('&amp;','&').replace('&lt;','<').replace('&gt;','>').replace('&quot;','"').replace('&#39;',"'")
        if caption and (not out or out[-1]['text']!=caption): out.append({'start':start,'end':end,'text':caption})
    # YouTube auto captions are rolling: a long cue repeats the previous
    # line plus new words, then an ultra-short cue carries the clean new
    # fragment. When those short cues dominate, keep only them so the
    # transcript does not repeat every line three times.
    short=[s for s in out if s['end']-s['start']<0.1]
    if len(short)>=10 and len(short)>=len(out)*0.3:
        merged=[]
        for idx,s in enumerate(short):
            end=short[idx+1]['start'] if idx+1<len(short) else s['start']+2
            if merged and len(merged[-1]['text'].split())<18 and s['start']-merged[-1]['start']<15:
                merged[-1]['text']=(merged[-1]['text']+' '+s['text']).strip()
                merged[-1]['end']=round(end,2)
            else:
                merged.append({'start':s['start'],'end':round(end,2),'text':s['text']})
        return merged
    return out
def invidious_instances():
    instances=['https://yt.chocolatemoo53.com']
    try:
        with http_open('https://api.invidious.io/instances.json?sort_by=type,users',{'User-Agent':'Mozilla/5.0'},timeout=10) as resp:
            data=json.loads(resp.read(2000000).decode('utf-8','ignore'))
        for item in data:
            info=item[1] if isinstance(item,list) and len(item)>1 and isinstance(item[1],dict) else {}
            uri=str(info.get('uri') or '').rstrip('/')
            if info.get('api') and uri.startswith('https://') and uri not in instances: instances.append(uri)
            if len(instances)>=9: break
    except Exception: pass
    return instances
def invidious_captions(video_id,language='en'):
    wanted=LANG_NAMES.get(language,language)
    # The public Invidious instance is intermittent: the same video can
    # fail once and succeed seconds later. Retry before falling back to
    # yt-dlp, which YouTube usually bot-blocks from datacenter IPs.
    for attempt in range(3):
        if attempt: time.sleep(attempt*1.5)
        for base in invidious_instances():
            try:
                with http_open(base+'/api/v1/captions/'+video_id,{'User-Agent':'Mozilla/5.0'},timeout=15) as resp:
                    data=json.loads(resp.read(2000000).decode('utf-8','ignore'))
                tracks=data.get('captions') or []
                if not tracks: continue
                def matches(track,code,name):
                    label=str(track.get('label') or '').lower(); lang=str(track.get('language_code') or track.get('languageCode') or '').lower()
                    return lang==code or lang.startswith(code+'-') or label==name or label.startswith(name+' ')
                track=next((t for t in tracks if matches(t,language,wanted)),None)
                if track is None: track=next((t for t in tracks if matches(t,'en','english')),tracks[0])
                label=track.get('label')
                if not label: continue
                track_url=str(track.get('url') or '')
                caption_url=base+track_url if track_url.startswith('/') else base+'/api/v1/captions/'+video_id+'?label='+quote(str(label))
                with http_open(caption_url,{'User-Agent':'Mozilla/5.0'},timeout=15) as resp:
                    segs=parse_vtt(resp.read(5000000).decode('utf-8','ignore'))
                if segs: return segs
            except Exception: continue
    return None
def transcribe_url(url,language,translate,directory):
    vid=youtube_id(url)
    if vid:
        segs=invidious_captions(vid,language)
        if segs: return segs,{'title':None,'duration':None}
        try:
            apath,meta=download_audio(url,directory)
        except RuntimeError as e:
            if 'longer than 20 minutes' in str(e): raise
            raise RuntimeError('That YouTube video could not be read. Make sure it is public and has captions, or upload the video instead.')
        return transcribe_file(apath,language,translate),meta
    if instagram_code(url):
        try:
            apath=instagram_embed_download(url,directory)
            return transcribe_file(apath,language,translate),{'title':None,'duration':None}
        except Exception:
            try:
                apath,meta=download_audio(url,directory)
            except Exception:
                raise RuntimeError('This Instagram reel could not be read. Make sure it is public, or upload the video instead.')
            return transcribe_file(apath,language,translate),meta
    apath,meta=download_audio(url,directory)
    return transcribe_file(apath,language,translate),meta
class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args): pass
    def cors(self):
        self.send_header('Access-Control-Allow-Origin',ALLOWED_ORIGIN)
        self.send_header('Access-Control-Allow-Methods','GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers','Content-Type')
        self.send_header('Vary','Origin')
    def json_reply(self,code,obj):
        body=json.dumps(obj).encode()
        self.send_response(code); self.cors()
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def rate_ok(self):
        ip=self.client_address[0]; now=int(time.time())
        with RATE_LOCK:
            hits=[t for t in RATE.get(ip,[]) if now-t<3600]
            if len(hits)>=30: return False
            hits.append(now); RATE[ip]=hits; return True
    def do_OPTIONS(self):
        self.send_response(204); self.cors(); self.end_headers()
    def do_GET(self):
        parsed=urlparse(self.path)
        if parsed.path=='/health': return self.json_reply(200,{'ok':True,'transcribe':True})
        if parsed.path!='/audio': return self.json_reply(404,{'error':'Not found'})
        if not SECRET: return self.json_reply(500,{'error':'Server not configured'})
        try: payload=verify(parse_qs(parsed.query).get('token',[''])[0])
        except Exception as e: return self.json_reply(400,{'error':str(e)})
        if not SEMAPHORE.acquire(timeout=5): return self.json_reply(429,{'error':'Busy, try again in a minute'})
        try:
            self.send_response(200); self.cors()
            self.send_header('Content-Type','audio/mpeg'); self.send_header('Cache-Control','no-store'); self.end_headers()
            stream_audio(payload['url'],self.wfile)
        except Exception: pass
        finally: SEMAPHORE.release()
    def do_POST(self):
        path=urlparse(self.path).path
        if path not in ('/resolve','/transcribe','/transcribe-upload'): return self.json_reply(404,{'error':'Not found'})
        if not SECRET: return self.json_reply(500,{'error':'Server not configured'})
        if not self.rate_ok(): return self.json_reply(429,{'error':'Too many links this hour'})
        if not SEMAPHORE.acquire(timeout=30): return self.json_reply(429,{'error':'Busy, try again in a minute'})
        try:
            if path=='/transcribe-upload':
                length=min(int(self.headers.get('Content-Length','0')),200*1024*1024)
                raw=self.rfile.read(length); ctype=self.headers.get('Content-Type','')
                boundary=ctype.split('boundary=')[-1].strip().encode()
                file_bytes=b''; language='en'; translate=False
                for part in raw.split(b'--'+boundary):
                    if b'name="file"' in part: file_bytes=part.split(bytes([13,10,13,10]),1)[-1].rstrip(bytes([13,10]))
                    elif b'name="language"' in part: language=LANGS.get(part.split(bytes([13,10,13,10]),1)[-1].strip().decode(errors='ignore').lower(),'en')
                    elif b'name="translate"' in part: translate=b'true' in part.lower()
                if len(file_bytes)<1000: return self.json_reply(400,{'error':'Choose a video or audio file first.'})
                with tempfile.TemporaryDirectory() as td:
                    fpath=os.path.join(td,'upload.bin')
                    with open(fpath,'wb') as f: f.write(file_bytes)
                    segs=transcribe_file(fpath,language,translate)
                if not segs: return self.json_reply(422,{'error':NO_SPEECH})
                return self.json_reply(200,{'ok':True,'segments':segs,'text':' '.join(s['text'] for s in segs)})
            length=min(int(self.headers.get('Content-Length','0')),8192)
            data=json.loads(self.rfile.read(length) or b'{}')
            url=validate_url(data.get('url',''))
            if path=='/transcribe':
                language=LANGS.get(str(data.get('language') or 'en').lower(),'en')
                with tempfile.TemporaryDirectory() as td:
                    segs,meta=transcribe_url(url,language,bool(data.get('translate')),td)
                if not segs: return self.json_reply(422,{'error':NO_SPEECH})
                return self.json_reply(200,{'ok':True,'title':meta.get('title'),'duration':meta.get('duration'),'segments':segs,'text':' '.join(s['text'] for s in segs)})
            meta=probe(url); token=sign({'url':url,'exp':int(time.time())+TOKEN_TTL})
            return self.json_reply(200,{'ok':True,**meta,'audio_path':'/audio?token='+token})
        except ValueError as e: return self.json_reply(400,{'error':str(e)})
        except RuntimeError as e: return self.json_reply(422,{'error':str(e)})
        except Exception as e: return self.json_reply(500,{'error':'Transcription failed: '+str(e)})
        finally: SEMAPHORE.release()
if __name__=='__main__':
    if not SECRET: raise SystemExit('Set RESOLVER_SECRET first')
    ThreadingHTTPServer(('0.0.0.0',int(os.environ.get('PORT','8787'))),Handler).serve_forever()
