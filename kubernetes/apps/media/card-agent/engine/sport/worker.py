"""Sport agent worker: episode cards for new sport files and season posters, reviewed by the sport Hermes, uploaded to tvsportsdb.

  python worker.py serve     loop forever (the pod)
  python worker.py scan      print what a cycle would render, touch nothing

A family is live when SPORT_LIVE names it (or is "all"); every other family only writes to Granska-kort/sport.
"""
import argparse
import concurrent.futures
import datetime as dt
import hashlib
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import quote, urlsplit

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]

import tribute  # noqa: E402
from rules import Transient, fetch, session  # noqa: E402
from tvsdb import TVSportsDB  # noqa: E402

uploads_left = TVSportsDB.uploads_left

E = os.environ.get
HOME = Path(E('SPORT_HOME', '/mnt/truenas/data/posters/_maker/sport-engine'))
LIBRARY = Path(E('SPORT_LIBRARY', '/mnt/truenas/data/media/sport'))
SHADOW = Path(E('SPORT_SHADOW_DIR', '/mnt/truenas/data/posters/_maker/Granska-kort/sport'))
EXCHANGE = Path(E('CARDS_EXCHANGE', '/exchange'))
STATE = Path(E('CARDS_STATE', '/state/state.json'))
WORK = Path(E('CARDS_WORK', '/work'))
LIVE = {x.strip() for x in E('SPORT_LIVE', '').split(',') if x.strip()}
IGNORE = {x.strip() for x in E('SPORT_IGNORE_SHOWS', '').split(',') if x.strip()}
CYCLE = int(E('SPORT_CYCLE_SECONDS', '300'))
POSTER_SWEEP = int(E('SPORT_POSTER_SWEEP_SECONDS', '10800'))
MAX_JOBS = int(E('SPORT_MAX_JOBS_PER_CYCLE', '4'))
MAX_PENDING = int(E('SPORT_MAX_PENDING', '8'))
BACKFILL_PER_HOUR = int(E('SPORT_BACKFILL_PER_HOUR', '10'))
MANUAL_JOBS = int(E('SPORT_MANUAL_JOBS_PER_CYCLE', '24'))
MANUAL_PENDING = int(E('SPORT_MANUAL_PENDING', '80'))
RENDERERS = int(E('SPORT_RENDERERS', '3'))
NOFILE_PER_CYCLE = int(E('SPORT_NOFILE_PER_CYCLE', '40'))
NOFILE_SAMPLE = int(E('SPORT_NOFILE_SAMPLE', '25'))
NOFILE_RECHECK = int(E('SPORT_NOFILE_RECHECK_SECONDS', '43200'))
NOFILE_RESERVE = int(E('SPORT_NOFILE_UPLOAD_RESERVE', '300'))
NOFILE_IDLE = int(E('SPORT_NOFILE_IDLE_SECONDS', '3600'))
NEW_FILE_DAYS = float(E('SPORT_NEW_FILE_DAYS', '3'))
PLEX_WAIT = 300
MAX_RETRIES = int(E('SPORT_MAX_RETRIES', '2'))
POSTER_DELAY_DAYS = int(E('SPORT_POSTER_DELAY_DAYS', '7'))
MAX_ERRORS = int(E('SPORT_MAX_ERRORS', '3'))
NO_ROW_RECHECK = int(E('SPORT_NO_ROW_RECHECK_SECONDS', '3600'))
SETTLE = int(E('SPORT_FILE_SETTLE_SECONDS', '120'))
OWN_ART = E('SPORT_OWN_ART_HOST', 'pub-fd61494d840c4273af7d86d7a8a10e0f.r2.dev')
FILE_RE = re.compile(r'(?P<show>.+) - S(?P<s>\d+)E(?P<e>\d+) - (?P<title>.+)\.(?:mkv|mp4|ts|avi)$')
UNDECIDED = re.compile(r'\bTB[ACD]\b|\b(winner|loser)s? |\bMatch \d+$', re.I)
JOB_RE = re.compile(r'[a-z0-9-]+__S\d+E\d+')
NOFILE_NOTES = (' THIS CARD WAS MADE WITHOUT A VIDEO FILE, so there is no still and the rules about stills do not apply: the picture is the waving flag of '
                'the host country, the two club badges or the logo of the sport. Judge the text, the flag or badges and the layout.')
FINAL = ('delivered', 'existing', 'shadow', 'pending', 'held')
METRICS = {'last_cycle': 0.0, 'last_tick': time.time(), 'cycle_errors': 0, 'delivered_total': 0}


def iso(t=None):
    return dt.datetime.fromtimestamp(t or time.time(), dt.timezone.utc).isoformat(timespec='seconds')


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.part')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + '\n')
    os.replace(tmp, path)


def load_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {'items': {}, 'poster_sweep': 0, 'art': {}}


def plain(s):
    return ' '.join(re.findall(r'\w+', (s or '').casefold()))


def same_title(file_title, row_title):
    """File names carry '_' for what they could not hold ('ø/' in Bodø/Glimt and the apostrophe in O'Sullivan too), and short club names."""
    a = plain(re.sub(r'\bParis SG\b', 'Paris Saint-Germain', file_title or ''))
    return re.fullmatch(re.escape(a).replace('_', r'\w? ?'), plain(row_title)) is not None


def scan_library(root):
    out = []
    for show in sorted(p for p in Path(root).iterdir() if p.is_dir()):
        for f in show.rglob('*'):
            m = FILE_RE.match(f.name)
            if m and m['show'] == show.name:
                st = f.stat()
                out.append({'show': m['show'], 's': int(m['s']), 'e': int(m['e']), 'title': m['title'], 'path': str(f),
                            'mtime': st.st_mtime})
    return out


def load_recipes():
    out = {}
    root = HOME / 'recipes'
    for d in sorted(root.iterdir()) if root.is_dir() else []:
        if d.name.startswith('.') or not (d / 'sport.json').exists() or not (d / 'style.json').exists():
            continue
        cfg = json.loads((d / 'sport.json').read_text())
        out[d.name] = {'family': d.name, 'dir': d, 'cfg': cfg, 'published': (d / 'PUBLISHED').stat().st_mtime if (d / 'PUBLISHED').exists() else 0}
    return out


def recipe_for(recipes, slug):
    return next((r for r in recipes.values() if any(re.fullmatch(p, slug) for p in r['cfg']['match'])), None)


def manual():
    """While HOME/agent/manual-review exists, old files and posters wait in EXCHANGE/manual for a person instead of Hermes."""
    return (HOME / 'agent/manual-review').exists()


def boxes():
    return EXCHANGE, EXCHANGE / 'manual'


