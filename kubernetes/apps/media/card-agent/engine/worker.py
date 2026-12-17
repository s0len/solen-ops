"""Card agent worker: finds new episodes, renders candidate cards for Hermes to judge, delivers the chosen ones.

  python worker.py serve          loop forever (the pod)
  python worker.py once [--dry]   one scan + render cycle, then process decisions (testing)
  python worker.py scan           print what a cycle would do, touch nothing

Hermes never writes to the NAS; it only drops decision files that cardctl.py writes. RECIPES.md describes the contract.
"""
import argparse
import datetime as dt
import http.server
import io
import json
import os
import re
import shutil
import sys
import threading
import time
import traceback
import urllib.request
from pathlib import Path

import job
import nightly
import titles
from cardlib import ENGINE_HOME, code

E = os.environ.get
MODE = E('CARDS_MODE', 'shadow')
NAS = Path(E('CARDS_NAS_POSTERS', '/mnt/truenas/data/posters'))
DEST = Path(E('CARDS_DEST', NAS / '_maker/Solen-artwork/cards'))
SHADOW = Path(E('CARDS_SHADOW_DIR', NAS / '_maker/Granska-kort/nya-avsnitt'))
MANIFEST = Path(E('CARDS_MANIFEST', NAS / '_maker/Solen-artwork-claude-cards.json'))
MEDIUX_MANIFEST = Path(E('CARDS_MEDIUX_MANIFEST', NAS / '_maker/Solen-artwork-mediux-cards.json'))
STATUS = Path(E('CARDS_STATUS_DIR', ENGINE_HOME / 'agent'))
EXCHANGE = Path(E('CARDS_EXCHANGE', '/exchange'))
STATE = Path(E('CARDS_STATE', '/state/state.json'))
WORK = Path(E('CARDS_WORK', '/work'))
MEDIA_MAP = [tuple(x.split('=', 1)) for x in E('CARDS_MEDIA_MAP', '/data/media=/mnt/truenas/data/media').split(',') if '=' in x]
ROOTS = [r for r in E('CARDS_SONARR_ROOTS', '/data/media/serier,/data/media/anime-serier,/data/media/barnserier').split(',') if r]
TITLE_CARDS_URL = E('CARDS_TITLE_CARDS_URL',
                    'https://raw.githubusercontent.com/s0len/meta-manager-config/main/metadata/series/title_cards.yaml')
CYCLE = int(E('CARDS_CYCLE_SECONDS', '1800'))
LOOKBACK_DAYS = int(E('CARDS_LOOKBACK_DAYS', '14'))
MEDIUX_RECENT_DAYS = int(E('CARDS_MEDIUX_RECENT_DAYS', '120'))
TITLE_WAIT_DAYS = int(E('CARDS_TITLE_WAIT_DAYS', '21'))
PLEX_WAIT_DAYS = int(E('CARDS_PLEX_WAIT_DAYS', '7'))
MAX_JOBS = int(E('CARDS_MAX_JOBS_PER_CYCLE', '6'))
MAX_RETRIES = int(E('CARDS_MAX_RETRIES', '2'))
SYNC_TARGET = int(E('CARDS_SYNC_TARGET', '1'))
SWEEP_HOUR = int(E('CARDS_SWEEP_HOUR', '4'))
RECHECK = ('waiting_title', 'waiting_plex', 'waiting_file', 'waiting_mediux', 'queued', 'error', 'retry', 'held', 'new_show')
MAX_ERRORS = int(E('CARDS_MAX_ERRORS', '3'))
LOCK = threading.Lock()
METRICS = {'last_cycle': 0.0, 'last_tick': time.time(), 'cycle_errors': 0, 'delivered_total': 0}


def now():
    return dt.datetime.now(dt.timezone.utc)


def iso(t=None):
    return (t or now()).isoformat(timespec='seconds')


def age_days(s):
    try:
        return (now() - dt.datetime.fromisoformat(s)).total_seconds() / 86400
    except Exception:
        return 0.0


def log(*a):
    print(time.strftime('%H:%M:%S'), *a, flush=True)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.part')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + '\n')
    os.replace(tmp, path)


def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {'cursor': iso(now() - dt.timedelta(days=LOOKBACK_DAYS)), 'last_sweep': '', 'eps': {}, 'shows': {}}


def media_path(p):
    for a, b in MEDIA_MAP:
        if p and p.startswith(a + '/'):
            return b + p[len(a):]
    return p


def card_index(*dirs):
    idx = {}
    for d in dirs:
        if not d.is_dir():
            continue
        for f in os.listdir(d):
            m = re.search(r' - S(\d+)E(\d+)\.\w+$', f)
            if not m:
                continue
            for k, v in re.findall(r'\{(tmdb|tvdb|imdb)-([^}]+)\}', f):
                idx[(f'{k}-{v}', int(m[1]), int(m[2]))] = d / f
    return idx


