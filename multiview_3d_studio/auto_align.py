# SPDX-License-Identifier: GPL-3.0-or-later
"""Alinhamento automático pela silhueta.

Para cada vista exportada (<vista>.png, com alpha = silhueta do modelo), pega a
imagem original correspondente, separa o sujeito do fundo, e procura escala
uniforme + deslocamento que maximizam o IoU entre as duas silhuetas.
Salva <views_dir>/aligned/<vista>_aligned.png no tamanho da vista exportada,
com alpha = silhueta do modelo (mais 3 px de borda preenchida com a cor mais
próxima do sujeito, para evitar bordas escuras na projeção).

Somente Python + numpy + bpy.data.images.
"""
import json
import os
import time
from collections import deque

import bpy
import numpy as np

from . import logger

META_NAME = "multiview_cameras.json"
ALIGNED_DIR = "aligned"
ALL_VIEWS = ("front", "back", "left", "right", "top", "bottom")


def views_in_order(meta):
    """0.5.0: vistas padrão na ordem clássica e depois as demais vistas presentes nos metadados
    (auxiliares 3/4 e câmeras livres cam_*), na ordem em que foram gravadas."""
    names = list(meta.get("views", {}).keys())
    return [v for v in ALL_VIEWS if v in names] + [v for v in names if v not in ALL_VIEWS]
IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff")
EDGE_PAD = 3
FLIP_WARN = 0.08


class AlignError(Exception):
    pass


class AlignCancelled(Exception):
    """Levantada quando o usuário cancela o alinhamento."""


