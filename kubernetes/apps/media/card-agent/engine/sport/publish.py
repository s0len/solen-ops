"""Publish the shared kit and family recipes to the NAS, where the sport agent reads them.

  python publish.py kit KIT_DIR
  python publish.py recipe FAMILY_DIR
"""
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get('SPORT_HOME', '/mnt/truenas/data/posters/_maker/sport-engine'))
SKIP = shutil.ignore_patterns('__pycache__', '*.pyc', '*.log', 'concepts', 'sheets', 'out', 'frames')


def swap(src, dst):
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f'.{dst.name}.part')
    if tmp.exists():
        shutil.rmtree(tmp)
    shutil.copytree(src, tmp, ignore=SKIP)
    (tmp / 'PUBLISHED').write_text(json.dumps({'from': str(src), 'at': time.strftime('%Y-%m-%dT%H:%M:%S')}) + '\n')
    if dst.exists():
        old = HOME / '.replaced' / f'{dst.name}-{time.strftime("%Y%m%d-%H%M%S")}'
        old.parent.mkdir(exist_ok=True)
        os.replace(dst, old)
    os.replace(tmp, dst)
    print('published', dst)


def main():
    kind, src = sys.argv[1], Path(sys.argv[2]).resolve()
    if kind == 'kit':
        return swap(src, HOME / 'kit')
    cfg, style = json.loads((src / 'sport.json').read_text()), json.loads((src / 'style.json').read_text())
    for p in cfg['match']:
        re.compile(p)
    for k in ('plugin', 'poster_plugin'):
        if not (src / style[k]).is_file():
            raise SystemExit(f'style.json {k} names a missing file: {style[k]}')
    swap(src, HOME / 'recipes' / src.name)


if __name__ == '__main__':
    main()
