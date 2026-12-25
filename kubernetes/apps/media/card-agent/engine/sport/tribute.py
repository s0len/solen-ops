"""Who won the previous edition of an event, from TheSportsDB."""
import collections
import datetime as dt
import json
import os
import re
import time
import unicodedata
from pathlib import Path

from rules import fetch

API = 'https://www.thesportsdb.com/api/v1/json'
STOP = set('''grand prix gp eprix e round race the of de la at in and by powered presented running circuit circuito
circuits international autodromo autodrom automotodrom autodrome speedway raceway street streets racing course motor park track
world superpole motogp motorsports angel nieto'''.split())
SESSION = re.compile(r'practice|qualif|sprint|shootout|testing|\btest\b|warm.?up|shakedown|pre-?season|superpole', re.I)


def tokens(text):
    s = unicodedata.normalize('NFKD', text or '')
    s = ''.join(c for c in s if not unicodedata.combining(c)).casefold()
    return frozenset(w for w in re.findall(r'[a-z]+', s) if w not in STOP and len(w) > 1)


def ordinal(season, seasons):
    """0 for the first race of a double-header, 1 for the second."""
    mine = tokens(season['title'])
    same = [s for s in sorted(seasons, key=lambda s: s['number']) if tokens(s['title']) == mine and not SESSION.search(s['title'])]
    return next((i for i, s in enumerate(same) if s['id'] == season['id']), 0)


def match(title, venue, groups):
    """The group (one event weekend) that is the same event: same name first, then same venue."""
    t, v = tokens(title), tokens(venue)
    rules = [lambda g: t and g['title'] == t,
             lambda g: t and g['title'] and (t <= g['title'] or g['title'] <= t),
             lambda g: v and g['venue'] and (v <= g['venue'] or g['venue'] <= v)]
    for rule in rules:
        hits = [g for g in groups if rule(g)]
        if hits:
            return max(hits, key=lambda g: (len(g['venue'] & v), len(g['title'] & t)))
    return None


def group_events(events):
    out = collections.OrderedDict()
    for e in sorted(events, key=lambda e: (e.get('dateEvent') or '', e.get('strTime') or '')):
        if SESSION.search(e['strEvent']):
            continue
        g = out.setdefault(tokens(e['strEvent']), {'title': tokens(e['strEvent']), 'venue': frozenset(), 'events': []})
        g['venue'] = g['venue'] or tokens(e.get('strVenue'))
        g['events'].append(e)
    return list(out.values())


def previous_seasons(slug, back=3):
    m = re.search(r'(20\d\d)(?:-(20\d\d))?$', slug)
    if not m:
        return []
    a, b = int(m[1]), int(m[2]) if m[2] else None
    return [f'{a - n}-{b - n}' if b else str(a - n) for n in range(1, back + 1)]


def pick_winner(results, mode):
    """results: one result list per race, in race order. most_wins: ties go to the last race's winner."""
    firsts = [r for r in ([x for x in rows if str(x.get('intPosition')) == '1'] for rows in results) if len(r) == 1]
    firsts = [r[0] for r in firsts]
    if not firsts:
        return None
    if mode != 'most_wins':
        return firsts[-1]
    wins = collections.Counter(r['idPlayer'] for r in firsts)
    top = max(wins.values())
    return next(r for r in reversed(firsts) if wins[r['idPlayer']] == top)


def champion(events):
    """(final, 'Home' or 'Away'): the final is TheSportsDB round 200, and a shootout is in the Extra scores."""
    finals = [e for e in events if str(e.get('intRound')) == '200']
    if len(finals) != 1:
        return None
    for h, a in (('intHomeScoreExtra', 'intAwayScoreExtra'), ('intHomeScore', 'intAwayScore')):
        x, y = finals[0].get(h), finals[0].get(a)
        if x not in (None, '') and y not in (None, '') and int(x) != int(y):
            return finals[0], 'Home' if int(x) > int(y) else 'Away'
    return None


def series_champion(events):
    """(last game, side) when one team won four of the closing games between the same two teams. Round numbers are unreliable here."""
    games = sorted((e for e in events if e.get('dateEvent')), key=lambda e: (e['dateEvent'], e.get('strTime') or ''))
    if not games:
        return None
    pair, wins = {games[-1]['strHomeTeam'], games[-1]['strAwayTeam']}, collections.Counter()
    for e in reversed(games):
        if {e['strHomeTeam'], e['strAwayTeam']} != pair:
            break
        x, y = e.get('intHomeScore'), e.get('intAwayScore')
        if x in (None, '') or y in (None, ''):
            return None
        wins[e['strHomeTeam'] if int(x) > int(y) else e['strAwayTeam']] += 1
    team, n = wins.most_common(1)[0]
    if n != 4:
        return None
    return games[-1], 'Home' if games[-1]['strHomeTeam'] == team else 'Away'


