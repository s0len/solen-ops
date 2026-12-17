"""The reviewer's only tool: list rendered candidates and record one decision per job.

  cardctl gate                           cron pre-script: {"wakeAgent": false} when nothing waits
  cardctl list                           jobs waiting for a decision
  cardctl decide JOB --pick N --why TEXT
  cardctl decide JOB --retry --why TEXT  none of the candidates works; render other stills
  cardctl decide JOB --hold --why TEXT   needs a human (wrong episode content, broken style, ...)

Stdlib only: Hermes runs it with its own Python.
"""
import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

EXCHANGE = Path(os.environ.get('CARDS_EXCHANGE', '/opt/data/exchange'))
PENDING = EXCHANGE / 'pending'
DECISIONS = EXCHANGE / 'decisions'
JOB_RE = re.compile(r'[a-z0-9-]+__S\d+E\d+')


def waiting():
    out = []
    if not PENDING.is_dir():
        return out
    for d in sorted(PENDING.iterdir()):
        if d.name.startswith('.') or not (d / 'meta.json').exists() or (DECISIONS / f'{d.name}.json').exists():
            continue
        out.append(json.loads((d / 'meta.json').read_text()))
    return out


def describe(m):
    d = PENDING / m['job']
    title = json.dumps(m['title'], ensure_ascii=False)
    if m.get('generic'):
        title = f'none, the episode has no title of its own ({title}), so the card shows the show logo or name instead'
    lines = [f"JOB {m['job']}",
             f"  show: {m['show']} ({m.get('year')})   episode: {m['code']}   title on the card: {title}"]
    flags = []
    if m.get('new_season'):
        flags.append('first card of a new season')
    if m.get('replaces'):
        flags.append(f"the episode got its title only now: this card replaces the one made without it ({json.dumps(m.get('untitled'), ensure_ascii=False)}), "
                     'which is the first reference; keep its look')
    if m.get('offset'):
        flags.append(f"retry round, earlier stills were rejected: {m.get('retry_note', '')}")
    if flags:
        lines.append('  note: ' + '; '.join(flags))
    if m.get('notes'):
        lines.append(f"  recipe notes: {m['notes']}")
    refs = m.get('references') or []
    if refs:
        lines.append('  earlier cards of this show (the look to match):')
        for r in refs:
            lines.append(f"    {d / r['file']}   ({r['code']})")
    else:
        lines.append('  earlier cards of this show: none found')
    lines.append('  candidates:')
    for i, c in enumerate(m['candidates'], 1):
        extra = (f"on-screen title frame, OCR {c.get('ocr_score')}" if c['mode'] == 'titleframe'
                 else f"still at {c.get('t', 0) / 60:.1f} min, detector faces {c.get('faces')}, burned-in text lines {c.get('text_lines')}")
        lines.append(f"    {i}: {d / c['file']}   ({extra})")
    return '\n'.join(lines)


def gate():
    jobs = waiting()
    if not jobs:
        print(json.dumps({'wakeAgent': False}))
        return
    print(f'{len(jobs)} card job(s) wait for review.\n')
    for m in jobs[:8]:
        print(describe(m))
        print()
    if len(jobs) > 8:
        print(f'{len(jobs) - 8} more wait; they come in the next run.')


def decide(a):
    if not JOB_RE.fullmatch(a.job) or not (PENDING / a.job / 'meta.json').exists():
        sys.exit(f'no such job: {a.job} (run: cardctl list)')
    meta = json.loads((PENDING / a.job / 'meta.json').read_text())
    out = DECISIONS / f'{a.job}.json'
    if out.exists():
        sys.exit(f'{a.job} already has a decision')
    if a.pick is not None:
        if not 1 <= a.pick <= len(meta['candidates']):
            sys.exit(f"--pick must be 1..{len(meta['candidates'])}")
        d = {'action': 'pick', 'pick': a.pick}
    elif a.retry:
        d = {'action': 'retry'}
    elif a.hold:
        d = {'action': 'hold'}
    else:
        sys.exit('give --pick N, --retry or --hold')
    if not a.why.strip():
        sys.exit('--why is required')
    d.update(job=a.job, why=a.why.strip()[:500], at=time.strftime('%Y-%m-%dT%H:%M:%S'))
    DECISIONS.mkdir(parents=True, exist_ok=True)
    tmp = DECISIONS / f'.{a.job}.part'
    tmp.write_text(json.dumps(d, ensure_ascii=False))
    os.replace(tmp, out)
    print(f"recorded: {a.job} -> {d['action']}{' ' + str(a.pick) if a.pick else ''}")


def main():
    ap = argparse.ArgumentParser(prog='cardctl')
    sp = ap.add_subparsers(dest='cmd', required=True)
    sp.add_parser('gate')
    sp.add_parser('list')
    p = sp.add_parser('decide')
    p.add_argument('job')
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument('--pick', type=int)
    g.add_argument('--retry', action='store_true')
    g.add_argument('--hold', action='store_true')
    p.add_argument('--why', required=True)
    a = ap.parse_args()
    if a.cmd == 'gate':
        gate()
    elif a.cmd == 'list':
        jobs = waiting()
        print('\n\n'.join(describe(m) for m in jobs) if jobs else 'nothing waits for review')
    else:
        decide(a)


if __name__ == '__main__':
    main()
