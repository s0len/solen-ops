import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ENGINE = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ENGINE), str(ENGINE / 'sport')]
os.environ.setdefault('TVSPORTSDB_URL', 'http://localhost')

import tribute  # noqa: E402
import tvsdb  # noqa: E402
from sport import worker  # noqa: E402

OWN = 'https://' + worker.OWN_ART + '/season/1/poster/a.jpg'


def ev(name, venue, date='2026-03-01', n='1'):
    return {'strEvent': name, 'strVenue': venue, 'dateEvent': date, 'idEvent': n}


class Tribute(unittest.TestCase):
    def test_match_prefers_name_then_venue(self):
        g = tribute.group_events([ev('Spanish Grand Prix', 'Circuit de Barcelona-Catalunya'), ev('Spanish Grand Prix Qualifying', 'x'),
                                  ev('Dutch Grand Prix', 'Circuit Zandvoort')])
        self.assertEqual(len(g), 2)
        self.assertEqual(tribute.match('Spanish Grand Prix', 'Madring', g), g[0])
        self.assertEqual(tribute.match('Barcelona-Catalunya Grand Prix', 'Circuit de Barcelona-Catalunya', g), g[0])
        self.assertIsNone(tribute.match('Turkish Grand Prix', 'Istanbul Park', g))

    def test_sponsor_words_and_accents(self):
        g = tribute.group_events([ev('Motul Czech Round Race 1', 'Autodrom Most'), ev('São Paulo E Prix', '')])
        self.assertEqual(tribute.match('Czech Round', None, g), g[0])
        self.assertEqual(tribute.match('Sao Paulo ePrix', None, g), g[1])

    def test_winner_modes(self):
        r = lambda p, pos='1': {'idPlayer': p, 'intPosition': pos}
        self.assertEqual(tribute.pick_winner([[r('a')], [r('b')]])['idPlayer'], 'b')
        self.assertIsNone(tribute.pick_winner([[r('a'), r('b')]]))

    def test_champion_by_score_then_shootout(self):
        f = lambda **k: {'intRound': '200', 'intHomeScore': '1', 'intAwayScore': '1', **k}
        self.assertEqual(tribute.champion([f(intHomeScoreExtra='4', intAwayScoreExtra='3')])[1], 'Home')
        self.assertEqual(tribute.champion([f(intAwayScore='2')])[1], 'Away')
        self.assertIsNone(tribute.champion([f()]))
        self.assertIsNone(tribute.champion([{'intRound': '150', 'intHomeScore': '1', 'intAwayScore': '0'}]))

    def test_series_champion_needs_four_wins(self):
        g = lambda d, h, a, x, y: {'dateEvent': f'2026-06-{d:02d}', 'strHomeTeam': h, 'strAwayTeam': a, 'intHomeScore': x, 'intAwayScore': y}
        games = [g(1, 'A', 'C', 9, 0), g(3, 'A', 'B', 1, 2), g(5, 'A', 'B', 3, 2), g(7, 'B', 'A', 1, 2), g(9, 'B', 'A', 0, 2), g(11, 'A', 'B', 4, 0)]
        self.assertEqual(tribute.series_champion(games), (games[-1], 'Home'))
        self.assertIsNone(tribute.series_champion(games[:-1]))
        self.assertIsNone(tribute.series_champion([]))

    def test_reigning_champion_only_in_knockout_rounds(self):
        with tempfile.TemporaryDirectory() as d:
            w = tribute.Winners(d, key='k')
            e = {'intRound': '200', 'idEvent': '1', 'strEvent': 'A vs B', 'strHomeTeam': 'A', 'strAwayTeam': 'B', 'dateEvent': '2026-05-30',
                 'intHomeScore': '0', 'intAwayScore': '1'}
            w.get = lambda p: {'events': [e]}
            cfg = {'league': 1, 'winner': 'champion', 'rounds': r'final|round of'}
            self.assertEqual(w.find('x-2026-2027', {'title': 'Matchday 1'}, [], cfg), ('none', None))
            got = w.find('x-2026-2027', {'title': 'Quarter-finals'}, [], cfg)
            self.assertEqual((got[0], got[1]['winner'], got[1]['year']), ('ok', 'B', 2026))
            e['dateEvent'] = '2999-01-01'
            self.assertEqual(w.find('x-2026-2027', {'title': 'Final'}, [], cfg), ('pending', None))

    def rounds(self, d, this, last=(), winners=None):
        """this/last: (round, name, date, status) per race; a race's id is its date, and its winner is looked up by that."""
        rows = lambda xs: [{'idEvent': day, 'intRound': str(n), 'strEvent': name, 'dateEvent': day, 'strStatus': st} for n, name, day, st in xs]
        winners = winners or {}
        w = tribute.Winners(d, key='k')

        def get(path):
            if path.startswith('eventsseason'):
                return {'events': rows(this if path.endswith('2026') else last)}
            day = path.split('=')[1]
            return {'results': [{'intPosition': '1', 'idPlayer': winners[day], 'strPlayer': winners[day]}] if day in winners else []}
        w.get = get
        w.describe = lambda win, e, y: {'winner': win['strPlayer'], 'season': y}
        seasons = [{'id': n, 'number': n, 'title': name} for n, name, _, _ in this if 'Race 1' not in name]
        return lambda n: w.find('x-2026', next(s for s in seasons if s['number'] == n), seasons, {'league': 1, 'winner': 'race'})

    def test_the_round_before_is_honoured(self):
        with tempfile.TemporaryDirectory() as d:
            find = self.rounds(d, [(1, 'Dutch Grand Prix', '2026-01-04', ''), (2, 'Berlin Grand Prix', '2026-01-10', ''), (3, 'Berlin Grand Prix', '2026-01-11', ''),
                                   (4, 'Welsh Grand Prix', '2026-01-18', 'CANC'), (5, 'Spanish Grand Prix', '2026-01-25', ''),
                                   (6, 'French Grand Prix', '2999-01-01', ''), (7, 'Italian Grand Prix', '2999-01-08', '')],
                               [(1, 'Dutch Grand Prix', '2025-01-04', ''), (2, 'Abu Dhabi Grand Prix', '2025-12-01', '')],
                               {'2025-12-01': 'Z', '2026-01-04': 'A', '2026-01-10': 'B', '2026-01-11': 'C', '2026-01-25': 'E'})
            got = lambda n: (find(n)[1] or {}).get('winner')
            self.assertEqual([got(n) for n in (1, 2, 3, 4, 5, 6)], ['Z', 'A', 'B', 'C', 'C', 'E'])
            self.assertEqual((find(1)[1]['year'], find(5)[1]['year']), ('2025 FINALE', 'ROUND 03'))
            self.assertEqual(find(7), ('pending', None))

    def test_the_last_race_of_a_weekend_counts(self):
        with tempfile.TemporaryDirectory() as d:
            find = self.rounds(d, [(1, 'Dutch Round Race 1', '2026-01-03', ''), (1, 'Dutch Round Race 2', '2026-01-04', ''), (2, 'Czech Round Race 2', '2026-01-11', '')],
                               winners={'2026-01-03': 'A', '2026-01-04': 'B'})
            self.assertEqual(find(2)[1]['winner'], 'B')

    def test_seasons_before(self):
        self.assertEqual(tribute.previous_seasons('formula-1-2027', 2), ['2026', '2025'])
        self.assertEqual(tribute.previous_seasons('formula-e-2026-2027', 1), ['2025-2026'])