def card_keys(names):
    for f in names:
        m = re.search(r' - S(\d+)E(\d+)\.\w+$', f)
        if m:
            for k, v in re.findall(r'\{(tmdb|tvdb|imdb)-([^}]+)\}', f):
                yield (f'{k}-{v}', int(m[1]), int(m[2]))


def has_card(idx, ids, s, e):
    for k, v in ids.items():
        if v and (f'{k}-{v}', s, e) in idx:
            return idx[(f'{k}-{v}', s, e)]
    return None


def recipe_index():
    out = {}
    for slug in job.all_recipes():
        try:
            rd, show, agent = job.load_recipe(slug)
        except Exception as ex:
            log('recipe unreadable', slug, ex)
            continue
        published = (rd / 'PUBLISHED').stat().st_mtime if (rd / 'PUBLISHED').exists() else 0
        entry = {'slug': slug, 'dir': rd, 'show': show, 'agent': agent, 'published': published}
        for k, v in (show.get('ids') or {}).items():
            if v:
                out[f'{k}-{v}'] = entry
    return out


def mediux_shows():
    rows = json.loads(MEDIUX_MANIFEST.read_text()) if MEDIUX_MANIFEST.exists() else []
    out = {}
    for r in rows:
        if r.get('replaced_by'):
            continue
        m = re.match(r'(.*) - S\d+E\d+\.\w+$', r.get('file', ''))
        if m and r.get('tvdb'):
            out.setdefault(int(r['tvdb']), {'prefix': m[1], 'show': r.get('show')})
    return out


def title_cards():
    try:
        import yaml
        raw = urllib.request.urlopen(TITLE_CARDS_URL, timeout=60).read()
        meta = (yaml.safe_load(raw) or {}).get('metadata') or {}
    except Exception as ex:
        log('title_cards.yaml unavailable:', ex)
        return None
    out = {}
    for tv, show in meta.items():
        for s, season in ((show or {}).get('seasons') or {}).items():
            for e, ep in ((season or {}).get('episodes') or {}).items():
                if isinstance(ep, dict) and ep.get('url_poster'):
                    try:
                        out[(int(tv), int(s), int(e))] = ep['url_poster']
                    except (TypeError, ValueError):
                        continue
    return out