def tribute_cfg(recipe, slug):
    """One recipe can serve several leagues: "tributes" maps a slug pattern to its own league, or to null for no winner."""
    return next((v for p, v in (recipe['cfg'].get('tributes') or {}).items() if re.fullmatch(p, slug)), recipe['cfg'].get('tribute'))


def slug_year(slug):
    m = re.search(r'-?(20\d\d)(?:-20\d\d)?$', slug)
    return (slug[:m.start()], int(m[1])) if m else (slug, None)


def is_live(family):
    return 'all' in LIVE or family in LIVE


def item_code(s, e):
    return f'S{s:02d}E{e:02d}'


class Moved(RuntimeError):
    """The tvsportsdb row became another event after the picture was made: it is made again."""


def side_file(name):
    f = HOME / name
    return json.loads(f.read_text()) if f.exists() else {}


def keep_old(meta, url):
    """A copy of the owner's earlier art before it is replaced."""
    dst = HOME / 'replaced' / meta['slug'] / f"{meta['code']}-{Path(urlsplit(url).path).name}"
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst.with_name(dst.name + '.part')
        tmp.write_bytes(fetch(url, 40 * 1024 * 1024))
        os.replace(tmp, dst)


def replaceable(url, ours, placeholders, digest):
    """Empty slots, hotlinked TheSportsDB art, known placeholders and our own uploads. Anything else is someone's work."""
    if not url or url == ours:
        return True
    host = urlsplit(url).hostname or ''
    if host == 'thesportsdb.com' or host.endswith('.thesportsdb.com'):
        return True
    return host == OWN_ART and digest(url) in placeholders


class StayOnPlex(urllib.request.HTTPRedirectHandler):
    """Plex sends a request for a stand-in picture on to the internet, which the agent cannot reach."""
    def redirect_request(self, *a):
        return None


class Plex:
    opener = urllib.request.build_opener(StayOnPlex)

    def __init__(self):
        self.url, self.token = E('PLEX_URL', '').rstrip('/'), E('PLEX_TOKEN', '')
        self.section = E('SPORT_PLEX_SECTION', 'Sport')
        self.lists = {}

    def req(self, method, path):
        r = urllib.request.Request(self.url + path, method=method, headers={'X-Plex-Token': self.token, 'Accept': 'application/xml'})
        with self.opener.open(r, timeout=60) as f:
            return f.read()

    def rows(self, kind):
        if kind not in self.lists:
            sections = ET.fromstring(self.req('GET', '/library/sections')).findall('Directory')
            key = next(d.get('key') for d in sections if d.get('title') == self.section)
            found = ET.fromstring(self.req('GET', f'/library/sections/{key}/all?type={kind}'))
            self.lists[kind] = {(v.get('guid') or '').rsplit('/', 1)[-1]: v for v in found}
        return self.lists[kind]

    def replace_old(self, slug, code, kind, md5):
        """Plex keeps a picture that was uploaded and locked there. Only those in plex-old.json give way to the new one."""
        old = side_file('plex-old.json')
        if not old:
            return False
        s, e = (int(x) for x in code[1:].split('E'))
        row = self.rows(3).get(f'tvsportsdb-season-{slug}-{s}') if kind == 'season' else self.rows(4).get(f'tvsportsdb-episode-{slug}-{s}-{e}')
        if row is None:
            return False
        item = f"/library/metadata/{row.get('ratingKey')}"
        offers = list(ET.fromstring(self.req('GET', item + '/posters')))
        if not any(x.get('selected') == '1' and x.get('ratingKey') in old for x in offers):
            return False
        for x in offers:
            name = x.get('ratingKey') or ''
            if name.startswith('metadata://') and hashlib.md5(self.req('GET', x.get('key'))).hexdigest() == md5:
                self.req('PUT', f"{item}/poster?url={quote(name, safe='')}")
                section = ET.fromstring(self.req('GET', item)).get('librarySectionID')
                self.req('PUT', f"/library/sections/{section}/all?type={3 if kind == 'season' else 4}&id={row.get('ratingKey')}&thumb.locked=0")
                return True
        return False

    def picture(self, slug, code, kind='episode'):
        """md5 of the picture Plex shows. Plex keeps the uploaded bytes as they are."""
        if kind == 'show':
            row = self.rows(2).get(f'tvsportsdb-show-{slug}')
        else:
            s, e = (int(x) for x in code[1:].split('E'))
            row = self.rows(3).get(f'tvsportsdb-season-{slug}-{s}') if kind == 'season' else self.rows(4).get(f'tvsportsdb-episode-{slug}-{s}-{e}')
        if row is None or not row.get('thumb'):
            return None
        try:
            return hashlib.md5(self.req('GET', row.get('thumb'))).hexdigest()
        except urllib.error.HTTPError as ex:
            if ex.code not in (301, 302, 303, 307, 308, 404):
                raise
            return None

    def refresh(self, slug, s):
        """Plex fetches new art for an episode only when its season is refreshed with force. s None: the show itself."""
        hit = self.rows(2).get(f'tvsportsdb-show-{slug}') if s is None else self.rows(3).get(f'tvsportsdb-season-{slug}-{s}')
        if hit is None:
            return False
        self.req('PUT', f"/library/metadata/{hit.get('ratingKey')}/refresh?force=1")
        return True


