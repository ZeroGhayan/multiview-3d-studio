# SPDX-License-Identifier: GPL-3.0-or-later
"""Núcleo 100% local: exportar vistas ortográficas (3D->2D) e projetar vistas editadas de volta (2D->3D)."""
import json
import math
import os

import bpy
import numpy as np
from mathutils import Matrix, Vector

META_NAME = "multiview_cameras.json"
COLLECTION = "MV3D_Views"
SIDES = ("front", "back", "left", "right")
TOPBOTTOM = ("top", "bottom")

# Rotação da câmera (Euler XYZ). Câmera olha pelo -Z local, "cima" da imagem = +Y local.
VIEW_ROT = {
    "front":  (math.pi / 2, 0.0, 0.0),          # câmera em -Y, olhando +Y
    "back":   (math.pi / 2, 0.0, math.pi),      # câmera em +Y, olhando -Y
    "left":   (math.pi / 2, 0.0, -math.pi / 2), # câmera em -X, olhando +X
    "right":  (math.pi / 2, 0.0, math.pi / 2),  # câmera em +X, olhando -X
    "top":    (0.0, 0.0, 0.0),                  # câmera em +Z, olhando -Z
    "bottom": (math.pi, 0.0, 0.0),              # câmera em -Z, olhando +Z
}
VIEW_DIR = {  # direção do centro do objeto até a câmera
    "front": (0, -1, 0), "back": (0, 1, 0), "left": (-1, 0, 0),
    "right": (1, 0, 0), "top": (0, 0, 1), "bottom": (0, 0, -1),
}


class LocalError(Exception):
    pass


def _rot_matrix(view):
    from mathutils import Euler
    return Euler(VIEW_ROT[view], "XYZ").to_matrix()


def eval_mesh_world(obj, depsgraph):
    """Vértices (mundo), normais por vértice (mundo), triângulos e UVs por canto."""
    ev = obj.evaluated_get(depsgraph)
    me = ev.to_mesh()
    try:
        me.calc_loop_triangles()
        mw = np.array(ev.matrix_world, dtype=np.float64)
        n = len(me.vertices)
        co = np.empty(n * 3, dtype=np.float64)
        me.vertices.foreach_get("co", co)
        co = co.reshape(n, 3)
        co = co @ mw[:3, :3].T + mw[:3, 3]
        nrm_mat = np.linalg.inv(mw[:3, :3]).T
        vn = np.empty(n * 3, dtype=np.float64)
        me.vertices.foreach_get("normal", vn)
        vn = vn.reshape(n, 3) @ nrm_mat.T
        ln = np.linalg.norm(vn, axis=1, keepdims=True)
        vn = vn / np.where(ln == 0, 1, ln)
        lt = me.loop_triangles
        t = len(lt)
        tris = np.empty(t * 3, dtype=np.int64)
        lt.foreach_get("vertices", tris)
        tris = tris.reshape(t, 3)
        loops = np.empty(t * 3, dtype=np.int64)
        lt.foreach_get("loops", loops)
        uvs = None
        if me.uv_layers.active is not None:
            uvl = me.uv_layers.active
            u = np.empty(len(me.loops) * 2, dtype=np.float64)
            try:
                uvl.uv.foreach_get("vector", u)
            except Exception:
                uvl.data.foreach_get("uv", u)
            uvs = u.reshape(-1, 2)[loops].reshape(t, 3, 2)
        return co, vn, tris, uvs
    finally:
        ev.to_mesh_clear()


def world_bbox(objs, depsgraph):
    pts = []
    for o in objs:
        co, _, _, _ = eval_mesh_world(o, depsgraph)
        if len(co):
            pts.append(co)
    if not pts:
        raise LocalError("A seleção não tem vértices.")
    p = np.concatenate(pts)
    return p.min(0), p.max(0)


