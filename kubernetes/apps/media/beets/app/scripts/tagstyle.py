"""The music library's one tag style, as code.

The library has two populations. About two thirds were autotagged by beets
against MusicBrainz and follow MusicBrainz conventions. The rest -- chart packs
and spotDL downloads -- arrived with Spotify/Apple conventions and were imported
as-is. Navidrome's search folds case, accents and punctuation, so the spelling
difference never hid a song; what hid music was structure: "Molly Sandén, Victor
Leksell" filed as one artist that is neither of them, guests named in the title
instead of the artist field, editions baked into album names.

The owner chose MusicBrainz style for everything (2026-12-01). This file is that
decision made executable, so that a nightly import cannot drift away from it:

  title     no "feat." (guests live in the artist fields); version info in
            parentheses with generic words in lower case -- "(live at KAJ 10)",
            "(radio edit)", "(Tiësto remix)"; no remaster notes; no video junk
  artist    display string as credited, guests after "feat."; ARTISTS holds one
            entry per artist, which is what makes a song show up on each
            artist's page
  albumartist  the lead artist only, never the guests
  album     clean name; the edition goes in the version field
            (MUSICBRAINZ_ALBUMCOMMENT), which Navidrome shows next to the name
  type      album / single / ep / compilation on every release
  punctuation  typographic apostrophes and quotes, as MusicBrainz writes them

It has three modes. `report` reads a library database (a copy will do) and writes
what it would change; it never touches a file. `apply` runs inside the beets pod
and executes a plan that `report` wrote, so what was reviewed is what is applied.
`new` is the unattended one, run by the nightly import: it plans and applies in
one go, tags and file names, but only for tracks that were just imported. A track
that has been in the library for a day is out of its reach whatever it is asked
to do. Existing music is only ever reported, because Navidrome may know it by
now and a careless rename there costs playlists.

Whatever mode changes a field, the value it replaces goes into one append-only
file first (CHANGES below). That file is not only a record. The chart-pack
importer decides whether a song is already here by comparing a pack's tags with
the library's, and packs keep arriving in the form this style rewrites -- the
conversion dropped "- Remastered" from titles and moved "(feat. X)" into the
artist field, and a thousand tracks stopped looking like themselves. So the
importer reads this file and compares each track in the form it arrived in.
`backfill` wrote the conversion's own changes into it from the database backup.

Rules only fire when they are sure. A string that might be one band or two
artists ("Hall & Oates" when neither half is known) is left alone and listed for
review: a missed correction costs nothing, a wrong split invents an artist.
"""

import argparse
import collections
import json
import os
import re
import sqlite3
import sys
import unicodedata

# beets joins multi-valued fields with a backslash and U+2400 in its database.
MULTI = "\\␀"

# Every field the style has changed, with the value it held before: date, kind
# ("spår" or "album"), id, field, before, after. chartpack-import.py reads it.
CHANGES = "/config/tagstyle/andringar.tsv"

# --------------------------------------------------------------------------- text

_ASCII_PUNCT = str.maketrans({
    "’": "'", "‘": "'", "ʼ": "'", "“": '"', "”": '"',
    "‐": "-", "‑": "-", "–": "-", "…": "...", "″": '"',
})


def asciify(s):
    """Typographic punctuation back to keyboard characters, nothing else."""
    return (s or "").translate(_ASCII_PUNCT)


def fold(s):
    """Identity key for names: case, accents and punctuation do not count."""
    s = unicodedata.normalize("NFKD", asciify(s))
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    return "".join(c for c in s if c.isalnum())


def typographic(s):
    """Keyboard punctuation to the characters MusicBrainz uses.

    Deliberately timid about double quotes: a pair is converted only when it is
    the only pair in the string, because tags in the wild contain doubled and
    unbalanced quotes that no rule can pair correctly. Inch marks are not quotes
    at all: 7" and 12" get a double prime. Apostrophes are safe -- whatever is
    not one half of a quoted phrase is an elision ("Lovin'", "'Til").
    """
    if not s or ("'" not in s and '"' not in s and "..." not in s):
        return s
    s = s.replace("...", "…")
    quotes = [m.start() for m in re.finditer('"', s)]
    after_digit = [i > 0 and s[i - 1].isdigit() for i in quotes]
    if len(quotes) == 2 and not after_digit[0]:
        s = re.sub(r"\"([^\"]+)\"", "\u201c\\1\u201d", s)
    elif quotes and len(quotes) <= 2 and all(after_digit):
        s = s.replace('"', "\u2033")
    s = re.sub(r"(?<![\w'])'n'(?![\w'])", "’n’", s)
    s = re.sub(r"(?<!\w)'([^']*\s[^']*)'(?!\w)", "‘\\1’", s)
    return s.replace("'", "’")


# ------------------------------------------------------------------- artist names

# Anything that can stand between two artists in a tag. A name containing none of
# these is certainly a single artist, which is what makes it usable as evidence.
_ANY_SEP = re.compile(
    r",|/|;|&|\+|\b(?:feat|ft|featuring|with|vs|and|x)\b\.?|×", re.IGNORECASE
)
_FEAT_IN_ARTIST = re.compile(
    r"\s*[\(\[]?\s*\b(?:feat\.?|ft\.?|featuring)\s+(.+?)[\)\]]?\s*$", re.IGNORECASE
)
_SUFFIX_NOT_A_NAME = {"jr", "sr", "ii", "iii", "iv", "inc", "ltd", "esq"}


class Lexicon:
    """Which strings are known to be one artist, and how they are spelled.

    Two grades of evidence. A name MusicBrainz gave us is authoritative: it can
    veto a split ("Earth, Wind & Fire") and it supplies the spelling. A name that
    merely appears alone on some other track proves only that such an artist
    exists, which is enough to trust it as one half of a split.
    """

    # One artist each, whatever the punctuation suggests. Only needed for names
    # the library has no MusicBrainz-tagged release of.
    OWN_PUNCTUATION = (
        "Tyler, The Creator", "Earth, Wind & Fire", "Crosby, Stills & Nash",
        "Crosby, Stills, Nash & Young", "Emerson, Lake & Palmer", "Blood, Sweat & Tears",
        "Peter, Paul and Mary", "Car, the garden", "HUNTR/X",
    )

    def __init__(self):
        self.mb = {}
        self.solo = collections.defaultdict(collections.Counter)
        for name in self.OWN_PUNCTUATION:
            self.mb[fold(name)] = name

    @property
    def punct_names(self):
        """Every authoritative name containing a comma or slash, longest first."""
        if getattr(self, "_punct_n", None) != len(self.mb):
            self._punct = sorted(
                (n for n in self.mb.values() if "," in n or "/" in n), key=len, reverse=True
            )
            self._punct_n = len(self.mb)
        return self._punct

    def add_mb(self, name):
        if name and fold(name):
            self.mb.setdefault(fold(name), name)

    def add_solo(self, name):
        if name and fold(name) and not _ANY_SEP.search(name):
            self.solo[fold(name)][name] += 1

    def is_mb(self, name):
        return fold(name) in self.mb

    def known(self, name):
        f = fold(name)
        return bool(f) and (f in self.mb or f in self.solo)

    def spell(self, name):
        """MusicBrainz's spelling, but only across a punctuation-only difference.

        "Guns N' Roses" and "Guns N’ Roses" are one name typed two ways. "DIZZY"
        and "Dizzy" may be two artists, so a difference in case or accents is
        never resolved here.
        """
        canon = self.mb.get(fold(name))
        if canon and asciify(canon) == asciify(name):
            return canon
        return typographic(name)


_BRACKETED = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
_MASK = re.compile("\x00(\\d+)\x00")


