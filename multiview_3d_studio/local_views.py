# SPDX-License-Identifier: GPL-3.0-or-later
"""Núcleo 100% local: exportar vistas ortográficas (3D->2D) e projetar vistas editadas de volta (2D->3D).

0.5.0 — vistas auxiliares:
- vistas 3/4 ortográficas (front_left, front_right, back_left, back_right) com elevação opcional;
- câmeras livres da cena (ORTHO ou PERSP), exportadas sem nunca alterar/apagar as câmeras do usuário;
- projeção 2D->3D lê todas as vistas de multiview_cameras.json, com projeção em perspectiva exata.
"""
import json
import math
import os
import re
import time
import unicodedata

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

# 0.5.0: vistas auxiliares 3/4. Azimute em graus em torno de Z, 0 = frente (câmera em -Y),
# positivo gira para +X (direita do modelo visto de frente).
THREE_QUARTER = (("front_right", 45.0), ("front_left", -45.0),
                 ("back_right", 135.0), ("back_left", -135.0))
TEMP_PREFIX = "MV3D_"
AUX_SOURCES = ("three_quarter", "scene_camera")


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


# ---------------------------------------------------------------- 0.5.0: utilidades de câmera
def _log():
    try:
        from . import logger
        return logger
    except Exception:
        return None


def _loginfo(msg, *args):
    lg = _log()
    if lg is not None:
        try:
            lg.info(msg, *args)
        except Exception:
            pass


def _logwarn(msg, *args):
    lg = _log()
    if lg is not None:
        try:
            lg.warning(msg, *args)
        except Exception:
            pass


def slugify(name):
    """Nome limpo para arquivos/vistas: minúsculas, sem acentos, só [a-z0-9_]."""
    txt = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode("ascii")
    txt = re.sub(r"[^a-zA-Z0-9]+", "_", txt).strip("_").lower()
    return txt or "camera"


def unique_view_name(base, taken):
    """Devolve base, ou base_2, base_3... se já estiver em 'taken' (conjunto, atualizado)."""
    name = base
    k = 2
    while name in taken:
        name = "%s_%d" % (base, k)
        k += 1
    taken.add(name)
    return name


def look_rotation(direction_to_camera, up=(0.0, 0.0, 1.0)):
    """Matriz de rotação 3x3 (colunas = eixos locais) de uma câmera que fica na direção dada
    a partir do centro e olha para o centro, com o 'cima' da imagem o mais próximo possível de 'up'.
    Para as 6 vistas padrão reproduz exatamente VIEW_ROT."""
    z = np.array(direction_to_camera, dtype=np.float64)
    z = z / (np.linalg.norm(z) or 1.0)
    u = np.array(up, dtype=np.float64)
    x = np.cross(u, z)
    if np.linalg.norm(x) < 1e-9:  # olhando exatamente de cima/baixo
        x = np.array((1.0, 0.0, 0.0)) if z[2] > 0 else np.array((-1.0, 0.0, 0.0))
        if z[2] < 0:
            x = np.array((1.0, 0.0, 0.0))
    x = x / np.linalg.norm(x)
    y = np.cross(z, x)
    y = y / np.linalg.norm(y)
    return np.stack([x, y, z], axis=1)


def three_quarter_direction(azimuth_deg, elevation_deg):
    """Direção (unitária) do centro até a câmera 3/4. Azimute 0 = frente (-Y); elevação positiva = câmera acima."""
    a = math.radians(float(azimuth_deg))
    e = math.radians(float(elevation_deg))
    return np.array((math.sin(a) * math.cos(e), -math.cos(a) * math.cos(e), math.sin(e)), dtype=np.float64)