# ---------------------------------------------------------------- 3D -> 2D
class ExportJob:
    """Exportação 3D->2D em passos (0.4.0).

    Uso:
        job = ExportJob(context, objs, out_dir, ...)
        job.prepare()            # thread principal: backup da cena, mundo, compositor
        while not job.done:      # thread principal: 1 vista por passo (a UI respira entre elas)
            job.step()
        files, meta = job.finish()   # grava multiview_cameras.json
        job.cleanup()            # SEMPRE (try/finally): restaura a cena e apaga câmeras/luzes temporárias
    """

    def __init__(self, context, objs, out_dir, resolution=1024, margin=0.1,
                 include_top_bottom=False, save_depth=True):
        self.context = context
        self.objs = list(objs)
        self.out_dir = bpy.path.abspath(out_dir)
        self.resolution = resolution
        self.margin = margin
        self.include_top_bottom = include_top_bottom
        self.save_depth = save_depth
        self.views = list(SIDES) + (list(TOPBOTTOM) if include_top_bottom else [])
        self.index = 0
        self.written = []
        self.prepared = False
        self.cleaned = False
        self.meta = None
        self.ng = None
        self.world = None
        self.coll = None
        self.hidden = {}
        self.created_coll = False

    @property
    def done(self):
        return self.index >= len(self.views)

    @property
    def total(self):
        return len(self.views)

    def next_view(self):
        return None if self.done else self.views[self.index]

    def prepare(self):
        os.makedirs(self.out_dir, exist_ok=True)
        context = self.context
        scene = context.scene
        self.scene = scene
        dg = context.evaluated_depsgraph_get()
        bmin, bmax = world_bbox(self.objs, dg)
        self.bmin, self.bmax = bmin, bmax
        self.center = (bmin + bmax) / 2.0
        self.diag = float(np.linalg.norm(bmax - bmin)) or 1.0

        self.old = dict(
            camera=scene.camera, engine=scene.render.engine,
            rx=scene.render.resolution_x, ry=scene.render.resolution_y, rp=scene.render.resolution_percentage,
            film=scene.render.film_transparent, fp=scene.render.filepath,
            fmt=scene.render.image_settings.file_format, cmode=scene.render.image_settings.color_mode,
            world=scene.world, comp=scene.render.use_compositing,
        )
        vl = context.view_layer
        self.vl = vl
        self.old_z = vl.use_pass_z
        self.comp_old = getattr(scene, "compositing_node_group", None)
        self.prepared = True  # a partir daqui cleanup() precisa restaurar

        sel = set(self.objs)
        for o in scene.objects:
            if o.type in {"MESH", "CURVE", "SURFACE", "META", "FONT"} and o not in sel:
                self.hidden[o] = o.hide_render
                o.hide_render = True

        coll = bpy.data.collections.get(COLLECTION)
        if coll is None:
            coll = bpy.data.collections.new(COLLECTION)
            scene.collection.children.link(coll)
            self.created_coll = True
        self.coll = coll
        for o in list(coll.objects):
            bpy.data.objects.remove(o, do_unlink=True)

        world = bpy.data.worlds.new("MV3D_World")
        self.world = world
        world.use_nodes = True
        bg = world.node_tree.nodes.get("Background")
        if bg:
            bg.inputs[0].default_value = (1.0, 1.0, 1.0, 1.0)
            bg.inputs[1].default_value = 1.0

        self.meta = {
            "format": "multiview_3d_studio.cameras", "version": 1,
            "blender": bpy.app.version_string,
            "objects": [o.name for o in self.objs],
            "bbox_min": bmin.tolist(), "bbox_max": bmax.tolist(), "center": self.center.tolist(),
            "resolution": [self.resolution, self.resolution], "margin": self.margin,
            "convention": "Blender: frente do objeto = -Y; câmera olha pelo -Z local. front=-Y, back=+Y, left=-X, right=+X, top=+Z, bottom=-Z.",
            "views": {},
        }
        scene.world = world
        scene.render.resolution_x = scene.render.resolution_y = int(self.resolution)
        scene.render.resolution_percentage = 100
        scene.render.film_transparent = True
        scene.render.image_settings.file_format = "PNG"
        scene.render.image_settings.color_mode = "RGBA"
        if self.save_depth:
            vl.use_pass_z = True
            ng = bpy.data.node_groups.new("MV3D_Comp", "CompositorNodeTree")
            self.ng = ng
            scene.compositing_node_group = ng
            rl = ng.nodes.new("CompositorNodeRLayers")
            fo = ng.nodes.new("CompositorNodeOutputFile")
            fo.name = "MV3D_DepthOut"
            fo.directory = os.path.join(self.out_dir, "depth")
            fo.format.media_type = "IMAGE"
            fo.format.file_format = "OPEN_EXR"
            fo.format.color_depth = "32"
            fo.file_output_items.new("FLOAT", "Depth")
            ng.links.new(rl.outputs["Depth"], fo.inputs["Depth"])
            scene.render.use_compositing = True
        return self

    def step(self):
        """Renderiza a próxima vista. Devolve o nome da vista renderizada (ou None se acabou)."""
        if self.done:
            return None
        v = self.views[self.index]
        scene = self.scene
        bmin, bmax, center, diag = self.bmin, self.bmax, self.center, self.diag
        margin = self.margin
        R = _rot_matrix(v)
        Rn = np.array(R, dtype=np.float64)
        corners = np.array([[x, y, z] for x in (bmin[0], bmax[0]) for y in (bmin[1], bmax[1]) for z in (bmin[2], bmax[2])])
        loc_c = (corners - center) @ Rn  # coordenadas no espaço da câmera (sem translação)
        ext = float(max(loc_c[:, 0].max() - loc_c[:, 0].min(), loc_c[:, 1].max() - loc_c[:, 1].min()))
        ortho = ext * (1.0 + 2.0 * margin) if ext > 0 else diag
        dist = diag * 1.5 + 0.1
        pos = center + np.array(VIEW_DIR[v], dtype=np.float64) * dist
        cam_data = bpy.data.cameras.new("MV3D_Cam_" + v)
        cam_data.type = "ORTHO"
        cam_data.ortho_scale = ortho
        cam_data.clip_start = max(1e-4, dist - diag)
        cam_data.clip_end = dist + diag * 2.0
        cam = bpy.data.objects.new("MV3D_Cam_" + v, cam_data)
        self.coll.objects.link(cam)
        cam.location = pos.tolist()
        cam.rotation_euler = VIEW_ROT[v]
        # luz presa à câmera (iluminação neutra, igual em todas as vistas)
        ld = bpy.data.lights.new("MV3D_Sun_" + v, "SUN")
        ld.energy = 2.0
        ld.angle = math.radians(15)
        sun = bpy.data.objects.new("MV3D_Sun_" + v, ld)
        self.coll.objects.link(sun)
        sun.parent = cam
        sun.rotation_euler = (math.radians(20), math.radians(15), 0)
        fill = bpy.data.lights.new("MV3D_Fill_" + v, "SUN")
        fill.energy = 0.6
        fo2 = bpy.data.objects.new("MV3D_Fill_" + v, fill)
        self.coll.objects.link(fo2)
        fo2.parent = cam
        fo2.rotation_euler = (math.radians(-25), math.radians(-30), 0)

        scene.camera = cam
        png = os.path.join(self.out_dir, v + ".png")
        scene.render.filepath = png
        if self.ng is not None:
            self.ng.nodes["MV3D_DepthOut"].file_name = v + "_"
        bpy.context.view_layer.update()
        bpy.ops.render.render(write_still=True)
        self.written.append(png)
        depth_rel = None
        if self.ng is not None:
            depth_rel = os.path.join("depth", v + "_Depth.exr")
        m = cam.matrix_world
        self.meta["views"][v] = {
            "image": v + ".png",
            "depth": depth_rel,
            "location": list(m.translation),
            "rotation_euler": list(VIEW_ROT[v]),
            "matrix_world": [list(r) for r in m],
            "ortho_scale": ortho,
            "clip_start": cam_data.clip_start, "clip_end": cam_data.clip_end,
            "resolution": [self.resolution, self.resolution],
        }
        self.index += 1
        return v

    def finish(self):
        meta_path = os.path.join(self.out_dir, META_NAME)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(self.meta, f, indent=2)
        return list(self.written), meta_path

    def cleanup(self):
        """Restaura a cena e remove câmeras/luzes/mundo/compositor temporários. Idempotente."""
        if self.cleaned or not self.prepared:
            self.cleaned = True
            return
        self.cleaned = True
        scene = self.scene
        old = self.old
        errors = []

        def attempt(fn):
            try:
                fn()
            except Exception as e:  # continua restaurando o resto
                errors.append(repr(e))

        attempt(lambda: setattr(scene, "camera", old["camera"]))
        attempt(lambda: setattr(scene.render, "resolution_x", old["rx"]))
        attempt(lambda: setattr(scene.render, "resolution_y", old["ry"]))
        attempt(lambda: setattr(scene.render, "resolution_percentage", old["rp"]))
        attempt(lambda: setattr(scene.render, "film_transparent", old["film"]))
        attempt(lambda: setattr(scene.render, "filepath", old["fp"]))
        attempt(lambda: setattr(scene.render.image_settings, "file_format", old["fmt"]))
        attempt(lambda: setattr(scene.render.image_settings, "color_mode", old["cmode"]))
        attempt(lambda: setattr(scene, "world", old["world"]))
        attempt(lambda: setattr(scene.render, "use_compositing", old["comp"]))
        attempt(lambda: setattr(self.vl, "use_pass_z", self.old_z))
        if self.ng is not None:
            attempt(lambda: setattr(scene, "compositing_node_group", self.comp_old))
            attempt(lambda: bpy.data.node_groups.remove(self.ng))
            self.ng = None
        for o, h in list(self.hidden.items()):
            attempt(lambda o=o, h=h: setattr(o, "hide_render", h))
        self.hidden = {}
        # câmeras e luzes temporárias (inclusive dados órfãos)
        if self.coll is not None:
            for o in list(self.coll.objects):
                attempt(lambda o=o: bpy.data.objects.remove(o, do_unlink=True))
        for c in list(bpy.data.cameras):
            if c.name.startswith("MV3D_Cam_") and c.users == 0:
                attempt(lambda c=c: bpy.data.cameras.remove(c))
        for l in list(bpy.data.lights):
            if (l.name.startswith("MV3D_Sun_") or l.name.startswith("MV3D_Fill_")) and l.users == 0:
                attempt(lambda l=l: bpy.data.lights.remove(l))
        if self.world is not None and self.world.users == 0:
            attempt(lambda: bpy.data.worlds.remove(self.world))
        if errors:
            try:
                from . import logger
                logger.warning("Exportar vistas: problemas ao restaurar a cena: %s", errors)
            except Exception:
                pass


