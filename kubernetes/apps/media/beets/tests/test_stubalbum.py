"""End-to-end tests for the stubalbum plugin against a real beets library.

    uv run --with beets==2.12.0 --with mutagen \
        python -m unittest discover -s kubernetes/apps/media/beets/tests -v

Needs ffmpeg. MusicBrainz is never contacted: no metadata plugin is loaded, so
every import falls back to the tags the files came with.
"""

import importlib.util
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from test_inbox import BEET, SCRIPTS, audio

CONFIG = """\
directory: {root}/musik
library: {root}/config/library.db
pluginpath: {root}/beetsplug
plugins: stubalbum
import:
  write: yes
  copy: yes
  move: no
  incremental: no
  resume: no
  quiet_fallback: asis
  duplicate_action: {action}
  log: {root}/config/import.log
paths:
  default: $albumartist/$album%aunique{{}}/$track - $title
"""


def plugin_module():
    spec = importlib.util.spec_from_file_location(
        "stubalbum", os.path.join(SCRIPTS, "stubalbum.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@unittest.skipUnless(importlib.util.find_spec("beets"), "needs beets")
class RuleTest(unittest.TestCase):
    def test_a_beets_without_the_hook_is_reported(self):
        plugin = plugin_module().StubAlbumPlugin()
        with self.assertLogs("beets.stubalbum", level="WARNING") as logs:
            plugin.attach(object())
        self.assertIn("kunde inte kopplas in", logs.records[0].getMessage())

    def test_lossless_only_beats_lossy_only(self):
        rule = plugin_module().lossless_over_lossy
        self.assertTrue(rule({"MP3"}, {"FLAC"}))
        self.assertTrue(rule({"MP3", "AAC"}, {"FLAC"}))
        self.assertTrue(rule({"AAC"}, {"ALAC"}))
        self.assertFalse(rule({"MP3", "FLAC"}, {"FLAC"}))
        self.assertFalse(rule({"FLAC"}, {"FLAC"}))
        self.assertFalse(rule({"MP3"}, {"MP3"}))
        self.assertFalse(rule({"MP3"}, {"FLAC", "MP3"}))
        self.assertFalse(rule(set(), {"FLAC"}))
        self.assertFalse(rule({"MP3"}, set()))

    def test_half_is_the_line(self):
        rule = plugin_module().only_loose_tracks
        self.assertTrue(rule(1, 11))
        self.assertTrue(rule(5, 11))
        self.assertTrue(rule(5, 10))
        self.assertFalse(rule(6, 11))
        self.assertFalse(rule(11, 11))
        self.assertFalse(rule(12, 19))
        self.assertFalse(rule(0, 0))


@unittest.skipUnless(shutil.which("ffmpeg") and os.path.exists(BEET), "needs ffmpeg and beets")
class StubAlbumTest(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="stubalbum-test-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        for d in ("config", "musik", "beetsplug", "in"):
            os.makedirs(os.path.join(self.root, d))
        shutil.copy(os.path.join(SCRIPTS, "stubalbum.py"), self.path("beetsplug"))
        for name, action in (("config.yaml", "skip"), ("keep.yaml", "keep")):
            with open(self.path("config", name), "w") as fh:
                fh.write(CONFIG.format(root=self.root, action=action))
        self.env = dict(os.environ, BEETSDIR=self.path("config"), HOME=self.path("config"))
        self.env.pop("BEETS_STUBALBUM", None)

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def folder(self, name, tracks, ext=".flac", album="Rumours"):
        for n in tracks:
            audio(self.path("in", name, f"{n:02d} Song {n}{ext}"), 1,
                  artist="Fleetwood Mac", albumartist="Fleetwood Mac", album=album,
                  title=f"Song {n}", tracknumber=n)
        return self.path("in", name)

    def already_there(self, name, tracks, ext=".mp3"):
        """Put tracks in the library the way an earlier import left them."""
        run = subprocess.run(
            [BEET, "-c", self.path("config", "keep.yaml"), "import", "-q",
             self.folder(name, tracks, ext)],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def nightly(self, folder, switch="1"):
        env = dict(self.env)
        if switch is not None:
            env["BEETS_STUBALBUM"] = switch
        run = subprocess.run(
            [BEET, "import", "-q", folder], env=env, capture_output=True, text=True,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run.stdout + run.stderr

    def count(self, table):
        con = sqlite3.connect(self.path("config/library.db"))
        try:
            return con.execute(f"select count(*) from {table}").fetchone()[0]
        finally:
            con.close()

    def formats(self):
        con = sqlite3.connect(self.path("config/library.db"))
        try:
            return dict(con.execute("select format, count(*) from items group by 1").fetchall())
        finally:
            con.close()

    def test_one_chart_track_does_not_keep_the_album_out(self):
        self.already_there("chart", [4])
        out = self.nightly(self.folder("album", range(1, 12)))
        self.assertIn("stubalbum: hela albumet tas in", out)
        self.assertIn("(11 spår, biblioteket har 1)", out)
        self.assertEqual(self.formats(), {"MP3": 1, "FLAC": 11})
        self.assertEqual(self.count("albums"), 2)

    def test_the_chart_track_is_left_alone(self):
        self.already_there("chart", [4])
        con = sqlite3.connect(self.path("config/library.db"))
        before = con.execute("select id, path from items").fetchall()
        con.close()
        self.nightly(self.folder("album", range(1, 12)))
        con = sqlite3.connect(self.path("config/library.db"))
        after = con.execute("select id, path from items where format = 'MP3'").fetchall()
        con.close()
        self.assertEqual(before, after)
        on_disk = os.path.join(os.fsencode(self.path("musik")), bytes(after[0][1]))
        self.assertTrue(os.path.exists(on_disk), on_disk)

    def test_a_whole_album_still_keeps_a_second_copy_out(self):
        self.already_there("first", range(1, 12), ".flac")
        out = self.nightly(self.folder("second", range(1, 12)))
        self.assertIn("stubalbum: finns redan", out)
        self.assertEqual(self.count("items"), 11)
        self.assertEqual(self.count("albums"), 1)

    def test_more_than_half_counts_as_having_it(self):
        self.already_there("most", range(1, 7), ".flac")
        out = self.nightly(self.folder("album", range(1, 12)))
        self.assertIn("stubalbum: finns redan", out)
        self.assertEqual(self.count("items"), 6)

    def test_a_lossless_album_comes_in_beside_the_lossy_one(self):
        self.already_there("mp3", range(1, 12))
        out = self.nightly(self.folder("flac", range(1, 12)))
        self.assertIn("stubalbum: förlustfri kopia tas in", out)
        self.assertIn("(11 spår, biblioteket har 11 i MP3)", out)
        self.assertEqual(self.formats(), {"MP3": 11, "FLAC": 11})
        self.assertEqual(self.count("albums"), 2)

    def test_a_shorter_lossless_edition_comes_in_too(self):
        self.already_there("deluxe", range(1, 20))
        out = self.nightly(self.folder("standard", range(1, 13)))
        self.assertIn("(12 spår, biblioteket har 19 i MP3)", out)
        self.assertEqual(self.formats(), {"MP3": 19, "FLAC": 12})

    def test_a_lossy_album_does_not_come_in_beside_a_lossy_one(self):
        self.already_there("mp3", range(1, 12))
        out = self.nightly(self.folder("m4a", range(1, 12), ".m4a"))
        self.assertIn("stubalbum: finns redan", out)
        self.assertEqual(self.formats(), {"MP3": 11})

    def test_a_second_lossless_copy_stays_out_once_one_is_in(self):
        self.already_there("mp3", range(1, 12))
        self.nightly(self.folder("flac", range(1, 12)))
        out = self.nightly(self.folder("flac-again", range(1, 12)))
        self.assertIn("(11 spår, biblioteket har 22)", out)
        self.assertEqual(self.formats(), {"MP3": 11, "FLAC": 11})

    def test_loose_tracks_in_several_albums_are_counted_together(self):
        self.already_there("a", [1, 2])
        self.already_there("b", [3, 4])
        self.assertEqual(self.count("albums"), 2)
        out = self.nightly(self.folder("album", range(1, 12)))
        self.assertIn("(11 spår, biblioteket har 4)", out)
        self.assertEqual(self.count("items"), 15)

        self.already_there("c", [5, 6], ".flac")
        out = self.nightly(self.folder("again", range(1, 12)))
        self.assertIn("stubalbum: finns redan", out)
        self.assertEqual(self.count("items"), 17)

    def test_a_second_edition_stays_out_once_the_first_is_in(self):
        self.already_there("chart", [4])
        self.nightly(self.folder("japan", range(1, 12)))
        out = self.nightly(self.folder("remaster", range(1, 12)))
        self.assertIn("(11 spår, biblioteket har 12)", out)
        self.assertEqual(self.count("items"), 12)

    def test_another_album_is_not_a_duplicate_at_all(self):
        self.already_there("chart", [4])
        out = self.nightly(self.folder("tusk", range(1, 12), album="Tusk"))
        self.assertNotIn("stubalbum:", out)
        self.assertEqual(self.count("items"), 12)

    def test_without_the_switch_nothing_changes(self):
        self.already_there("chart", [4])
        out = self.nightly(self.folder("album", range(1, 12)), switch=None)
        self.assertNotIn("stubalbum:", out)
        self.assertEqual(self.count("items"), 1)

    def test_other_duplicate_actions_are_not_overridden(self):
        self.already_there("first", range(1, 12), ".flac")
        env = dict(self.env, BEETS_STUBALBUM="1")
        run = subprocess.run(
            [BEET, "-c", self.path("config", "keep.yaml"), "import", "-q",
             self.folder("second", range(1, 12))],
            env=env, capture_output=True, text=True,
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertNotIn("stubalbum:", run.stdout + run.stderr)
        self.assertEqual(self.count("items"), 22)


if __name__ == "__main__":
    unittest.main()
