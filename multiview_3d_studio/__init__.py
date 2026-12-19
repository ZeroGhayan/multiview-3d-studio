# SPDX-License-Identifier: GPL-3.0-or-later
bl_info = {
    "name": "Multiview 3D Studio",
    "author": "ZeroGhayan / Grok Bot",
    "version": (0, 5, 0),
    "blender": (4, 2, 0),
    "location": "3D Viewport > barra lateral (N) > Multiview 3D",
    "description": "Reconstrução 3D multi-vista via Hugging Face e núcleo local de vistas (ortográficas, 3/4 e câmeras livres) para exportar / projetar de volta",
    "category": "3D View",
}

import os
import platform
import sys
import threading
import time
import traceback

import bpy
from bpy.props import (BoolProperty, EnumProperty, FloatProperty, IntProperty,
                       PointerProperty, StringProperty)
from bpy.types import AddonPreferences, Operator, Panel, PropertyGroup

from . import auto_align, hf_backend, local_views, logger

# ------------------------------------------------------------------ estado HF
_hf = {"thread": None, "status": "", "result": None, "error": None, "cancel": False}


def _prefs(context):
    return context.preferences.addons[__package__].preferences


def _redraw():
    for wm in bpy.data.window_managers:
        for win in wm.windows:
            for area in win.screen.areas:
                if area.type == "VIEW_3D":
                    area.tag_redraw()


class MV3D_Preferences(AddonPreferences):
    bl_idname = __package__

    hf_token: StringProperty(
        name="Token Hugging Face",
        description="Token de leitura hf_... (fica salvo nas preferências do Blender). Se vazio, usa HF_TOKEN ou ~/.config/blender-multiview/hf_token",
        default="", subtype="PASSWORD",
    )
    hf_space: StringProperty(
        name="Space",
        description="Space do Hugging Face. Padrão tencent/Hunyuan3D-2mv; alternativas: tencent/Hunyuan3D-2, tencent/Hunyuan3D-2.1",
        default=hf_backend.DEFAULT_SPACE,
    )
    hf_timeout: IntProperty(name="Tempo máximo (s)", default=900, min=60, max=3600)

    def draw(self, context):
        col = self.layout.column()
        col.prop(self, "hf_token")
        col.prop(self, "hf_space")
        col.prop(self, "hf_timeout")
        tok, src = hf_backend.resolve_token(self.hf_token)
        col.label(text="Token em uso: " + (("configurado (%s)" % src) if tok else "nenhum (cota anônima, 2 min/dia)"),
                  icon="CHECKMARK" if tok else "ERROR")
        col.operator("mv3d.hf_check", icon="URL")


class MV3D_Props(PropertyGroup):
    # HF
    hf_front: StringProperty(name="Frente", subtype="FILE_PATH")
    hf_back: StringProperty(name="Costas", subtype="FILE_PATH")
    hf_left: StringProperty(name="Esquerda", subtype="FILE_PATH")
    hf_right: StringProperty(name="Direita", subtype="FILE_PATH")
    hf_out: StringProperty(name="Pasta de saída", subtype="DIR_PATH", default="//multiview_3d/hf/")
    hf_remove_bg: BoolProperty(name="Remover fundo", default=True)
    hf_steps: IntProperty(name="Passos", default=5, min=1, max=100)
    hf_octree: IntProperty(name="Resolução octree", default=256, min=16, max=512)
    hf_status: StringProperty(default="")
    # local
    lv_out: StringProperty(name="Pasta das vistas", subtype="DIR_PATH", default="//multiview_3d/views/")
    lv_res: IntProperty(name="Resolução (px)", default=1024, min=64, max=8192)
    lv_margin: FloatProperty(name="Margem", default=0.10, min=0.0, max=1.0, subtype="FACTOR")
    lv_top_bottom: BoolProperty(name="Incluir Topo e Base", default=False)
    lv_depth: BoolProperty(name="Salvar profundidade (oclusão)", default=True,
                           description="Salva mapas de profundidade para evitar projetar vistas em partes escondidas")
    # vistas auxiliares (0.5.0)
    lv_aux_three_quarter: BoolProperty(
        name="Vistas 3/4", default=False,
        description="Também exporta 4 vistas ortográficas diagonais: frente-esquerda, frente-direita, costas-esquerda e costas-direita (±45° e ±135°)")
    lv_aux_elevation: FloatProperty(
        name="Elevação 3/4 (°)", default=0.0, min=-45.0, max=60.0,
        description="Inclinação vertical das vistas 3/4 em graus: positivo = câmera acima olhando para baixo")
    lv_aux_scene_cameras: BoolProperty(
        name="Câmeras livres da cena", default=False,
        description="Também exporta a partir das câmeras da cena (ortográficas ou perspectiva). As câmeras nunca são alteradas nem apagadas")
    lv_aux_cam_collection: PointerProperty(
        name="Coleção das câmeras", type=bpy.types.Collection,
        description="Opcional: usa só as câmeras desta coleção (e subcoleções). Vazio = todas as câmeras da cena, exceto as temporárias MV3D_*")
    pj_dir: StringProperty(name="Pasta das vistas editadas", subtype="DIR_PATH", default="//multiview_3d/views/")
    pj_suffix: StringProperty(name="Sufixo das editadas", default="",
                              description="Ex.: _edit usa front_edit.png se existir; senão usa front.png")
    pj_size: IntProperty(name="Tamanho da textura", default=1024, min=64, max=8192)
    pj_power: FloatProperty(name="Nitidez da mistura", default=4.0, min=0.5, max=16.0,
                            description="Maior = cada vista domina mais a face que está de frente para ela")
    pj_depth: BoolProperty(name="Usar profundidade (oclusão)", default=True)
    pj_use_auxiliary: BoolProperty(
        name="Usar vistas auxiliares", default=True,
        description="Inclui na projeção as vistas auxiliares (3/4 e câmeras livres) presentes em multiview_cameras.json")
    # alinhamento automático
    al_enable: BoolProperty(
        name="Alinhar imagens originais automaticamente",
        description="Antes de projetar, encaixa as imagens originais sobre as vistas exportadas pela silhueta e salva prévias em aligned/",
        default=False)
    al_source: EnumProperty(
        name="Origem das imagens",
        items=[("FILES", "Escolher arquivos/pasta próprios", "Usa os arquivos abaixo; se um ficar vazio, procura <vista>.png/.jpg na pasta"),
               ("HF", "Reaproveitar as 4 imagens da seção Hugging Face", "Opcional: usa Frente/Costas/Esquerda/Direita escolhidas na seção de reconstrução")],
        default="FILES")
    al_folder: StringProperty(name="Pasta das imagens originais", subtype="DIR_PATH",
                              description="Opcional: pasta com front/back/left/right (.png, .jpg...)")
    al_front: StringProperty(name="Frente original", subtype="FILE_PATH")
    al_back: StringProperty(name="Costas original", subtype="FILE_PATH")
    al_left: StringProperty(name="Esquerda original", subtype="FILE_PATH")
    al_right: StringProperty(name="Direita original", subtype="FILE_PATH")
    al_top: StringProperty(name="Topo original", subtype="FILE_PATH")
    al_bottom: StringProperty(name="Base original", subtype="FILE_PATH")
    al_tol: FloatProperty(name="Tolerância de fundo", default=0.10, min=0.01, max=0.40,
                          description="Quão diferente do fundo um pixel pode ser e ainda ser considerado fundo (imagens sem alpha)")
    al_flip: BoolProperty(name="Permitir espelhamento automático", default=False,
                          description="Espelha a imagem horizontalmente se isso melhorar muito o encaixe. Desligado, apenas avisa no log")
    al_status: StringProperty(default="")
    # progresso das operações locais (0.4.0)
    lv_status: StringProperty(default="")
    pj_status: StringProperty(default="")


