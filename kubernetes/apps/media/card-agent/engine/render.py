"""Render episode cards for a show from SHOW_DIR/style.json and SHOW_DIR/picks.json.

uv run --project ~/.local/share/cl2k-poster-tools/cards python render.py SHOW_DIR [--codes S01E01,S02] [--preview DIR]
Without --preview, writes SHOW_DIR/out/<name_prefix> - SxxEyy.jpg (compact, final). With --preview, writes full-quality PNGs there.
See STYLE.md next to this script for every style key.
"""
import argparse
import importlib.util
import json
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from cardlib import FONTS, H, W, code, cover, load_show, num_word, pick_episodes, save_compact, score_frame

DEFAULT = {
    'title_font': 'BebasNeue-Regular.ttf', 'title_variation': None, 'title_size': 130, 'title_min_size': 70,
    'title_case': 'upper', 'title_tracking': 40, 'title_color': '#ffffff', 'title_line_height': 0.95,
    'title_max_width': 0.46, 'title_max_lines': 3, 'title_stroke': 0, 'title_stroke_color': '#000000',
    'sub_font': 'RobotoCondensed-Variable.ttf', 'sub_variation': 'Regular', 'sub_size': 34, 'sub_case': 'upper',
    'sub_tracking': 220, 'sub_color': '#ffffff', 'sub_template': 'SEASON {s} • EPISODE {e}',
    'sub_template_special': 'SPECIAL • EPISODE {e}', 'sub_position': 'below', 'sub_gap': 22,
    'anchor': 'auto', 'valign': 'bottom', 'margin_x': 0.065, 'margin_y': 0.10, 'align': None,
    'shadow_radius': 16, 'shadow_opacity': 0.65, 'gradient': 0.55, 'gradient_size': 0.6,
    'generic': 'logo', 'logo': None, 'logo_height': 150, 'logo_max_width': 0.42,
    'show_logo_always': False, 'show_logo_height': 70, 'show_logo_gap': 26,
    'focus_x': 0.5, 'focus_y': 0.5, 'zoom': 1.0, 'plugin': None,
}


def font_path(name, show_dir):
    for base in (show_dir / 'fonts', FONTS, Path.home() / '.local/share/cl2k-poster-tools/fonts'):
        p = base / name
        if p.exists():
            return str(p)
    p = Path(name).expanduser()
    if p.exists():
        return str(p)
    raise FileNotFoundError(name)


def load_font(name, size, variation, show_dir):
    f = ImageFont.truetype(font_path(name, show_dir), size)
    if variation:
        try:
            f.set_variation_by_name(variation)
        except Exception:
            try:
                f.set_variation_by_axes([float(v) for v in str(variation).split(',')])
            except Exception:
                pass
    return f


def case(text, how):
    if how == 'upper':
        return text.upper()
    if how == 'lower':
        return text.lower()
    if how == 'title':
        return ' '.join(w[:1].upper() + w[1:] for w in text.split(' '))
    return text


def text_mask(text, f, tracking, stroke=0):
    a, d = f.getmetrics()
    pad = 40 + stroke * 2
    sp = tracking / 1000.0 * f.size if tracking else 0
    adv = [f.getlength(ch) for ch in text] if tracking else None
    w = int((sum(adv) + sp * max(0, len(text) - 1)) if tracking else f.getlength(text)) + pad * 2
    c = Image.new('L', (w, a + d + pad * 2), 0)
    dr = ImageDraw.Draw(c)
    if not tracking:
        dr.text((pad, pad), text, font=f, fill=255, stroke_width=stroke, stroke_fill=255)
    else:
        x = float(pad)
        for ch, cw in zip(text, adv):
            dr.text((x, pad), ch, font=f, fill=255, stroke_width=stroke, stroke_fill=255)
            x += cw + sp
    hb = f.getbbox('H')
    cap_top = pad + hb[1] - stroke
    box = c.getbbox()
    if not box:
        return c.crop((0, 0, 1, 1)), 0, 1
    top = min(box[1], cap_top)
    m = c.crop((box[0], top, box[2], max(box[3], cap_top + 1)))
    return m, cap_top - top, (hb[3] - hb[1]) + 2 * stroke


def wrap(words, f, tracking, max_w, max_lines):
    lines, cur = [], ''
    for w in words:
        trial = (cur + ' ' + w).strip()
        if cur and text_width(trial, f, tracking) > max_w:
            lines.append(cur)
            cur = w
        else:
            cur = trial
    if cur:
        lines.append(cur)
    return lines


def text_width(text, f, tracking):
    return f.getlength(text) + tracking / 1000.0 * f.size * max(0, len(text) - 1)


