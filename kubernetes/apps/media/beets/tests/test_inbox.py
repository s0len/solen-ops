"""End-to-end tests for inbox-fetch.py and inbox-import.py against a real beets library.

    uv run --with beets==2.12.0 --with mutagen \
        python -m unittest discover -s kubernetes/apps/media/beets/tests -v

Needs ffmpeg for the audio fixtures. MusicBrainz is never contacted: the test
config loads no metadata plugin, so an album import falls back to the tags the
files came with, which is the same path a real import takes when nothing matches.
"""

import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

import mutagen

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.join(HERE, "..", "app")
SCRIPTS = os.path.join(APP, "scripts")
BEET = os.path.join(os.path.dirname(sys.executable), "beet")

CONFIG = """\
directory: {root}/musik
library: {root}/config/library.db
import:
  write: yes
  copy: yes
  move: no
  incremental: no
  resume: no
  quiet_fallback: asis
  log: {root}/config/import.log
paths:
  default: $albumartist/$album%aunique{{}}%if{{$year, ($year)}}/$track - $title
  singleton: $artist/Non-Album/$title
  comp: Various Artists/$album%aunique{{}}%if{{$year, ($year)}}/$track - $title
per_disc_numbering: yes
plugins: []
"""

CODEC = {
    ".mp3": ["-c:a", "libmp3lame", "-b:a", "192k"],
    ".m4a": ["-c:a", "aac", "-b:a", "96k"],
    ".flac": ["-c:a", "flac"],
    ".wav": ["-c:a", "pcm_s16le"],
}


def audio(path, seconds, **tags):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    ext = os.path.splitext(path)[1]
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         f"sine=frequency=440:duration={seconds}", *CODEC[ext], path],
        check=True,
    )
    if tags and ext != ".wav":
        f = mutagen.File(path, easy=True)
        if f.tags is None:
            f.add_tags()
        for key, value in tags.items():
            f[key] = str(value)
        f.save()
    return path


