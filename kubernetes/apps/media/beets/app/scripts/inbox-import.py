"""Import what inbox-fetch.py staged from a shared folder into the beets library.

Every staged file ends in exactly one of three places: the library, nowhere
(the library already had it), or held/ with a reason in the report. Only what
the time budget did not reach stays in incoming/ for the next run.

What a file becomes is decided by its album tag:

  an album the library already has   the track joins that album. It takes the
                                     album's own fields, so it is filed and
                                     shown with its siblings. What was already
                                     there keeps its tags and its path, bar a
                                     release date where Navidrome needs one to
                                     show the album as one (see Runner.unify).
  a new album, four tracks or more   beets imports it against MusicBrainz and
                                     falls back to the tags it came with.
  anything smaller                   imported with the tags it came with, the
                                     way chart-pack tracks are, unless the
                                     library holds the same recording already;
                                     a better encode replaces a lossy one.

The duplicate test, its two-second window and the upgrade rule are
chartpack-import.py's, loaded from the file beside this one, so the two
importers agree on what "the same recording" means.

A file bought from the iTunes Store names its buyer. That is removed from the
copy before it reaches the library; the upload itself is never written to.

AIFF and WAV are made FLAC first, tags and cover included, and the FLAC is only
kept when it decodes to the very samples the original held. Uncompressed audio
in any other form than whole-number PCM of at most 24 bits is held.

Without --apply it only prints the plan.
"""

import argparse
import collections
import difflib
import importlib.util
import os
import re
import shutil
import signal
import sqlite3
import struct
import subprocess
import sys
import time

import mutagen
from mutagen import id3, mp4


