"""Coortx Core error logging.

Purpose: replace silent `except Exception: pass` swallows so failures
surface instead of vanishing. This tool is an external-memory system —
it should report when something breaks, not hide it.

stdlib only (no external deps, per project rules). Cheap to import; the
handler is configured once per process and shared via a module logger.

Usage inside an except block:

    import errlog
    try:
        ...
    except Exception as e:
        errlog.warn("backup: s3 sync failed", e)

Keep it OUT of tight per-iteration loops (e.g. per-line JSON parsing) —
those should stay quiet to avoid flooding the log.
"""
import logging
import os

DATA_DIR = os.environ.get('COORTX_DATA_DIR', os.path.expanduser('~/.coortx'))

_LOG_DIR = os.path.join(DATA_DIR, 'logs')
_LOG_FILE = os.path.join(DATA_DIR, 'logs', 'errors.log')


def _build_logger():
    logger = logging.getLogger("coortx")
    if logger.handlers:  # already configured in this process
        return logger
    try:
        os.makedirs(_LOG_DIR, exist_ok=True)
        handler = logging.FileHandler(_LOG_FILE)
    except OSError:
        handler = logging.StreamHandler()  # fall back to stderr if FS unwritable
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    logger.propagate = False
    return logger


_logger = _build_logger()


def warn(context, exc=None):
    """Record a swallowed error with context. Call from inside an except block.

    `context` is a short "module: what failed" string; `exc` is the caught
    exception (optional). Never raises — logging must not become a new
    failure mode.
    """
    try:
        if exc is None:
            _logger.warning(context)
        else:
            _logger.warning("%s — %s: %s", context, type(exc).__name__, exc)
    except Exception:
        pass  # logging itself must never crash the caller
