import os, sys, re, json, tempfile, subprocess, threading, shutil, time, hmac, unicodedata
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from collections import defaultdict, deque

ROOT = Path(__file__).resolve().parent
MAX_BYTES = 80 * 1024 * 1024
MAX_DURATION = 900
SLOTS = threading.BoundedSemaphore(1)
RATE = defaultdict(deque)
LOCK = threading.Lock()
ACCESS_CODE = os.environ.get('ACCESS_CODE', '')
class UserError(Exception): pass

def normalize_url(raw):
    if not isinstance(raw, str) or len(raw) > 2000: raise UserError('Link tidak valid.')
    try:
        u = urlsplit(raw.strip()); host = (u.hostname or '').lower(); port = u.port
    except ValueError: raise UserError('Link tidak valid.')
    if u.scheme != 'https' or u.username or u.password or port not in (None,443): raise UserError('Gunakan link HTTPS resmi.')
    path = u.path
    if host in ('youtube.com','www.youtube.com','m.youtube.com'):
        vid = parse_qs(u.query).get('v',[''])[0] if path == '/watch' else (path.split('/')[2] if re.fullmatch(r'/(shorts|live)/[A-Za-z0-9_-]{11}/?',path) else '')
        if re.fullmatch(r'[A-Za-z0-9_-]{11}',vid): return 'https://www.youtube.com/watch?v='+vid
    if host == 'youtu.be' and re.fullmatch(r'/[A-Za-z0-9_-]{11}/?',path): return 'https://www.youtube.com/watch?v='+path.strip('/')
    if host in ('tiktok.com','www.tiktok.com','m.tiktok.com') and re.fullmatch(r'/@[A-Za-z0-9_.-]+/video/\d{5,}/?',path): return 'https://www.tiktok.com'+path.rstrip('/')
    if host in ('vm.tiktok.com','vt.tiktok.com') and re.fullmatch(r'/[A-Za-z0-9]+/?',path): return 'https://'+host+path
    if host in ('tiktok.com','www.tiktok.com') and re.fullmatch(r'/t/[A-Za-z0-9]+/?',path): return 'https://www.tiktok.com'+path
    if host in ('instagram.com','www.instagram.com','m.instagram.com') and re.fullmatch(r'/(reel|reels|p|tv)/[A-Za-z0-9_-]+/?',path): return 'https://www.instagram.com'+path.rstrip('/')+'/'
    raise UserError('Tempel link video YouTube, TikTok, atau Instagram yang didukung.')

def run(args, timeout):
    try:
        p = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired: raise UserError('Waktu proses habis. Coba video yang lebih pendek.')
    if p.returncode:
        print('Media process failed:',p.stderr[-1000:],file=sys.stderr,flush=True)
        raise UserError('Media tidak dapat diproses. Pastikan video publik, diizinkan untuk diunduh, dan masih tersedia.')
    return p.stdout

def convert(url, fmt, quality, folder):
    base = [sys.executable,'-m','yt_dlp','--ignore-config','--no-playlist','--no-cache-dir','--socket-timeout','12','--retries','1','--extractor-retries','1','--no-warnings']
    info = json.loads(run(base+['--skip-download','--dump-single-json','--',url],40))
    if info.get('_type') in ('playlist','multi_video') or info.get('is_live') or info.get('live_status') in ('is_live','is_upcoming'):
        raise UserError('Hanya satu video, bukan playlist atau siaran langsung.')
    duration=info.get('duration')
    if not isinstance(duration,(int,float)) or not 0 < duration <= MAX_DURATION: raise UserError('Durasi harus diketahui dan maksimal 15 menit.')
    if fmt == 'mp3': selector='bestaudio/best'
    else: selector=f'bestvideo[height<={quality}][vcodec^=avc1]+bestaudio[ext=m4a]/best[height<={quality}][ext=mp4]/bestvideo[height<={quality}]+bestaudio/best[height<={quality}]'
    run(base+['--max-filesize',str(MAX_BYTES),'--match-filter',f'duration <= {MAX_DURATION} & !is_live','-f',selector,'--merge-output-format','mkv','-o',str(folder/'source.%(ext)s'),'--',url],100)
    files=[p for p in folder.glob('source.*') if p.is_file() and p.suffix not in ('.part','.ytdl','.json')]
    if len(files)!=1 or files[0].stat().st_size > MAX_BYTES: raise UserError('Video terlalu besar atau tidak tersedia.')
    source=files[0]; out=folder/('hasil.'+fmt)
    encode(source,out,fmt,quality)
    title=unicodedata.normalize('NFKD',str(info.get('title') or 'media')).encode('ascii','ignore').decode()
    title=re.sub(r'[^A-Za-z0-9 _.-]+','',title).strip(' .')[:100] or 'media'
    return out,title+'.'+fmt