def _split(seg, lex, trail, last_in_list=False):
    """One credit string -> the artists in it. Appends what it did to `trail`.

    A piece it cannot judge is returned whole and noted as "-unsure": the track
    keeps that piece as one name, exactly as it has it today, and the rest of
    the credit is still sorted out.
    """
    seg = seg.strip(" ,;/&")
    if not seg:
        return []
    if lex.is_mb(seg):
        return [seg]

    # A name that owns list punctuation ("Tyler, The Creator", "AC/DC") is
    # lifted out before any list is taken apart, wherever in the credit it is.
    low = seg.casefold()
    for name in lex.punct_names:
        at = low.find(name.casefold())
        if at >= 0:
            left, right = seg[:at], seg[at + len(name):]
            if (not left or left[-1] in " ,/;&") and (not right or right[0] in " ,/;&"):
                trail.append("own-name")
                return _split(left, lex, trail) + [name] + _split(right, lex, trail, last_in_list)

    # Nothing inside brackets is a separator: "Olly Alexander (Years & Years)",
    # "[THAI/ROM/ENG] PROXIE". Hide bracketed text while looking for lists.
    hidden = []

    def hide(m):
        hidden.append(m.group(0))
        return f"\x00{len(hidden) - 1}\x00"

    def show(text):
        return _MASK.sub(lambda m: hidden[int(m.group(1))], text).strip()

    masked = _BRACKETED.sub(hide, seg)
    if "(" in masked or ")" in masked or "[" in masked or "]" in masked:
        trail.append("bracket-unsure")  # unbalanced: do not guess
        return [seg]

    def known(piece):
        return lex.known(show(piece))

    def again(pieces, **kw):
        return [n for p in pieces for n in _split(show(p), lex, trail, **kw)]

    # Unambiguous list separators first.
    for pat, tag in ((r"\s*;\s*", "semi"), (r"\s+/\s+", "slash")):
        parts = [p for p in re.split(pat, masked) if p.strip()]
        if len(parts) > 1:
            trail.append(tag)
            return again(parts)

    tokens = [p.strip() for p in masked.split(",") if p.strip()]
    if len(tokens) == 2 and lex.known(f"{show(tokens[1])} {show(tokens[0])}"):
        # "Moore, Gary" is one man filed surname first, and Gary Moore is in
        # the library to prove it. It was split into "Moore" and "Gary" once.
        # Turning the name around is not this function's call, so the credit
        # stays as it is and is listed.
        trail.append("sortname-unsure")
        return [seg]
    if len(tokens) > 1:
        # Re-join the names that own a comma: "Sammy Davis, Jr." and "Car, the
        # garden". A capitalised "The X" after a comma is normally the next
        # artist ("Metro Boomin, The Weeknd"), but if neither side is known it
        # could be either.
        parts, i, doubt = [], 0, False
        while i < len(tokens):
            cur, nxt = tokens[i], tokens[i + 1] if i + 1 < len(tokens) else None
            if nxt and (fold(nxt) in _SUFFIX_NOT_A_NAME or nxt.startswith("the ")):
                cur, i = f"{cur}, {nxt}", i + 1
            elif nxt and nxt.startswith("The ") and not known(nxt) and not known(cur):
                doubt = True
            parts.append(cur)
            i += 1
        if doubt:
            trail.append("comma-unsure")
            return [seg]
        if len(parts) == 1:
            return [show(parts[0])]
        trail.append("comma" if any(known(p) for p in parts) else "comma-unknown")
        return again(parts[:-1]) + again(parts[-1:], last_in_list=True)

    if "/" in masked:
        # An ID3 list written without spaces. A short half that nothing else
        # vouches for is part of a name like Au/Ra, not an artist.
        parts = [p.strip() for p in masked.split("/") if p.strip()]
        if len(parts) > 1 and all(known(p) or len(fold(show(p))) >= 3 for p in parts):
            if len(parts) >= 3 or any(known(p) for p in parts):
                trail.append("slash")
                return again(parts)
            trail.append("slash-unsure")
        return [seg]

    # Weak joiners. "A & B" is a duo's name as often as it is two artists, so
    # split only on evidence: both halves exist on their own, or this is the
    # last entry of an Apple-style list ("A, B & C"). "X & The Y" is a band.
    for pat, tag in (
        (r"\s+&\s+", "amp"), (r"\s+(?:x|X|\u00d7)\s+", "x"), (r"\s+\+\s+", "plus"),
        (r"\s+vs\.?\s+", "vs"), (r"\s+with\s+", "with"), (r"\s+and\s+", "and"),
    ):
        parts = [p.strip() for p in re.split(pat, masked) if p.strip()]
        if len(parts) < 2:
            continue
        if any(p.lower().startswith(("the ", "his ", "her ", "friends")) for p in parts[1:]):
            return [seg]
        if all(known(p) for p in parts):
            trail.append(tag)
            return again(parts)
        if tag == "amp" and last_in_list:
            trail.append("amp-list")
            return [show(p) for p in parts]
        trail.append(f"{tag}-unsure")
        return [seg]
    return [seg]


def split_credit(credit, lex):
    """A credit string -> (leads, guests, trail)."""
    trail = []
    credit = (credit or "").strip()
    if lex.is_mb(credit):
        return [credit], [], ["mb-name"]
    guests = []
    m = _FEAT_IN_ARTIST.search(credit)
    if m and m.start() > 0:
        trail.append("feat")
        guests = _split(m.group(1), lex, trail)
        credit = credit[: m.start()]
    return _split(credit, lex, trail), guests, trail


def join_credit(leads, guests):
    def both(names):
        return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " & " + names[-1]

    return both(leads) + (" feat. " + both(guests) if guests else "")


def unique(names):
    seen, out = set(), []
    for n in names:
        if fold(n) and fold(n) not in seen:
            seen.add(fold(n))
            out.append(n)
    return out


# ------------------------------------------------------------------------- titles

# Words that describe a version rather than name something. In MusicBrainz style
# they are lower case inside the parentheses.
#
# Two grades, because half of them are also ordinary words. "Remix" can only be
# a version note. "Long", "club" and "live" are also lyrics: "(All Night Long)",
# "(In Da Club)", "(Long Live)". A weak word is therefore lowered only next to a
# strong one ("long version", "club mix") or when the note is nothing but one of
# the short phrases listed below.
_STRONG = {
    "remix", "mix", "edit", "version", "ver.", "ver", "remaster", "remastered", "instrumental",
    "acoustic", "demo", "karaoke", "mono", "stereo", "reprise", "interlude", "skit", "acapella",
    "medley", "rework", "bootleg", "mashup", "rehearsal", "outtake", "re-recording",
}
_WEAK = {
    "live", "radio", "single", "album", "original", "bonus", "track", "vocal", "extended", "dub",
    "intro", "outro", "explicit", "clean", "club", "video", "piano", "alternate", "alternative",
    "stripped", "orchestral", "mixed", "slowed", "reverb", "session", "recording", "dance",
    "main", "short", "long", "full", "vivo", "cappella", "up", "sped", "ao", "en", "a",
}
_WHOLE_NOTES = {
    "live", "radio", "single", "album", "original", "bonus", "bonus track", "vocal", "extended",
    "dub", "intro", "outro", "explicit", "clean", "video", "piano", "alternate", "alternative",
    "stripped", "orchestral", "mixed", "sped up", "slowed", "slowed reverb", "ao vivo", "en vivo",
    "a cappella", "session", "live session",
}
_AFTER_LIVE = {"at", "in", "from", "on"}
_FILLER = re.compile(r"[\d'’\"″.:/+&-]+s?")

_REMASTER_ONLY = re.compile(
    r"^(?:\d{4}\s+)?(?:digital(?:ly)?\s+)?remaster(?:ed)?(?:\s+(?:version|edition|album version))?"
    r"(?:\s+\d{4})?$",
    re.IGNORECASE,
)
_JUNK = {
    "officialvideo", "officialmusicvideo", "officialaudio", "officiallyricvideo", "lyricvideo",
    "lyrics", "lyric", "audio", "musikvideo", "videooficial", "videoclip", "visualizer",
    "officialvisualizer", "hd", "hq", "4k", "officialhdvideo", "musicvideo", "officialmv", "mv",
    "officiallyrics", "lyricsvideo", "officialvisualiser", "visualiser",
}
_FEAT_IN_TITLE = re.compile(
    r"\s*[\(\[]\s*(?:feat\.?|ft\.?|featuring)\s+([^()\[\]]+)[\)\]]", re.IGNORECASE
)
_FEAT_BARE = re.compile(r"\s+(?:feat\.|ft\.|featuring)\s+([^()\[\]]+?)\s*(?=$|[\(\[]|\s-\s)", re.IGNORECASE)
_WITH_IN_TITLE = re.compile(r"\s*[\(\[]\s*with\s+([^()\[\]]+)[\)\]]", re.IGNORECASE)
_TRAILING_GROUP = re.compile(r"\s*[\(\[]([^()\[\]]*)[\)\]]\s*$")
_DASH_SUFFIX = re.compile(r"^(.*\S)\s+[-–—]\s+(\S.*)$")


