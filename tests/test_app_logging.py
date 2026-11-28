"""Tests for app_logging: log files, crash hooks and Qt message routing."""
import faulthandler
import logging
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import app_logging


@pytest.fixture
def isolated_logging(tmp_path, monkeypatch):
    """Run setup_logging against tmp_path and undo every global it touches."""
    root = logging.getLogger()
    saved_handlers, saved_level = list(root.handlers), root.level
    saved_hooks = (sys.excepthook, threading.excepthook)
    monkeypatch.setattr(app_logging, "_file_handler", None)
    monkeypatch.setattr(app_logging, "_crash_file", None)
    monkeypatch.setattr(app_logging, "_repeats", {})
    monkeypatch.setattr(app_logging, "_logged_once", set())
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    yield tmp_path
    faulthandler.disable()
    for handler in root.handlers:
        if handler not in saved_handlers:
            handler.close()
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)
    sys.excepthook, threading.excepthook = saved_hooks
    if app_logging._crash_file:
        app_logging._crash_file.close()


def _log_text(directory):
    for handler in logging.getLogger().handlers:
        handler.flush()
    return (directory / "app.log").read_text(encoding="utf-8")


def test_setup_writes_to_localappdata_log(isolated_logging):
    directory = app_logging.setup_logging()

    assert directory == isolated_logging / "AudioVisualizer" / "logs"
    logging.getLogger("audio_capture").warning("device lost")
    text = _log_text(directory)
    assert "WARNING" in text and "audio_capture: device lost" in text
    assert (directory / "crash.log").exists()
    assert faulthandler.is_enabled()


def test_setup_is_idempotent(isolated_logging):
    directory = app_logging.setup_logging()
    count = len(logging.getLogger().handlers)
    app_logging.setup_logging()

    assert len(logging.getLogger().handlers) == count
    logging.getLogger("x").warning("once")
    assert _log_text(directory).count("once") == 1


def test_log_level_can_be_raised_by_environment(isolated_logging, monkeypatch):
    monkeypatch.setenv("AUDIO_VISUALIZER_LOG_LEVEL", "DEBUG")
    directory = app_logging.setup_logging()
    logging.getLogger("monitor").debug("final position")

    assert "final position" in _log_text(directory)


def _raise_in_paint():
    raise ValueError("bad frame")


def test_uncaught_exception_logged_once_then_summarized(isolated_logging, monkeypatch):
    directory = app_logging.setup_logging()
    clock = [100.0]
    monkeypatch.setattr(app_logging.time, "monotonic", lambda: clock[0])

    for _ in range(50):  # e.g. the same error raised on every animation frame
        try:
            _raise_in_paint()
        except ValueError:
            sys.excepthook(*sys.exc_info())

    text = _log_text(directory)
    assert text.count("Traceback") == 1
    assert "_raise_in_paint" in text and "ValueError: bad frame" in text

    clock[0] += app_logging.REPEAT_SUMMARY_SECONDS
    try:
        _raise_in_paint()
    except ValueError:
        sys.excepthook(*sys.exc_info())

    assert "repeated 50 more times" in _log_text(directory)
    assert _log_text(directory).count("Traceback") == 1


def test_thread_exception_is_logged(isolated_logging):
    directory = app_logging.setup_logging()

    def worker():
        raise RuntimeError("capture died")

    thread = threading.Thread(target=worker, name="AudioCapture")
    thread.start()
    thread.join()

    text = _log_text(directory)
    assert "Unhandled exception in thread AudioCapture" in text
    assert "RuntimeError: capture died" in text


def test_log_once_writes_traceback_only_first_time(isolated_logging):
    directory = app_logging.setup_logging()
    log = logging.getLogger("visualizer_window")

    for _ in range(3):
        try:
            raise OSError("SetWindowLong failed")
        except OSError:
            app_logging.log_once(log, "Ignored error in visualizer_window._disable_click_through")

    text = _log_text(directory)
    assert text.count("Ignored error in visualizer_window._disable_click_through") == 1
    assert "OSError: SetWindowLong failed" in text


def test_qt_messages_are_logged_and_noise_dropped(isolated_logging, monkeypatch):
    from PyQt6 import QtCore

    installed = []
    monkeypatch.setattr(QtCore, "qInstallMessageHandler", installed.append)
    directory = app_logging.setup_logging()
    handler = app_logging.install_qt_message_handler()

    assert installed == [handler]
    handler(QtCore.QtMsgType.QtWarningMsg, None, "QPainter::end: Painter not active")
    handler(QtCore.QtMsgType.QtWarningMsg, None, "UpdateLayeredWindowIndirect failed for ptDst")

    text = _log_text(directory)
    assert "qt: QPainter::end: Painter not active" in text
    assert "UpdateLayeredWindowIndirect" not in text


def test_unwritable_log_directory_does_not_stop_startup(isolated_logging, tmp_path):
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file in the way", encoding="utf-8")

    assert app_logging.setup_logging(blocker / "logs") is None
    logging.getLogger("x").warning("still fine")  # must not raise
