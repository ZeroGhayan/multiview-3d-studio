# SPDX-License-Identifier: GPL-3.0-or-later
"""Log em arquivo do Multiview 3D Studio.

Arquivo: ~/.config/blender-multiview/multiview.log
Rotação: 2 MB por arquivo, até 3 backups (multiview.log.1 .. .3). UTF-8.
Horário local da máquina, com fuso.

Segurança: toda mensagem passa por sanitize(), que troca qualquer
"hf_" seguido de 20+ letras/números (formato de token) por "hf_[REDACTED]". O valor do token nunca deve ser
passado ao log; registre apenas se ele foi encontrado e a origem.
"""
import logging
import logging.handlers
import os
import re
import sys
import threading
import time
import traceback

LOG_DIR = os.path.expanduser("~/.config/blender-multiview")
LOG_FILE = os.path.join(LOG_DIR, "multiview.log")
MAX_BYTES = 2 * 1024 * 1024
BACKUP_COUNT = 3

# Tokens do Hugging Face têm ~34 caracteres após "hf_"; nomes do add-on como hf_check são curtos.
_TOKEN_RE = re.compile(r"hf_[A-Za-z0-9]{20,}")
_LOGGER_NAME = "multiview_3d_studio"
_lock = threading.Lock()


def sanitize(msg):
    """Remove possíveis tokens hf_... de um texto (inclusive parcial)."""
    try:
        return _TOKEN_RE.sub("hf_[REDACTED]", str(msg))
    except Exception:
        return "<mensagem não sanitizável>"


class _SanitizeFilter(logging.Filter):
    def filter(self, record):
        try:
            text = record.getMessage()
        except Exception:
            text = str(record.msg)
        if record.exc_info:
            text += "\n" + "".join(traceback.format_exception(*record.exc_info))
            record.exc_info = None
            record.exc_text = None
        record.msg = sanitize(text)
        record.args = None
        return True


class _LocalFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        ct = time.localtime(record.created)
        tz = time.strftime("%z", ct)
        return time.strftime("%Y-%m-%d %H:%M:%S", ct) + ((" " + tz) if tz else "")


def get_logger():
    """Devolve o logger do add-on, criando o handler de arquivo na primeira chamada."""
    lg = logging.getLogger(_LOGGER_NAME)
    with _lock:
        if not any(getattr(h, "_mv3d", False) for h in lg.handlers):
            lg.setLevel(logging.INFO)
            lg.propagate = False
            try:
                os.makedirs(LOG_DIR, exist_ok=True)
                try:
                    os.chmod(LOG_DIR, 0o700)
                except OSError:
                    pass
                h = logging.handlers.RotatingFileHandler(
                    LOG_FILE, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8")
                h._mv3d = True
                h.setFormatter(_LocalFormatter("%(asctime)s [%(levelname)s] [%(threadName)s] %(message)s"))
                h.addFilter(_SanitizeFilter())
                lg.addHandler(h)
            except Exception as e:  # nunca derrubar o add-on por causa do log
                print("[multiview_3d_studio] não foi possível abrir o log:", e, file=sys.stderr)
                lg.addHandler(logging.NullHandler())
    return lg


def info(msg, *args):
    get_logger().info(msg, *args)


def warning(msg, *args):
    get_logger().warning(msg, *args)


def error(msg, *args):
    get_logger().error(msg, *args)


def exception(msg, *args):
    """Registra ERROR com o traceback da exceção atual."""
    get_logger().error(msg, *args, exc_info=sys.exc_info())


def close():
    lg = logging.getLogger(_LOGGER_NAME)
    for h in list(lg.handlers):
        try:
            h.close()
        except Exception:
            pass
        lg.removeHandler(h)