class Cycle:
    def __init__(self, dry=False):
        self.dry = dry
        self.db = TVSportsDB()
        self.state = load_state()
        self.items = self.state['items']
        self.recipes = load_recipes()
        self.never = side_file('never-make.json')
        self.dates = side_file('dates.json')
        self.old_art = set(side_file('old-art.json'))
        self.files = [f for f in scan_library(LIBRARY) if f['show'] not in IGNORE]
        self.shows = {}
        self.eps = {}
        self.plan = []
        self.unknown, self.no_recipe = set(), set()
        self.manual, self.batch, self.backfill = manual() and not dry, [], False
        self.slots = min(MANUAL_JOBS, MANUAL_PENDING - sum(1 for _ in (EXCHANGE / 'manual/pending').glob('*/meta.json')))
        self.room = min(MAX_JOBS, MAX_PENDING - sum(1 for _ in (EXCHANGE / 'pending').glob('*/meta.json')))

    def show(self, slug):
        if slug not in self.shows:
            self.shows[slug] = self.db.show(slug)
        return self.shows[slug]

    def episodes(self, slug, s):
        if (slug, s) not in self.eps:
            rows = self.db.episodes(slug, s)
            for r in rows:
                stored, right = self.dates.get(str(r['id']), (None, None))
                if right and (r.get('originally_available') or '')[:10] == stored:
                    r['originally_available'] = right
            self.eps[(slug, s)] = rows
        return self.eps[(slug, s)]

    def digest(self, url):
        art = self.state.setdefault('art', {})
        if url not in art:
            art[url] = hashlib.md5(fetch(url)).hexdigest()
            time.sleep(1)
        return art[url]

    def placeholders(self):
        f = HOME / 'placeholders.json'
        return set(json.loads(f.read_text())) if f.exists() else set()

    def mark(self, key, status, **kw):
        cur = self.items.get(key, {})
        keep = {k: cur[k] for k in ('retries', 'errors', 'offset', 'why', 'url') if k in cur}
        self.items[key] = {**keep, **kw, 'status': status, 'since': cur.get('since') if cur.get('status') == status else iso()}

    def other_event(self, key, f):
        """True when a delivered card's row now belongs to another event: "Main Card" says nothing about which one."""
        cur = self.items.get(key, {})
        if cur.get('status') != 'delivered':
            return False
        season = next((s for s in self.show(f['slug'])['seasons'] if s['number'] == f['s']), None)
        if not season:
            return False
        cur.setdefault('event', season['title'])
        return tribute.tokens(cur['event']) != tribute.tokens(season['title'])

    def todo(self, key, recipe):
        cur = self.items.get(key, {})
        if cur.get('status') == 'held':
            return recipe['published'] > cur.get('held_at', 0) or (key.startswith('file:') and time.time() - cur.get('held_at', 0) > 86400)
        if cur.get('status') == 'no_row':
            return recipe['published'] > cur.get('checked', 0) or time.time() - cur.get('checked', 0) > NO_ROW_RECHECK
        if cur.get('status') == 'existing' and cur.get('url_kept') in self.old_art:
            return True
        return cur.get('status') not in FINAL

    def due(self, key, f):
        """A file has work left: nothing made yet, another event on its row, or a card that was made before the file came."""
        cur = self.items.get(key, {})
        return self.todo(key, f['recipe']) or self.other_event(key, f) or bool(cur.get('nofile')) and cur.get('status') != 'pending'

    def forget_gone(self):
        """A stopped item whose file was moved, renamed or removed is nobody's problem any more."""
        here = {f['path'] for f in self.files}
        if not here:
            return
        for k, v in list(self.items.items()):
            path = k[5:] if k.startswith('file:') else v.get('path')
            if v['status'] in ('held', 'error', 'no_row') and path and path not in here:
                log('forgotten, the file is gone:', v.get('code'), path)
                del self.items[k]

    def run(self):
        self.forget_gone()
        by_title = {s['title']: s for s in self.db.shows()}
        self.by_title = by_title
        todo = []
        paths = self.state.setdefault('paths', {})
        for f in sorted(self.files, key=lambda f: -f['mtime']):
            row = by_title.get(f['show'])
            if not row:
                self.unknown.add(f['show'])
                continue
            recipe = recipe_for(self.recipes, row['slug'])
            if not recipe:
                self.no_recipe.add(f['show'])
                continue
            if f"{row['slug']} {item_code(f['s'], f['e'])}" in recipe['cfg'].get('skip', []):
                continue
            f.update(slug=row['slug'], recipe=recipe)
            key = paths.get(f['path'])
            if time.time() - f['mtime'] >= SETTLE and self.due(key or 'file:' + f['path'], f):
                todo.append(f)
        retry = [f for f in todo if self.items.get(paths.get(f['path']), {}).get('status') == 'retry']
        todo = retry + [f for f in todo if f not in retry]
        fresh = [f for f in todo if time.time() - f['mtime'] <= NEW_FILE_DAYS * 86400]
        self.cards(fresh, paths, False)
        self.backfill = True
        if self.dry or time.time() - self.state.get('poster_sweep', 0) >= POSTER_SWEEP or any(
                v['status'] in ('retry', 'queued') and k.startswith('season:') for k, v in self.items.items()):
            if self.posters() and not self.dry:
                self.state['poster_sweep'] = time.time()
        self.cards([f for f in todo if f not in fresh], paths, True)
        self.flush()
        if not self.dry and not self.manual:
            self.without_files()
        if not self.dry:
            write_json(STATE, self.state)

    def cards(self, files, paths, backfill):
        self.backfill = backfill
        for f in files:
            if self.full():
                break
            self.guard(paths.get(f['path']) or 'file:' + f['path'], {'show': f['show'], 'code': item_code(f['s'], f['e']), 'title': f['title']},
                       lambda f=f: self.card(f, paths))

    def full(self):
        if self.manual and self.backfill:
            return self.slots <= 0
        return self.room <= 0 or self.backfill and self.backfill_full()

    def backfill_full(self):
        """Old files and posters share the reviewer's ChatGPT quota with other agents, so they go a few an hour."""
        self.state['backfill'] = [t for t in self.state.get('backfill', []) if t > time.time() - 3600]
        return not self.dry and len(self.state['backfill']) >= BACKFILL_PER_HOUR

    def guard(self, key, base, fn):
        try:
            return fn()
        except Transient as ex:
            log('try again later:', key, ex)
            return 'later'
        except Exception as ex:
            METRICS['cycle_errors'] += 1
            log('error', key, ex)
            traceback.print_exc(limit=3)
            n = self.items.get(key, {}).get('errors', 0) + 1
            self.mark(key, 'held' if n >= MAX_ERRORS else 'error', **base, reason=f'error x{n}: {str(ex)[:300]}', held_at=time.time())
            self.items[key]['errors'] = n
        return None

    def card(self, f, paths):
        show = self.show(f['slug'])
        season = next((s for s in show['seasons'] if s['number'] == f['s']), None)
        rows = self.episodes(f['slug'], f['s']) if season else []
        row = next((x for x in rows if x['number'] == f['e']), None)
        base = {'show': f['show'], 'slug': f['slug'], 'family': f['recipe']['family'], 'code': item_code(f['s'], f['e']), 'title': f['title'],
                'path': f['path']}
        if not row:
            key = paths.get(f['path']) or 'file:' + f['path']
            self.mark(key, 'no_row', **base, reason=f"tvsportsdb has no row at {base['code']}", checked=time.time())
            self.items[key].pop('errors', None)
            return None
        if not same_title(f['title'], row['title']):
            raise RuntimeError(f"the file says {f['title']!r} but tvsportsdb has {row and row['title']!r} at {base['code']}")
        f, base['title'] = {**f, 'title': row['title']}, row['title']
        key = f"episode:{row['id']}"
        stale = self.items.pop('file:' + f['path'], None)
        if stale and key not in self.items:
            self.items[key] = {'status': 'error', 'since': iso()}
        paths[f['path']] = key
        if self.never.get(str(row['id'])) == row['title']:
            return self.mark(key, 'skipped', **base, reason='this tvsportsdb row is going to be removed')
        if not self.due(key, f):
            return
        base['event'] = season['title']
        cur = self.items.get(key, {})
        if cur.get('nofile') and cur['status'] == 'delivered' and f['recipe']['cfg'].get('stills', True) is False and not self.changed(cur, row, season):
            cur.update(path=f['path'], plex='todo')
            del cur['nofile']
            return
        if row.get('url_poster') not in self.old_art and not replaceable(row.get('url_poster'), cur.get('url'), self.placeholders(), self.digest):
            return self.mark(key, 'existing', **base, url_kept=row['url_poster'])
        src = self.still_source(f)
        if src is None:
            return self.mark(key, 'waiting_source', **base, reason='waits for an earlier session to take spoiler-free stills from')
        ep = {'s': f['s'], 'e': f['e'], 'code': base['code'], 'title': row['title'], 'generic': False, 'file': src, 'duration_ms': 0,
              'date': row.get('originally_available'), 'summary': row.get('summary'),
              'season': {k: v for k, v in season.items() if k != 'episodes'}}
        self.submit(key, base, f['recipe'], 'card', show, {'ep': ep}, {'episode_id': row['id'], 'season': season['title']})

    @staticmethod
    def changed(cur, row, season):
        return (cur.get('title'), cur.get('date'), tribute.tokens(cur.get('event') or '')) != (
            row['title'], row.get('originally_available'), tribute.tokens(season['title']))

    def running(self):
        """(show, season) of every season that is going on or still to come: per series the newest edition that has begun, and,
        after all of those, the ones that have not begun yet."""
        today = dt.date.today()
        oldest, series, days = (today - dt.timedelta(days=60)).year, {}, self.state.setdefault('first_day', {})
        for row in self.by_title.values():
            name, year = slug_year(row['slug'])
            if recipe_for(self.recipes, row['slug']) and row['title'] not in IGNORE and row['slug'] not in self.no_file_skip and (year is None or year >= oldest - 1):
                series.setdefault(name, []).append((year, row['slug']))
        now, later = [], []
        for name, editions in sorted(series.items()):
            begun = []
            for year, slug in editions:
                if year and (slug not in days or time.time() - days[slug]['at'] > 86400):
                    first = next((s for s in sorted(self.show(slug)['seasons'], key=lambda s: s['number']) if s['number']), None)
                    dates = [r['originally_available'][:10] for r in self.episodes(slug, first['number']) if r.get('originally_available')] if first else []
                    days[slug] = {'day': min(dates, default=None), 'at': time.time()}
                if year and (days[slug]['day'] or '9') <= today.isoformat():
                    begun.append(year)
            for year, slug in sorted(editions, key=lambda x: (x[0] or 0, x[1])):
                if year and year < max(begun, default=0):
                    continue
                for s in sorted(self.show(slug)['seasons'], key=lambda s: s['number']):
                    if (year or s['number'] >= oldest) and f"{slug}/{s['number']}" not in self.no_file_skip:
                        (later if year and year not in begun else now).append((self.show(slug), s))
        return now + later

    def without_files(self):
        """Cards for episodes nobody here has a video of. They hold only text, flags and badges, so they are delivered at once,
        and every NOFILE_SAMPLE-th goes to the reviewer instead, inside the hourly quota for old work.
        tvsportsdb allows a number of uploads a day, and the last NOFILE_RESERVE are kept for real files and posters."""
        uploads = uploads_left()
        if uploads is not None and uploads <= NOFILE_RESERVE:
            return
        again = {(v['slug'], int(v['code'][1:].split('E')[0])) for v in self.items.values() if v.get('nofile') and v['status'] in ('retry', 'error')}
        idle = self.state.get('no_file_idle', 0)
        if not again and time.time() - idle < NOFILE_IDLE and all(r['published'] < idle for r in self.recipes.values()):
            return
        self.backfill, self.no_file_skip = True, set(side_file('no-file-skip.json'))
        here = {(f['slug'], f['s'], f['e']) for f in self.files if f.get('slug')}
        seen, batch, work = self.state.setdefault('no_file_seen', {}), [], False
        try:
            for show, season in self.running():
                recipe = recipe_for(self.recipes, show['slug'])
                at = seen.get(str(season['id']), 0)
                if at > recipe['published'] and time.time() - at < NOFILE_RECHECK and (show['slug'], season['number']) not in again:
                    continue
                left = False
                for row in self.episodes(show['slug'], season['number']):
                    if (show['slug'], season['number'], row['number']) in here:
                        continue
                    job = self.no_file_job(show, season, row, recipe)
                    if not job:
                        continue
                    work = True
                    if row['id'] % NOFILE_SAMPLE:
                        if len(batch) >= NOFILE_PER_CYCLE:
                            left = True
                            break
                        batch.append(job)
                    elif self.full():
                        left = True
                    elif self.guard(job[0], job[1], lambda: self.submit(job[0], job[1], recipe, 'card', show, *job[2:4])) == 'later':
                        left = True
                if not left:
                    seen[str(season['id'])] = time.time()
                if len(batch) >= NOFILE_PER_CYCLE:
                    break
            if not work:
                self.state['no_file_idle'] = time.time()
        except Transient as ex:
            log('cards without a file, try again later:', ex)
        self.deliver_batch(batch)
        for j in batch:
            if self.items.get(j[0], {}).get('status') not in FINAL:
                seen.pop(str(j[2]['ep']['season']['id']), None)

    def no_file_job(self, show, season, row, recipe):
        """(key, base, spec, extra, recipe, show), or None when there is nothing to make for this row."""
        key, code = f"episode:{row['id']}", item_code(season['number'], row['number'])
        cur = self.items.get(key, {})
        if row.get('is_deleted') or not row.get('title') or UNDECIDED.search(row['title']) or self.never.get(str(row['id'])) == row['title']:
            return None
        if f"{show['slug']} {code}" in recipe['cfg'].get('skip', []) or cur.get('status') in FINAL and not cur.get('nofile') or cur.get('status') == 'pending':
            return None
        if cur and not self.todo(key, recipe) and not (cur['status'] == 'delivered' and self.changed(cur, row, season)):
            return None
        if not replaceable(row.get('url_poster'), cur.get('url'), self.placeholders(), self.digest):
            return None
        base = {'show': show['title'], 'slug': show['slug'], 'family': recipe['family'], 'code': code, 'title': row['title'], 'event': season['title'],
                'date': row.get('originally_available'), 'nofile': True}
        ep = {'s': season['number'], 'e': row['number'], 'code': code, 'title': row['title'], 'generic': False, 'file': '', 'duration_ms': 0,
              'date': row.get('originally_available'), 'summary': row.get('summary'), 'nofile': True,
              'season': {k: v for k, v in season.items() if k != 'episodes'}}
        return key, base, {'ep': ep}, {'episode_id': row['id'], 'season': season['title']}, recipe, show

    def deliver_batch(self, batch):
        """Drawn side by side, uploaded one at a time, and the state is saved after each so that an upload is never forgotten."""
        root = WORK / 'nofile'
        shutil.rmtree(root, ignore_errors=True)

        def draw(j):
            try:
                return self.render(f"{j[1]['slug']}__{j[1]['code']}", 'card', j[4], j[5], j[2], root / j[0].replace(':', '-'), 0, j[1]['code'])
            except Exception as ex:
                return ex

        def put(j, got):
            if isinstance(got, Exception):
                raise got
            key, base, _, extra = j[:4]
            meta = {'job': f"{base['slug']}__{base['code']}", 'key': key, 'kind': 'card', **base, **extra}
            src = root / key.replace(':', '-') / got['candidates'][0]['file']
            try:
                new = deliver(self.state, meta, src)
            except Moved as ex:
                log('made again later:', meta['job'], ex)
                self.items.pop(key, None) if not self.items.get(key, {}).get('url') else self.items[key].update(status='retry')
                return
            self.items[key] = {**base, **new, 'missing': got['missing'], 'since': iso()}

        with concurrent.futures.ThreadPoolExecutor(RENDERERS) as pool:
            for j, got in zip(batch, pool.map(draw, batch)):
                METRICS['last_tick'] = time.time()
                if self.guard(j[0], j[1], lambda: put(j, got)) == 'later':
                    break
                write_json(STATE, self.state)
        shutil.rmtree(root, ignore_errors=True)

    def still_source(self, f):
        rule = session(f['recipe']['cfg'], f['title'])
        if not rule.get('source'):
            return f['path']
        found = [x for x in self.files if x['show'] == f['show'] and x['s'] == f['s'] and x['e'] < f['e'] and re.search(rule['source'], x['title'], re.I)]
        return max(found, key=lambda x: x['e'])['path'] if found else (f['path'] if rule.get('stills') is False else None)

    def posters(self):
        """True when every season was looked at (no job waits for room)."""
        self.winners = tribute.Winners(STATE.parent / 'winners')
        have = {(f['show'], f['s']) for f in self.files}
        shows_on_disk = {f['show'] for f in self.files}
        latest = {}
        for row in self.by_title.values():
            series, year = slug_year(row['slug'])
            latest[series] = max(latest.get(series, 0), year or 0)
        for row in sorted(self.by_title.values(), key=lambda s: s['slug']):
            recipe = recipe_for(self.recipes, row['slug'])
            (series, year), this = slug_year(row['slug']), dt.date.today().year
            on_disk = row['title'] in shows_on_disk
            current = year is None or year >= this or year == latest[series] == this - 1
            if not recipe or recipe['cfg'].get('posters') is False or not (on_disk or current):
                continue
            show = self.show(row['slug'])
            for season in sorted(show['seasons'], key=lambda s: s['number']):
                if year is None and not on_disk and season['number'] < this:
                    continue
                base = {'show': row['title'], 'slug': row['slug'], 'family': recipe['family'], 'code': item_code(season['number'], 0),
                        'title': season['title']}
                got = self.guard(f"season:{season['id']}", base, lambda: self.poster(recipe, show, season, base, (row['title'], season['number']) in have))
                if got == 'later':
                    return False
                if got == 'full':
                    return False
        return True

    def poster(self, recipe, show, season, base, on_disk):
        key, cfg, honour = f"season:{season['id']}", recipe['cfg'], tribute_cfg(recipe, show['slug'])
        cur = self.items.get(key, {})
        moved = cur.get('title') and tribute.tokens(cur['title']) != tribute.tokens(season['title'])
        bare = on_disk and cur.get('bare') and cur.get('status') == 'delivered'
        late = bool(honour) and cur.get('tributed') is False and cur.get('status') in ('delivered', 'shadow')
        if moved and cur['status'] in ('delivered', 'shadow', 'held'):
            log('season row was renumbered', key, cur['title'], '->', season['title'])
        elif late or bare:
            pass
        elif not self.todo(key, recipe):
            return None
        if cur.get('status') == 'pending':
            return None
        trib, state = None, 'none'
        if honour and not tribute.SESSION.search(tribute.TAIL.sub('', season['title'])):
            state, trib = self.winners.find(show['slug'], season, show['seasons'], honour)
        if late and not trib and not moved and not bare:
            return None
        if state == 'pending' and not on_disk and not (moved and cur.get('url')):
            return self.mark(key, 'waiting', **base, reason='last edition is not decided yet')
        if season.get('url_poster') not in self.old_art and not replaceable(season.get('url_poster'), cur.get('url'), self.placeholders(), self.digest):
            return self.mark(key, 'existing', **base, url_kept=season['url_poster'])
        if self.full():
            if cur.get('status') != 'retry':
                self.mark(key, 'queued', **base)
            return 'full'
        still = None
        if not trib and cfg.get('poster_source'):
            still = self.own_file(base['show'], season['number'], cfg['poster_source'])
            if not still and on_disk:
                return self.mark(key, 'waiting', **base, reason='waits for a file to take the still from')
        art = self.winners.event_art(show['slug'], season, cfg['event_art']) if cfg.get('event_art') and not trib and not still else None
        eps = self.episodes(show['slug'], season['number'])
        full = {**season, 'episodes': eps, 'tribute': trib}
        extra = {'season_id': season['id'], 'season': season['title'], 'bare': bool(cfg.get('poster_source') and not trib and not still),
                 'tribute': f"{trib['winner']} ({trib['team'] or 'no team'}), {trib['season']}" if trib else None,
                 'not_before': (dt.date.fromisoformat(trib['date']) + dt.timedelta(days=POSTER_DELAY_DAYS)).isoformat() if trib and trib.get('date') else None}
        self.submit(key, base, recipe, 'poster', show, {'season': full, 'still_file': still, 'event_art': art}, extra)
        return None

    def own_file(self, show, number, pattern):
        hits = [f for f in self.files if f['show'] == show and f['s'] == number and re.search(pattern, f['title'], re.I)]
        return max(hits, key=lambda f: f['e'])['path'] if hits else None

    def submit(self, key, base, recipe, kind, show, spec, extra):
        self.plan.append((kind, base['show'], base['code'], base['title'], extra.get('tribute') or ''))
        by_hand = self.manual and self.backfill
        if by_hand:
            self.slots -= 1
        else:
            self.room -= 1
        if self.dry:
            return
        if by_hand:
            self.batch.append((key, base, (recipe, kind, show, spec, extra, EXCHANGE / 'manual')))
            return
        if self.backfill:
            self.state.setdefault('backfill', []).append(time.time())
        self.make(key, base, recipe, kind, show, spec, extra, EXCHANGE)

    def flush(self):
        batch, self.batch = self.batch, []
        with concurrent.futures.ThreadPoolExecutor(RENDERERS) as pool:
            for _ in pool.map(lambda j: self.guard(j[0], j[1], lambda: self.make(j[0], j[1], *j[2])), batch):
                METRICS['last_tick'] = time.time()

    def make(self, key, base, recipe, kind, show, spec, extra, box):
        cur = self.items.get(key, {})
        offset = cur.get('offset', 0) if cur.get('status') == 'retry' and not base.get('nofile') else 0
        name = f"{base['slug']}__{base['code']}"
        log('render', name, repr(base['title']))
        out = box / 'pending' / f'.{name}'
        got = self.render(name, kind, recipe, show, spec, out, offset, base['code'])
        if not got['candidates']:
            return self.mark(key, 'held', **base, reason='no more stills to try', held_at=time.time())
        notes = recipe['cfg'].get('notes', '')
        if base.get('nofile'):
            notes += NOFILE_NOTES
        meta = {'job': name, 'key': key, 'kind': kind, **base, 'candidates': got['candidates'], 'missing': got['missing'], 'offset': offset,
                'retry_note': cur.get('why', ''), 'notes': notes, 'created': iso(), **extra,
                'references': [] if base.get('nofile') else self.references(recipe['family'], kind, out)}
        write_json(out / 'meta.json', meta)
        final = box / 'pending' / name
        shutil.rmtree(final, ignore_errors=True)
        os.replace(out, final)
        self.mark(key, 'pending', **base, job=name, missing=got['missing'])

    @staticmethod
    def render(name, kind, recipe, show, spec, out, offset, code):
        shutil.rmtree(out, ignore_errors=True)
        slim = {k: v for k, v in show.items() if k != 'seasons'}
        sj = WORK / f'{name}.json'
        write_json(sj, {'kind': kind, 'recipe': str(recipe['dir']), 'cfg': recipe['cfg'], 'show': slim, 'code': code,
                        'kit': str(HOME / 'kit'), 'work': str(sj.with_suffix('.work')), 'out': str(out), 'offset': offset, **spec})
        r = subprocess.run([sys.executable, str(HERE / 'render_job.py'), str(sj)], capture_output=True, text=True, timeout=1500)
        res = sj.with_suffix('.result.json')
        if r.returncode or not res.exists():
            raise RuntimeError('render failed: ' + ' | '.join(r.stderr.strip().splitlines()[-3:]))
        got = json.loads(res.read_text())
        res.unlink()
        sj.unlink()
        shutil.rmtree(sj.with_suffix('.work'), ignore_errors=True)
        return got

    def references(self, family, kind, out):
        d = STATE.parent / 'references' / family / kind
        refs = []
        for p in sorted(d.glob('*.jpg'), key=lambda p: -p.stat().st_mtime)[:2] if d.is_dir() else []:
            shutil.copyfile(p, out / f'ref_{len(refs) + 1}.jpg')
            refs.append({'file': f'ref_{len(refs) + 1}.jpg', 'code': p.stem})
        return refs