class Cycle:
    def __init__(self, dry=False):
        from sources import Plex, Sonarr
        self.dry = dry
        self.sonarr = Sonarr()
        self.plex = Plex() if E('PLEX_URL') else None
        self.state = load_state()
        self.recipes = recipe_index()
        self.mediux = mediux_shows()
        self.idx = card_index(DEST, SHADOW) if MODE == 'shadow' else card_index(DEST)
        self.series = {s['id']: s for s in self.sonarr.series()}
        self.by_tvdb = {s.get('tvdbId'): s for s in self.series.values()}
        self.eps_cache = {}
        self.plex_cache = {}
        self.cards_yaml = None
        self.our_cards = None
        self.plan = []
        self.jobs_run = 0

    def episodes(self, series_id):
        if series_id not in self.eps_cache:
            self.eps_cache[series_id] = {(x['seasonNumber'], x['episodeNumber']): x for x in self.sonarr.episodes(series_id)}
        return self.eps_cache[series_id]

    def in_scope(self, series):
        path = series.get('path') or ''
        return not ROOTS or any(path.startswith(r.rstrip('/') + '/') for r in ROOTS)

    def candidates_keys(self):
        keys = set()
        start = self.state['cursor']
        newest = start
        for h in self.sonarr.imports_since(start):
            ep = h.get('episode') or {}
            sid = h.get('seriesId') or ep.get('seriesId')
            if sid and ep.get('seasonNumber') is not None:
                keys.add((sid, ep['seasonNumber'], ep['episodeNumber']))
            newest = max(newest, h.get('date') or newest)
        self.new_cursor = newest
        for k, v in self.state['eps'].items():
            if v.get('status') in RECHECK or v.get('untitled') is not None:
                tv, sn, en = (int(x) for x in k.split(':'))
                series = self.by_tvdb.get(tv)
                if series:
                    keys.add((series['id'], sn, en))
        today = now().strftime('%Y-%m-%d')
        if self.state.get('last_sweep') != today and (now().astimezone().hour >= SWEEP_HOUR or not self.state.get('last_sweep')):
            recent = (now() - dt.timedelta(days=MEDIUX_RECENT_DAYS)).strftime('%Y-%m-%d')
            for sid, s in self.series.items():
                tv = s.get('tvdbId')
                ours = f'tvdb-{tv}' in self.recipes
                if not (ours or tv in self.mediux) or not self.in_scope(s):
                    continue
                for (sn, en), x in self.episodes(sid).items():
                    if not x.get('hasFile'):
                        continue
                    if ours or (x.get('airDate') or '') >= recent:
                        keys.add((sid, sn, en))
            self.swept = today
        else:
            self.swept = None
        return keys

    def mark(self, key, status, **kw):
        cur = self.state['eps'].get(key, {})
        first = cur.get('first_seen') or iso()
        keep = ('retries', 'errors', 'offset', 'why', 'untitled', 'replaces', 'refused_title')
        self.state['eps'][key] = {**{k: v for k, v in cur.items() if k in keep}, 'status': status,
                                  'since': cur.get('since') if cur.get('status') == status else iso(), 'first_seen': first, **kw}

    def plex_title(self, recipe, s, e, tvdb_ep=None):
        slug = recipe['slug']
        if not self.plex:
            return None
        if slug not in self.plex_cache:
            got = {}
            for ep in recipe['show']['episodes']:
                if ep.get('rk'):
                    try:
                        key = self.plex.show_key_from_episode(ep['rk'])
                        if key:
                            got = self.plex.episode_titles(key)
                            break
                    except Exception:
                        continue
            self.plex_cache[slug] = got
        return titles.plex_pick(self.plex_cache[slug], s, e, tvdb_ep)

    def run(self):
        keys = self.candidates_keys()
        log(f'cycle: {len(keys)} episodes to look at, mode {MODE}')
        def first(k):
            tv = (self.series.get(k[0]) or {}).get('tvdbId')
            return (self.state['eps'].get(f'{tv}:{k[1]}:{k[2]}', {}).get('status') != 'retry', k)
        for sid, s, e in sorted(keys, key=first):
            series = self.series.get(sid)
            if not series or not self.in_scope(series):
                continue
            try:
                self.one(series, s, e)
            except Exception as ex:
                METRICS['cycle_errors'] += 1
                key = f"{series.get('tvdbId')}:{s}:{e}"
                log('error', key, ex)
                traceback.print_exc(limit=3)
                errors = self.state['eps'].get(key, {}).get('errors', 0) + 1
                status = 'held' if errors >= MAX_ERRORS else 'error'
                self.mark(key, status, show=series.get('title'), code=code(s, e), reason=f'error x{errors}: {str(ex)[:300]}',
                          errors=errors, held_at_epoch=time.time())
        if not self.dry:
            self.state['cursor'] = self.new_cursor
            if self.swept:
                self.state['last_sweep'] = self.swept
            write_json(STATE, self.state)

    def one(self, series, s, e):
        tv = series.get('tvdbId')
        key = f'{tv}:{s}:{e}'
        cur = self.state['eps'].get(key, {})
        ids = {'tvdb': str(tv), 'tmdb': str(series.get('tmdbId') or ''), 'imdb': series.get('imdbId') or ''}
        recipe = next((self.recipes[f'{k}-{v}'] for k, v in ids.items() if v and f'{k}-{v}' in self.recipes), None)
        if recipe:
            ids = {k: str(v) for k, v in recipe['show']['ids'].items() if v}
        found = has_card(self.idx, ids, s, e)
        if found:
            if recipe and (cur.get('untitled') is not None or self.swept):
                return self.retitle(key, series, recipe, cur, found, s, e)
            if cur.get('status') not in ('delivered', 'existing', 'shadow'):
                self.mark(key, 'existing', show=series['title'], code=code(s, e), file=found.name)
            return
        if cur.get('status') in ('pending', 'delivered', 'shadow'):
            return
        x = self.episodes(series['id']).get((s, e))
        if cur.get('status') == 'held' and not (recipe and recipe['published'] > cur.get('held_at_epoch', 0)):
            if not (recipe and x and titles.gained(cur.get('title'), *self.title_now(recipe, x, s, e))):
                return
            log('title arrived', key, repr(cur.get('title')), '->', repr(self.title_now(recipe, x, s, e)[0]))
        if not x or not x.get('hasFile'):
            return
        if recipe:
            return self.ours(key, series, recipe, x, s, e, cur.get('offset', 0) if cur.get('status') == 'retry' else 0,
                             cur.get('why', '') if cur.get('status') == 'retry' else '')
        self.theirs(key, series, x, s, e)

    def title_now(self, recipe, x, s, e):
        source = recipe['agent'].get('title_source')
        plex = titles.clean(self.plex_title(recipe, s, e, x.get('tvdbId'))) if source == 'plex' else None
        if source == 'plex' and not plex:
            return None, 'pending'
        return titles.resolve(source, titles.clean(x.get('title')), plex)

    def card_title(self, found, recipe, s, e):
        if self.our_cards is None:
            rows = json.loads(MANIFEST.read_text()) if MANIFEST.exists() else []
            self.our_cards = {}
            for r in rows:
                if r.get('removed_at') or r.get('replaced_by') or 'title' not in r:
                    continue
                for k in card_keys([r.get('file', '')]):
                    self.our_cards[k] = r['title']
        t = next((self.our_cards[k] for k in card_keys([found.name]) if k in self.our_cards), None)
        if t is None or titles.state(t) == 'ok':
            return None
        if '_titles' not in recipe:
            recipe['_titles'] = {(x.get('s'), x.get('e')): x.get('title') for x in recipe['show'].get('episodes') or []}
        r = recipe['_titles'].get((s, e))
        return None if r is not None and titles.state(r) == 'ok' else t

    def retitle(self, key, series, recipe, cur, found, s, e):
        status = cur.get('status')
        old = cur.get('untitled')
        if status in ('pending', 'shadow') or (status == 'held' and old is not None):
            return
        auto = recipe['agent'].get('auto')
        if old is None:
            old = self.card_title(found, recipe, s, e) if auto else None
            if old is None:
                if status not in ('delivered', 'existing'):
                    self.mark(key, 'existing', show=series['title'], code=code(s, e), file=found.name)
                return
            if not self.dry:
                fresh = status not in ('delivered', 'existing')
                self.state['eps'][key] = {'show': series['title'], 'code': code(s, e), 'file': found.name, 'first_seen': iso(),
                                          **cur, 'status': 'existing' if fresh else status,
                                          'since': iso() if fresh else cur.get('since') or iso(), 'untitled': old}
                status = self.state['eps'][key]['status']
        if not auto:
            return
        x = self.episodes(series['id']).get((s, e))
        title, tstate = self.title_now(recipe, x, s, e) if x else (None, 'pending')
        if not (x and x.get('hasFile') and titles.gained(old, title, tstate, cur.get('refused_title'))):
            return
        log('title arrived', key, repr(old), '->', repr(title))
        retry = status == 'retry'
        return self.ours(key, series, recipe, x, s, e, cur.get('offset', 0) if retry else 0, cur.get('why', '') if retry else '',
                         replaces=found.name)

    def ours(self, key, series, recipe, x, s, e, offset=0, note='', replaces=None):
        show, agent = recipe['show'], recipe['agent']
        base = dict(show=show['title'], slug=recipe['slug'], code=code(s, e))
        if not agent.get('auto'):
            return self.hold(key, base, recipe, f"manual show: {agent.get('auto_reason') or 'auto is off in agent.json'}")
        sonarr_title = titles.clean(x.get('title'))
        since = self.state['eps'].get(key, {}).get('first_seen') or iso()
        source = agent.get('title_source')
        plex_title = None
        if source == 'plex':
            plex_title = titles.clean(self.plex_title(recipe, s, e, x.get('tvdbId')))
            if not plex_title:
                if age_days(since) > PLEX_WAIT_DAYS:
                    return self.hold(key, {**base, 'title': ''}, recipe, f'Plex has no title for the episode after {PLEX_WAIT_DAYS} days')
                self.plan.append(('wait_plex', key, code(s, e), show['title'], sonarr_title))
                return self.mark(key, 'waiting_plex', **base, title=sonarr_title)
        title, tstate = titles.resolve(source, sonarr_title, plex_title)
        if tstate == 'pending':
            untitled = agent.get('untitled_days')
            if untitled is not None and age_days(since) > untitled:
                tstate = 'generic'
            elif age_days(since) > TITLE_WAIT_DAYS:
                return self.hold(key, {**base, 'title': title}, recipe, f'title still "{title}" after {TITLE_WAIT_DAYS} days')
            else:
                self.plan.append(('wait_title', key, code(s, e), show['title'], title))
                return self.mark(key, 'waiting_title', **base, title=title)
        f = media_path((x.get('episodeFile') or {}).get('path'))
        if not f or not Path(f).exists():
            return self.mark(key, 'waiting_file', **base, title=title, reason=f'file not readable: {f}')
        ep = {'s': s, 'e': e, 'code': code(s, e), 'title': title, 'generic': tstate == 'generic',
              'file': f, 'duration_ms': ((x.get('episodeFile') or {}).get('mediaInfo') or {}).get('runTimeMs') or 0}
        self.plan.append(('render', key, ep['code'], show['title'], title))
        if self.dry or self.jobs_run >= MAX_JOBS:
            return self.mark(key, 'queued', **base, title=title) if not self.dry else None
        self.jobs_run += 1
        self.render(key, base, recipe, ep, offset, note, replaces or self.state['eps'].get(key, {}).get('replaces'))

    def render(self, key, base, recipe, ep, offset=0, note='', replaces=None):
        show, agent = recipe['show'], recipe['agent']
        name = f"{recipe['slug']}__{ep['code']}"
        log('render', name, repr(ep['title']))
        jd = job.build(recipe['dir'], show, ep, WORK)
        job.extract(jd, ep, agent)
        tmp = EXCHANGE / 'pending' / f'.{name}'
        if tmp.exists():
            shutil.rmtree(tmp)
        made, total = job.candidates(jd, ep, agent, tmp, offset)
        if not made:
            return self.hold(key, base, recipe, 'no usable stills in the episode file')
        refs = reference_cards(self.idx, show, ep, tmp)
        new_season = not any(k[1] == ep['s'] and k[0] in {f'{a}-{b}' for a, b in show['ids'].items()} for k in self.idx)
        meta = {'job': name, 'key': key, 'slug': recipe['slug'], 'show': show['title'], 'year': show.get('year'),
                'code': ep['code'], 'title': ep['title'], 'generic': ep['generic'],
                'title_source': agent.get('title_source'), 'new_season': new_season, 'offset': offset,
                'stills_total': total, 'candidates': made, 'references': refs, 'notes': agent.get('notes', ''),
                'retry_note': note, 'created': iso(), 'episode': ep, 'name_prefix': show['name_prefix']}
        untitled = self.state['eps'].get(key, {}).get('untitled')
        if replaces and untitled is not None:
            meta.update(replaces=replaces, untitled=untitled)
        write_json(tmp / 'meta.json', meta)
        final = EXCHANGE / 'pending' / name
        if final.exists():
            shutil.rmtree(final)
        os.replace(tmp, final)
        self.mark(key, 'pending', **base, title=ep['title'], job=name, **({'replaces': replaces} if meta.get('replaces') else {}))

    def hold(self, key, base, recipe, reason):
        log('hold', key, reason)
        if not self.dry:
            self.mark(key, 'held', **base, reason=reason, held_at_epoch=time.time())

    def theirs(self, key, series, x, s, e):
        tv = series['tvdbId']
        base = dict(show=series['title'], code=code(s, e), title=x.get('title'))
        if self.cards_yaml is None:
            self.cards_yaml = title_cards() or {}
        url = self.cards_yaml.get((tv, s, e))
        mx = self.mediux.get(tv)
        if url and mx:
            self.plan.append(('mediux', key, code(s, e), series['title'], url))
            if self.dry:
                return
            try:
                f = fetch_mediux(url, mx['prefix'], s, e)
            except Exception as ex:
                return self.mark(key, 'waiting_mediux', **base, reason=f'download failed: {str(ex)[:200]}', url=url)
            return self.mark(key, 'shadow' if MODE == 'shadow' else 'delivered', **base, file=f.name, source='mediux', url=url)
        if mx or url:
            self.plan.append(('wait_mediux', key, code(s, e), series['title'], 'no card in title_cards.yaml' if not url else 'not in artwork folder'))
            return self.mark(key, 'waiting_mediux', **base, reason='no MediUX card in title_cards.yaml yet' if not url
                             else 'show has MediUX cards in the yaml but none in the artwork folder; refresh it on the workstation')
        if not self.dry:
            self.mark(key, 'new_show', **base, reason='show has no cards at all: make a recipe on the workstation')
        self.plan.append(('new_show', key, code(s, e), series['title'], ''))


