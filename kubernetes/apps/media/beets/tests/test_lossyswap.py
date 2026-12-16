"""Tests for tools/lossyswap.py: the pairing, the SQL it writes, and the file retirement.

    uv run --with beets==2.12.0 --with mutagen \
        python -m unittest discover -s kubernetes/apps/media/beets/tests -v

The SQL is run through the sqlite3 command line tool, as it is in the Navidrome
pod. The retirement test needs ffmpeg and beets.
"""

import fcntl
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from test_inbox import BEET, audio

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.join(HERE, "..", "tools", "lossyswap.py")

spec = importlib.util.spec_from_file_location("lossyswap", TOOL)
lossyswap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(lossyswap)

SCHEMA = """
create table user (id text primary key, user_name text);
create table media_file (id text primary key, path text, title text, album text, album_id text,
    album_artist text, artist text, disc_number integer, track_number integer, duration real,
    suffix text, codec text, bit_rate integer, size integer, missing integer default 0, created_at text);
create table playlist (id text primary key, name text, owner_id text, song_count integer,
    duration real default 0, size integer default 0, updated_at text);
create table playlist_tracks (id integer not null, playlist_id text not null, media_file_id text not null);
create unique index playlist_tracks_pos on playlist_tracks (playlist_id, id);
create table annotation (user_id text not null, item_id text not null, item_type text not null,
    play_count integer default 0, play_date datetime, rating integer default 0,
    starred bool default false not null, starred_at datetime, rated_at datetime,
    unique (user_id, item_id, item_type));
create table bookmark (user_id text not null, item_id text not null, item_type text not null,
    unique (user_id, item_id, item_type));
create table scrobbles (id integer primary key, media_file_id text not null, user_id text not null,
    submission_time integer not null);
create table playqueue (id text, user_id text, items text);
create table media_file_artists (media_file_id text, artist_id text);
create table media_file_tags (media_file_id text, tag_id text);
"""

OLD, NEW = "2026-10-22 08:00:00.000000000+00:00", "2026-12-17 06:30:00.000000000+00:00"


def track(tid, artist, album, album_id, n, title, seconds, suffix, created=OLD, **more):
    codec = {"mp3": "MP3", "m4a": "AAC", "flac": ""}[suffix]
    row = dict(id=tid, path=f"{artist}/{album} [{album_id}]/{n:02d} - {title}.{suffix}", title=title,
               album=album, album_id=album_id, album_artist=artist, artist=artist, disc_number=1,
               track_number=n, duration=seconds, suffix=suffix, codec=codec,
               bit_rate=320 if suffix != "flac" else 950, size=int(seconds * 1000), missing=0,
               created_at=created)
    row.update(more)
    return row