class Art(unittest.TestCase):
    def test_only_gaps_placeholders_and_thesportsdb(self):
        digest = lambda u: 'ph' if u == OWN else 'art'
        ok = lambda u, ours=None: worker.replaceable(u, ours, {'ph'}, digest)
        self.assertTrue(ok(None))
        self.assertTrue(ok('https://r2.thesportsdb.com/x.jpg'))
        self.assertTrue(ok(OWN))
        self.assertFalse(ok(OWN + '2'))
        self.assertTrue(ok(OWN + '2', OWN + '2'))
        self.assertFalse(ok('https://notthesportsdb.com/x.jpg'))
        self.assertFalse(ok('https://example.org/x.jpg'))

    def test_season_upload_keeps_the_owners_lock_only(self):
        for locked, unlocks in (([], 1), (['url_poster'], 0)):
            db, calls = tvsdb.TVSportsDB('http://x', 'a', 'b'), []

            def call(method, path, body=None, headers=None, auth=False, tries=3):
                calls.append((method, path, body))
                return {'url': 'u', 'locked_fields': locked}
            db.call = call
            self.assertEqual(db.set_image('season', 7, 'formula-1-2027', 3, None, b'x', 'f.jpg', 12), 'u')
            self.assertIn(('PUT', '/shows/formula-1-2027/seasons/3', {'url_poster': 'u', 'version': 12}), calls)
            self.assertEqual(sum(p.endswith('/unlock-fields') for _, p, _ in calls), unlocks)

    def test_clients_share_one_login(self):
        logins = []
        for _ in range(3):
            db = tvsdb.TVSportsDB('http://shared', 'a', 'b')
            db.call = lambda m, p, *a, **k: logins.append(p) or {'access_token': 't'}
            self.assertEqual(db.login(), 't')
        self.assertEqual(logins, ['/auth/login'])

    def test_episode_upload_stays_locked(self):
        db, calls = tvsdb.TVSportsDB('http://x', 'a', 'b'), []
        db.call = lambda m, p, *a, **k: calls.append(p) or {'url': 'u'}
        db.set_image('episode', 7, 's-2026', 3, 4, b'x', 'f.jpg', 1)
        self.assertFalse(any('unlock' in p for p in calls))

    def test_show_upload_stays_locked_so_the_sync_cannot_replace_it(self):
        db, calls = tvsdb.TVSportsDB('http://x', 'a', 'b'), []
        db.call = lambda m, p, *a, **k: calls.append(p) or {'url': 'u', 'locked_fields': []}
        db.set_image('show', 7, 's-2026', None, None, b'x', 'f.jpg', 1)
        self.assertIn('/shows/s-2026', calls)
        self.assertFalse(any('unlock' in p for p in calls))


class UploadQuota(unittest.TestCase):
    def tearDown(self):
        tvsdb.TVSportsDB.quota = (0.0, None)

    def test_the_answer_about_a_spent_day_is_not_retried_and_ends_with_the_day(self):
        now = tvsdb.time.time()
        db = tvsdb.TVSportsDB('http://x', 'a', 'b')
        no = tvsdb.urllib.error.HTTPError('u', 429, '', {'X-Upload-Quota-Reset': str(int(now) + 3600), 'X-Upload-Daily-Remaining': '0'},
                                          io.BytesIO(b'{"detail":"Daily upload count limit reached."}'))
        with mock.patch.object(db, 'login', return_value='t'), mock.patch.object(tvsdb.urllib.request, 'urlopen', side_effect=no) as net:
            for _ in range(2):
                with self.assertRaises(worker.Transient):
                    db.set_image('episode', 1, 's', 1, 1, b'x', 'a.jpg', 1)
        self.assertEqual((net.call_count, db.uploads_left()), (1, 0))
        with mock.patch.object(tvsdb.time, 'time', return_value=now + 3700):
            self.assertIsNone(db.uploads_left())

    def test_the_count_comes_from_the_headers(self):
        tvsdb.TVSportsDB.note_quota({'X-Upload-Daily-Remaining': '42', 'X-Upload-Quota-Reset': str(tvsdb.time.time() + 60)})
        self.assertEqual(tvsdb.TVSportsDB.uploads_left(), 42)
        tvsdb.TVSportsDB.note_quota({})
        self.assertEqual(tvsdb.TVSportsDB.uploads_left(), 42)


class SiteDown(unittest.TestCase):
    def ask(self, fault):
        with mock.patch.object(tvsdb.urllib.request, 'urlopen', side_effect=fault):
            tvsdb.TVSportsDB('http://x').shows()

    def test_a_restart_of_the_site_is_not_a_fault_of_the_picture(self):
        for fault in (tvsdb.urllib.error.URLError(ConnectionRefusedError(111, 'refused')), TimeoutError('slow'), ConnectionResetError(),
                      tvsdb.urllib.error.HTTPError('u', 503, '', {}, io.BytesIO(b'busy'))):
            with self.assertRaises(worker.Transient):
                self.ask(fault)

    def test_a_refusal_of_one_picture_still_counts(self):
        for code in (400, 500):
            with self.assertRaises(tvsdb.ApiError) as got:
                self.ask(tvsdb.urllib.error.HTTPError('u', code, '', {}, io.BytesIO(b'no')))
            self.assertNotIsInstance(got.exception, worker.Transient)