def _sibling(name):
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name)
    spec = importlib.util.spec_from_file_location(name[:-3].replace("-", "_"), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cp = _sibling("chartpack-import.py")
fetch = _sibling("inbox-fetch.py")

BEET = os.environ.get("BEET", "/lsiopy/bin/beet")
MIN_ALBUM = 4
MAX_MINUTES = 45
SPOKEN = re.compile(r"audio\s*book|ljudbok|talbok|hörbuch|spoken|speech|podcast", re.IGNORECASE)
SIMILAR = 0.85
SIMILAR_SECONDS = 5.0
TO_FLAC = (".aiff", ".aif", ".wav")
PCM = re.compile(r"pcm_[su](8|16|24)(le|be)?")

CHILD = None


def _terminate(signum, frame):
    if CHILD is not None and CHILD.poll() is None:
        CHILD.terminate()
    sys.exit(143)


def number(text):
    """The leading integer of a tag like "3/16", or 0."""
    m = re.match(r"\s*(\d+)", text or "")
    return int(m.group(1)) if m else 0


def read(path):
    """Tags as chartpack-import.py reads them, plus position and the real codec."""
    tags = cp.read_tags(path)
    if tags is None:
        return None
    disc = ""
    try:
        f = mutagen.File(path, easy=True)
    except Exception:
        f = None
    if f is not None:
        disc = (f.get("discnumber") or [""])[0]
        codec = getattr(getattr(f, "info", None), "codec", "") or ""
        if codec.lower().startswith("alac"):
            tags["format"] = "ALAC"
    tags["disc"] = number(disc) or 1
    tags["trackno"] = number(tags["track"])
    return tags


def quality(tags):
    return (cp.lossless(tags["format"]), tags["bitrate"])


PURCHASE_TAGS = ("apID", "ownr", "purd")
BOXES = (b"moov", b"trak", b"mdia", b"minf", b"stbl")
SOUND_ENTRY = {0: 28, 1: 44, 2: 64}


def atoms(fh, start, end):
    """(type, offset, size, header size) of each MP4 atom between two offsets."""
    pos = start
    while pos + 8 <= end:
        fh.seek(pos)
        size, kind = struct.unpack(">I4s", fh.read(8))
        header = 8
        if size == 1:
            size, header = struct.unpack(">Q", fh.read(8))[0], 16
        elif size == 0:
            size = end - pos
        if size < header or pos + size > end:
            return
        yield kind, pos, size, header
        pos += size


def purchase_records(fh, start, end):
    """Where the iTunes Store wrote who bought a file: (offset, size) of each record.

    It is a pinf atom inside the sound sample entry, beside the codec's own
    setup, which no tag library reads or writes.
    """
    found = []
    for kind, pos, size, header in list(atoms(fh, start, end)):
        if kind in BOXES:
            found += purchase_records(fh, pos + header, pos + size)
        elif kind == b"stsd":
            for _, entry, entry_size, entry_header in list(atoms(fh, pos + header + 8, pos + size)):
                fh.seek(entry + entry_header + 8)
                fixed = SOUND_ENTRY.get(struct.unpack(">H", fh.read(2))[0])
                if fixed is None:
                    continue
                children = atoms(fh, entry + entry_header + fixed, entry + entry_size)
                found += [(at, n) for child, at, n, _ in list(children) if child == b"pinf"]
    return found


def scrub_purchase(path):
    """Remove the buyer's name, account and purchase date from an iTunes purchase.

    The record in the sample entry is overwritten where it lies, as free space
    of the same size, so no offset in the file moves. True if anything was there.
    """
    removed = False
    f = mp4.MP4(path)
    had = [key for key in PURCHASE_TAGS if f.tags is not None and key in f.tags]
    for key in had:
        del f.tags[key]
    if had:
        f.save()
        removed = True
    with open(path, "r+b") as fh:
        for at, size in purchase_records(fh, 0, os.path.getsize(path)):
            fh.seek(at + 4)
            fh.write(b"free" + bytes(size - 8))
            removed = True
    return removed


RELEASED = ("tdrl", "releasedate", "©day", "wm/year", "year")
RECORDED = ("tdrc", "date", "recordingdate", "icrd", "record date")
ORIGINAL = (
    "tdor", "originaldate", "wm/originalreleasetime", "tory", "originalyear",
    "wm/originalreleaseyear", "origyear",
)
ITUNES = "----:com.apple.iTunes:"


def date_tags(path):
    """A file's text tags under the lower-cased names Navidrome looks them up by."""
    tags = getattr(mutagen.File(path), "tags", None)
    found = collections.defaultdict(list)
    for key, value in (tags.items() if tags is not None else ()):
        name = key.lower()
        if isinstance(tags, id3.ID3):
            if not isinstance(value, id3.TextFrame):
                continue
            name = (value.desc if value.FrameID == "TXXX" else value.FrameID).lower()
            value = [str(v) for v in value.text]
        elif name.startswith(ITUNES.lower()):
            name = name[len(ITUNES):]
            value = [bytes(v).decode("utf-8", "replace") for v in value]
        if isinstance(value, list):
            found[name] += [v for v in value if isinstance(v, str)]
    found["date"] += found.get("©day", [])
    return found


def as_date(value):
    """A date as Navidrome reads one: a year at least, else nothing."""
    value = value.strip()
    year = re.search(r"[12]\d\d\d", value)
    if len(value) < 4 or not year:
        return ""
    if len(value) < 5:
        return year.group(0)
    value = value[:10]
    for shape, mask in ((r"\d{4}-\d\d-\d\d", "%Y-%m-%d"), (r"\d{4}-\d\d", "%Y-%m")):
        if re.fullmatch(shape, value):
            try:
                time.strptime(value, mask)
                return value
            except ValueError:
                pass
    return year.group(0)


def release_seen(path):
    """The release date Navidrome 0.65 gives a file.

    The first that holds a date of TDRL, RELEASEDATE, the MP4 day atom and a
    YEAR comment; failing those the recording date, if the file also has an
    original date that is not later.
    """
    tags = date_tags(path)

    def first(names):
        return next((d for n in names for d in map(as_date, tags.get(n, ())) if d), "")

    released, recorded, original = first(RELEASED), first(RECORDED), first(ORIGINAL)
    if original and not released and recorded >= original:
        return recorded
    return released


def set_release(path, value):
    """Write a release date where Navidrome looks first, in a tag beets leaves alone."""
    f = mutagen.File(path)
    if isinstance(f.tags, id3.ID3):
        if f.tags.version >= (2, 4, 0):
            f.tags.setall("TDRL", [id3.TDRL(encoding=3, text=[value])])
            f.save()
        else:
            f.tags.setall(
                "TXXX:RELEASEDATE", [id3.TXXX(encoding=1, desc="RELEASEDATE", text=[value])]
            )
            f.tags.update_to_v23()
            f.save(v2_version=3)
    elif isinstance(f.tags, mp4.MP4Tags):
        f.tags[ITUNES + "RELEASEDATE"] = [
            mp4.MP4FreeForm(value.encode(), dataformat=mp4.AtomDataType.UTF8)
        ]
        f.save()
    elif f.tags is not None:
        f.tags["RELEASEDATE"] = [value]
        f.save()
    else:
        raise ValueError("filen har inga taggar att skriva i")


def own_inode(path):
    """Give a file that shares its inode a copy of its own before it is written to."""
    if os.stat(path).st_nlink > 1:
        tmp = path + ".inbox-tmp"
        shutil.copy2(path, tmp)
        os.replace(tmp, path)


def tool(*cmd, timeout=900):
    """Run ffmpeg or ffprobe as the child a SIGTERM takes down: (stdout or None, stderr)."""
    global CHILD
    CHILD = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        out, err = CHILD.communicate(timeout=timeout)
        ok = CHILD.returncode == 0
    except subprocess.TimeoutExpired:
        CHILD.kill()
        out, err = CHILD.communicate()
        ok, err = False, f"{cmd[0]} hann inte klart på {timeout} s".encode()
    CHILD = None
    return (out.decode() if ok else None), err.decode(errors="replace").strip()


def samples(path):
    """A hash of the decoded audio: the same for a file and a lossless copy of it."""
    out, _ = tool(
        "ffmpeg", "-nostdin", "-v", "error", "-i", path, "-map", "0:a:0",
        "-c:a", "pcm_s32le", "-f", "md5", "-",
    )
    return out.strip() if out else None


def carry_tags(src, dest):
    """Copy every field beets reads from the original onto the FLAC.

    ffmpeg passes on only the frames it has a name for: from the ID3v2.2 tag
    old iTunes writes into AIFF it drops the disc number and the composer.
    The date goes field by field, since the whole date reads a lone year as
    the first of January.
    """
    from mediafile import MediaFile

    old, new = MediaFile(src), MediaFile(dest)
    skip = {"art", "images", "date", "original_date"}
    values = {}
    for field in MediaFile.fields():
        value = getattr(old, field)
        if field not in skip and value not in (None, "", [], 0):
            values[field] = value
    new.update(values)
    new.save()


def to_flac(src):
    """Re-encode uncompressed audio as FLAC beside it, with its tags and cover.

    The original is removed once the FLAC decodes to the same samples: it is a
    copy, the upload stays in the share. (path of the FLAC, "") or (None, why not).
    """
    codec, _ = tool(
        "ffprobe", "-v", "error", "-select_streams", "a:0",
        "-show_entries", "stream=codec_name", "-of", "csv=p=0", src,
    )
    codec = (codec or "").strip()
    if not PCM.fullmatch(codec):
        return None, f"ljudet ({codec or 'oläsligt'}) går inte att göra om till FLAC utan förlust"
    dest = unique(os.path.splitext(src)[0] + ".flac")
    tmp = os.path.join(os.path.dirname(dest), f".{os.path.basename(dest)}.tmp")
    head = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src, "-map", "0:a:0"]
    tail = ["-map_metadata", "0", "-c:a", "flac", "-fflags", "+bitexact", "-f", "flac", tmp]
    out, err = tool(*head, "-map", "0:v?", "-c:v", "copy", "-disposition:v", "attached_pic", *tail)
    if out is None:
        out, err = tool(*head, *tail)
    try:
        if out is None:
            return None, f"ffmpeg kunde inte göra FLAC av den: {(err.splitlines() or ['okänt fel'])[-1]}"
        want = samples(src)
        if not want or samples(tmp) != want:
            return None, "FLAC-kopian lät inte exakt som originalet"
        os.replace(tmp, dest)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    try:
        carry_tags(src, dest)
    except Exception as error:
        print(f"  VARNING alla taggar kom inte med från {os.path.basename(src)}: {error}")
    os.remove(src)
    return dest, ""