TRACKS = [
    # One chart track, then the whole album in FLAC.
    track("o_dreams", "Fleetwood Mac", "Rumours", "stub", 4, "Dreams", 257.0, "mp3"),
    track("o_remix", "Fleetwood Mac", "Rumours", "stub2", 1, "Dreams (Remix)", 301.0, "mp3"),
    track("o_long", "Fleetwood Mac", "Rumours", "stub3", 1, "Go Your Own Way", 231.0, "mp3"),
    track("n_dreams", "Fleetwood Mac", "Rumours", "full", 2, "Dreams", 257.6, "flac", NEW),
    track("n_goyour", "Fleetwood Mac", "Rumours", "full", 5, "Go Your Own Way", 218.0, "flac", NEW),
    track("n_loose", "Fleetwood Mac", "Rumours", "flacstub", 1, "Dreams", 257.5, "flac", OLD),
    # A compilation in MP3 and the same one in FLAC; one title differs, one track has no twin.
    track("o_a", "Various Artists", "Now 3", "now_mp3", 1, "Song A", 200.0, "mp3"),
    track("o_b", "Various Artists", "Now 3", "now_mp3", 2, "Song B (Radio Edit)", 180.0, "mp3"),
    track("o_only", "Various Artists", "Now 3", "now_mp3", 3, "Only on the MP3", 150.0, "mp3"),
    track("n_a", "Various Artists", "Now 3", "now_flac", 1, "Song A", 200.4, "flac", NEW),
    track("n_b", "Various Artists", "Now 3", "now_flac", 2, "Song B", 181.0, "flac", NEW),
    # An album the library held complete in AAC.
    track("o_g1", "Smash Into Pieces", "Ghost Code", "gc_aac", 1, "Ghost Code", 190.0, "m4a"),
    track("o_g2", "Smash Into Pieces", "Ghost Code", "gc_aac", 2, "Flow", 185.0, "m4a"),
    track("n_g1", "Smash Into Pieces", "Ghost Code", "gc_flac", 1, "Ghost Code", 190.2, "flac", NEW),
    track("n_g2", "Smash Into Pieces", "Ghost Code", "gc_flac", 2, "Flow", 185.1, "flac", NEW),
    # Albums whose names are symbols must not be confused with each other.
    track("o_div", "Ed Sheeran", "÷", "div", 1, "Perfect", 263.0, "mp3"),
    track("n_mul", "Ed Sheeran", "×", "mul", 1, "Perfect", 263.0, "flac", NEW),
    # Mixed long ago: outside --since.
    track("o_old", "Kent", "Isola", "isola_mp3", 1, "747", 467.0, "mp3"),
    track("n_old", "Kent", "Isola", "isola_flac", 1, "747", 467.0, "flac", OLD),
    track("other", "Kent", "Hagnesta Hill", "hh", 1, "Kungen är död", 240.0, "mp3"),
    # Two series that differ only in the case of the name, with nothing in common.
    track("o_uk", "Various Artists", "Now That’s What I Call Music! 63", "uk", 1, "Put Your Records On", 215.0, "mp3"),
    track("n_us", "Various Artists", "NOW That’s What I Call Music! 63", "us", 1, "Feel It Still", 163.0, "flac", NEW),
    # The same name, a lossless arrival, and still nothing in common.
    track("o_gh", "Kent", "Greatest Hits", "gh_mp3", 1, "Dom andra", 228.0, "mp3"),
    track("n_gh", "Kent", "Greatest Hits", "gh_flac", 1, "Kärleken väntar", 233.0, "flac", NEW),
    # Two compilations of the same name with a single hit in common.
    *[track(f"o_c{n}", "Various Artists", "Absolute Hits", "abs_mp3", n, f"Lossy {n}", 200.0 + n, "mp3")
      for n in (1, 2, 3)],
    track("o_chit", "Various Artists", "Absolute Hits", "abs_mp3", 4, "The Hit", 210.0, "mp3"),
    *[track(f"n_c{n}", "Various Artists", "Absolute Hits", "abs_flac", n, f"Lossless {n}", 300.0 + n, "flac", NEW)
      for n in (1, 2, 3)],
    track("n_chit", "Various Artists", "Absolute Hits", "abs_flac", 4, "The Hit", 210.0, "flac", NEW),
    # A chart track whose album name differs from the album's only in case.
    track("o_case", "James Bay", "Chaos And The Calm", "cc_stub", 1, "Hold Back the River", 239.0, "mp3"),
    track("n_case", "James Bay", "Chaos and the Calm", "cc_full", 2, "Hold Back the River", 239.3, "flac", NEW),
    track("n_case2", "James Bay", "Chaos and the Calm", "cc_full", 3, "Let It Go", 261.0, "flac", NEW),
]

EXPECTED = {"o_dreams": "n_dreams", "o_a": "n_a", "o_b": "n_b", "o_g1": "n_g1", "o_g2": "n_g2",
            "o_case": "n_case"}