def _lower_version_words(text):
    """Lower-case the generic words of a version note; leave names alone.

    A remixer's name is not generic even when it is made of generic words:
    "(Radio Slave Remix)" must become "(Radio Slave remix)". So only the run of
    version words at the very end is touched, read backwards until the first
    word that is something else, plus a leading "Live at / in / from".

    Returns (text, is_a_version_note).
    """
    words = text.split(" ")
    out = list(words)
    run, strong, i = [], False, len(words) - 1
    while i >= 0:
        w = words[i].strip(",;").casefold()
        if w in _STRONG:
            run.append(i)
            strong = True
        elif w in _WEAK:
            run.append(i)
        elif not (_FILLER.fullmatch(words[i]) or w == "and"):
            break
        i -= 1
    whole = i < 0
    phrase = " ".join(words[j].strip(",;").casefold() for j in sorted(run))
    hit = bool(run) and (strong or (whole and phrase in _WHOLE_NOTES))
    if hit:
        for j in run:
            out[j] = words[j].lower()

    first = words[0].casefold() if words else ""
    if first in ("live", "recorded") and len(words) > 1 and words[1].casefold() in _AFTER_LIVE:
        out[0], out[1] = words[0].lower(), words[1].lower()
        hit = True
    if first == "from" and len(words) > 1 and words[1][:1] in "\"'“‘":
        out[0] = "from"
        hit = True
    return " ".join(out), hit


def is_version_note(text):
    return bool(_REMASTER_ONLY.match(text.strip())) or _lower_version_words(text)[1]


def clean_title(title):
    """Version formatting only. Returns (new_title, rules_fired).

    Guests are handled by the caller, because pulling "(feat. X)" out of a title
    is only right if X ends up in the artist list.
    """
    rules = []
    t = title.strip()

    # "Song - Radio Edit" -> "Song (Radio Edit)", but only when what follows the
    # dash describes a version. "Mosasaurus - havets skräck" is just a title.
    m = _DASH_SUFFIX.match(t)
    if m and m.group(1).count("(") == m.group(1).count(")") and "(" not in m.group(2):
        base, suffix = m.group(1), m.group(2).strip()
        if is_version_note(suffix) and not re.match(r"(?:feat\.?|ft\.?|featuring)\s", suffix, re.I):
            t = f"{base} ({suffix})"
            rules.append("dash")

    # Walk the parenthesised groups at the end of the title, last one first.
    tail = []
    while True:
        m = _TRAILING_GROUP.search(t)
        if not m:
            break
        inner, opener = m.group(1).strip(), t[m.start():].lstrip()[:1]
        t = t[: m.start()]
        if fold(inner) in _JUNK:
            rules.append("junk")
            continue
        if _REMASTER_ONLY.match(inner):
            rules.append("remaster")
            continue
        lowered, hit = _lower_version_words(inner)
        if hit:
            if lowered != inner:
                rules.append("case")
            if opener == "[":
                rules.append("bracket")
            tail.append(f"({lowered})")
        else:
            tail.append(f"({inner})" if opener == "(" else f"[{inner}]")
    t = t.rstrip()
    if not t:  # the whole title was a parenthesis; leave such oddities alone
        return title, []
    return " ".join([t] + tail[::-1]), sorted(set(rules))


def guests_in_title(title):
    """-> (title without guest credits, [guest credit strings], [with-credit strings])."""
    feats, withs = [], []

    def take(m):
        feats.append(m.group(1).strip())
        return ""

    def take_bare(m):
        # "Robin Schulz Feat. Jasmine Thompson°-°Sun Goes Down" is a whole
        # credit-and-title pasted into the title field, not a guest list.
        guest = m.group(1).strip()
        if len(guest.split()) > 8 or not re.fullmatch(r"[\w .,&'\u2019$+!/-]+", guest):
            return m.group(0)
        feats.append(guest)
        return ""

    t = _FEAT_IN_TITLE.sub(take, title)
    t = _FEAT_BARE.sub(take_bare, t)
    if feats and t.count(")") > t.count("(") and t.rstrip().endswith(")"):
        t = t.rstrip()[:-1]  # the credit sat inside a doubled bracket
    withs = [m.group(1).strip() for m in _WITH_IN_TITLE.finditer(t)]
    return re.sub(r"\s{2,}", " ", t).strip(), feats, withs


# ------------------------------------------------------------------------- albums

_EDITION = re.compile(
    r"\b(deluxe|remaster(ed)?|expanded|anniversary|collector'?s?|limited|reissue|bonus track|"
    r"special edition|legacy edition|platinum edition|tour edition|super deluxe|complete edition|"
    r"(explicit|clean|international|intl|u\.?s\.?|uk|japan(ese)?|standard|extended|digital) "
    r"(version|edition|download|release))\b",
    re.IGNORECASE,
)
_EDITION_WORDS = {
    "deluxe", "edition", "version", "remaster", "remastered", "expanded", "anniversary", "limited",
    "reissue", "bonus", "track", "tracks", "special", "explicit", "clean", "international",
    "standard", "extended", "digital", "download", "release", "super", "complete", "legacy",
    "platinum", "tour", "original", "album", "mix",
}
_APPLE_KIND = re.compile(r"\s+-\s+(Single|EP)$")


def clean_album(album):
    """-> (name, edition or None, kind or None, rules).

    Real names stack these: "Thriller (25th Anniversary) [Deluxe Edition]",
    "Wish - Single - Single". So the tail is peeled until nothing more comes off.
    """
    rules, kind, editions = [], None, []
    a = album.strip()
    while True:
        m = _APPLE_KIND.search(a)
        if m and a[: m.start()].strip():
            kind = kind or m.group(1).lower()
            a = a[: m.start()].rstrip()
            rules.append("apple-kind")
            continue
        m = _TRAILING_GROUP.search(a)
        if m and a[: m.start()].strip():
            inner = m.group(1).strip()
            if _EDITION.search(inner):
                words = [w.lower() if w.strip(".,").casefold() in _EDITION_WORDS else w for w in inner.split(" ")]
                editions.insert(0, " ".join(words))
                a = a[: m.start()].rstrip()
                rules.append("edition")
                continue
            if fold(inner) in _JUNK:
                a = a[: m.start()].rstrip()
                rules.append("junk")
                continue
        break
    return a, (", ".join(editions) or None), kind, sorted(set(rules))


# ------------------------------------------------------------------------- report

ITEM_COLS = (
    "id, album_id, path, title, artist, artists, albumartist, album, mb_trackid, comp, year, "
    "track, tracktotal, format, length, added"
)


def load(db_path):
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    items = [dict(r) for r in db.execute(f"SELECT {ITEM_COLS} FROM items")]
    albums = {
        r["id"]: dict(r)
        for r in db.execute(
            "SELECT id, album, albumartist, albumartists, albumdisambig, albumtype, albumtypes, "
            "comp, year, mb_albumid FROM albums"
        )
    }
    for it in items:
        it["path"] = os.fsdecode(it["path"]) if it["path"] else ""
        it["names"] = [n for n in (it["artists"] or "").split(MULTI) if n]
        it["mb"] = bool(it["mb_trackid"])
    return items, albums


def build_lexicon(items, albums):
    lex = Lexicon()
    for it in items:
        if it["mb"]:
            for n in it["names"]:
                lex.add_mb(n)
            if len(it["names"]) <= 1:
                lex.add_mb(it["artist"])
    for al in albums.values():
        if al["mb_albumid"]:
            for n in (al["albumartists"] or "").split(MULTI):
                lex.add_mb(n)
    for it in items:
        lex.add_solo(it["artist"])
        for n in it["names"]:
            lex.add_solo(n)
    return lex