def encode(source,out,fmt,quality):
    args=['ffmpeg','-nostdin','-hide_banner','-loglevel','error','-y','-i',str(source),'-t',str(MAX_DURATION),'-threads','1']
    if fmt=='mp3': args+=['-map','0:a:0','-vn','-c:a','libmp3lame','-b:a',quality+'k']
    else: args+=['-map','0:v:0','-map','0:a:0?','-vf',f"scale=w=-2:h='trunc(min({quality},ih)/2)*2'",'-c:v','libx264','-preset','veryfast','-crf','25','-pix_fmt','yuv420p','-c:a','aac','-b:a','128k','-movflags','+faststart']
    run(args+[str(out)],180)
    if not out.exists() or out.stat().st_size == 0 or out.stat().st_size > MAX_BYTES: raise UserError('Hasil terlalu besar (maksimum 80 MB). Pilih kualitas lebih rendah.')

class Handler(BaseHTTPRequestHandler):
    def common(self):
        self.send_header('X-Content-Type-Options','nosniff'); self.send_header('Cache-Control','no-store'); self.send_header('Referrer-Policy','no-referrer'); self.send_header('X-Frame-Options','DENY')
    def data(self,status,data,mime):
        self.send_response(status); self.common(); self.send_header('Content-Type',mime); self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
    def error_json(self,status,message): self.data(status,json.dumps({'error':message}).encode(),'application/json; charset=utf-8')
    def do_GET(self):
        path = urlsplit(self.path).path
        if path=='/favicon.ico': return self.data(204,b'','image/x-icon')
        if path=='/health': return self.data(200,b'ok','text/plain')
        if path in ('/', '/index.html'): return self.data(200,(ROOT/'templates/index.html').read_bytes(),'text/html; charset=utf-8')
        self.error_json(404,'Halaman tidak ditemukan.')
    def do_POST(self):
        if urlsplit(self.path).path!='/api/convert': return self.error_json(404,'Tidak ditemukan.')
        if self.headers.get('Sec-Fetch-Site') not in (None,'same-origin','none'): return self.error_json(403,'Permintaan lintas situs ditolak.')
        if self.headers.get('Content-Type','').split(';')[0] != 'application/json': return self.error_json(415,'Format permintaan tidak valid.')
        try:
            length=int(self.headers.get('Content-Length','0'))
            if not 0<length<=4096: return self.error_json(400,'Permintaan terlalu besar atau kosong.')
            body=json.loads(self.rfile.read(length))
            if not isinstance(body,dict): raise ValueError()
            url=normalize_url(body.get('url')); fmt=body.get('format'); quality=body.get('quality')
            if not ((fmt=='mp3' and quality in ('128','192','320')) or (fmt=='mp4' and quality in ('360','480','720'))): raise UserError('Format atau kualitas tidak valid.')
            if body.get('allowed') is not True: raise UserError('Konfirmasi izin unduh terlebih dahulu.')
            if ACCESS_CODE and not hmac.compare_digest(str(body.get('code','')),ACCESS_CODE): return self.error_json(403,'Kode akses salah.')
        except UserError as e: return self.error_json(400,str(e))
        except (ValueError,TypeError): return self.error_json(400,'Permintaan tidak valid.')
        if not SLOTS.acquire(blocking=False): return self.error_json(429,'Server sedang penuh. Coba lagi nanti.')
        try:
            now=time.monotonic(); ip=self.client_address[0]
            with LOCK:
                for key in list(RATE):
                    while RATE[key] and now-RATE[key][0]>600: RATE[key].popleft()
                    if not RATE[key]: del RATE[key]
                q=RATE[ip]
                if len(q)>=5: return self.error_json(429,'Batas lima konversi per 10 menit. Coba lagi nanti.')
                q.append(now)
            with tempfile.TemporaryDirectory(prefix='jxconvert-') as temp:
                try: out,name=convert(url,fmt,quality,Path(temp))
                except UserError as e: return self.error_json(422,str(e))
                except Exception as e:
                    print(type(e).__name__,str(e)[:200],file=sys.stderr); return self.error_json(500,'Server gagal memproses media.')
                self.send_response(200); self.common(); self.send_header('Content-Type','audio/mpeg' if fmt=='mp3' else 'video/mp4'); self.send_header('Content-Disposition',f'attachment; filename="{name}"'); self.send_header('Content-Length',str(out.stat().st_size)); self.end_headers()
                with out.open('rb') as f: shutil.copyfileobj(f,self.wfile,1024*128)
        except (BrokenPipeError,ConnectionResetError): pass
        finally: SLOTS.release()

if __name__=='__main__':
    host=os.getenv('HOST','127.0.0.1'); port=int(os.getenv('PORT','8000'))
    print(f'JXConvert listening on {host}:{port}',flush=True)
    ThreadingHTTPServer((host,port),Handler).serve_forever()