def keep_reference(meta, src):
    d = STATE.parent / 'references' / meta['family'] / meta['kind']
    d.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, d / f"{meta['job']}.jpg")
    for p in sorted(d.glob('*.jpg'), key=lambda p: -p.stat().st_mtime)[4:]:
        p.unlink()


def shadow_path(meta):
    name = re.sub(r'[/\\:]+', '-', f"{meta['show']} - {meta['code']} - {meta['title']}.jpg")
    return SHADOW / meta['family'] / ('kort' if meta['kind'] == 'card' else 'posters') / name


def upload(db, meta, src):
    """The live row is read again right before the write: art someone added while the job waited stays."""
    if meta['kind'] == 'show':
        row = db.show(meta['slug'])
        return row, lambda: db.set_image('show', row['id'], meta['slug'], None, None, Path(src).read_bytes(), meta['job'] + '.jpg', row['version'])
    s, e = int(meta['code'][1:].split('E')[0]), int(meta['code'].split('E')[1])
    if meta['kind'] == 'card':
        row = next((x for x in db.episodes(meta['slug'], s) if x['id'] == meta['episode_id']), None)
        season = db.season(meta['slug'], s)
        if not season or plain(season['title']) != plain(meta['season']):
            raise Moved('the season became another event while the job waited')
    else:
        row = db.season(meta['slug'], s)
        if row and row['id'] != meta['season_id']:
            row = None
    if not row or plain(row['title']) != plain(meta['title']):
        raise Moved('the row was renumbered while the job waited')
    kind = 'episode' if meta['kind'] == 'card' else 'season'
    num = (s, row['number']) if kind == 'episode' else (row['number'], None)
    return row, lambda: db.set_image(kind, row['id'], meta['slug'], *num, Path(src).read_bytes(), meta['job'] + '.jpg', row['version'])