class PosterStills(unittest.TestCase):
    def test_a_family_without_stills_never_opens_the_file(self):
        src = (ENGINE / 'sport/render_job.py').read_text()
        body = src[src.index('def poster_stills'):src.index('def poster(')]
        ns = {'FRAMES': {'n': 1, 'lo': 0, 'hi': 1}, 'probe': mock.Mock(side_effect=AssertionError('opened')), 'grab': None, 'score_frame': None}
        with mock.patch.dict(sys.modules, {'cv2': mock.Mock()}):
            exec(body, ns)
            self.assertEqual(ns['poster_stills']({'still_file': '/x.mkv', 'cfg': {'stills': False}}, Path('/tmp')), [])


class EventArt(unittest.TestCase):
    def test_only_the_event_with_the_same_title_gives_its_picture(self):
        with tempfile.TemporaryDirectory() as t:
            w = tribute.Winners(t)
            w.calendar = lambda cfg, year: [{'strEvent': 'UFC 1 A vs B', 'strThumb': 'one'}, {'strEvent': 'UFC 11 A vs B', 'strThumb': 'two'}]
            w.image = lambda url: url
            self.assertEqual(w.event_art('ufc-2026', {'title': 'UFC 11 A vs B'}, {}), 'two')
            self.assertIsNone(w.event_art('ufc-2026', {'title': 'UFC 11 A vs C'}, {}))
            w.calendar = lambda cfg, year: [{'strEvent': 'Contender Series Week 1', 'strThumb': 'words'}]
            self.assertIsNone(w.event_art('ufc-2026', {'title': 'Contender Series Week 1'}, {'titles': r'\bvs\b'}))


class TwoFighters(unittest.TestCase):
    def pick(self, *boxes):
        src = (ENGINE / 'sport/render_job.py').read_text()
        ns = {}
        exec(src[src.index('def two_faces'):src.index('def event_stills')], ns)
        im = mock.Mock(width=960, height=540)
        with mock.patch.dict(sys.modules, {'numpy': mock.Mock(), 'cardlib': mock.Mock(faces=lambda g: boxes)}):
            return ns['two_faces'](im)

    def test_the_two_headliners_are_the_largest_faces_left_one_first(self):
        got = self.pick((600, 50, 140, 140), (100, 90, 60, 60), (330, 40, 150, 150), (800, 90, 62, 62))
        self.assertEqual([round(f[0]) for f in got], [330, 600])

    def test_one_face_or_two_overlapping_hits_are_not_a_pair(self):
        self.assertIsNone(self.pick((300, 40, 150, 150)))
        self.assertIsNone(self.pick((300, 40, 150, 150), (320, 60, 140, 140)))
        self.assertIsNone(self.pick((300, 40, 150, 150), (700, 60, 60, 60)))


