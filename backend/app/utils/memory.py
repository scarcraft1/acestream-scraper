"""Give memory back to the system after a large one-off job.

CPython keeps freed objects in its own pools and glibc keeps freed heap pages
in its arenas, so after parsing a big XMLTV file the process stays at its peak
size for the rest of its life. On a small box without swap that peak is what
the next video player start has to fit beside.
"""
import ctypes
import ctypes.util
import gc
import logging

logger = logging.getLogger(__name__)

_malloc_trim = None
_looked_up = False


def _trim_function():
    global _malloc_trim, _looked_up
    if not _looked_up:
        _looked_up = True
        name = ctypes.util.find_library("c")
        if name:
            try:
                _malloc_trim = ctypes.CDLL(name).malloc_trim
                _malloc_trim.argtypes = [ctypes.c_size_t]
                _malloc_trim.restype = ctypes.c_int
            except (OSError, AttributeError):
                # Not glibc (musl, macOS): nothing to trim.
                _malloc_trim = None
    return _malloc_trim


def release_memory(reason: str) -> None:
    """Collect garbage and ask glibc to return free heap pages. Never raises."""
    try:
        gc.collect()
        trim = _trim_function()
        if trim is not None:
            trim(0)
        logger.debug("Released memory after %s", reason)
    except Exception as exc:  # pragma: no cover - best effort only
        logger.debug("Could not release memory after %s: %s", reason, exc)