def reference_cards(idx, show, ep, out_dir):
    from PIL import Image
    ids = {f'{k}-{v}' for k, v in show['ids'].items() if v}
    have = sorted({(k[1], k[2], p) for k, p in idx.items() if k[0] in ids}, key=lambda t: (t[0] != ep['s'], abs((t[0] - ep['s']) * 1000 + t[1] - ep['e'])))
    refs = []
    for s, e, p in have[:3]:
        try:
            im = Image.open(p).convert('RGB')
            im.thumbnail((1280, 720))
            name = f'ref_{len(refs) + 1}.jpg'
            im.save(out_dir / name, 'JPEG', quality=88)
            refs.append({'file': name, 'code': code(s, e)})
        except Exception:
            continue
    return refs


def fetch_mediux(url, prefix, s, e):
    from PIL import Image
    data = urllib.request.urlopen(urllib.request.Request(url, headers={'User-Agent': 'card-agent'}), timeout=120).read()
    fmt = Image.open(io.BytesIO(data)).format
    ext = {'JPEG': '.jpg', 'PNG': '.png', 'WEBP': '.webp'}.get(fmt)
    if not ext:
        raise ValueError(f'unexpected image format {fmt}')
    name = f'{prefix} - {code(s, e)}{ext}'
    dst = (SHADOW if MODE == 'shadow' else DEST) / name
    dst.parent.mkdir(parents=True, exist_ok=True)
    with open(dst, 'xb') as fh:
        fh.write(data)
    if MODE != 'shadow':
        mediux_row(name, url)
        request_sync()
    return dst