class Winners:
    GAP = 2.1

    def __init__(self, cache, key=None):
        self.key = key or os.environ.get('SPORTSDB_API_KEY') or '3'
        self.cache = Path(cache)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.seen, self.last = {}, 0.0

    def get(self, path):
        """Results and people are kept on disk; calendars are read again after six hours. One call per GAP seconds."""
        if path in self.seen:
            return self.seen[path]
        f = self.cache / (re.sub(r'\W+', '_', path) + '.json')
        ttl = 6 * 3600 if path.startswith('eventsseason') else 30 * 86400
        if f.exists() and time.time() - f.stat().st_mtime < ttl:
            self.seen[path] = json.loads(f.read_text())
            return self.seen[path]
        time.sleep(max(0, self.last + self.GAP - time.time()))
        self.last = time.time()
        data = json.loads(fetch(f'{API}/{self.key}/{path}'))
        self.seen[path] = data
        if any((data or {}).values()):
            f.write_text(json.dumps(data))
        return data

    def find(self, slug, season, seasons, cfg):
        """('ok', tribute), ('pending', None) while the last edition is undecided, ('none', None) for a new event.
        Never looks at the show's own year."""
        if cfg.get('winner') in ('champion', 'series_champion'):
            return self.reigning(slug, season, cfg)
        today = dt.date.today().isoformat()
        for year in previous_seasons(slug):
            events = self.get(f"eventsseason.php?id={cfg['league']}&s={year}").get('events') or []
            g = match(season['title'], (season.get('venue') or {}).get('name'), group_events(events))
            if not g:
                continue
            done = [e for e in g['events'] if (e.get('dateEvent') or '9') < today]
            if len(done) < len(g['events']):
                return 'pending', None
            if cfg.get('winner') != 'most_wins':
                done = [done[min(ordinal(season, seasons), len(done) - 1)]]
            results = [self.get(f"eventresults.php?id={e['idEvent']}").get('results') or [] for e in done]
            if not all(results):
                return 'pending', None
            win = pick_winner(results, cfg.get('winner'))
            if win:
                return 'ok', self.describe(win, done[-1], year)
        return 'none', None

    def reigning(self, slug, season, cfg):
        if not re.search(cfg['rounds'], season['title'], re.I):
            return 'none', None
        year = (previous_seasons(slug, 1) or [None])[0]
        if not year:
            return 'none', None
        events = self.get(f"eventsseason.php?id={cfg['league']}&s={year}").get('events') or []
        if cfg['winner'] == 'series_champion':
            got = series_champion(events)
            return ('ok', self.club(*got, year)) if got else ('pending', None)
        final = next((e for e in events if str(e.get('intRound')) == '200'), None)
        full = (self.get(f"lookupevent.php?id={final['idEvent']}").get('events') or []) if final else []
        got = champion(full) if final and final.get('dateEvent', '9') < dt.date.today().isoformat() else None
        if not got:
            return 'pending', None
        return 'ok', self.club(*got, year)

    @staticmethod
    def club(e, side, year):
        return {'event': e['strEvent'], 'year': int(e['dateEvent'][:4]), 'season': year, 'date': e['dateEvent'], 'winner': e[f'str{side}Team'],
                'team': e[f'str{side}Team'], 'country': None, 'number': None, 'detail': None,
                'images': dict.fromkeys(('cutout', 'render', 'thumb', 'fanart'))}

    def describe(self, win, event, year):
        p = (self.get(f"lookupplayer.php?id={win['idPlayer']}").get('players') or [{}])[0]
        team = (self.get(f"lookupteam.php?id={win['idTeam']}").get('teams') or [{}])[0] if win.get('idTeam') else {}
        images = {k: self.image(p.get(f) or '') for k, f in
                  (('cutout', 'strCutout'), ('render', 'strRender'), ('thumb', 'strThumb'), ('fanart', 'strFanart1'))}
        return {'event': event['strEvent'], 'year': int((event.get('dateEvent') or year)[:4]), 'season': year, 'date': event.get('dateEvent'),
                'winner': p.get('strPlayer') or win['strPlayer'], 'team': (team.get('strTeam') or '').strip() or None, 'country': p.get('strNationality') or win.get('strCountry'),
                'number': None, 'detail': win.get('strDetail'), 'images': images}

    def image(self, url):
        if not url.startswith('https://r2.thesportsdb.com/'):
            return None
        dst = self.cache / re.sub(r'[^\w.]+', '_', url.split('/images/')[-1])
        if not dst.exists():
            data = fetch(url, 20 * 1024 * 1024)
            tmp = dst.with_name(dst.name + '.part')
            tmp.write_bytes(data)
            os.replace(tmp, dst)
        return str(dst)