# Marks a piece of a credit that was left whole because it could be one name
# or several. It is listed for review; everything else on the track proceeds.
_UNSURE = "-unsure"


def plan_item(it, lex):
    """-> (changes {field: (old, new)}, rules, review notes)."""
    changes, rules, review = {}, [], []
    title = it["title"] or ""
    if not title:
        return changes, rules, review

    stripped, feats, withs = guests_in_title(title)

    if it["mb"]:
        # MusicBrainz already decided who the artists are; only the form is ours.
        if feats:
            review.append("mb-title-has-feat")
            stripped = title
        new_title, trules = clean_title(stripped)
        rules += trules
    else:
        if len(it["names"]) > 1:
            # The file already lists its artists one by one. Trust that list,
            # and read only who is a guest off the display string: whoever is
            # named after its "feat.".
            leads, guests, trail = list(it["names"]), [], ["artists-tag"]
            for k in range(1, len(leads)):
                # Our own display strings are leads then guests, in list order.
                if join_credit(leads[:-k], leads[-k:]) == it["artist"]:
                    leads, guests = leads[:-k], leads[-k:]
                    break
            else:
                m = _FEAT_IN_ARTIST.search(it["artist"] or "")
                if m and m.start() > 0:
                    after = {fold(x) for x in re.split(r",|&|\band\b", m.group(1))}
                    guests = [n for n in leads[1:] if fold(n) in after]
                    leads = [n for n in leads if n not in guests]
        else:
            leads, guests, trail = split_credit(it["artist"], lex)
        for f in feats:
            guests += _split(f, lex, trail)
        # "(with X)" is a credit only if X is an artist: one already on the
        # track, or a name known well enough to rule out "(With You)".
        kept_with = False
        for w in withs:
            ws = _split(w, lex, [])
            credited = all(fold(x) in {fold(n) for n in leads + guests} for x in ws)
            if not credited and all(lex.is_mb(x) or (lex.known(x) and " " in x.strip()) for x in ws):
                leads = leads + ws
                credited = True
                rules.append("with-add")
            if credited:
                stripped = re.sub(r"\s*[\(\[]\s*with\s+" + re.escape(w) + r"[\)\]]", "", stripped, flags=re.I)
                rules.append("with")
                it.setdefault("with_stripped", []).append(w)
            else:
                kept_with = True
        if kept_with:
            review.append("title-with-unknown")

        unsure = [t for t in trail if t.endswith(_UNSURE)]
        if unsure:
            review.append("artist:" + "+".join(sorted(set(unsure))))
        leads = unique(lex.spell(n) for n in leads)
        guests = [g for g in unique(lex.spell(n) for n in guests) if fold(g) not in {fold(n) for n in leads}]
        # A guest named in the title is a guest even if the artist tag listed
        # everybody as equals, which is how Spotify writes it.
        named = {fold(x) for f in feats for x in _split(f, lex, [])}
        if named and len(leads) > 1:
            moved = [n for n in leads[1:] if fold(n) in named]
            leads = [n for n in leads if n not in moved]
            guests = unique(moved + guests)
        names = leads + guests
        if names:
            if feats:
                rules.append("feat")
            display = join_credit(leads, guests)
            if names != it["names"]:
                changes["artists"] = (it["names"], names)
                if len(names) > 1 and len(it["names"]) <= 1:
                    rules.append("split:" + "+".join(sorted({t for t in trail if t != "in-list"})))
            if display != it["artist"]:
                changes["artist"] = (it["artist"], display)
        new_title, trules = clean_title(stripped)
        rules += trules

    typo = typographic(new_title)
    if typo != new_title:
        rules.append("typo")
    if typo != title:
        changes["title"] = (title, typo)
    return changes, sorted(set(rules)), review


def plan_album(al, tracks, lex):
    changes, rules, review = {}, [], []
    name = al["album"] or ""
    if not name:
        return changes, rules, review
    mb = bool(al["mb_albumid"])
    new_name, edition, kind = name, None, None
    if not mb:
        # A single is named after its song, guest credit included. The credit
        # leaves the album name exactly when it left the title.
        base = name
        if any("feat" in t.get("rules", ()) for t in tracks) and _FEAT_IN_TITLE.search(base):
            base = re.sub(r"\s{2,}", " ", _FEAT_IN_TITLE.sub("", base)).strip() or name
        for w in {w for t in tracks for w in t.get("with_stripped", ())}:
            base = re.sub(r"\s*[\(\[]\s*with\s+" + re.escape(w) + r"[\)\]]", "", base, flags=re.I).strip() or base
        if base != name:
            rules.append("guest")
        new_name, edition, kind, arules = clean_album(base)
        rules += arules
        if len(tracks) == 1 and tracks[0].get("new_title"):
            # A release named after its one song is that song's single. Give
            # its name the same treatment the title got, so the two cannot
            # drift apart: "One More Time [Quarterhead Remix]" next to
            # "One More Time (Quarterhead remix)". The album keeps its own
            # letter case; only the form follows.
            as_title = clean_title(new_name)[0]
            if fold(as_title) == fold(tracks[0]["new_title"]):
                if as_title != new_name:
                    rules.append("follows-title")
                new_name, edition = as_title, None
                rules = [r for r in rules if r not in ("edition", "junk")]
        if edition and not al["albumdisambig"]:
            changes["albumdisambig"] = ("", edition)

        aa = al["albumartist"] or ""
        various = al["comp"] or fold(aa) in ("variousartists", "various", "va", "blandadeartister")
        if aa and not various:
            leads, guests, trail = split_credit(aa, lex)
            if any(t.endswith(_UNSURE) for t in trail):
                review.append("albumartist:" + "+".join(sorted({t for t in trail if t.endswith(_UNSURE)})))
            lead = lex.spell(leads[0]) if leads else aa
            if lead != aa:
                changes["albumartist"] = (aa, lead)
                rules.append("albumartist")
            if [lead] != [n for n in (al["albumartists"] or "").split(MULTI) if n]:
                changes["albumartists"] = ([n for n in (al["albumartists"] or "").split(MULTI) if n], [lead])

        if not al["albumtype"]:
            one = len(tracks) == 1
            total = max((t["tracktotal"] or 0) for t in tracks) if tracks else 0
            if various:
                kind = "compilation"
            elif kind is None and re.search(r"\bE\.?P\.?$", new_name):
                kind = "ep"
            elif (
                kind is None and one and total <= 3 and not edition
                and (tracks[0]["track"] or 0) <= 1
                and fold(new_name) == fold(_bare(tracks[0].get("new_title") or tracks[0]["title"] or ""))
            ):
                # One song, numbered 1, on a release named after it. A title
                # track from deeper in an album fails the numbering test.
                kind = "single"
            elif kind is None:
                kind = "album"
            # beets and MusicBrainz file a compilation as an album whose second
            # type is "compilation"; the first type is what `albumtype` holds.
            types = ["album", "compilation"] if kind == "compilation" else [kind]
            changes["albumtype"] = ("", types[0])
            changes["albumtypes"] = ([n for n in (al.get("albumtypes") or "").split(MULTI) if n], types)
            rules.append("type")

    typo = typographic(new_name)
    if typo != new_name:
        rules.append("typo")
    if typo != name:
        changes["album"] = (name, typo)
    return changes, sorted(set(rules)), review


def _bare(title):
    """A title without its trailing version notes, for comparing with an album name."""
    while True:
        m = _TRAILING_GROUP.search(title)
        if not m or not title[: m.start()].strip():
            return title
        title = title[: m.start()]


def plan_library(items, albums, lex):
    """Plan every track and album, repeating until the plan stops changing.

    Splitting "A, B" teaches the lexicon that B exists, which can settle a
    doubtful "B & C" elsewhere. One pass would therefore leave work for the next
    run to discover, and a nightly job that keeps finding new changes in an
    untouched library cannot be told apart from one that is broken. So the
    names a round produces are fed back in and the round is repeated until it
    learns nothing new; the result is a plan that leaves nothing behind.
    """
    for _ in range(6):
        result = _plan_round(items, albums, lex)
        before = len(lex.solo)
        for p in result[0].values():
            for name in p["changes"].get("artists", ((), ()))[1]:
                lex.add_solo(name)
        if len(lex.solo) == before:
            break
    return result