def convert(files, incoming, deadline):
    """Make the AIFF and WAV files FLAC: (files to plan, held entries, converted, left)."""
    kept, held, done, left = [], [], 0, 0
    for src, rel in files:
        if not src.lower().endswith(TO_FLAC):
            kept.append((src, rel))
            continue
        if deadline and time.time() > deadline:
            left += 1
            continue
        dest, why = to_flac(src)
        if dest:
            kept.append((dest, os.path.relpath(dest, incoming)))
            done += 1
        else:
            held.append({"src": src, "rel": rel, "tags": None, "action": "held", "why": why})
    return kept, held, done, left


def collect(incoming, quiet_seconds):
    """Every audio file under incoming/, except in directories still being filled."""
    files, waiting = [], 0
    extensions = cp.AUDIO + fetch.OTHER_AUDIO
    now = time.time()
    for root, dirs, names in os.walk(incoming):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        audio = sorted(
            n for n in names if not n.startswith(".") and n.lower().endswith(extensions)
        )
        if not audio:
            continue
        if now - os.stat(root).st_mtime < quiet_seconds:
            waiting += len(audio)
            continue
        for n in audio:
            path = os.path.join(root, n)
            files.append((path, os.path.relpath(path, incoming)))
    return files, waiting


def album_index(library, was_album):
    """Library album ids by (album artist, album name).

    Under the name each album has now, the name it arrived with before the tag
    style changed it, and the name an earlier inbox import arrived with before
    MusicBrainz changed it.
    """
    index = collections.defaultdict(set)
    db = sqlite3.connect(f"file:{library}?mode=ro", uri=True)
    try:
        for aid, artist, album in db.execute("SELECT id, albumartist, album FROM albums"):
            names = {(artist, album)}
            was = was_album.get(aid)
            if was:
                names.add(
                    (cp.as_arrived(was, "albumartist", artist), cp.as_arrived(was, "album", album))
                )
            for a, b in names:
                if cp.norm(a) and cp.norm(b):
                    index[cp.norm(a), cp.norm(b)].add(aid)
        for aid, value in db.execute(
            "SELECT a.entity_id, a.value FROM album_attributes a"
            " JOIN albums b ON b.id = a.entity_id WHERE a.key = 'inbox_key'"
        ):
            a, _, b = (value or "").partition("/")
            if a and b:
                index[a, b].add(aid)
    finally:
        db.close()
    return index