# ------------------------------------------------------------------ operadores HF
class MV3D_OT_hf_check(Operator):
    bl_idname = "mv3d.hf_check"
    bl_label = "Verificar conexão com o Space"
    bl_description = "Conecta ao Space e confere a API, sem gerar nada (não gasta cota ZeroGPU)"

    def execute(self, context):
        p = _prefs(context)
        tok, src = hf_backend.resolve_token(p.hf_token)
        space = p.hf_space.strip() or hf_backend.DEFAULT_SPACE
        logger.info("Operador mv3d.hf_check chamado. Space=%s token_encontrado=%s origem_token=%s",
                    space, "sim" if tok else "não", src)
        try:
            info = hf_backend.inspect_space(space, tok, token_source=src)
        except Exception as e:
            logger.exception("Operador mv3d.hf_check: falha")
            self.report({"ERROR"}, "Falha: " + hf_backend.friendly_error(e))
            return {"CANCELLED"}
        if info["missing_mv"]:
            self.report({"WARNING"}, "Conectado, mas faltam entradas multi-vista: %s" % info["missing_mv"])
        else:
            self.report({"INFO"}, "OK: %s expõe /shape_generation com 4 vistas. Token: %s" % (info["space"], src))
        return {"FINISHED"}


class MV3D_OT_hf_reconstruct(Operator):
    bl_idname = "mv3d.hf_reconstruct"
    bl_label = "Gerar 3D a partir das imagens"
    bl_description = "Envia as vistas ao Hugging Face em segundo plano e importa o .glb gerado"

    _timer = None

    def _finish(self, context):
        if self._timer is not None:
            context.window_manager.event_timer_remove(self._timer)
            self._timer = None

    def execute(self, context):
        pr = context.scene.mv3d
        if _hf["thread"] is not None and _hf["thread"].is_alive():
            self.report({"WARNING"}, "Já existe uma geração em andamento.")
            return {"CANCELLED"}
        views = {}
        for v in hf_backend.VIEWS:
            path = getattr(pr, "hf_" + v)
            if path:
                ap = bpy.path.abspath(path)
                if not os.path.isfile(ap):
                    logger.error("HF geração: arquivo não encontrado (%s): %s", v, ap)
                    self.report({"ERROR"}, "Arquivo não encontrado (%s): %s" % (v, ap))
                    return {"CANCELLED"}
                views[v] = ap
        if not views:
            logger.error("HF geração: nenhuma imagem escolhida.")
            self.report({"ERROR"}, "Escolha pelo menos uma imagem.")
            return {"CANCELLED"}
        p = _prefs(context)
        tok, src = hf_backend.resolve_token(p.hf_token)
        out_dir = bpy.path.abspath(pr.hf_out or "//multiview_3d/hf/")
        if out_dir.startswith("//") or not os.path.isabs(out_dir):
            out_dir = os.path.join(os.path.expanduser("~"), "multiview_3d", "hf")
        space = p.hf_space.strip() or hf_backend.DEFAULT_SPACE
        _hf.update(status="Iniciando...", result=None, error=None, cancel=False, tb=None)
        logger.info("Operador mv3d.hf_reconstruct: Space=%s vistas=%s token_encontrado=%s origem_token=%s saída=%s",
                    space, sorted(views), "sim" if tok else "não", src, out_dir)

        def run():
            try:
                _hf["result"] = hf_backend.reconstruct(
                    views, out_dir, space=space, token=tok, steps=pr.hf_steps,
                    octree=pr.hf_octree, remove_bg=pr.hf_remove_bg, timeout=p.hf_timeout,
                    status_cb=lambda s: _hf.__setitem__("status", s),
                    cancel_cb=lambda: _hf["cancel"])
            except Exception as e:
                _hf["error"] = str(e) if isinstance(e, hf_backend.HFError) else (hf_backend.friendly_error(e))
                _hf["tb"] = traceback.format_exc()
                logger.error("HF geração: terminou com erro: %s\n%s", _hf["error"], _hf["tb"])
                traceback.print_exc()

        t = threading.Thread(target=run, daemon=True)
        _hf["thread"] = t
        t.start()
        pr.hf_status = "Iniciando... (token: %s)" % src
        if context.window is None or bpy.app.background:
            t.join()
            return self._collect(context)
        self._timer = context.window_manager.event_timer_add(0.5, window=context.window)
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def _collect(self, context):
        pr = context.scene.mv3d
        if _hf["error"]:
            pr.hf_status = "Erro: " + logger.sanitize(_hf["error"])
            logger.error("HF geração: erro mostrado ao usuário: %s", _hf["error"])
            self.report({"ERROR"}, pr.hf_status[6:][:250])
            return {"CANCELLED"}
        path = _hf["result"]
        if not path:
            pr.hf_status = "Erro: nenhum resultado."
            logger.error("HF geração: terminou sem resultado e sem erro registrado.")
            return {"CANCELLED"}
        try:
            before = set(bpy.data.objects)
            bpy.ops.import_scene.gltf(filepath=path)
            new = [o for o in bpy.data.objects if o not in before]
            for o in bpy.context.view_layer.objects:
                o.select_set(o in new)
            meshes = [o for o in new if o.type == "MESH"]
            if meshes:
                bpy.context.view_layer.objects.active = meshes[0]
        except Exception as e:
            pr.hf_status = "GLB salvo em %s, mas a importação falhou: %s" % (path, e)
            logger.exception("HF geração: GLB salvo em %s, mas a importação falhou", path)
            self.report({"WARNING"}, pr.hf_status)
            return {"FINISHED"}
        logger.info("HF geração: importado na cena. objetos=%s", [(o.name, o.type) for o in new])
        pr.hf_status = "Pronto: " + path
        self.report({"INFO"}, "Modelo importado: " + path)
        return {"FINISHED"}

    def modal(self, context, event):
        if event.type == "ESC" and event.value == "PRESS":
            _hf["cancel"] = True
        if event.type != "TIMER":
            return {"PASS_THROUGH"}
        t = _hf["thread"]
        if t is not None and t.is_alive():
            context.scene.mv3d.hf_status = _hf["status"]
            _redraw()
            return {"PASS_THROUGH"}
        self._finish(context)
        res = self._collect(context)
        _redraw()
        return res

    def cancel(self, context):
        self._finish(context)


class MV3D_OT_hf_cancel(Operator):
    bl_idname = "mv3d.hf_cancel"
    bl_label = "Cancelar geração"

    def execute(self, context):
        _hf["cancel"] = True
        return {"FINISHED"}