class Flow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        t = Path(self.tmp.name)
        (t / 'lib/Formula 1 2026/01 Australian Grand Prix').mkdir(parents=True)
        self.file = t / 'lib/Formula 1 2026/01 Australian Grand Prix/Formula 1 2026 - S01E02 - Race.mkv'
        self.file.write_bytes(b'x')
        os.utime(self.file, (1, 1))
        r = t / 'home/recipes/formula-1'
        r.mkdir(parents=True)
        (r / 'sport.json').write_text(json.dumps({'family': 'formula-1', 'match': [r'formula-1-20\d\d'], 'tribute': {'league': 4370}}))
        (r / 'style.json').write_text('{}')
        (r / 'PUBLISHED').write_text('')
        (t / 'exchange/decisions').mkdir(parents=True)
        for k, v in {'HOME': t / 'home', 'LIBRARY': t / 'lib', 'EXCHANGE': t / 'exchange', 'STATE': t / 'state/state.json', 'WORK': t / 'work',
                     'SHADOW': t / 'shadow', 'LIVE': set()}.items():
            p = mock.patch.object(worker, k, v)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)
        self.season = {'id': 291, 'number': 1, 'title': 'Australian Grand Prix', 'url_poster': None, 'version': 1}
        self.ep = {'id': 9, 'number': 2, 'title': 'Race', 'url_poster': None, 'version': 1}
        db = mock.Mock()
        db.shows.return_value = [{'title': 'Formula 1 2026', 'slug': 'formula-1-2026'}]
        db.show.return_value = {'slug': 'formula-1-2026', 'title': 'Formula 1 2026', 'seasons': [self.season]}
        db.season.side_effect = lambda slug, n: next((dict(x) for x in db.show.return_value['seasons'] if x['number'] == n), None)
        db.episodes.return_value = [self.ep]
        self.db = db
        self.trib = ('ok', {'winner': 'W', 'team': 'T', 'season': '2025'})
        for target, value in (('TVSportsDB', lambda: db),):
            p = mock.patch.object(worker, target, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(worker.tribute.Winners, 'find', lambda s, *a: self.trib)
        p.start()
        self.addCleanup(p.stop)

        def render(cmd, **kw):
            spec = json.loads(Path(cmd[2]).read_text())
            out = Path(spec['out'])
            out.mkdir(parents=True)
            (out / 'cand_1.jpg').write_bytes(b'jpg')
            Path(cmd[2]).with_suffix('.result.json').write_text(json.dumps({'candidates': [{'file': 'cand_1.jpg'}], 'missing': [], 'total': 1}))
            return subprocess.CompletedProcess(cmd, 0, '', '')
        p = mock.patch.object(worker.subprocess, 'run', render)
        p.start()
        self.addCleanup(p.stop)

    def test_manual_review_takes_old_files_and_posters_past_the_quota_and_hands_back_the_rest(self):
        flag = worker.HOME / 'agent/manual-review'
        flag.parent.mkdir(parents=True)
        flag.touch()
        with mock.patch.object(worker, 'LIVE', {'all'}), mock.patch.object(worker, 'BACKFILL_PER_HOUR', 0):
            worker.Cycle().run()
            box = worker.EXCHANGE / 'manual'
            self.assertEqual({p.name for p in (box / 'pending').iterdir()}, {'formula-1-2026__S01E00', 'formula-1-2026__S01E02'})
            self.assertFalse(list((worker.EXCHANGE / 'pending').glob('*')))
            self.db.set_image.return_value = 'https://x/new.jpg'
            (box / 'decisions').mkdir()
            (box / 'decisions/formula-1-2026__S01E02.json').write_text(json.dumps({'job': 'formula-1-2026__S01E02', 'action': 'pick', 'pick': 1}))
            worker.decisions()
            self.assertEqual(worker.load_state()['items']['episode:9']['status'], 'delivered')
            flag.unlink()
            (worker.EXCHANGE / 'pending').mkdir()
            worker.release()
        self.assertEqual([p.name for p in (worker.EXCHANGE / 'pending').iterdir()], ['formula-1-2026__S01E00'])

    def test_redo_makes_a_delivered_picture_again_over_our_own(self):
        with mock.patch.object(worker, 'LIVE', {'all'}):
            worker.Cycle().run()
            state = worker.load_state()
            key = next(k for k, v in state['items'].items() if v['code'] == 'S01E00')
            slug = state['items'][key]['slug']
            state['items'][key] = {**state['items'][key], 'status': 'delivered', 'url': 'https://x/own.jpg'}
            worker.write_json(worker.STATE, state)
            f = worker.HOME / 'agent/redo'
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f'{slug} S01E00\nother S09E00\n')
            worker.redo()
        cur = worker.load_state()['items'][key]
        self.assertEqual((cur['status'], cur['url']), ('retry', 'https://x/own.jpg'))
        self.assertFalse(f.exists())

    def test_a_file_without_a_tvsportsdb_row_waits_quietly_and_gets_its_card_once_the_row_exists(self):
        extra = self.file.with_name('Formula 1 2026 - S01E09 - Gear Up.mkv')
        extra.write_bytes(b'y')
        os.utime(extra, (1, 1))
        key = 'file:' + str(extra)
        for _ in range(worker.MAX_ERRORS + 1):
            worker.Cycle().run()
        worker.publish_status()
        self.assertEqual(worker.load_state()['items'][key]['status'], 'no_row')
        self.assertNotIn(key, [r['key'] for r in worker.METRICS['held']])
        self.db.episodes.return_value = [self.ep, {'id': 10, 'number': 9, 'title': 'Gear Up', 'url_poster': None, 'version': 1}]
        worker.Cycle().run()
        self.assertEqual(worker.load_state()['items'][key]['status'], 'no_row')
        state = worker.load_state()
        state['items'][key]['checked'] = 0
        worker.write_json(worker.STATE, state)
        worker.Cycle().run()
        items = worker.load_state()['items']
        self.assertNotIn(key, items)
        self.assertIn('episode:10', items)

    def test_posters_go_before_old_files_and_after_new_ones(self):
        order = []
        with mock.patch.object(worker, 'log', lambda *a: order.append(a[1]) if a[0] == 'render' else None):
            worker.Cycle().run()
            self.assertEqual(order, ['formula-1-2026__S01E00', 'formula-1-2026__S01E02'])
            worker.STATE.unlink()
            os.utime(self.file, (worker.time.time() - 600,) * 2)
            order.clear()
            worker.Cycle().run()
        self.assertEqual(order, ['formula-1-2026__S01E02', 'formula-1-2026__S01E00'])

    def test_this_season_gets_posters_without_files_and_old_seasons_do_not(self):
        self.file.unlink()
        year = worker.dt.date.today().year
        r = worker.HOME / 'recipes/formula-1/sport.json'
        r.write_text(json.dumps({'family': 'formula-1', 'match': [r'.+'], 'tribute': {'league': 4370}, 'tributes': {'cup-.+': None}}))
        slugs = [f'cup-{year}-{year + 1}', f'cup-{year - 1}-{year}', f'gala-{year - 1}-{year}', f'gone-{year - 3}', 'masters']
        self.db.shows.return_value = [{'title': x, 'slug': x} for x in slugs]
        self.db.show.side_effect = lambda slug: {'slug': slug, 'title': slug, 'seasons': [
            {'id': f'{slug}/{n}', 'number': n, 'title': 'Round', 'url_poster': None, 'version': 1} for n in ((year, year - 1) if slug == 'masters' else (1,))]}
        self.trib = ('pending', None)
        with mock.patch.object(worker, 'MAX_PENDING', 99), mock.patch.object(worker, 'MAX_JOBS', 99):
            worker.Cycle().run()
        got = {k: v['status'] for k, v in worker.load_state()['items'].items()}
        got.pop('episode:9')
        self.assertEqual(got, {f'season:{slugs[0]}/1': 'pending', f'season:{slugs[2]}/1': 'waiting', f'season:masters/{year}': 'waiting'})

    def test_only_listed_old_art_is_replaced_and_a_copy_is_kept(self):
        old = 'https://' + worker.OWN_ART + '/episode/9/poster/a.jpg'
        self.ep['url_poster'] = old
        with mock.patch.object(worker, 'fetch', return_value=b'old'), mock.patch.object(worker.time, 'sleep'), \
                mock.patch.object(worker, 'LIVE', {'all'}):
            worker.Cycle().run()
            self.assertEqual(worker.load_state()['items']['episode:9']['status'], 'existing')
            (worker.HOME / 'old-art.json').write_text(json.dumps([old]))
            worker.Cycle().run()
            self.assertEqual(worker.load_state()['items']['episode:9']['status'], 'pending')
            self.db.set_image.return_value = 'https://x/new.jpg'
            self.decide('formula-1-2026__S01E02', action='pick', pick=1)
        self.assertEqual(worker.load_state()['items']['episode:9']['status'], 'delivered')
        self.assertEqual((worker.HOME / 'replaced/formula-1-2026/S01E02-a.jpg').read_bytes(), b'old')

    def test_a_card_is_made_again_when_its_season_becomes_another_event(self):
        with mock.patch.object(worker, 'LIVE', {'all'}):
            worker.Cycle().run()
            self.db.set_image.return_value = self.ep['url_poster'] = 'https://x/new.jpg'
            self.ep['url_poster'] = None
            self.decide('formula-1-2026__S01E02', action='pick', pick=1)
            self.ep['url_poster'] = 'https://x/new.jpg'
            worker.Cycle().run()
            self.assertEqual(worker.load_state()['items']['episode:9']['status'], 'delivered')
            self.season['title'] = 'Chinese Grand Prix'
            worker.Cycle().run()
            self.assertEqual(worker.load_state()['items']['episode:9']['status'], 'pending')
            self.season['title'] = 'Japanese Grand Prix'
            self.decide('formula-1-2026__S01E02', action='pick', pick=1)
        self.assertEqual(self.db.set_image.call_count, 1)
        self.assertEqual(worker.load_state()['items']['episode:9']['status'], 'retry')
        self.assertFalse((worker.EXCHANGE / 'pending/formula-1-2026__S01E02').exists())

    def test_a_wrong_stored_date_is_corrected(self):
        self.ep['originally_available'] = '2026-09-10'
        f = worker.HOME / 'dates.json'
        f.write_text(json.dumps({'9': ['2026-09-10', '2026-09-09']}))
        self.assertEqual(worker.Cycle().episodes('formula-1-2026', 1)[0]['originally_available'], '2026-09-09')
        self.ep['originally_available'] = '2026-09-12'
        self.assertEqual(worker.Cycle().episodes('formula-1-2026', 1)[0]['originally_available'], '2026-09-12')

    def test_a_row_that_will_be_removed_gets_no_card(self):
        f = worker.HOME / 'never-make.json'
        f.write_text(json.dumps({'9': 'Another title'}))
        c = worker.Cycle()
        c.run()
        self.assertEqual(c.items['episode:9']['status'], 'pending')
        f.write_text(json.dumps({'9': 'Race'}))
        c = worker.Cycle()
        c.items.pop('episode:9')
        c.run()
        self.assertEqual(c.items['episode:9']['status'], 'skipped')

    def test_a_skipped_file_gets_no_card(self):
        p = worker.HOME / 'recipes/formula-1/sport.json'
        p.write_text(json.dumps({**json.loads(p.read_text()), 'skip': ['formula-1-2026 S01E02']}))
        c = worker.Cycle()
        c.run()
        self.assertFalse([k for k in c.items if k.startswith(('episode:', 'file:'))])

    def decide(self, job, **d):
        (worker.EXCHANGE / 'decisions' / f'{job}.json').write_text(json.dumps({'job': job, 'why': 'x', **d}))
        worker.decisions()
        return worker.load_state()['items']

    def test_new_file_gives_card_and_poster_in_shadow(self):
        worker.Cycle().run()
        self.assertEqual({p.name for p in (worker.EXCHANGE / 'pending').iterdir()}, {'formula-1-2026__S01E02', 'formula-1-2026__S01E00'})
        items = self.decide('formula-1-2026__S01E02', action='pick', pick=1)
        self.assertEqual(items['episode:9']['status'], 'shadow')
        self.assertTrue(Path(items['episode:9']['file']).exists())
        self.db.set_image.assert_not_called()

    def test_renumbered_file_never_gets_another_sessions_card(self):
        self.ep['title'] = 'Qualifying'
        worker.Cycle().run()
        self.assertFalse((worker.EXCHANGE / 'pending/formula-1-2026__S01E02').exists())

    def test_live_keeps_art_added_while_waiting(self):
        worker.Cycle().run()
        self.ep['url_poster'] = 'https://example.org/mine.jpg'
        with mock.patch.object(worker, 'LIVE', {'formula-1'}):
            items = self.decide('formula-1-2026__S01E02', action='pick', pick=1)
        self.assertEqual(items['episode:9']['status'], 'existing')
        self.db.set_image.assert_not_called()

    def test_fresh_winner_waits_then_goes_up(self):
        today = worker.dt.date.today()
        self.trib = ('ok', {**self.trib[1], 'date': (today - worker.dt.timedelta(days=2)).isoformat()})
        self.db.set_image.return_value = 'u'
        with mock.patch.object(worker, 'LIVE', {'formula-1'}):
            worker.Cycle().run()
            items = self.decide('formula-1-2026__S01E00', action='pick', pick=1)
            self.assertEqual(items['season:291']['status'], 'shadow')
            worker.promote()
            self.db.set_image.assert_not_called()
            s = worker.load_state()
            s['items']['season:291']['meta']['not_before'] = today.isoformat()
            worker.write_json(worker.STATE, s)
            worker.promote()
        self.assertEqual(worker.load_state()['items']['season:291']['status'], 'delivered')
        self.db.set_image.assert_called_once()

    def test_poster_without_winner_takes_its_still_from_the_event(self):
        self.trib = ('none', None)
        cfg = worker.HOME / 'recipes/formula-1/sport.json'
        for pattern, want in (('^qualifying$', None), ('^race$', str(self.file))):
            cfg.write_text(json.dumps({'family': 'formula-1', 'match': [r'formula-1-20\d\d'], 'poster_source': pattern}))
            worker.write_json(worker.STATE, {'items': {}})
            c = worker.Cycle()
            with mock.patch.object(c, 'submit') as sub:
                c.run()
            stills = [a[0][5]['still_file'] for a in sub.call_args_list if a[0][3] == 'poster']
            self.assertEqual(stills, [want] if want else [])

    def test_old_files_are_paced_and_new_ones_are_not(self):
        cfg = worker.HOME / 'recipes/formula-1/sport.json'
        cfg.write_text(json.dumps({**json.loads(cfg.read_text()), 'posters': False}))
        with mock.patch.object(worker, 'BACKFILL_PER_HOUR', 1):
            worker.write_json(worker.STATE, {'items': {}, 'backfill': [worker.time.time()]})
            worker.Cycle().run()
            self.assertEqual(list((worker.EXCHANGE).glob('pending/*')), [])
            recent = worker.time.time() - 600
            os.utime(self.file, (recent, recent))
            worker.Cycle().run()
            self.assertEqual(len(list(worker.EXCHANGE.glob('pending/*'))), 1)
            self.assertEqual(len(worker.load_state()['backfill']), 1)

    def test_plex_is_asked_until_it_shows_the_uploaded_picture(self):
        new, shows = 'new', {'S01E01': 'old', 'S01E02': 'old'}
        item = lambda e: {'status': 'delivered', 'plex': 'todo', 'slug': 'formula-1-2026', 'code': f'S01E0{e}', 'md5': new}
        worker.write_json(worker.STATE, {'items': {'episode:1': item(1), 'episode:2': item(2)}})
        plex = lambda: {v['code']: v['plex'] for v in worker.load_state()['items'].values()}

        def later(seconds):
            st = worker.load_state()
            for v in st['plex_sent'].values():
                v['at'] -= seconds
            worker.write_json(worker.STATE, st)
        with mock.patch.object(worker.Plex, 'picture', lambda s, slug, code, kind: shows[code]), \
                mock.patch.object(worker.Plex, 'refresh', return_value=True) as r:
            worker.refresh_plex()
            r.assert_called_once_with('formula-1-2026', 1)
            worker.refresh_plex()
            self.assertEqual(r.call_count, 1)
            shows['S01E01'] = new
            later(301)
            worker.refresh_plex()
            self.assertEqual((r.call_count, plex()), (2, {'S01E01': 'shown', 'S01E02': 'refreshed'}))
            shows['S01E02'] = new
            later(301)
            worker.refresh_plex()
            self.assertEqual(r.call_count, 2)
            later(301)
            worker.refresh_plex()
        self.assertEqual((r.call_count, set(plex().values()), worker.load_state()['plex_sent']), (2, {'shown'}, {}))

    def test_a_season_poster_is_looked_up_on_the_season(self):
        plex = worker.Plex()
        plex.lists = {2: {'tvsportsdb-show-x-2026': {'thumb': '/show'}}, 3: {'tvsportsdb-season-x-2026-4': {'thumb': '/s'}}, 4: {'tvsportsdb-episode-x-2026-4-0': {'thumb': '/e'}}}
        plex.req = lambda method, path: path.encode()
        md5 = lambda t: worker.hashlib.md5(t).hexdigest()
        self.assertEqual(plex.picture('x-2026', 'S04E00', 'season'), md5(b'/s'))
        self.assertEqual(plex.picture('x-2026', 'S04E00'), md5(b'/e'))
        self.assertEqual(plex.picture('x-2026', 'SHOW', 'show'), md5(b'/show'))

    def test_only_a_listed_old_picture_in_plex_gives_way(self):
        md5 = worker.hashlib.md5(b'new').hexdigest()
        plex, calls = worker.Plex(), []
        plex.lists = {4: {'tvsportsdb-episode-x-2026-1-2': {'ratingKey': '7'}}}
        posters = '<M><P selected="1" ratingKey="upload://a" key="/a"/><P selected="0" ratingKey="metadata://n" key="/n"/></M>'

        def req(method, path):
            calls.append((method, path))
            return {'/library/metadata/7/posters': posters.encode(), '/n': b'new', '/library/metadata/7': b'<M librarySectionID="9"/>'}.get(path, b'')
        plex.req = req
        with mock.patch.object(worker, 'side_file', return_value=['upload://other']):
            self.assertFalse(plex.replace_old('x-2026', 'S01E02', 'episode', md5))
        self.assertEqual([c for c in calls if c[0] == 'PUT'], [])
        with mock.patch.object(worker, 'side_file', return_value=['upload://a']):
            self.assertFalse(plex.replace_old('x-2026', 'S01E02', 'episode', 'another'))
            self.assertTrue(plex.replace_old('x-2026', 'S01E02', 'episode', md5))
        self.assertEqual([c[1] for c in calls if c[0] == 'PUT'], ['/library/metadata/7/poster?url=metadata%3A%2F%2Fn', '/library/sections/9/all?type=4&id=7&thumb.locked=0'])

    def test_the_last_check_before_an_upload_does_not_trust_the_cached_show(self):
        db = mock.Mock()
        db.show.return_value = {'seasons': [{'id': 5, 'number': 1, 'title': 'Matchweek 1', 'url_poster': None, 'version': 1}]}
        db.season.return_value = {'id': 5, 'number': 1, 'title': 'Matchweek 1', 'url_poster': 'https://x/added-later.jpg', 'version': 2}
        meta = {'kind': 'poster', 'slug': 'x-2026', 'code': 'S01E00', 'title': 'Matchweek 1', 'season_id': 5, 'job': 'j'}
        self.assertEqual(worker.upload(db, meta, 'x')[0]['url_poster'], 'https://x/added-later.jpg')
        db.season.return_value = {**db.season.return_value, 'id': 6}
        with self.assertRaises(worker.Moved):
            worker.upload(db, meta, 'x')

    def test_a_picture_plex_has_lost_is_refreshed_and_other_errors_are_not_hidden(self):
        plex = worker.Plex()
        plex.lists = {3: {'tvsportsdb-season-x-2026-4': {'thumb': '/s'}}}
        gone = lambda code: mock.Mock(side_effect=worker.urllib.error.HTTPError('http://plex/s', code, '', {}, None))
        plex.req = gone(404)
        self.assertIsNone(plex.picture('x-2026', 'S04E00', 'season'))
        plex.req = gone(500)
        with self.assertRaises(worker.urllib.error.HTTPError):
            plex.picture('x-2026', 'S04E00', 'season')

    def approve(self):
        f = worker.HOME / 'approved/formula-1-2026/01.jpg'
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b'poster')
        os.utime(f, (1, 1))
        self.db.set_image.return_value = 'https://x/new.jpg'
        return f

    def test_an_approved_poster_is_uploaded_though_the_family_is_not_live(self):
        f = self.approve()
        worker.approved()
        self.assertEqual(self.db.set_image.call_args[0][0], 'season')
        item = worker.load_state()['items']['season:291']
        self.assertEqual((item['status'], item['url'], item['plex']), ('delivered', 'https://x/new.jpg', 'todo'))
        self.assertFalse(f.exists())
        self.assertTrue((worker.HOME / 'approved/uploaded/formula-1-2026/01.jpg').exists())
        worker.approved()
        self.assertEqual(self.db.set_image.call_count, 1)

    def test_an_approved_show_poster(self):
        self.db.show.return_value.update(id=73, url_poster=None, version=4)
        f = self.approve()
        os.rename(f, f.with_name('show.jpg'))
        worker.approved()
        a = self.db.set_image.call_args[0]
        self.assertEqual((a[0], a[1], a[3], a[-1]), ('show', 73, None, 4))
        with mock.patch.object(worker.Plex, 'picture', return_value='old'), mock.patch.object(worker.Plex, 'refresh', return_value=True) as r:
            worker.refresh_plex()
        r.assert_called_once_with('formula-1-2026', None)
        self.assertEqual(worker.load_state()['items']['show:73']['plex'], 'refreshed')

    def test_an_approved_poster_never_replaces_other_art(self):
        self.approve()
        self.season['url_poster'] = 'https://elsewhere.example/a.jpg'
        worker.approved()
        self.db.set_image.assert_not_called()
        self.assertTrue((worker.HOME / 'approved/kept-existing/formula-1-2026/01.jpg').exists())

    def test_an_approved_poster_stays_when_the_upload_fails(self):
        f = self.approve()
        self.db.set_image.side_effect = RuntimeError('429')
        worker.approved()
        self.assertTrue(f.exists())
        self.assertNotIn('season:291', worker.load_state()['items'])

    def test_posters_can_be_off(self):
        cfg = worker.HOME / 'recipes/formula-1/sport.json'
        cfg.write_text(json.dumps({**json.loads(cfg.read_text()), 'posters': False}))
        worker.Cycle().run()
        self.assertEqual({p.name for p in (worker.EXCHANGE / 'pending').iterdir()}, {'formula-1-2026__S01E02'})

    def test_retries_then_held(self):
        for _ in range(worker.MAX_RETRIES + 1):
            worker.Cycle().run()
            items = self.decide('formula-1-2026__S01E02', action='retry')
        self.assertEqual(items['episode:9']['status'], 'held')

    def test_renumbered_season_gets_a_new_poster(self):
        worker.Cycle().run()
        self.decide('formula-1-2026__S01E00', action='pick', pick=1)
        s = worker.load_state()
        s['poster_sweep'] = 0
        worker.write_json(worker.STATE, s)
        self.season['title'] = 'Chinese Grand Prix'
        worker.Cycle().run()
        self.assertTrue((worker.EXCHANGE / 'pending/formula-1-2026__S01E00').exists())