def balanced(lines, f, tracking, max_w):
    if len(lines) < 2:
        return lines
    words = ' '.join(lines).split(' ')
    n = len(lines)
    best = lines
    best_w = max(text_width(l, f, tracking) for l in lines)
    lo, hi = 0.3 * max_w, max_w
    for _ in range(14):
        mid = (lo + hi) / 2
        cand = wrap(words, f, tracking, mid, 99)
        if len(cand) <= n and all(text_width(l, f, tracking) <= max_w for l in cand):
            hi = mid
            cw = max(text_width(l, f, tracking) for l in cand)
            if cw <= best_w:
                best, best_w = cand, cw
        else:
            lo = mid
    return best


def title_block(text, st, show_dir, color, stroke_color):
    max_w = st['title_max_width'] * W
    size = st['title_size']
    while True:
        f = load_font(st['title_font'], size, st['title_variation'], show_dir)
        lines = wrap(text.split(' '), f, st['title_tracking'], max_w, st['title_max_lines'])
        fits = len(lines) <= st['title_max_lines'] and all(text_width(l, f, st['title_tracking']) <= max_w for l in lines)
        if fits or size <= st['title_min_size']:
            break
        size -= 4
    lines = balanced(lines, f, st['title_tracking'], max_w)
    masks = [text_mask(l, f, st['title_tracking'], st['title_stroke']) for l in lines]
    lh = int(size * st['title_line_height'])
    return masks, lh


def colour(hexs):
    hexs = hexs.lstrip('#')
    return tuple(int(hexs[i:i + 2], 16) for i in (0, 2, 4))


def choose_anchor(img, st):
    if st['anchor'] != 'auto':
        return st['anchor']
    arr = cv2.cvtColor(np.array(img), cv2.COLOR_RGB2BGR)
    s = score_frame(arr)
    left = right = 0.0
    for fx, fy, fw, fh in s['faces']:
        cx = fx + fw / 2
        wgt = fw * 10
        if cx < 0.5:
            left += wgt
        else:
            right += wgt
    left += s['busy'][0] / 40
    right += s['busy'][2] / 40
    if abs(left - right) < 0.05 and not s['faces']:
        return 'left'
    return 'left' if left < right else 'right'


def paste_layer(canvas, mask, xy, rgb, shadow_r, shadow_op):
    if shadow_op > 0:
        sh = Image.new('L', canvas.size, 0)
        sh.paste(mask, xy)
        sh = sh.filter(ImageFilter.GaussianBlur(shadow_r)).point(lambda v: round(v * shadow_op))
        canvas.paste((0, 0, 0), (0, 0), sh)
    canvas.paste(rgb, xy, mask)


def gradient_for(anchor, valign, strength, size):
    g = np.zeros((H, W), np.float32)
    xs = np.linspace(0, 1, W)[None, :]
    ys = np.linspace(0, 1, H)[:, None]
    if anchor == 'left':
        gx = np.clip(1 - xs / size, 0, 1)
    elif anchor == 'right':
        gx = np.clip((xs - (1 - size)) / size, 0, 1)
    else:
        gx = np.ones_like(xs) * 0.8
    if valign == 'bottom':
        gy = np.clip((ys - 0.25) / 0.75, 0, 1)
    elif valign == 'top':
        gy = np.clip(1 - ys / 0.75, 0, 1)
    else:
        gy = 1 - np.abs(ys - 0.5) * 1.2
    g = (gx * gy)
    g = g * g * (3 - 2 * g)
    return Image.fromarray(np.uint8(np.clip(g * strength, 0, 1) * 255), 'L')


def load_logo(path, height, max_w):
    lg = Image.open(path).convert('RGBA')
    bb = lg.getbbox()
    if bb:
        lg = lg.crop(bb)
    s = min(height / lg.height, max_w / lg.width)
    return lg.resize((max(1, round(lg.width * s)), max(1, round(lg.height * s))), Image.LANCZOS)


