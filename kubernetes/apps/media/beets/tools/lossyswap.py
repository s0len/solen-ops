#!/usr/bin/env python3
"""Swap lossy tracks for the lossless copies that have arrived beside them.

Navidrome's playlists, play counts, stars, ratings and play history point at a
track's id. Replacing an MP3 with a FLAC therefore means moving every such
reference from the old id to the new one before the old file goes away.

A lossy track is swapped only when a lossless track with the same title (or the
same disc and track number and a similar title) and the same length within
three seconds exists under the same album artist and album name, and the two
albums share at least half of either one. A lossy track without such a twin is
left alone, and a lossless track is never replaced.

A lossless file is not always the better one: a FLAC can hold the sound in
mono, another mix, or another version under the same title. Such a pair is
named in a list given to plan with --leave, one old track per line as its path,
a tab, and why. Those tracks stay as they are.

Nothing here changes anything by itself. The steps, in order:

    fetch    copy the tables this needs out of the running Navidrome (read-only)
    plan     pair the tracks; write rapport.txt, plan.json, byt.sql, rensa.sql
    -- read rapport.txt, back up navidrome.db, then in the Navidrome pod:
    --   sqlite3 -bail /data/navidrome.db < byt.sql
    retire   in the beets pod: move the old files to a holding folder and take
             them out of the beets library (dry run unless --apply)
    -- let Navidrome scan, then in the Navidrome pod:
    --   sqlite3 -bail /data/navidrome.db < rensa.sql
    verify   fetch again and check that nothing points at an old track
"""

import argparse
import datetime
import difflib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import unicodedata
from collections import Counter, defaultdict

LOSSLESS_SUFFIX = {"flac", "ape", "wav", "aiff", "aif", "wv", "dsf", "dff"}
LOSSLESS_CODEC = {"ALAC", "FLAC", "APE", "WAV", "AIFF", "WAVPACK"}
AUDIO_SUFFIX = LOSSLESS_SUFFIX | {"mp3", "m4a", "mp4", "aac", "ogg", "opus", "wma", "mpc"}
WINDOW = 3.0

TABLES = {
    "media_file": ["id", "path", "title", "album", "album_id", "album_artist", "artist",
                   "disc_number", "track_number", "duration", "suffix", "codec", "bit_rate",
                   "size", "missing", "created_at"],
    "playlist": ["id", "name", "owner_id", "song_count"],
    "playlist_tracks": ["id", "playlist_id", "media_file_id"],
    "user": ["id", "user_name"],
    "annotation": ["user_id", "item_id", "item_type", "play_count", "play_date", "rating",
                   "starred", "starred_at", "rated_at"],
    "bookmark": ["user_id", "item_id", "item_type"],
    "scrobbles": ["media_file_id", "user_id"],
    "playqueue": ["id", "items"],
}


def is_lossless(row):
    return (row["suffix"] or "").lower() in LOSSLESS_SUFFIX or (row["codec"] or "").upper() in LOSSLESS_CODEC


def norm(text):
    folded = unicodedata.normalize("NFKD", text or "").casefold()
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    folded = folded.replace("&", " and ")
    words = re.sub(r"[^\w]+", " ", folded).strip()
    return words or folded.strip()


def group_key(row):
    return ((row["album_artist"] or "").casefold().strip(), (row["album"] or "").casefold().strip())


def pair_group(olds, news):
    """Give each lossy track its best lossless twin, or none. Returns {old index: (new index, how, delta)}."""
    weight = Counter(n["album_id"] for n in news)
    candidates = []
    for oi, old in enumerate(olds):
        for ni, new in enumerate(news):
            delta = abs((old["duration"] or 0) - (new["duration"] or 0))
            if delta > WINDOW:
                continue
            if norm(old["title"]) == norm(new["title"]):
                how = "titel"
            elif (old["track_number"] and old["track_number"] == new["track_number"]
                  and (old["disc_number"] or 1) == (new["disc_number"] or 1)
                  and difflib.SequenceMatcher(None, norm(old["title"]), norm(new["title"])).ratio() >= 0.5):
                how = "plats"
            else:
                continue
            candidates.append((how != "titel", -weight[new["album_id"]], delta, oi, ni, how))
    best = {}
    for _, _, delta, oi, ni, how in sorted(candidates):
        best.setdefault(oi, (ni, how, delta))
    return same_album(olds, news, best)