def _check_cancel(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise AlignCancelled("Alinhamento cancelado pelo usuário.")


# ------------------------------------------------------------------ imagens
def load_image(path):
    img = bpy.data.images.load(path, check_existing=False)
    try:
        w, h = img.size
        ch = img.channels
        a = np.empty(w * h * ch, dtype=np.float32)
        img.pixels.foreach_get(a)
        a = a.reshape(h, w, ch)
    finally:
        bpy.data.images.remove(img)
    if ch == 1:
        a = np.repeat(a, 3, axis=2)
    if a.shape[2] == 3:
        a = np.concatenate([a, np.ones(a.shape[:2] + (1,), np.float32)], axis=2)
    return a[..., :4]


def save_image(arr, path):
    h, w = arr.shape[:2]
    img = bpy.data.images.new("mv3d_aligned_tmp", w, h, alpha=True)
    try:
        img.pixels.foreach_set(np.ascontiguousarray(arr, dtype=np.float32).reshape(-1))
        img.filepath_raw = path
        img.file_format = "PNG"
        img.save()
    finally:
        bpy.data.images.remove(img)


def find_view_image(folder, view):
    if not folder or not os.path.isdir(folder):
        return None
    for ext in IMG_EXTS:
        for name in (view + ext, view + ext.upper()):
            p = os.path.join(folder, name)
            if os.path.isfile(p):
                return p
    return None


# ------------------------------------------------------------------ máscaras
def subject_mask(rgba, tol=0.10, cancel_event=None):
    """Devolve (máscara, modo). modo = 'alpha' ou 'flood-fill'."""
    h, w = rgba.shape[:2]
    alpha = rgba[..., 3]
    if float((alpha < 0.95).mean()) >= 0.01:
        return alpha > 0.5, "alpha"
    rgb = rgba[..., :3]
    border = np.concatenate([rgb[0], rgb[-1], rgb[:, 0], rgb[:, -1]], axis=0)
    bg = np.median(border, axis=0)
    cand = np.sqrt(((rgb - bg) ** 2).sum(-1)) <= tol * np.sqrt(3.0)
    # flood-fill a partir das bordas, só por pixels candidatos (4-conectado)
    reach = np.zeros((h, w), bool)
    q = deque()
    for x in range(w):
        for y in (0, h - 1):
            if cand[y, x] and not reach[y, x]:
                reach[y, x] = True
                q.append((y, x))
    for y in range(h):
        for x in (0, w - 1):
            if cand[y, x] and not reach[y, x]:
                reach[y, x] = True
                q.append((y, x))
    steps = 0
    while q:
        steps += 1
        if steps % 20000 == 0:
            _check_cancel(cancel_event)
        y, x = q.popleft()
        if y > 0 and cand[y - 1, x] and not reach[y - 1, x]:
            reach[y - 1, x] = True; q.append((y - 1, x))
        if y < h - 1 and cand[y + 1, x] and not reach[y + 1, x]:
            reach[y + 1, x] = True; q.append((y + 1, x))
        if x > 0 and cand[y, x - 1] and not reach[y, x - 1]:
            reach[y, x - 1] = True; q.append((y, x - 1))
        if x < w - 1 and cand[y, x + 1] and not reach[y, x + 1]:
            reach[y, x + 1] = True; q.append((y, x + 1))
    return ~reach, "flood-fill"


def bbox(mask):
    ys, xs = np.nonzero(mask)
    if len(xs) == 0:
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def _resize_mask(mask, out_h, out_w, scale, off_x, off_y):
    """Amostra a máscara: src = (dst - off) / scale (nearest)."""
    h, w = mask.shape
    yy = (np.arange(out_h) + 0.5 - off_y) / scale - 0.5
    xx = (np.arange(out_w) + 0.5 - off_x) / scale - 0.5
    yi = np.rint(yy).astype(np.int64)
    xi = np.rint(xx).astype(np.int64)
    vy = (yi >= 0) & (yi < h)
    vx = (xi >= 0) & (xi < w)
    yi = np.clip(yi, 0, h - 1)
    xi = np.clip(xi, 0, w - 1)
    out = mask[yi][:, xi]
    return out & vy[:, None] & vx[None, :]


def iou(a, b):
    u = np.logical_or(a, b).sum()
    return float(np.logical_and(a, b).sum() / u) if u else 0.0


# ------------------------------------------------------------------ alinhamento
def _align_masks(src, tgt, work=128, cancel_event=None):
    """Procura escala e deslocamento (src -> tgt) maximizando IoU. Coordenadas em pixels de tgt."""
    H, W = tgt.shape
    f = work / float(max(H, W))
    wh, ww = max(8, int(round(H * f))), max(8, int(round(W * f)))
    # reduz alvo
    ty = np.clip((np.arange(wh) + 0.5) / f, 0, H - 1).astype(np.int64)
    tx = np.clip((np.arange(ww) + 0.5) / f, 0, W - 1).astype(np.int64)
    tgt_s = tgt[ty][:, tx]

    sb = bbox(src)
    tb = bbox(tgt)
    if sb is None or tb is None:
        raise AlignError("Silhueta vazia.")
    sw, sh = sb[2] - sb[0], sb[3] - sb[1]
    tw, th = tb[2] - tb[0], tb[3] - tb[1]
    s0 = 0.5 * (tw / sw + th / sh)
    scx, scy = (sb[0] + sb[2]) / 2.0, (sb[1] + sb[3]) / 2.0
    tcx, tcy = (tb[0] + tb[2]) / 2.0, (tb[1] + tb[3]) / 2.0
    dx0 = tcx - s0 * scx
    dy0 = tcy - s0 * scy

    def score(s, dx, dy):
        m = _resize_mask(src, wh, ww, s * f, dx * f, dy * f)
        return iou(m, tgt_s)

    init_iou = score(s0, dx0, dy0)
    best = (init_iou, s0, dx0, dy0)
    # coarse-to-fine: (faixa de escala relativa, passo de escala, raio de deslocamento em px de trabalho, passo)
    stages = [(0.15, 0.05, 12, 3), (0.06, 0.02, 4, 1), (0.02, 0.01, 1.5, 0.5)]
    for srange, sstep, drange, dstep in stages:
        _, bs, bdx, bdy = best
        scales = bs * (1.0 + np.arange(-srange, srange + 1e-9, sstep))
        # deslocamentos em pixels do trabalho -> pixels de tgt
        dvals = np.arange(-drange, drange + 1e-9, dstep) / f
        for s in scales:
            _check_cancel(cancel_event)
            # manter o centro do bbox da origem fixo ao mudar a escala em torno de bs
            cx_src = (bdx + bs * scx)
            cy_src = (bdy + bs * scy)
            for ddx in dvals:
                for ddy in dvals:
                    dx = cx_src - s * scx + ddx
                    dy = cy_src - s * scy + ddy
                    v = score(s, dx, dy)
                    if v > best[0] + 1e-6:
                        best = (v, float(s), float(dx), float(dy))
    return best, init_iou, (s0, dx0, dy0)


def _sample_bilinear(img, sx, sy):
    h, w = img.shape[:2]
    valid = (sx >= -0.5) & (sx <= w - 0.5) & (sy >= -0.5) & (sy <= h - 0.5)
    x = np.clip(sx, 0, w - 1)
    y = np.clip(sy, 0, h - 1)
    x0 = np.floor(x).astype(np.int64); y0 = np.floor(y).astype(np.int64)
    x1 = np.minimum(x0 + 1, w - 1); y1 = np.minimum(y0 + 1, h - 1)
    fx = (x - x0)[..., None]; fy = (y - y0)[..., None]
    out = ((img[y0, x0] * (1 - fx) + img[y0, x1] * fx) * (1 - fy)
           + (img[y1, x0] * (1 - fx) + img[y1, x1] * fx) * fy)
    return out, valid


def _dilate(mask, n):
    m = mask.copy()
    for _ in range(n):
        p = np.pad(m, 1, constant_values=False)
        m = (p[1:-1, 1:-1] | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:]
             | p[:-2, :-2] | p[:-2, 2:] | p[2:, :-2] | p[2:, 2:])
    return m