def too_early(meta):
    """A poster naming a fresh winner waits, so the public site gives nothing away."""
    return (meta.get('not_before') or '') > dt.date.today().isoformat()


def deliver(state, meta, src, approved=False):
    if not approved and (not is_live(meta['family']) or too_early(meta)):
        dst = shadow_path(meta)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        return {'status': 'shadow', 'file': str(dst), 'meta': {k: v for k, v in meta.items() if k not in ('candidates', 'references')}}
    c = Cycle.__new__(Cycle)
    c.state = state
    row, put = upload(TVSportsDB(), meta, src)
    cur = state['items'].get(meta['key'], {})
    now = row.get('url_poster')
    old = meta['kind'] != 'show' and now in side_file('old-art.json')
    if not old and not replaceable(now, cur.get('url'), c.placeholders(), c.digest):
        return {'status': 'existing', 'url_kept': now}
    if old:
        keep_old(meta, now)
    url = put()
    METRICS['delivered_total'] += 1
    log('delivered', meta['job'], url)
    return {'status': 'delivered', 'url': url, 'plex': 'todo', 'md5': hashlib.md5(Path(src).read_bytes()).hexdigest()}


def again(cur):
    return {**{k: cur[k] for k in ('show', 'slug', 'family', 'code', 'title', 'path', 'url', 'event', 'date', 'nofile') if k in cur}, 'status': 'retry', 'since': iso()}