class NoFile(unittest.TestCase):
    """Cards for episodes without a video file."""
    def setUp(self):
        Flow.setUp(self)
        self.file.unlink()
        self.recipe(stills=False)
        self.ep.update(id=26, title='A vs B', originally_available='2026-03-08')
        year = worker.dt.date.today().year
        self.slug = f'cup-{year}'
        self.db.shows.return_value = [{'title': 'Cup', 'slug': self.slug}]
        self.db.show.return_value = {'slug': self.slug, 'title': 'Cup', 'seasons': [self.season]}
        self.db.set_image.side_effect = lambda *a: f'https://x/{self.db.set_image.call_count}.jpg'
        p = mock.patch.object(worker, 'LIVE', {'all'})
        p.start()
        self.addCleanup(p.stop)

    def recipe(self, **cfg):
        f = worker.HOME / 'recipes/formula-1/sport.json'
        f.write_text(json.dumps({'family': 'formula-1', 'match': [r'.+'], 'posters': False, **cfg}))

    def cycle(self, wait=False):
        state = worker.load_state()
        state.pop('no_file_idle', None)
        if wait:
            state.pop('no_file_seen', None)
        worker.write_json(worker.STATE, state)
        worker.Cycle().run()
        return worker.load_state()['items']

    def test_it_is_uploaded_at_once_and_only_once(self):
        cur = self.cycle()['episode:26']
        self.assertEqual((cur['status'], cur['nofile'], cur['url']), ('delivered', True, 'https://x/1.jpg'))
        self.ep['url_poster'] = cur['url']
        self.cycle(wait=True)
        self.assertEqual(self.db.set_image.call_count, 1)

    def test_a_sample_goes_to_the_reviewer(self):
        self.ep['id'] = worker.NOFILE_SAMPLE
        key = f'episode:{worker.NOFILE_SAMPLE}'
        self.assertEqual(self.cycle()[key]['status'], 'pending')
        meta = json.loads(next((worker.EXCHANGE / 'pending').glob('*/meta.json')).read_text())
        self.assertIn('WITHOUT A VIDEO FILE', meta['notes'])
        self.db.set_image.assert_not_called()
        (worker.EXCHANGE / 'decisions' / f"{meta['job']}.json").write_text(json.dumps({'job': meta['job'], 'action': 'pick', 'pick': 1}))
        worker.decisions()
        cur = worker.load_state()['items'][key]
        self.assertEqual((cur['status'], cur['nofile'], cur['date']), ('delivered', True, '2026-03-08'))

    def test_undecided_paused_and_kept_art_get_no_card(self):
        for title in ('TBD at TBD', 'Winner of 1 vs B', 'R9 - Match 12'):
            self.ep['title'] = title
            self.assertEqual(self.cycle(wait=True), {})
        self.ep['title'] = 'A vs B'
        for skip in (self.slug, f'{self.slug}/1'):
            (worker.HOME / 'no-file-skip.json').write_text(json.dumps([skip]))
            self.assertEqual(self.cycle(wait=True), {})
        (worker.HOME / 'no-file-skip.json').unlink()
        self.ep['url_poster'] = 'https://example.org/someones.jpg'
        self.assertEqual(self.cycle(wait=True), {})
        (worker.HOME / 'old-art.json').write_text(json.dumps([self.ep['url_poster']]))
        self.assertEqual(self.cycle(wait=True), {})
        self.db.set_image.assert_not_called()

    def test_another_match_on_the_row_gives_a_new_card(self):
        self.ep['url_poster'] = self.cycle()['episode:26']['url']
        self.ep['title'] = 'C vs D'
        self.assertEqual(self.cycle()['episode:26']['title'], 'A vs B')
        cur = self.cycle(wait=True)['episode:26']
        self.assertEqual((cur['title'], cur['url']), ('C vs D', 'https://x/2.jpg'))

    def test_a_failed_upload_is_tried_again_in_the_next_cycle(self):
        self.db.set_image.side_effect = worker.Transient('busy')
        self.assertNotIn('episode:26', self.cycle())
        self.db.set_image.side_effect = lambda *a: 'https://x/1.jpg'
        self.assertEqual(self.cycle()['episode:26']['status'], 'delivered')

    def test_a_spent_day_waits_without_errors_and_the_last_uploads_are_kept(self):
        self.db.set_image.side_effect = tvsdb.QuotaSpent(429, 'Daily upload count limit reached.')
        self.assertNotIn('episode:26', self.cycle())
        self.db.set_image.reset_mock()
        with mock.patch.object(worker, 'uploads_left', return_value=worker.NOFILE_RESERVE):
            self.assertEqual(self.cycle(), {})
        self.db.set_image.assert_not_called()

    def test_the_file_coming_later(self):
        path = worker.LIBRARY / 'Cup/01 Round/Cup - S01E02 - A vs B.mkv'
        for stills, status in ((False, 'delivered'), (True, 'pending')):
            worker.STATE.unlink(missing_ok=True)
            self.recipe(stills=stills)
            self.ep['url_poster'] = None
            self.ep['url_poster'] = self.cycle()['episode:26']['url']
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'x')
            os.utime(path, (1, 1))
            cur = self.cycle()['episode:26']
            self.assertEqual((cur['status'], cur['path'], cur.get('nofile')), (status, str(path), None))
            path.unlink()

    def test_the_going_season_comes_before_the_next_one_and_ended_ones_are_left(self):
        y = worker.dt.date.today().year
        day = {f'cup-{y - 1}': f'{y - 1}-01-01', f'cup-{y}': f'{y}-01-01', f'cup-{y + 1}': f'{y + 1}-01-01', f'ace-{y + 1}': f'{y + 1}-01-01'}
        self.db.shows.return_value = [{'title': s, 'slug': s} for s in day]
        self.db.show.side_effect = lambda slug: {'slug': slug, 'title': slug, 'seasons': [{**self.season, 'id': slug}]}
        self.db.episodes.side_effect = lambda slug, n: [{**self.ep, 'originally_available': day[slug]}]
        c = worker.Cycle()
        c.by_title, c.no_file_skip = {s['title']: s for s in self.db.shows()}, set()
        self.assertEqual([show['slug'] for show, _ in c.running()], [f'cup-{y}', f'ace-{y + 1}', f'cup-{y + 1}'])