def album_tracks(library, album_id):
    db = sqlite3.connect(f"file:{library}?mode=ro", uri=True)
    try:
        return [
            {
                "id": iid,
                "track": track or 0,
                "disc": disc or 1,
                "len": float(length or 0),
                "fmt": fmt or "",
                "bitrate": bitrate or 0,
                "path": os.fsdecode(path) if path else "",
            }
            for iid, track, disc, length, fmt, bitrate, path in db.execute(
                "SELECT id, track, disc, length, format, bitrate, path FROM items"
                " WHERE album_id = ?",
                (album_id,),
            )
        ]
    finally:
        db.close()


def newest_album(library, key_value):
    """The album the last import of this key created, as (id, has a MusicBrainz id)."""
    db = sqlite3.connect(f"file:{library}?mode=ro", uri=True)
    try:
        row = db.execute(
            "SELECT b.id, b.mb_albumid FROM albums b JOIN album_attributes a"
            " ON a.entity_id = b.id WHERE a.key = 'inbox_key' AND a.value = ?"
            " ORDER BY b.id DESC LIMIT 1",
            (key_value,),
        ).fetchone()
    finally:
        db.close()
    return (row[0], bool(row[1])) if row else (None, False)


class Planner:
    def __init__(self, args):
        self.args = args
        (self.strict, self.loose, self.canonical, self.known, _, originals) = cp.load_library(
            args.changes
        )
        self.no_upgrade = args.no_upgrade or originals is None
        self.journal_missing = originals is None
        self.albums = album_index(args.library, originals[1] if originals else {})
        self.by_artist = collections.defaultdict(list)
        for (artist, title), recs in self.strict.items():
            self.by_artist[artist].append((title, recs))
        self.upgrading = set()

    def hold(self, e, why):
        e["action"], e["why"] = "held", why

    def duplicate(self, e, old):
        """The library has this recording: drop the copy, or let it replace a worse one."""
        t = e["tags"]
        e["old"] = old
        if (
            not self.no_upgrade
            and old["id"] not in self.upgrading
            and old.get("strict")
            and old["delta"] <= cp.UPGRADE_TOLERANCE
            and cp.better(t["format"], t["bitrate"], old["fmt"], old["bitrate"])
        ):
            self.upgrading.add(old["id"])
            e["action"] = "upgrade"
        else:
            e["action"] = "dup"

    def existing(self, e):
        t = e["tags"]
        return cp.find_existing(
            self.strict, self.loose, cp.norm(cp.primary(t["artist"], self.known)),
            t["title"], t["length"],
        )

    def similar(self, e):
        """A library track by the same artist that may be this one under another title.

        Only ever a line in the report: the track is imported all the same.
        """
        t = e["tags"]
        want = cp.norm(t["title"])
        best, best_ratio = None, SIMILAR
        for title, recs in self.by_artist.get(cp.norm(cp.primary(t["artist"], self.known)), ()):
            ratio = difflib.SequenceMatcher(None, want, title).ratio()
            if ratio < best_ratio:
                continue
            for rec in recs:
                if abs(rec["len"] - t["length"]) <= SIMILAR_SECONDS:
                    best, best_ratio = rec, ratio
        return best

    def classify(self, src, rel):
        e = {"src": src, "rel": rel, "tags": None, "action": None, "why": ""}
        ext = os.path.splitext(src)[1].lower()
        if ext not in cp.AUDIO:
            self.hold(e, f"formatet {ext} hanteras inte automatiskt")
            return e
        tags = read(src)
        if not tags or not tags["title"].strip() or not tags["artist"].strip():
            self.hold(e, "saknar artist eller titel i taggarna")
            return e
        e["tags"] = tags
        if SPOKEN.search(tags["genre"] or ""):
            self.hold(e, f"genren {tags['genre']!r} ser ut som tal eller ljudbok")
            return e
        if tags["length"] > MAX_MINUTES * 60:
            self.hold(e, f"{tags['length'] / 60:.0f} min lång: ljudbok eller mix?")
            return e
        lead = tags["albumartist"].strip() or cp.primary(tags["artist"], self.known)
        key_artist = cp.norm(lead)
        e["lead"] = self.canonical.get(key_artist, lead) if key_artist else lead
        e["album"] = tags["album"].strip() or tags["title"].strip()
        e["key"] = (key_artist or lead.casefold(), cp.norm(e["album"]) or e["album"].casefold())
        return e

    def within_group(self, members):
        """Drop a second copy of a recording inside one upload, keeping the better one."""
        kept, seen = [], collections.defaultdict(list)
        for e in sorted(members, key=lambda e: quality(e["tags"]), reverse=True):
            t = e["tags"]
            title = cp.norm(t["title"])
            if title and any(abs(d - t["length"]) <= cp.STRICT_TOLERANCE for d in seen[title]):
                e["action"], e["why"] = "dup", "finns två gånger i uppladdningen"
                continue
            seen[title].append(t["length"])
            kept.append(e)
        return sorted(kept, key=lambda e: e["rel"])

    def join(self, members, album_id):
        tracks = album_tracks(self.args.library, album_id)
        ids = {t["id"] for t in tracks}
        for e in members:
            t = e["tags"]
            e["album_id"] = album_id
            at = [
                x for x in tracks
                if t["trackno"] and x["track"] == t["trackno"] and x["disc"] == t["disc"]
            ]
            if at:
                delta = min(abs(x["len"] - t["length"]) for x in at)
                if delta > cp.STRICT_TOLERANCE:
                    self.hold(e, f"spår {t['trackno']} finns redan i albumet med en annan längd")
                    continue
                old = min(at, key=lambda x: abs(x["len"] - t["length"]))
                self.duplicate(e, dict(old, strict=True, delta=delta))
                continue
            have = [r for r in self.existing(e) if r["id"] in ids]
            if have:
                self.duplicate(e, have[0])
                continue
            e["action"] = "join"

    def plan(self, files):
        entries = [self.classify(src, rel) for src, rel in files]
        groups = collections.defaultdict(list)
        for e in entries:
            if e["action"] is None:
                groups[e["key"]].append(e)
        for key, members in sorted(groups.items()):
            members = self.within_group(members)
            ids = self.albums.get(key, set())
            if len(ids) > 1:
                for e in members:
                    self.hold(e, f"flera album i biblioteket heter så (id {sorted(ids)})")
            elif ids:
                self.join(members, next(iter(ids)))
            elif len(members) >= self.args.min_album:
                for e in members:
                    e["action"] = "album"
            else:
                for e in members:
                    have = self.existing(e)
                    if have:
                        self.duplicate(e, have[0])
                        continue
                    e["action"] = "loose"
                    e["similar"] = self.similar(e)
        return entries


