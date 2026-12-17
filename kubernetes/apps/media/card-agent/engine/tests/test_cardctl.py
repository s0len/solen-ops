import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE))

import titles  # noqa: E402


def run(exchange, *args):
    env = {**os.environ, 'CARDS_EXCHANGE': str(exchange)}
    return subprocess.run([sys.executable, str(ENGINE / 'cardctl.py'), *args], capture_output=True, text=True, env=env)


def make_job(exchange, name='aoashi-2022__S02E10', n=3):
    d = exchange / 'pending' / name
    d.mkdir(parents=True)
    meta = {'job': name, 'show': 'Aoashi', 'year': 2022, 'code': 'S02E10', 'title': 'Collapse', 'generic': False,
            'candidates': [{'file': f'cand_{i}.jpg', 'mode': 'render', 't': 600.0, 'faces': 1, 'text_lines': 0}
                           for i in range(1, n + 1)],
            'references': [{'file': 'ref_1.jpg', 'code': 'S02E09'}], 'offset': 0}
    (d / 'meta.json').write_text(json.dumps(meta))
    return meta


class Gate(unittest.TestCase):
    def test_sleeps_when_nothing_waits(self):
        with tempfile.TemporaryDirectory() as td:
            r = run(td, 'gate')
            self.assertEqual(json.loads(r.stdout.strip().splitlines()[-1]), {'wakeAgent': False})

    def test_wakes_and_lists_paths(self):
        with tempfile.TemporaryDirectory() as td:
            make_job(Path(td))
            r = run(td, 'gate')
            self.assertIn('JOB aoashi-2022__S02E10', r.stdout)
            self.assertIn(str(Path(td) / 'pending/aoashi-2022__S02E10/cand_3.jpg'), r.stdout)
            self.assertNotIn('wakeAgent', r.stdout)

    def test_decided_job_no_longer_wakes(self):
        with tempfile.TemporaryDirectory() as td:
            make_job(Path(td))
            self.assertEqual(run(td, 'decide', 'aoashi-2022__S02E10', '--pick', '2', '--why', 'calm space left').returncode, 0)
            self.assertIn('wakeAgent', run(td, 'gate').stdout)


class Decide(unittest.TestCase):
    def test_pick_writes_one_decision(self):
        with tempfile.TemporaryDirectory() as td:
            make_job(Path(td))
            r = run(td, 'decide', 'aoashi-2022__S02E10', '--pick', '1', '--why', 'sharp')
            self.assertEqual(r.returncode, 0, r.stderr)
            d = json.loads((Path(td) / 'decisions/aoashi-2022__S02E10.json').read_text())
            self.assertEqual((d['action'], d['pick'], d['job']), ('pick', 1, 'aoashi-2022__S02E10'))
            self.assertNotEqual(run(td, 'decide', 'aoashi-2022__S02E10', '--hold', '--why', 'again').returncode, 0)

    def test_pick_out_of_range_refused(self):
        with tempfile.TemporaryDirectory() as td:
            make_job(Path(td), n=2)
            self.assertNotEqual(run(td, 'decide', 'aoashi-2022__S02E10', '--pick', '3', '--why', 'x').returncode, 0)
            self.assertFalse((Path(td) / 'decisions/aoashi-2022__S02E10.json').exists())

    def test_unknown_or_traversing_job_refused(self):
        with tempfile.TemporaryDirectory() as td:
            make_job(Path(td))
            for job in ('nope__S01E01', '../pending/aoashi-2022__S02E10', 'aoashi-2022__S02E10/../x'):
                self.assertNotEqual(run(td, 'decide', job, '--hold', '--why', 'x').returncode, 0, job)

    def test_why_required(self):
        with tempfile.TemporaryDirectory() as td:
            make_job(Path(td))
            self.assertNotEqual(run(td, 'decide', 'aoashi-2022__S02E10', '--retry', '--why', '  ').returncode, 0)