def decisions():
    files = [f for box in boxes() for f in sorted((box / 'decisions').glob('*.json'))]
    if not files:
        return
    state = load_state()
    for f in files:
        try:
            apply_decision(state, json.loads(f.read_text()), f.parent.parent)
        except Moved as ex:
            pdir = f.parent.parent / 'pending' / f.stem
            meta = json.loads((pdir / 'meta.json').read_text())
            log('made again:', f.stem, ex)
            state['items'][meta['key']] = {**again(state['items'].get(meta['key'], {})), 'why': str(ex)}
            shutil.rmtree(pdir)
        except Transient as ex:
            log('decisions wait:', ex)
            break
        except Exception as ex:
            log('decision not applied, tried again next minute:', f.name, ex)
            METRICS['cycle_errors'] += 1
            if time.time() - f.stat().st_mtime < 86400:
                continue
        (EXCHANGE / 'done').mkdir(exist_ok=True)
        os.replace(f, EXCHANGE / 'done' / f.name)
        write_json(STATE, state)


def apply_decision(state, d, box):
    name = d.get('job', '')
    pdir = box / 'pending' / name
    if not JOB_RE.fullmatch(name) or not (pdir / 'meta.json').exists():
        return log('decision for unknown job', name)
    meta = json.loads((pdir / 'meta.json').read_text())
    cur = state['items'].get(meta['key'], {})
    base = {k: meta[k] for k in ('show', 'slug', 'family', 'code', 'title')}
    if meta.get('path'):
        base['path'] = meta['path']
    if meta['kind'] == 'card':
        base['event'] = meta['season']
        if meta.get('nofile'):
            base.update(nofile=True, date=meta.get('date'))
    if meta['kind'] == 'poster':
        base['tributed'] = bool(meta.get('tribute'))
        if meta.get('bare'):
            base['bare'] = True
    if meta.get('missing'):
        base['missing'] = meta['missing']
    if cur.get('url'):
        base['url'] = cur['url']
    why, action = str(d.get('why') or '')[:500], d.get('action')
    if action == 'pick':
        src = pdir / meta['candidates'][int(d['pick']) - 1]['file']
        new = {**base, **deliver(state, meta, src), 'why': why}
        if new['status'] in ('delivered', 'shadow'):
            if not meta.get('nofile'):
                keep_reference(meta, src)
    elif action == 'retry' and not meta.get('nofile') and cur.get('retries', 0) < MAX_RETRIES:
        new = {**base, 'status': 'retry', 'why': why, 'retries': cur.get('retries', 0) + 1, 'offset': meta['offset'] + len(meta['candidates'])}
    else:
        new = {**base, 'status': 'held', 'held_at': time.time(), 'reason': ('reviewer: ' if action == 'hold' else 'no good picture after all rounds: ') + why}
    state['items'][meta['key']] = {**new, 'since': iso()}
    dst = EXCHANGE / 'done' / name
    shutil.rmtree(dst, ignore_errors=True)
    dst.parent.mkdir(exist_ok=True)
    if box != EXCHANGE:
        for p in pdir.glob('*.jpg'):
            if action != 'pick' or p != src:
                p.unlink()
    os.replace(pdir, dst)