def library(path):
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.executemany("insert into user values (?, ?)", [("u1", "solen"), ("u2", "susanna")])
    cols = list(TRACKS[0])
    con.executemany(f"insert into media_file ({', '.join(cols)}) values ({', '.join('?' * len(cols))})",
                    [[t[c] for c in cols] for t in TRACKS])
    con.executemany("insert into playlist (id, name, owner_id, song_count, updated_at) values (?, ?, ?, ?, ?)",
                    [("p1", "Riktigt bra låtar", "u1", 3, OLD), ("p2", "Happy", "u2", 2, OLD),
                     ("p3", "Orörd", "u2", 1, OLD)])
    con.executemany("insert into playlist_tracks values (?, ?, ?)", [
        (1, "p1", "o_dreams"), (2, "p1", "other"), (3, "p1", "o_b"),
        (1, "p2", "o_a"), (2, "p2", "n_a"),
        (1, "p3", "o_only"),
    ])
    con.executemany(
        "insert into annotation (user_id, item_id, item_type, play_count, play_date, rating, starred, starred_at)"
        " values (?, ?, ?, ?, ?, ?, ?, ?)", [
            ("u1", "o_dreams", "media_file", 3, "2026-11-01 10:00:00+00:00", 4, 1, "2026-11-01 10:00:00+00:00"),
            ("u1", "n_dreams", "media_file", 2, "2026-12-17 07:00:00+00:00", 0, 0, None),
            ("u2", "o_dreams", "media_file", 1, "2026-10-30 09:00:00+00:00", 0, 0, None),
            ("u1", "other", "media_file", 9, "2026-12-01 09:00:00+00:00", 0, 0, None),
            ("u1", "gc_aac", "album", 5, "2026-11-20 09:00:00+00:00", 0, 1, "2026-11-20 09:00:00+00:00"),
            ("u1", "now_mp3", "album", 7, "2026-11-21 09:00:00+00:00", 0, 0, None),
        ])
    con.executemany("insert into scrobbles (media_file_id, user_id, submission_time) values (?, ?, ?)",
                    [("o_dreams", "u1", 1), ("o_dreams", "u1", 2), ("other", "u1", 3)])
    con.execute("insert into bookmark values ('u1', 'o_a', 'media_file')")
    con.execute("insert into playqueue values ('q', 'u1', 'other,o_b,n_dreams')")
    con.executemany("insert into media_file_artists values (?, 'artist')", [(t["id"],) for t in TRACKS])
    con.executemany("insert into media_file_tags values (?, 'tag')", [(t["id"],) for t in TRACKS])
    con.commit()
    con.close()