# ------------------------------------------------------------------ operadores locais (0.4.0: responsivos)
#
# Exportação 3D->2D: operador modal que renderiza UMA vista por tick do timer, devolvendo o
# controle à interface entre as vistas.
# Alinhamento e projeção 2D->3D: a thread principal faz só o que precisa de bpy (ler malha/UV,
# carregar pixels, criar UV, gravar resultado); o cálculo pesado em numpy roda numa
# threading.Thread, acompanhada por um operador modal com timer (progresso no painel, Cancelar).
# Em modo headless (bpy.app.background) ou sem janela, tudo roda de forma síncrona.

_job = {"active": False, "cancel": None, "status": "", "kind": "", "started": 0.0}
_pending_override = {}   # id(cena) -> imagens alinhadas a usar na projeção seguinte (uso interno/testes)


def _interactive(context):
    return (not bpy.app.background) and getattr(context, "window", None) is not None


def _job_begin(kind):
    _job.update(active=True, cancel=threading.Event(), status="", kind=kind, started=time.time())
    logger.info("Trabalho local #%s iniciado.", kind)


def _job_end():
    _job.update(active=False, cancel=None, kind="")


def _progress_cb(text, frac=None):
    _job["status"] = text


def _set_status(context, scene_name, text):
    try:
        setattr(getattr(context.scene, "mv3d"), scene_name, text)
    except Exception:
        pass


class MV3D_OT_local_cancel(Operator):
    bl_idname = "mv3d.local_cancel"
    bl_label = "Cancelar"
    bl_description = "Cancela a operação local em andamento (exportar, alinhar ou projetar)"

    def execute(self, context):
        ev = _job.get("cancel")
        if ev is not None:
            ev.set()
            logger.info("Cancelamento pedido pelo usuário para o trabalho local '%s'.", _job.get("kind"))
        return {"FINISHED"}


def _mesh_selection(context):
    objs = [o for o in context.selected_objects if o.type == "MESH"]
    if not objs and context.active_object and context.active_object.type == "MESH":
        objs = [context.active_object]
    return objs


def _export_out_dir(pr):
    out = bpy.path.abspath(pr.lv_out)
    if not os.path.isabs(out):
        out = os.path.join(os.path.expanduser("~"), "multiview_3d", "views")
    return out


class MV3D_OT_export_views(Operator):
    bl_idname = "mv3d.export_views"
    bl_label = "Exportar vistas ortográficas"
    bl_description = "Renderiza vistas ortográficas (Frente, Costas, Esquerda, Direita, opcional Topo/Base) da malha selecionada"
    bl_options = {"REGISTER", "UNDO"}

    _timer = None
    _ejob = None

    @classmethod
    def poll(cls, context):
        return not _job["active"]

    def _setup(self, context):
        pr = context.scene.mv3d
        objs = _mesh_selection(context)
        if not objs:
            logger.error("Exportar vistas: nenhuma malha selecionada.")
            self.report({"ERROR"}, "Selecione uma malha.")
            return None
        out = _export_out_dir(pr)
        coll = pr.lv_aux_cam_collection if pr.lv_aux_scene_cameras else None
        logger.info("Exportar vistas (3D->2D): início. objetos=%s resolução=%s margem=%s topo/base=%s profundidade=%s pasta=%s modo=%s",
                    [o.name for o in objs], pr.lv_res, round(pr.lv_margin, 3), pr.lv_top_bottom, pr.lv_depth, out,
                    "interativo (1 vista por passo)" if _interactive(context) else "headless/síncrono")
        logger.info("Exportar vistas: auxiliares: 3/4=%s elevação=%.1f° câmeras_livres=%s coleção=%s",
                    pr.lv_aux_three_quarter, pr.lv_aux_elevation, pr.lv_aux_scene_cameras,
                    coll.name if coll is not None else "(todas da cena)")
        return local_views.ExportJob(context, objs, out, pr.lv_res, pr.lv_margin, pr.lv_top_bottom, pr.lv_depth,
                                     aux_three_quarter=pr.lv_aux_three_quarter, aux_elevation=pr.lv_aux_elevation,
                                     aux_scene_cameras=pr.lv_aux_scene_cameras, aux_cam_collection=coll), out

    def _done_report(self, context, files, meta_path, out, t0):
        pr = context.scene.mv3d
        if not pr.pj_dir:
            pr.pj_dir = pr.lv_out
        logger.info("Exportar vistas: concluído em %.1f s. arquivos=%s metadados=%s pasta=%s",
                    time.time() - t0, [os.path.basename(f) for f in files], meta_path, os.path.dirname(meta_path))
        pr.lv_status = "%d vistas salvas em %s (%.1f s)" % (len(files), out, time.time() - t0)
        self.report({"INFO"}, "%d vistas salvas em %s" % (len(files), out))

    def execute(self, context):
        if _job["active"]:
            self.report({"WARNING"}, "Já existe uma operação local em andamento.")
            return {"CANCELLED"}
        st = self._setup(context)
        if st is None:
            return {"CANCELLED"}
        job, out = st
        t0 = time.time()
        try:
            # usa o próprio job (inclui as opções de vistas auxiliares da 0.5.0)
            job.prepare()
            while not job.done:
                tv = time.time()
                v = job.step()
                logger.info("Exportar vistas: vista %d/%d (%s) renderizada em %.1f s", job.index, job.total, v,
                            time.time() - tv)
            files, meta = job.finish()
        except Exception as e:
            logger.exception("Exportar vistas: FALHA após %.1f s", time.time() - t0)
            traceback.print_exc()
            self.report({"ERROR"}, "Falha ao exportar: %s" % e)
            return {"CANCELLED"}
        finally:
            job.cleanup()
        self._done_report(context, files, meta, out, t0)
        return {"FINISHED"}

    def invoke(self, context, event):
        if not _interactive(context):
            return self.execute(context)
        if _job["active"]:
            self.report({"WARNING"}, "Já existe uma operação local em andamento.")
            return {"CANCELLED"}
        st = self._setup(context)
        if st is None:
            return {"CANCELLED"}
        self._ejob, self._out = st
        self._t0 = time.time()
        try:
            self._ejob.prepare()
        except Exception as e:
            self._ejob.cleanup()
            logger.exception("Exportar vistas: FALHA ao preparar a cena")
            self.report({"ERROR"}, "Falha ao exportar: %s" % e)
            return {"CANCELLED"}
        _job_begin("exportar")
        context.scene.mv3d.lv_status = "Preparando exportação..."
        self._timer = context.window_manager.event_timer_add(0.05, window=context.window)
        context.window_manager.modal_handler_add(self)
        wm = context.window_manager
        try:
            wm.progress_begin(0, self._ejob.total)
        except Exception:
            pass
        return {"RUNNING_MODAL"}

    def _cleanup_modal(self, context):
        if self._timer is not None:
            try:
                context.window_manager.event_timer_remove(self._timer)
            except Exception:
                pass
            self._timer = None
        try:
            context.window_manager.progress_end()
        except Exception:
            pass
        if self._ejob is not None:
            self._ejob.cleanup()
        _job_end()
        _redraw()

    def modal(self, context, event):
        pr = context.scene.mv3d
        if event.type == "ESC" and event.value == "PRESS":
            _job["cancel"].set()
        if _job["cancel"] is not None and _job["cancel"].is_set():
            n = self._ejob.index
            self._cleanup_modal(context)
            logger.warning("Exportar vistas: CANCELADO pelo usuário após %d vista(s) em %.1f s. Cena restaurada.",
                           n, time.time() - self._t0)
            pr.lv_status = "Exportação cancelada."
            self.report({"WARNING"}, "Exportação cancelada.")
            return {"CANCELLED"}
        if event.type != "TIMER":
            return {"PASS_THROUGH"}
        job = self._ejob
        if not job.done:
            v = job.next_view()
            pr.lv_status = "Renderizando vista %d/%d (%s)..." % (job.index + 1, job.total, v)
            _redraw()
            t1 = time.time()
            try:
                job.step()
            except Exception as e:
                self._cleanup_modal(context)
                logger.exception("Exportar vistas: FALHA na vista %s após %.1f s", v, time.time() - self._t0)
                traceback.print_exc()
                pr.lv_status = "Erro: %s" % e
                self.report({"ERROR"}, "Falha ao exportar: %s" % e)
                return {"CANCELLED"}
            logger.info("Exportar vistas: vista %d/%d (%s) renderizada em %.1f s", job.index, job.total, v,
                        time.time() - t1)
            try:
                context.window_manager.progress_update(job.index)
            except Exception:
                pass
            pr.lv_status = "Vista %d/%d (%s) pronta." % (job.index, job.total, v)
            _redraw()
            return {"RUNNING_MODAL"}
        try:
            files, meta = job.finish()
        except Exception as e:
            self._cleanup_modal(context)
            logger.exception("Exportar vistas: FALHA ao gravar metadados")
            pr.lv_status = "Erro: %s" % e
            self.report({"ERROR"}, "Falha ao exportar: %s" % e)
            return {"CANCELLED"}
        self._cleanup_modal(context)
        self._done_report(context, files, meta, self._out, self._t0)
        return {"FINISHED"}

    def cancel(self, context):
        # janela fechada / arquivo recarregado durante a exportação
        logger.warning("Exportar vistas: operador modal encerrado pelo Blender; restaurando a cena.")
        self._cleanup_modal(context)


