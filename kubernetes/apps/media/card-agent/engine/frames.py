"""Extract and score candidate frames for episodes of a show.

uv run --project ~/.local/share/cl2k-poster-tools/cards python frames.py SHOW_DIR [--codes S01,S02E03] [--n 16] [--lo 0.06] [--hi 0.75] [--workers 3]
Writes SHOW_DIR/frames/SxxEyy/tNNNNN.jpg and SHOW_DIR/frames/SxxEyy/scores.json (sorted best first).
"""
import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cv2
import numpy as np

from cardlib import content_box, grab, load_show, pick_episodes, probe, score_frame


def one(show_dir, ep, n, lo, hi, force):
    d = show_dir / 'frames' / ep['code']
    out = d / 'scores.json'
    if out.exists() and not force:
        return ep['code'], 'cached'
    d.mkdir(parents=True, exist_ok=True)
    try:
        dur = (ep.get('duration_ms') or 0) / 1000 or probe(ep['file'])['duration']
    except Exception as ex:
        return ep['code'], f'probe failed: {ex}'
    ts = [dur * (lo + (hi - lo) * (i + 0.5) / n) for i in range(n)]
    frames = []
    for t in ts:
        p = d / f't{int(t * 10):06d}.jpg'
        if p.exists() or grab(ep['file'], t, p):
            frames.append((t, p))
    if not frames:
        return ep['code'], 'no frames'
    imgs = [(t, p, cv2.imread(str(p))) for t, p in frames]
    imgs = [x for x in imgs if x[2] is not None]
    boxes = np.array([content_box(im) for _, _, im in imgs])
    box = [int(np.median(boxes[:, i])) for i in range(4)]
    rows = []
    for t, p, im in imgs:
        crop = im[box[1]:box[3], box[0]:box[2]]
        s = score_frame(crop)
        s.update({'t': round(t, 2), 'file': p.name})
        rows.append(s)
    rows.sort(key=lambda r: -r['score'])
    out.write_text(json.dumps({'code': ep['code'], 'box': box, 'size': [int(imgs[0][2].shape[1]), int(imgs[0][2].shape[0])],
                               'frames': rows}, indent=1))
    return ep['code'], f'{len(rows)} frames, best {rows[0]["file"]} {rows[0]["score"]}'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('show_dir')
    ap.add_argument('--codes')
    ap.add_argument('--n', type=int, default=16)
    ap.add_argument('--lo', type=float, default=0.06)
    ap.add_argument('--hi', type=float, default=0.75)
    ap.add_argument('--workers', type=int, default=3)
    ap.add_argument('--force', action='store_true')
    a = ap.parse_args()
    show_dir, show = load_show(a.show_dir)
    eps = pick_episodes(show, a.codes)
    with ThreadPoolExecutor(a.workers) as ex:
        for c, msg in ex.map(lambda e: one(show_dir, e, a.n, a.lo, a.hi, a.force), eps):
            print(c, msg, flush=True)


if __name__ == '__main__':
    main()