def release():
    """Manual review is over: what still waits there goes to Hermes."""
    if not manual():
        for p in (EXCHANGE / 'manual/pending').glob('[!.]*'):
            if not (EXCHANGE / 'manual/decisions' / f'{p.name}.json').exists():
                shutil.rmtree(EXCHANGE / 'pending' / p.name, ignore_errors=True)
                os.replace(p, EXCHANGE / 'pending' / p.name)


def redo():
    """HOME/agent/redo lists pictures to make again, one '<show slug> <SxxExx>' a line."""
    f = HOME / 'agent/redo'
    if not f.exists():
        return
    want, state = {tuple(line.split()) for line in f.read_text().splitlines() if line.strip()}, load_state()
    for k, v in state['items'].items():
        if (v.get('slug'), v.get('code')) in want and v.get('status') in ('delivered', 'held'):
            state['items'][k] = again(v)
            want.discard((v['slug'], v['code']))
    write_json(STATE, state)
    f.unlink()
    if want:
        log('redo: nothing delivered or held for', sorted(want))


def promote():
    """A family that went live: upload its shadow pictures that the owner left in the folder."""
    state, n = load_state(), 0
    for v in state['items'].values():
        if v.get('status') != 'shadow' or not is_live(v['family']) or too_early(v['meta']):
            continue
        if not Path(v['file']).exists():
            v.update(status='held', held_at=time.time(), since=iso(), reason='the owner removed the shadow picture')
        else:
            try:
                v.update(deliver(state, v['meta'], v['file']), since=iso())
                v.pop('meta', None)
            except Moved as ex:
                log('made again:', v['code'], ex)
                fresh = again(v)
                v.clear()
                v.update(fresh)
            except Exception as ex:
                log('promotion failed', v['code'], ex)
                METRICS['cycle_errors'] += 1
                break
            n += 1
        write_json(STATE, state)
        if n >= 20:
            break


def approved():
    """Posters made by hand that the owner said yes to: HOME/approved/<show slug>/<round>.jpg, or show.jpg
    for the show itself. Uploaded also when the family is not live."""
    root = HOME / 'approved'
    files = sorted(f for f in root.glob('*/*.jpg') if (f.stem.isdigit() or f.stem == 'show') and time.time() - f.stat().st_mtime > 10) if root.is_dir() else []
    if not files:
        return
    state, db, shows, recipes = load_state(), TVSportsDB(), {}, load_recipes()
    for f in files:
        slug, n = f.parent.name, None if f.stem == 'show' else int(f.stem)
        try:
            show = shows.get(slug) or shows.setdefault(slug, db.show(slug))
            recipe = recipe_for(recipes, slug)
            base = {'show': show['title'], 'slug': slug, 'family': recipe['family'] if recipe else slug}
            if n is None:
                key, base = f"show:{show['id']}", {**base, 'code': 'SHOW', 'title': show['title']}
                meta = {**base, 'kind': 'show', 'key': key, 'job': f'{slug}__show-approved'}
            else:
                row = next(x for x in show['seasons'] if x['number'] == n)
                key, base = f"season:{row['id']}", {**base, 'code': item_code(n, 0), 'title': row['title']}
                meta = {**base, 'kind': 'poster', 'key': key, 'season_id': row['id'], 'job': f'{slug}__S{n:02d}-approved'}
            new = deliver(state, meta, f, approved=True)
        except Exception as ex:
            log('approved poster failed', slug, n, type(ex).__name__, ex)
            METRICS['cycle_errors'] += 1
            if getattr(ex, 'status', None) == 429:
                break
            continue
        state['items'][key] = {**base, **new, 'tributed': True, 'why': 'made by hand, approved by the owner', 'since': iso()}
        write_json(STATE, state)
        dst = root / ('uploaded' if new['status'] == 'delivered' else 'kept-existing') / slug / f.name
        dst.parent.mkdir(parents=True, exist_ok=True)
        os.replace(f, dst)