def _find_view3d(context):
    """Devolve (area, region, space, region_3d) da viewport 3D do contexto, ou None."""
    area = getattr(context, "area", None)
    if area is not None and area.type == "VIEW_3D":
        region = context.region if context.region is not None and context.region.type == "WINDOW" else None
        if region is None:
            region = next((r for r in area.regions if r.type == "WINDOW"), None)
        sp = area.spaces.active
        if region is not None and sp is not None and sp.region_3d is not None:
            return area, region, sp, sp.region_3d
    scr = getattr(context, "screen", None)
    if scr is not None:
        for a in scr.areas:
            if a.type == "VIEW_3D":
                region = next((r for r in a.regions if r.type == "WINDOW"), None)
                sp = a.spaces.active
                if region is not None and sp.region_3d is not None:
                    return a, region, sp, sp.region_3d
    return None


def viewport_camera_params(region, space, rv3d, scene):
    """Converte a vista atual da viewport em parâmetros de câmera (0.5.0).

    Usa rv3d.window_matrix, que leva o espaço da vista (câmera) para o espaço de recorte:
      perspectiva: ndc_x = a * (x / -z) + b      ortográfica: ndc_x = a * x + b
    As bordas da viewport (ndc = ±1) dão o retângulo visível. Como a exportação é quadrada,
    o quadro da câmera é o QUADRADO centrado nesse retângulo que o contém inteiro
    (lado = maior lado do retângulo), preservando deslocamentos (pan/shift).
    Devolve dict: type, matrix_world (4x4), lens/shift (PERSP) ou ortho_scale/shift (ORTHO)."""
    from mathutils import Matrix, Vector
    W = rv3d.window_matrix
    a, b = float(W[0][0]), float(W[0][2])
    c, d = float(W[1][1]), float(W[1][2])
    if abs(a) < 1e-12 or abs(c) < 1e-12:
        raise RuntimeError("Matriz de projeção da viewport inválida.")
    x0, x1 = sorted(((-1.0 - b) / a, (1.0 - b) / a))
    y0, y1 = sorted(((-1.0 - d) / c, (1.0 - d) / c))
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    side = max(x1 - x0, y1 - y0)
    rot = rv3d.view_matrix.inverted().to_3x3().normalized()
    persp = rv3d.view_perspective
    if persp == "CAMERA" and scene.camera is not None and scene.camera.data.type in {"ORTHO", "PERSP"}:
        ctype = scene.camera.data.type
    elif persp == "ORTHO" or (persp == "CAMERA" and not rv3d.is_perspective):
        ctype = "ORTHO"
    else:
        ctype = "PERSP"
    if ctype == "ORTHO":
        loc = Vector(rv3d.view_location) + rot @ Vector((0.0, 0.0, float(rv3d.view_distance)))
        if persp == "CAMERA" and scene.camera is not None:
            loc = rv3d.view_matrix.inverted().translation
    else:
        loc = rv3d.view_matrix.inverted().translation
    mw = rot.to_4x4()
    mw.translation = loc
    out = {"type": ctype, "matrix_world": mw, "side": side, "center": (cx, cy),
           "view_perspective": persp, "region": (region.width, region.height)}
    if ctype == "PERSP":
        sensor = 36.0
        out["lens"] = sensor / side            # quadro quadrado: lado em tangente = sensor / lente
        out["shift_x"] = cx / side             # deslocamento do Blender = fração do lado do quadro
        out["shift_y"] = cy / side
        out["sensor_width"] = sensor
    else:
        out["ortho_scale"] = side              # quadro quadrado: lado em unidades do mundo
        out["shift_x"] = cx / side
        out["shift_y"] = cy / side
    return out