def same_album(olds, news, best):
    """Keep a pairing only where the two albums share at least half of either one.

    Two compilations with the same name can have one hit in common. Taking that
    track out of the lossy one would leave it a track short for no album gained.
    """
    shared = Counter((olds[oi]["album_id"], news[ni]["album_id"]) for oi, (ni, _, _) in best.items())
    old_size = Counter(o["album_id"] for o in olds)
    new_size = Counter(n["album_id"] for n in news)
    return {oi: hit for oi, hit in best.items()
            if 2 * shared[(olds[oi]["album_id"], news[hit[0]]["album_id"])]
            >= min(old_size[olds[oi]["album_id"]], new_size[news[hit[0]]["album_id"]])}


def rows(con, sql, *params):
    con.row_factory = sqlite3.Row
    return con.execute(sql, params).fetchall()


def read_leave(path):
    """The old tracks to leave alone, as {path: why}."""
    leave = {}
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.rstrip("\n")
            if not line.strip() or line.startswith("#"):
                continue
            rel, _, why = line.partition("\t")
            leave[rel.strip()] = why.strip()
    return leave


def build_plan(con, since=None, leave=None):
    tracks = rows(con, f"select {', '.join(TABLES['media_file'])} from media_file where missing = 0")
    groups = defaultdict(lambda: ([], []))
    per_album = Counter()
    for t in tracks:
        per_album[t["album_id"]] += 1
        groups[group_key(t)][1 if is_lossless(t) else 0].append(t)

    pairs, unpaired, waiting, strangers = [], [], 0, 0
    for key in sorted(groups):
        olds, news = groups[key]
        if not olds or not news or not key[1]:
            continue
        if since and not any((n["created_at"] or "") >= since for n in news):
            waiting += 1
            continue
        best = pair_group(olds, news)
        if not best:
            strangers += 1
            continue
        for oi, old in enumerate(olds):
            if oi in best:
                ni, how, delta = best[oi]
                pairs.append({"old": dict(old), "new": dict(news[ni]), "how": how, "delta": round(delta, 2)})
            else:
                unpaired.append(dict(old))

    leave = leave or {}
    left = [dict(p, why=leave[p["old"]["path"]]) for p in pairs if p["old"]["path"] in leave]
    pairs = [p for p in pairs if p["old"]["path"] not in leave]
    unmatched = sorted(set(leave) - {p["old"]["path"] for p in left})

    old_ids = {p["old"]["id"] for p in pairs}
    retired = Counter(p["old"]["album_id"] for p in pairs)
    album_swap = {}
    for album_id, n in retired.items():
        if n < per_album[album_id]:
            continue
        target = Counter(p["new"]["album_id"] for p in pairs if p["old"]["album_id"] == album_id).most_common(1)[0][0]
        if target != album_id:
            album_swap[album_id] = target

    users = {u["id"]: u["user_name"] for u in rows(con, "select id, user_name from user")}
    new_of = {p["old"]["id"]: p["new"]["id"] for p in pairs}
    in_list = defaultdict(set)
    entries = []
    for e in rows(con, "select t.id as pos, t.playlist_id, t.media_file_id, p.name, p.owner_id "
                       "from playlist_tracks t join playlist p on p.id = t.playlist_id"):
        in_list[e["playlist_id"]].add(e["media_file_id"])
        if e["media_file_id"] in old_ids:
            entries.append({"playlist_id": e["playlist_id"], "playlist": e["name"],
                            "owner": users.get(e["owner_id"], "?"), "pos": e["pos"], "old": e["media_file_id"]})
    for e in entries:
        e["doubles"] = new_of[e["old"]] in in_list[e["playlist_id"]]
    played = [dict(a, user=users.get(a["user_id"], "?")) for a in rows(
        con, "select user_id, item_id, item_type, play_count, rating, starred from annotation")
        if (a["item_type"] == "media_file" and a["item_id"] in old_ids)
        or (a["item_type"] == "album" and a["item_id"] in album_swap)]
    history = sum(1 for s in rows(con, "select media_file_id from scrobbles") if s["media_file_id"] in old_ids)
    marks = sum(1 for b in rows(con, "select item_id, item_type from bookmark")
                if b["item_type"] == "media_file" and b["item_id"] in old_ids)
    queued = sorted({i for q in rows(con, "select items from playqueue")
                     for i in (q["items"] or "").split(",") if i in old_ids})
    return {
        "created": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "since": since, "pairs": pairs, "unpaired": unpaired, "left": left, "leave_unmatched": unmatched,
        "album_swap": album_swap,
        "entries": entries, "played": played, "history": history, "bookmarks": marks,
        "queued": queued, "waiting_groups": waiting, "stranger_groups": strangers,
    }


