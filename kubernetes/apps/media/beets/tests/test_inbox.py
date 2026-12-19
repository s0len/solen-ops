"""End-to-end tests for inbox-fetch.py and inbox-import.py against a real beets library.

    uv run --with beets==2.12.0 --with mutagen \
        python -m unittest discover -s kubernetes/apps/media/beets/tests -v

Needs ffmpeg for the audio fixtures. MusicBrainz is never contacted: the test
config loads no metadata plugin, so an album import falls back to the tags the
files came with, which is the same path a real import takes when nothing matches.
"""

import hashlib
import importlib.util
import os
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import unittest

import mutagen
import mutagen.aiff
import mutagen.id3
import mutagen.mp4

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


def aiff(path, seconds, codec="pcm_s24be", cover=None, **frames):
    """An AIFF the way iTunes writes one: PCM, and its tags in an ID3 chunk."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         f"sine=frequency=330:duration={seconds}", "-ac", "2", "-c:a", codec, path],
        check=True,
    )
    if frames or cover:
        f = mutagen.aiff.AIFF(path)
        f.add_tags()
        for frame, text in frames.items():
            f.tags.add(getattr(mutagen.id3, frame)(encoding=3, text=str(text)))
        if cover:
            f.tags.add(mutagen.id3.APIC(encoding=3, mime="image/jpeg", type=3, desc="", data=cover))
        f.save()
    return path


def id3v22(path, **frames):
    """Give an AIFF the ID3v2.2 tag old iTunes wrote, which mutagen reads but cannot write."""
    body = b"".join(
        fid.encode() + (len(text) + 1).to_bytes(3, "big") + b"\0" + text.encode("latin-1")
        for fid, text in frames.items()
    )
    tag = b"ID3\x02\x00\x00" + bytes((len(body) >> s) & 0x7F for s in (21, 14, 7, 0)) + body
    with open(path, "rb") as fh:
        data = bytearray(fh.read())
    data += b"ID3 " + struct.pack(">I", len(tag)) + tag + b"\0" * (len(tag) % 2)
    data[4:8] = struct.pack(">I", len(data) - 8)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def box(kind, payload):
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def bought(path, name, account):
    """Mark a file the way the iTunes Store does: three tags, and a record in the sample entry."""
    f = mutagen.mp4.MP4(path)
    f["apID"], f["ownr"], f["purd"] = [account], [name], ["2026-12-11 16:17:49"]
    f.save()
    with open(path, "rb") as fh:
        data = bytearray(fh.read())
    record = box(b"pinf", box(b"frma", b"mp4a") + box(b"schi", (
        box(b"user", b"\x12\x34\x56\x78") + box(b"name", name.encode().ljust(256, b"\0"))
    )))
    parents, start, end = [], 0, len(data)
    for kind in (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd"):
        pos = start
        while struct.unpack(">4s", data[pos + 4:pos + 8])[0] != kind:
            pos += struct.unpack(">I", data[pos:pos + 4])[0]
            assert pos < end, kind
        parents.append(pos)
        start, end = pos + 8, pos + struct.unpack(">I", data[pos:pos + 4])[0]
    assert data.find(b"mdat") < parents[0], "the fixture needs its sample data before moov"
    entry = start + 8
    size, kind = struct.unpack(">I4s", data[entry:entry + 8])
    assert kind == b"mp4a", kind
    data[entry + size:entry + size] = record
    for pos in parents + [entry]:
        grown = struct.unpack(">I", data[pos:pos + 4])[0] + len(record)
        data[pos:pos + 4] = struct.pack(">I", grown)
    with open(path, "wb") as fh:
        fh.write(data)
    return path


def sound(path):
    """A hash of the audio packets alone, whatever surrounds them."""
    run = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", path, "-map", "0:a:0", "-c", "copy", "-f", "md5", "-"],
        capture_output=True, text=True, check=True,
    )
    assert not run.stderr, run.stderr
    return run.stdout.strip()


def whole(path):
    with open(path, "rb") as fh:
        return hashlib.md5(fh.read()).hexdigest()


def inbox_module():
    spec = importlib.util.spec_from_file_location(
        "inbox_import", os.path.join(SCRIPTS, "inbox-import.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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
            " 0 fanns redan, 0 uppgraderade, 0 väntar på dig, 1 liknar spår som redan finns,"
            " 1 äldre spår fick utgivningsdatum",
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
        inbox = inbox_module()
        self.assertEqual(
            {inbox.release_seen(os.path.join(folder, n)) for n in os.listdir(folder)}, {"2004"}
        )
        for name in ("03 - Santa Claus Is Coming To Town.mp3", "06 - The Christmas Song.mp3"):
            tags = mutagen.File(os.path.join(folder, name)).tags
            self.assertEqual([str(t) for t in tags["TDRL"].text], ["2004"])
            self.assertEqual([str(t) for t in tags["TDRC"].text], ["2004"])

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
             "Saknas till listor/old.flac", "Saknas till listor/untagged.mp3"],
        )
        self.assertEqual(self.files("staging/demo/incoming"), [])
        self.assertEqual(run.stdout.count("VÄNTAR"), 4)
        self.assertIn("1 gjordes om till FLAC", run.stdout)

        upgraded = self.db("SELECT title, format, path FROM items WHERE artist = 'Artist U' ORDER BY title")
        self.assertEqual([(t, f) for t, f, _ in upgraded], [("Song U", "FLAC"), ("Song V", "FLAC")])
        folder = self.path("musik/Artist U/Album U")
        self.assertEqual(sorted(os.listdir(folder)), ["01 - Song U.flac", "02 - Song V.flac"])
        self.assertEqual(mutagen.File(os.path.join(folder, "02 - Song V.flac"), easy=True)["album"], ["Album U"])
        self.assertEqual(self.db("SELECT COUNT(*) FROM items"), [(4,)])
        with open(self.path("config/upgrades.tsv")) as fh:
            self.assertEqual(len(fh.readlines()), 3)

    def test_an_album_of_mixed_formats_stays_one_album(self):
        """New tracks take the release date their album shows; the older files are left alone."""
        self.christmas_library()
        for n in (1, 2):
            self.seed(f"0{n} F{n}.flac", 3 + n, artist="Artist F", albumartist="Artist F",
                      album="Album F", title=f"F{n}", tracknumber=n, date="2010-05-01")
        self.seed("01 M1.mp3", 6, artist="Artist M", albumartist="Artist M",
                  album="Album M", title="M1", tracknumber=1, date=1999)
        self.import_seed()
        con = sqlite3.connect(self.path("config/library.db"))
        con.execute("UPDATE albums SET mb_albumid = 'mbid-m' WHERE album = 'Album M'")
        con.execute("UPDATE items SET mb_albumid = 'mbid-m' WHERE album = 'Album M'")
        con.commit()
        con.close()
        for n in (1, 2):
            written = mutagen.File(self.path(f"musik/Artist F/Album F (2010)/0{n} - F{n}.flac"))
            written["year"] = "2010"
            written.save()
        older = {n: whole(self.path("musik", n)) for n in self.files("musik")}
        self.assertEqual(len(older), 5)

        self.share("03 F3.m4a", 9, artist="Artist F", album="Album F", title="F3", tracknumber=3)
        self.share("11 Ring Out.mp3", 10, artist="Jethro Tull",
                   album="The Jethro Tull Christmas Album", title="Ring Out", tracknumber=11)
        self.share("02 M2.m4a", 11, artist="Artist M", album="Album M", title="M2", tracknumber=2)
        self.fetch("--quiet-minutes", "0", "--apply")
        run = self.run_import("--apply")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("3 i 3 befintliga", run.stdout)
        self.assertNotIn("äldre spår fick", run.stdout)
        self.assertNotIn("VARNING", run.stdout)
        self.assertEqual({n: whole(self.path("musik", n)) for n in older}, older)

        inbox = inbox_module()
        seen = {n: inbox.release_seen(self.path("musik", n)) for n in self.files("musik")}
        by_album = {}
        for name, value in seen.items():
            by_album.setdefault(name.split(os.sep)[1], set()).add(value)
        self.assertEqual(by_album["Album F (2010)"], {"2010"})
        self.assertEqual(by_album["The Jethro Tull Christmas Album (2003)"], {"2003"})
        self.assertEqual(by_album["Album M (1999)"], {"", "1999"})
        key = "----:com.apple.iTunes:RELEASEDATE"
        f3 = mutagen.File(self.path("musik/Artist F/Album F (2010)/03 - F3.m4a"))
        self.assertEqual(f3.tags["\xa9day"], ["2010-05-01"])
        self.assertEqual([bytes(v) for v in f3.tags[key]], [b"2010"])
        ring = self.path("musik/Jethro Tull/The Jethro Tull Christmas Album (2003)/11 - Ring Out.mp3")
        self.assertEqual([str(t) for t in mutagen.File(ring).tags["TDRL"].text], ["2003"])
        m2 = mutagen.File(self.path("musik/Artist M/Album M (1999)/02 - M2.m4a"))
        self.assertNotIn(key, m2.tags)

    def test_who_bought_a_file_does_not_reach_the_library(self):
        self.christmas_library()
        plain = self.share("01 Plain.m4a", 4, artist="Artist P", album="Album P", title="Plain",
                           tracknumber=1)
        store = bought(
            self.share("02 Bought.m4a", 5, artist="Artist P", album="Album P", title="Bought",
                       tracknumber=2),
            "Test Buyer", "buyer@example.com",
        )
        with open(store, "rb") as fh:
            raw = fh.read()
        self.assertIn(b"Test Buyer", raw)
        self.assertIn(b"pinf", raw)
        self.assertGreater(mutagen.File(store).info.length, 4)
        before = {plain: (whole(plain), sound(plain)), store: (whole(store), sound(store))}

        inbox = inbox_module()
        copy = shutil.copy(plain, self.path("plain-copy.m4a"))
        self.assertFalse(inbox.scrub_purchase(copy))
        self.assertEqual(whole(copy), before[plain][0])

        self.fetch("--quiet-minutes", "0", "--apply")
        run = self.run_import("--apply")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("köparuppgifter borttagna ur 1 filer", run.stdout)
        self.assertIn("2 lösa", run.stdout)
        self.assertEqual({p: (whole(p), sound(p)) for p in before}, before)

        folder = self.path("musik/Artist P/Album P")
        self.assertEqual(sorted(os.listdir(folder)), ["01 - Plain.m4a", "02 - Bought.m4a"])
        filed = os.path.join(folder, "02 - Bought.m4a")
        with open(filed, "rb") as fh:
            raw = fh.read()
        for trace in (b"Test Buyer", b"buyer@example.com", b"pinf", b"2026-12-11"):
            self.assertNotIn(trace, raw)
        tags = mutagen.File(filed).tags
        for key in ("apID", "ownr", "purd"):
            self.assertNotIn(key, tags)
        self.assertEqual(tags["\xa9nam"], ["Bought"])
        self.assertEqual(sound(filed), before[store][1])
        self.assertEqual(sound(os.path.join(folder, "01 - Plain.m4a")), before[plain][1])

    def test_aiff_reaches_the_library_as_flac(self):
        self.christmas_library()
        cover_path = self.path("cover.jpg")
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=red:s=64x64",
             "-frames:v", "1", cover_path],
            check=True,
        )
        with open(cover_path, "rb") as fh:
            cover = fh.read()
        folder = self.path("share", "Peter Gabriel - o-i")
        uploads = []
        for n in range(1, 5):
            uploads.append(aiff(
                os.path.join(folder, f"Peter Gabriel - o-i - {n:02d} Song {n} (Bright-Side Mix).aiff"),
                3 + n, cover=cover if n == 1 else None,
                TIT2=f"Song {n} (Bright-Side Mix)", TPE1="Peter Gabriel", TPE2="Peter Gabriel",
                TALB="i/o", TRCK=f"{n}/4", TPOS="1/1", TDRC="2023",
            ))
        floating = aiff(os.path.join(folder, "Floating.aiff"), 2, codec="pcm_f32be",
                        TIT2="Floating", TPE1="Peter Gabriel", TALB="i/o")
        share_before = {p: whole(p) for p in uploads + [floating]}
        inbox = inbox_module()
        heard = {f"Song {n} (Bright-Side Mix)": inbox.samples(p) for n, p in enumerate(uploads, 1)}
        self.fetch("--quiet-minutes", "0", "--apply")

        dry = self.run_import()
        self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
        self.assertEqual(dry.stdout.count("GÖRS OM TILL FLAC"), 5)
        self.assertIn("5 görs om till FLAC", dry.stdout)
        self.assertEqual(len(self.files("staging/demo/incoming")), 5)

        run = self.run_import("--apply")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn(
            "inkorg demo: 4 importerade (4 i 1 nya album, 0 i 0 befintliga, 0 lösa),"
            " 0 fanns redan, 0 uppgraderade, 1 väntar på dig, 4 gjordes om till FLAC",
            run.stdout,
        )
        self.assertIn("VÄNTAR Peter Gabriel - o-i/Floating.aiff: ljudet (pcm_f32be)", run.stdout)
        self.assertEqual(self.files("staging/demo/held"), ["Peter Gabriel - o-i/Floating.aiff"])
        self.assertEqual(self.files("staging/demo/incoming"), [])

        items = self.db(
            "SELECT title, artist, albumartist, album, track, format, path FROM items"
            " WHERE artist = 'Peter Gabriel' ORDER BY track"
        )
        self.assertEqual([r[4] for r in items], [1, 2, 3, 4])
        self.assertEqual({r[5] for r in items}, {"FLAC"})
        self.assertEqual({(r[1], r[2], r[3]) for r in items}, {("Peter Gabriel", "Peter Gabriel", "i/o")})
        for title, *_, path in items:
            filed = os.path.join(self.path("musik"), os.fsdecode(path))
            self.assertTrue(filed.endswith(".flac"), filed)
            self.assertEqual(inbox.samples(filed), heard[title])
            flac = mutagen.File(filed)
            self.assertEqual(flac.info.bits_per_sample, 24)
            self.assertEqual(len(flac.pictures), 1 if title.startswith("Song 1 ") else 0)
        self.assertEqual({p: whole(p) for p in share_before}, share_before)

    def test_an_old_itunes_aiff_keeps_its_disc_and_composer(self):
        self.christmas_library()
        folder = self.path("share", "In Your Room [You And Me Both]")
        for n in range(1, 5):
            id3v22(
                aiff(os.path.join(folder, f"2-{n:02d} Song {n}.aif"), 2 + n, codec="pcm_s16be"),
                TT2=f"Song {n}", TP1="Yazoo", TAL="In Your Room [You And Me Both]",
                TRK=f"{n}/4", TPA="2/3", TCM="Vince Clarke", TYE="1983",
            )
        self.fetch("--quiet-minutes", "0", "--apply")
        run = self.run_import("--apply")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("4 importerade (4 i 1 nya album", run.stdout)
        self.assertIn("4 gjordes om till FLAC", run.stdout)
        self.assertNotIn("VARNING", run.stdout)

        items = self.db("SELECT track, disc, disctotal, composers, year, path FROM items WHERE artist = 'Yazoo'")
        self.assertEqual(sorted(r[0] for r in items), [1, 2, 3, 4])
        self.assertEqual({(r[1], r[2], r[4]) for r in items}, {(2, 3, 1983)})
        self.assertTrue(all("Vince Clarke" in r[3] for r in items), items)
        for *_, path in items:
            flac = mutagen.File(os.path.join(self.path("musik"), os.fsdecode(path)), easy=True)
            self.assertEqual(flac["discnumber"], ["2"])
            self.assertEqual(flac["composer"], ["Vince Clarke"])
            self.assertEqual(flac["date"], ["1983"])


if __name__ == "__main__":
    unittest.main()