@unittest.skipUnless(shutil.which("sqlite3"), "needs the sqlite3 command line tool")
class SwapTest(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="lossyswap-test-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.db = os.path.join(self.root, "navidrome.db")
        library(self.db)
        self.out = os.path.join(self.root, "out")
        self.tool("plan", "--db", self.db, "--out", self.out, "--since", "2026-12-16")
        with open(os.path.join(self.out, "plan.json"), encoding="utf-8") as fh:
            self.plan = json.load(fh)

    def tool(self, *args, ok=True):
        run = subprocess.run([sys.executable, TOOL, *args], capture_output=True, text=True)
        if ok:
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return run

    def sql(self, name):
        with open(os.path.join(self.out, name), encoding="utf-8") as fh:
            return subprocess.run(["sqlite3", "-bail", self.db], stdin=fh, capture_output=True, text=True)

    def q(self, statement, *params):
        con = sqlite3.connect(self.db)
        try:
            return con.execute(statement, params).fetchall()
        finally:
            con.close()

    def test_each_lossy_track_gets_its_lossless_twin_and_nothing_else_does(self):
        self.assertEqual({p["old"]["id"]: p["new"]["id"] for p in self.plan["pairs"]}, EXPECTED)
        self.assertEqual(sorted(t["id"] for t in self.plan["unpaired"]), ["o_long", "o_only", "o_remix"])
        self.assertEqual(self.plan["stranger_groups"], 3)
        how = {p["old"]["id"]: p["how"] for p in self.plan["pairs"]}
        self.assertEqual(how["o_b"], "plats")
        self.assertEqual(how["o_dreams"], "titel")

    def test_the_album_copy_is_preferred_over_another_loose_track(self):
        self.assertEqual(EXPECTED["o_dreams"], "n_dreams")
        self.assertNotIn("n_loose", {p["old"]["id"] for p in self.plan["pairs"]})

    def test_since_leaves_older_mixed_albums_and_all_takes_them(self):
        self.assertEqual(self.plan["waiting_groups"], 1)
        everything = os.path.join(self.root, "all")
        self.tool("plan", "--db", self.db, "--out", everything, "--all")
        with open(os.path.join(everything, "plan.json"), encoding="utf-8") as fh:
            pairs = {p["old"]["id"]: p["new"]["id"] for p in json.load(fh)["pairs"]}
        self.assertEqual(pairs, dict(EXPECTED, o_old="n_old"))

    def test_only_an_album_that_empties_hands_its_play_count_over(self):
        self.assertEqual(self.plan["album_swap"], {"gc_aac": "gc_flac", "stub": "full", "cc_stub": "cc_full"})
        self.assertNotIn("now_mp3", self.plan["album_swap"])

    def test_the_report_names_every_playlist_entry(self):
        with open(os.path.join(self.out, "rapport.txt"), encoding="utf-8") as fh:
            text = fh.read()
        self.assertIn("Spellisteposter som flyttas:      3 i 2 listor", text)
        self.assertIn("Riktigt bra låtar (solen) #1: Fleetwood Mac – Dreams", text)
        self.assertIn("Happy (susanna) #1: Various Artists – Song A", text)
        self.assertIn("den blir dubbel", text)
        self.assertIn("'Song B (Radio Edit)' → 'Song B'", text)
        self.assertIn("Various Artists – Now 3 #3: Only on the MP3", text)

    def leave(self, *lines):
        listed = os.path.join(self.root, "lamnas.txt")
        with open(listed, "w", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
        self.out = os.path.join(self.root, "left")
        self.tool("plan", "--db", self.db, "--out", self.out, "--since", "2026-12-16", "--leave", listed)
        with open(os.path.join(self.out, "plan.json"), encoding="utf-8") as fh:
            plan = json.load(fh)
        with open(os.path.join(self.out, "rapport.txt"), encoding="utf-8") as fh:
            return plan, fh.read()

    def test_a_track_the_owner_points_out_is_left_alone(self):
        dreams = next(t["path"] for t in TRACKS if t["id"] == "o_dreams")
        plan, text = self.leave("# en kommentar", "", f"{dreams}\tmono i stereoförpackning")
        self.assertEqual({p["old"]["id"]: p["new"]["id"] for p in plan["pairs"]},
                         {old: new for old, new in EXPECTED.items() if old != "o_dreams"})
        self.assertEqual([(p["old"]["id"], p["new"]["id"], p["why"]) for p in plan["left"]],
                         [("o_dreams", "n_dreams", "mono i stereoförpackning")])
        self.assertNotIn("o_dreams", {e["old"] for e in plan["entries"]})
        self.assertNotIn("stub", plan["album_swap"])
        self.assertIn("Undantagna enligt listan (kvar):  1", text)
        self.assertIn("Fleetwood Mac – Rumours #4: Dreams  [mp3 320 kbps, flac 950 kbps]: mono i stereoförpackning", text)
        self.assertNotIn(f"bort: {dreams}", text)

    def test_a_left_track_keeps_its_playlist_entry_plays_and_row(self):
        dreams = next(t["path"] for t in TRACKS if t["id"] == "o_dreams")
        self.leave(f"{dreams}\tannan inspelning")
        run = self.sql("byt.sql")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.q("select id, media_file_id from playlist_tracks where playlist_id = 'p1' order by id"),
                         [(1, "o_dreams"), (2, "other"), (3, "n_b")])
        self.assertEqual(self.q("select play_count from annotation where user_id = 'u1' and item_id = 'o_dreams'"), [(3,)])
        self.assertEqual(self.q("select play_count from annotation where user_id = 'u1' and item_id = 'n_dreams'"), [(2,)])
        con = sqlite3.connect(self.db)
        con.execute("update media_file set missing = 1 where id like 'o\\_%' escape '\\'")
        con.commit()
        con.close()
        run = self.sql("rensa.sql")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.q("select count(*) from media_file where id = 'o_dreams'"), [(1,)])
        self.assertEqual(self.q("select count(*) from media_file where id = 'o_a'"), [(0,)])

    def test_a_listed_track_that_pairs_with_nothing_is_called_out(self):
        plan, text = self.leave("Ingen/Sådan/01 - Fil.mp3\tfinns inte")
        self.assertEqual({p["old"]["id"]: p["new"]["id"] for p in plan["pairs"]}, EXPECTED)
        self.assertEqual(plan["left"], [])
        self.assertIn("1 rader i listan matchade inget par", text)
        self.assertIn("Ingen/Sådan/01 - Fil.mp3", text)

    def test_playlists_keep_their_order_and_point_at_the_new_tracks(self):
        run = self.sql("byt.sql")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.q("select id, media_file_id from playlist_tracks where playlist_id = 'p1' order by id"),
                         [(1, "n_dreams"), (2, "other"), (3, "n_b")])
        self.assertEqual(self.q("select id, media_file_id from playlist_tracks where playlist_id = 'p2' order by id"),
                         [(1, "n_a"), (2, "n_a")])
        self.assertEqual(self.q("select media_file_id from playlist_tracks where playlist_id = 'p3'"), [("o_only",)])
        duration, size, updated = self.q("select duration, size, updated_at from playlist where id = 'p1'")[0]
        self.assertAlmostEqual(duration, 257.6 + 240.0 + 181.0, places=3)
        self.assertEqual(size, 257600 + 240000 + 181000)
        self.assertGreater(updated, OLD)
        self.assertEqual(len(updated), len(OLD))
        self.assertTrue(updated.endswith("+00:00"))
        self.assertEqual(self.q("select updated_at from playlist where id = 'p3'"), [(OLD,)])

    def test_plays_stars_and_ratings_are_added_to_what_the_new_track_has(self):
        self.assertEqual(self.sql("byt.sql").returncode, 0)
        self.assertEqual(
            self.q("select play_count, play_date, rating, starred, starred_at from annotation"
                   " where user_id = 'u1' and item_id = 'n_dreams'"),
            [(5, "2026-12-17 07:00:00+00:00", 4, 1, "2026-11-01 10:00:00+00:00")])
        self.assertEqual(self.q("select play_count, starred from annotation where user_id = 'u2' and item_id = 'n_dreams'"),
                         [(1, 0)])
        self.assertEqual(self.q("select count(*) from annotation where item_id = 'o_dreams'"), [(0,)])
        self.assertEqual(self.q("select play_count from annotation where item_id = 'other'"), [(9,)])

    def test_album_plays_follow_only_the_album_that_empties(self):
        self.assertEqual(self.sql("byt.sql").returncode, 0)
        self.assertEqual(self.q("select play_count, starred from annotation where item_type = 'album' and item_id = 'gc_flac'"),
                         [(5, 1)])
        self.assertEqual(self.q("select count(*) from annotation where item_id = 'gc_aac'"), [(0,)])
        self.assertEqual(self.q("select play_count from annotation where item_id = 'now_mp3'"), [(7,)])

    def test_history_bookmarks_and_the_play_queue_follow(self):
        self.assertEqual(self.sql("byt.sql").returncode, 0)
        self.assertEqual(self.q("select media_file_id, count(*) from scrobbles group by 1 order by 1"),
                         [("n_dreams", 2), ("other", 1)])
        self.assertEqual(self.q("select item_id from bookmark"), [("n_a",)])
        self.assertEqual(self.q("select items from playqueue"), [("other,n_b,n_dreams",)])

    def test_a_library_that_changed_since_the_plan_is_left_alone(self):
        con = sqlite3.connect(self.db)
        con.execute("update media_file set path = 'moved/elsewhere.flac' where id = 'n_b'")
        con.commit()
        con.close()
        before = self.q("select * from playlist_tracks order by playlist_id, id")
        run = self.sql("byt.sql")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("CHECK constraint failed", run.stderr)
        self.assertEqual(self.q("select * from playlist_tracks order by playlist_id, id"), before)
        self.assertEqual(self.q("select play_count from annotation where user_id = 'u1' and item_id = 'n_dreams'"), [(2,)])

    def test_old_rows_go_only_after_the_scanner_has_marked_them_missing(self):
        self.assertEqual(self.sql("byt.sql").returncode, 0)
        early = self.sql("rensa.sql")
        self.assertNotEqual(early.returncode, 0)
        self.assertEqual(self.q("select count(*) from media_file"), [(len(TRACKS),)])
        con = sqlite3.connect(self.db)
        con.executemany("update media_file set missing = 1 where id = ?", [(o,) for o in EXPECTED])
        con.commit()
        con.close()
        run = self.sql("rensa.sql")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        left = {r[0] for r in self.q("select id from media_file")}
        self.assertEqual(left, {t["id"] for t in TRACKS} - set(EXPECTED))
        self.assertEqual(self.q("select count(*) from media_file_artists"), [(len(TRACKS) - len(EXPECTED),)])
        self.assertEqual(self.q("select count(*) from media_file_tags"), [(len(TRACKS) - len(EXPECTED),)])

    def test_old_rows_stay_while_a_playlist_still_points_at_one(self):
        con = sqlite3.connect(self.db)
        con.executemany("update media_file set missing = 1 where id = ?", [(o,) for o in EXPECTED])
        con.commit()
        con.close()
        self.assertNotEqual(self.sql("rensa.sql").returncode, 0)
        self.assertEqual(self.q("select count(*) from media_file"), [(len(TRACKS),)])

    def test_verify_tells_before_from_after(self):
        plan = os.path.join(self.out, "plan.json")
        before = self.tool("verify", "--db", self.db, "--plan", plan, ok=False)
        self.assertEqual(before.returncode, 1)
        self.assertIn("pekar kvar på gamla spår", before.stdout)
        self.assertEqual(self.sql("byt.sql").returncode, 0)
        after = self.tool("verify", "--db", self.db, "--plan", plan)
        self.assertIn("3 spellisteposter kontrollerade", after.stdout)
        self.assertTrue(after.stdout.rstrip().endswith("OK"))