def clock(seconds):
    seconds = int(round(seconds or 0))
    return f"{seconds // 60}:{seconds % 60:02d}"


def kind(track):
    return f"{track['suffix']} {track['bit_rate']} kbps"


def report(plan):
    pairs, unpaired = plan["pairs"], plan["unpaired"]
    by_old = {p["old"]["id"]: p for p in pairs}
    albums = sorted({(p["old"]["album_artist"], p["old"]["album"]) for p in pairs})
    lists = sorted({(e["playlist"], e["owner"]) for e in plan["entries"]})
    out = [
        f"UPPBYTE, torrkörning {plan['created']}",
        "Inget är ändrat. Det här är vad som skulle hända.",
        "",
        f"Album med spår att byta:         {len(albums)}",
        f"Spår som byts mot förlustfritt:   {len(pairs)}",
        f"  varav parade på plats+längd:    {sum(1 for p in pairs if p['how'] == 'plats')}",
        f"Gamla spår utan tvilling (kvar):  {len(unpaired)}",
        f"Undantagna enligt listan (kvar):  {len(plan['left'])}",
        f"Spellisteposter som flyttas:      {len(plan['entries'])} i {len(lists)} listor",
        f"Spelningar/stjärnor som följer med: {len(plan['played'])} rader, "
        f"{sum(a['play_count'] or 0 for a in plan['played'])} spelningar",
        f"Spelhistorik som följer med:      {plan['history']} rader",
        f"Bokmärken som följer med:         {plan['bookmarks']}",
        f"Album vars spelningar flyttas:    {len(plan['album_swap'])}",
    ]
    if plan["since"]:
        out.append(f"Avgränsning: bara album där en förlustfri kopia kommit in sedan {plan['since']} "
                   f"({plan['waiting_groups']} äldre blandade album lämnas)")
    if plan["stranger_groups"]:
        out.append(f"Album med både lossy och förlustfria spår men inget gemensamt spår: {plan['stranger_groups']} (lämnas)")
    out += ["", "== Spellisteposter som flyttas"]
    for e in sorted(plan["entries"], key=lambda e: (e["owner"], e["playlist"], e["pos"])):
        p = by_old[e["old"]]
        note = "  OBS: den nya låten finns redan i listan, den blir dubbel" if e["doubles"] else ""
        out.append(f"  {e['playlist']} ({e['owner']}) #{e['pos']}: {p['old']['artist']} – {p['old']['title']}"
                   f"  [{kind(p['old'])} → {kind(p['new'])}]{note}")
    out += ["", "== Spelningar, stjärnor och betyg som följer med"]
    for a in sorted(plan["played"], key=lambda a: (a["user"], a["item_type"], a["item_id"])):
        what = by_old[a["item_id"]]["old"]["title"] if a["item_type"] == "media_file" else "(albumet)"
        out.append(f"  {a['user']}: {what}  spelningar={a['play_count'] or 0}"
                   f" stjärna={'ja' if a['starred'] else 'nej'} betyg={a['rating'] or 0}")
    out += ["", "== Par där titeln skiljer (parade på skiva, spårnummer och längd) – läs dessa"]
    for p in pairs:
        if p["how"] == "plats":
            out.append(f"  {p['old']['album_artist']} – {p['old']['album']} #{p['old']['track_number']}: "
                       f"{p['old']['title']!r} → {p['new']['title']!r}  (Δ {p['delta']} s)")
    out += ["", "== Undantagna enligt listan (har en förlustfri tvilling men byts inte)"]
    for p in sorted(plan["left"], key=lambda p: (p["old"]["album_artist"] or "", p["old"]["album"] or "",
                                                 p["old"]["disc_number"] or 0, p["old"]["track_number"] or 0)):
        out.append(f"  {p['old']['album_artist']} – {p['old']['album']} #{p['old']['track_number']}: "
                   f"{p['old']['title']}  [{kind(p['old'])}, {kind(p['new'])}]: {p['why']}")
    if plan["leave_unmatched"]:
        out.append(f"  OBS: {len(plan['leave_unmatched'])} rader i listan matchade inget par:")
        out += [f"    {rel}" for rel in plan["leave_unmatched"]]
    out += ["", "== Gamla spår utan förlustfri tvilling (ligger kvar orörda)"]
    for t in sorted(unpaired, key=lambda t: (t["album_artist"] or "", t["album"] or "", t["disc_number"] or 0,
                                              t["track_number"] or 0)):
        out.append(f"  {t['album_artist']} – {t['album']} #{t['track_number']}: {t['title']} "
                   f"({kind(t)}, {clock(t['duration'])})")
    out += ["", "== Alla par, album för album"]
    last = None
    for p in sorted(pairs, key=lambda p: (p["old"]["album_artist"] or "", p["old"]["album"] or "",
                                          p["new"]["disc_number"] or 0, p["new"]["track_number"] or 0)):
        head = (p["old"]["album_artist"], p["old"]["album"])
        if head != last:
            out.append(f"-- {head[0]} – {head[1]}")
            last = head
        out.append(f"   {p['old']['title']}  {kind(p['old'])} {clock(p['old']['duration'])}"
                   f"  →  {kind(p['new'])} {clock(p['new']['duration'])}  [{p['how']}]")
        out.append(f"      bort: {p['old']['path']}")
        out.append(f"      kvar: {p['new']['path']}")
    return "\n".join(out) + "\n"


