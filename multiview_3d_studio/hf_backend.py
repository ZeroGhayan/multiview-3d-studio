# SPDX-License-Identifier: GPL-3.0-or-later
"""Cliente Hugging Face (sem bpy) para reconstrução 3D multi-vista via Gradio Spaces."""
import os
import re
import shutil
import stat
import sys
import time
import traceback

from . import logger

ADDON_DIR = os.path.dirname(os.path.abspath(__file__))
LIBS_DIR = os.path.join(ADDON_DIR, "libs")
if os.path.isdir(LIBS_DIR) and LIBS_DIR not in sys.path:
    sys.path.insert(0, LIBS_DIR)

DEFAULT_SPACE = "tencent/Hunyuan3D-2mv"
TOKEN_FILES = (
    os.path.expanduser("~/.config/blender-multiview/hf_token"),
    os.path.expanduser("~/hf_token_Blender.txt"),
)
VIEWS = ("front", "back", "left", "right")
SHAPE_API = "/shape_generation"


class HFError(Exception):
    pass


def resolve_token(pref_token=""):
    """Ordem: preferências do add-on > variável HF_TOKEN > ~/.config/blender-multiview/hf_token > ~/hf_token_Blender.txt."""
    t = (pref_token or "").strip()
    if t:
        return t, "preferências"
    t = os.environ.get("HF_TOKEN", "").strip()
    if t:
        return t, "HF_TOKEN"
    for path in TOKEN_FILES:
        try:
            if os.path.isfile(path):
                mode = stat.S_IMODE(os.stat(path).st_mode)
                with open(path, "r", encoding="utf-8") as f:
                    t = f.read().strip()
                if t:
                    warn = "" if not (mode & 0o077) else " (aviso: arquivo legível por outros; use chmod 600)"
                    return t, "arquivo " + path.replace(os.path.expanduser("~"), "~") + warn
        except OSError:
            pass
    return "", "nenhum"


def _client(space, token):
    try:
        from gradio_client import Client
    except Exception as e:  # pragma: no cover
        raise HFError("gradio_client não encontrado em %s (%s)" % (LIBS_DIR, e))
    kwargs = {"verbose": False}
    if token:
        kwargs["hf_token"] = token
    try:
        return Client(space, **kwargs)
    except TypeError:
        # versões antigas usam outro nome de argumento
        kwargs.pop("hf_token", None)
        if token:
            kwargs["token"] = token
        return Client(space, **kwargs)


def inspect_space(space=DEFAULT_SPACE, token="", token_source=""):
    """Conecta e confere o schema do endpoint, SEM chamar a GPU (não gasta cota)."""
    t0 = time.time()
    logger.info("HF verificação: início. Space=%s token_encontrado=%s origem_token=%s",
                space, "sim" if token else "não", token_source or "não informada")
    try:
        c = _client(space, token)
        eps = {}
        for ep in c.endpoints.values():
            name = getattr(ep, "api_name", None)
            if name:
                eps[name] = [p.get("parameter_name") for p in (ep.parameters_info or [])]
        if SHAPE_API not in eps:
            raise HFError("O Space %s não expõe %s. Endpoints: %s" % (space, SHAPE_API, sorted(eps)))
        params = eps[SHAPE_API]
        missing = [v for v in ("mv_image_" + v for v in VIEWS) if v not in params]
    except Exception as e:
        logger.exception("HF verificação: FALHA no Space %s após %.1f s: %s: %s",
                         space, time.time() - t0, type(e).__name__, e)
        raise
    logger.info("HF verificação: OK em %.1f s. endpoints=%s", time.time() - t0, sorted(eps))
    logger.info("HF verificação: parâmetros de %s = %s", SHAPE_API, params)
    if missing:
        logger.warning("HF verificação: faltam entradas multi-vista: %s", missing)
    return {"space": space, "endpoints": sorted(eps), "shape_params": params, "missing_mv": missing}