def _plan_round(items, albums, lex):
    by_album = collections.defaultdict(list)
    plan_items, plan_albums, review_rows = {}, {}, []
    rule_count, rule_samples = collections.Counter(), collections.defaultdict(list)

    for it in items:
        it.pop("with_stripped", None)
        changes, rules, review = plan_item(it, lex)
        it["new_title"] = changes["title"][1] if "title" in changes else it["title"]
        it["rules"] = rules
        by_album[it["album_id"]].append(it)
        if changes:
            plan_items[it["id"]] = {"path": it["path"], "mb": it["mb"], "rules": rules, "changes": changes}
        for r in rules:
            key = r
            rule_count["item:" + key] += 1
            if len(rule_samples["item:" + key]) < 400:
                rule_samples["item:" + key].append((it, changes))
        for r in review:
            review_rows.append(("item", it["id"], r, it["artist"], it["title"], it["album"]))

    for aid, al in albums.items():
        changes, rules, review = plan_album(al, by_album.get(aid, []), lex)
        if changes:
            plan_albums[aid] = {"rules": rules, "changes": changes, "tracks": len(by_album.get(aid, []))}
        for r in rules:
            rule_count["album:" + r] += 1
            if len(rule_samples["album:" + r]) < 400:
                rule_samples["album:" + r].append((al, changes))
        for r in review:
            review_rows.append(("album", aid, r, al["albumartist"], "", al["album"]))
    return plan_items, plan_albums, review_rows, rule_count, rule_samples, by_album


def report(args):
    _not_as_root(args.library)
    items, albums = load(args.library)
    lex = build_lexicon(items, albums)
    plan_items, plan_albums, review_rows, rule_count, rule_samples, by_album = plan_library(items, albums, lex)

    os.makedirs(args.out, exist_ok=True)
    with open(os.path.join(args.out, "plan.json"), "w", encoding="utf-8") as fh:
        json.dump({"items": plan_items, "albums": plan_albums}, fh, ensure_ascii=False)
    with open(os.path.join(args.out, "andringar-spar.tsv"), "w", encoding="utf-8") as fh:
        fh.write("id\tmusicbrainz\tregler\tfält\tföre\tefter\n")
        for iid, p in sorted(plan_items.items()):
            for field, (old, new) in p["changes"].items():
                fh.write(f"{iid}\t{int(p['mb'])}\t{','.join(p['rules'])}\t{field}\t{_show(old)}\t{_show(new)}\n")
    with open(os.path.join(args.out, "andringar-album.tsv"), "w", encoding="utf-8") as fh:
        fh.write("album_id\tspår\tregler\tfält\tföre\tefter\n")
        for aid, p in sorted(plan_albums.items()):
            for field, (old, new) in p["changes"].items():
                fh.write(f"{aid}\t{p['tracks']}\t{','.join(p['rules'])}\t{field}\t{_show(old)}\t{_show(new)}\n")
    with open(os.path.join(args.out, "granska.tsv"), "w", encoding="utf-8") as fh:
        fh.write("typ\tid\torsak\tartist\ttitel\talbum\n")
        for row in sorted(review_rows, key=lambda r: (r[2], str(r[3]))):
            fh.write("\t".join(str(x) for x in row) + "\n")

    touched = set(plan_items)
    for aid in plan_albums:
        touched.update(t["id"] for t in by_album.get(aid, []))
    print(f"spår: {len(items)}  album: {len(albums)}  kända artistnamn: {len(lex.mb)} (MusicBrainz) + {len(lex.solo)} (ensamma)")
    print(f"spår med ändring i egna fält: {len(plan_items)}   album med ändring: {len(plan_albums)}")
    print(f"filer som skrivs om totalt: {len(touched)}")
    print(f"för granskning (ändras inte): {len(review_rows)}")
    print()
    for key, n in sorted(rule_count.items()):
        print(f"{n:7d}  {key}")
    if args.samples:
        import random

        rnd = random.Random(1)
        for key in sorted(rule_samples):
            print(f"\n=== {key} ({rule_count[key]})")
            for obj, changes in rnd.sample(rule_samples[key], min(args.samples, len(rule_samples[key]))):
                for field, (old, new) in changes.items():
                    print(f"   {field:13s} {_show(old)}  ->  {_show(new)}")
    rc = collections.Counter(r[2].split(":")[0] + ":" + r[2].split(":")[-1] if ":" in r[2] else r[2] for r in review_rows)
    print("\ngranskningsorsaker:", dict(rc.most_common(12)))
    # One line a nightly job can put in its log as it stands.
    print(
        f"avviker från stilen: {len(plan_items)} spår, {len(plan_albums)} album"
        f" ({len(touched)} filer); för granskning: {len(review_rows)}"
    )
    return 0


def _show(v):
    return " · ".join(v) if isinstance(v, list) else str(v)


# -------------------------------------------------------------------------- apply


def apply(args):
    """Execute a reviewed plan through beets, so its database and the files agree.

    Tags and file names are deliberately two separate runs. Navidrome follows a
    track through a retag or through a rename, but not through both in one scan;
    it would see a deleted song and a new one, and playlists would lose it. So:
    `apply` (tags only), let Navidrome scan, then `apply --move`, scan again.

    The full library is hours of writes over NFS, so the run must survive being
    cut off. Every finished unit -- an album with its tracks, or a lone track --
    is noted in a journal the moment its files are written, and a rerun skips
    what the journal lists. A unit the database already shows as changed but the
    journal does not is one that died between the two; its files are written
    again, which is harmless.
    """
    plan = json.load(open(args.plan, encoding="utf-8"))
    only = set(json.load(open(args.only))) if args.only else None

    # Renames follow a reviewed list (--moves): item id -> the exact place it may
    # go to. Anything else stays put, and so does a listed track whose target
    # is no longer what the list says or has been taken in the meantime.
    allowed = None
    if args.moves:
        allowed = {
            int(i): d.encode("utf-8", "surrogateescape")
            for i, d in json.load(open(args.moves, encoding="utf-8")).items()
        }

    count = _execute(
        plan, only, allowed, move=args.move, journal_path=args.journal, windows=args.quiet,
        stop_file=args.stop_file, changes_path=None if args.move else args.changes,
    )
    return 1 if count["fel"] else 0


_AUDIO = (".mp3", ".flac", ".opus", ".m4a", ".ogg", ".wav", ".aac", ".wma", ".ape",
          ".wv", ".aiff", ".aif", ".mp4", ".mpc", ".dsf")
_IMAGE = (".jpg", ".jpeg", ".png")