def q(value):
    return "'" + str(value).replace("'", "''") + "'"


def values(table, tuples, size=400):
    out = []
    for i in range(0, len(tuples), size):
        chunk = ",\n  ".join("(" + ", ".join(q(v) for v in t) + ")" for t in tuples[i:i + size])
        out.append(f"INSERT INTO {table} VALUES\n  {chunk};")
    return out


NOW = "strftime('%Y-%m-%d %H:%M:%f', 'now') || '000000+00:00'"


def carry(item_type, swap):
    """Move one kind of annotation from old ids to new, adding to whatever the new one already has."""
    c = f"carried_{item_type}"
    mine = f"c.user_id = annotation.user_id AND c.item_id = annotation.item_id"
    return [
        f"CREATE TEMP TABLE {c} AS SELECT a.user_id AS user_id, s.new AS item_id,",
        "    sum(coalesce(a.play_count, 0)) AS play_count, max(a.play_date) AS play_date,",
        "    max(coalesce(a.rating, 0)) AS rating, max(coalesce(a.starred, 0)) AS starred,",
        "    max(a.starred_at) AS starred_at, max(a.rated_at) AS rated_at",
        f"  FROM annotation a JOIN {swap} s ON s.old = a.item_id WHERE a.item_type = {q(item_type)}",
        "  GROUP BY a.user_id, s.new;",
        "INSERT OR IGNORE INTO annotation (user_id, item_id, item_type, play_count, rating, starred)",
        f"  SELECT user_id, item_id, {q(item_type)}, 0, 0, 0 FROM {c};",
        "UPDATE annotation SET",
        f"  play_count = coalesce(play_count, 0) + (SELECT c.play_count FROM {c} c WHERE {mine}),",
        f"  play_date = nullif(max(coalesce(play_date, ''), coalesce((SELECT c.play_date FROM {c} c WHERE {mine}), '')), ''),",
        f"  rating = CASE WHEN coalesce(rating, 0) > 0 THEN rating ELSE (SELECT c.rating FROM {c} c WHERE {mine}) END,",
        f"  starred = max(coalesce(starred, 0), (SELECT c.starred FROM {c} c WHERE {mine})),",
        f"  starred_at = nullif(max(coalesce(starred_at, ''), coalesce((SELECT c.starred_at FROM {c} c WHERE {mine}), '')), ''),",
        f"  rated_at = nullif(max(coalesce(rated_at, ''), coalesce((SELECT c.rated_at FROM {c} c WHERE {mine}), '')), '')",
        f"WHERE item_type = {q(item_type)} AND EXISTS (SELECT 1 FROM {c} c WHERE {mine});",
        f"DELETE FROM annotation WHERE item_type = {q(item_type)} AND item_id IN (SELECT old FROM {swap});",
    ]


