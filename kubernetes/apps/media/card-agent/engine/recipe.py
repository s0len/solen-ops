"""Card recipes: publish a show from a workstation run dir, check that the card agent can render it, list them.

  python recipe.py publish SHOW_DIR [--slug SLUG] [--dry-run] [--no-check]
  python recipe.py check SLUG|--all [--out DIR] [--frames 6]
  python recipe.py list

A recipe is everything a new episode needs to get a card in the show's look: show.json, style.json, agent.json,
picks.json, render_hook.py, the show's own fonts/ and every file the hook or style names. RECIPES.md has the contract.
"""
import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
import traceback
from pathlib import Path

import job
from job import AGENT_DEFAULTS, RECIPES

FIXED = {'show.json', 'style.json', 'picks.json', 'render_hook.py', 'agent.json', 'REPORT.md'}
DIRS = {'fonts'}
MAX_FILE = 25 * 1024 * 1024
SKIP_SUFFIX = {'.log', '.part', '.pyc'}


def referenced(show_dir):
    text = ''
    for n in ('render_hook.py', 'style.json'):
        p = show_dir / n
        if p.exists():
            text += p.read_text(errors='replace')
    files, dirs = set(), set(DIRS)
    for p in show_dir.iterdir():
        quoted = re.search(r"""['"/]""" + re.escape(p.name) + r"""['"]""", text)
        if not quoted:
            continue
        if p.is_dir():
            dirs.add(p.name)
        elif p.suffix not in SKIP_SUFFIX:
            files.add(p.name)
    return files, dirs


def recipe_files(show_dir):
    files, dirs = referenced(show_dir)
    out = []
    for p in sorted(show_dir.iterdir()):
        if p.is_file() and (p.name in FIXED or p.name in files) and p.suffix not in SKIP_SUFFIX:
            if p.stat().st_size > MAX_FILE:
                raise SystemExit(f'{p} is {p.stat().st_size >> 20} MB; recipes take files up to {MAX_FILE >> 20} MB')
            out.append(p)
        elif p.is_dir() and p.name in dirs:
            out.append(p)
    return out


def norm_title(s):
    s = (s or '').casefold().replace('’', "'")
    return re.sub(r'[^\w]+', ' ', s).strip()


def guess_title_source(show):
    eps = [e for e in show['episodes'] if not e.get('generic')]
    if any(e.get('title_sv') and norm_title(e['title_sv']) != norm_title(e['title']) for e in eps):
        return 'sonarr', 'titles were switched from Plex (Swedish) to Sonarr (English)'
    if show.get('library') == 'Barnserier':
        return 'plex', 'kids show: Swedish Plex titles'
    if show.get('library') == 'Animeserier':
        return 'sonarr', 'anime: English Sonarr titles'
    return 'plex', 'Plex titles, as the set was made (check: adult show without Swedish speech should be sonarr)'


def guess_titleframes(show_dir, show):
    picks = json.loads((show_dir / 'picks.json').read_text()) if (show_dir / 'picks.json').exists() else {}
    by_season = {}
    for e in show['episodes']:
        p = picks.get(e['code'])
        if p and not p.get('skip'):
            by_season.setdefault(e['s'], []).append(p.get('mode') == 'titleframe')
    seasons = sorted(s for s, v in by_season.items() if v and sum(v) / len(v) >= 0.8)
    if not seasons:
        return None
    ts = []
    for f in (show_dir / 'titlescan').glob('*.json') if (show_dir / 'titlescan').is_dir() else []:
        try:
            r = json.loads(f.read_text())
        except Exception:
            continue
        if r.get('hit') and r.get('t') is not None:
            ts.append(float(r['t']))
    lo = max(0, int(min(ts)) - 90) if ts else 0
    hi = int(max(ts)) + 90 if ts else 600
    langs = ['sv', 'en'] if show.get('lang') == 'sv' else ['en']
    return {'seasons': seasons, 'from': lo, 'to': hi, 'fps': 1, 'min_score': 86, 'langs': langs}


def make_agent(show_dir, show, old=None):
    if old:
        return {**AGENT_DEFAULTS, **old}, []
    src, why = guess_title_source(show)
    tf = guess_titleframes(show_dir, show)
    notes = [f'title_source={src}: {why}']
    if tf:
        notes.append(f"titleframes for seasons {tf['seasons']} in {tf['from']}-{tf['to']} s")
    return {**AGENT_DEFAULTS, 'title_source': src, 'titleframes': tf}, notes