def _execute(plan, only, allowed, move, journal_path=None, windows=None, stop_file=None,
             lib=None, whole_albums_only=False, deadline=None, done=None, changes_path=None):
    """Carry out one pass of a plan: the tags, or (move) the file names.

    -> the counters, by the Swedish names the summary line prints them under.
    `done`, if given, collects the journal key of every unit that was finished.
    `changes_path` is the file every replaced value is appended to before the
    field is set; a pass that cannot open it changes nothing.
    """
    import time

    from beets import config, ui

    if lib is None:
        config.read()
        lib = ui._open_library(config)
    _not_as_root(os.fsdecode(lib.path))

    finished = set()
    if journal_path and os.path.exists(journal_path):
        finished = set(open(journal_path, encoding="utf-8").read().split())
    journal = open(journal_path, "a", encoding="utf-8") if journal_path else None
    phase = "m" if move else "t"
    count = collections.Counter()
    started = time.time()
    changes_log = _open_changes(changes_path) if changes_path else None
    stamp = time.strftime("%F %T")

    def note(key):
        if done is not None:
            done.add(key)
        if journal:
            journal.write(key + "\n")
            journal.flush()

    def progress():
        n = count["klara"] + count["redan"]
        if n and n % 500 == 0:
            rate = count["filer"] / max(time.time() - started, 1)
            print(f"  {n} enheter, {count['filer']} filer, {rate:.1f} filer/s", flush=True)

    def set_fields(obj, changes, label):
        """-> False if the library no longer matches what the plan was written for."""
        if all(_same(_current(obj, f), new) for f, (_, new) in changes.items()):
            return True  # already carries the new values
        stale = [
            f for f, (old, new) in changes.items()
            if not _same(_current(obj, f), old) and not _same(_current(obj, f), new)
        ]
        if stale:
            print(f"  HOPPAR {label}: ändrat sedan rapporten ({', '.join(stale)})", flush=True)
            return False
        if changes_log:
            # Before the store, not after: a line too many says a value was
            # replaced by itself, a line too few loses the value for good.
            kind, oid = label.split()
            for f, (_, new) in changes.items():
                _log_change(changes_log, stamp, kind, oid, f, _current(obj, f), new)
            changes_log.flush()
        for f, (_, new) in changes.items():
            obj[f] = new
        obj.store()
        return True

    def rename(item):
        before = item.path
        dest = item.destination()
        if dest == before:
            return
        if not os.path.exists(before) and os.path.exists(dest):
            # An earlier run renamed the file and was cut off before the
            # database heard of it. Record where the file is; do not move.
            item.path = dest
            item.store()
            count["lagade"] += 1
            count["flyttade"] += 1
            return
        if allowed is not None:
            want = allowed.get(item.id)
            if want is None:
                count["kvar"] += 1
                return
            if want != dest:
                count["avvek"] += 1
                print(f"  KVAR spår {item.id}: målet är inte längre det granskade", flush=True)
                return
        if os.path.exists(dest):
            # beets would file it as "name.1.ext"; that is a duplicate to look
            # at, not a name to hand out unasked.
            count["upptagen"] += 1
            print(f"  KVAR spår {item.id}: målet finns redan", flush=True)
            return
        item.move()
        item.store()
        count["flyttade"] += item.path != before

    def finish(item):
        try:
            if move:
                rename(item)
            elif not item.try_write():
                count["fel"] += 1
            count["filer"] += 1
        except sqlite3.OperationalError:
            raise  # a busy database is the caller's to wait out, not a bad file
        except Exception as e:  # one unwritable file must not strand the rest
            count["fel"] += 1
            print(f"  FEL spår {item.id}: {e}", flush=True)

    def bring_covers(came_from):
        """Cover images beets does not know about follow the album they sit with.

        `came_from` maps an old folder to the folders its tracks went to. Only
        a folder that has given up all its music, to one single place, is
        emptied; anything else is left exactly as it is.
        """
        from beets import util

        for old, new_dirs in came_from.items():
            try:
                if len(new_dirs) != 1 or not os.path.isdir(old):
                    continue
                new = next(iter(new_dirs))
                names = os.listdir(old)
                if any(os.path.isdir(os.path.join(old, n)) for n in names):
                    continue
                lower = [os.fsdecode(n).lower() for n in names]
                if any(n.endswith(_AUDIO) for n in lower):
                    continue
                for n, low in zip(names, lower):
                    target = os.path.join(new, n)
                    if low.endswith(_IMAGE) and not os.path.exists(target):
                        os.rename(os.path.join(old, n), target)
                        count["omslag"] += 1
                util.prune_dirs(old, lib.directory)
            except OSError as e:
                print(f"  VARNING omslag i {os.fsdecode(old)}: {e}", flush=True)

    # The nightly import writes the same database. Between units the run steps
    # aside for the windows it is given, and a unit that still meets a locked
    # database is simply done again: every step in it is safe to repeat.
    quiet = []
    for w in (windows or "").split(","):
        if w.strip():
            a, b = w.strip().split("-")
            quiet.append(tuple(int(x[:2]) * 60 + int(x[3:5]) for x in (a, b)))

    def hold():
        if stop_file and os.path.exists(stop_file):
            # A clean way out: between units nothing is half written.
            print(f"stoppfil {stop_file} finns - avslutar efter {count['klara']} enheter", flush=True)
            raise SystemExit(3)
        waited = False
        while True:
            now = time.localtime()
            minute = now.tm_hour * 60 + now.tm_min
            if not any(a <= minute < b for a, b in quiet):
                break
            if not waited:
                print(f"  väntar på tyst fönster sedan {time.strftime('%H:%M')}", flush=True)
                waited = True
            time.sleep(30)
        if waited:
            print(f"  fortsätter {time.strftime('%H:%M')}", flush=True)

    def attempt(fn, *a):
        for n in range(40):
            try:
                return fn(*a)
            except sqlite3.OperationalError as e:
                count["låst"] += 1
                print(f"  databasen upptagen ({e}), försök {n + 1}", flush=True)
                time.sleep(15)
        raise SystemExit("databasen förblev låst i tio minuter")

    in_planned_album = set()

    def one_album(aid, p):
        album = lib.get_album(int(aid))
        if album is None:
            count["borta"] += 1
            return
        tracks = list(album.items())
        in_planned_album.update(str(t.id) for t in tracks)
        if only is not None and not any(t.id in only for t in tracks):
            return
        if whole_albums_only and any(t.id not in only for t in tracks):
            # The caller vouched for an album made of its own tracks only. If
            # it is not, something changed underneath; the others are not ours.
            count["blandade"] += 1
            print(f"  HOPPAR album {aid}: har spår utanför urvalet", flush=True)
            return
        key = f"{phase}a{aid}"
        if key in finished:
            count["redan"] += 1
            return
        if not move:
            if changes_log and "albumartist" in p["changes"]:
                # An album hands its artist down to its tracks. Say so track by
                # track: albums get merged and split, a track keeps its id.
                for t in tracks:
                    if not _same(t.albumartist, p["changes"]["albumartist"][1]):
                        _log_change(changes_log, stamp, "spår", t.id, "albumartist",
                                    t.albumartist, p["changes"]["albumartist"][1])
            if not set_fields(album, p["changes"], f"album {aid}"):
                count["hoppade"] += 1
                return
            tracks = list(album.items())  # reload: the album just changed them
            for t in tracks:
                tp = plan["items"].get(str(t.id))
                if tp and not set_fields(t, tp["changes"], f"spår {t.id}"):
                    count["hoppade"] += 1
        came_from = collections.defaultdict(set)
        for t in tracks:
            t.load()
            before = t.path
            finish(t)
            if move and t.path != before:
                came_from[os.path.dirname(before)].add(os.path.dirname(t.path))
        if came_from:
            bring_covers({o: n for o, n in came_from.items() if n != {o}})
        note(key)
        count["klara"] += 1
        progress()

    def one_item(iid, p):
        if iid in in_planned_album or (only is not None and int(iid) not in only):
            return
        key = f"{phase}i{iid}"
        if key in finished:
            count["redan"] += 1
            return
        item = lib.get_item(int(iid))
        if item is None:
            count["borta"] += 1
            return
        if not move and not set_fields(item, p["changes"], f"spår {iid}"):
            count["hoppade"] += 1
            return
        item.load()
        finish(item)
        note(key)
        count["klara"] += 1
        progress()

    def out_of_time():
        # The same clean way out as the stop file, for a caller with a deadline
        # of its own: a nightly job that is killed mid-write leaves a torn file.
        if deadline and not count["avbruten"] and time.time() >= deadline:
            count["avbruten"] = 1
            print(f"  tidsbudgeten är slut - avslutar efter {count['klara']} enheter", flush=True)
        return bool(count["avbruten"])

    for aid, p in plan["albums"].items():
        if out_of_time():
            break
        hold()
        attempt(one_album, aid, p)
    for iid, p in plan["items"].items():
        if out_of_time():
            break
        hold()
        attempt(one_item, iid, p)

    mins = (time.time() - started) / 60
    print(
        f"{'filnamn' if move else 'taggar'}: {count['klara']} enheter klara, {count['filer']} filer"
        + (
            f", {count['flyttade']} flyttade ({count['lagade']} lagade), {count['omslag']} omslag medflyttade,"
            f" {count['kvar']} utanför listan, {count['avvek']} avvek, {count['upptagen']} upptagna"
            if move else ""
        )
        + f", {count['redan']} redan klara, {count['hoppade']} hoppade, {count['borta']} borta,"
        f" {count['fel']} fel, {count['låst']} omtag för låst databas, {mins:.0f} min",
        flush=True,
    )
    return count