def swap_sql(plan):
    pairs = plan["pairs"]
    out = [
        f"-- lossyswap {plan['created']}: {len(pairs)} spår. Kör med: sqlite3 -bail /data/navidrome.db < byt.sql",
        ".bail on",
        "PRAGMA busy_timeout = 15000;",
        "BEGIN IMMEDIATE;",
        "CREATE TEMP TABLE swap (old TEXT PRIMARY KEY, new TEXT NOT NULL, old_path TEXT NOT NULL, new_path TEXT NOT NULL);",
        *values("swap", [(p["old"]["id"], p["new"]["id"], p["old"]["path"], p["new"]["path"]) for p in pairs]),
        "CREATE TEMP TABLE swap_album (old TEXT PRIMARY KEY, new TEXT NOT NULL);",
        *values("swap_album", sorted(plan["album_swap"].items())),
        "CREATE TEMP TABLE guard (what TEXT NOT NULL, ok INTEGER NOT NULL CHECK (ok = 1));",
        "INSERT INTO guard SELECT 'varje spår finns kvar på samma plats som i planen',",
        "  (SELECT count(*) FROM swap s JOIN media_file o ON o.id = s.old AND o.missing = 0 AND o.path = s.old_path",
        "     JOIN media_file n ON n.id = s.new AND n.missing = 0 AND n.path = s.new_path) = (SELECT count(*) FROM swap);",
        "CREATE TEMP TABLE touched AS SELECT DISTINCT playlist_id FROM playlist_tracks WHERE media_file_id IN (SELECT old FROM swap);",
        "CREATE TEMP TABLE before AS SELECT count(*) AS entries FROM playlist_tracks;",
        "UPDATE playlist_tracks SET media_file_id = (SELECT new FROM swap WHERE old = playlist_tracks.media_file_id)",
        "  WHERE media_file_id IN (SELECT old FROM swap);",
        "SELECT 'spellisteposter flyttade', changes();",
        *carry("media_file", "swap"),
        *carry("album", "swap_album"),
        "UPDATE scrobbles SET media_file_id = (SELECT new FROM swap WHERE old = scrobbles.media_file_id)",
        "  WHERE media_file_id IN (SELECT old FROM swap);",
        "SELECT 'rader i spelhistoriken flyttade', changes();",
        "UPDATE OR IGNORE bookmark SET item_id = (SELECT new FROM swap WHERE old = bookmark.item_id)",
        "  WHERE item_type = 'media_file' AND item_id IN (SELECT old FROM swap);",
        "DELETE FROM bookmark WHERE item_type = 'media_file' AND item_id IN (SELECT old FROM swap);",
    ]
    new_of = {p["old"]["id"]: p["new"]["id"] for p in pairs}
    for old in plan["queued"]:
        out.append(f"UPDATE playqueue SET items = replace(items, {q(old)}, {q(new_of[old])}) WHERE items LIKE {q('%' + old + '%')};")
    out += [
        "UPDATE playlist SET",
        "  duration = (SELECT coalesce(sum(m.duration), 0) FROM playlist_tracks t JOIN media_file m ON m.id = t.media_file_id WHERE t.playlist_id = playlist.id),",
        "  size = (SELECT coalesce(sum(m.size), 0) FROM playlist_tracks t JOIN media_file m ON m.id = t.media_file_id WHERE t.playlist_id = playlist.id),",
        f"  updated_at = {NOW}",
        "WHERE id IN (SELECT playlist_id FROM touched);",
        "SELECT 'spellistor uppdaterade', changes();",
        "INSERT INTO guard SELECT 'ingen spellista pekar kvar på ett gammalt spår',",
        "  (SELECT count(*) FROM playlist_tracks WHERE media_file_id IN (SELECT old FROM swap)) = 0;",
        "INSERT INTO guard SELECT 'antalet spellisteposter är oförändrat',",
        "  (SELECT count(*) FROM playlist_tracks) = (SELECT entries FROM before);",
        "INSERT INTO guard SELECT 'inga spelningar ligger kvar på ett gammalt spår',",
        "  (SELECT count(*) FROM annotation WHERE item_type = 'media_file' AND item_id IN (SELECT old FROM swap)) = 0;",
        "COMMIT;",
        "SELECT 'klart: referenserna pekar på de nya spåren';",
    ]
    return "\n".join(out) + "\n"


