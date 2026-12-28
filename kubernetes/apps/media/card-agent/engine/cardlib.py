import functools
import json
import os
import re
import subprocess
import threading
from pathlib import Path

import cv2
import numpy as np

W, H = 1920, 1080
TOOLS = Path(__file__).resolve().parent
ENGINE_HOME = Path(os.environ.get('CARDS_HOME', '/mnt/truenas/data/posters/_maker/cards-engine'))
FONTS = Path(os.environ.get('CARDS_FONTS', ENGINE_HOME / 'fonts'))
TMP = os.environ.get('CARDS_TMP', '/dev/shm')
_local = threading.local()


def load_show(show_dir):
    show_dir = Path(show_dir)
    return show_dir, json.loads((show_dir / 'show.json').read_text())


def pick_episodes(show, codes=None):
    eps = show['episodes']
    if not codes:
        return eps
    want = set()
    for c in codes.split(','):
        c = c.strip().upper()
        if re.fullmatch(r'S\d+', c):
            want |= {e['code'] for e in eps if e['s'] == int(c[1:])}
        else:
            want.add(c)
    return [e for e in eps if e['code'] in want]


def code(s, e):
    return f'S{s:02d}E{e:02d}'


def probe(path):
    out = subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
         'stream=width,height,sample_aspect_ratio,field_order:format=duration', '-of', 'json', path],
        capture_output=True, text=True, timeout=60).stdout
    d = json.loads(out)
    st = d['streams'][0]
    return {'w': st['width'], 'h': st['height'], 'sar': st.get('sample_aspect_ratio', '1:1'),
            'duration': float(d['format'].get('duration') or 0)}


TONEMAP = ('zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=mobius:param=0.3:desat=0,'
           'zscale=t=bt709:m=bt709:r=tv,format=yuv420p')


@functools.lru_cache(maxsize=512)
def is_hdr(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream=color_transfer',
                          '-of', 'csv=p=0', path], capture_output=True, text=True, timeout=60).stdout.strip()
    return out.split(',')[0] in ('smpte2084', 'arib-std-b67')


@functools.lru_cache(maxsize=512)
def is_dv5(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries', 'stream_side_data=dv_profile',
                          '-of', 'csv=p=0', path], capture_output=True, text=True, timeout=60).stdout
    return any(x.strip() == '5' for x in out.replace(',', '\n').splitlines())


DOVI = ('libplacebo={size}apply_dolbyvision=1:tonemapping=bt.2390:colorspace=bt709:color_primaries=bt709:'
        'color_trc=bt709:format=yuv420p')
DOVI_FFMPEG = Path(os.environ.get('CARDS_DOVI_FFMPEG', '/opt/jellyfin-ffmpeg/ffmpeg'))
DOVI_CPU = 'tonemapx=tonemap=bt2390:transfer=bt709:matrix=bt709:primaries=bt709:range=tv:format=yuv420p:apply_dovi=1'


def grab(path, t, out, width=1920, accurate=True):
    pre = []
    exe = 'ffmpeg'
    if is_dv5(path) and DOVI_FFMPEG.exists():
        exe = str(DOVI_FFMPEG)
        vf = (f"scale='min({width},iw)':-2," if width else '') + DOVI_CPU
    elif is_dv5(path):
        vf = DOVI.format(size=f"w='min({width},iw)':h=-2:" if width else '')
        pre = ['-init_hw_device', 'vulkan']
    elif is_hdr(path):
        vf = (f"scale='min({width},iw)':-2:flags=lanczos," if width else '') + TONEMAP
    else:
        vf = 'scale=trunc(iw*sar/2)*2:ih,setsar=1,bwdif=deint=interlaced'
        if width:
            vf += f",scale='min({width},iw)':-2:flags=lanczos"
    cmd = ['nice', '-n', '10', exe, '-nostdin', '-v', 'error', '-y', '-threads', '2']
    cmd += pre
    if not accurate:
        cmd += ['-noaccurate_seek']
    cmd += ['-ss', f'{t:.3f}', '-i', path, '-frames:v', '1', '-vf', vf, '-q:v', '2', str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    return r.returncode == 0 and Path(out).exists() and Path(out).stat().st_size > 0


def content_box(img, thresh=20):
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
    h, w = g.shape
    rows = np.where(g.mean(axis=1) > thresh)[0]
    cols = np.where(g.mean(axis=0) > thresh)[0]
    if len(rows) < h * 0.3 or len(cols) < w * 0.3:
        return [0, 0, w, h]
    return [int(cols[0]), int(rows[0]), int(cols[-1] + 1), int(rows[-1] + 1)]


def faces(gray):
    casc = getattr(_local, 'casc', None)
    if casc is None:
        casc = _local.casc = cv2.CascadeClassifier(cv2.data.haarcascades + 'haarcascade_frontalface_default.xml')
    return casc.detectMultiScale(gray, 1.1, 6, minSize=(28, 28))


def text_lines(gray):
    th = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, cv2.getStructuringElement(cv2.MORPH_RECT, (15, 15)))
    _, bw = cv2.threshold(th, 60, 255, cv2.THRESH_BINARY)
    bw &= (gray > 150).astype(np.uint8) * 255
    joined = cv2.morphologyEx(bw, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (19, 3)))
    sx = np.abs(cv2.Sobel(gray, cv2.CV_32F, 1, 0))
    sy = np.abs(cv2.Sobel(gray, cv2.CV_32F, 0, 1))
    n, _, stats, _ = cv2.connectedComponentsWithStats(joined)
    hits = 0
    for x, y, w, h, area in stats[1:]:
        if not (8 <= h <= 40 and w >= 60 and w / h >= 3):
            continue
        box = bw[y:y + h, x:x + w]
        nn, _, st, _ = cv2.connectedComponentsWithStats(box)
        if nn - 1 < 5:
            continue
        if np.median(st[1:, 3]) < max(7, 0.4 * h):
            continue
        if gray[y:y + h, x:x + w][box > 0].mean() < 200:
            continue
        if sx[y:y + h, x:x + w].mean() < 1.2 * sy[y:y + h, x:x + w].mean():
            continue
        hits += 1
    return hits