def refresh_plex():
    """Plex ignores a second refresh of a season that comes too soon, so each picture is compared until it is the uploaded one."""
    state, seasons = load_state(), {}
    sent = state.setdefault('plex_sent', {})
    for k, v in state['items'].items():
        if v.get('status') == 'delivered' and v.get('plex') != 'shown' and not v.get('nofile'):
            seasons.setdefault((v['slug'], None if k.startswith('show:') else int(v['code'][1:].split('E')[0])), []).append((k, v))
    plex, changed = Plex(), False
    for (slug, s), items in seasons.items():
        last = sent.get(f'{slug}/{s}', {'at': 0, 'tries': 0})
        if time.time() - last['at'] < min(PLEX_WAIT * 2 ** max(0, last['tries'] - 1), 6 * 3600):
            continue
        changed = True
        try:
            for k, v in items:
                if not v.get('md5'):
                    v['md5'] = hashlib.md5(Path(v['file']).read_bytes()).hexdigest()
                kind = k.split(':')[0]
                if plex.picture(slug, v['code'], kind) == v['md5'] or kind != 'show' and plex.replace_old(slug, v['code'], kind, v['md5']):
                    v['plex'] = 'shown'
            left = [v for _, v in items if v['plex'] != 'shown']
            if not left:
                sent.pop(f'{slug}/{s}', None)
                continue
            done = 'refreshed' if plex.refresh(slug, s) else 'not in Plex yet'
        except Exception as ex:
            log('Plex refresh failed:', type(ex).__name__)
            break
        for v in left:
            v['plex'] = done
        sent[f'{slug}/{s}'] = {'at': time.time(), 'tries': last['tries'] + 1}
    if changed:
        write_json(STATE, state)


def rows(state, *statuses):
    return sorted(({'key': k, **{a: b for a, b in v.items() if a != 'meta'}} for k, v in state['items'].items() if v['status'] in statuses),
                  key=lambda r: (r.get('show') or '', r.get('code') or ''))


def publish_status(cycle=None):
    state = load_state()
    counts = {}
    for v in state['items'].values():
        counts[v['status']] = counts.get(v['status'], 0) + 1
    pend = [json.loads(p.read_text())['created'] for p in (EXCHANGE / 'pending').glob('*/meta.json')]
    hb = EXCHANGE / 'heartbeat'
    METRICS.update(counts=counts, held=rows(state, 'held'), heartbeat=hb.stat().st_mtime if hb.exists() else 0,
                   pending_oldest=time.time() - min(dt.datetime.fromisoformat(p).timestamp() for p in pend) if pend else 0)
    d = HOME / 'agent'
    write_json(d / 'status.json', {'updated': iso(), 'live': sorted(LIVE), 'counts': counts, 'pending_review': len(pend), 'pending_manual': sum(1 for _ in (EXCHANGE / 'manual/pending').glob('*/meta.json')),
                                   'hermes_heartbeat': iso(METRICS['heartbeat']) if METRICS['heartbeat'] else None})
    write_json(d / 'held.json', rows(state, 'held', 'error'))
    write_json(d / 'waiting.json', rows(state, 'waiting', 'waiting_source', 'queued', 'retry'))
    write_json(d / 'recent.json', sorted(rows(state, 'delivered', 'shadow'), key=lambda r: r['since'])[-200:])
    write_json(d / 'missing-assets.json', sorted({m for v in state['items'].values() for m in v.get('missing') or []}))
    if cycle:
        write_json(d / 'uncovered.json', {'not_in_tvsportsdb': sorted(cycle.unknown), 'no_recipe': sorted(cycle.no_recipe),
                                          'no_tvsportsdb_row': [f"{r['show']} {r['code']} {r['title']}" for r in rows(state, 'no_row')]})


def label(v):
    return str(v or '').replace('\\', '\\\\').replace('"', '\\"').replace('\n', ' ')


def metrics_text():
    g = [('last_cycle_timestamp_seconds', METRICS['last_cycle']), ('hermes_heartbeat_timestamp_seconds', METRICS.get('heartbeat', 0)),
         ('pending_oldest_seconds', METRICS.get('pending_oldest', 0)), ('cycle_errors_total', METRICS['cycle_errors']),
         ('delivered_total', METRICS['delivered_total'])]
    lines = [f'sport_agent_{k} {v}' for k, v in g]
    lines += [f'sport_agent_items{{status="{k}"}} {v}' for k, v in sorted((METRICS.get('counts') or {}).items())]
    for r in METRICS.get('held') or []:
        labels = ','.join(f'{k}="{label(r.get(k))}"' for k in ('key', 'show', 'code', 'title', 'reason'))
        lines.append(f"sport_agent_held_item{{{labels}}} {r.get('held_at') or 1}")
    return '\n'.join(lines) + '\n'


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        ok = time.time() - METRICS['last_tick'] < 3600
        code, body = {'/healthz': (200 if ok else 503, b'ok\n'), '/metrics': (200, metrics_text().encode())}.get(self.path, (404, b''))
        self.send_response(code)
        self.send_header('Content-Type', 'text/plain; version=0.0.4')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def prune_done(days=14):
    for p in (EXCHANGE / 'done').glob('*'):
        if p.stat().st_mtime < time.time() - days * 86400:
            shutil.rmtree(p) if p.is_dir() else p.unlink()


def serve():
    os.umask(0o002)
    for d in ('pending', 'decisions', 'done', 'manual/pending', 'manual/decisions'):
        (EXCHANGE / d).mkdir(parents=True, exist_ok=True)
    threading.Thread(target=http.server.ThreadingHTTPServer(('0.0.0.0', int(E('PORT', '8080'))), Handler).serve_forever, daemon=True).start()
    log('sport agent worker up, live families:', ', '.join(sorted(LIVE)) or 'none (shadow)')
    trigger, next_cycle = HOME / 'agent/run-now', 0.0
    while True:
        METRICS['last_tick'] = time.time()
        cycle = None
        try:
            decisions()
            release()
            redo()
            promote()
            approved()
            refresh_plex()
            if time.time() >= next_cycle or trigger.exists():
                trigger.unlink(missing_ok=True)
                next_cycle = time.time() + CYCLE
                cycle = Cycle()
                cycle.run()
                METRICS['last_cycle'] = time.time()
                prune_done()
            publish_status(cycle)
        except Exception as ex:
            METRICS['cycle_errors'] += 1
            log('loop error:', ex)
            traceback.print_exc(limit=5)
        time.sleep(60)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=['serve', 'scan'])
    ap.add_argument('--limit', type=int, default=40)
    a = ap.parse_args()
    if a.cmd == 'serve':
        return serve()
    c = Cycle(dry=True)
    c.room = a.limit
    c.run()
    for r in c.plan:
        print(*r, sep='\t')
    print(len(c.plan), 'jobs; not in tvsportsdb:', sorted(c.unknown), 'no recipe:', sorted(c.no_recipe))
    for r in rows(c.state, 'held', 'error', 'waiting', 'waiting_source'):
        print(r['status'], r['show'], r['code'], r['title'], r.get('reason'), sep='\t')


if __name__ == '__main__':
    main()