def export_views(context, objs, out_dir, resolution=1024, margin=0.1,
                 include_top_bottom=False, save_depth=True):
    """Versão síncrona (headless/scripts): prepara, renderiza todas as vistas e restaura a cena."""
    job = ExportJob(context, objs, out_dir, resolution, margin, include_top_bottom, save_depth)
    try:
        job.prepare()
        while not job.done:
            job.step()
        return job.finish()
    finally:
        job.cleanup()


def _load_image(path, non_color=False):
    img = bpy.data.images.load(path, check_existing=False)
    try:
        if non_color:
            img.colorspace_settings.name = "Non-Color"
        w, h = img.size
        ch = img.channels
        a = np.empty(w * h * ch, dtype=np.float32)
        img.pixels.foreach_get(a)
        a = a.reshape(h, w, ch)
    finally:
        bpy.data.images.remove(img)
    return a


def ensure_uv(context, obj):
    me = obj.data
    if me.uv_layers.active is not None and len(me.uv_layers) > 0:
        return False
    for o in context.view_layer.objects:
        o.select_set(False)
    obj.select_set(True)
    context.view_layer.objects.active = obj
    prev_mode = obj.mode
    if prev_mode != "EDIT":
        bpy.ops.object.mode_set(mode="EDIT")
    bpy.ops.mesh.select_all(action="SELECT")
    bpy.ops.uv.smart_project(angle_limit=math.radians(66), island_margin=0.01)
    bpy.ops.object.mode_set(mode="OBJECT")
    return True