class MV3D_OT_add_aux_camera(Operator):
    bl_idname = "mv3d.add_aux_camera"
    bl_label = "Criar câmera da vista atual"
    bl_description = ("Cria uma câmera alinhada à vista atual da viewport 3D (perspectiva ou ortográfica), "
                      "na coleção escolhida em 'Coleção das câmeras' ou na coleção da cena. "
                      "Ative 'Câmeras livres da cena' para exportá-la como vista auxiliar")
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        return not _job["active"]

    def execute(self, context):
        pr = context.scene.mv3d
        found = _find_view3d(context)
        if found is None:
            logger.error("Criar câmera da vista atual: nenhuma viewport 3D disponível.")
            self.report({"ERROR"}, "Nenhuma viewport 3D disponível.")
            return {"CANCELLED"}
        area, region, space, rv3d = found
        try:
            p = viewport_camera_params(region, space, rv3d, context.scene)
            existing = {o.name for o in bpy.data.objects}
            base = "AuxCam"
            name, k = base, 1
            while name in existing or ("cam_" + local_views.slugify(name)) in set():
                k += 1
                name = "%s.%03d" % (base, k)
            cd = bpy.data.cameras.new(name)
            cd.type = p["type"]
            if p["type"] == "PERSP":
                cd.sensor_fit = "AUTO"
                cd.sensor_width = p["sensor_width"]
                cd.lens = p["lens"]
            else:
                cd.ortho_scale = p["ortho_scale"]
            cd.shift_x = p["shift_x"]
            cd.shift_y = p["shift_y"]
            cd.clip_start = space.clip_start
            cd.clip_end = space.clip_end
            cam = bpy.data.objects.new(name, cd)
            target = pr.lv_aux_cam_collection or context.scene.collection
            target.objects.link(cam)
            cam.matrix_world = p["matrix_world"]
        except Exception as e:
            logger.exception("Criar câmera da vista atual: FALHA")
            self.report({"ERROR"}, "Falha ao criar câmera: %s" % e)
            return {"CANCELLED"}
        logger.info("Criar câmera da vista atual: '%s' tipo=%s viewport=%s região=%s lente=%s ortho_scale=%s "
                    "shift=(%.4f, %.4f) posição=%s coleção=%s",
                    cam.name, p["type"], p["view_perspective"], p["region"],
                    round(p.get("lens", 0.0), 3) if p["type"] == "PERSP" else "-",
                    round(p.get("ortho_scale", 0.0), 4) if p["type"] == "ORTHO" else "-",
                    p["shift_x"], p["shift_y"], [round(x, 4) for x in cam.location], target.name)
        for o in context.view_layer.objects:
            o.select_set(False)
        cam.select_set(True)
        context.view_layer.objects.active = cam
        self.report({"INFO"}, "Câmera '%s' (%s) criada em '%s'." % (cam.name, p["type"], target.name))
        return {"FINISHED"}


class MV3D_OT_open_views_folder(Operator):
    bl_idname = "mv3d.open_views_folder"
    bl_label = "Abrir pasta das vistas"

    folder: EnumProperty(items=[("lv_out", "export", ""), ("pj_dir", "edited", ""), ("hf_out", "hf", "")], default="lv_out")

    def execute(self, context):
        path = bpy.path.abspath(getattr(context.scene.mv3d, self.folder))
        if not os.path.isdir(path):
            self.report({"WARNING"}, "Pasta ainda não existe: " + path)
            return {"CANCELLED"}
        bpy.ops.wm.path_open(filepath=path)
        return {"FINISHED"}


# ------------------------------------------------ pipeline alinhar (+ projetar) em segundo plano
class _Pipeline:
    """Encadeia alinhamento (opcional) e projeção. Fases: align -> project -> done."""

    def __init__(self, kind):
        self.kind = kind            # "align" (só prévia) ou "project"
        self.phase = None
        self.thread = None
        self.result = None
        self.error = None
        self.tb = None
        self.cancelled = False
        self.align_prep = None
        self.align_res = None
        self.overrides = None
        self.align_txt = ""
        self.pjob = None
        self.obj_name = None
        self.t0 = time.time()
        self.t_phase = time.time()


def _start_thread(pipe, target):
    pipe.result = None
    pipe.error = None
    pipe.tb = None
    pipe.cancelled = False
    ev = _job["cancel"]

    def run():
        try:
            pipe.result = target(ev)
        except (local_views.Cancelled, auto_align.AlignCancelled):
            pipe.cancelled = True
            logger.warning("Trabalho local '%s': cálculo interrompido por cancelamento (fase %s).", pipe.kind, pipe.phase)
        except Exception as e:
            pipe.error = e
            pipe.tb = traceback.format_exc()

    t = threading.Thread(target=run, name="MV3D-" + pipe.kind, daemon=True)
    pipe.thread = t
    t.start()


def _align_begin(pipe, context):
    """Thread principal: valida origens e carrega imagens. Devolve mensagem de erro ou None."""
    pr = context.scene.mv3d
    src = _align_sources(pr)
    if not src:
        msg = ("Nenhuma imagem original encontrada. Escolha as imagens na seção Hugging Face"
               if pr.al_source == "HF" else "Nenhuma imagem original encontrada nos arquivos/pasta escolhidos")
        logger.error("Alinhamento: %s (origem=%s)", msg, pr.al_source)
        return msg
    views_dir = bpy.path.abspath(pr.pj_dir)
    logger.info("Alinhamento automático: início. pasta=%s tolerância=%.3f espelhamento_automático=%s origens=%s",
                views_dir, pr.al_tol, pr.al_flip, src)
    try:
        pipe.align_prep = auto_align.align_prepare(views_dir, src)
    except Exception as e:
        logger.exception("Alinhamento: FALHA ao preparar")
        return str(e)
    tol, flip = pr.al_tol, pr.al_flip
    pipe.phase = "align"
    pipe.t_phase = time.time()
    _job["status"] = "Alinhando..."
    _start_thread(pipe, lambda ev: auto_align.align_compute_all(pipe.align_prep, tol, flip, _progress_cb, ev))
    return None


def _align_finish(pipe, context):
    """Thread principal: salva prévias. Devolve mensagem de erro ou None."""
    pr = context.scene.mv3d
    try:
        res = auto_align.align_save_all(pipe.align_prep, pipe.result)
    except Exception as e:
        logger.exception("Alinhamento: FALHA ao salvar prévias")
        return str(e)
    pipe.align_res = res
    logger.info("Alinhamento automático: concluído em %.1f s. vistas=%s puladas=%s IoU_médio=%.3f prévias=%s",
                time.time() - pipe.t_phase, list(res["results"]), res["skipped"], res["mean_iou"], res["out_dir"])
    pr.al_status = _align_summary(res)
    return None


def _project_begin(pipe, context):
    """Thread principal: prepara a projeção e dispara o cálculo. Devolve erro ou None."""
    pr = context.scene.mv3d
    obj = bpy.data.objects.get(pipe.obj_name) if pipe.obj_name else None
    if obj is None or obj.type != "MESH":
        return "A malha não está mais disponível."
    if obj.mode != "OBJECT":
        try:
            bpy.ops.object.mode_set(mode="OBJECT")
        except Exception:
            pass
    pdir = bpy.path.abspath(pr.pj_dir)
    try:
        pipe.pjob = local_views.project_prepare(
            context, obj, pdir, texture_size=pr.pj_size, power=pr.pj_power, use_depth=pr.pj_depth,
            edited_suffix=pr.pj_suffix.strip(), image_overrides=pipe.overrides,
            use_auxiliary=pr.pj_use_auxiliary)
    except Exception as e:
        logger.exception("Projetar vistas: FALHA ao preparar após %.1f s", time.time() - pipe.t0)
        return str(e)
    logger.info("Projetar vistas: dados preparados em %.2f s. triângulos=%d vistas=%s puladas=%s UV_criada=%s "
                "usar_auxiliares=%s auxiliares_ignoradas=%s",
                pipe.pjob["prepare_seconds"], pipe.pjob["triangles"],
                [(v["name"], v.get("type", "ORTHO")) for v in pipe.pjob["views"]],
                pipe.pjob["skipped"], pipe.pjob["made_uv"], pipe.pjob.get("use_auxiliary"),
                pipe.pjob.get("ignored_auxiliary"))
    pipe.phase = "project"
    pipe.t_phase = time.time()
    _job["status"] = "Preparando projeção..."
    _start_thread(pipe, lambda ev: local_views.project_compute(pipe.pjob, _progress_cb, ev))
    return None