def _describe_image(path):
    """Caminho, tamanho em bytes e resolução (lendo o cabeçalho PNG/JPEG/WebP sem dependências)."""
    try:
        size = os.path.getsize(path)
    except OSError:
        size = -1
    res = "?"
    try:
        with open(path, "rb") as f:
            head = f.read(32)
            if head[:8] == b"\x89PNG\r\n\x1a\n":
                w = int.from_bytes(head[16:20], "big"); h = int.from_bytes(head[20:24], "big")
                res = "%dx%d" % (w, h)
            elif head[:2] == b"\xff\xd8":
                f.seek(2)
                while True:
                    b = f.read(1)
                    if not b:
                        break
                    if b != b"\xff":
                        continue
                    marker = f.read(1)
                    while marker == b"\xff":
                        marker = f.read(1)
                    if marker in (b"\xc0", b"\xc1", b"\xc2", b"\xc3", b"\xc5", b"\xc6", b"\xc7",
                                  b"\xc9", b"\xca", b"\xcb", b"\xcd", b"\xce", b"\xcf"):
                        f.read(3)
                        h = int.from_bytes(f.read(2), "big"); w = int.from_bytes(f.read(2), "big")
                        res = "%dx%d" % (w, h)
                        break
                    ln = int.from_bytes(f.read(2), "big")
                    f.seek(ln - 2, 1)
            elif head[:4] == b"RIFF" and head[8:12] == b"WEBP" and head[12:16] == b"VP8X":
                w = 1 + int.from_bytes(head[24:27], "little"); h = 1 + int.from_bytes(head[27:30], "little")
                res = "%dx%d" % (w, h)
    except Exception:
        pass
    return "%s (%s, %d bytes)" % (path, res, size)


def friendly_error(exc):
    msg = logger.sanitize(str(exc))
    low = msg.lower()
    if "quota" in low or "zerogpu" in low and "exceed" in low:
        return "Cota diária gratuita do ZeroGPU esgotada. Ela volta 24 h após o primeiro uso. Detalhe: " + msg
    if "401" in low or "unauthorized" in low or "invalid token" in low or "invalid user token" in low:
        return "Token do Hugging Face inválido ou sem permissão. Confira o token hf_... nas preferências. Detalhe: " + msg
    if "timed out" in low or "timeout" in low:
        return "Tempo esgotado esperando o Space (fila ou rede lenta). Tente de novo mais tarde. Detalhe: " + msg
    if "queue" in low:
        return "Fila do Space cheia. Tente de novo em alguns minutos. Detalhe: " + msg
    if any(k in low for k in ("connection", "resolve", "network", "unreachable", "name or service")):
        return "Sem conexão com o Hugging Face. Verifique a internet. Detalhe: " + msg
    if "runtime" in low and ("sleep" in low or "paused" in low or "build" in low):
        return "O Space não está rodando agora. Detalhe: " + msg
    return msg


def _handle(path):
    from gradio_client import handle_file
    return handle_file(path)