def show(entries, library):
    """Print the plan, one line per album or file."""
    by_action = collections.defaultdict(list)
    for e in entries:
        by_action[e["action"]].append(e)
    for action, label in (("album", "NYTT ALBUM"), ("join", "KOMPLETTERAR")):
        groups = collections.defaultdict(list)
        for e in by_action[action]:
            groups[e["lead"], e["album"], e.get("album_id")].append(e)
        for (lead, album, album_id), members in sorted(groups.items(), key=lambda kv: kv[0][:2]):
            extra = ""
            if album_id is not None:
                extra = f" (album {album_id}, har {len(album_tracks(library, album_id))} spår)"
            print(f"  {label} {lead} — {album}{extra}: {len(members)} spår")
    for e in by_action["loose"]:
        print(f"  LÖST {e['lead']} — {e['tags']['title']} [{e['album']}]")
        if e.get("similar"):
            print(f"    LIKNAR {e['similar']['path']}")
    for e in by_action["upgrade"]:
        t = e["tags"]
        print(
            f"  UPPGRADERAR {e['old']['path']}:"
            f" {cp.describe(e['old']['fmt'], e['old']['bitrate'])} -> {cp.describe(t['format'], t['bitrate'])}"
        )
    for e in by_action["dup"]:
        where = e["old"]["path"] if e.get("old") else e["why"]
        print(f"  FINNS {e['rel']}: {where}")
    for e in by_action["held"]:
        print(f"  VÄNTAR {e['rel']}: {e['why']}")


def unique(path):
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{stem} ({n}){ext}"):
        n += 1
    return f"{stem} ({n}){ext}"


def move(src, dest):
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    dest = unique(dest)
    shutil.move(src, dest)
    return dest


def prune(root):
    """Remove the empty directories a run leaves behind, never the root itself."""
    for directory, _, _ in os.walk(root, topdown=False):
        if directory != root:
            try:
                os.rmdir(directory)
            except OSError:
                pass