def _project_finish(pipe, context, op):
    pr = context.scene.mv3d
    obj = bpy.data.objects.get(pipe.obj_name)
    try:
        img, st = local_views.project_apply(context, obj, pipe.pjob, pipe.result)
    except Exception as e:
        logger.exception("Projetar vistas: FALHA ao gravar a textura")
        op.report({"ERROR"}, "Falha ao projetar: %s" % e)
        return {"CANCELLED"}
    tm = st.get("times") or {}
    logger.info("Projetar vistas: concluído em %.1f s (cálculo %.1f s: rasterização %.1f s, projeção %.1f s). usadas=%s puladas=%s "
                "UV_criada=%s triângulos=%s textura=%s material=%s texels_malha=%s texels_pintados=%s",
                time.time() - pipe.t0, tm.get("total_compute", -1), tm.get("raster", -1), tm.get("project", -1),
                st["used"], st["skipped"], st["made_uv"], st.get("triangles"), st["out_path"], st["material"],
                st["texels_mesh"], st["texels_painted"])
    for vs in st.get("view_stats") or []:
        logger.info("Projetar vistas: vista '%s' tipo=%s %s -> texels_com_peso=%d profundidade=%s tempo=%.2f s",
                    vs["name"], vs["type"], "auxiliar" if vs["is_auxiliary"] else "padrão", vs["texels"],
                    "sim" if vs["depth"] else "não", vs["seconds"])
    if st.get("ignored_auxiliary"):
        logger.info("Projetar vistas: vistas auxiliares ignoradas por opção: %s", st["ignored_auxiliary"])
    if st["skipped"]:
        logger.warning("Projetar vistas: vistas sem imagem, puladas: %s", st["skipped"])
    msg = "Textura %s gerada com as vistas %s" % (os.path.basename(st["out_path"]), ", ".join(st["used"]))
    if st["made_uv"]:
        msg += " (UV criada com Smart UV Project)"
    if pipe.align_txt:
        msg += ". Alinhamento: " + pipe.align_txt
    pr.pj_status = msg
    op.report({"INFO"}, msg)
    _redraw()
    return {"FINISHED"}


class _PipelineOperator:
    """Comportamento comum de mv3d.align_preview e mv3d.project_views."""
    kind = "project"
    _timer = None
    _pipe = None

    @classmethod
    def poll(cls, context):
        return not _job["active"]

    def _validate(self, context):
        pr = context.scene.mv3d
        if self.kind == "project":
            obj = context.active_object
            if obj is None or obj.type != "MESH":
                logger.error("Projetar vistas: nenhuma malha ativa.")
                self.report({"ERROR"}, "Selecione a malha ativa.")
                return None
            if obj.mode != "OBJECT":
                bpy.ops.object.mode_set(mode="OBJECT")
            logger.info("Projetar vistas (2D->3D): início. objeto=%s pasta=%s sufixo=%r textura=%s potência=%s profundidade=%s alinhar=%s usar_auxiliares=%s",
                        obj.name, bpy.path.abspath(pr.pj_dir), pr.pj_suffix.strip(), pr.pj_size, round(pr.pj_power, 2),
                        pr.pj_depth, pr.al_enable, pr.pj_use_auxiliary)
            return obj
        logger.info("Alinhar (prévia): início. pasta=%s", bpy.path.abspath(pr.pj_dir))
        return True

    def _begin(self, context, obj):
        pr = context.scene.mv3d
        pipe = _Pipeline(self.kind)
        self._pipe = pipe
        if self.kind == "project":
            pipe.obj_name = obj.name
            pipe.overrides = _pending_override.pop(context.scene.as_pointer(), None)
        do_align = (self.kind == "align") or (pr.al_enable and pipe.overrides is None)
        _job_begin(self.kind)
        if do_align:
            err = _align_begin(pipe, context)
            if err:
                _job_end()
                pr.al_status = "Erro: " + err
                self.report({"ERROR"}, "Alinhamento falhou: " + err)
                return False
        else:
            err = _project_begin(pipe, context)
            if err:
                _job_end()
                pr.pj_status = "Erro: " + err
                self.report({"ERROR"}, "Falha ao projetar: " + err)
                return False
        return True

    def _advance(self, context):
        """Chamado quando a thread da fase atual terminou. Devolve None para continuar ou um set de retorno."""
        pipe = self._pipe
        pr = context.scene.mv3d
        if pipe.cancelled:
            _job_end()
            msg = "Cancelado pelo usuário."
            if pipe.phase == "align":
                pr.al_status = msg
            pr.pj_status = msg if self.kind == "project" else pr.pj_status
            logger.warning("Trabalho local '%s': cancelado após %.1f s (fase %s). Nada foi gravado nesta fase.",
                           self.kind, time.time() - pipe.t0, pipe.phase)
            self.report({"WARNING"}, msg)
            return {"CANCELLED"}
        if pipe.error is not None:
            _job_end()
            err = str(pipe.error)
            logger.error("Trabalho local '%s': FALHA na fase %s após %.1f s: %s\n%s", self.kind, pipe.phase,
                         time.time() - pipe.t0, err, pipe.tb or "")
            if pipe.phase == "align":
                pr.al_status = "Erro: " + err
                self.report({"ERROR"}, "Alinhamento falhou: " + err)
            else:
                pr.pj_status = "Erro: " + err
                self.report({"ERROR"}, "Falha ao projetar: " + err)
            return {"CANCELLED"}
        if pipe.phase == "align":
            err = _align_finish(pipe, context)
            if err:
                _job_end()
                pr.al_status = "Erro: " + err
                self.report({"ERROR"}, "Alinhamento falhou: " + err)
                return {"CANCELLED"}
            if self.kind == "align":
                _job_end()
                self.report({"INFO"}, "Alinhado: " + pr.al_status)
                return {"FINISHED"}
            pipe.align_txt = pr.al_status
            pipe.overrides = {v: r["out_path"] for v, r in pipe.align_res["results"].items()}
            logger.info("Projetar vistas: usando imagens alinhadas %s", pipe.overrides)
            err = _project_begin(pipe, context)
            if err:
                _job_end()
                pr.pj_status = "Erro: " + err
                self.report({"ERROR"}, "Falha ao projetar: " + err)
                return {"CANCELLED"}
            return None
        if pipe.phase == "project":
            _job_end()
            return _project_finish(pipe, context, self)
        return {"CANCELLED"}

    def execute(self, context):
        """Síncrono (headless / scripts): espera cada fase terminar."""
        if _job["active"]:
            self.report({"WARNING"}, "Já existe uma operação local em andamento.")
            return {"CANCELLED"}
        obj = self._validate(context)
        if obj is None:
            return {"CANCELLED"}
        if not self._begin(context, obj):
            return {"CANCELLED"}
        while True:
            self._pipe.thread.join()
            r = self._advance(context)
            if r is not None:
                return r

    def invoke(self, context, event):
        if not _interactive(context):
            return self.execute(context)
        if _job["active"]:
            self.report({"WARNING"}, "Já existe uma operação local em andamento.")
            return {"CANCELLED"}
        obj = self._validate(context)
        if obj is None:
            return {"CANCELLED"}
        if not self._begin(context, obj):
            return {"CANCELLED"}
        self._timer = context.window_manager.event_timer_add(0.15, window=context.window)
        context.window_manager.modal_handler_add(self)
        try:
            context.window_manager.progress_begin(0, 100)
        except Exception:
            pass
        return {"RUNNING_MODAL"}

    def _stop_timer(self, context):
        if self._timer is not None:
            try:
                context.window_manager.event_timer_remove(self._timer)
            except Exception:
                pass
            self._timer = None
        try:
            context.window_manager.progress_end()
        except Exception:
            pass

    def modal(self, context, event):
        pipe = self._pipe
        pr = context.scene.mv3d
        if event.type == "ESC" and event.value == "PRESS" and _job["cancel"] is not None:
            _job["cancel"].set()
            logger.info("ESC: cancelamento pedido para '%s'.", self.kind)
        if event.type != "TIMER":
            return {"PASS_THROUGH"}
        t = pipe.thread
        if t is not None and t.is_alive():
            txt = _job["status"] or "Trabalhando..."
            if _job["cancel"] is not None and _job["cancel"].is_set():
                txt = "Cancelando... " + txt
            if pipe.phase == "align":
                pr.al_status = txt
            else:
                pr.pj_status = txt
            context.workspace.status_text_set("Multiview 3D: " + txt + "  (Esc cancela)")
            _redraw()
            return {"PASS_THROUGH"}
        try:
            context.workspace.status_text_set(None)
        except Exception:
            pass
        r = self._advance(context)
        if r is None:
            _redraw()
            return {"RUNNING_MODAL"}
        self._stop_timer(context)
        _redraw()
        return r

    def cancel(self, context):
        if _job["cancel"] is not None:
            _job["cancel"].set()
        self._stop_timer(context)
        # a thread termina sozinha; libera o estado para não travar novos trabalhos
        pipe = self._pipe
        if pipe is not None and pipe.thread is not None:
            pipe.thread.join(timeout=30)
        logger.warning("Trabalho local '%s': operador modal encerrado pelo Blender.", self.kind)
        _job_end()