def mediux_row(name, url):
    with LOCK:
        rows = json.loads(MEDIUX_MANIFEST.read_text()) if MEDIUX_MANIFEST.exists() else []
        m = re.search(r'\{tvdb-(\d+)\}', name)
        rows.append({'file': name, 'url': url, 'tvdb': int(m[1]) if m else None, 'show': name.split(' (')[0],
                     'creator': None, 'set': None, 'placed': True, 'fetched_by': 'card-agent', 'fetched': iso()})
        write_json(MEDIUX_MANIFEST, rows)


SYNC = {'wanted': False, 'last': 0.0}
NIGHTLY = {'thread': None}


def request_sync():
    SYNC['wanted'] = True


def nightly_running():
    t = NIGHTLY['thread']
    return bool(t and t.is_alive())


def maybe_nightly():
    if MODE == 'shadow' or E('CARDS_IDARR_NIGHTLY', '1') != '1' or nightly_running():
        return
    if not nightly.due(nightly.load(), dt.datetime.now().astimezone()):
        return
    log('idarr nightly: starting')
    NIGHTLY['thread'] = threading.Thread(target=nightly.run, args=(log,), daemon=True)
    NIGHTLY['thread'].start()


def flush_sync():
    if not SYNC['wanted'] or MODE == 'shadow' or time.time() - SYNC['last'] < 600 or nightly_running():
        return
    from sources import PosterFlow
    try:
        r = PosterFlow().sync_artwork_drive(SYNC_TARGET)
        log('Drive sync started, Poster Flow job', r.get('id'))
        SYNC.update(wanted=False, last=time.time())
    except Exception as ex:
        log('Drive sync request failed:', ex)