class Cancelled(Exception):
    """Levantada quando o usuário cancela uma operação local em andamento."""


def _check_cancel(cancel_event):
    if cancel_event is not None and cancel_event.is_set():
        raise Cancelled("Operação cancelada pelo usuário.")


def _report(progress, text, frac=None):
    if progress is not None:
        try:
            progress(text, frac)
        except Exception:
            pass


def _raster_uv_reference(uvs, tris_pos, tris_nrm, W, H):
    """Versão original (0.3.x), laço Python por triângulo. Mantida só para testes de equivalência."""
    pos = np.zeros((H, W, 3), np.float32)
    nrm = np.zeros((H, W, 3), np.float32)
    mask = np.zeros((H, W), bool)
    uvpx = uvs * np.array([W, H])
    for t in range(uvpx.shape[0]):
        p = uvpx[t]
        x0 = max(int(math.floor(p[:, 0].min() - 0.5)), 0)
        x1 = min(int(math.ceil(p[:, 0].max() + 0.5)), W - 1)
        y0 = max(int(math.floor(p[:, 1].min() - 0.5)), 0)
        y1 = min(int(math.ceil(p[:, 1].max() + 0.5)), H - 1)
        if x1 < x0 or y1 < y0:
            continue
        ax, ay = p[0]
        bx, by = p[1]
        cx, cy = p[2]
        den = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
        if abs(den) < 1e-12:
            continue
        xs = np.arange(x0, x1 + 1) + 0.5
        ys = np.arange(y0, y1 + 1) + 0.5
        gx, gy = np.meshgrid(xs, ys)
        w0 = ((by - cy) * (gx - cx) + (cx - bx) * (gy - cy)) / den
        w1 = ((cy - ay) * (gx - cx) + (ax - cx) * (gy - cy)) / den
        w2 = 1.0 - w0 - w1
        eps = -1e-4
        inside = (w0 >= eps) & (w1 >= eps) & (w2 >= eps)
        if not inside.any():
            ccx, ccy = p.mean(0)
            ix, iy = int(ccx), int(ccy)
            if 0 <= ix < W and 0 <= iy < H and not mask[iy, ix]:
                pos[iy, ix] = tris_pos[t].mean(0)
                nrm[iy, ix] = tris_nrm[t].mean(0)
                mask[iy, ix] = True
            continue
        sub_m = mask[y0:y1 + 1, x0:x1 + 1]
        new = inside
        P = (w0[..., None] * tris_pos[t][0] + w1[..., None] * tris_pos[t][1] + w2[..., None] * tris_pos[t][2])
        N = (w0[..., None] * tris_nrm[t][0] + w1[..., None] * tris_nrm[t][1] + w2[..., None] * tris_nrm[t][2])
        pos[y0:y1 + 1, x0:x1 + 1][new] = P[new]
        nrm[y0:y1 + 1, x0:x1 + 1][new] = N[new]
        sub_m |= new
    return pos, nrm, mask


def _bucket(n):
    """Menor potência de 2 >= n (mínimo 1)."""
    n = np.maximum(n, 1).astype(np.int64)
    return 1 << np.ceil(np.log2(n)).astype(np.int64)