def camera_frame_params(cam_data, scene):
    """Parâmetros exatos de projeção da câmera, obtidos de Camera.view_frame(scene).

    view_frame já considera tipo (ORTHO/PERSP), sensor_fit, sensor_width/height, lens, shift,
    ortho_scale e a proporção/aspecto de pixel do render atual. Os cantos são devolvidos no
    espaço local da câmera; para PERSP ficam no plano z = frame_z (< 0), para ORTHO em z = -1.

    PERSP: um ponto (x, y, z) no espaço da câmera (z < 0 à frente) projeta em
        u = (((x / -z) - shift_x) / tan_half_fov_x * 0.5 + 0.5) * largura
        v = (((y / -z) - shift_y) / tan_half_fov_y * 0.5 + 0.5) * altura
    ORTHO: u = ((x - center_x) / (right - left) * 0.5 + 0.5) * largura (idem v com y).
    """
    fr = [tuple(p) for p in cam_data.view_frame(scene=scene)]
    xs = [p[0] for p in fr]
    ys = [p[1] for p in fr]
    left, right = min(xs), max(xs)
    bottom, top = min(ys), max(ys)
    frame_z = float(fr[0][2])
    out = {
        "frame_left": left, "frame_right": right, "frame_bottom": bottom, "frame_top": top,
        "frame_z": frame_z,
    }
    if cam_data.type == "PERSP":
        d = abs(frame_z) or 1.0
        out.update(
            tan_half_fov_x=(right - left) / 2.0 / d,
            tan_half_fov_y=(top - bottom) / 2.0 / d,
            shift_x=(right + left) / 2.0 / d,
            shift_y=(top + bottom) / 2.0 / d,
        )
    else:
        out.update(
            frame_width=right - left,
            frame_height=top - bottom,
            center_x=(right + left) / 2.0,
            center_y=(top + bottom) / 2.0,
            shift_x=float(getattr(cam_data, "shift_x", 0.0)),
            shift_y=float(getattr(cam_data, "shift_y", 0.0)),
        )
    return out


def is_temp_object(obj):
    return obj is not None and obj.name.startswith(TEMP_PREFIX)


def collect_scene_cameras(scene, collection=None):
    """Câmeras livres da cena (ou de uma coleção, incluindo subcoleções), sem as temporárias MV3D_*."""
    if collection is not None:
        pool = list(collection.all_objects)
    else:
        pool = list(scene.objects)
    cams, skipped = [], []
    seen = set()
    for o in pool:
        if o.type != "CAMERA" or o.as_pointer() in seen:
            continue
        seen.add(o.as_pointer())
        if is_temp_object(o) or (o.data is not None and o.data.name.startswith(TEMP_PREFIX)):
            continue
        if collection is None:
            # só câmeras que pertencem à cena
            pass
        if o.data is None or o.data.type not in {"ORTHO", "PERSP"}:
            skipped.append((o.name, getattr(o.data, "type", None)))
            continue
        cams.append(o)
    cams.sort(key=lambda o: o.name.lower())
    return cams, skipped