class MV3D_OT_project_views(_PipelineOperator, Operator):
    bl_idname = "mv3d.project_views"
    bl_label = "Projetar vistas na textura"
    bl_description = "Projeta as vistas (editadas) de volta na UV da malha ativa e liga a textura ao material. Roda em segundo plano; Esc ou Cancelar interrompe"
    bl_options = {"REGISTER", "UNDO"}
    kind = "project"


class MV3D_OT_align_preview(_PipelineOperator, Operator):
    bl_idname = "mv3d.align_preview"
    bl_label = "Só alinhar (gerar prévia)"
    bl_description = "Alinha as imagens originais sobre as vistas exportadas e salva aligned/<vista>_aligned.png, sem projetar. Roda em segundo plano"
    kind = "align"


class MV3D_OT_open_log_folder(Operator):
    bl_idname = "mv3d.open_log_folder"
    bl_label = "Abrir pasta de logs"
    bl_description = "Abre a pasta ~/.config/blender-multiview onde fica o multiview.log"

    def execute(self, context):
        os.makedirs(logger.LOG_DIR, exist_ok=True)
        logger.info("Pasta de logs aberta pelo usuário.")
        try:
            bpy.ops.wm.path_open(filepath=logger.LOG_DIR)
        except Exception as e:
            logger.exception("Não foi possível abrir a pasta de logs")
            self.report({"WARNING"}, "Não foi possível abrir: %s" % e)
            return {"CANCELLED"}
        return {"FINISHED"}


# ------------------------------------------------------------------ alinhamento automático
def _align_sources(pr):
    src = {}
    folder = bpy.path.abspath(pr.al_folder) if pr.al_folder else ""
    view_names = list(auto_align.ALL_VIEWS)
    if pr.al_source == "FILES" and folder:
        # 0.5.0: também procura <vista>.png das vistas auxiliares presentes nos metadados
        try:
            mp = os.path.join(bpy.path.abspath(pr.pj_dir), local_views.META_NAME)
            if os.path.isfile(mp):
                import json
                with open(mp, "r", encoding="utf-8") as f:
                    view_names = auto_align.views_in_order(json.load(f))
        except Exception:
            logger.exception("Alinhamento: não foi possível ler as vistas auxiliares dos metadados")
    for v in view_names:
        p = ""
        if pr.al_source == "HF":
            if v in hf_backend.VIEWS:
                p = getattr(pr, "hf_" + v)
        elif hasattr(pr, "al_" + v):
            p = getattr(pr, "al_" + v)
        p = bpy.path.abspath(p) if p else ""
        if (not p or not os.path.isfile(p)) and pr.al_source == "FILES":
            p = auto_align.find_view_image(folder, v) or ""
        if p and os.path.isfile(p):
            src[v] = p
        elif p:
            logger.warning("Alinhamento: imagem original de %s não encontrada: %s", v, p)
    return src


def _run_align(op, context):
    """Roda o alinhamento; devolve (resultado, mensagem_erro)."""
    pr = context.scene.mv3d
    src = _align_sources(pr)
    if not src:
        msg = ("Nenhuma imagem original encontrada. Escolha as imagens na seção Hugging Face"
               if pr.al_source == "HF" else "Nenhuma imagem original encontrada nos arquivos/pasta escolhidos")
        logger.error("Alinhamento: %s (origem=%s)", msg, pr.al_source)
        return None, msg
    try:
        res = auto_align.align_all(bpy.path.abspath(pr.pj_dir), src, tol=pr.al_tol, auto_flip=pr.al_flip)
    except Exception as e:
        logger.exception("Alinhamento: FALHA")
        traceback.print_exc()
        return None, str(e)
    return res, None


def _align_summary(res):
    warn = [v for v, r in res["results"].items() if r["flip_warning"]]
    txt = "IoU médio %.2f; prévias em %s" % (res["mean_iou"], res["out_dir"])
    if warn:
        txt += "; espelho melhoraria: " + ", ".join(warn)
    return txt


class MV3D_OT_open_aligned_folder(Operator):
    bl_idname = "mv3d.open_aligned_folder"
    bl_label = "Abrir pasta aligned"

    def execute(self, context):
        path = os.path.join(bpy.path.abspath(context.scene.mv3d.pj_dir), auto_align.ALIGNED_DIR)
        if not os.path.isdir(path):
            self.report({"WARNING"}, "Pasta ainda não existe: " + path)
            return {"CANCELLED"}
        bpy.ops.wm.path_open(filepath=path)
        return {"FINISHED"}


# ------------------------------------------------------------------ painéis
class _Base:
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Multiview 3D"