class FileTitles(unittest.TestCase):
    def test_a_lost_letter_and_a_short_club_name_still_match(self):
        self.assertTrue(worker.same_title('Atl_tico Madrid vs Arsenal', 'Atlético Madrid vs Arsenal'))
        self.assertTrue(worker.same_title('Paris SG vs Arsenal', 'Paris Saint-Germain vs Arsenal'))
        self.assertTrue(worker.same_title('Bod_Glimt vs Sporting CP', 'Bodø/Glimt vs Sporting CP'))
        self.assertTrue(worker.same_title('Liverpool vs Paris Saint-Germain', 'Liverpool vs Paris Saint-Germain'))
        self.assertTrue(worker.same_title('Quarter Final - Judd Trump vs Ronnie O_Sullivan', "Quarter Final - Judd Trump vs Ronnie O'Sullivan"))

    def test_another_event_does_not_match(self):
        self.assertFalse(worker.same_title('Atl_tico Madrid vs Arsenal', 'Arsenal vs Atlético Madrid'))
        self.assertFalse(worker.same_title('Practice', 'Free Practice 1'))
        self.assertFalse(worker.same_title('Race', None))
        self.assertFalse(worker.same_title('R1 - Ronnie O_Sullivan vs Jack Lisowski', "R1 - Joe O'Connor vs Jack Lisowski"))