@unittest.skipUnless(shutil.which("ffmpeg") and os.path.exists(BEET), "needs ffmpeg and beets")
class InboxTest(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="inbox-test-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        for d in ("config/inbox", "musik", "seed", "share", "staging"):
            os.makedirs(os.path.join(self.root, d))
        with open(self.path("config/config.yaml"), "w") as fh:
            fh.write(CONFIG.format(root=self.root))
        with open(os.path.join(APP, "config", "inbox-overlay.yaml")) as fh:
            overlay = fh.read().replace("/config/inbox/verbs.log", self.path("config/inbox/verbs.log"))
        with open(self.path("config/inbox-overlay.yaml"), "w") as fh:
            fh.write(overlay)
        with open(self.path("config/andringar.tsv"), "w") as fh:
            fh.write("2026-12-02 00:00:00\tspår\t999999\ttitle\tBefore\tAfter\n")
        self.env = dict(os.environ, BEETSDIR=self.path("config"), HOME=self.path("config"), BEET=BEET)

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def seed(self, name, seconds, **tags):
        return audio(self.path("seed", tags["album"], name), seconds, **tags)

    def import_seed(self):
        subprocess.run(
            [BEET, "import", "-q", "-A", self.path("seed")],
            env=self.env, check=True, capture_output=True,
        )

    def share(self, name, seconds, **tags):
        return audio(self.path("share", "Saknas till listor", name), seconds, **tags)

    def fetch(self, *extra):
        return subprocess.run(
            [sys.executable, os.path.join(SCRIPTS, "inbox-fetch.py"),
             "--src", self.path("share"),
             "--dest", self.path("staging/demo/incoming"),
             "--ledger", self.path("config/inbox/demo-ledger.tsv"),
             *extra],
            env=self.env, capture_output=True, text=True,
        )

    def run_import(self, *extra):
        return subprocess.run(
            [sys.executable, os.path.join(SCRIPTS, "inbox-import.py"),
             "--name", "demo",
             "--root", self.path("staging"),
             "--state-dir", self.path("config/inbox"),
             "--overlay", self.path("config/inbox-overlay.yaml"),
             "--library", self.path("config/library.db"),
             "--music-root", self.path("musik"),
             "--changes", self.path("config/andringar.tsv"),
             "--upgrade-log", self.path("config/upgrades.tsv"),
             "--quiet-minutes", "0",
             *extra],
            env=self.env, capture_output=True, text=True,
        )

    def db(self, sql, *params):
        con = sqlite3.connect(self.path("config/library.db"))
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()

    def files(self, sub):
        found = []
        for root, _, names in os.walk(self.path(sub)):
            found += [os.path.relpath(os.path.join(root, n), self.path(sub)) for n in names]
        return sorted(found)

    def christmas_library(self):
        self.seed("03 Santa.mp3", 5, artist="Chris Isaak", albumartist="Chris Isaak",
                  album="Chris Isaak Christmas", title="Santa Claus Is Coming To Town",
                  tracknumber=3, date=2004)
        self.seed("10 Snow.m4a", 7, artist="Jethro Tull", albumartist="Jethro Tull",
                  album="The Jethro Tull Christmas Album", title="First Snow on Brooklyn",
                  tracknumber=10, date=2003)
        self.import_seed()

    def christmas_upload(self):
        for n, title, secs in ((1, "Rudolph", 3), (2, "Have Yourself", 4), (4, "Washington Square", 6)):
            self.share(f"{n:02d} {title}.m4a", secs, artist="Chris Isaak",
                       album="Chris Isaak Christmas", title=title, tracknumber=n, date=2004)
        self.share("06 The Christmas Song 1.mp3", 8, artist="Chris Isaak",
                   album="Chris Isaak Christmas", title="The Christmas Song", tracknumber=6)
        for n in range(1, 6):
            self.share(f"{n:02d} Jul {n}.m4a", 10 + n, artist="Franska Trion",
                       album="Våra Mest Älskade Julsånger", title=f"Julsång {n}",
                       tracknumber=n, date=2011)
        self.share("10 First Snow In Brooklyn 1.m4a", 7, artist="Jethro Tull",
                   album="Christmas album", title="First Snow In Brooklyn", tracknumber=10)

    def test_fetch_copies_each_file_once_and_waits_for_uploads(self):
        self.christmas_upload()
        waiting = self.fetch("--apply")
        self.assertEqual(waiting.returncode, 0, waiting.stdout + waiting.stderr)
        self.assertIn("hämtade: 0 filer", waiting.stdout)
        self.assertIn("väntar", waiting.stdout)
        self.assertEqual(self.files("staging"), [])

        dry = self.fetch("--quiet-minutes", "0")
        self.assertIn("att hämta: 10 filer", dry.stdout)
        self.assertEqual(self.files("staging"), [])

        first = self.fetch("--quiet-minutes", "0", "--apply")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn("hämtade: 10 filer", first.stdout)
        self.assertEqual(len(self.files("staging/demo/incoming")), 10)

        shutil.rmtree(self.path("staging/demo/incoming"))
        again = self.fetch("--quiet-minutes", "0", "--apply")
        self.assertIn("hämtade: 0 filer", again.stdout)
        self.assertIn("redan hämtade: 10", again.stdout)

        self.share("01 Rudolph.m4a", 9, artist="Chris Isaak", album="Chris Isaak Christmas",
                   title="Rudolph", tracknumber=1)
        replaced = self.fetch("--quiet-minutes", "0", "--apply")
        self.assertIn("hämtade: 1 filer", replaced.stdout)

    def test_the_first_real_upload(self):
        """An album to complete, a new album, and a song under another title."""
        self.christmas_library()
        self.christmas_upload()
        share_before = self.files("share")
        self.fetch("--quiet-minutes", "0", "--apply")

        dry = self.run_import()
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertIn("KOMPLETTERAR Chris Isaak — Chris Isaak Christmas", dry.stdout)
        self.assertIn("NYTT ALBUM Franska Trion — Våra Mest Älskade Julsånger: 5 spår", dry.stdout)
        self.assertIn("LÖST Jethro Tull — First Snow In Brooklyn", dry.stdout)
        self.assertIn("LIKNAR", dry.stdout)
        self.assertIn("TORRKÖRNING", dry.stdout)
        self.assertEqual(len(self.files("staging/demo/incoming")), 10)
        self.assertEqual(self.db("SELECT COUNT(*) FROM items"), [(2,)])

        run = self.run_import("--apply")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn(
            "inkorg demo: 10 importerade (5 i 1 nya album, 4 i 1 befintliga, 1 lösa),"
            " 0 fanns redan, 0 uppgraderade, 0 väntar på dig, 1 liknar spår som redan finns",
            run.stdout,
        )

        isaak = self.db(
            "SELECT track, title, album, year, album_id, path FROM items"
            " WHERE albumartist = 'Chris Isaak' ORDER BY track"
        )
        self.assertEqual([r[0] for r in isaak], [1, 2, 3, 4, 6])
        self.assertEqual({r[2] for r in isaak}, {"Chris Isaak Christmas"})
        self.assertEqual({r[3] for r in isaak}, {2004})
        self.assertEqual(len({r[4] for r in isaak}), 1)
        self.assertEqual(self.db("SELECT COUNT(*) FROM albums WHERE albumartist = 'Chris Isaak'"), [(1,)])
        folder = self.path("musik/Chris Isaak/Chris Isaak Christmas (2004)")
        self.assertEqual(
            sorted(os.listdir(folder)),
            ["01 - Rudolph.m4a", "02 - Have Yourself.m4a",
             "03 - Santa Claus Is Coming To Town.mp3", "04 - Washington Square.m4a",
             "06 - The Christmas Song.mp3"],
        )
        joined = mutagen.File(os.path.join(folder, "06 - The Christmas Song.mp3"), easy=True)
        self.assertEqual(joined["albumartist"], ["Chris Isaak"])
        self.assertEqual(joined["date"][0][:4], "2004")

        trion = self.db("SELECT COUNT(*), COUNT(DISTINCT album_id) FROM items WHERE albumartist = 'Franska Trion'")
        self.assertEqual(trion, [(5, 1)])
        self.assertEqual(
            self.db("SELECT value FROM album_attributes WHERE key = 'inbox_key'")[0][0],
            "franskatrion/våramestälskadejulsånger",
        )
        self.assertEqual(self.db("SELECT COUNT(*) FROM items WHERE title = 'First Snow In Brooklyn'"), [(1,)])
        self.assertEqual(self.db("SELECT COUNT(*) FROM items"), [(12,)])

        self.assertEqual(self.files("staging"), [])
        self.assertEqual(self.files("share"), share_before)
        with open(self.path("config/inbox/manifest.tsv")) as fh:
            self.assertEqual(len(fh.readlines()), 11)

        self.share("05 Blue Christmas.m4a", 12, artist="Franska Trion",
                   album="Våra Mest Älskade Julsånger", title="Blå Jul", tracknumber=6)
        self.fetch("--quiet-minutes", "0", "--apply")
        later = self.run_import("--apply")
        self.assertIn("1 i 1 befintliga", later.stdout)
        self.assertEqual(
            self.db("SELECT COUNT(*), COUNT(DISTINCT album_id) FROM items WHERE albumartist = 'Franska Trion'"),
            [(6, 1)],
        )

    def test_duplicates_upgrades_and_what_is_held(self):
        self.christmas_library()
        self.seed("01 Song U.mp3", 13, artist="Artist U", albumartist="Artist U",
                  album="Album U", title="Song U", tracknumber=1)
        self.seed("02 Song V.mp3", 14, artist="Artist U", albumartist="Artist U",
                  album="Album U", title="Song V", tracknumber=2)
        self.import_seed()

        self.share("03 Santa again.m4a", 5, artist="Chris Isaak", album="Chris Isaak Christmas",
                   title="Santa Claus Is Comin' To Town", tracknumber=3)
        self.share("03 Other.m4a", 20, artist="Chris Isaak", albumartist="Chris Isaak",
                   album="Chris Isaak Christmas", title="Something Else", tracknumber=3)
        self.share("Song U.flac", 13, artist="Artist U", album="Album U", title="Song U", tracknumber=1)
        self.share("Song V.flac", 14, artist="Artist U", album="Hits", title="Song V")
        self.share("Song V again.m4a", 14, artist="Artist U", album="Hits 2", title="Song V")
        self.share("untagged.mp3", 3)
        self.share("book.mp3", 4, artist="Reader", title="Kapitel 1", album="Boken", genre="Ljudbok")
        self.share("old.wav", 2)
        self.fetch("--quiet-minutes", "0", "--apply")

        run = self.run_import("--apply")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn(
            "inkorg demo: 0 importerade (0 i 0 nya album, 0 i 0 befintliga, 0 lösa),"
            " 2 fanns redan, 2 uppgraderade, 4 väntar på dig",
            run.stdout,
        )
        self.assertEqual(
            self.files("staging/demo/held"),
            ["Saknas till listor/03 Other.m4a", "Saknas till listor/book.mp3",
             "Saknas till listor/old.wav", "Saknas till listor/untagged.mp3"],
        )
        self.assertEqual(self.files("staging/demo/incoming"), [])
        self.assertEqual(run.stdout.count("VÄNTAR"), 4)

        upgraded = self.db("SELECT title, format, path FROM items WHERE artist = 'Artist U' ORDER BY title")
        self.assertEqual([(t, f) for t, f, _ in upgraded], [("Song U", "FLAC"), ("Song V", "FLAC")])
        folder = self.path("musik/Artist U/Album U")
        self.assertEqual(sorted(os.listdir(folder)), ["01 - Song U.flac", "02 - Song V.flac"])
        self.assertEqual(mutagen.File(os.path.join(folder, "02 - Song V.flac"), easy=True)["album"], ["Album U"])
        self.assertEqual(self.db("SELECT COUNT(*) FROM items"), [(4,)])
        with open(self.path("config/upgrades.tsv")) as fh:
            self.assertEqual(len(fh.readlines()), 3)


if __name__ == "__main__":
    unittest.main()