def decisions():
    ddir = EXCHANGE / 'decisions'
    if not ddir.is_dir():
        return
    state = load_state()
    changed = False
    for f in sorted(ddir.glob('*.json')):
        try:
            d = json.loads(f.read_text())
            changed |= apply_decision(state, d)
        except Exception as ex:
            log('bad decision file', f.name, ex)
            traceback.print_exc(limit=3)
        done = EXCHANGE / 'done'
        done.mkdir(exist_ok=True)
        os.replace(f, done / f.name)
    if changed:
        write_json(STATE, state)
    flush_sync()


def apply_decision(state, d):
    name = d.get('job', '')
    pdir = EXCHANGE / 'pending' / name
    if not re.fullmatch(r'[a-z0-9-]+__S\d+E\d+', name) or not (pdir / 'meta.json').exists():
        log('decision for unknown job', name)
        return False
    meta = json.loads((pdir / 'meta.json').read_text())
    key = meta['key']
    cur = state['eps'].get(key, {})
    base = {'show': meta['show'], 'slug': meta['slug'], 'code': meta['code'], 'title': meta['title'],
            'first_seen': cur.get('first_seen') or iso()}
    action = d.get('action')
    why = str(d.get('why') or '')[:500]
    swap = meta.get('replaces') and meta.get('untitled') is not None
    if swap and action == 'pick':
        base['retitled_from'] = meta['untitled']
    elif action == 'pick' and titles.state(meta['title']) != 'ok':
        base['untitled'] = meta['title']
    keep_old = {**base, 'title': meta.get('untitled'), 'status': 'existing', 'since': iso(), 'file': meta.get('replaces'),
                'untitled': meta.get('untitled'), 'refused_title': meta['title']}
    if action == 'pick':
        n = int(d.get('pick', 0))
        cands = meta['candidates']
        if not 1 <= n <= len(cands):
            log('pick out of range', name, n)
            return False
        try:
            f = deliver(meta, pdir / cands[n - 1]['file'], cands[n - 1], why)
        except FileExistsError as ex:
            state['eps'][key] = {**base, 'status': 'existing', 'since': iso(), 'reason': str(ex)}
            archive(pdir, name)
            return True
        state['eps'][key] = {**base, 'status': 'shadow' if MODE == 'shadow' else 'delivered', 'since': iso(),
                             'file': f.name, 'pick': n, 'why': why}
        METRICS['delivered_total'] += 1
        archive(pdir, name)
        return True
    if action == 'retry':
        retries = cur.get('retries', 0) + 1
        if retries > MAX_RETRIES:
            state['eps'][key] = ({**keep_old, 'reason': f'kept the card without a title: no good still after {retries} rounds: {why}'}
                                 if swap else
                                 {**base, 'status': 'held', 'since': iso(), 'reason': f'no good still after {retries} rounds: {why}',
                                  'held_at_epoch': time.time()})
            archive(pdir, name)
            return True
        state['eps'][key] = {**base, 'status': 'retry', 'since': iso(), 'retries': retries, 'why': why,
                             'offset': meta['offset'] + len(meta['candidates']),
                             **({'untitled': meta['untitled'], 'replaces': meta['replaces']} if swap else {})}
        archive(pdir, name)
        return True
    if action == 'hold':
        state['eps'][key] = ({**keep_old, 'reason': f'kept the card without a title: reviewer: {why}'} if swap else
                             {**base, 'status': 'held', 'since': iso(), 'reason': f'reviewer: {why}', 'held_at_epoch': time.time()})
        archive(pdir, name)
        return True
    log('unknown action', action)
    return False