def _raster_uv(uvs, tris_pos, tris_nrm, W, H, progress=None, cancel_event=None, max_cells=2_000_000):
    """Rasteriza triângulos no espaço UV (vetorizado em numpy, em lotes por tamanho de caixa).

    Resultado equivalente ao laço original (_raster_uv_reference):
    - triângulo normal: o último triângulo (maior índice) que cobre o texel vence;
    - triângulo degenerado (|den| < 1e-12 ou fora da imagem): ignorado;
    - triângulo fino (nenhum centro de texel dentro): marca o texel do centroide só se ele
      ainda não estiver marcado; como triângulos normais sempre sobrescrevem, no final um texel
      só fica com um triângulo fino se nenhum triângulo normal o cobrir, e nesse caso vale o
      PRIMEIRO triângulo fino que o marcou.
    """
    pos = np.zeros((H, W, 3), np.float32)
    nrm = np.zeros((H, W, 3), np.float32)
    mask = np.zeros((H, W), bool)
    T = int(uvs.shape[0])
    if T == 0:
        return pos, nrm, mask
    uvpx = np.asarray(uvs, dtype=np.float64) * np.array([W, H], dtype=np.float64)
    x0 = np.maximum(np.floor(uvpx[:, :, 0].min(1) - 0.5), 0).astype(np.int64)
    x1 = np.minimum(np.ceil(uvpx[:, :, 0].max(1) + 0.5), W - 1).astype(np.int64)
    y0 = np.maximum(np.floor(uvpx[:, :, 1].min(1) - 0.5), 0).astype(np.int64)
    y1 = np.minimum(np.ceil(uvpx[:, :, 1].max(1) + 0.5), H - 1).astype(np.int64)
    ax, ay = uvpx[:, 0, 0], uvpx[:, 0, 1]
    bx, by = uvpx[:, 1, 0], uvpx[:, 1, 1]
    cx, cy = uvpx[:, 2, 0], uvpx[:, 2, 1]
    den = (by - cy) * (ax - cx) + (cx - bx) * (ay - cy)
    valid = (x1 >= x0) & (y1 >= y0) & (np.abs(den) >= 1e-12)
    bw = np.where(valid, x1 - x0 + 1, 1)
    bh = np.where(valid, y1 - y0 + 1, 1)
    key = _bucket(bw) * 65536 + _bucket(bh)
    key[~valid] = -1

    best_norm = np.full(H * W, -1, np.int64)      # último triângulo normal que cobriu o texel
    win_w = np.zeros((H * W, 3), np.float64)      # pesos baricêntricos do vencedor
    thin_ids = []
    thin_pix = []

    idx_valid = np.nonzero(valid)[0]
    order = idx_valid[np.argsort(key[idx_valid], kind="stable")]
    keys_sorted = key[order]
    bounds = np.nonzero(np.diff(keys_sorted))[0] + 1
    groups = np.split(order, bounds) if len(order) else []
    done = 0
    total = max(1, len(order))
    for g in groups:
        _check_cancel(cancel_event)
        gw = int(_bucket(bw[g[:1]])[0])
        gh = int(_bucket(bh[g[:1]])[0])
        per = max(1, int(max_cells // (gw * gh)))
        for s0 in range(0, len(g), per):
            _check_cancel(cancel_event)
            ids = g[s0:s0 + per]
            n = len(ids)
            ox = np.arange(gw)[None, None, :]
            oy = np.arange(gh)[None, :, None]
            px = x0[ids][:, None, None] + ox
            py = y0[ids][:, None, None] + oy
            inb = (ox < bw[ids][:, None, None]) & (oy < bh[ids][:, None, None])
            gx = px + 0.5
            gy = py + 0.5
            d = den[ids][:, None, None]
            cxi = cx[ids][:, None, None]
            cyi = cy[ids][:, None, None]
            w0 = ((by[ids][:, None, None] - cyi) * (gx - cxi) + (cxi - bx[ids][:, None, None]) * (gy - cyi)) / d
            w1 = ((cyi - ay[ids][:, None, None]) * (gx - cxi) + (ax[ids][:, None, None] - cxi) * (gy - cyi)) / d
            w2 = 1.0 - w0 - w1
            eps = -1e-4
            inside = (w0 >= eps) & (w1 >= eps) & (w2 >= eps) & np.broadcast_to(inb, w0.shape)
            has = inside.reshape(n, -1).any(1)
            thin = ids[~has]
            if len(thin):
                # centroide (vetorizado); int() trunca em direção a zero, igual a astype(int)
                cc = uvpx[thin].mean(1)
                ix = cc[:, 0].astype(np.int64)
                iy = cc[:, 1].astype(np.int64)
                ok = (ix >= 0) & (ix < W) & (iy >= 0) & (iy < H)
                if ok.any():
                    thin_ids.append(thin[ok])
                    thin_pix.append(iy[ok] * W + ix[ok])
            ti, yy, xx = np.nonzero(inside)
            if len(ti):
                flat = (y0[ids][ti] + yy) * W + (x0[ids][ti] + xx)
                tri = ids[ti]
                prev = best_norm[flat].copy()
                np.maximum.at(best_norm, flat, tri)
                win = (tri > prev) & (best_norm[flat] == tri)
                if win.any():
                    fw = flat[win]
                    win_w[fw, 0] = w0[ti, yy, xx][win]
                    win_w[fw, 1] = w1[ti, yy, xx][win]
                    win_w[fw, 2] = w2[ti, yy, xx][win]
            done += n
            _report(progress, "Rasterizando triângulos %d%%..." % int(100 * done / total), done / total)

    _check_cancel(cancel_event)
    flat_pos = pos.reshape(-1, 3)
    flat_nrm = nrm.reshape(-1, 3)
    flat_mask = mask.reshape(-1)
    tp = np.asarray(tris_pos, dtype=np.float64)
    tn = np.asarray(tris_nrm, dtype=np.float64)

    # triângulos finos: vale o primeiro que marcou o texel, e só se nenhum normal o cobriu
    if thin_ids:
        thin_ids = np.concatenate(thin_ids).astype(np.int64)
        thin_pix = np.concatenate(thin_pix).astype(np.int64)
        first_thin = np.full(H * W, T + 1, np.int64)
        np.minimum.at(first_thin, thin_pix, thin_ids)
        cand = np.unique(thin_pix)
        cand = cand[(best_norm[cand] < 0)]
        if len(cand):
            tt = first_thin[cand]
            flat_pos[cand] = tp[tt].mean(1)
            flat_nrm[cand] = tn[tt].mean(1)
            flat_mask[cand] = True

    # triângulos normais sobrescrevem tudo
    pix = np.nonzero(best_norm >= 0)[0]
    if len(pix):
        tt = best_norm[pix]
        ww = win_w[pix]
        flat_pos[pix] = (ww[:, 0:1] * tp[tt, 0] + ww[:, 1:2] * tp[tt, 1] + ww[:, 2:3] * tp[tt, 2])
        flat_nrm[pix] = (ww[:, 0:1] * tn[tt, 0] + ww[:, 1:2] * tn[tt, 1] + ww[:, 2:3] * tn[tt, 2])
        flat_mask[pix] = True
    return pos, nrm, mask


def _sample(img, u, v):
    """Amostra bilinear; u,v em pixels (centro do pixel i em i+0.5), origem embaixo à esquerda."""
    H, W = img.shape[:2]
    x = np.clip(u - 0.5, 0, W - 1)
    y = np.clip(v - 0.5, 0, H - 1)
    x0 = np.floor(x).astype(np.int64); y0 = np.floor(y).astype(np.int64)
    x1 = np.minimum(x0 + 1, W - 1); y1 = np.minimum(y0 + 1, H - 1)
    fx = (x - x0); fy = (y - y0)
    if img.ndim == 3:
        fx = fx[..., None]; fy = fy[..., None]
    return ((img[y0, x0] * (1 - fx) + img[y0, x1] * fx) * (1 - fy)
            + (img[y1, x0] * (1 - fx) + img[y1, x1] * fx) * fy)


def _shift(a, dy, dx):
    """Equivale a np.roll(a, (dy, dx)) mas com as bordas preenchidas com 0/False (sem dar a volta)."""
    h, w = a.shape[:2]
    out = np.zeros_like(a)
    ys_d = slice(max(dy, 0), h + min(dy, 0))
    ys_s = slice(max(-dy, 0), h - max(dy, 0))
    xs_d = slice(max(dx, 0), w + min(dx, 0))
    xs_s = slice(max(-dx, 0), w - max(dx, 0))
    out[ys_d, xs_d] = a[ys_s, xs_s]
    return out


_NB = ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1))


