"""Render one job in its own process, so a changed hook or sportkit is always read fresh.

  python render_job.py SPEC.json     writes the candidates into spec["out"] and result.json next to them
"""
import importlib.util
import io
import json
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ENGINE))

import job  # noqa: E402
from cardlib import grab, probe, score_frame  # noqa: E402
from rules import session  # noqa: E402

FRAMES = {'n': 16, 'lo': 0.05, 'hi': 0.45}


def load_hook(path):
    spec = importlib.util.spec_from_file_location('sport_hook_' + path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def missing(path, item, show, show_dir):
    fn = getattr(load_hook(path), 'missing', None)
    return list(fn(item, show, show_dir)) if fn else []


def card(spec):
    from PIL import Image
    cfg, ep, rd = spec['cfg'], spec['ep'], Path(spec['recipe'])
    show = {**spec['show'], 'episodes': []}
    rule = session(cfg, ep['title'])
    agent = {'channel_logo': cfg.get('channel_logo', 'off'), 'candidates': rule.get('candidates', cfg.get('candidates', 3)),
             'frames': {**FRAMES, **(cfg.get('frames') or {}), **{k: rule[k] for k in ('n', 'lo', 'hi') if k in rule}}}
    jd = job.build(rd, show, ep, spec['work'])
    if cfg.get('stills', True) and rule.get('stills', True):
        msg = job.extract(jd, ep, agent)
        if not (jd / 'frames' / ep['code'] / 'scores.json').exists():
            raise RuntimeError(f'no stills: {msg}')
    else:
        fd = jd / 'frames' / ep['code']
        fd.mkdir(parents=True)
        Image.new('RGB', (1920, 1080), (40, 40, 40)).save(fd / 'blank.jpg')
        (fd / 'scores.json').write_text(json.dumps({'box': [0, 0, 1920, 1080], 'frames': [
            {'file': 'blank.jpg', 't': 0, 'score': 0, 'faces': [], 'face_w': 0, 'text': 0}]}))
    made, total = job.candidates(jd, ep, agent, spec['out'], spec.get('offset', 0))
    style = json.loads((rd / 'style.json').read_text())
    return {'candidates': made, 'total': total, 'missing': missing(jd / style['plugin'], ep, show, jd)}


def save_poster(img, out, max_kb=1500):
    if img.size != (1000, 1500):
        raise ValueError(f'poster hook gave {img.size}, not 1000x1500')
    for q in range(93, 60, -3):
        buf = io.BytesIO()
        img.convert('RGB').save(buf, 'JPEG', quality=q, optimize=True, progressive=True, subsampling=0 if q > 85 else 2)
        if buf.tell() <= max_kb * 1024:
            break
    Path(out).write_bytes(buf.getvalue())
    return q, buf.tell()


def event_stills(path, jd):
    """The official picture of the event: its two sides next to each other, since its own title fills the middle, then the whole."""
    from PIL import Image
    im = Image.open(path).convert('RGB')
    w, h = im.size
    out = []
    for i, (top, part) in enumerate(((.04, .37), (.16, .37), (.04, .46))):
        cw, ch = int(w * part), int(w * part * 370 / 416)
        y = min(int(h * top), max(0, h - ch))
        both = Image.new('RGB', (1664, 740))
        for x, box in ((0, (0, y, cw, y + ch)), (832, (w - cw, y, w, y + ch))):
            both.paste(im.crop(box).resize((832, 740), Image.LANCZOS), (x, 0))
        out.append(both)
    out.append(im)
    for i, x in enumerate(out):
        out[i] = jd / f'event_{i}.png'
        x.save(out[i])
    return out


def poster_stills(spec, jd):
    if spec.get('event_art'):
        return event_stills(spec['event_art'], jd)
    import cv2
    src, f = spec.get('still_file'), {**FRAMES, **(spec['cfg'].get('poster_frames') or {})}
    if not src or not spec['cfg'].get('stills', True):
        return []
    dur, rows = probe(src)['duration'], []
    for i in range(f['n']):
        t = dur * (f['lo'] + (f['hi'] - f['lo']) * (i + 0.5) / f['n'])
        p = jd / f'still_{i:02d}.jpg'
        if grab(src, t, p):
            rows.append((score_frame(cv2.imread(str(p)))['score'], p))
    return [p for _, p in sorted(rows, key=lambda r: -r[0])]


def poster(spec):
    from PIL import Image
    rd, show, season = Path(spec['recipe']), spec['show'], spec['season']
    style = json.loads((rd / 'style.json').read_text())
    jd = job.build(rd, {**show, 'episodes': []}, {'s': season['number'], 'e': 0, 'code': spec['code']}, spec['work'])
    hook = load_hook(jd / style['poster_plugin'])
    files, offset = poster_stills(spec, jd), spec.get('offset', 0)
    n = min(spec['cfg'].get('candidates', 3), len(files) - offset) if files else 1
    made = []
    for i in range(max(n, 1)):
        k = offset + i
        stills = [Image.open(p).convert('RGB') for p in files[k:] + files[:k]]
        out = Path(spec['out']) / f'cand_{i + 1}.jpg'
        q, size = save_poster(hook.render_poster(stills, season, style, show, jd), out)
        made.append({'file': out.name, 'mode': 'poster', 'q': q, 'kb': size // 1024})
    return {'candidates': made, 'total': max(len(files), 1), 'missing': missing(jd / style['poster_plugin'], season, show, jd)}


def main():
    spec = json.loads(Path(sys.argv[1]).read_text())
    sys.path.insert(0, spec['kit'])
    Path(spec['out']).mkdir(parents=True, exist_ok=True)
    res = card(spec) if spec['kind'] == 'card' else poster(spec)
    Path(sys.argv[1]).with_suffix('.result.json').write_text(json.dumps(res))


if __name__ == '__main__':
    main()
