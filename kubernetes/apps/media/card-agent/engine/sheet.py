"""Contact sheets.

uv run --project ~/.local/share/cl2k-poster-tools/cards python sheet.py SHOW_DIR [--src out|preview-dir] [--per 30]   -> SHOW_DIR/sheets/cards_NN.jpg
uv run --project ~/.local/share/cl2k-poster-tools/cards python sheet.py SHOW_DIR --candidates S01E03                  -> SHOW_DIR/sheets/cand_S01E03.jpg
"""
import argparse
import json
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from cardlib import load_show

TW, TH = 384, 216


def grid(items, out, cols=5):
    rows = (len(items) + cols - 1) // cols
    sheet = Image.new('RGB', (TW * cols, (TH + 22) * rows), (20, 20, 20))
    dr = ImageDraw.Draw(sheet)
    try:
        f = ImageFont.truetype('DejaVuSans.ttf', 14)
    except Exception:
        f = ImageFont.load_default()
    for i, (path, label) in enumerate(items):
        im = Image.open(path).convert('RGB')
        im.thumbnail((TW, TH))
        x, y = (i % cols) * TW, (i // cols) * (TH + 22)
        sheet.paste(im, (x + (TW - im.width) // 2, y + (TH - im.height) // 2))
        dr.text((x + 4, y + TH + 3), label[:52], fill=(255, 220, 0), font=f)
    sheet.save(out, quality=86)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('show_dir')
    ap.add_argument('--src', default='out')
    ap.add_argument('--per', type=int, default=30)
    ap.add_argument('--candidates')
    a = ap.parse_args()
    show_dir, show = load_show(a.show_dir)
    sd = show_dir / 'sheets'
    sd.mkdir(exist_ok=True)
    titles = {e['code']: e['title'] for e in show['episodes']}
    if a.candidates:
        d = json.loads((show_dir / 'frames' / a.candidates / 'scores.json').read_text())
        items = [(show_dir / 'frames' / a.candidates / fr['file'], f"{i} {fr['file']} s{fr['score']}") for i, fr in enumerate(d['frames'])]
        print(grid(items, sd / f'cand_{a.candidates}.jpg', cols=4))
        return
    src = show_dir / a.src if not Path(a.src).is_absolute() else Path(a.src)
    files = sorted(p for p in src.iterdir() if p.suffix.lower() in ('.jpg', '.png'))
    def key(p):
        m = re.search(r'S(\d+)E(\d+)', p.name)
        return (int(m[1]), int(m[2])) if m else (999, 0)
    files.sort(key=key)
    for old in sd.glob('cards_*.jpg'):
        old.unlink()
    for n in range(0, len(files), a.per):
        chunk = files[n:n + a.per]
        items = []
        for p in chunk:
            m = re.search(r'S\d+E\d+', p.name)
            c = m[0] if m else p.stem
            items.append((p, f'{c} {titles.get(c, "")}'))
        print(grid(items, sd / f'cards_{n // a.per + 1:02d}.jpg'))


if __name__ == '__main__':
    main()