class PairingTest(unittest.TestCase):
    def one(self, **more):
        return dict(dict(title="Song", duration=200.0, track_number=1, disc_number=1, album_id="a"), **more)

    def test_length_decides_between_versions(self):
        old = [self.one(title="Song")]
        self.assertEqual(lossyswap.pair_group(old, [self.one(duration=203.0)])[0][1], "titel")
        self.assertEqual(lossyswap.pair_group(old, [self.one(duration=203.5)]), {})
        self.assertEqual(lossyswap.pair_group(old, [self.one(title="Song (Live)", track_number=7)]), {})

    def test_apostrophes_and_case_do_not_matter(self):
        old = [self.one(title="Don't Stop Me Now")]
        self.assertEqual(lossyswap.pair_group(old, [self.one(title="DON’T STOP ME NOW")])[0][1], "titel")

    def test_position_needs_a_similar_title(self):
        old = [self.one(title="Song B (Radio Edit)", track_number=2)]
        self.assertEqual(lossyswap.pair_group(old, [self.one(title="Song B", track_number=2)])[0][1], "plats")
        self.assertEqual(lossyswap.pair_group(old, [self.one(title="Something Else", track_number=2)]), {})
        self.assertEqual(lossyswap.pair_group(old, [self.one(title="Song B", track_number=3)]), {})

    def test_symbols_are_not_stripped_to_nothing(self):
        self.assertNotEqual(lossyswap.norm("÷"), lossyswap.norm("×"))
        self.assertNotEqual(lossyswap.norm("+"), lossyswap.norm("="))