class Runner:
    def __init__(self, args, planner, started):
        self.args = args
        self.planner = planner
        self.started = started
        self.base = os.path.join(args.root, args.name)
        self.count = collections.Counter()
        self.albums = collections.Counter()
        self.joined = collections.defaultdict(set)
        self.held_lines = []
        self.stamp = time.strftime("%F %T")
        os.makedirs(args.state_dir, exist_ok=True)
        self.manifest_path = os.path.join(args.state_dir, "manifest.tsv")
        header = (
            not os.path.exists(self.manifest_path) or os.path.getsize(self.manifest_path) == 0
        )
        self.manifest = open(self.manifest_path, "a", encoding="utf-8", errors="surrogateescape")
        if header:
            self.manifest.write("date\tsource\tfile\taction\tartist\talbum\ttitle\tlength\tdetail\n")
        self._lib = None

    @property
    def lib(self):
        if self._lib is None:
            from beets import config, ui

            config.read()
            self._lib = ui._open_library(config)
        return self._lib

    def record(self, e, action, detail=""):
        t = e["tags"] or {}
        row = [
            self.stamp, self.args.name, e["rel"], action, e.get("lead", t.get("artist", "")),
            e.get("album", ""), t.get("title", ""), f"{t.get('length', 0):.1f}", detail,
        ]
        self.manifest.write("\t".join(re.sub(r"[\t\r\n]", " ", str(c)) for c in row) + "\n")
        self.manifest.flush()
        self.count[action] += 1

    def hold(self, e, why, path=None, planned=False):
        move(path or e["src"], os.path.join(self.base, "held", e["rel"]))
        self.record(e, "väntar", why)
        if not planned:
            self.held_lines.append(f"  VÄNTAR {e['rel']}: {why}")

    def upgrade(self, e):
        t, old = e["tags"], e["old"]
        up = {"id": old["id"], "old_path": old["path"], "src": e["src"], "fmt": t["format"]}
        result, dest = cp.apply_upgrade(up, self.lib)
        if result != "ok":
            self.hold(e, f"uppgraderingen av {old['path']} misslyckades: {result}")
            return
        was, now = cp.describe(old["fmt"], old["bitrate"]), cp.describe(t["format"], t["bitrate"])
        header = (
            not os.path.exists(self.args.upgrade_log) or os.path.getsize(self.args.upgrade_log) == 0
        )
        with open(self.args.upgrade_log, "a", encoding="utf-8") as fh:
            if header:
                fh.write("date\told_path\tnew_path\tfrom\tto\tartist\ttitle\n")
            fh.write(
                "\t".join([self.stamp[:10], old["path"], dest, was, now, e["lead"], t["title"]])
                + "\n"
            )
        os.remove(e["src"])
        self.record(e, "uppgraderad", f"{old['path']}: {was} -> {now}")
        item = self.lib.get_item(old["id"])
        if item is not None and item.album_id:
            self.joined[item.album_id].add(item.id)

    def join(self, e):
        from beets import library as beetslib
        from beets import util

        album = self.lib.get_album(e["album_id"])
        if album is None:
            self.hold(e, f"album {e['album_id']} finns inte längre")
            return
        folders = {os.path.dirname(i.path) for i in album.items()}
        item = beetslib.Item.from_path(util.bytestring_path(e["src"]))
        for key in beetslib.Album.item_keys:
            if key != "added":
                item[key] = album[key]
        item.album_id = album.id
        item["inbox"] = self.args.name
        self.lib.add(item)
        try:
            item.write()
            dest = item.destination()
            if len(folders) == 1:
                dest = os.path.join(folders.pop(), os.path.basename(dest))
            util.mkdirall(dest)
            item.move_file(dest, util.MoveOperation.MOVE)
            item.store()
        except Exception as error:
            item.remove()
            self.hold(e, f"kunde inte läggas till i album {album.id}: {error}", os.fsdecode(item.path))
            return
        self.albums["join", album.id] += 1
        self.joined[album.id].add(item.id)
        self.record(e, "kompletterade", f"album {album.id}: {os.fsdecode(item.path)}")

    def unify(self, album_id, new_ids=None):
        """Give an album's tracks one release date, so that Navidrome shows one album.

        Navidrome keys an album without a MusicBrainz id on its release date as
        well, and finds that date in a different tag for every format: tracks
        beets holds as one album come out as two. The new tracks follow the
        older ones. An older track is written to only when it has no release
        date at all and a new one cannot be without. new_ids None: all are new.
        """
        album = self.lib.get_album(album_id)
        if album is None or album.mb_albumid:
            return
        items = list(album.items())
        try:
            seen = {i.id: release_seen(os.fsdecode(i.path)) for i in items}
        except Exception as error:
            print(f"  VARNING kunde inte läsa utgivningsdatum i album {album_id}: {error}")
            return
        if len(set(seen.values())) < 2:
            return
        new_ids = set(seen) if new_ids is None else new_ids & set(seen)
        older = collections.Counter(v for i, v in seen.items() if i not in new_ids)
        target = older.most_common(1)[0][0] if older else ""
        if older and all(seen[i] == target for i in new_ids):
            return
        if not target:
            dated = collections.Counter(seen[i] for i in new_ids if seen[i])
            if not dated:
                return
            target = dated.most_common(1)[0][0]
        name = f"album {album_id}: {album.albumartist} — {album.album}"
        touched = 0
        for item in items:
            old = item.id not in new_ids
            if seen[item.id] == target or (old and seen[item.id]):
                continue
            path = os.fsdecode(item.path)
            try:
                if old:
                    own_inode(path)
                set_release(path, target)
                seen[item.id] = release_seen(path)
                item.mtime = item.current_mtime()
                item.store()
            except Exception as error:
                print(f"  VARNING kunde inte sätta utgivningsdatum på {path}: {error}")
                continue
            touched += old
        if touched:
            self.count["utgivningsdatum"] += touched
            print(f"  utgivningsdatum {target} satt på {touched} äldre spår i {name}")
        if len({seen[i] for i in new_ids} | {target}) > 1:
            print(f"  VARNING {name} kan visas som flera album i Navidrome")

    def retag(self, e, path, loose):
        """Write the album artist, and the library's spelling of the artist, onto the copy."""
        t = e["tags"]
        try:
            ez = mutagen.File(path, easy=True)
            if ez is None:
                return
            ez["albumartist"] = e["lead"]
            if loose and not t["album"].strip():
                ez["album"] = e["album"]
            key = cp.norm(t["artist"])
            ez["artist"] = self.planner.canonical.get(key, t["artist"]) if key else t["artist"]
            ez.save()
        except Exception as error:
            print(f"  VARNING kunde inte tagga {path}: {error}")

    def group(self, kind, members):
        """Stage one album's files in a directory of their own and hand it to beets."""
        global CHILD
        lead, album, key = members[0]["lead"], members[0]["album"], members[0]["key"]
        folder = unique(os.path.join(self.base, "stage", kind, cp.safe(lead), cp.safe(album)))
        staged = []
        for e in members:
            path = move(e["src"], os.path.join(folder, os.path.basename(e["src"])))
            self.retag(e, path, kind == "loose")
            staged.append((e, path))

        key_value = f"{key[0]}/{key[1]}"
        before, _ = newest_album(self.args.library, key_value)
        cmd = [BEET, "-c", self.args.overlay, "import", "-q"]
        if kind == "loose":
            cmd.append("-A")
        cmd += ["--set", f"inbox={self.args.name}"]
        if re.fullmatch(r"\w+/\w+", key_value):
            cmd += ["--set", f"inbox_key={key_value}"]
        cmd.append(folder)
        outcome = ""
        CHILD = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            out, _ = CHILD.communicate(timeout=self.args.per_album)
            rc = CHILD.returncode
        except subprocess.TimeoutExpired:
            CHILD.kill()
            out, _ = CHILD.communicate()
            rc, outcome = -1, f"beets hann inte klart på {self.args.per_album} s"
        CHILD = None
        if out.strip():
            print(out.rstrip())
        if rc != 0 and not outcome:
            outcome = f"beets avslutade med {rc}"

        created, matched = newest_album(self.args.library, key_value)
        if created is not None and created != before:
            self.unify(created)
        how = "som det kom"
        if kind == "album" and matched:
            how = "MusicBrainz"
        left = 0
        for e, path in staged:
            if os.path.exists(path):
                left += 1
                self.hold(
                    e, outcome or "beets hoppade över det: finns albumet redan under ett annat namn?",
                    path,
                )
            else:
                self.record(e, "album" if kind == "album" else "löst", how)
        if left < len(staged):
            self.albums[kind, key_value] += 1
        label = "album" if kind == "album" else "löst"
        print(f"  {label}: {lead} — {album}: {len(staged) - left} importerade ({how}), {left} väntar")

    def run(self, entries):
        by_action = collections.defaultdict(list)
        scrubbed = 0
        for e in entries:
            if e["action"] in ("upgrade", "join", "album", "loose") and e["src"].lower().endswith(".m4a"):
                try:
                    scrubbed += scrub_purchase(e["src"])
                except Exception as error:
                    e["action"], e["late"] = "held", True
                    e["why"] = f"köparuppgifterna gick inte att ta bort: {error}"
            by_action[e["action"]].append(e)
        if scrubbed:
            print(f"  köparuppgifter borttagna ur {scrubbed} filer")

        for e in by_action["held"]:
            self.hold(e, e["why"], planned=not e.get("late"))
        for e in by_action["dup"]:
            os.remove(e["src"])
            self.record(e, "fanns", e["old"]["path"] if e.get("old") else e["why"])
        for e in by_action["upgrade"]:
            self.upgrade(e)
        for e in by_action["join"]:
            self.join(e)
        for album_id, ids in sorted(self.joined.items()):
            self.unify(album_id, ids)

        left = 0
        for kind in ("album", "loose"):
            groups = collections.defaultdict(list)
            for e in by_action[kind]:
                groups[e["key"]].append(e)
            for _, members in sorted(groups.items()):
                if self.args.budget and time.time() - self.started > self.args.budget:
                    left += len(members)
                    continue
                self.group(kind, members)

        self.manifest.close()
        prune(os.path.join(self.base, "incoming"))
        prune(os.path.join(self.base, "stage"))
        return left


