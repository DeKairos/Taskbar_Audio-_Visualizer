"""
tray_manager.py — System tray icon with controls for the visualizer.
"""
import logging
import os
import time
import json
from pathlib import Path
import threading
from copy import deepcopy
from PyQt6.QtWidgets import QSystemTrayIcon, QMenu, QMessageBox, QApplication, QProgressDialog
from PyQt6.QtGui import QIcon, QPixmap, QColor, QAction
from PyQt6.QtCore import QTimer, Qt, QObject, pyqtSignal
from config_manager import save_config, set_startup, audio_config_changed
from color_themes import THEME_NAMES, THEME_DISPLAY
from update_checker import check_for_updates
from app_resources import get_app_icon
from app_updater import installation_kind, select_update_asset, stage_update, launch_update, load_pending_update, RESULT_PATH
from audio_capture import AudioCaptureThread
from app_logging import open_log_folder

logger = logging.getLogger(__name__)


class _UpdateWorker(QObject):
    completed = pyqtSignal(dict)
    progress = pyqtSignal(object, object)

    def __init__(self, task, parent):
        super().__init__(parent)
        self.task = task
        self.cancel = threading.Event()

    def start(self):
        # A stalled network request must not keep the application alive on exit.
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            result = self.task(self.progress.emit, self.cancel)
        except Exception as exc:
            result = {"ok": False, "error": str(exc)}
        try:
            self.completed.emit(result)
        except RuntimeError:
            pass  # Application has already destroyed its Qt objects.