def publish(show_dir, slug=None, dry=False, check_after=True):
    show_dir = Path(show_dir).resolve()
    show = json.loads((show_dir / 'show.json').read_text())
    slug = slug or show.get('slug') or show_dir.name
    if not (show_dir / 'style.json').exists():
        raise SystemExit(f'{show_dir}: no style.json, nothing to publish')
    dst = RECIPES / slug
    old_agent = None
    for cand in (show_dir / 'agent.json', dst / 'agent.json'):
        if cand.exists():
            old_agent = json.loads(cand.read_text())
            break
    agent, notes = make_agent(show_dir, show, old_agent)
    files = recipe_files(show_dir)
    print(f'{slug}: {len(files)} entries -> {dst}')
    for n in notes:
        print('  agent.json', n)
    for p in files:
        print('  ', p.name + ('/' if p.is_dir() else ''))
    if dry:
        return slug
    tmp = RECIPES / f'.{slug}.part'
    if tmp.exists():
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    for p in files:
        if p.is_dir():
            shutil.copytree(p, tmp / p.name, symlinks=False)
        else:
            shutil.copy2(p, tmp / p.name)
    (tmp / 'agent.json').write_text(json.dumps(agent, ensure_ascii=False, indent=1) + '\n')
    (tmp / 'PUBLISHED').write_text(json.dumps({'from': str(show_dir), 'at': time.strftime('%Y-%m-%dT%H:%M:%S')}) + '\n')
    if dst.exists():
        old = RECIPES / '.replaced' / f'{slug}-{time.strftime("%Y%m%d-%H%M%S")}'
        old.parent.mkdir(exist_ok=True)
        os.replace(dst, old)
    os.replace(tmp, dst)
    if check_after:
        ok = check(slug)
        if not ok:
            print(f'{slug}: published, but the check failed; the agent will hold this show until it passes')
    return slug


def check(slug, out=None, nframes=6):
    t0 = time.time()
    try:
        rd, show, agent = job.load_recipe(slug)
    except Exception as ex:
        print(f'FAIL {slug}: cannot load: {ex}')
        return False
    problems = []
    for k in ('title', 'year', 'ids', 'name_prefix', 'episodes', 'slug'):
        if k not in show:
            problems.append(f'show.json lacks {k}')
    if agent.get('title_source') not in ('plex', 'sonarr'):
        problems.append('agent.json title_source must be plex or sonarr')
    if show.get('logo') and not Path(show['logo']).exists():
        problems.append(f"logo missing: {show['logo']}")
    if problems:
        print(f'FAIL {slug}: ' + '; '.join(problems))
        return False
    if not agent.get('auto'):
        print(f"MANUAL {slug}: auto is off ({agent.get('auto_reason') or 'no reason given'})")
        return True
    ep = job.simulated_episode(show)
    if not ep:
        print(f'SKIP {slug}: no episode file reachable to test with')
        return True
    keep = Path(out) if out else None
    with tempfile.TemporaryDirectory(prefix='cardcheck-') as td:
        try:
            jd = job.build(rd, show, ep, td)
            job.extract(jd, ep, {**agent, 'frames': {**(agent.get('frames') or {}), 'n': nframes}})
            made, _ = job.candidates(jd, ep, {**agent, 'titleframes': None, 'candidates': 1}, Path(td) / 'out')
        except Exception:
            print(f'FAIL {slug}: render of a new episode ({ep["code"]}, from {ep["simulated_from"]}) crashed')
            traceback.print_exc(limit=4)
            return False
        if keep:
            keep.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(td) / 'out' / made[0]['file'], keep / f'{slug}.jpg')
    print(f'OK   {slug}: new-episode render {ep["code"]} from {ep["simulated_from"]} in {time.time() - t0:.0f} s ({made[0]["kb"]} KB)')
    return True


def main():
    ap = argparse.ArgumentParser()
    sp = ap.add_subparsers(dest='cmd', required=True)
    p = sp.add_parser('publish')
    p.add_argument('show_dir')
    p.add_argument('--slug')
    p.add_argument('--dry-run', action='store_true')
    p.add_argument('--no-check', action='store_true')
    c = sp.add_parser('check')
    c.add_argument('slug', nargs='?')
    c.add_argument('--all', action='store_true')
    c.add_argument('--out')
    c.add_argument('--frames', type=int, default=6)
    sp.add_parser('list')
    a = ap.parse_args()
    if a.cmd == 'publish':
        publish(a.show_dir, a.slug, a.dry_run, not a.no_check)
    elif a.cmd == 'check':
        slugs = job.all_recipes() if a.all else [a.slug]
        bad = [s for s in slugs if not check(s, a.out, a.frames)]
        if bad:
            print('failed:', ' '.join(bad))
            sys.exit(1)
    else:
        for s in job.all_recipes():
            _, show, agent = job.load_recipe(s)
            flag = 'auto' if agent.get('auto') else 'manual'
            print(f"{s:60s} {flag:6s} {agent.get('title_source'):6s} {show['title']}")


if __name__ == '__main__':
    main()