def purge_sql(plan):
    ids = [(p["old"]["id"],) for p in plan["pairs"]]
    out = [
        f"-- lossyswap {plan['created']}: ta bort {len(ids)} gamla spårrader. Kör EFTER retire och en Navidrome-scan.",
        ".bail on",
        "PRAGMA busy_timeout = 15000;",
        "BEGIN IMMEDIATE;",
        "CREATE TEMP TABLE gone (id TEXT PRIMARY KEY);",
        *values("gone", ids),
        "CREATE TEMP TABLE guard (what TEXT NOT NULL, ok INTEGER NOT NULL CHECK (ok = 1));",
        "INSERT INTO guard SELECT 'skannern har märkt varje gammalt spår som saknat',",
        "  (SELECT count(*) FROM gone g JOIN media_file m ON m.id = g.id WHERE m.missing = 1) = (SELECT count(*) FROM gone);",
        "INSERT INTO guard SELECT 'ingen spellista pekar på ett gammalt spår',",
        "  (SELECT count(*) FROM playlist_tracks WHERE media_file_id IN (SELECT id FROM gone)) = 0;",
        "INSERT INTO guard SELECT 'inga spelningar ligger kvar på ett gammalt spår',",
        "  (SELECT count(*) FROM annotation WHERE item_type = 'media_file' AND item_id IN (SELECT id FROM gone)) = 0;",
        "DELETE FROM media_file_artists WHERE media_file_id IN (SELECT id FROM gone);",
        "DELETE FROM media_file_tags WHERE media_file_id IN (SELECT id FROM gone);",
        "DELETE FROM scrobbles WHERE media_file_id IN (SELECT id FROM gone);",
        "DELETE FROM media_file WHERE id IN (SELECT id FROM gone);",
        "SELECT 'gamla spårrader borttagna', changes();",
        "COMMIT;",
    ]
    return "\n".join(out) + "\n"


CHUNK = 4000