class PlexStandIn(unittest.TestCase):
    def test_a_picture_that_leads_away_from_plex_counts_as_not_shown(self):
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302 if self.path == '/away' else 200)
                self.send_header('Location', 'http://192.0.2.1/photo')
                self.end_headers()
                self.wfile.write(b'x')

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(('127.0.0.1', 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        p = worker.Plex()
        p.url = f'http://127.0.0.1:{srv.server_port}'
        p.lists = {4: {'tvsportsdb-episode-ufc-2026-6-3': {'thumb': '/away'}, 'tvsportsdb-episode-ufc-2026-6-1': {'thumb': '/here'}}}
        self.assertIsNone(p.picture('ufc-2026', 'S06E03'))
        self.assertEqual(p.picture('ufc-2026', 'S06E01'), '9dd4e461268c8034f5c8564e155c67a6')


class GoneFiles(unittest.TestCase):
    def test_only_stopped_items_without_a_file_are_forgotten(self):
        c = worker.Cycle.__new__(worker.Cycle)
        items = {'file:/a': {'status': 'held'}, 'file:/b': {'status': 'error'}, 'episode:1': {'status': 'held', 'path': '/a'},
                 'episode:2': {'status': 'delivered', 'path': '/a'}, 'episode:3': {'status': 'held', 'path': '/b'}, 'season:4': {'status': 'held'}}
        c.files, c.items = [], dict(items)
        c.forget_gone()
        self.assertEqual(c.items, items)
        c.files = [{'path': '/b'}]
        c.forget_gone()
        self.assertEqual(set(c.items), {'file:/b', 'episode:2', 'episode:3', 'season:4'})


class RoundNamedAfterASession(unittest.TestCase):
    def test_the_second_race_keeps_its_place(self):
        rows = [{'id': 1, 'number': 12, 'title': 'Shanghai ePrix'}, {'id': 2, 'number': 13, 'title': 'Shanghai ePrix Free Practice 3'},
                {'id': 3, 'number': 14, 'title': 'Tokyo ePrix'}]
        self.assertEqual([tribute.ordinal(r, rows) for r in rows], [0, 1, 0])


if __name__ == '__main__':
    unittest.main()