class TrayManager(QSystemTrayIcon):
    def __init__(self, visualizer_window, audio_thread, config: dict, app_icon=None):
        icon = app_icon

        if icon is None or icon.isNull():
            app = QApplication.instance()
            if app is not None:
                app_window_icon = app.windowIcon()
                if app_window_icon is not None and not app_window_icon.isNull():
                    icon = app_window_icon

        if icon is None or icon.isNull():
            icon = get_app_icon()

        if icon is None or icon.isNull():
            pixmap = QPixmap(32, 32)
            pixmap.fill(QColor(0, 180, 220))
            icon = QIcon(pixmap)

        super().__init__(icon)
        self.vis = visualizer_window
        self.audio_thread = audio_thread
        self.cfg = config
        self._shutting_down = False
        self._check_worker = None
        self._download_worker = None
        self._ready_update = load_pending_update(self.cfg.get("pending_update"))
        if not self._ready_update:
            self.cfg.pop("pending_update", None)
        self._update_process = None
        self._next_update_retry = 0.0
        self._tray_was_available = False

        self.setToolTip("Audio Visualizer")
        self._build_menu()
        self._schedule_auto_update_check()
        self.activated.connect(self._on_tray_activated)
        self.messageClicked.connect(self._on_update_action)
        self._tray_timer = QTimer(self)
        self._tray_timer.timeout.connect(self._ensure_tray_visible)
        self._tray_timer.start(3000)
        QTimer.singleShot(0, self._ensure_tray_visible)
        QTimer.singleShot(1000, self._show_update_outcome)

    def _build_menu(self):
        menu = QMenu()

        # ─── Settings Window ───
        settings_action = QAction("\u2699 Settings...", menu)
        settings_action.triggered.connect(self._open_settings)
        menu.addAction(settings_action)
        # Label follows saved visibility, including the first build after a
        # restart with the visualizer hidden.
        visible = bool(self.cfg.get("enabled", True))
        self.toggle_action = QAction(
            "Hide Visualizer" if visible else "Show Visualizer", menu
        )
        self.toggle_action.triggered.connect(self._toggle_vis)
        menu.addAction(self.toggle_action)

        self.check_updates_action = QAction("Restart to update" if self._ready_update else "Check for updates", menu)
        self.check_updates_action.setEnabled(not (self._check_worker or self._download_worker))
        self.check_updates_action.triggered.connect(self._on_update_action)
        menu.addAction(self.check_updates_action)

        logs_action = QAction("Open logs folder", menu)
        logs_action.triggered.connect(open_log_folder)
        menu.addAction(logs_action)

        menu.addSeparator()

        quit_action = QAction("Quit", menu)
        quit_action.triggered.connect(self._quit)
        menu.addAction(quit_action)

        old_menu = getattr(self, "_menu", None)
        self._menu = menu  # QSystemTrayIcon does not own the menu.
        self.setContextMenu(menu)
        if old_menu:
            old_menu.deleteLater()

    # ─── Actions ────────────────────────────────────────────────────

    def _toggle_vis(self):
        self.cfg["enabled"] = not self.cfg.get("enabled", True)
        self.toggle_action.setText(
            "Show Visualizer" if not self.cfg["enabled"] else "Hide Visualizer"
        )
        if self.cfg["enabled"]:
            self.vis.setWindowOpacity(1.0)
            self.vis._opacity = 1.0
            self.vis.show()
        self._save()

    def _open_settings(self):
        """Open the Fluent Settings window."""
        try:
            from ui.settings_window import SettingsWindow
            if not hasattr(self, "_settings_win") or self._settings_win is None:
                self._settings_snapshot = deepcopy(self.cfg)
                self._settings_win = SettingsWindow(self.cfg)
                self._settings_win.config_changed.connect(self._on_settings_changed)
                self._settings_win.quit_requested.connect(self._quit)
            self._settings_win.show()
            self._settings_win.raise_()
            self._settings_win.activateWindow()
        except Exception as e:
            logger.error(f"Failed to open settings: {e}", exc_info=True)

    def _on_settings_changed(self, cfg: dict):
        """Called when settings window changes config."""
        previous_cfg = self.cfg
        # Settings pages mutate their working dictionary before emitting again.
        # Keep the applied snapshot separate so subsequent audio changes compare correctly.
        snapshot = getattr(self, "_settings_snapshot", previous_cfg)
        changes = {key: deepcopy(value) for key, value in cfg.items()
                   if key not in snapshot or value != snapshot[key]}
        self._settings_snapshot = deepcopy(cfg)
        self.cfg = deepcopy(previous_cfg) | changes
        self.vis.apply_config(self.cfg)
        if audio_config_changed(previous_cfg, self.cfg):
            self._restart_audio_capture()
        self._save()
        # Rebuild tray menu to reflect changes
        self._build_menu()

    def _restart_audio_capture(self):
        """Restart capture so settings that affect FFT input take effect."""
        old_thread = self.audio_thread
        try:
            old_thread.stop()
        except Exception as exc:
            logger.error(f"Failed to stop audio capture: {exc}", exc_info=True)

        new_thread = AudioCaptureThread(self.cfg)
        new_thread.fft_data_ready.connect(self.vis.update_fft)
        new_thread.start()
        self.audio_thread = new_thread

    def _set_mode(self, mode: str):
        self.cfg["mode"] = mode
        self._update_mode_labels()
        self.vis.apply_config(self.cfg)
        self._save()

    def _update_mode_labels(self):
        cur = self.cfg.get("mode", "bars")
        # Keep compatibility with older configs where these names mapped to similar visuals.
        if cur == "oscilloscope":
            cur = "wave"
        elif cur == "mirror_tunnel":
            cur = "mirror"
        # If we built the menu from the registry, update those labels.
        if getattr(self, "_mode_actions", None):
            for mid, action in self._mode_actions.items():
                data = action.data() or (mid, action.text())
                label = data[1] if isinstance(data, (list, tuple)) else str(data)
                action.setText(("◉ " if cur == mid else "○ ") + label)
            return

        # Legacy static labels
        self.bars_action.setText("◉ Bars" if cur == "bars" else "○ Bars")
        self.wave_action.setText("◉ Wave" if cur == "wave" else "○ Wave")
        self.mirror_action.setText("◉ Mirror" if cur == "mirror" else "○ Mirror")
        self.dot_matrix_action.setText("◉ Dot Matrix" if cur == "dot_matrix" else "○ Dot Matrix")

    def _set_sensitivity(self, val: float):
        self.cfg["sensitivity"] = val
        self.vis.apply_config(self.cfg)
        self._build_menu()  # rebuild to update radio indicators
        self._save()

    def _set_theme(self, theme: str):
        self.cfg["theme"] = theme
        self.vis.apply_config(self.cfg)
        self._build_menu()  # rebuild to update radio indicators
        self._save()

    def _set_gradient_mode(self, mode: str):
        self.cfg["gradient_mode"] = mode
        self.vis.apply_config(self.cfg)
        self._build_menu()
        self._save()

    def _toggle_mirror_center_mode(self):
        self.cfg["mirror_center_mode"] = not self.cfg.get("mirror_center_mode", False)
        self.vis.apply_config(self.cfg)
        self._build_menu()
        self._save()

    def _set_mirror_center_gap(self, gap_px: int):
        self.cfg["mirror_center_gap"] = max(0, int(gap_px))
        self.vis.apply_config(self.cfg)
        self._build_menu()
        self._save()

    def _toggle_dynamic_quality(self):
        self.cfg["dynamic_quality"] = not self.cfg.get("dynamic_quality", True)
        self.dynamic_quality_action.setText(
            "✓ Dynamic Quality" if self.cfg["dynamic_quality"] else "  Dynamic Quality"
        )
        self.vis.apply_config(self.cfg)
        self._save()

    def _toggle_peak_caps(self):
        self.cfg["peak_caps_enabled"] = not self.cfg.get("peak_caps_enabled", True)
        self.peak_caps_action.setText(
            "✓ Peak Caps" if self.cfg["peak_caps_enabled"] else "  Peak Caps"
        )
        self.vis.apply_config(self.cfg)
        self._save()

    def _toggle_glow(self):
        self.cfg["glow"] = not self.cfg.get("glow", True)
        self.glow_action.setText(
            "✓ Glow Effect" if self.cfg["glow"] else "  Glow Effect"
        )
        self.vis.apply_config(self.cfg)
        self._save()

    def _toggle_beat(self):
        self.cfg["beat_flash"] = not self.cfg.get("beat_flash", True)
        self.beat_action.setText(
            "✓ Beat Pulse" if self.cfg["beat_flash"] else "  Beat Pulse"
        )
        self.vis.apply_config(self.cfg)
        self._save()

    def _toggle_autohide(self):
        self.cfg["auto_hide"] = not self.cfg.get("auto_hide", True)
        self.autohide_action.setText(
            "✓ Auto-Hide" if self.cfg["auto_hide"] else "  Auto-Hide"
        )
        self.vis.apply_config(self.cfg)
        self._save()

    def _toggle_startup(self):
        self.cfg["startup"] = not self.cfg.get("startup", False)
        set_startup(self.cfg["startup"])
        self.startup_action.setText(
            "✓ Start with Windows" if self.cfg["startup"]
            else "  Start with Windows"
        )
        self._save()

    def _save(self):
        save_config(self.cfg)

    def _ensure_tray_visible(self):
        if self._shutting_down:
            return
        available = self.isSystemTrayAvailable()
        if available and (not self._tray_was_available or not self.isVisible()):
            self.hide()
            if self.icon().pixmap(16, 16).isNull():
                self.setIcon(get_app_icon())
            self.show()
        self._tray_was_available = available

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self._open_settings()

    def _show_update_outcome(self):
        if self._shutting_down or not RESULT_PATH.exists():
            return
        try:
            result = json.loads(RESULT_PATH.read_text(encoding="utf-8-sig"))
            RESULT_PATH.unlink()
        except (OSError, ValueError):
            return
        if not result.get("ok"):
            self._ready_update = None
            self.cfg.pop("pending_update", None)
            self._save()
            self._build_menu()
            message = "The update could not be completed. "
            message += ("Your previous version was restored." if result.get("recovered")
                        else f"Your backup is available at {result.get('backup', '')}.")
            QMessageBox.warning(self.vis, "Update", message + "\n\n" + str(result.get("error", "")))

    def _schedule_auto_update_check(self):
        self._auto_update_timer = QTimer(self)
        self._auto_update_timer.timeout.connect(self._run_silent_startup_update_check)
        self._auto_update_timer.start(60000)
        QTimer.singleShot(5000, self._run_silent_startup_update_check)

    def _run_silent_startup_update_check(self):
        if not self.cfg.get("auto_update_check", True) or self._ready_update:
            return
        now = time.time()
        interval = max(1.0, float(self.cfg.get("update_check_interval_hours", 24))) * 3600
        due = max(float(self.cfg.get("last_update_check_ts", 0)) + interval,
                  float(self.cfg.get("update_defer_until_ts", 0)), self._next_update_retry)
        if now >= due:
            self._check_for_updates(silent_error=True, silent_no_update=True)

    def _on_update_action(self):
        if self._ready_update:
            self._restart_to_update()
        else:
            self._check_for_updates()

    def _get_release_notes_preview(self, notes: str, max_lines: int = 10, max_chars: int = 700) -> str:
        if not notes:
            return ""

        lines = [line.rstrip() for line in str(notes).splitlines() if line.strip()]
        if not lines:
            return ""

        preview = "\n".join(lines[:max_lines]).strip()
        if len(preview) > max_chars:
            preview = preview[:max_chars].rstrip() + "..."
        if len(lines) > max_lines:
            preview += "\n..."
        return preview

    def _is_update_deferred(self) -> bool:
        defer_until = float(self.cfg.get("update_defer_until_ts", 0.0) or 0.0)
        return defer_until > time.time()

    def _is_update_skipped(self, latest_version: str) -> bool:
        skipped = str(self.cfg.get("update_skip_version", "") or "").strip()
        return bool(skipped and latest_version and skipped == latest_version)

    def _defer_update_prompt(self):
        remind_hours = float(self.cfg.get("update_remind_after_hours", 24) or 24)
        remind_hours = max(1.0, remind_hours)
        self.cfg["update_defer_until_ts"] = time.time() + (remind_hours * 3600.0)
        self._save()

    def _skip_update_version(self, latest_version: str):
        self.cfg["update_skip_version"] = str(latest_version or "")
        self.cfg["update_defer_until_ts"] = 0.0
        self._save()

    def _clear_update_hold_state(self):
        self.cfg["update_defer_until_ts"] = 0.0
        self.cfg["update_skip_version"] = ""
        self._save()

    def _download_update(self, asset, kind, version, automatic=False):
        if self._download_worker or self._shutting_down or self._ready_update:
            return
        self._download_progress = QProgressDialog("Downloading update...", "Cancel", 0, 0, self.vis)
        self._download_progress.setWindowTitle("Update")
        self._download_progress.setMinimumDuration(0)
        self._download_progress.setAutoClose(False)
        self._download_progress.setAutoReset(False)
        self._download_progress.setWindowModality(Qt.WindowModality.ApplicationModal)
        self._download_automatic = automatic
        if automatic:
            self._download_progress.setMinimumDuration(2147483647)
        worker = _UpdateWorker(
            lambda progress, cancel: stage_update(asset, kind, version, progress, cancel), self
        )
        self._download_worker = worker
        self._download_progress.canceled.connect(worker.cancel.set)
        worker.progress.connect(self._on_download_progress)
        worker.completed.connect(self._on_download_finished)
        self.check_updates_action.setEnabled(False)
        if not automatic:
            self._download_progress.show()
        worker.start()

    def _on_download_progress(self, downloaded, total):
        if self._shutting_down or self._download_worker.cancel.is_set():
            return
        dialog = self._download_progress
        # Percent range avoids QProgressDialog's signed 32-bit byte limit.
        dialog.setRange(0, 100 if total else 0)
        if total:
            dialog.setValue(min(100, int(downloaded * 100 / total)))
        dialog.setLabelText(f"Downloading update... {downloaded / (1024 * 1024):.1f} MB")

    def _on_download_finished(self, result):
        worker = self._download_worker
        self._download_worker = None
        canceled = worker.cancel.is_set()
        worker.deleteLater()
        if self._shutting_down:
            return
        self._download_progress.close()
        self._download_progress.deleteLater()
        self.check_updates_action.setEnabled(not bool(self._check_worker))
        if canceled or result.get("canceled"):
            return
        if not result.get("ok"):
            if self._download_automatic:
                self.showMessage("Update download failed", "The current app is unchanged. You can retry from the tray menu.")
                return
            QMessageBox.warning(self.vis, "Update", f"Could not download the installer.\n\nReason: {result.get('error')}")
            return
        self._ready_update = result
        self.cfg["pending_update"] = result
        self._save()
        self._build_menu()
        self.showMessage("Update ready", "Restart Audio Visualizer to finish updating.")
        if self._download_automatic:
            return
        msg = QMessageBox(self.vis)
        msg.setWindowTitle("Update ready")
        msg.setText("The update has been downloaded and verified. Restart now to apply it?")
        restart = msg.addButton("Restart to update", QMessageBox.ButtonRole.AcceptRole)
        msg.addButton("Later", QMessageBox.ButtonRole.RejectRole)
        msg.exec()
        if msg.clickedButton() == restart:
            self._restart_to_update()

    def _restart_to_update(self):
        if not self._ready_update or self._update_process or self._shutting_down:
            return
        try:
            self._update_process = launch_update(self._ready_update)
        except Exception as exc:
            QMessageBox.warning(self.vis, "Update", f"Could not start the updater.\n\n{exc}")
            return
        self.check_updates_action.setEnabled(False)
        self._handoff_deadline = time.monotonic() + 15
        self._handoff_timer = QTimer(self)
        self._handoff_timer.timeout.connect(self._poll_update_handoff)
        self._handoff_timer.start(100)

    def _poll_update_handoff(self):
        if (Path(self._ready_update["stage"]) / "ready").exists():
            self._handoff_timer.stop()
            self.cfg.pop("pending_update", None)
            self._clear_update_hold_state()
            self._quit()
        elif self._update_process.poll() is not None or time.monotonic() >= self._handoff_deadline:
            self._handoff_timer.stop()
            # Stop a helper that did not acknowledge the handoff; keep this app running.
            if self._update_process.poll() is None:
                self._update_process.terminate()
            self._update_process = None
            self._ready_update = None
            self.cfg.pop("pending_update", None)
            self._save()
            self._build_menu()
            QMessageBox.warning(self.vis, "Update", "The updater could not start. The current app is still running. You can retry from the tray menu.")

    def _check_for_updates(self, silent_error: bool = False, silent_no_update: bool = False):
        if self._check_worker or self._download_worker or self._shutting_down:
            return
        self._check_options = (silent_error, silent_no_update)
        worker = _UpdateWorker(lambda progress, cancel: check_for_updates(), self)
        self._check_worker = worker
        worker.completed.connect(self._on_update_check_finished)
        self.check_updates_action.setEnabled(False)
        worker.start()

    def _on_update_check_finished(self, result):
        worker = self._check_worker
        self._check_worker = None
        worker.deleteLater()
        if self._shutting_down:
            return
        self.check_updates_action.setEnabled(True)
        if result.get("ok"):
            self.cfg["last_update_check_ts"] = time.time()
            self._save()
        else:
            self._next_update_retry = time.time() + 3600
        silent_error, silent_no_update = self._check_options
        self._handle_update_result(result, silent_error, silent_no_update)

    def _handle_update_result(self, result, silent_error=False, silent_no_update=False):
        is_manual_check = not silent_error and not silent_no_update
        if not result.get("ok", False):
            if silent_error:
                return

            status = str(result.get("status") or "").strip().lower()
            reason = str(result.get("error") or "Unknown error")
            if status == "error-rate-limited":
                body = (
                    "Could not check for updates right now because GitHub rate limits were hit.\n\n"
                    "Please try again in a few minutes, or open the release page manually from the tray menu.\n\n"
                    f"Details: {reason}"
                )
            else:
                body = f"Could not check for updates.\n\nReason: {reason}"

            QMessageBox.warning(
                self.vis,
                "Update Check",
                body,
            )
            return

        current_version = result.get("current_version", "unknown")
        latest_version = result.get("latest_version", "unknown")

        if result.get("update_available", False):
            if not is_manual_check:
                if self._is_update_deferred() or self._is_update_skipped(latest_version):
                    return

            release_name = result.get("release_name", "Latest release")
            release_url = result.get("release_url", "")
            release_notes = result.get("release_notes", "")
            kind = installation_kind()
            asset = select_update_asset(result, kind)
            if not is_manual_check and asset:
                self._download_update(asset, kind, latest_version, automatic=True)
                return
            notes_preview = self._get_release_notes_preview(release_notes)

            dialog_lines = [
                "A new version is available.",
                "",
                f"Current: {current_version}",
                f"Latest: {latest_version}",
                f"Release: {release_name}",
            ]
            if notes_preview:
                dialog_lines.extend(["", "Release notes preview:", notes_preview])
            if not asset:
                dialog_lines.extend(["", "Open the release page to download this update."])

            msg = QMessageBox(self.vis)
            msg.setIcon(QMessageBox.Icon.Information)
            msg.setWindowTitle("Update Available")
            msg.setText("\n".join(dialog_lines))
            install_btn = None
            if asset:
                install_btn = msg.addButton("Download update", QMessageBox.ButtonRole.AcceptRole)
            open_btn = msg.addButton("Open Release Page", QMessageBox.ButtonRole.ActionRole)
            remind_btn = msg.addButton("Remind me later", QMessageBox.ButtonRole.ActionRole)
            skip_btn = msg.addButton("Skip this version", QMessageBox.ButtonRole.ActionRole)
            msg.addButton(QMessageBox.StandardButton.Close)
            msg.exec()

            if install_btn and msg.clickedButton() == install_btn:
                self._download_update(asset, kind, latest_version)
                return

            if msg.clickedButton() == open_btn and release_url:
                import webbrowser

                webbrowser.open(release_url)
                return

            if msg.clickedButton() == remind_btn:
                self._defer_update_prompt()
                return

            if msg.clickedButton() == skip_btn:
                self._skip_update_version(latest_version)
            return

        if silent_no_update:
            return

        QMessageBox.information(
            self.vis,
            "Update Check",
            f"You are up to date.\n\nCurrent version: {current_version}\nLatest available: {latest_version}",
        )

    def _quit(self):
        self.shutdown()
        QApplication.quit()

    def shutdown(self):
        """Stop application workers exactly once before the event loop exits."""
        if self._shutting_down:
            return
        self._shutting_down = True
        for worker in (self._check_worker, self._download_worker):
            if worker:
                worker.cancel.set()
        if self._download_worker:
            self._download_progress.close()
        self._tray_timer.stop()
        self._auto_update_timer.stop()
        if hasattr(self, "_handoff_timer"):
            self._handoff_timer.stop()
        self.vis.timer.stop()
        if self.audio_thread:
            self.audio_thread.stop()
        if self.vis.media_click_watcher:
            self.vis.media_click_watcher.stop()
        if self.vis.media_monitor:
            self.vis.media_monitor.stop()
        self.hide()
        self.vis.close()
