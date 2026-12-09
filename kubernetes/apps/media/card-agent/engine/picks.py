"""Build or refresh SHOW_DIR/picks.json from frames/ scores and titlescan hits.

uv run --project ~/.local/share/cl2k-poster-tools/cards python picks.py SHOW_DIR [--codes ...] [--no-titleframes] [--rank N]
Entries with "manual": true are never touched. Edit picks.json by hand to change frame, anchor, focus_x, title, style overrides.
"""
import argparse
import json

import cv2

from cardlib import content_box, load_show, pick_episodes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('show_dir')
    ap.add_argument('--codes')
    ap.add_argument('--no-titleframes', action='store_true')
    ap.add_argument('--rank', type=int, default=0)
    a = ap.parse_args()
    show_dir, show = load_show(a.show_dir)
    pf = show_dir / 'picks.json'
    picks = json.loads(pf.read_text()) if pf.exists() else {}
    for ep in pick_episodes(show, a.codes):
        c = ep['code']
        if picks.get(c, {}).get('manual'):
            continue
        ts = show_dir / 'titlescan' / f'{c}.json'
        if not a.no_titleframes and ts.exists() and json.loads(ts.read_text()).get('hit'):
            img = cv2.imread(str(show_dir / 'titlescan' / f'{c}.jpg'))
            picks[c] = {'mode': 'titleframe', 'frame': f'titlescan/{c}.jpg', 'box': content_box(img)}
            continue
        sc = show_dir / 'frames' / c / 'scores.json'
        if not sc.exists():
            print(c, 'no frames yet')
            continue
        d = json.loads(sc.read_text())
        fr = d['frames'][min(a.rank, len(d['frames']) - 1)]
        picks[c] = {'mode': 'render', 'frame': f'frames/{c}/{fr["file"]}', 'box': d['box']}
    pf.write_text(json.dumps(picks, indent=1, ensure_ascii=False))
    print(len(picks), 'picks')


if __name__ == '__main__':
    main()