def archive(pdir, name):
    dst = EXCHANGE / 'done' / name
    if dst.exists():
        shutil.rmtree(dst)
    os.replace(pdir, dst)


def deliver(meta, src, cand, why):
    name = f"{meta['name_prefix']} - {meta['code']}.jpg"
    if MODE == 'shadow':
        SHADOW.mkdir(parents=True, exist_ok=True)
        dst = SHADOW / name
        shutil.copyfile(src, dst.with_name(dst.name + '.part'))
        os.replace(dst.with_name(dst.name + '.part'), dst)
        log('shadow', name)
        return dst
    ids = dict(re.findall(r'\{(tmdb|tvdb|imdb)-([^}]+)\}', meta['name_prefix']))
    s, e = int(meta['code'][1:3]), int(meta['code'][4:])
    clash = has_card(card_index(DEST), ids, s, e)
    swap = clash and meta.get('replaces') and meta.get('untitled') is not None
    if clash and not swap:
        raise FileExistsError(f'{clash.name} already holds this episode')
    if swap:
        dst = clash
        part = dst.with_name(dst.name + '.part')
        part.write_bytes(src.read_bytes())
        os.replace(part, dst)
    else:
        dst = DEST / name
        with open(dst, 'xb') as fh:
            fh.write(src.read_bytes())
    with LOCK:
        rows = json.loads(MANIFEST.read_text()) if MANIFEST.exists() else []
        row = {'file': dst.name, 'show': meta['show'], 'code': meta['code'], 'title': meta['title'], 'mode': cand['mode'],
               'frame': cand.get('frame'), 'delivered': iso(), 'run': 'card-agent', 'why': why}
        if swap:
            row['replaced_untitled'] = meta['untitled']
        rows.append(row)
        write_json(MANIFEST, rows)
    request_sync()
    log('delivered', name)
    return dst


def promote_shadow():
    if MODE == 'shadow':
        return
    state = load_state()
    changed = False
    for key, st in state['eps'].items():
        if st.get('status') != 'shadow' or not st.get('file'):
            continue
        src = SHADOW / st['file']
        changed = True
        if not src.exists():
            st.update(status='held', since=iso(), reason='the owner removed the shadow card', held_at_epoch=time.time())
            continue
        if st.get('source') == 'mediux':
            dst = DEST / st['file']
            if not dst.exists():
                shutil.copyfile(src, dst)
                mediux_row(st['file'], st.get('url'))
                request_sync()
            st.update(status='delivered', since=iso())
            continue
        meta = {'name_prefix': st['file'].rsplit(' - ', 1)[0], 'code': st['code'], 'show': st['show'], 'title': st.get('title')}
        try:
            deliver(meta, src, {'mode': 'shadow-promoted'}, st.get('why', ''))
            st.update(status='delivered', since=iso())
        except FileExistsError as ex:
            st.update(status='existing', since=iso(), reason=str(ex))
    if changed:
        write_json(STATE, state)
        flush_sync()


def has_retries():
    return any(v.get('status') == 'retry' for v in load_state()['eps'].values())


def publish_status():
    state = load_state()
    eps = state['eps']
    counts = {}
    for v in eps.values():
        counts[v['status']] = counts.get(v['status'], 0) + 1
    pick = lambda *sts: sorted(({'key': k, **v} for k, v in eps.items() if v['status'] in sts), key=lambda r: (r.get('show') or '', r.get('code') or ''))
    pend = [p for p in (EXCHANGE / 'pending').glob('*/meta.json')] if (EXCHANGE / 'pending').is_dir() else []
    oldest = min((json.loads(p.read_text())['created'] for p in pend), default=None)
    METRICS['pending_oldest'] = (now() - dt.datetime.fromisoformat(oldest)).total_seconds() if oldest else 0
    METRICS['counts'] = counts
    METRICS['held'] = pick('held')
    hb = EXCHANGE / 'heartbeat'
    METRICS['heartbeat'] = hb.stat().st_mtime if hb.exists() else 0
    status = {'mode': MODE, 'updated': iso(), 'last_cycle': iso(dt.datetime.fromtimestamp(METRICS['last_cycle'], dt.timezone.utc)) if METRICS['last_cycle'] else None,
              'cursor': state.get('cursor'), 'counts': counts, 'pending_review': len(pend),
              'hermes_heartbeat': iso(dt.datetime.fromtimestamp(METRICS['heartbeat'], dt.timezone.utc)) if METRICS['heartbeat'] else None}
    try:
        write_json(STATUS / 'status.json', status)
        write_json(STATUS / 'held.json', pick('held', 'error'))
        write_json(STATUS / 'waiting.json', pick('waiting_title', 'waiting_plex', 'waiting_file', 'waiting_mediux', 'queued', 'retry'))
        write_json(STATUS / 'new-shows.json', sorted({(v.get('show') or '') for v in eps.values() if v['status'] == 'new_show'}))
        write_json(STATUS / 'recent.json', pick('delivered', 'shadow')[-200:])
        write_json(STATUS / 'untitled.json', sorted(({'key': k, **v} for k, v in eps.items() if v.get('untitled') is not None),
                                                   key=lambda r: (r.get('show') or '', r.get('code') or '')))
    except OSError as ex:
        log('status write failed:', ex)