def reconstruct(views, out_dir, space=DEFAULT_SPACE, token="", steps=5, guidance=5.0,
                octree=256, remove_bg=True, seed=1234, randomize_seed=True,
                timeout=900, status_cb=None, cancel_cb=None):
    """Envia 1..4 vistas (dict view->caminho) para /shape_generation e salva o .glb em out_dir.

    Retorna o caminho do .glb salvo. Levanta HFError com mensagem amigável.
    """
    t_start = time.time()
    views = {k: v for k, v in (views or {}).items() if k in VIEWS and v and os.path.isfile(v)}
    if not views:
        logger.error("HF geração: nenhuma imagem válida informada.")
        raise HFError("Escolha pelo menos uma imagem (Frente, Costas, Esquerda ou Direita).")
    os.makedirs(out_dir, exist_ok=True)
    say = status_cb or (lambda s: None)
    logger.info("HF geração: início. Space=%s token_presente=%s pasta_saída=%s", space, "sim" if token else "não", out_dir)
    for v in VIEWS:
        if v in views:
            logger.info("HF geração: vista %s = %s", v, _describe_image(views[v]))
    logger.info("HF geração: parâmetros pedidos: steps=%s guidance=%s octree=%s remove_bg=%s seed=%s randomize_seed=%s timeout=%s",
                steps, guidance, octree, remove_bg, seed, randomize_seed, timeout)
    try:
        say("Conectando ao Space %s..." % space)
        c = _client(space, token)
        kw = {
            "caption": None,
            "image": None,
            "steps": int(steps),
            "guidance_scale": float(guidance),
            "seed": int(seed),
            "octree_resolution": int(octree),
            "check_box_rembg": bool(remove_bg),
            "num_chunks": 8000,
            "randomize_seed": bool(randomize_seed),
        }
        for v in VIEWS:
            kw["mv_image_" + v] = _handle(views[v]) if v in views else None
        # envia só os parâmetros que o endpoint do Space realmente aceita (ex.: 2.1 não tem "caption")
        try:
            accepted = None
            for ep in c.endpoints.values():
                if getattr(ep, "api_name", None) == SHAPE_API:
                    accepted = {p.get("parameter_name") for p in (ep.parameters_info or [])}
            if accepted:
                kw = {k: v for k, v in kw.items() if k in accepted}
        except Exception:
            pass
        logkw = {k: ("<imagem>" if k.startswith("mv_image_") and v is not None else v) for k, v in kw.items()}
        logger.info("HF geração: conectado; parâmetros enviados a %s: %s", SHAPE_API, logkw)
        say("Na fila / gerando no ZeroGPU (%d vista(s))..." % len(views))
        job = c.submit(api_name=SHAPE_API, **kw)
        t0 = time.time()
        while not job.done():
            if cancel_cb and cancel_cb():
                try:
                    job.cancel()
                except Exception:
                    pass
                logger.warning("HF geração: cancelada pelo usuário após %.1f s.", time.time() - t_start)
                raise HFError("Cancelado pelo usuário.")
            if time.time() - t0 > timeout:
                try:
                    job.cancel()
                except Exception:
                    pass
                logger.error("HF geração: tempo esgotado após %d s esperando o Space.", int(timeout))
                raise HFError("Tempo esgotado após %d s esperando o Space." % int(timeout))
            try:
                st = job.status()
                code = getattr(st, "code", None)
                rank = getattr(st, "rank", None)
                if code is not None:
                    txt = str(code).split(".")[-1].lower()
                    if rank is not None and "queue" in txt:
                        say("Na fila do Space (posição %s)..." % (rank + 1))
                    elif "progress" in txt or "process" in txt:
                        say("Gerando no ZeroGPU... %ds" % int(time.time() - t0))
            except Exception:
                pass
            time.sleep(1.0)
        result = job.result()
    except HFError:
        raise
    except Exception as e:
        logger.error("HF geração: ERRO após %.1f s: %s: %s\n%s", time.time() - t_start,
                     type(e).__name__, e, "".join(traceback.format_exception(type(e), e, e.__traceback__)))
        raise HFError(friendly_error(e))

    src = _find_glb(result)
    if not src:
        logger.error("HF geração: o Space respondeu sem .glb após %.1f s. Resposta: %r", time.time() - t_start, result)
        raise HFError("O Space respondeu, mas não devolveu um arquivo .glb: %r" % (result,))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dst = os.path.join(out_dir, "hf_%s_%s.glb" % (re.sub(r"[^\w.-]+", "_", space), stamp))
    shutil.copy2(src, dst)
    say("GLB salvo em %s" % dst)
    try:
        gsize = os.path.getsize(dst)
    except OSError:
        gsize = -1
    logger.info("HF geração: concluída em %.1f s. GLB salvo em %s (%d bytes)", time.time() - t_start, dst, gsize)
    return dst


def _find_glb(obj):
    if obj is None:
        return None
    if isinstance(obj, str):
        return obj if obj.lower().endswith((".glb", ".gltf", ".obj")) and os.path.exists(obj) else None
    if isinstance(obj, dict):
        for key in ("path", "value", "name"):
            p = _find_glb(obj.get(key))
            if p:
                return p
        return None
    if isinstance(obj, (list, tuple)):
        for it in obj:
            p = _find_glb(it)
            if p:
                return p
    return None
