"""
app_logging.py - Log files, crash capture and Qt message routing.

The packaged app has no console, so anything written to stdout/stderr is lost.
Everything goes to a rotating log in %LOCALAPPDATA%\\AudioVisualizer\\logs instead:

- app.log    normal application log (rotates at 1 MB, 3 backups kept)
- crash.log  native crash tracebacks written by faulthandler
"""
from __future__ import annotations

import faulthandler
import logging
import logging.handlers
import os
import platform
import sys
import threading
import time
import traceback
from pathlib import Path

LOG_FORMAT = "%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"
LOG_MAX_BYTES = 1_000_000
LOG_BACKUPS = 3
# Identical unhandled errors (e.g. one raised on every 16 ms frame) are logged in
# full once, then summarized at most this often.
REPEAT_SUMMARY_SECONDS = 60.0
# Benign Qt platform noise that would otherwise fill the log every frame.
QT_NOISE = ("UpdateLayeredWindowIndirect failed",)

logger = logging.getLogger("app")

_file_handler: logging.Handler | None = None
_crash_file = None
_repeats: dict[tuple, list] = {}
_repeats_lock = threading.Lock()
_logged_once: set[str] = set()


def log_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return Path(base) / "AudioVisualizer" / "logs"


def setup_logging(directory: Path | None = None) -> Path | None:
    """Configure file logging and crash hooks. Safe to call more than once.

    Returns the log directory, or None if it could not be created (logging then
    falls back to stderr when one exists, and the app keeps running).
    """
    global _file_handler, _crash_file
    root = logging.getLogger()
    level_name = os.environ.get("AUDIO_VISUALIZER_LOG_LEVEL", "INFO").upper()
    root.setLevel(getattr(logging, level_name, logging.INFO))
    formatter = logging.Formatter(LOG_FORMAT)

    directory = Path(directory) if directory else log_dir()
    result = None
    if _file_handler is None:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            _file_handler = logging.handlers.RotatingFileHandler(
                directory / "app.log", maxBytes=LOG_MAX_BYTES,
                backupCount=LOG_BACKUPS, encoding="utf-8", delay=True,
            )
            _file_handler.setFormatter(formatter)
            root.addHandler(_file_handler)
            result = directory
        except OSError:
            _file_handler = None
    else:
        result = directory

    # Development runs keep console output; windowed builds have sys.stderr = None.
    if sys.stderr is not None and not any(
        getattr(h, "_audio_visualizer_console", False) for h in root.handlers
    ):
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(formatter)
        console._audio_visualizer_console = True
        root.addHandler(console)

    if _crash_file is None and result is not None:
        try:
            _crash_file = open(result / "crash.log", "a", encoding="utf-8")
            faulthandler.enable(file=_crash_file, all_threads=True)
        except (OSError, RuntimeError):
            _crash_file = None

    sys.excepthook = _handle_uncaught
    threading.excepthook = _handle_thread_exception
    return result


def log_startup_banner(version: str):
    logger.info(
        "Audio Visualizer %s starting (python %s, %s, frozen=%s, pid=%s)",
        version, platform.python_version(), platform.platform(),
        bool(getattr(sys, "frozen", False)), os.getpid(),
    )


def _should_log_repeat(exc_type, tb) -> tuple[bool, int]:
    """Return (log_full_traceback, repeats_since_last_summary) for this error site."""
    frames = traceback.extract_tb(tb)
    site = (frames[-1].filename, frames[-1].lineno) if frames else ("?", 0)
    key = (getattr(exc_type, "__name__", str(exc_type)),) + site
    now = time.monotonic()
    with _repeats_lock:
        entry = _repeats.get(key)
        if entry is None:
            _repeats[key] = [now, 0]
            return True, 0
        entry[1] += 1
        if now - entry[0] >= REPEAT_SUMMARY_SECONDS:
            count, entry[0], entry[1] = entry[1], now, 0
            return False, count
        return False, 0


def _handle_uncaught(exc_type, exc, tb):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, tb)
        return
    # PyQt routes exceptions raised in slots and event handlers here. Logging
    # them (instead of PyQt's default abort) keeps the visualizer running.
    full, repeats = _should_log_repeat(exc_type, tb)
    if full:
        logger.critical("Unhandled exception", exc_info=(exc_type, exc, tb))
    elif repeats:
        logger.error("Unhandled %s repeated %d more times: %s", exc_type.__name__, repeats, exc)


def _handle_thread_exception(args):
    if args.exc_type is SystemExit:
        return
    thread = args.thread.name if args.thread else "?"
    full, repeats = _should_log_repeat(args.exc_type, args.exc_traceback)
    if full:
        logger.critical("Unhandled exception in thread %s", thread,
                        exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
    elif repeats:
        logger.error("Unhandled %s in thread %s repeated %d more times",
                     args.exc_type.__name__, thread, repeats)


def log_once(log: logging.Logger, message: str):
    """Log the current exception with its traceback the first time `message` is seen.

    For best-effort handlers on hot paths (painting, mouse moves) where a
    persistent failure would otherwise write a traceback on every frame.
    Call it only from inside an `except` block. It never raises.
    """
    try:
        if message in _logged_once:
            return
        _logged_once.add(message)
        log.warning("%s (further occurrences not logged)", message, exc_info=True)
    except Exception:
        pass


def install_qt_message_handler():
    """Send Qt's own warnings to the log instead of an invisible stderr."""
    from PyQt6.QtCore import QtMsgType, qInstallMessageHandler

    qt_logger = logging.getLogger("qt")
    levels = {
        QtMsgType.QtDebugMsg: logging.DEBUG,
        QtMsgType.QtInfoMsg: logging.INFO,
        QtMsgType.QtWarningMsg: logging.WARNING,
        QtMsgType.QtCriticalMsg: logging.ERROR,
        QtMsgType.QtFatalMsg: logging.CRITICAL,
    }

    def handler(msg_type, context, message):
        try:
            if any(noise in message for noise in QT_NOISE):
                return
            qt_logger.log(levels.get(msg_type, logging.WARNING), "%s", message)
        except Exception:
            pass

    qInstallMessageHandler(handler)
    return handler


def open_log_folder() -> bool:
    directory = log_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        os.startfile(directory)  # type: ignore[attr-defined]  # Windows only
        return True
    except OSError:
        logger.exception("Could not open log folder %s", directory)
        return False