@unittest.skipUnless(shutil.which("ffmpeg") and os.path.exists(BEET), "needs ffmpeg and beets")
class RetireTest(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix="lossyswap-retire-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        for d in ("config", "musik", "in"):
            os.makedirs(os.path.join(self.root, d))
        with open(self.path("config/config.yaml"), "w") as fh:
            fh.write(f"directory: {self.root}/musik\nlibrary: {self.root}/config/library.db\n"
                     "import:\n  copy: yes\n  write: yes\n  incremental: no\n  resume: no\n"
                     "  quiet_fallback: asis\n  duplicate_action: keep\n"
                     "paths:\n  default: $albumartist/$album%aunique{}/$track - $title\nplugins: []\n")
        self.env = dict(os.environ, BEETSDIR=self.path("config"), HOME=self.path("config"))
        for name, ext, numbers in (("mp3", ".mp3", (1, 2, 3)), ("flac", ".flac", (1, 2))):
            for n in numbers:
                audio(self.path("in", name, f"{n:02d} Song {n}{ext}"), 1, artist="Kent", albumartist="Kent",
                      album="Isola", title=f"Song {n}", tracknumber=n)
            subprocess.run([BEET, "import", "-q", self.path("in", name)], env=self.env, check=True,
                           capture_output=True)
        self.files = self.walk("musik")
        self.mp3 = sorted(f for f in self.files if f.endswith(".mp3"))
        self.flac = sorted(f for f in self.files if f.endswith(".flac"))
        with open(os.path.join(os.path.dirname(self.path("musik", self.mp3[0])), "cover.jpg"), "w") as fh:
            fh.write("art")
        plan = {"pairs": [{"old": {"id": f"o{i}", "path": self.mp3[i]}, "new": {"id": f"n{i}", "path": self.flac[i]}}
                          for i in range(2)]}
        with open(self.path("plan.json"), "w") as fh:
            json.dump(plan, fh)

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def walk(self, sub):
        found = []
        for root, _, names in os.walk(self.path(sub)):
            found += [os.path.relpath(os.path.join(root, n), self.path(sub)) for n in names]
        return sorted(found)

    def items(self):
        con = sqlite3.connect(self.path("config/library.db"))
        try:
            return con.execute("select format, count(*) from items group by 1 order by 1").fetchall()
        finally:
            con.close()

    def retire(self, *extra):
        return subprocess.run(
            [sys.executable, TOOL, "retire", "--plan", self.path("plan.json"),
             "--library", self.path("config/library.db"), "--music", self.path("musik"),
             "--quarantine", self.path("hold"), "--lock", self.path("config/import.lock"), *extra],
            env=self.env, capture_output=True, text=True)

    def test_a_dry_run_changes_nothing(self):
        run = self.retire()
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("2 filer skulle flyttas", run.stdout)
        self.assertIn("0 fanns inte i beets", run.stdout)
        self.assertEqual(self.walk("musik"), sorted(self.files + [os.path.join(os.path.dirname(self.mp3[0]), "cover.jpg")]))
        self.assertEqual(self.items(), [("FLAC", 2), ("MP3", 3)])
        self.assertFalse(os.path.exists(self.path("hold")))

    def test_paired_files_move_out_and_the_rest_stays(self):
        run = self.retire("--apply")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(self.items(), [("FLAC", 2), ("MP3", 1)])
        kept = self.walk("musik")
        self.assertEqual([f for f in kept if f.endswith(".mp3")], [self.mp3[2]])
        self.assertEqual([f for f in kept if f.endswith(".flac")], self.flac)
        held = self.walk("hold")
        self.assertEqual([f for f in held if f.endswith(".mp3")], self.mp3[:2])
        self.assertIn("flyttat.tsv", held)
        self.assertIn(os.path.join(os.path.dirname(self.mp3[0]), "cover.jpg"), kept)

    def test_an_emptied_folder_goes_with_its_cover(self):
        with open(self.path("plan.json")) as fh:
            plan = json.load(fh)
        plan["pairs"].append({"old": {"id": "o2", "path": self.mp3[2]}, "new": {"id": "n1", "path": self.flac[1]}})
        with open(self.path("plan.json"), "w") as fh:
            json.dump(plan, fh)
        self.assertEqual(self.retire("--apply").returncode, 0)
        self.assertEqual(self.items(), [("FLAC", 2)])
        self.assertFalse(os.path.exists(os.path.dirname(self.path("musik", self.mp3[0]))))
        self.assertIn(os.path.join(os.path.dirname(self.mp3[0]), "cover.jpg"), self.walk("hold"))
        con = sqlite3.connect(self.path("config/library.db"))
        self.assertEqual(con.execute("select count(*) from albums").fetchone()[0], 1)
        con.close()

    def test_nothing_moves_while_an_import_holds_the_lock(self):
        with open(self.path("config/import.lock"), "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            run = self.retire("--apply")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("en import håller", run.stderr)
        self.assertEqual(self.items(), [("FLAC", 2), ("MP3", 3)])

    def test_an_old_file_stays_when_its_replacement_is_not_on_disk(self):
        os.remove(self.path("musik", self.flac[0]))
        run = self.retire("--apply")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("den nya filen finns inte", run.stderr)
        self.assertTrue(os.path.exists(self.path("musik", self.mp3[0])))

    def test_the_holding_folder_may_not_be_inside_the_library(self):
        run = subprocess.run(
            [sys.executable, TOOL, "retire", "--plan", self.path("plan.json"),
             "--library", self.path("config/library.db"), "--music", self.path("musik"),
             "--quarantine", self.path("musik", ".hold"), "--lock", self.path("config/import.lock"), "--apply"],
            env=self.env, capture_output=True, text=True)
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(self.items(), [("FLAC", 2), ("MP3", 3)])


if __name__ == "__main__":
    unittest.main()