# ---------------------------------------------------------------- 3D -> 2D
class ExportJob:
    """Exportação 3D->2D em passos (0.4.0; vistas auxiliares na 0.5.0).

    Uso:
        job = ExportJob(context, objs, out_dir, ...)
        job.prepare()            # thread principal: backup da cena, mundo, compositor, lista de vistas
        while not job.done:      # thread principal: 1 vista por passo (a UI respira entre elas)
            job.step()
        files, meta = job.finish()   # grava multiview_cameras.json
        job.cleanup()            # SEMPRE (try/finally): restaura a cena e apaga câmeras/luzes temporárias

    Vistas auxiliares (0.5.0):
        aux_three_quarter: adiciona front_right, front_left, back_right, back_left (ortográficas,
            azimutes ±45°/±135°, elevação aux_elevation em graus).
        aux_scene_cameras: adiciona as câmeras da cena (ou só as de aux_cam_collection), ORTHO ou PERSP,
            com nome cam_<slug>. As câmeras do usuário são apenas LIDAS (renderizadas como câmera ativa
            da cena temporariamente); nunca são movidas, alteradas ou apagadas.
    Cada passo da lista é um dict: {"name", "kind": "standard"|"three_quarter"|"scene_camera", ...}.
    """

    def __init__(self, context, objs, out_dir, resolution=1024, margin=0.1,
                 include_top_bottom=False, save_depth=True,
                 aux_three_quarter=False, aux_elevation=0.0,
                 aux_scene_cameras=False, aux_cam_collection=None):
        self.context = context
        self.objs = list(objs)
        self.out_dir = bpy.path.abspath(out_dir)
        self.resolution = resolution
        self.margin = margin
        self.include_top_bottom = include_top_bottom
        self.save_depth = save_depth
        self.aux_three_quarter = bool(aux_three_quarter)
        self.aux_elevation = float(aux_elevation)
        self.aux_scene_cameras = bool(aux_scene_cameras)
        self.aux_cam_collection = aux_cam_collection
        self.views = [{"name": v, "kind": "standard"}
                      for v in list(SIDES) + (list(TOPBOTTOM) if include_top_bottom else [])]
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
        self.aux_exported = []
        self.aux_skipped = []
        self.view_times = {}

    @property
    def done(self):
        return self.index >= len(self.views)

    @property
    def total(self):
        return len(self.views)

    def next_view(self):
        return None if self.done else self.views[self.index]["name"]

    def view_kind(self, i=None):
        i = self.index if i is None else i
        return None if i >= len(self.views) else self.views[i]["kind"]

    # ------------------------------------------------------------- preparação
    def _plan_auxiliary(self):
        taken = {v["name"] for v in self.views}
        if self.aux_three_quarter:
            for name, az in THREE_QUARTER:
                nm = unique_view_name(name, taken)
                self.views.append({"name": nm, "kind": "three_quarter", "azimuth": az,
                                   "elevation": self.aux_elevation})
            _loginfo("Exportar vistas: vistas 3/4 ligadas. elevação=%.2f° azimutes=%s",
                     self.aux_elevation, [az for _, az in THREE_QUARTER])
        if self.aux_scene_cameras:
            coll = self.aux_cam_collection
            cams, skipped = collect_scene_cameras(self.scene, coll)
            for nm, tp in skipped:
                self.aux_skipped.append(nm)
                _logwarn("Exportar vistas: câmera '%s' ignorada (tipo %s não suportado; use ORTHO ou PERSP).", nm, tp)
            _loginfo("Exportar vistas: câmeras livres ligadas. coleção=%s câmeras=%s",
                     coll.name if coll is not None else "(todas da cena)",
                     [(c.name, c.data.type) for c in cams])
            if not cams:
                _logwarn("Exportar vistas: nenhuma câmera livre encontrada%s.",
                         (" na coleção '%s'" % coll.name) if coll is not None else " na cena")
            for c in cams:
                nm = unique_view_name("cam_" + slugify(c.name), taken)
                self.views.append({"name": nm, "kind": "scene_camera", "object": c, "camera_name": c.name})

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
        # 0.5.0: só remove temporários MV3D_*; qualquer objeto do usuário que esteja aqui fica intacto
        for o in list(coll.objects):
            if is_temp_object(o):
                bpy.data.objects.remove(o, do_unlink=True)
            else:
                _logwarn("Exportar vistas: objeto '%s' do usuário está na coleção %s; mantido.", o.name, COLLECTION)

        world = bpy.data.worlds.new("MV3D_World")
        self.world = world
        world.use_nodes = True
        bg = world.node_tree.nodes.get("Background")
        if bg:
            bg.inputs[0].default_value = (1.0, 1.0, 1.0, 1.0)
            bg.inputs[1].default_value = 1.0

        self.meta = {
            "format": "multiview_3d_studio.cameras", "version": 2,
            "addon_version": "0.5.0",
            "blender": bpy.app.version_string,
            "objects": [o.name for o in self.objs],
            "bbox_min": bmin.tolist(), "bbox_max": bmax.tolist(), "center": self.center.tolist(),
            "resolution": [self.resolution, self.resolution], "margin": self.margin,
            "convention": "Blender: frente do objeto = -Y; câmera olha pelo -Z local. front=-Y, back=+Y, left=-X, right=+X, top=+Z, bottom=-Z. "
                          "3/4: azimute 0 = frente, positivo para +X. type ausente = ORTHO; is_auxiliary ausente = False.",
            "auxiliary": {"three_quarter": self.aux_three_quarter, "elevation": self.aux_elevation,
                          "scene_cameras": self.aux_scene_cameras,
                          "camera_collection": self.aux_cam_collection.name if self.aux_cam_collection else None},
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
        self._plan_auxiliary()
        _loginfo("Exportar vistas: plano de vistas = %s", [(v["name"], v["kind"]) for v in self.views])
        return self

    # ------------------------------------------------------------- luzes
    def _add_lights(self, v, parent=None, matrix=None):
        """Sol principal + preenchimento, com a mesma orientação relativa da câmera."""
        ld = bpy.data.lights.new("MV3D_Sun_" + v, "SUN")
        ld.energy = 2.0
        ld.angle = math.radians(15)
        sun = bpy.data.objects.new("MV3D_Sun_" + v, ld)
        self.coll.objects.link(sun)
        fill = bpy.data.lights.new("MV3D_Fill_" + v, "SUN")
        fill.energy = 0.6
        fo2 = bpy.data.objects.new("MV3D_Fill_" + v, fill)
        self.coll.objects.link(fo2)
        if parent is not None:
            sun.parent = parent
            sun.rotation_euler = (math.radians(20), math.radians(15), 0)
            fo2.parent = parent
            fo2.rotation_euler = (math.radians(-25), math.radians(-30), 0)
        else:
            # câmera do usuário: NÃO usar parentesco (isso alteraria a lista de filhos dela);
            # copia a orientação e aplica a rotação relativa às luzes.
            from mathutils import Euler
            base = matrix.to_quaternion()
            sun.rotation_mode = "QUATERNION"
            fo2.rotation_mode = "QUATERNION"
            sun.rotation_quaternion = base @ Euler((math.radians(20), math.radians(15), 0), "XYZ").to_quaternion()
            fo2.rotation_quaternion = base @ Euler((math.radians(-25), math.radians(-30), 0), "XYZ").to_quaternion()
            loc = matrix.translation
            sun.location = loc
            fo2.location = loc

    def _render_to(self, v):
        scene = self.scene
        png = os.path.join(self.out_dir, v + ".png")
        scene.render.filepath = png
        if self.ng is not None:
            self.ng.nodes["MV3D_DepthOut"].file_name = v + "_"
        bpy.context.view_layer.update()
        bpy.ops.render.render(write_still=True)
        self.written.append(png)
        return os.path.join("depth", v + "_Depth.exr") if self.ng is not None else None

    def _ortho_frame_from_bbox(self, Rn):
        bmin, bmax, center = self.bmin, self.bmax, self.center
        corners = np.array([[x, y, z] for x in (bmin[0], bmax[0]) for y in (bmin[1], bmax[1]) for z in (bmin[2], bmax[2])])
        loc_c = (corners - center) @ Rn  # coordenadas no espaço da câmera (sem translação)
        ext = float(max(loc_c[:, 0].max() - loc_c[:, 0].min(), loc_c[:, 1].max() - loc_c[:, 1].min()))
        return ext * (1.0 + 2.0 * self.margin) if ext > 0 else self.diag

    # ------------------------------------------------------------- passos
    def step(self):
        """Renderiza a próxima vista. Devolve o nome da vista renderizada (ou None se acabou)."""
        if self.done:
            return None
        spec = self.views[self.index]
        v, kind = spec["name"], spec["kind"]
        t0 = time.time()
        if kind == "scene_camera":
            self._step_scene_camera(spec)
        else:
            self._step_generated(spec)
        self.view_times[v] = round(time.time() - t0, 3)
        if kind != "standard":
            vm = self.meta["views"].get(v, {})
            self.aux_exported.append(v)
            _loginfo("Exportar vistas: vista auxiliar '%s' (%s, câmera %s%s) renderizada em %.2f s",
                     v, kind, vm.get("type"),
                     (", origem '%s'" % vm.get("camera_name")) if kind == "scene_camera" else
                     (", azimute %.1f°, elevação %.1f°" % (spec["azimuth"], spec["elevation"])),
                     self.view_times[v])
        self.index += 1
        return v

    def _step_generated(self, spec):
        v = spec["name"]
        scene = self.scene
        center, diag = self.center, self.diag
        if spec["kind"] == "standard":
            R = _rot_matrix(v)
            direction = np.array(VIEW_DIR[v], dtype=np.float64)
            Rn = np.array(R, dtype=np.float64)
            rot_euler = VIEW_ROT[v]
        else:
            direction = three_quarter_direction(spec["azimuth"], spec["elevation"])
            Rn = look_rotation(direction)
        ortho = self._ortho_frame_from_bbox(Rn)
        dist = diag * 1.5 + 0.1
        pos = center + direction / (np.linalg.norm(direction) or 1.0) * dist
        cam_data = bpy.data.cameras.new("MV3D_Cam_" + v)
        cam_data.type = "ORTHO"
        cam_data.ortho_scale = ortho
        cam_data.clip_start = max(1e-4, dist - diag)
        cam_data.clip_end = dist + diag * 2.0
        cam = bpy.data.objects.new("MV3D_Cam_" + v, cam_data)
        self.coll.objects.link(cam)
        cam.location = pos.tolist()
        if spec["kind"] == "standard":
            cam.rotation_euler = rot_euler
        else:
            cam.rotation_mode = "QUATERNION"
            cam.rotation_quaternion = Matrix(Rn.tolist()).to_quaternion()
        self._add_lights(v, parent=cam)

        scene.camera = cam
        depth_rel = self._render_to(v)
        m = cam.matrix_world
        entry = {
            "image": v + ".png",
            "depth": depth_rel,
            "location": list(m.translation),
            "rotation_euler": list(cam.rotation_euler) if spec["kind"] == "standard"
            else list(m.to_euler("XYZ")),
            "matrix_world": [list(r) for r in m],
            "ortho_scale": ortho,
            "clip_start": cam_data.clip_start, "clip_end": cam_data.clip_end,
            "resolution": [self.resolution, self.resolution],
        }
        if spec["kind"] == "standard":
            entry.update(type="ORTHO", is_auxiliary=False, source="standard")
        else:
            fp = camera_frame_params(cam_data, scene)
            entry.update(
                type="ORTHO", is_auxiliary=True, source="three_quarter", camera_name=cam.name,
                azimuth=float(spec["azimuth"]), elevation=float(spec["elevation"]),
                cam_matrix=[list(r) for r in m], res=[self.resolution, self.resolution],
                center_x=fp["center_x"], center_y=fp["center_y"],
                frame_width=fp["frame_width"], frame_height=fp["frame_height"],
            )
        self.meta["views"][v] = entry

    def _step_scene_camera(self, spec):
        v = spec["name"]
        scene = self.scene
        cam = spec["object"]
        try:
            cam_name = cam.name
            ctype = cam.data.type
        except ReferenceError:
            self.aux_skipped.append(v)
            _logwarn("Exportar vistas: câmera da vista auxiliar '%s' não existe mais; pulada.", v)
            return
        if ctype not in {"ORTHO", "PERSP"}:
            self.aux_skipped.append(v)
            _logwarn("Exportar vistas: câmera '%s' mudou para tipo %s; vista '%s' pulada.", cam_name, ctype, v)
            return
        dg = bpy.context.evaluated_depsgraph_get()
        cam_eval = cam.evaluated_get(dg)
        m = cam_eval.matrix_world.copy()
        data_eval = cam_eval.data
        # luzes temporárias com a mesma orientação da câmera (sem parentesco com a câmera do usuário)
        self._add_lights(v, parent=None, matrix=m)
        scene.camera = cam  # só troca a câmera ativa da cena (restaurada no cleanup)
        depth_rel = self._render_to(v)
        fp = camera_frame_params(data_eval, scene)
        entry = {
            "image": v + ".png",
            "depth": depth_rel,
            "location": list(m.translation),
            "rotation_euler": list(m.to_euler("XYZ")),
            "matrix_world": [list(r) for r in m],
            "cam_matrix": [list(r) for r in m],
            "clip_start": float(data_eval.clip_start), "clip_end": float(data_eval.clip_end),
            "resolution": [self.resolution, self.resolution],
            "res": [self.resolution, self.resolution],
            "type": ctype,
            "is_auxiliary": True,
            "source": "scene_camera",
            "camera_name": cam_name,
            "shift_x": fp["shift_x"], "shift_y": fp["shift_y"],
        }
        if ctype == "ORTHO":
            entry.update(ortho_scale=float(data_eval.ortho_scale),
                         center_x=fp["center_x"], center_y=fp["center_y"],
                         frame_width=fp["frame_width"], frame_height=fp["frame_height"])
        else:
            entry.update(tan_half_fov_x=fp["tan_half_fov_x"], tan_half_fov_y=fp["tan_half_fov_y"],
                         lens=float(data_eval.lens), sensor_fit=data_eval.sensor_fit,
                         sensor_width=float(data_eval.sensor_width), sensor_height=float(data_eval.sensor_height),
                         camera_shift_x=float(data_eval.shift_x), camera_shift_y=float(data_eval.shift_y),
                         frame_z=fp["frame_z"])
        self.meta["views"][v] = entry

    def finish(self):
        meta_path = os.path.join(self.out_dir, META_NAME)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(self.meta, f, indent=2)
        if self.aux_three_quarter or self.aux_scene_cameras:
            summ = {k: (vm.get("type", "ORTHO"), vm.get("source", "standard"))
                    for k, vm in self.meta["views"].items() if vm.get("is_auxiliary")}
            _loginfo("Exportar vistas: vistas auxiliares gravadas=%s puladas=%s metadados=%s",
                     summ, self.aux_skipped, meta_path)
        return list(self.written), meta_path

    def cleanup(self):
        """Restaura a cena e remove câmeras/luzes/mundo/compositor temporários. Idempotente.
        Nunca remove nem altera câmeras do usuário."""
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
        # câmeras e luzes temporárias (inclusive dados órfãos); só nomes MV3D_*
        if self.coll is not None:
            for o in list(self.coll.objects):
                if is_temp_object(o):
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
                 include_top_bottom=False, save_depth=True,
                 aux_three_quarter=False, aux_elevation=0.0,
                 aux_scene_cameras=False, aux_cam_collection=None):
    """Versão síncrona (headless/scripts): prepara, renderiza todas as vistas e restaura a cena."""
    job = ExportJob(context, objs, out_dir, resolution, margin, include_top_bottom, save_depth,
                    aux_three_quarter=aux_three_quarter, aux_elevation=aux_elevation,
                    aux_scene_cameras=aux_scene_cameras, aux_cam_collection=aux_cam_collection)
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
                    image_overrides=None, use_auxiliary=True):
    """Etapa 1 (thread principal do Blender): lê metadados, cria UV se faltar, copia a malha e
    os pixels das imagens para arrays numpy. Devolve um dict 'job' sem referências bpy.

    0.5.0: percorre TODAS as vistas de multiview_cameras.json (inclusive auxiliares 3/4 e câmeras
    livres). Arquivos da 0.4.0 (sem 'type'/'is_auxiliary') continuam funcionando: type=ORTHO,
    is_auxiliary=False. use_auxiliary=False ignora as vistas auxiliares."""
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
    ignored_aux = []
    for v, vm in meta["views"].items():
        is_aux = bool(vm.get("is_auxiliary", False))
        ctype = str(vm.get("type", "ORTHO") or "ORTHO").upper()
        if is_aux and not use_auxiliary:
            ignored_aux.append(v)
            continue
        if ctype not in ("ORTHO", "PERSP"):
            skipped.append(v)
            _logwarn("Projetar vistas: vista '%s' tem tipo de câmera %s não suportado; pulada.", v, ctype)
            continue
        if "matrix_world" not in vm and "cam_matrix" not in vm:
            skipped.append(v)
            _logwarn("Projetar vistas: vista '%s' sem matriz de câmera; pulada.", v)
            continue
        base, ext = os.path.splitext(vm.get("image", v + ".png"))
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
        views.append(dict(name=v, meta=vm, path=cand, image=img, depth=depth, type=ctype, is_auxiliary=is_aux))
    if ignored_aux:
        _loginfo("Projetar vistas: vistas auxiliares ignoradas (pj_use_auxiliary desligado): %s", ignored_aux)
    _loginfo("Projetar vistas: vistas lidas de %s: %s", meta_path,
             [(d["name"], d["type"], "auxiliar" if d["is_auxiliary"] else "padrão") for d in views])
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
        ignored_auxiliary=ignored_aux, use_auxiliary=bool(use_auxiliary),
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
    view_stats = []
    P = pos.reshape(-1, 3).astype(np.float64)
    N = nrm.reshape(-1, 3).astype(np.float64)
    flat_mask = mask.reshape(-1)

    nviews = len(job["views"])
    for i, vd in enumerate(job["views"]):
        _check_cancel(cancel_event)
        v, vm = vd["name"], vd["meta"]
        _report(progress, "Projetando vista %d/%d (%s)..." % (i + 1, nviews, v), (i) / max(1, nviews))
        tv = _time.time()
        img = vd["image"]
        ih, iw = img.shape[:2]
        rgb = img[..., :3].astype(np.float64)
        alpha = img[..., 3].astype(np.float64) if img.shape[2] == 4 else np.ones((ih, iw))

        M = np.array(vm.get("matrix_world", vm.get("cam_matrix")), dtype=np.float64)
        R = M[:3, :3]
        cam_pos = M[:3, 3]
        to_cam = R[:, 2]  # +Z local da câmera aponta para ela
        pc = (P - cam_pos) @ R  # mundo -> espaço da câmera
        depth = -pc[:, 2]
        ctype = vd.get("type", "ORTHO")
        if ctype == "PERSP":
            # Projeção em perspectiva (0.5.0). shift_x/shift_y = deslocamento do centro do quadro
            # em unidades de tangente (calculado de view_frame na exportação).
            thx = float(vm["tan_half_fov_x"])
            thy = float(vm["tan_half_fov_y"])
            shx = float(vm.get("shift_x", 0.0))
            shy = float(vm.get("shift_y", 0.0))
            in_front = depth > 1e-9
            dz = np.where(in_front, depth, 1.0)
            u = ((((pc[:, 0] / dz) - shx) / thx) * 0.5 + 0.5) * iw
            vv = ((((pc[:, 1] / dz) - shy) / thy) * 0.5 + 0.5) * ih
            # direção da vista por texel: do ponto até a câmera
            to_pt = cam_pos - P
            dl = np.linalg.norm(to_pt, axis=1, keepdims=True)
            vdir = to_pt / np.where(dl == 0, 1.0, dl)
            facing = np.einsum("ij,ij->i", N, vdir)
            inside_extra = in_front
        else:
            s_ortho = float(vm["ortho_scale"])
            # centro do quadro (0 para câmeras sem deslocamento; câmeras ORTHO com shift têm centro != 0)
            cx = float(vm.get("center_x", 0.0))
            cy = float(vm.get("center_y", 0.0))
            fw = float(vm.get("frame_width", s_ortho)) or s_ortho
            fh = float(vm.get("frame_height", s_ortho)) or s_ortho
            if "frame_width" in vm:
                u = ((pc[:, 0] - cx) / fw + 0.5) * iw
                vv = ((pc[:, 1] - cy) / fh + 0.5) * ih
            else:
                u = ((pc[:, 0] - cx) / s_ortho + 0.5) * iw
                vv = ((pc[:, 1] - cy) / s_ortho + 0.5) * ih
            facing = N @ to_cam
            inside_extra = True
        inside = (u >= 0) & (u < iw) & (vv >= 0) & (vv < ih) & flat_mask & inside_extra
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
        view_stats.append(dict(name=v, type=ctype, is_auxiliary=bool(vd.get("is_auxiliary", False)),
                               texels=int((w > 1e-6).sum()), depth=dimg is not None,
                               seconds=round(_time.time() - tv, 3)))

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
                times=times, triangles=job["triangles"], view_stats=view_stats,
                ignored_auxiliary=list(job.get("ignored_auxiliary", [])))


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
                  image_overrides=None, progress=None, cancel_event=None, use_auxiliary=True):
    """Versão síncrona (headless/scripts): preparar -> calcular -> aplicar."""
    job = project_prepare(context, obj, views_dir, texture_size=texture_size, power=power,
                          use_depth=use_depth, depth_tolerance=depth_tolerance,
                          edited_suffix=edited_suffix, base_color=base_color, out_name=out_name,
                          margin_px=margin_px, image_overrides=image_overrides, use_auxiliary=use_auxiliary)
    result = project_compute(job, progress=progress, cancel_event=cancel_event)
    return project_apply(context, obj, job, result)