# ---------------------------------------------------------------------------- new


def new(args):
    """Bring tracks that were just imported into the style: tags, then names.

    Both in one go, which `apply` never does. Navidrome loses a track that is
    retagged and renamed between two of its scans -- but only a track it has
    met, and what this handles came in minutes ago. A chart track the hourly
    scan did catch in between shows up as a new song and leaves a "missing"
    row behind; with no playlists and no play counts yet, that is all it
    costs. (A MusicBrainz-tagged track is followed by its recording id either
    way.) Waiting for the next scan instead would mean knowing when it runs,
    and that moves every time Navidrome restarts.

    Because it runs unattended, the limits are in the code and not in the
    caller's care:

      * Only tracks added within --max-age hours are new. Anything older is
        skipped and said so, whatever ids were asked for.
      * An album is changed only if every track in it is new. A new track
        that joined an older album gets its own fields; the album's stay as
        they are and turn up in the nightly report instead.
      * Only a file whose tags this run rewrote is renamed, and only where
        that is plainly safe (_safe_renames). Whatever stays behind keeps
        its import name, with the reason logged.

    Without --apply it only prints what it would do.
    """
    import time

    from beets import config, ui

    config.read()
    lib = ui._open_library(config)
    library = os.fsdecode(lib.path)
    _not_as_root(library)
    started = time.time()
    items, albums = load(library)
    by_id = {it["id"]: it for it in items}

    if args.after_id is not None:
        asked = {i for i in by_id if i > args.after_id}
    else:
        asked = _ids(args.ids)
    gone = sorted(asked - by_id.keys())
    oldest = started - args.max_age * 3600
    aged = sorted(i for i in asked & by_id.keys() if (by_id[i]["added"] or 0) < oldest)
    ids = asked - set(gone) - set(aged)
    if gone:
        print(f"  HOPPAR {len(gone)} id som inte finns i biblioteket: {_some(gone)}")
    if aged:
        print(
            f"  HOPPAR {len(aged)} spår som legat i biblioteket längre än {args.max_age:g} h:"
            f" de är inte nya och ändras bara efter granskning ({_some(aged)})"
        )
    if not ids:
        print("taggstil nya: 0 spår, 0 omtaggade, 0 omdöpta, 0 kvar på importnamnet, 0 fel")
        return 0

    lex = build_lexicon(items, albums)
    plan_items, plan_albums, review_rows, _, _, by_album = plan_library(items, albums, lex)
    todo = {"items": {str(i): p for i, p in plan_items.items() if i in ids}, "albums": {}}
    whole = set()
    for aid, tracks in by_album.items():
        mine = {t["id"] for t in tracks}
        if aid is None or not mine & ids:
            continue
        if mine <= ids:
            whole.add(aid)
            if aid in plan_albums:
                todo["albums"][str(aid)] = plan_albums[aid]
        elif aid in plan_albums:
            print(f"  LÄMNAR album {aid}: har äldre spår, albumfälten rapporteras bara")
    rewritten = {int(i) for i in todo["items"]}
    for aid in todo["albums"]:
        rewritten.update(t["id"] for t in by_album[int(aid)])

    for kind, key in (("album", "albums"), ("spår", "items")):
        for oid, p in sorted(todo[key].items(), key=lambda kv: int(kv[0])):
            for field, (old, wanted) in p["changes"].items():
                print(f"  {kind} {oid}  {field}: {_show(old)}  ->  {_show(wanted)}")
    for kind, oid, why, artist, title, album in review_rows:
        if (oid in ids) if kind == "item" else (oid in whole):
            print(f"  GRANSKA {'spår' if kind == 'item' else 'album'} {oid}: {why} ({artist} | {title or album})")
    print(
        f"nya spår: {len(ids)}, varav {len(rewritten)} filer att tagga om"
        f" ({len(todo['items'])} spår och {len(todo['albums'])} album med ändring)",
        flush=True,
    )

    if not args.apply:
        print("TORRKÖRNING, inget ändrat. Filnamnen följer taggarna och räknas ut när de är skrivna.")
        return 0

    deadline = started + args.budget if args.budget else None
    done = set()
    tags = _execute(
        todo, ids, None, move=False, lib=lib, whole_albums_only=True, deadline=deadline, done=done,
        changes_path=args.changes,
    )
    retagged = {int(key[2:]) for key in done if key.startswith("ti")}
    for key in done:
        if key.startswith("ta"):
            retagged.update(t["id"] for t in by_album[int(key[2:])])

    # Names follow for the files just rewritten and for no others. Where beets
    # would put a track also depends on its neighbours: seven tracks imported
    # the morning of the conversion sat under "Album [album]" while beets, one
    # sibling album later, wanted "Album [2020]". A track whose own tags were
    # already right is not moved for that.
    allowed, units, kept = _safe_renames(lib, ids, retagged)
    for label, why, n in kept:
        print(f"  KVAR {label}: {why}", flush=True)
    names = _execute(units, ids, allowed, move=True, lib=lib, whole_albums_only=True)

    stayed = sum(n for _, _, n in kept) + names["upptagen"] + names["avvek"]
    errors = tags["fel"] + names["fel"] + tags["hoppade"] + tags["blandade"] + names["blandade"]
    print(
        f"taggstil nya: {len(ids)} spår, {tags['filer']} omtaggade, {names['flyttade']} omdöpta,"
        f" {stayed} kvar på importnamnet, {errors} fel"
        + (", avbruten av tidsbudgeten" if tags["avbruten"] else ""),
        flush=True,
    )
    return 1 if errors else 4 if tags["avbruten"] else 0


def _safe_renames(lib, ids, touched):
    """Which of the tracks just retagged may take the name their tags now ask for.

    beets computes a destination for anything; whether going there is wise is
    another matter. The library-wide rename met hundreds of cases where it was
    not: two tracks wanting one name, an album headed for a folder that holds
    another, a duplicate that would be filed under beets' internal album number.
    So the rule for new music is the one that run settled on. An album changes
    folder as a whole or not at all, and only into free space. That takes an
    album that is new in every track and was restyled as an album; any other
    track is renamed inside the folder it is in, or stays as it is.

    -> ({item id: destination}, the plan for the rename pass, [(what, why, files)])
    """
    tracks = [t for t in (lib.get_item(i) for i in sorted(touched)) if t is not None]
    want = {}
    for t in tracks:
        dest = t.destination()
        if dest != t.path:
            want[t.id] = dest
    claimed = collections.Counter(want.values())

    by_album = collections.defaultdict(list)
    for t in tracks:
        by_album[t.album_id].append(t)
    units = []  # (label, album id, tracks, may change folder)
    for aid, members in by_album.items():
        album = lib.get_album(aid) if aid is not None else None
        every = {t.id for t in album.items()} if album is not None else set()
        if every and every <= ids and every <= touched:
            units.append((f"album {aid}", aid, members, True))
        else:
            # A track outside any album has no folder of its own to keep.
            units += [(f"spår {t.id}", aid, [t], aid is None) for t in members]

    def new_folders(members):
        return {os.path.dirname(want[t.id]) for t in members if t.id in want} - {
            os.path.dirname(t.path) for t in members
        }

    headed = collections.Counter(
        d for _, aid, members, free in units if free and aid is not None for d in new_folders(members)
    )

    allowed, plan, kept = {}, {"albums": {}, "items": {}}, []
    for label, aid, members, free in units:
        moves = [(t, want[t.id]) for t in members if t.id in want]
        if not moves:
            continue
        why = []
        if any(claimed[d] > 1 for _, d in moves):
            why.append("flera spår vill ha samma filnamn")
        # A missing source with the target in place is a rename that was cut
        # off; _execute records it rather than moving anything.
        if any(os.path.exists(d) and os.path.exists(t.path) for t, d in moves):
            why.append("målet finns redan")
        there = new_folders(members)
        if there and not free:
            why.append("albumet flyttar inte som helhet, så spåret lämnar inte sin mapp")
        elif there and aid is not None:
            if any(headed[d] > 1 for d in there):
                why.append("flera album vill till samma mapp")
            if any(_has_music(d) for d in there):
                why.append("målmappen har redan musik")
            if any(re.search(rb" \[%d\]( \(\d{4}\))?$" % aid, d) for d in there):
                why.append("samma artist och albumnamn som ett annat album, trolig dubblett")
        if why:
            kept.append((label, "; ".join(why), len(moves)))
            continue
        allowed.update((t.id, d) for t, d in moves)
        if label.startswith("album"):
            plan["albums"][str(aid)] = {"changes": {}}
        else:
            plan["items"].update((str(t.id), {"changes": {}}) for t, _ in moves)
    return allowed, plan, kept