def _fill_nearest(rgb, known, region):
    """Preenche pixels de 'region' ainda não conhecidos com a cor conhecida mais próxima (dilatação)."""
    rgb = rgb.copy()
    known = known.copy()
    todo = region & ~known
    guard = 0
    while todo.any() and guard < 64:
        guard += 1
        acc = np.zeros_like(rgb)
        cnt = np.zeros(known.shape, np.float32)
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if dy == 0 and dx == 0:
                    continue
                k = np.roll(np.roll(known, dy, 0), dx, 1)
                c = np.roll(np.roll(rgb, dy, 0), dx, 1)
                if dy > 0: k[:dy] = False
                if dy < 0: k[dy:] = False
                if dx > 0: k[:, :dx] = False
                if dx < 0: k[:, dx:] = False
                acc += c * k[..., None]
                cnt += k
        grow = todo & (cnt > 0)
        if not grow.any():
            break
        rgb[grow] = acc[grow] / cnt[grow][:, None]
        known |= grow
        todo &= ~grow
    return rgb


def align_compute(view, ref, src, ref_path, src_path, out_path, tol=0.10, auto_flip=False,
                  cancel_event=None):
    """Parte só numpy (pode rodar em thread): recebe arrays RGBA já carregados.
    Devolve (imagem_alinhada, stats). Não usa bpy."""
    t0 = time.time()
    _check_cancel(cancel_event)
    H, W = ref.shape[:2]
    tgt = ref[..., 3] > 0.5
    if not tgt.any():
        raise AlignError("A vista exportada %s não tem silhueta (alpha vazio)." % ref_path)
    smask, mode = subject_mask(src, tol, cancel_event)
    frac = float(smask.mean())
    if frac < 0.002 or frac > 0.98:
        raise AlignError("Não consegui separar o sujeito do fundo em %s (sujeito = %.1f%% da imagem, modo %s). "
                         "Ajuste a tolerância de fundo." % (src_path, frac * 100, mode))

    (best_iou, s, dx, dy), init_iou, _ = _align_masks(smask, tgt, cancel_event=cancel_event)
    # espelhamento horizontal
    _check_cancel(cancel_event)
    (flip_iou, fs, fdx, fdy), _, _ = _align_masks(smask[:, ::-1], tgt, cancel_event=cancel_event)
    _check_cancel(cancel_event)
    flipped = False
    flip_warn = False
    if flip_iou > best_iou + FLIP_WARN:
        if auto_flip:
            flipped = True
        else:
            flip_warn = True
    if flipped:
        best_iou, s, dx, dy = flip_iou, fs, fdx, fdy
        smask_used = smask[:, ::-1]
        src_used = src[:, ::-1]
    else:
        smask_used = smask
        src_used = src

    # render no tamanho da vista exportada
    gy, gx = np.mgrid[0:H, 0:W].astype(np.float64)
    sx = (gx + 0.5 - dx) / s - 0.5
    sy = (gy + 0.5 - dy) / s - 0.5
    col, valid = _sample_bilinear(src_used[..., :3].astype(np.float64), sx, sy)
    subj_t = _resize_mask(smask_used, H, W, s, dx, dy) & valid

    region = _dilate(tgt, EDGE_PAD)
    known = subj_t & valid
    rgb = np.where(known[..., None], col, 0.0)
    rgb = _fill_nearest(rgb, known, region | known)
    out = np.zeros((H, W, 4), np.float32)
    out[..., :3] = rgb
    out[..., 3] = region.astype(np.float32)
    st = dict(view=view, source=src_path, reference=ref_path, bg_mode=mode,
              subject_fraction=round(frac, 4), iou_initial=round(init_iou, 4), iou=round(best_iou, 4),
              iou_flipped=round(flip_iou, 4), flipped=flipped, flip_warning=flip_warn,
              scale=round(float(s), 4), dx=round(float(dx), 2), dy=round(float(dy), 2),
              out_path=out_path, seconds=round(time.time() - t0, 2))
    logger.info("Alinhar %s: origem=%s modo_fundo=%s sujeito=%.1f%% IoU_inicial=%.3f IoU_final=%.3f "
                "IoU_espelhado=%.3f espelhado=%s aviso_espelho=%s escala=%.4f dx=%.1f dy=%.1f salvo=%s (%.1f s)",
                view, src_path, mode, frac * 100, init_iou, best_iou, flip_iou, flipped, flip_warn,
                s, dx, dy, out_path, st["seconds"])
    if flip_warn:
        logger.warning("Alinhar %s: a imagem espelhada horizontalmente encaixa bem melhor (IoU %.3f contra %.3f). "
                       "Talvez esquerda/direita ou a orientação estejam invertidas. Ligue 'Permitir espelhamento "
                       "automático' se quiser que o add-on espelhe.", view, flip_iou, best_iou)
    if best_iou < 0.75:
        logger.warning("Alinhar %s: IoU baixo (%.3f). Confira a prévia %s.", view, best_iou, out_path)
    return out, st


