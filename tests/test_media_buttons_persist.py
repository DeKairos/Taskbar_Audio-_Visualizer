"""Transport buttons must stay on the song card across track and settings changes.

Regression: on the native taskbar surface, any Settings or tray change re-enabled
widget controls that this window never creates, so the card stopped painting its
buttons and they never came back until the app restarted.
"""
import os
import sys
from copy import deepcopy
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pytest
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication

import visualizer_window
from config_manager import DEFAULTS, normalize_config
from ui.native_taskbar import TaskbarVisualizerWindow


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


class OffscreenNativeCard(visualizer_window.VisualizerWindow):
    # Same capability as the shipped native taskbar window, without the Win32 surface.
    _supports_widget_controls = TaskbarVisualizerWindow._supports_widget_controls


@pytest.fixture
def card(app, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(visualizer_window.time, "monotonic", lambda: clock[0])
    vis = OffscreenNativeCard(normalize_config(deepcopy(DEFAULTS)))
    vis.timer.stop()
    vis.resize(560, 41)
    info = SimpleNamespace(title="", artist="", album="", changed=False,
                           cover_bytes=None, accent_rgb=None, source_app_id="player")
    vis.media_monitor = SimpleNamespace(info=info, is_playing=True)

    def show_track(title):
        clock[0] += 60  # previous card has fully faded
        info.title, info.changed = title, True
        vis._update_media_overlay_state()
        image = QImage(560, 41, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(0)
        vis.render(image)
        return sorted(vis._media_button_rects)

    yield vis, show_track
    vis.close()


def test_native_window_does_not_use_widget_controls():
    assert TaskbarVisualizerWindow._supports_widget_controls is False


def test_buttons_shown_for_every_track(card):
    _, show_track = card
    for title in ("Song one", "Song two", "Song three"):
        assert show_track(title) == ["next", "play", "prev"], title


def test_buttons_survive_a_settings_change(card):
    vis, show_track = card
    assert show_track("Song one") == ["next", "play", "prev"]

    vis.apply_config(vis.cfg)  # what every Settings and tray change does

    assert vis._use_widget_buttons is False
    assert show_track("Song two") == ["next", "play", "prev"]