def score_frame(img):
    h, w = img.shape[:2]
    small = cv2.resize(img, (960, max(2, round(960 * h / w))), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    mean = float(gray.mean())
    std = float(gray.std())
    sharp = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    sat = float(cv2.cvtColor(small, cv2.COLOR_BGR2HSV)[..., 1].mean())
    fs = faces(gray)
    face_w = max((f[2] for f in fs), default=0) / small.shape[1]
    txt = text_lines(gray)
    score = np.log1p(sharp) + min(sat, 120) / 120 + min(std, 60) / 40
    if mean < 30 or mean > 200 or std < 18:
        score -= 4
    elif mean < 50:
        score -= 1
    if face_w > 0.30:
        score -= 2.5
    elif face_w >= 0.05:
        score += 1.5
    if txt:
        score -= 6
    third = small.shape[1] // 3
    lap = np.abs(cv2.Laplacian(gray, cv2.CV_32F))
    busy = [float(lap[:, :third].mean()), float(lap[:, third:2 * third].mean()), float(lap[:, 2 * third:].mean())]
    face_boxes = [[round(float(v) / small.shape[1], 4) if i % 2 == 0 else round(float(v) / small.shape[0], 4)
                   for i, v in enumerate(f)] for f in fs]
    return {'score': round(float(score), 3), 'mean': round(mean, 1), 'std': round(std, 1), 'sharp': round(sharp, 1),
            'sat': round(sat, 1), 'face_w': round(face_w, 3), 'faces': face_boxes, 'text': txt,
            'busy': [round(b, 2) for b in busy]}


def cover(img_path, box=None, focus_x=0.5, focus_y=0.5, zoom=1.0):
    from PIL import Image, ImageFilter
    im = Image.open(img_path).convert('RGB')
    if box:
        im = im.crop(tuple(box))
    w, h = im.size
    cw = min(w, h * 16 / 9) / zoom
    ch = cw * 9 / 16
    x0 = min(max(focus_x * w - cw / 2, 0), w - cw)
    y0 = min(max(focus_y * h - ch / 2, 0), h - ch)
    out = im.crop((round(x0), round(y0), round(x0 + cw), round(y0 + ch))).resize((W, H), Image.LANCZOS)
    if W / cw > 1.2:
        out = out.filter(ImageFilter.UnsharpMask(radius=1.4, percent=70, threshold=2))
    return out


def save_compact(im, out, max_kb=int(os.environ.get('CARD_MAX_KB', 500))):
    import io
    from PIL import Image, ImageFilter
    im = im.convert('RGB')
    if im.size != (W, H):
        im = im.resize((W, H), Image.LANCZOS)
    src, blur = im, 0.0
    while True:
        for q in range(92, 69, -2):
            buf = io.BytesIO()
            src.save(buf, 'JPEG', quality=q, optimize=True, progressive=True, subsampling=2)
            if buf.tell() <= max_kb * 1024:
                break
        if buf.tell() <= max_kb * 1024 or blur >= 1.6:
            break
        blur = round(blur + 0.4, 1)
        src = im.filter(ImageFilter.GaussianBlur(blur))
    if buf.tell() > max_kb * 1024:
        print(f'WARNING {Path(out).name} still {buf.tell() // 1024} KB after q{q} blur {blur}; pick a calmer still')
    elif blur:
        print(f'note {Path(out).name} needed blur {blur} at q{q}')
    tmp = Path(str(out) + '.part')
    tmp.write_bytes(buf.getvalue())
    os.replace(tmp, out)
    return q, buf.tell()


NUM_WORDS = ['ZERO', 'ONE', 'TWO', 'THREE', 'FOUR', 'FIVE', 'SIX', 'SEVEN', 'EIGHT', 'NINE', 'TEN', 'ELEVEN',
             'TWELVE', 'THIRTEEN', 'FOURTEEN', 'FIFTEEN', 'SIXTEEN', 'SEVENTEEN', 'EIGHTEEN', 'NINETEEN']
TENS = ['', '', 'TWENTY', 'THIRTY', 'FORTY', 'FIFTY', 'SIXTY', 'SEVENTY', 'EIGHTY', 'NINETY']


def num_word(n):
    if n < 20:
        return NUM_WORDS[n]
    if n < 100:
        return TENS[n // 10] + ('' if n % 10 == 0 else '-' + NUM_WORDS[n % 10])
    if n < 1000:
        rest = n % 100
        return NUM_WORDS[n // 100] + ' HUNDRED' + ('' if rest == 0 else ' ' + num_word(rest))
    return str(n)
