import datetime as dt
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE))

import nightly  # noqa: E402

MONSTER = 'Monster (2022) {tmdb-299939} {tvdb-389492} {imdb-tt13207736} - S01E01.jpg'
MONSTER_HIGH = 'Monster High (2022) {tmdb-131532} {tvdb-425348} {imdb-tt14118188} - S01E01.jpg'
REZERO_OURS = 'Re ZERO, Starting Life in Another World (2016) {tmdb-65942} {tvdb-305089} {imdb-tt5607616} - S04E01.jpg'
REZERO_IDARR = 'ReZERO -Starting Life in Another World- (2016) {tmdb-65942} {tvdb-305089} {imdb-tt5607616} - S04E01.jpg'
COLLECTION = 'Isekai Collection.jpg'
COLLECTION_IDS = 'Isekai Collection {tmdb-999}.jpg'


class FakePosterFlow:
    def __init__(self, root, renames, status='completed', busy=False):
        self.root, self.renames, self.status, self.busy = root, renames, status, busy
        self.calls = []

    def idarr_run(self, idx):
        self.calls.append(('idarr', idx))
        if self.busy:
            import urllib.error
            raise urllib.error.HTTPError('u', 409, 'busy', {}, None)
        for old, new in self.renames:
            os.rename(self.root / old, self.root / new)
        return {'id': 11}

    def job(self, job_id):
        return {'id': job_id, 'status': self.status}

    def ignore_title(self, title, year, kind, idx):
        self.calls.append(('ignore', title, year, kind, idx))

    def sync_artwork_drive(self, idx):
        self.calls.append(('sync', idx))
        return {'id': 12}


class NightlyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / 'Solen-artwork'
        (self.root / 'cards').mkdir(parents=True)
        for f in (MONSTER, REZERO_OURS):
            (self.root / 'cards' / f).write_bytes(b'x')
        (self.root / COLLECTION).write_bytes(b'x')
        nightly.RESULT = Path(self.tmp.name) / 'idarr.json'
        nightly.TARGETS = [(1, self.root)]

    def tearDown(self):
        self.tmp.cleanup()

    def renames(self):
        return [(f'cards/{MONSTER}', f'cards/{MONSTER_HIGH}'), (f'cards/{REZERO_OURS}', f'cards/{REZERO_IDARR}'),
                (COLLECTION, COLLECTION_IDS)]

    def test_only_a_changed_id_counts_as_relabel(self):
        before = nightly.snapshot(self.root)
        for old, new in self.renames():
            os.rename(self.root / old, self.root / new)
        bad = nightly.relabels(before, nightly.snapshot(self.root))
        self.assertEqual([(os.path.basename(o), os.path.basename(n)) for o, n in bad], [(MONSTER, MONSTER_HIGH)])

    def test_run_reverts_ignores_then_syncs(self):
        pf = FakePosterFlow(self.root, self.renames())
        res = nightly.run(lambda *a: None, pf)
        self.assertTrue((self.root / 'cards' / MONSTER).exists())
        self.assertFalse((self.root / 'cards' / MONSTER_HIGH).exists())
        self.assertTrue((self.root / 'cards' / REZERO_IDARR).exists())
        self.assertEqual(pf.calls, [('idarr', 1), ('ignore', 'Monster', 2022, 'tv_series', 1), ('sync', 1)])
        self.assertTrue(res['ok'])
        self.assertEqual(res['reverted_count'], 1)
        self.assertEqual(json.loads(nightly.RESULT.read_text())['last_success'], res['finished'])

    def test_failed_idarr_job_is_not_synced(self):
        pf = FakePosterFlow(self.root, [], status='failed')
        res = nightly.run(lambda *a: None, pf)
        self.assertEqual(pf.calls, [('idarr', 1)])
        self.assertFalse(res['ok'])
        self.assertIsNone(res['last_success'])

    def test_busy_idarr_retries_later_without_marking_the_day(self):
        pf = FakePosterFlow(self.root, [], busy=True)
        nightly.run(lambda *a: None, pf)
        state = nightly.load()
        self.assertNotIn('date', state)
        self.assertFalse(nightly.due(state, dt.datetime(2026, 12, 10, 1, 0)))

    def test_due_once_per_day_after_the_hour(self):
        self.assertFalse(nightly.due({}, dt.datetime(2026, 12, 10, 0, 39), '00:40'))
        self.assertTrue(nightly.due({}, dt.datetime(2026, 12, 10, 0, 40), '00:40'))
        self.assertFalse(nightly.due({'date': '2026-12-10'}, dt.datetime(2026, 12, 10, 23, 0), '00:40'))

    def test_ignore_entry_types(self):
        self.assertEqual(nightly.ignore_entry(MONSTER), {'title': 'Monster', 'year': 2022, 'type': 'tv_series'})
        self.assertEqual(nightly.ignore_entry('Heat (1995) {tmdb-949} {imdb-tt0113277}.jpg'),
                         {'title': 'Heat', 'year': 1995, 'type': 'movie'})
        self.assertIsNone(nightly.ignore_entry(COLLECTION))


if __name__ == '__main__':
    unittest.main()