def refuse_root(library):
    try:
        owner = os.stat(library).st_uid
    except OSError:
        return
    if os.geteuid() == 0 and owner != 0:
        sys.exit(
            f"körs som root men {library} ägs av uid {owner}: kör som bibliotekets ägare"
            " (s6-setuidgid abc env HOME=/config BEETSDIR=/config ...)"
        )


def count_held(base):
    total = 0
    for _, _, names in os.walk(os.path.join(base, "held")):
        total += len(names)
    return total


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", required=True, help="whose inbox: the directory under --root")
    ap.add_argument("--root", default="/data/staging/inbox")
    ap.add_argument("--state-dir", default="/config/inbox")
    ap.add_argument("--overlay", default="/config/inbox-overlay.yaml")
    ap.add_argument("--library", default=cp.LIBRARY)
    ap.add_argument("--music-root", default=cp.MUSIC_ROOT)
    ap.add_argument("--changes", default=cp.CHANGES)
    ap.add_argument("--upgrade-log", default="/config/chartpack-upgrades.tsv")
    ap.add_argument("--min-album", type=int, default=MIN_ALBUM)
    ap.add_argument("--quiet-minutes", type=int, default=10)
    ap.add_argument("--per-album", type=int, default=900, help="seconds one beets import may take")
    ap.add_argument("--budget", type=int, default=0, help="seconds after which no new album is started")
    ap.add_argument("--no-upgrade", action="store_true")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    cp.LIBRARY, cp.MUSIC_ROOT = args.library, args.music_root
    started = time.time()
    base = os.path.join(args.root, args.name)
    incoming = os.path.join(base, "incoming")
    if not os.path.isdir(incoming):
        print(f"inkorg {args.name}: {incoming} finns inte, inget att göra")
        return 0

    lock = None
    if args.apply:
        refuse_root(args.library)
        os.makedirs(args.state_dir, exist_ok=True)
        lock = cp.take_lock(os.path.join(args.state_dir, f"{args.name}.lock"))
        if lock is None:
            print(f"inkorg {args.name}: en annan körning pågår - avbryter")
            return 0
        signal.signal(signal.SIGTERM, _terminate)

    files, waiting = collect(incoming, args.quiet_minutes * 60)
    held_before = count_held(base)
    if not files:
        tail = f", {held_before} i väntmappen" if held_before else ""
        tail += f", {waiting} hämtas just nu" if waiting else ""
        print(f"inkorg {args.name}: inget nytt{tail}")
        return 0

    to_convert = [f for f in files if f[0].lower().endswith(TO_FLAC)]
    held, converted, unconverted = [], 0, 0
    if args.apply:
        deadline = started + args.budget if args.budget else 0
        files, held, converted, unconverted = convert(files, incoming, deadline)
    else:
        files = [f for f in files if f not in to_convert]
        for _, rel in to_convert:
            print(f"  GÖRS OM TILL FLAC {rel}")

    planner = Planner(args)
    if planner.journal_missing:
        print(f"VARNING stiljournal: {args.changes} saknas eller är tom - inga uppgraderingar görs")
    entries = planner.plan(files) + held
    show(entries, args.library)

    if not args.apply:
        counts = collections.Counter(e["action"] for e in entries)
        line = (
            f"inkorg {args.name}: {len(entries)} filer: {counts['album']} i nya album,"
            f" {counts['join']} kompletterar album, {counts['loose']} lösa,"
            f" {counts['dup']} finns redan, {counts['upgrade']} uppgraderar, {counts['held']} väntar"
        )
        if to_convert:
            line += f", {len(to_convert)} görs om till FLAC och planeras först då"
        print(line)
        print("TORRKÖRNING - inget ändrat. Kör med --apply.")
        return 0

    runner = Runner(args, planner, started)
    left = runner.run(entries) + unconverted
    for line in runner.held_lines:
        print(line)
    c = runner.count
    new_albums = sum(1 for kind, _ in runner.albums if kind == "album")
    joined_albums = sum(1 for kind, _ in runner.albums if kind == "join")
    imported = c["album"] + c["kompletterade"] + c["löst"]
    summary = (
        f"inkorg {args.name}: {imported} importerade ({c['album']} i {new_albums} nya album,"
        f" {c['kompletterade']} i {joined_albums} befintliga, {c['löst']} lösa),"
        f" {c['fanns']} fanns redan, {c['uppgraderad']} uppgraderade, {c['väntar']} väntar på dig"
    )
    alike = sum(1 for e in entries if e.get("similar"))
    if alike:
        summary += f", {alike} liknar spår som redan finns"
    if c["utgivningsdatum"]:
        summary += f", {c['utgivningsdatum']} äldre spår fick utgivningsdatum"
    if converted:
        summary += f", {converted} gjordes om till FLAC"
    if left:
        summary += f", {left} kvar till nästa körning"
    if waiting:
        summary += f", {waiting} hämtas just nu"
    held_now = count_held(base)
    if held_now > c["väntar"]:
        summary += f" ({held_now} totalt i väntmappen)"
    print(summary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