def _dilate(color, filled, iterations, cancel_event=None):
    iterations = int(iterations)
    if iterations <= 0 or not filled.any():
        return color, filled
    H, W = filled.shape
    ys, xs = np.nonzero(filled)
    y0 = max(int(ys.min()) - iterations - 1, 0); y1 = min(int(ys.max()) + iterations + 2, H)
    x0 = max(int(xs.min()) - iterations - 1, 0); x1 = min(int(xs.max()) + iterations + 2, W)
    # caixa com margem de 'iterations' pixels: fora dela nada pode ser preenchido
    c = color[y0:y1, x0:x1]
    f = filled[y0:y1, x0:x1]
    if c is color[y0:y1, x0:x1] and (y0, x0, y1, x1) != (0, 0, H, W):
        c = c.copy(); f = f.copy()
    for _ in range(iterations):
        _check_cancel(cancel_event)
        todo = ~f
        if not todo.any():
            break
        acc = np.zeros_like(c)
        cnt = np.zeros(f.shape, np.float32)
        for dy, dx in _NB:
            src_f = _shift(f, dy, dx)
            src_c = _shift(c, dy, dx)
            acc += src_c * src_f[..., None]
            cnt += src_f
        grow = todo & (cnt > 0)
        if not grow.any():
            break
        c[grow] = acc[grow] / cnt[grow][:, None]
        f |= grow
    if (y0, x0, y1, x1) != (0, 0, H, W):
        color = color.copy(); filled = filled.copy()
        color[y0:y1, x0:x1] = c
        filled[y0:y1, x0:x1] = f
        return color, filled
    return c, f


