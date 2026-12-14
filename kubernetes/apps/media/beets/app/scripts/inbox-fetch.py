"""Copy what has arrived in a shared Nextcloud folder to the import staging area.

The share is read and never changed. Each file is handed over once: the ledger
records it by path, size and modification time, so a file that is replaced by
another version is handed over again and one that is merely still there is not.

A directory is left alone until nothing in it has changed for --quiet-minutes.
Nextcloud writes an upload as a .part file and renames it when it is complete,
and a client keeps the original file's modification time, so "changed" is read
from the directory's own entries and their ctime, not from the audio files' mtime.

Without --apply it only prints what it would copy.
"""

import argparse
import os
import shutil
import sys
import time

AUDIO = (".mp3", ".flac", ".m4a", ".ogg", ".opus")
# Copied as well, so that the import step can say they are waiting instead of
# nobody ever hearing about them.
OTHER_AUDIO = (".wav", ".aif", ".aiff", ".ape", ".wv", ".wma", ".aac", ".mpc", ".dsf")
TMP_SUFFIX = ".fetching"


def read_ledger(path):
    """The keys of every file already handed over. A missing ledger is a first run."""
    seen = set()
    if not os.path.exists(path):
        return seen
    with open(path, encoding="utf-8", errors="surrogateescape", newline="\n") as fh:
        for line in fh:
            cols = line.rstrip("\n").split("\t")
            if len(cols) == 4 and cols[2].isdigit():
                seen.add((cols[1], int(cols[2]), cols[3]))
    return seen


def settled(directory, entries, quiet_seconds, now):
    """Has everything in this directory, finished or not, been still long enough?"""
    newest = 0.0
    try:
        newest = os.stat(directory).st_mtime
    except OSError:
        return False
    for entry in entries:
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            return False
        newest = max(newest, st.st_mtime, st.st_ctime)
    return now - newest >= quiet_seconds


def scan(src, quiet_seconds, now):
    """Yield (relative path, stat) for every audio file in a settled directory."""
    waiting, other = [], 0
    found = []
    stack = [src]
    while stack:
        directory = stack.pop()
        try:
            entries = sorted(os.scandir(directory), key=lambda e: e.name)
        except OSError as e:
            print(f"  VARNING kan inte läsa {directory}: {e}")
            continue
        files = []
        for entry in entries:
            if entry.name.startswith("."):
                continue
            if entry.is_dir(follow_symlinks=False):
                stack.append(entry.path)
            elif entry.is_file(follow_symlinks=False):
                files.append(entry)
        audio = [e for e in files if e.name.lower().endswith(AUDIO + OTHER_AUDIO)]
        other += len(files) - len(audio)
        if not audio:
            continue
        if not settled(directory, entries, quiet_seconds, now):
            waiting.append(os.path.relpath(directory, src))
            continue
        for entry in audio:
            rel = os.path.relpath(entry.path, src)
            if "\t" in rel or "\n" in rel:
                print(f"  VARNING hoppar över filnamn med tabb eller radbrytning: {rel!r}")
                continue
            found.append((rel, entry.stat(follow_symlinks=False)))
    return found, waiting, other


def copy_one(src, dest, size):
    """Copy under a name the import step does not read, then rename into place."""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + TMP_SUFFIX
    try:
        shutil.copyfile(src, tmp)
        copied = os.path.getsize(tmp)
        if copied != size:
            raise OSError(f"{copied} byte kopierade, källan är {size}")
        os.replace(tmp, dest)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", required=True, help="the shared folder, mounted read-only")
    ap.add_argument("--dest", required=True, help="where the import step looks for new files")
    ap.add_argument("--ledger", required=True, help="record of every file handed over")
    ap.add_argument("--quiet-minutes", type=int, default=30)
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    if not os.path.isdir(args.src):
        print(f"AVBRYTER: {args.src} finns inte eller är ingen mapp")
        return 1

    seen = read_ledger(args.ledger)
    now = time.time()
    found, waiting, other = scan(args.src, args.quiet_minutes * 60, now)
    new = [
        (rel, st) for rel, st in found if (rel, st.st_size, str(st.st_mtime_ns)) not in seen
    ]

    copied = failed = 0
    size = 0
    ledger = None
    if args.apply and new:
        os.makedirs(os.path.dirname(args.ledger), exist_ok=True)
        ledger = open(args.ledger, "a", encoding="utf-8", errors="surrogateescape", newline="\n")
    stamp = time.strftime("%F %T")
    for rel, st in new:
        if not args.apply:
            print(f"  skulle hämta {rel}")
            copied += 1
            size += st.st_size
            continue
        try:
            copy_one(os.path.join(args.src, rel), os.path.join(args.dest, rel), st.st_size)
        except OSError as e:
            failed += 1
            print(f"  FEL {rel}: {e}")
            continue
        ledger.write(f"{stamp}\t{rel}\t{st.st_size}\t{st.st_mtime_ns}\n")
        ledger.flush()
        os.fsync(ledger.fileno())
        copied += 1
        size += st.st_size
        print(f"  hämtade {rel}")
    if ledger is not None:
        ledger.close()

    verb = "hämtade" if args.apply else "att hämta"
    print(f"{verb}: {copied} filer ({size / 2**20:.0f} MiB)")
    print(f"redan hämtade: {len(found) - len(new)}")
    if waiting:
        print(f"väntar (ändrade senaste {args.quiet_minutes} min): {len(waiting)} mappar")
        for d in waiting[:5]:
            print(f"  {d}")
    if other:
        print(f"övriga filer som inte är ljud: {other}")
    if failed:
        print(f"FEL: {failed} filer gick inte att kopiera")
        return 1
    if not args.apply:
        print("TORRKÖRNING - inget kopierat. Kör med --apply.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
