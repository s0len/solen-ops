"""Nightly IDarr Run + Sync to Drive for the owner's Poster Flow targets, guarded against IDarr relabels.

IDarr names files by matching title + year and rewrites their id tags; it once moved Monster (2022) cards onto
Monster High. Each run is diffed by inode: a file whose existing ids changed is renamed back and its title goes on
IDarr's Ignored Titles, before anything is synced to Drive.
"""
import datetime as dt
import json
import os
import re
import time
import urllib.error
from pathlib import Path

E = os.environ.get
NAS = Path(E('CARDS_NAS_POSTERS', '/mnt/truenas/data/posters'))
TARGETS = [(int(i), NAS / p) for i, p in (x.split('=', 1) for x in E('CARDS_IDARR_TARGETS', '0=_maker/Solen,1=_maker/Solen-artwork').split(',') if '=' in x)]
AT = E('CARDS_IDARR_AT', '00:40')
STATUS_DIR = Path(E('CARDS_STATUS_DIR', Path(E('CARDS_HOME', NAS / '_maker/cards-engine')) / 'agent'))
RESULT = Path(E('CARDS_IDARR_RESULT', STATUS_DIR / 'idarr.json'))
JOB_TIMEOUT = int(E('CARDS_IDARR_JOB_TIMEOUT', '3600'))
BUSY_RETRY = 900
IDS = re.compile(r'\{(tmdb|tvdb|imdb)-([^}]+)\}')
NAME = re.compile(r'^(.+?) \((\d{4})\)')
ACTIVE = ('pending', 'running')


def iso(t=None):
    return (t or dt.datetime.now(dt.timezone.utc)).isoformat(timespec='seconds')


def load():
    try:
        return json.loads(RESULT.read_text())
    except (OSError, ValueError):
        return {}


def save(data):
    RESULT.parent.mkdir(parents=True, exist_ok=True)
    tmp = RESULT.with_name(RESULT.name + '.part')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + '\n')
    os.replace(tmp, RESULT)


def due(state, local_now, at=None):
    hh, mm = (int(x) for x in (at or AT).split(':'))
    if state.get('date') == local_now.strftime('%Y-%m-%d') or (local_now.hour, local_now.minute) < (hh, mm):
        return False
    return time.time() >= state.get('next_try', 0)


def snapshot(root):
    out = {}
    for dp, _, fs in os.walk(root):
        for f in fs:
            p = os.path.join(dp, f)
            try:
                st = os.stat(p)
            except OSError:
                continue
            out[(st.st_dev, st.st_ino)] = p
    return out


def ids(path):
    return dict(IDS.findall(os.path.basename(path)))


def relabels(before, after):
    out = []
    for k, old in before.items():
        new = after.get(k)
        if not new or new == old:
            continue
        a, b = ids(old), ids(new)
        if a and (any(a[x] != b[x] for x in a.keys() & b.keys()) or not a.keys() & b.keys()):
            out.append((old, new))
    return sorted(out)


def revert(pairs):
    done = []
    for old, new in pairs:
        if os.path.exists(old) or not os.path.exists(new):
            continue
        os.rename(new, old)
        done.append((old, new))
    return done


def ignore_entry(path):
    name = os.path.basename(path)
    m = NAME.match(name)
    if not m:
        return None
    kind = 'tv_series' if re.search(r' - S\d+E\d+\.\w+$|\{tvdb-', name) else 'movie'
    return {'title': m[1], 'year': int(m[2]), 'type': kind}


def wait(pf, job_id, timeout=None):
    end = time.time() + (timeout or JOB_TIMEOUT)
    while time.time() < end:
        st = (pf.job(job_id) or {}).get('status')
        if st not in ACTIVE:
            return st
        time.sleep(15)
    return 'timeout'


def one(pf, idx, root, log):
    t = {'target': idx, 'root': str(root)}
    before = snapshot(root)
    try:
        jid = pf.idarr_run(idx)['id']
    except urllib.error.HTTPError as ex:
        if ex.code == 409:
            t['status'] = 'busy'
            return t
        raise
    t['idarr_job'] = jid
    t['idarr_status'] = wait(pf, jid)
    after = snapshot(root)
    t['moved'] = sum(1 for k, p in before.items() if after.get(k) not in (None, p))
    bad = relabels(before, after)
    back = revert(bad)
    t['reverted'] = [[os.path.basename(o), os.path.basename(n)] for o, n in back]
    seen, t['ignored'] = set(), []
    for old, _ in back:
        entry = ignore_entry(old)
        if entry and tuple(entry.values()) not in seen:
            seen.add(tuple(entry.values()))
            pf.ignore_title(entry['title'], entry['year'], entry['type'], idx)
            t['ignored'].append(entry)
    for old, new in back:
        log('idarr relabel reverted:', os.path.basename(new), '->', os.path.basename(old))
    if t['idarr_status'] != 'completed':
        t['status'] = 'idarr_' + str(t['idarr_status'])
        return t
    sid = pf.sync_artwork_drive(idx)['id']
    t['sync_job'] = sid
    t['sync_status'] = wait(pf, sid)
    t['status'] = 'ok' if t['sync_status'] == 'completed' else 'sync_' + str(t['sync_status'])
    return t


def run(log, pf=None):
    state = load()
    try:
        from sources import PosterFlow
        pf = pf or PosterFlow()
    except Exception as ex:
        log('idarr nightly: no Poster Flow client:', ex)
        save({**state, 'next_try': time.time() + BUSY_RETRY, 'last_error': str(ex)[:300]})
        return None
    res = {'date': dt.datetime.now().astimezone().strftime('%Y-%m-%d'), 'started': iso(), 'targets': []}
    for idx, root in TARGETS:
        try:
            t = one(pf, idx, root, log)
        except Exception as ex:
            t = {'target': idx, 'root': str(root), 'status': 'error', 'reason': str(ex)[:300]}
        log(f"idarr nightly target {idx}: {t['status']}, moved {t.get('moved', 0)}, reverted {len(t.get('reverted', []))}")
        res['targets'].append(t)
    res['finished'] = iso()
    if any(t['status'] == 'busy' for t in res['targets']):
        save({**state, 'next_try': time.time() + BUSY_RETRY, 'last_busy': res})
        return res
    res['ok'] = all(t['status'] == 'ok' for t in res['targets'])
    res['last_success'] = res['finished'] if res['ok'] else state.get('last_success')
    res['reverted_count'] = sum(len(t.get('reverted', [])) for t in res['targets'])
    save(res)
    return res
