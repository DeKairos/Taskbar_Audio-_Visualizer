# Changelog

## 1.4.4 — 2026-11-28

### Fixed

- Keep the previous, play/pause and next buttons on the song card after changing
  a setting. Any Settings or tray change used to hide them until the app was
  restarted.

### Added

- Write a log to `%LOCALAPPDATA%\AudioVisualizer\logs`: `app.log` for normal
  operation (rotated at 1 MB, three backups kept) and `crash.log` for native
  crashes. Errors that repeat every frame are recorded once, then summarized.
- Add **Open logs folder** to the tray menu, and explain in Troubleshooting
  which files to attach to a bug report.
- Set `AUDIO_VISUALIZER_LOG_LEVEL=DEBUG` before launching for more detailed logs.

### Changed

- Save settings atomically, so a crash or power loss during a save keeps the
  previous settings instead of leaving a truncated file.
- Keep an unreadable settings file as `.audio_visualizer.json.corrupt-<time>`
  and log why, instead of silently resetting to defaults.
- Log unexpected errors in event handlers and keep running, instead of closing
  the app.
- Shrink the download by removing unused components: the installer drops from
  55 MB to 44 MB, and the installed app from about 212 MB to 167 MB.

### Development

- Pin every dependency to an exact version and add `requirements-dev.txt`.
- Run CI on Python 3.10, the version releases ship with, using a shared
  `.python-version`.
- Remove 13 unused modules and three unused packages (`pycaw`, `pywin32`,
  `PyQt-Fluent-Widgets`).

## 1.4.3 — 2026-10-17

- Render the visualizer through a native taskbar surface with off-screen Qt
  painting, replacing the Qt reparenting approach associated with freezing.
- Preserve the configured number and positions of bars across adaptive quality
  changes, fixing the apparent flickering between different bar densities.
- Remove duplicate widget repaints and repeated unchanged native placement calls.
- Keep compact transport controls inside the card, right-aligned beside metadata,
  with DPI-aware native click handling and matching hit targets.
- Send playback commands directly to the displayed Windows media session on a
  background queue, removing the need to focus the taskbar first.
- Recreate the native surface when Explorer replaces the taskbar.
- Retain verified update downloads, exclusive update-helper locking, unique retry
  backups, and rollback support from the previous release.