class MV3D_PT_hf(_Base, Panel):
    bl_label = "Reconstrução 3D (Hugging Face)"

    def draw(self, context):
        l = self.layout
        pr = context.scene.mv3d
        p = _prefs(context)
        tok, src = hf_backend.resolve_token(p.hf_token)
        l.label(text="Space: " + (p.hf_space or hf_backend.DEFAULT_SPACE), icon="URL")
        if tok:
            l.label(text="Token: configurado (%s)" % src, icon="CHECKMARK")
        else:
            l.label(text="Sem token: cota anônima menor", icon="ERROR")
            l.operator("screen.userpref_show", text="Abrir preferências p/ colar token", icon="PREFERENCES")
        col = l.column(align=True)
        col.prop(pr, "hf_front")
        col.prop(pr, "hf_back")
        col.prop(pr, "hf_left")
        col.prop(pr, "hf_right")
        l.prop(pr, "hf_out")
        row = l.row(align=True)
        row.prop(pr, "hf_remove_bg")
        row.prop(pr, "hf_steps")
        l.prop(pr, "hf_octree")
        busy = _hf["thread"] is not None and _hf["thread"].is_alive()
        row = l.row()
        row.enabled = not busy
        row.operator("mv3d.hf_reconstruct", icon="SHADERFX")
        if busy:
            l.operator("mv3d.hf_cancel", icon="CANCEL")
        if pr.hf_status:
            for i in range(0, len(pr.hf_status), 48):
                l.label(text=pr.hf_status[i:i + 48])
        l.label(text="Resultado sem textura (o Space mv não gera textura).", icon="INFO")


class MV3D_PT_export(_Base, Panel):
    bl_label = "1. Exportar vistas (3D → 2D) — local"

    def draw(self, context):
        l = self.layout
        l.label(text="100% local, sem Hugging Face", icon="CHECKMARK")
        pr = context.scene.mv3d
        l.prop(pr, "lv_out")
        row = l.row(align=True)
        row.prop(pr, "lv_res")
        row.prop(pr, "lv_margin")
        l.prop(pr, "lv_top_bottom")
        l.prop(pr, "lv_depth")
        box = l.box()
        box.label(text="Vistas auxiliares (opcional)", icon="CAMERA_DATA")
        box.prop(pr, "lv_aux_three_quarter")
        if pr.lv_aux_three_quarter:
            box.prop(pr, "lv_aux_elevation")
        box.prop(pr, "lv_aux_scene_cameras")
        box.prop(pr, "lv_aux_cam_collection")
        row = box.row()
        row.enabled = not _job["active"]
        row.operator("mv3d.add_aux_camera", icon="ADD")
        busy = _job["active"]
        row = l.row()
        row.enabled = not busy
        row.operator("mv3d.export_views", icon="RENDER_STILL")
        if busy and _job["kind"] == "exportar":
            l.operator("mv3d.local_cancel", icon="CANCEL")
        if pr.lv_status:
            for i in range(0, len(pr.lv_status), 48):
                l.label(text=pr.lv_status[i:i + 48])
        op = l.operator("mv3d.open_views_folder", icon="FILE_FOLDER")
        op.folder = "lv_out"


class MV3D_PT_logs(_Base, Panel):
    bl_label = "Logs"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        l = self.layout
        l.operator("mv3d.open_log_folder", icon="FILE_FOLDER")
        l.label(text=logger.LOG_FILE.replace(os.path.expanduser("~"), "~"), icon="TEXT")


class MV3D_PT_project(_Base, Panel):
    bl_label = "2. Alinhar e projetar textura (2D → 3D) — local"

    def draw(self, context):
        l = self.layout
        pr = context.scene.mv3d
        l.label(text="100% local, sem Hugging Face", icon="CHECKMARK")
        l.prop(pr, "pj_dir")
        l.prop(pr, "pj_suffix")
        row = l.row(align=True)
        row.prop(pr, "pj_size")
        row.prop(pr, "pj_power")
        l.prop(pr, "pj_depth")
        l.prop(pr, "pj_use_auxiliary")
        box = l.box()
        box.label(text="Alinhamento automático (opcional, local)")
        box.prop(pr, "al_enable", text="Alinhar imagens originais às vistas exportadas")
        if pr.al_enable:
            box.label(text="Imagens originais:")
            box.prop(pr, "al_source", text="")
            if pr.al_source == "FILES":
                box.prop(pr, "al_folder", text="Pasta")
                col = box.column(align=True)
                for v, lab in (("al_front", "Frente"), ("al_back", "Costas"), ("al_left", "Esquerda"),
                               ("al_right", "Direita"), ("al_top", "Topo"), ("al_bottom", "Base")):
                    col.prop(pr, v, text=lab)
            row = box.row(align=True)
            row.prop(pr, "al_tol")
            box.prop(pr, "al_flip")
        busy = _job["active"]
        row = box.row()
        row.enabled = not busy
        row.operator("mv3d.align_preview", icon="IMAGE_REFERENCE")
        if busy and _job["kind"] == "align":
            box.operator("mv3d.local_cancel", icon="CANCEL")
        if pr.al_status:
            for i in range(0, len(pr.al_status), 48):
                box.label(text=pr.al_status[i:i + 48])
            box.operator("mv3d.open_aligned_folder", icon="FILE_FOLDER")
        l.separator()
        l.label(text="Projetar textura (2D → 3D)")
        row = l.row()
        row.enabled = not busy
        row.operator("mv3d.project_views", icon="TEXTURE")
        if busy and _job["kind"] == "project":
            l.operator("mv3d.local_cancel", icon="CANCEL")
        if pr.pj_status:
            for i in range(0, len(pr.pj_status), 48):
                l.label(text=pr.pj_status[i:i + 48])
        if busy:
            l.label(text="Rodando em segundo plano; Esc ou Cancelar interrompe.", icon="TIME")


classes = (MV3D_Preferences, MV3D_Props, MV3D_OT_hf_check, MV3D_OT_hf_reconstruct, MV3D_OT_hf_cancel,
           MV3D_OT_export_views, MV3D_OT_add_aux_camera, MV3D_OT_open_views_folder, MV3D_OT_project_views, MV3D_OT_local_cancel,
           MV3D_OT_open_log_folder, MV3D_OT_align_preview, MV3D_OT_open_aligned_folder,
           MV3D_PT_hf, MV3D_PT_export, MV3D_PT_project, MV3D_PT_logs)


def _gradio_version():
    try:
        from importlib.metadata import version
        import gradio_client  # noqa: F401
        return version("gradio_client")
    except Exception as e:
        return "indisponível (%s)" % e


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.mv3d = PointerProperty(type=MV3D_Props)
    try:
        logger.info("=" * 60)
        logger.info("Add-on Multiview 3D Studio %s registrado. Blender %s | Python %s | %s | gradio_client %s",
                    ".".join(map(str, bl_info["version"])), bpy.app.version_string, sys.version.split()[0],
                    platform.platform(), _gradio_version())
        logger.info("Pasta do add-on: %s | numpy %s", os.path.dirname(os.path.abspath(__file__)),
                    getattr(__import__("numpy"), "__version__", "?"))
    except Exception:
        pass


def unregister():
    try:
        logger.info("Add-on Multiview 3D Studio desregistrado.")
    except Exception:
        pass
    del bpy.types.Scene.mv3d
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