def align_view(view, ref_path, src_path, out_path, tol=0.10, auto_flip=False, cancel_event=None):
    """Versão síncrona: carrega (bpy), calcula (numpy) e salva (bpy)."""
    ref = load_image(ref_path)
    src = load_image(src_path)
    out, st = align_compute(view, ref, src, ref_path, src_path, out_path, tol, auto_flip, cancel_event)
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    save_image(out, out_path)
    return st


def align_prepare(views_dir, sources):
    """Etapa 1 (thread principal): confere metadados e carrega as imagens para arrays numpy."""
    views_dir = bpy.path.abspath(views_dir)
    meta_path = os.path.join(views_dir, META_NAME)
    if not os.path.isfile(meta_path):
        raise AlignError("Não encontrei %s em %s. Exporte as vistas primeiro." % (META_NAME, views_dir))
    with open(meta_path, "r", encoding="utf-8") as f:
        meta = json.load(f)
    out_dir = os.path.join(views_dir, ALIGNED_DIR)
    jobs, skipped = [], []
    order = views_in_order(meta)
    extra = [v for v in order if v not in ALL_VIEWS]
    if extra:
        logger.info("Alinhamento: vistas auxiliares nos metadados: %s", extra)
    for view in order:
        ref = os.path.join(views_dir, meta["views"][view]["image"])
        src = sources.get(view)
        if not src or not os.path.isfile(src) or not os.path.isfile(ref):
            skipped.append(view)
            continue
        jobs.append(dict(view=view, ref=load_image(ref), src=load_image(src), ref_path=ref, src_path=src,
                         out_path=os.path.join(out_dir, view + "_aligned.png")))
    if not jobs:
        raise AlignError("Nenhuma vista tem imagem original correspondente.")
    return dict(views_dir=views_dir, out_dir=out_dir, jobs=jobs, skipped=skipped)


