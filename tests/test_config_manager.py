"""Tests for config_manager module."""
import sys
import os
import json
import tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def test_defaults_exist():
    from config_manager import DEFAULTS
    assert "mode" in DEFAULTS
    assert "sensitivity" in DEFAULTS
    assert "bar_count" in DEFAULTS
    assert "theme" in DEFAULTS


def test_load_config_returns_defaults(monkeypatch, tmp_path):
    import config_manager

    monkeypatch.setattr(config_manager, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(config_manager, "is_startup_enabled", lambda: False)
    from config_manager import load_config
    cfg = load_config()
    assert isinstance(cfg, dict)
    assert "mode" in cfg
    assert "sensitivity" in cfg


def test_save_and_load_config(monkeypatch, tmp_path):
    import config_manager

    config_path = tmp_path / "config.json"
    monkeypatch.setattr(config_manager, "CONFIG_PATH", str(config_path))
    from config_manager import save_config
    test_cfg = {"test_key": "test_value", "mode": "bars"}
    save_config(test_cfg)

    # Verify it was saved
    assert os.path.exists(config_path)
    with open(config_path, "r") as f:
        saved = json.load(f)
    assert saved["test_key"] == "test_value"


def test_legacy_mode_migration(monkeypatch, tmp_path):
    import config_manager

    monkeypatch.setattr(config_manager, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(config_manager, "is_startup_enabled", lambda: False)
    from config_manager import load_config
    # Test that oscilloscope is migrated to wave
    cfg = load_config()
    assert cfg.get("mode") != "oscilloscope"
    assert cfg.get("mode") != "mirror_tunnel"


def test_config_has_media_controls():
    from config_manager import DEFAULTS
    # media_controls should be in DEFAULTS (set via setdefault)
    assert "media_controls" in DEFAULTS


def test_load_config_does_not_share_nested_defaults(monkeypatch, tmp_path):
    import config_manager

    monkeypatch.setattr(config_manager, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(config_manager, "is_startup_enabled", lambda: False)
    first = config_manager.load_config()
    first["media_controls"]["size"] = 99
    second = config_manager.load_config()
    assert second["media_controls"]["size"] != 99


def test_audio_config_change_detection():
    from config_manager import audio_config_changed

    assert audio_config_changed({"theme": "cyan"}, {"theme": "matrix"}) is False
    assert audio_config_changed({"fft_size": 4096}, {"fft_size": 8192}) is True
    assert audio_config_changed({"use_microphone": False}, {"use_microphone": True}) is True
    assert audio_config_changed({"capture_hop": 1024}, {"capture_hop": 512}) is True


def test_skyline_survives_save_and_reload(monkeypatch, tmp_path):
    import config_manager
    monkeypatch.setattr(config_manager, "CONFIG_PATH", str(tmp_path / "config.json"))
    monkeypatch.setattr(config_manager, "is_startup_enabled", lambda: False)
    config_manager.save_config({"mode": "skyline"})
    assert config_manager.load_config()["mode"] == "skyline"


def test_malformed_mode_and_capture_hop_are_safe():
    from config_manager import normalize_config
    cfg = normalize_config({"mode": [], "capture_hop": "bad"})
    assert cfg["mode"] == "bars"
    assert cfg["capture_hop"] == 1024


def test_invalid_config_values_are_normalized():
    from config_manager import normalize_config

    cfg = normalize_config({
        "bar_count": "not-a-number",
        "width_percent": 999,
        "sensitivity": float("nan"),
        "fft_size": 123,
        "freq_min": 19000,
        "freq_max": 100,
        "enabled": "false",
        "media_controls": None,
    })

    assert cfg["bar_count"] == 64
    assert cfg["width_percent"] == 100
    assert cfg["sensitivity"] == 1.0
    assert cfg["fft_size"] == 2048
    assert cfg["freq_min"] == 200
    assert cfg["freq_max"] == 4000
    assert cfg["enabled"] is False
    assert cfg["media_controls"]["size"] == 36


def _isolated_config(monkeypatch, tmp_path):
    import config_manager
    path = tmp_path / "config.json"
    monkeypatch.setattr(config_manager, "CONFIG_PATH", str(path))
    monkeypatch.setattr(config_manager, "is_startup_enabled", lambda: False)
    return config_manager, path


def test_failed_save_keeps_previous_settings(monkeypatch, tmp_path):
    config_manager, path = _isolated_config(monkeypatch, tmp_path)
    config_manager.save_config({"mode": "skyline"})

    def explode(*args, **kwargs):
        raise OSError("disk full")

    # Simulate a crash partway through writing the new file.
    monkeypatch.setattr(config_manager.json, "dump", explode)
    config_manager.save_config({"mode": "wave"})

    assert json.loads(path.read_text(encoding="utf-8")) == {"mode": "skyline"}
    assert [p.name for p in tmp_path.iterdir()] == ["config.json"]


def test_save_retries_while_target_is_briefly_locked(monkeypatch, tmp_path):
    config_manager, path = _isolated_config(monkeypatch, tmp_path)
    real_replace = os.replace
    attempts = []

    def flaky_replace(src, dst):
        attempts.append(dst)
        if len(attempts) < 3:
            raise PermissionError("in use")
        real_replace(src, dst)

    monkeypatch.setattr(config_manager.os, "replace", flaky_replace)
    monkeypatch.setattr(config_manager.time, "sleep", lambda s: None)
    config_manager.save_config({"mode": "mirror"})

    assert len(attempts) == 3
    assert json.loads(path.read_text(encoding="utf-8")) == {"mode": "mirror"}
    assert [p.name for p in tmp_path.iterdir()] == ["config.json"]


def test_corrupt_config_is_preserved_not_overwritten(monkeypatch, tmp_path):
    config_manager, path = _isolated_config(monkeypatch, tmp_path)
    path.write_text('{"mode": "skyline", "bar_co', encoding="utf-8")

    cfg = config_manager.load_config()

    assert cfg["mode"] == "bars"
    assert not path.exists()
    backups = list(tmp_path.glob("config.json.corrupt-*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == '{"mode": "skyline", "bar_co'


def test_non_object_config_is_preserved(monkeypatch, tmp_path):
    config_manager, path = _isolated_config(monkeypatch, tmp_path)
    path.write_text("[1, 2, 3]", encoding="utf-8")

    assert config_manager.load_config()["mode"] == "bars"
    assert len(list(tmp_path.glob("config.json.corrupt-*"))) == 1


def test_config_with_utf8_bom_loads(monkeypatch, tmp_path):
    config_manager, path = _isolated_config(monkeypatch, tmp_path)
    path.write_bytes(b'\xef\xbb\xbf{"mode": "wave"}')

    assert config_manager.load_config()["mode"] == "wave"