def label_value(v):
    return str(v or '').replace('\\', '\\\\').replace('"', '\\"').replace('\n', '\\n')


def metrics_text():
    lines = ['# TYPE card_agent_last_cycle_timestamp_seconds gauge', f"card_agent_last_cycle_timestamp_seconds {METRICS['last_cycle']}",
             '# TYPE card_agent_hermes_heartbeat_timestamp_seconds gauge', f"card_agent_hermes_heartbeat_timestamp_seconds {METRICS.get('heartbeat', 0)}",
             '# TYPE card_agent_pending_oldest_seconds gauge', f"card_agent_pending_oldest_seconds {METRICS.get('pending_oldest', 0)}",
             '# TYPE card_agent_cycle_errors_total counter', f"card_agent_cycle_errors_total {METRICS['cycle_errors']}",
             '# TYPE card_agent_delivered_total counter', f"card_agent_delivered_total {METRICS['delivered_total']}",
             '# TYPE card_agent_episodes gauge']
    for k, v in sorted((METRICS.get('counts') or {}).items()):
        lines.append(f'card_agent_episodes{{status="{k}"}} {v}')
    lines.append(f'card_agent_shadow_mode {1 if MODE == "shadow" else 0}')
    lines.append('# TYPE card_agent_held_episode gauge')
    for r in METRICS.get('held') or []:
        labels = ','.join(f'{k}="{label_value(r.get(k))}"' for k in ('key', 'show', 'code', 'title', 'reason'))
        lines.append(f"card_agent_held_episode{{{labels}}} {r.get('held_at_epoch') or 1}")
    ni = nightly.load()
    last = ni.get('last_success')
    lines += ['# TYPE card_agent_idarr_last_success_timestamp_seconds gauge',
              f"card_agent_idarr_last_success_timestamp_seconds {dt.datetime.fromisoformat(last).timestamp() if last else 0}",
              '# TYPE card_agent_idarr_reverted gauge', f"card_agent_idarr_reverted {ni.get('reverted_count', 0)}"]
    return '\n'.join(lines) + '\n'


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/healthz':
            ok = time.time() - METRICS['last_tick'] < 900
            self.send_response(200 if ok else 503)
            self.end_headers()
            self.wfile.write(b'ok\n' if ok else b'stale\n')
        elif self.path == '/metrics':
            body = metrics_text().encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; version=0.0.4')
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, *a):
        pass


def prepare_dirs():
    os.umask(0o002)
    for d in (EXCHANGE / 'pending', EXCHANGE / 'decisions', EXCHANGE / 'done', WORK, STATE.parent):
        d.mkdir(parents=True, exist_ok=True)


def prune_done(days=14):
    cut = time.time() - days * 86400
    for p in (EXCHANGE / 'done').iterdir() if (EXCHANGE / 'done').is_dir() else []:
        if p.stat().st_mtime < cut:
            shutil.rmtree(p) if p.is_dir() else p.unlink()


def serve():
    prepare_dirs()
    port = int(E('PORT', '8080'))
    threading.Thread(target=http.server.ThreadingHTTPServer(('0.0.0.0', port), Handler).serve_forever, daemon=True).start()
    log(f'card agent worker up, mode {MODE}, port {port}')
    trigger = STATUS / 'run-now'
    next_cycle = 0.0
    while True:
        METRICS['last_tick'] = time.time()
        try:
            decisions()
            promote_shadow()
            maybe_nightly()
            if time.time() >= next_cycle or trigger.exists() or has_retries():
                if trigger.exists():
                    trigger.unlink(missing_ok=True)
                    log('run-now trigger')
                Cycle().run()
                METRICS['last_cycle'] = time.time()
                next_cycle = time.time() + CYCLE
                prune_done()
            publish_status()
        except Exception as ex:
            METRICS['cycle_errors'] += 1
            log('loop error:', ex)
            traceback.print_exc(limit=5)
            next_cycle = time.time() + 300
        time.sleep(60)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', choices=['serve', 'once', 'scan'])
    a = ap.parse_args()
    if a.cmd == 'serve':
        serve()
    elif a.cmd == 'scan':
        c = Cycle(dry=True)
        c.run()
        for row in c.plan:
            print(*row, sep='\t')
        print(f'{len(c.plan)} actions')
    else:
        prepare_dirs()
        Cycle().run()
        decisions()
        publish_status()


if __name__ == '__main__':
    sys.exit(main())