def align_compute_all(prep, tol=0.10, auto_flip=False, progress=None, cancel_event=None):
    """Etapa 2 (thread de segundo plano): só numpy. Devolve lista de (vista, imagem, stats)."""
    import threading
    outs = []
    n = len(prep["jobs"])
    for i, j in enumerate(prep["jobs"]):
        _check_cancel(cancel_event)
        if progress is not None:
            progress("Alinhando vista %d/%d (%s)..." % (i + 1, n, j["view"]), i / float(n))
        logger.info("Alinhar %s: calculando (thread %s)", j["view"], threading.current_thread().name)
        out, st = align_compute(j["view"], j["ref"], j["src"], j["ref_path"], j["src_path"], j["out_path"],
                                tol, auto_flip, cancel_event)
        outs.append((j["view"], out, st))
    _check_cancel(cancel_event)
    return outs


def align_save_all(prep, outs):
    """Etapa 3 (thread principal): salva as prévias PNG e monta o resultado (igual ao align_all)."""
    os.makedirs(prep["out_dir"], exist_ok=True)
    results = {}
    for view, out, st in outs:
        save_image(out, st["out_path"])
        results[view] = st
    mean_iou = float(np.mean([r["iou"] for r in results.values()]))
    return dict(results=results, skipped=list(prep["skipped"]), mean_iou=mean_iou, out_dir=prep["out_dir"])


def align_all(views_dir, sources, tol=0.10, auto_flip=False):
    """sources: dict vista -> caminho da imagem original (ou None)."""
    views_dir = bpy.path.abspath(views_dir)
    meta_path = os.path.join(views_dir, META_NAME)
    if not os.path.isfile(meta_path):
        raise AlignError("Não encontrei %s em %s. Exporte as vistas primeiro." % (META_NAME, views_dir))
    with open(meta_path, "r", encoding="utf-8") as f:
        meta = json.load(f)
    out_dir = os.path.join(views_dir, ALIGNED_DIR)
    logger.info("Alinhamento automático: início. pasta=%s tolerância=%.3f espelhamento_automático=%s origens=%s",
                views_dir, tol, auto_flip, {k: v for k, v in sources.items() if v})
    results, skipped = {}, []
    t0 = time.time()
    for view in views_in_order(meta):
        ref = os.path.join(views_dir, meta["views"][view]["image"])
        src = sources.get(view)
        if not src or not os.path.isfile(src) or not os.path.isfile(ref):
            skipped.append(view)
            continue
        results[view] = align_view(view, ref, src, os.path.join(out_dir, view + "_aligned.png"), tol, auto_flip)
    if not results:
        raise AlignError("Nenhuma vista tem imagem original correspondente.")
    mean_iou = float(np.mean([r["iou"] for r in results.values()]))
    logger.info("Alinhamento automático: concluído em %.1f s. vistas=%s puladas=%s IoU_médio=%.3f prévias=%s",
                time.time() - t0, list(results), skipped, mean_iou, out_dir)
    return dict(results=results, skipped=skipped, mean_iou=mean_iou, out_dir=out_dir)