def project_prepare(context, obj, views_dir, texture_size=1024, power=4.0,
                    use_depth=True, depth_tolerance=0.02, edited_suffix="",
                    base_color=(0.8, 0.8, 0.8), out_name=None, margin_px=8,
                    image_overrides=None):
    """Etapa 1 (thread principal do Blender): lê metadados, cria UV se faltar, copia a malha e
    os pixels das imagens para arrays numpy. Devolve um dict 'job' sem referências bpy."""
    import time as _time
    t0 = _time.time()
    views_dir = bpy.path.abspath(views_dir)
    meta_path = os.path.join(views_dir, META_NAME)
    if not os.path.isfile(meta_path):
        raise LocalError("Não encontrei %s em %s. Exporte as vistas primeiro." % (META_NAME, views_dir))
    with open(meta_path, "r", encoding="utf-8") as f:
        meta = json.load(f)

    made_uv = ensure_uv(context, obj)
    dg = context.evaluated_depsgraph_get()
    co, vn, tris, uvs = eval_mesh_world(obj, dg)
    if uvs is None:
        raise LocalError("Não foi possível criar UV para %s." % obj.name)

    views = []
    skipped = []
    for v, vm in meta["views"].items():
        base, ext = os.path.splitext(vm["image"])
        cand = os.path.join(views_dir, base + edited_suffix + ext)
        if not os.path.isfile(cand):
            cand = os.path.join(views_dir, vm["image"])
        if image_overrides and v in image_overrides and os.path.isfile(image_overrides[v]):
            cand = image_overrides[v]
        if not os.path.isfile(cand):
            skipped.append(v)
            continue
        img = _load_image(cand)
        depth = None
        if use_depth and vm.get("depth"):
            dpath = os.path.join(views_dir, vm["depth"])
            if os.path.isfile(dpath):
                depth = _load_image(dpath, non_color=True)
        views.append(dict(name=v, meta=vm, path=cand, image=img, depth=depth))
    if not views:
        raise LocalError("Nenhuma imagem de vista encontrada em %s." % views_dir)
    job = dict(
        obj_name=obj.name, views_dir=views_dir, meta=meta,
        co=co, vn=vn, tris=tris, uvs=uvs, made_uv=made_uv,
        triangles=int(len(tris)), views=views, skipped=skipped,
        texture_size=int(texture_size), power=float(power), use_depth=bool(use_depth),
        depth_tolerance=float(depth_tolerance), base_color=tuple(base_color),
        out_name=out_name or (obj.name + "_multiview"), margin_px=int(margin_px),
        prepare_seconds=round(_time.time() - t0, 3),
    )
    return job


def project_compute(job, progress=None, cancel_event=None):
    """Etapa 2 (pode rodar em thread de segundo plano): só numpy, sem bpy.
    progress(texto, fração) recebe o andamento; cancel_event interrompe com Cancelled."""
    import time as _time
    t0 = _time.time()
    times = {}
    W = H = int(job["texture_size"])
    co, vn, tris, uvs = job["co"], job["vn"], job["tris"], job["uvs"]
    meta = job["meta"]
    _report(progress, "Rasterizando triângulos 0%%...", 0.0)
    _check_cancel(cancel_event)
    pos, nrm, mask = _raster_uv(uvs, co[tris], vn[tris], W, H, progress=progress, cancel_event=cancel_event)
    times["raster"] = round(_time.time() - t0, 3)
    ln = np.linalg.norm(nrm, axis=-1, keepdims=True)
    nrm = nrm / np.where(ln == 0, 1, ln)

    bmin = np.array(meta["bbox_min"]); bmax = np.array(meta["bbox_max"])
    diag = float(np.linalg.norm(bmax - bmin)) or 1.0
    tol = job["depth_tolerance"] * diag
    power = job["power"]

    acc = np.zeros((H * W, 3), np.float64)
    wsum = np.zeros(H * W, np.float64)
    used = []
    P = pos.reshape(-1, 3).astype(np.float64)
    N = nrm.reshape(-1, 3).astype(np.float64)
    flat_mask = mask.reshape(-1)

    nviews = len(job["views"])
    for i, vd in enumerate(job["views"]):
        _check_cancel(cancel_event)
        v, vm = vd["name"], vd["meta"]
        _report(progress, "Projetando vista %d/%d (%s)..." % (i + 1, nviews, v), (i) / max(1, nviews))
        img = vd["image"]
        ih, iw = img.shape[:2]
        rgb = img[..., :3].astype(np.float64)
        alpha = img[..., 3].astype(np.float64) if img.shape[2] == 4 else np.ones((ih, iw))

        M = np.array(vm["matrix_world"], dtype=np.float64)
        R = M[:3, :3]
        cam_pos = M[:3, 3]
        to_cam = R[:, 2]  # +Z local da câmera aponta para ela
        s = float(vm["ortho_scale"])
        pc = (P - cam_pos) @ R  # mundo -> espaço da câmera
        u = (pc[:, 0] / s + 0.5) * iw
        vv = (pc[:, 1] / s + 0.5) * ih
        depth = -pc[:, 2]
        inside = (u >= 0) & (u < iw) & (vv >= 0) & (vv < ih) & flat_mask
        facing = N @ to_cam
        w = np.clip(facing, 0.0, 1.0) ** power

        col = _sample(rgb, u, vv)
        a = _sample(alpha[..., None], u, vv)[:, 0]
        w *= np.clip(a, 0.0, 1.0)

        dimg = vd["depth"]
        if dimg is not None:
            dh, dw = dimg.shape[:2]
            # profundidade: vizinho mais próximo, usando o mínimo local para não perder bordas
            xi = np.clip((u / iw * dw).astype(np.int64), 0, dw - 1)
            yi = np.clip((vv / ih * dh).astype(np.int64), 0, dh - 1)
            dmin = dimg[yi, xi, 0].astype(np.float64)
            for ddy in (-1, 0, 1):
                for ddx in (-1, 0, 1):
                    yy = np.clip(yi + ddy, 0, dh - 1); xx = np.clip(xi + ddx, 0, dw - 1)
                    dmin = np.minimum(dmin, dimg[yy, xx, 0])
            visible = depth <= dmin + tol
            w *= visible
        w *= inside
        acc += col * w[:, None]
        wsum += w
        used.append(v)

    if not used:
        raise LocalError("Nenhuma imagem de vista encontrada em %s." % job["views_dir"])
    times["project"] = round(_time.time() - t0 - times["raster"], 3)

    _check_cancel(cancel_event)
    _report(progress, "Preenchendo bordas e sangria da textura...", 0.9)
    color = np.zeros((H * W, 3), np.float64)
    painted = wsum > 1e-6
    color[painted] = acc[painted] / wsum[painted][:, None]
    color = color.reshape(H, W, 3)
    painted2 = painted.reshape(H, W)

    # texels da malha sem nenhuma vista (virados para longe / ocluídos): copia do vizinho pintado
    filled = painted2.copy()
    color, filled = _dilate(color, filled, 64, cancel_event)
    # fora das ilhas: fundo base
    color[~filled] = job["base_color"]
    # sangria (padding) para fora das ilhas UV, evita costuras
    pad_color = color.copy()
    pad_filled = mask | painted2
    _check_cancel(cancel_event)
    pad_color, pad_filled = _dilate(pad_color, pad_filled.copy(), int(job["margin_px"]), cancel_event)
    out = np.ones((H, W, 4), np.float32)
    out[..., :3] = pad_color
    _check_cancel(cancel_event)
    times["total_compute"] = round(_time.time() - t0, 3)
    _report(progress, "Gravando textura...", 0.97)
    return dict(out=out, W=W, H=H, used=used, skipped=list(job["skipped"]),
                texels_mesh=int(mask.sum()), texels_painted=int((painted2 & mask).sum()),
                times=times, triangles=job["triangles"])