def _has_music(folder):
    try:
        return any(os.fsdecode(n).lower().endswith(_AUDIO) for n in os.listdir(folder))
    except OSError:
        return False


def _ids(text):
    """"12,13,14", or the name of a JSON file holding a list of item ids."""
    if os.path.exists(text):
        return {int(i) for i in json.load(open(text))}
    return {int(i) for i in text.split(",") if i.strip()}


def _some(ids):
    return ", ".join(str(i) for i in ids[:10]) + (" ..." if len(ids) > 10 else "")


def _open_changes(path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fresh = not os.path.exists(path) or os.path.getsize(path) == 0
    fh = open(path, "a", encoding="utf-8", newline="\n")
    if fresh:
        fh.write("datum\ttyp\tid\tfält\tföre\tefter\n")
    return fh


def _log_change(fh, stamp, kind, oid, field, before, after):
    # One change, one line: a tab or a line break inside a tag would cut it in two.
    cells = [re.sub(r"[\t\r\n]", " ", _show(v)) for v in (before, after)]
    fh.write(f"{stamp}\t{kind}\t{oid}\t{field}\t{cells[0]}\t{cells[1]}\n")


def backfill(args):
    """Write into the change log what the style changed before the log existed.

    The library was converted on 2026-12-02 and the log was added two days
    later, so the conversion's 44,000 retagged tracks were missing from it. Their
    old values are in the database backup taken before the run; this compares
    such a backup with the library and logs every artist, album artist, title
    and album name that differs, dated as the backup is. A field the log already
    covers is left to the earlier entry, so run it oldest backup first.

    Reads both databases, appends to the log, touches nothing else.
    """
    import time

    _not_as_root(args.library)
    old = sqlite3.connect(f"file:{args.before}?mode=ro", uri=True)
    now = sqlite3.connect(f"file:{args.library}?mode=ro", uri=True)
    stamp = time.strftime("%F %T", time.localtime(os.path.getmtime(args.before)))

    have = set()
    if os.path.exists(args.changes):
        with open(args.changes, encoding="utf-8", newline="\n") as fh:
            for line in fh:
                cols = line.rstrip("\n").split("\t")
                if len(cols) == 6:
                    have.add((cols[1], cols[2], cols[3]))

    rows, count = [], collections.Counter()
    for kind, table, fields in (
        ("album", "albums", ("albumartist", "album")),
        ("spår", "items", ("artist", "albumartist", "title")),
    ):
        was = {r[0]: r[1:] for r in old.execute(f"SELECT id, {', '.join(fields)} FROM {table}")}
        for r in now.execute(f"SELECT id, {', '.join(fields)} FROM {table}"):
            if r[0] not in was:
                continue
            for field, before, after in zip(fields, was[r[0]], r[1:]):
                if (before or "") == (after or ""):
                    continue
                if (kind, str(r[0]), field) in have:
                    count["redan loggade"] += 1
                    continue
                rows.append((kind, r[0], field, before or "", after or ""))
                count[f"{kind} {field}"] += 1
    for key, n in sorted(count.items()):
        print(f"{n:7d}  {key}")
    if not args.apply:
        print(f"TORRKÖRNING: {len(rows)} rader skulle läggas till i {args.changes}, daterade {stamp}")
        return 0
    with _open_changes(args.changes) as fh:
        for kind, oid, field, before, after in rows:
            _log_change(fh, stamp, kind, oid, field, before, after)
    print(f"{len(rows)} rader tillagda i {args.changes}, daterade {stamp}")
    return 0


def last_id(args):
    """The newest track's id: note it before an import, and `new --after-id` knows what came in."""
    db = sqlite3.connect(f"file:{args.library}?mode=ro", uri=True)
    print(db.execute("SELECT COALESCE(MAX(id), 0) FROM items").fetchone()[0])
    return 0


def _not_as_root(library):
    """Refuse to leave root-owned files next to a library that is not root's.

    A plain `kubectl exec` is root in the beets pod. One log file written that
    way stopped the chart-pack step for a night, because the import job runs as
    the library's owner and could no longer open it.
    """
    try:
        owner = os.stat(library).st_uid
    except OSError:
        return
    if hasattr(os, "geteuid") and os.geteuid() == 0 and owner != 0:
        sys.exit(
            f"körs som root men {library} ägs av uid {owner}: kör som bibliotekets ägare"
            " (s6-setuidgid abc env HOME=/config BEETSDIR=/config ...)"
        )


def _current(obj, field):
    v = obj.get(field)
    if isinstance(v, (list, tuple)):
        return list(v)
    return v if v is not None else ""


def _same(current, planned_old):
    """Is the library still in the state the plan was written against?"""
    empty = (None, "", [], ())
    if current in empty and planned_old in empty:
        return True
    if isinstance(current, list) and isinstance(planned_old, list):
        # Twenty tracks carry a list with an empty last entry ("The Orb" + "");
        # the report never saw the empty one, so do not let it count as a change.
        return [v for v in current if v] == [v for v in planned_old if v]
    return current == planned_old


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("report", help="write what would change; touches nothing")
    r.add_argument("--library", default="/config/library.db")
    r.add_argument("--out", required=True)
    r.add_argument("--samples", type=int, default=0, help="print this many examples per rule")
    a = sub.add_parser("apply", help="execute a plan written by report (run as abc in the beets pod)")
    a.add_argument("--plan", required=True)
    a.add_argument("--only", help="JSON list of item ids to restrict the run to")
    a.add_argument("--move", action="store_true", help="second pass: rename files to match the new tags")
    a.add_argument("--journal", help="file recording finished units, so a cut-off run can resume")
    a.add_argument("--moves", help="with --move: JSON map of item id to the reviewed target path; nothing else is renamed")
    a.add_argument("--quiet", help="local-time windows to wait out between units, e.g. 12:55-13:45,05:55-06:40")
    a.add_argument("--stop-file", default="/config/tagstyle.stop", help="create this file to end the run cleanly between units")
    a.add_argument("--changes", default=CHANGES, help="file that every replaced value is appended to")
    n = sub.add_parser("new", help="style freshly imported tracks, tags and file names (run as abc in the beets pod)")
    which = n.add_mutually_exclusive_group(required=True)
    which.add_argument("--after-id", type=int, help="every track with a higher id than this (see last-id)")
    which.add_argument("--ids", help="item ids, comma-separated, or a JSON file holding a list of them")
    n.add_argument("--apply", action="store_true", help="write; without it only print what would change")
    n.add_argument("--max-age", type=float, default=24, help="hours since import after which a track is no longer new (default 24)")
    n.add_argument("--budget", type=int, default=0, help="seconds after which the tag pass stops cleanly between units")
    n.add_argument("--changes", default=CHANGES, help="file that every replaced value is appended to")
    b = sub.add_parser("backfill", help="log what differs between an older copy of the database and the library")
    b.add_argument("--before", required=True, help="a database backup from before the changes")
    b.add_argument("--library", default="/config/library.db")
    b.add_argument("--changes", default=CHANGES)
    b.add_argument("--apply", action="store_true", help="write; without it only count")
    i = sub.add_parser("last-id", help="print the highest item id; touches nothing")
    i.add_argument("--library", default="/config/library.db")
    args = ap.parse_args()
    return {"report": report, "apply": apply, "new": new, "last-id": last_id, "backfill": backfill}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
