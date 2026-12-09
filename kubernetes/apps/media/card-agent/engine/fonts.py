"""Fonts for cards.

uv run --project ~/.local/share/cl2k-poster-tools/cards python fonts.py get <google-fonts-family-dir>    e.g. anton, oswald, permanentmarker, bangers
    Downloads every .ttf of github.com/google/fonts {ofl,apache,ufl}/<dir> into cards/fonts/ (shared) and prints the file names.
uv run --project ~/.local/share/cl2k-poster-tools/cards python fonts.py search <word>      lists Google Fonts family dirs containing <word>
uv run --project ~/.local/share/cl2k-poster-tools/cards python fonts.py check SHOW_DIR <font file> [--case upper]
    Prints every character used in the show's episode titles that the font lacks (must be empty before you use it).
"""
import json
import subprocess
import sys
import urllib.request
from pathlib import Path

from fontTools.ttLib import TTFont

from cardlib import FONTS

DIR = FONTS


def gh(path):
    return json.loads(subprocess.run(['gh', 'api', path], capture_output=True, text=True, check=True).stdout)


def get(name):
    DIR.mkdir(exist_ok=True)
    for lic in ('ofl', 'apache', 'ufl'):
        try:
            items = gh(f'repos/google/fonts/contents/{lic}/{name}')
        except subprocess.CalledProcessError:
            continue
        for it in items:
            if it['name'].endswith('.ttf'):
                out = DIR / it['name']
                if not out.exists():
                    urllib.request.urlretrieve(it['download_url'], out)
                print(out.name)
        return
    print('not found', name, file=sys.stderr)
    sys.exit(1)


def search(word):
    for lic in ('ofl', 'apache', 'ufl'):
        tree = gh(f'repos/google/fonts/contents/{lic}')
        for it in tree:
            if word.lower() in it['name']:
                print(f"{lic}/{it['name']}")


def check(show_dir, font, how=None):
    show = json.loads((Path(show_dir) / 'show.json').read_text())
    p = Path(font)
    if not p.exists():
        for base in (Path(show_dir) / 'fonts', DIR):
            if (base / font).exists():
                p = base / font
    cmap = TTFont(str(p)).getBestCmap()
    text = ''.join(e['title'] for e in show['episodes']) + show['title'] + 'SEASONEPISODESPECIAL0123456789•'
    if how == 'upper':
        text = text.upper()
    missing = sorted({ch for ch in text if not ch.isspace() and ord(ch) not in cmap})
    print('missing:', ''.join(missing) if missing else '(none)')


if __name__ == '__main__':
    cmd = sys.argv[1]
    if cmd == 'get':
        get(sys.argv[2])
    elif cmd == 'search':
        search(sys.argv[2])
    elif cmd == 'check':
        check(sys.argv[2], sys.argv[3], sys.argv[5] if len(sys.argv) > 5 else None)