def project_apply(context, obj, job, result):
    """Etapa 3 (thread principal): grava a imagem PNG e liga no Base Color do material."""
    out = result["out"]
    W, H = result["W"], result["H"]
    views_dir = job["views_dir"]
    name = job["out_name"]
    img = bpy.data.images.get(name)
    if img is not None and tuple(img.size) != (W, H):
        bpy.data.images.remove(img)
        img = None
    if img is None:
        img = bpy.data.images.new(name, W, H, alpha=True)
    img.pixels.foreach_set(out.reshape(-1))
    out_path = os.path.join(views_dir, name + ".png")
    img.filepath_raw = out_path
    img.file_format = "PNG"
    img.save()
    img.source = "FILE"
    img.filepath = out_path
    img.reload()

    # material Principled BSDF
    mat = obj.data.materials[0] if len(obj.data.materials) and obj.data.materials[0] else None
    if mat is None:
        mat = bpy.data.materials.new(obj.name + "_multiview_mat")
        if len(obj.data.materials):
            obj.data.materials[0] = mat
        else:
            obj.data.materials.append(mat)
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is None:
        bsdf = nt.nodes.new("ShaderNodeBsdfPrincipled")
        outn = next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"), None) or nt.nodes.new("ShaderNodeOutputMaterial")
        nt.links.new(bsdf.outputs[0], outn.inputs["Surface"])
    tex = next((n for n in nt.nodes if n.type == "TEX_IMAGE" and n.label == "MV3D"), None)
    if tex is None:
        tex = nt.nodes.new("ShaderNodeTexImage")
        tex.label = "MV3D"
        tex.location = (bsdf.location.x - 320, bsdf.location.y)
    tex.image = img
    nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])

    stats = dict(used=result["used"], skipped=result["skipped"], made_uv=job["made_uv"], out_path=out_path,
                 texels_mesh=result["texels_mesh"], texels_painted=result["texels_painted"],
                 material=mat.name, image=img.name, triangles=result.get("triangles"),
                 times=result.get("times"))
    return img, stats


def project_views(context, obj, views_dir, texture_size=1024, power=4.0,
                  use_depth=True, depth_tolerance=0.02, edited_suffix="",
                  base_color=(0.8, 0.8, 0.8), out_name=None, margin_px=8,
                  image_overrides=None, progress=None, cancel_event=None):
    """Versão síncrona (headless/scripts): preparar -> calcular -> aplicar."""
    job = project_prepare(context, obj, views_dir, texture_size=texture_size, power=power,
                          use_depth=use_depth, depth_tolerance=depth_tolerance,
                          edited_suffix=edited_suffix, base_color=base_color, out_name=out_name,
                          margin_px=margin_px, image_overrides=image_overrides)
    result = project_compute(job, progress=progress, cancel_event=cancel_event)
    return project_apply(context, obj, job, result)