def remote(base, sql):
    """One read-only query in the Navidrome pod. A large reply over kubectl exec can arrive cut short, so ask in pieces and retry."""
    last = None
    for _ in range(3):
        run = subprocess.run(base + [sql], capture_output=True)
        if run.returncode == 0:
            try:
                return json.loads(run.stdout.decode("utf-8", "replace")) if run.stdout.strip() else []
            except ValueError as err:
                last = f"ofullständigt svar ({err})"
        else:
            last = run.stderr.decode("utf-8", "replace").strip() or f"avslutade med {run.returncode}"
    sys.exit(f"kunde inte läsa från Navidrome: {last}")


def cmd_fetch(args):
    base = shlex.split(args.kubectl) + ["sqlite3", "-readonly", "-json", args.remote_db]
    if os.path.exists(args.db):
        os.remove(args.db)
    con = sqlite3.connect(args.db)
    for table, cols in TABLES.items():
        con.execute(f"create table {table} ({', '.join(cols)})")
        want = remote(base, f"select count(*) as n from {table}")[0]["n"]
        got, after = 0, 0
        while True:
            data = remote(base, f"select rowid as _r, {', '.join(cols)} from {table} "
                                f"where rowid > {after} order by rowid limit {CHUNK}")
            if not data:
                break
            con.executemany(f"insert into {table} values ({', '.join('?' * len(cols))})",
                            [[r.get(c) for c in cols] for r in data])
            got += len(data)
            after = data[-1]["_r"]
        print(f"{table}: {got} rader" + ("" if got == want else f" (tabellen hade {want} när hämtningen började)"))
    con.commit()
    con.close()


def cmd_plan(args):
    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    plan = build_plan(con, None if args.all else args.since, read_leave(args.leave) if args.leave else None)
    con.close()
    os.makedirs(args.out, exist_ok=True)
    text = report(plan)
    for name, body in (("rapport.txt", text), ("byt.sql", swap_sql(plan)), ("rensa.sql", purge_sql(plan)),
                       ("plan.json", json.dumps(plan, ensure_ascii=False, indent=1))):
        with open(os.path.join(args.out, name), "w", encoding="utf-8") as fh:
            fh.write(body)
    print(text.split("\n== Alla par")[0])
    print(f"Hela rapporten: {os.path.join(args.out, 'rapport.txt')}")


def cmd_verify(args):
    with open(args.plan, encoding="utf-8") as fh:
        plan = json.load(fh)
    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    new_of = {p["old"]["id"]: p["new"]["id"] for p in plan["pairs"]}
    olds = set(new_of)
    bad = []
    at = {(e["playlist_id"], e["id"]): e["media_file_id"] for e in rows(con, "select id, playlist_id, media_file_id from playlist_tracks")}
    for e in plan["entries"]:
        now = at.get((e["playlist_id"], e["pos"]))
        if now != new_of[e["old"]]:
            bad.append(f"{e['playlist']} ({e['owner']}) #{e['pos']} pekar på {now}, väntat {new_of[e['old']]}")
    for table, col, where in (("playlist_tracks", "media_file_id", ""), ("scrobbles", "media_file_id", ""),
                              ("annotation", "item_id", "where item_type = 'media_file'"),
                              ("bookmark", "item_id", "where item_type = 'media_file'")):
        left = sum(1 for r in rows(con, f"select {col} as x from {table} {where}") if r["x"] in olds)
        if left:
            bad.append(f"{table}: {left} rader pekar kvar på gamla spår")
    present = {r["id"]: r["missing"] for r in rows(con, "select id, missing from media_file")}
    gone = sum(1 for o in olds if o not in present)
    lost = [n for n in set(new_of.values()) if present.get(n) != 0]
    if lost:
        bad.append(f"{len(lost)} nya spår saknas eller är märkta som saknade")
    con.close()
    print(f"{len(plan['entries'])} spellisteposter kontrollerade, {gone} av {len(olds)} gamla spårrader borttagna")
    for line in bad:
        print("FEL:", line)
    print("OK" if not bad else f"{len(bad)} fel")
    return 1 if bad else 0


