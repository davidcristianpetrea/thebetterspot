import linecache
import logging
import os
import platform
import subprocess
import sys
import tracemalloc
from functools import wraps
from logging.handlers import RotatingFileHandler
from threading import Lock
from .otsconfig import config


class WakeLockManager:
    """Prevent the system from sleeping while TheBetterSpot is actively working.

    Uses ``caffeinate -i`` on macOS (built-in, no extra deps).
    On other platforms it is a silent no-op.

    Multiple callers can call acquire()/release() independently — the
    underlying process stays alive as long as the reference count > 0.
    """

    def __init__(self):
        self._lock = Lock()
        self._ref_count = 0
        self._proc = None
        self._supported = platform.system() == "Darwin"

    def acquire(self):
        """Increment refcount; start caffeinate if not already running."""
        if not self._supported:
            return
        with self._lock:
            self._ref_count += 1
            if self._ref_count == 1:
                try:
                    self._proc = subprocess.Popen(
                        ["/usr/bin/caffeinate", "-i"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except Exception:
                    self._proc = None

    def release(self):
        """Decrement refcount; stop caffeinate when count reaches 0."""
        if not self._supported:
            return
        with self._lock:
            self._ref_count = max(0, self._ref_count - 1)
            if self._ref_count == 0 and self._proc is not None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=2)
                except Exception:
                    pass
                finally:
                    self._proc = None

    def release_all(self):
        """Force-release regardless of refcount (call on app exit)."""
        if not self._supported:
            return
        with self._lock:
            self._ref_count = 0
            if self._proc is not None:
                try:
                    self._proc.terminate()
                    self._proc.wait(timeout=2)
                except Exception:
                    pass
                finally:
                    self._proc = None


# Shared singleton used by all workers
wake_lock = WakeLockManager()

log_formatter = logging.Formatter(
    '[%(asctime)s :: %(name)s :: %(filename)s:%(lineno)s:%(funcName)s() :: %(levelname)s] -> %(message)s'
)
log_handler = RotatingFileHandler(
    config.get("_log_file"),
    mode='a',
    maxBytes=(5 * 1024 * 1024),
    backupCount=2,
    encoding='utf-8',
    delay=0
)
stdout_handler = logging.StreamHandler(sys.stdout)
log_handler.setFormatter(log_formatter)
stdout_handler.setFormatter(log_formatter)

account_pool = []
temp_download_path = []
parsing = {}
pending = {}
download_queue = {}
parsing_lock = Lock()
pending_lock = Lock()
download_queue_lock = Lock()

init_tray = False


def set_init_tray(value):
    global init_tray
    init_tray = value


def get_init_tray():
    return init_tray


loglevel = int(os.environ.get("LOG_LEVEL", 20))


def get_logger(name):
    logger = logging.getLogger(name)
    if not logger.handlers:
        logger.addHandler(log_handler)
        logger.addHandler(stdout_handler)
    logger.setLevel(loglevel)
    logger.propagate = False
    return logger


logger_ = get_logger("runtimedata")


def handle_exception(exc_type, exc_value, exc_traceback):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    logger_.critical("Uncaught exception", exc_info=(exc_type, exc_value, exc_traceback))


sys.excepthook = handle_exception


def log_function_memory(wrap_func):
    tracemalloc.start()
    top_limit = 10

    def display_top(snapshot, snapshot_log_prefix, key_type='lineno'):
        snapshot = snapshot.filter_traces((
            tracemalloc.Filter(False, "<frozen importlib._bootstrap>"),
            tracemalloc.Filter(False, "<unknown>"),
        ))
        top_stats = snapshot.statistics(key_type)

        logger_.debug(f"{snapshot_log_prefix} Top {top_limit} lines")
        for index, stat in enumerate(top_stats[:top_limit], 1):
            frame = stat.traceback[0]
            logger_.debug("#%s: %s:%s: %.1f KiB"
                % (index, frame.filename, frame.lineno, stat.size / 1024))
            line = linecache.getline(frame.filename, frame.lineno).strip()
            if line:
                logger_.debug(f"{snapshot_log_prefix} -- {line}")

        other = top_stats[top_limit:]
        if other:
            size = sum(stat.size for stat in other)
            logger_.debug("%s other: %.1f KiB" % (len(other), size / 1024))
        total = sum(stat.size for stat in top_stats)
        logger_.debug("Total allocated size: %.1f KiB" % (total / 1024))

    @wraps(wrap_func)
    def snapshot_function_call(*args, **kwargs):
        prefix = f"{wrap_func.__name__}: "
        before_func = tracemalloc.take_snapshot()
        logger_.debug(f"Snapshotting before {wrap_func.__name__} call")
        ret_val = wrap_func(*args, **kwargs)
        display_top(before_func, prefix)
        logger_.debug(f"Snapshotting after {wrap_func.__name__} call")
        after_func = tracemalloc.take_snapshot()
        display_top(after_func, prefix)
        top_stats = after_func.compare_to(before_func, 'lineno')
        logger_.debug(f"{prefix} Top {top_limit} differences")
        for stat in top_stats[:10]:
            logger_.debug(f"{prefix}{stat}")
        return ret_val
    return snapshot_function_call
