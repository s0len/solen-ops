"""Look for the episode title shown on screen near the start of each episode.

uv run --project ~/.local/share/cl2k-poster-tools/cards python titlescan.py SHOW_DIR [--codes S01E01,S01E02] [--from 0] [--to 420] [--fps 1] [--min-score 86]
Writes SHOW_DIR/titlescan/SxxEyy.json and, on a hit, SHOW_DIR/titlescan/SxxEyy.jpg (full-resolution best frame).
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from pathlib import Path

import cv2
from rapidfuzz import fuzz

from cardlib import TMP, grab, load_show, pick_episodes

_reader = None


def reader(langs):
    global _reader
    if _reader is None:
        import easyocr
        _reader = easyocr.Reader(langs, gpu=os.environ.get('CARDS_OCR_GPU', '1') != '0', verbose=False,
                                  download_enabled=os.environ.get('CARDS_OCR_DOWNLOAD', '1') != '0')
    return _reader


def norm(s):
    s = unicodedata.normalize('NFKC', s or '').casefold()
    s = s.replace('’', "'").replace('`', "'")
    s = re.sub(r"[^\w' ]+", ' ', s)
    return re.sub(r'\s+', ' ', s).strip()


def match(title, text):
    t, x = norm(title), norm(text)
    if not t or not x:
        return 0.0
    if len(t) <= 4:
        return 100.0 if re.search(rf'\b{re.escape(t)}\b', x) else 0.0
    if len(x) < 0.6 * len(t):
        return fuzz.ratio(t, x) * 0.8
    return float(max(fuzz.partial_ratio(t, x), fuzz.token_set_ratio(t, x)))


def ocr(path, langs):
    res = reader(langs).readtext(str(path), detail=1, paragraph=False)
    return ' '.join(r[1] for r in res if r[2] > 0.15), res


def dump(path, t0, t1, fps, out_dir, width=960):
    cmd = ['nice', '-n', '10', 'ffmpeg', '-nostdin', '-v', 'error', '-threads', '3', '-ss', f'{t0:.2f}', '-t', f'{t1 - t0:.2f}',
           '-i', path, '-vf', f'fps={fps},scale={width}:-2', '-q:v', '3', str(out_dir / '%05d.jpg')]
    subprocess.run(cmd, check=False, timeout=900)
    return sorted(out_dir.glob('*.jpg'))


def scan(show_dir, ep, a, langs):
    out_dir = show_dir / 'titlescan'
    out_dir.mkdir(exist_ok=True)
    res_path = out_dir / f"{ep['code']}.json"
    if res_path.exists() and not a.force:
        return json.loads(res_path.read_text())
    title = ep['title']
    best = {'code': ep['code'], 'title': title, 'score': 0.0, 't': None, 'text': ''}
    with tempfile.TemporaryDirectory(dir=TMP) as td:
        td = Path(td)
        for i, p in enumerate(dump(ep['file'], a.t_from, a.t_to, a.fps, td)):
            text, _ = ocr(p, langs)
            s = match(title, text)
            if s > best['score']:
                best.update(score=round(s, 1), t=round(a.t_from + i / a.fps, 2), text=text[:200])
    if best['score'] >= a.min_score:
        t0 = max(0.0, best['t'] - 1.5)
        cands = []
        with tempfile.TemporaryDirectory(dir=TMP) as td:
            td = Path(td)
            frames = dump(ep['file'], t0, t0 + 4.0, 6, td, width=1920)
            for i, p in enumerate(frames):
                text, _ = ocr(p, langs)
                s = match(title, text)
                g = cv2.cvtColor(cv2.imread(str(p)), cv2.COLOR_BGR2GRAY)
                sharp = float(cv2.Laplacian(g, cv2.CV_64F).var())
                cands.append((round(s, 1), sharp, t0 + i / 6, text))
        cands.sort(key=lambda c: (c[0] >= best['score'] - 2, c[0], c[1]), reverse=True)
        if cands and cands[0][0] >= a.min_score:
            s, sharp, t, text = cands[0]
            best.update(score=s, t=round(t, 3), text=text[:200])
        img = out_dir / f"{ep['code']}.jpg"
        best['hit'] = grab(ep['file'], best['t'], img)
    else:
        best['hit'] = False
    res_path.write_text(json.dumps(best, ensure_ascii=False, indent=1))
    return best


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('show_dir')
    ap.add_argument('--codes')
    ap.add_argument('--from', dest='t_from', type=float, default=0)
    ap.add_argument('--to', dest='t_to', type=float, default=420)
    ap.add_argument('--fps', type=float, default=1)
    ap.add_argument('--min-score', type=float, default=86)
    ap.add_argument('--langs', default=None)
    ap.add_argument('--force', action='store_true')
    a = ap.parse_args()
    show_dir, show = load_show(a.show_dir)
    langs = a.langs.split(',') if a.langs else (['sv', 'en'] if show.get('lang') == 'sv' else ['en'])
    for ep in pick_episodes(show, a.codes):
        r = scan(show_dir, ep, a, langs)
        print(ep['code'], 'HIT' if r.get('hit') else 'miss', r['score'], r['t'], repr(r['text'][:80]), flush=True)


if __name__ == '__main__':
    main()