class Titles(unittest.TestCase):
    def test_pending(self):
        for t in ('TBA', 'tbd', '', None, '  TBA ', 'To Be Announced'):
            self.assertEqual(titles.state(t), 'pending', t)

    def test_generic(self):
        for t in ('Avsnitt 5', 'Episode 21', 'episod 3', 'Del 2', 'Episode One', 'Avsnitt åtta', 'episode twenty'):
            self.assertEqual(titles.state(t), 'generic', t)

    def test_real(self):
        for t in ('Collapse', 'Episode 21: The Finale', 'Del av mig', 'Hanna Friberg', '1999', 'One Last Time', 'Part One of Two'):
            self.assertEqual(titles.state(t), 'ok', t)

    def test_nfc(self):
        self.assertEqual(titles.clean('Fågel'), 'Fågel')


    def test_resolve_plex(self):
        self.assertEqual(titles.resolve('plex', 'The Church Is Good', 'Kyrkan är bra'), ('Kyrkan är bra', 'ok'))
        self.assertEqual(titles.resolve('plex', 'The Church Is Good', 'TBA'), ('TBA', 'pending'))
        self.assertEqual(titles.resolve('plex', 'The Church Is Good', 'Avsnitt 6'), ('Avsnitt 6', 'generic'))
        self.assertEqual(titles.resolve('plex', 'TBA', 'Avsnitt 6'), ('Avsnitt 6', 'pending'))
        self.assertEqual(titles.resolve('plex', 'TBA', 'Kyrkan är bra'), ('Kyrkan är bra', 'ok'))

    def test_gained(self):
        self.assertTrue(titles.gained('TBA', 'Kyrkan är bra', 'ok'))
        self.assertTrue(titles.gained('Avsnitt 5', 'Tvära kast', 'ok'))
        self.assertTrue(titles.gained('', 'Bad Meat', 'ok'))
        self.assertFalse(titles.gained(None, 'Bad Meat', 'ok'))
        self.assertFalse(titles.gained('Bad Meat', 'Good Meat', 'ok'))
        self.assertFalse(titles.gained('TBA', 'Avsnitt 5', 'generic'))
        self.assertFalse(titles.gained('TBA', 'TBA', 'pending'))
        self.assertFalse(titles.gained('TBA', 'Kyrkan är bra', 'ok', refused='Kyrkan är bra'))
        self.assertTrue(titles.gained('TBA', 'Kyrkan är bra', 'ok', refused='Något annat'))

    def test_plex_pick_follows_tvdb_ids(self):
        plex = {}
        for s, e, title, tv in ((3, 7, 'Vad händer om jag säger nej?', '11669167'), (3, 8, 'Allt var borta på en sekund', '11669168'),
                                (3, 10, 'Episode 10', '11673368'), (3, 13, 'Återföreningen', None)):
            hit = {'title': title, 'tvdb': tv}
            plex[(s, e)] = hit
            if tv:
                plex[('tvdb', tv)] = hit
        self.assertEqual(titles.plex_pick(plex, 3, 7, 11669168), 'Allt var borta på en sekund')
        self.assertEqual(titles.plex_pick(plex, 3, 8, 11673368), 'Episode 10')
        self.assertIsNone(titles.plex_pick(plex, 3, 10, 99999))
        self.assertEqual(titles.plex_pick(plex, 3, 13, 99998), 'Återföreningen')
        self.assertEqual(titles.plex_pick(plex, 3, 7), 'Vad händer om jag säger nej?')

    def test_resolve_sonarr(self):
        self.assertEqual(titles.resolve('sonarr', 'Collapse', 'TBA'), ('Collapse', 'ok'))
        self.assertEqual(titles.resolve(None, 'TBA', 'Collapse'), ('TBA', 'pending'))
        self.assertEqual(titles.resolve('sonarr', 'Episode 3'), ('Episode 3', 'generic'))


if __name__ == '__main__':
    unittest.main()