def cmd_retire(args):
    import fcntl

    with open(args.plan, encoding="utf-8") as fh:
        plan = json.load(fh)
    music = os.path.abspath(args.music)
    hold = os.path.abspath(args.quarantine)
    if os.path.commonpath([music, hold]) == music:
        sys.exit("karantänmappen får inte ligga i musikbiblioteket")
    lock = None
    if args.apply and args.lock:
        lock = open(args.lock, "w")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            sys.exit(f"en import håller {args.lock}, försök igen när den är klar")

    from beets.library import Library

    lib = Library(args.library, music)
    with lib.transaction() as tx:
        known = {}
        for row in tx.query("select id, path from items"):
            path = os.fsdecode(bytes(row["path"]))
            known[path if os.path.isabs(path) else os.path.join(music, path)] = row["id"]

    moved = missing = unknown = 0
    journal = os.path.join(hold, "flyttat.tsv")
    emptied = set()
    for p in plan["pairs"]:
        rel = p["old"]["path"]
        src = os.path.join(music, rel)
        keep = os.path.join(music, p["new"]["path"])
        if not os.path.isfile(src):
            missing += 1
            print(f"SAKNAS  {rel}")
            continue
        if not os.path.isfile(keep):
            sys.exit(f"den nya filen finns inte, avbryter: {p['new']['path']}")
        item_id = known.get(src)
        if item_id is None:
            unknown += 1
        if not args.apply:
            moved += 1
            continue
        dst = os.path.join(hold, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.move(src, dst)
        if item_id is not None:
            lib.get_item(item_id).remove(delete=False, with_album=True)
        with open(journal, "a", encoding="utf-8") as fh:
            fh.write(f"{rel}\t{p['old']['id']}\t{p['new']['id']}\t{item_id or ''}\n")
        emptied.add(os.path.dirname(src))
        moved += 1
    for folder in sorted(emptied):
        left = os.listdir(folder)
        if any(n.rsplit(".", 1)[-1].lower() in AUDIO_SUFFIX for n in left):
            continue
        for name in left:
            dst = os.path.join(hold, os.path.relpath(os.path.join(folder, name), music))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(os.path.join(folder, name), dst)
        os.rmdir(folder)
        parent = os.path.dirname(folder)
        if parent != music and not os.listdir(parent):
            os.rmdir(parent)
    verb = "flyttade till" if args.apply else "skulle flyttas till"
    print(f"{moved} filer {verb} {hold}, {missing} saknades redan, {unknown} fanns inte i beets")
    if not args.apply:
        print("torrkörning: inget är ändrat (lägg till --apply)")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("fetch")
    s.add_argument("--db", required=True)
    s.add_argument("--kubectl", default="kubectl exec -n media deploy/navidrome -c app --")
    s.add_argument("--remote-db", default="/data/navidrome.db")
    s.set_defaults(func=cmd_fetch)
    s = sub.add_parser("plan")
    s.add_argument("--db", required=True)
    s.add_argument("--out", required=True)
    scope = s.add_mutually_exclusive_group(required=True)
    scope.add_argument("--since", help="bara album där en förlustfri kopia kommit in från detta datum (ÅÅÅÅ-MM-DD)")
    scope.add_argument("--all", action="store_true", help="alla album som har både lossy och förlustfria spår")
    s.add_argument("--leave", help="fil med gamla spår som inte ska bytas: sökväg, tabb, varför")
    s.set_defaults(func=cmd_plan)
    s = sub.add_parser("verify")
    s.add_argument("--db", required=True)
    s.add_argument("--plan", required=True)
    s.set_defaults(func=cmd_verify)
    s = sub.add_parser("retire")
    s.add_argument("--plan", required=True)
    s.add_argument("--library", default="/config/library.db")
    s.add_argument("--music", default="/data/media/musik")
    s.add_argument("--quarantine", required=True)
    s.add_argument("--lock", default="/config/nightly-import.lock")
    s.add_argument("--apply", action="store_true")
    s.set_defaults(func=cmd_retire)
    args = ap.parse_args(argv)
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
