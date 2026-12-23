"""Channel logos (svt, TV4, ...) in a corner of the picture: find them across one episode's stills, paint them out."""
import os
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

from cardlib import ENGINE_HOME

MODEL = Path(os.environ.get('CARDS_LAMA', ENGINE_HOME / 'models' / 'big-lama.pt'))
_model = None


def find(frame_paths, box=None, min_share=0.6, pad=12):
    hits, n = None, 0
    for p in frame_paths:
        g = Image.open(p).convert('L')
        a = np.asarray(g, dtype=np.float32)
        bg = np.asarray(g.filter(ImageFilter.MedianFilter(21)), dtype=np.float32)
        h = (a - bg) > 18
        hits = h.astype(np.int16) if hits is None else hits + h
        n += 1
    if n < 6:
        return None
    H, W = hits.shape
    x0, y0, x1, y1 = box or (0, 0, W, H)
    cw, ch = x1 - x0, y1 - y0
    freq = hits / n
    mask = np.zeros((H, W), bool)
    corners = ((y0, y0 + int(ch * .22), x0 + int(cw * .70), x1), (y0, y0 + int(ch * .22), x0, x0 + int(cw * .30)),
               (y1 - int(ch * .22), y1, x0 + int(cw * .70), x1), (y1 - int(ch * .22), y1, x0, x0 + int(cw * .30)))
    for cy0, cy1, cx0, cx1 in corners:
        c = largest_group(freq[cy0:cy1, cx0:cx1] >= min_share)
        if c.sum() > 120:
            mask[cy0:cy1, cx0:cx1] |= c
    ys, xs = np.nonzero(mask)
    if not len(ys):
        return None
    bx0, by0, bx1, by1 = xs.min(), ys.min(), xs.max() + 1, ys.max() + 1
    if (bx1 - bx0) > cw * 0.2 or (by1 - by0) > ch * 0.2:
        return None
    out = np.zeros((H, W), bool)
    out[max(0, by0 - pad):min(H, by1 + pad), max(0, bx0 - pad):min(W, bx1 + pad)] = True
    return out


def largest_group(c, gap=12):
    if not c.any():
        return c
    import cv2
    grown = cv2.dilate(c.astype(np.uint8), np.ones((2 * gap + 1, 2 * gap + 1), np.uint8))
    n, lab = cv2.connectedComponents(grown, connectivity=8)
    if n <= 2:
        return c
    counts = np.bincount(lab[c], minlength=n)
    return c & (lab == counts[1:].argmax() + 1)


def save_mask(mask, path):
    Image.fromarray((mask * 255).astype(np.uint8)).save(path)


def load_mask(path):
    return np.asarray(Image.open(path).convert('L')) > 127


def _lama():
    global _model
    if _model is None:
        import torch
        _model = torch.jit.load(str(MODEL), map_location='cpu').eval()
    return _model


def inpaint(img_path, mask, out_path, margin=128):
    rgb = np.asarray(Image.open(img_path).convert('RGB'))
    if mask.shape != rgb.shape[:2]:
        mask = np.asarray(Image.fromarray((mask * 255).astype(np.uint8)).resize((rgb.shape[1], rgb.shape[0]))) > 127
    ys, xs = np.nonzero(mask)
    H, W = mask.shape
    y0, y1 = max(0, ys.min() - margin), min(H, ys.max() + 1 + margin)
    x0, x1 = max(0, xs.min() - margin), min(W, xs.max() + 1 + margin)
    crop, cm = rgb[y0:y1, x0:x1], mask[y0:y1, x0:x1]
    if MODEL.exists():
        import torch
        h, w = cm.shape
        cp = np.pad(crop, ((0, (-h) % 8), (0, (-w) % 8), (0, 0)), mode='symmetric')
        mp = np.pad(cm, ((0, (-h) % 8), (0, (-w) % 8)), mode='symmetric')
        x = torch.from_numpy(np.ascontiguousarray(cp.transpose(2, 0, 1)).astype(np.float32) / 255).unsqueeze(0)
        mk = torch.from_numpy(mp.astype(np.float32))[None, None]
        with torch.inference_mode():
            y = _lama()(x, mk)
        res = np.clip(y[0].permute(1, 2, 0).float().numpy() * 255, 0, 255).astype(np.uint8)[:h, :w]
    else:
        import cv2
        res = cv2.inpaint(crop[..., ::-1].copy(), cm.astype(np.uint8) * 255, 5, cv2.INPAINT_TELEA)[..., ::-1]
    out = rgb.copy()
    out[y0:y1, x0:x1] = np.where(cm[..., None], res, crop)
    Image.fromarray(out).save(out_path, quality=95)
    return out_path
