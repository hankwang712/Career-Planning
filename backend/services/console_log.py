"""In-memory ring buffer capturing clean backend business & request logs for the global terminal drawer."""
from collections import deque
import logging
from threading import Lock
import time
import warnings

_LOCK = Lock()
_SEQ = 0
_RING = deque(maxlen=300)


def append_log(level, text):
    global _SEQ
    clean = str(text or "").strip()
    if not clean:
        return
    if len(clean) > 2000:
        clean = clean[:2000] + " …(已截断)"
    with _LOCK:
        _SEQ += 1
        _RING.append({
            "seq": _SEQ,
            "time": time.strftime("%H:%M:%S"),
            "level": str(level or "INFO").upper()[:5].strip(),
            "text": clean,
        })


def read_logs(after_seq=0, limit=150):
    with _LOCK:
        items = [entry for entry in _RING if entry["seq"] > after_seq]
        return items[-max(1, min(300, int(limit or 150))):]


def clear_logs():
    with _LOCK:
        _RING.clear()


class _RingLogHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            append_log(record.levelname, msg)
        except Exception:
            pass


_HANDLER_INSTALLED = False


_NOISY_LOGGERS = (
    ("httpx", logging.WARNING),
    ("httpcore", logging.WARNING),
    ("openai", logging.WARNING),
    ("urllib3", logging.WARNING),
    ("trafilatura", logging.ERROR),
    ("htmldate", logging.ERROR),
    ("courlan", logging.ERROR),
    ("PIL", logging.WARNING),
    ("fontTools", logging.WARNING),
)


class _NoiseFilter(logging.Filter):
    """Drop low-value third-party INFO/WARNING chatter on root handlers even if logger levels are reset."""

    def filter(self, record):
        name = record.name or ""
        if name.startswith(("httpx", "httpcore", "openai", "urllib3", "PIL", "fontTools")):
            return record.levelno >= logging.WARNING
        if name.startswith(("trafilatura", "htmldate", "courlan")):
            return record.levelno >= logging.ERROR
        return True


_NOISE_FILTER = _NoiseFilter()


def silence_noisy_loggers():
    """Suppress high-volume third-party HTTP/HTML extraction chatter so business logs and errors stand out."""
    warnings.filterwarnings("ignore", message="Palette images with Transparency", category=UserWarning)
    for name, level in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(level)
    root = logging.getLogger()
    for existing in root.handlers:
        if _NOISE_FILTER not in existing.filters:
            existing.addFilter(_NOISE_FILTER)


def install_logging_handler():
    global _HANDLER_INSTALLED
    silence_noisy_loggers()
    if _HANDLER_INSTALLED:
        return
    handler = _RingLogHandler()
    handler.setLevel(logging.INFO)
    handler.addFilter(_NOISE_FILTER)
    handler.setFormatter(logging.Formatter("%(name)s · %(message)s"))
    logging.getLogger().addHandler(handler)
    _HANDLER_INSTALLED = True