def render(show_dir, show, ep, pick, st):
    frame = show_dir / pick['frame']
    box = pick.get('box')
    img = cover(frame, box, pick.get('focus_x', st['focus_x']), pick.get('focus_y', st['focus_y']), pick.get('zoom', st['zoom']))
    if pick.get('mode') == 'titleframe':
        return img
    st = {**st, **pick.get('style', {}), **{k: pick[k] for k in ('anchor', 'valign') if pick.get(k)}}
    if st.get('plugin'):
        spec = importlib.util.spec_from_file_location('hook', show_dir / st['plugin'])
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.render(img, ep, st, show, show_dir)
    anchor = pick.get('anchor') or choose_anchor(img, st)
    valign = pick.get('valign') or st['valign']
    align = st['align'] or anchor
    canvas = img.copy()
    if st['gradient'] > 0:
        canvas.paste((0, 0, 0), (0, 0), gradient_for(anchor, valign, st['gradient'], st['gradient_size']))
    s, e = ep['s'], ep['e']
    tmpl = st['sub_template_special'] if s == 0 else st['sub_template']
    sub_text = case(tmpl.format(s=s, e=e, s2=f'{s:02d}', e2=f'{e:02d}', s_word=num_word(s), e_word=num_word(e),
                                show=show['title']), st['sub_case'])
    sub_f = load_font(st['sub_font'], st['sub_size'], st['sub_variation'], show_dir)
    sub_mask = text_mask(sub_text, sub_f, st['sub_tracking'])
    items = []
    generic = ep.get('generic') or pick.get('generic')
    logo_path = st['logo'] or show.get('logo')
    if generic and st['generic'] == 'logo' and logo_path:
        items.append(('img', load_logo(logo_path, st['logo_height'], st['logo_max_width'] * W)))
    else:
        text = case(pick.get('title') or (show['title'] if generic and st['generic'] == 'name' else ep['title']), st['title_case'])
        masks, lh = title_block(text, st, show_dir, st['title_color'], st['title_stroke_color'])
        items.append(('title', masks, lh))
    if st['show_logo_always'] and logo_path and not (generic and st['generic'] == 'logo'):
        items.insert(0, ('img', load_logo(logo_path, st['show_logo_height'], st['logo_max_width'] * W)))
    sub_item = ('sub', sub_mask)
    if st['sub_position'] == 'above':
        idx = 1 if items and items[0][0] == 'img' and len(items) > 1 else 0
        items.insert(idx, sub_item)
    else:
        items.append(sub_item)
    heights = []
    for it in items:
        if it[0] == 'title':
            masks, lh = it[1], it[2]
            heights.append(lh * (len(masks) - 1) + masks[-1][0].height - masks[-1][1])
        elif it[0] == 'img':
            heights.append(it[1].height)
        else:
            heights.append(it[1][0].height - it[1][1])
    gap = st['sub_gap']
    total = sum(heights) + gap * (len(items) - 1)
    mx, my = int(st['margin_x'] * W), int(st['margin_y'] * H)
    if valign == 'bottom':
        y = H - my - total
    elif valign == 'top':
        y = my
    else:
        y = (H - total) // 2
    widths = []
    for it in items:
        if it[0] == 'title':
            widths.append(max(m[0].width for m in it[1]))
        elif it[0] == 'img':
            widths.append(it[1].width)
        else:
            widths.append(it[1][0].width)
    block_w = max(widths)
    if anchor == 'left':
        bx = mx
    elif anchor == 'right':
        bx = W - mx - block_w
    else:
        bx = (W - block_w) // 2

    def xpos(w):
        if align == 'left':
            return bx
        if align == 'right':
            return bx + block_w - w
        return bx + (block_w - w) // 2

    tc, sc = colour(st['title_color']), colour(st['sub_color'])
    for it, hgt in zip(items, heights):
        if it[0] == 'title':
            masks, lh = it[1], it[2]
            yy = y
            for m, off, _ in masks:
                pos = (xpos(m.width), yy - off)
                if st['title_stroke']:
                    paste_layer(canvas, m, pos, colour(st['title_stroke_color']), st['shadow_radius'], st['shadow_opacity'])
                    canvas.paste(tc, pos, text_mask_inner(m, st['title_stroke']))
                else:
                    paste_layer(canvas, m, pos, tc, st['shadow_radius'], st['shadow_opacity'])
                yy += lh
        elif it[0] == 'img':
            lg = it[1]
            pos = (xpos(lg.width), y)
            if st['shadow_opacity'] > 0:
                sh = Image.new('L', canvas.size, 0)
                sh.paste(lg.split()[3], pos)
                sh = sh.filter(ImageFilter.GaussianBlur(st['shadow_radius'])).point(lambda v: round(v * st['shadow_opacity']))
                canvas.paste((0, 0, 0), (0, 0), sh)
            canvas.paste(lg, pos, lg)
        else:
            m, off, _ = it[1]
            paste_layer(canvas, m, (xpos(m.width), y - off), sc, max(6, st['shadow_radius'] // 2), st['shadow_opacity'])
        y += hgt + gap
    return canvas


def text_mask_inner(m, stroke):
    return m.filter(ImageFilter.MinFilter(stroke * 2 + 1))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('show_dir')
    ap.add_argument('--codes')
    ap.add_argument('--preview')
    a = ap.parse_args()
    show_dir, show = load_show(a.show_dir)
    st = {**DEFAULT, **json.loads((show_dir / 'style.json').read_text())}
    picks = json.loads((show_dir / 'picks.json').read_text())
    out_dir = Path(a.preview) if a.preview else show_dir / 'out'
    out_dir.mkdir(parents=True, exist_ok=True)
    for ep in pick_episodes(show, a.codes):
        pick = picks.get(ep['code'])
        if not pick or pick.get('skip'):
            print(ep['code'], 'skip', flush=True)
            continue
        img = render(show_dir, show, ep, pick, st)
        if a.preview:
            p = out_dir / f"{ep['code']}.png"
            img.save(p)
            print(ep['code'], p, flush=True)
        else:
            p = out_dir / f"{show['name_prefix']} - {ep['code']}.jpg"
            q, size = save_compact(img, p)
            print(ep['code'], f'q{q} {size // 1024}KB', flush=True)


if __name__ == '__main__':
    sys.exit(main())
