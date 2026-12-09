"""One new episode as a render job: a scratch show dir built from a published recipe."""
import json
import os
import shutil
import types
from pathlib import Path

import cv2

import bug
import frames as frames_mod
import titles
from cardlib import ENGINE_HOME, H, W, code, content_box, save_compact
from render import DEFAULT, render

RECIPES = Path(os.environ.get('CARDS_RECIPES', ENGINE_HOME / 'recipes'))
AGENT_DEFAULTS = {
    'version': 1,
    'auto': True,
    'auto_reason': '',
    'title_source': 'plex',
    'titleframes': None,
    'frames': {'n': 16, 'lo': 0.06, 'hi': 0.75},
    'candidates': 3,
    'channel_logo': 'auto',
    'notes': '',
}



def load_recipe(slug):
    d = RECIPES / slug
    show = json.loads((d / 'show.json').read_text())
    agent = {**AGENT_DEFAULTS, **json.loads((d / 'agent.json').read_text())} if (d / 'agent.json').exists() else dict(AGENT_DEFAULTS)
    return d, show, agent


def all_recipes():
    out = []
    if not RECIPES.is_dir():
        return out
    for d in sorted(RECIPES.iterdir()):
        if (d / 'show.json').is_file() and (d / 'style.json').is_file():
            out.append(d.name)
    return out


def title_state(title):
    return titles.state(title)


def build(recipe_dir, show, ep, work_root):
    jd = Path(work_root) / show['slug'] / ep['code']
    if jd.exists():
        shutil.rmtree(jd)
    jd.mkdir(parents=True)
    for p in Path(recipe_dir).iterdir():
        if p.name in ('show.json', 'picks.json', 'agent.json'):
            continue
        if p.is_dir():
            (jd / p.name).symlink_to(p.resolve())
        else:
            shutil.copyfile(p, jd / p.name)
    others = [e for e in show['episodes'] if e['code'] != ep['code']]
    (jd / 'show.json').write_text(json.dumps({**show, 'episodes': others + [ep]}, ensure_ascii=False, indent=1))
    picks = json.loads((Path(recipe_dir) / 'picks.json').read_text()) if (Path(recipe_dir) / 'picks.json').exists() else {}
    picks.pop(ep['code'], None)
    (jd / 'picks.json').write_text(json.dumps(picks, ensure_ascii=False, indent=1))
    return jd


def extract(jd, ep, agent):
    f = agent.get('frames') or {}
    res = frames_mod.one(jd, ep, f.get('n', 16), f.get('lo', 0.06), f.get('hi', 0.75), True)
    fd = jd / 'frames' / ep['code']
    if agent.get('channel_logo', 'auto') != 'off' and (fd / 'scores.json').exists():
        box = json.loads((fd / 'scores.json').read_text())['box']
        mask = bug.find(sorted(fd.glob('t*.jpg')), box)
        if mask is not None:
            bug.save_mask(mask, fd / 'logo_mask.png')
    return res


def clean(jd, ep, rel):
    mpath = jd / 'frames' / ep['code'] / 'logo_mask.png'
    if not mpath.exists():
        return rel, False
    src = jd / rel
    out = src.with_name('clean_' + src.stem + '.jpg')
    if not out.exists():
        bug.inpaint(src, bug.load_mask(mpath), out)
    return str(out.relative_to(jd)), True


def ranked_frames(jd, ep, min_gap=45.0):
    d = json.loads((jd / 'frames' / ep['code'] / 'scores.json').read_text())
    chosen = []
    for fr in d['frames']:
        if fr['score'] < -2:
            continue
        if any(abs(fr['t'] - c['t']) < min_gap for c in chosen):
            continue
        chosen.append(fr)
    rest = [fr for fr in d['frames'] if fr not in chosen]
    return d['box'], chosen + rest


def titleframe(jd, ep, agent):
    tf = agent.get('titleframes') or {}
    if not tf or ep['s'] not in (tf.get('seasons') or []):
        return None
    import titlescan
    a = types.SimpleNamespace(t_from=tf.get('from', 0), t_to=tf.get('to', 420), fps=tf.get('fps', 1),
                              min_score=tf.get('min_score', 86), force=True)
    langs = tf.get('langs') or ['en']
    r = titlescan.scan(jd, ep, a, langs)
    if not r.get('hit'):
        return None
    img = cv2.imread(str(jd / 'titlescan' / f"{ep['code']}.jpg"))
    return {'mode': 'titleframe', 'frame': f"titlescan/{ep['code']}.jpg", 'box': content_box(img), 'ocr': r}


def render_pick(jd, ep, pick, out):
    show = json.loads((jd / 'show.json').read_text())
    st = {**DEFAULT, **json.loads((jd / 'style.json').read_text())}
    picks = json.loads((jd / 'picks.json').read_text())
    picks[ep['code']] = pick
    (jd / 'picks.json').write_text(json.dumps(picks, ensure_ascii=False, indent=1))
    img = render(jd, show, ep, pick, st)
    if img.size != (W, H):
        raise ValueError(f'render gave {img.size}, not {W}x{H}')
    return save_compact(img, out)


def candidates(jd, ep, agent, out_dir, offset=0):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    made = []
    n = max(1, int(agent.get('candidates') or 3))
    if offset == 0:
        tf = titleframe(jd, ep, agent)
        if tf:
            tf['frame'], tf['logo_removed'] = clean(jd, ep, tf['frame'])
            p = out_dir / f'cand_{len(made) + 1}.jpg'
            q, size = render_pick(jd, ep, tf, p)
            made.append({'file': p.name, 'mode': 'titleframe', 'frame': tf['frame'], 'ocr_score': tf['ocr'].get('score'),
                         'ocr_text': tf['ocr'].get('text', '')[:120], 'q': q, 'kb': size // 1024, 'pick': tf})
    box, ranked = ranked_frames(jd, ep)
    for fr in ranked[offset:offset + n]:
        if len(made) >= n:
            break
        frame, cleaned = clean(jd, ep, f"frames/{ep['code']}/{fr['file']}")
        pick = {'mode': 'render', 'frame': frame, 'box': box, 'logo_removed': cleaned}
        p = out_dir / f'cand_{len(made) + 1}.jpg'
        q, size = render_pick(jd, ep, pick, p)
        made.append({'file': p.name, 'mode': 'render', 'frame': pick['frame'], 't': fr['t'], 'score': fr['score'],
                     'faces': len(fr['faces']), 'face_w': fr['face_w'], 'text_lines': fr['text'], 'logo_removed': cleaned, 'q': q,
                     'kb': size // 1024, 'pick': pick})
    return made, len(ranked)


def simulated_episode(show, recipe_dir=None):
    eps = [e for e in show['episodes'] if e.get('file') and Path(e['file']).exists() and not e.get('generic')]
    if not eps:
        eps = [e for e in show['episodes'] if e.get('file') and Path(e['file']).exists()]
    if not eps:
        return None
    src = eps[-1]
    s, e = src['s'], src['e'] + 900
    return {'s': s, 'e': e, 'code': code(s, e), 'title': src['title'], 'generic': bool(src.get('generic')), 'file': src['file'],
            'duration_ms': src.get('duration_ms') or 0, 'simulated_from': src['code']}
