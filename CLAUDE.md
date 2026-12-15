# CLAUDE.md

duotape: a start-anytime local meeting recorder (see README.md; its "How it works" section is the design).

## Commands

- Tests: `uv run --offline --no-project --python /usr/bin/python3 --with pytest pytest -q`
- Lint: `ruff check src tests packaging typings && ruff format --check src tests packaging typings`,
  `uv run --offline --no-project --python /usr/bin/python3 --with pytest pyright` (Pyright 1.1.414, as CI pins it),
  `shellcheck src/duotape/data/*.sh .github/scripts/*.sh packaging/deb/postinst packaging/deb/prerm` and
  `uvx zizmor --offline .github/workflows/` (CI pins zizmor's version)
- Hooks: `pre-commit run --all-files` (all local hooks; nothing is downloaded)
- Run from the checkout: `bin/duotape …` (system `/usr/bin/python3`; `src/` is put on the path by the launcher)
- The OBS control script's tests (`tests/lua/`) need `luajit` and skip without it; CI runs them on every distribution
- Packages: `bash .github/scripts/build-distributions.sh` writes the sdist, the wheel and the `.deb` to `dist/`; a tag
  `v<version>` publishes them (`.github/workflows/release.yml`), so never push one without being asked. The AUR
  package (`packaging/aur/`) is pushed to the AUR by hand, never by an agent

## Rules

- No PyPI runtime dependencies. PyGObject (`gi`) is imported only inside `notifications.load_libnotify`, `tray.py`,
  `obs_tray_window.GioTrayMenuBus`, `session_bus.load_gio` (which `session_control.py`, `session_bus_checks.py`,
  `file_manager.py`, `file_opener.py` and `unit_watch.py` use; `button_notice.py` uses it and
  `notifications.load_libnotify`) and
  `session_runtime.run_main_loop`/`sleep_serving_events`/`production_dependencies` and
  `resident_runtime.run_resident` (both listen for stop signals through `glib_signals.load_glib_unix`), so the rest
  runs and tests without it.
  `tests/test_imports_without_gi.py` holds every other module to that. D-Bus names shared with `tray.py` live in
  `tray_protocol.py`, which imports nothing.
- Every side effect of the supervisor goes through `SessionDependencies`; tests use the fakes in `tests/fakes.py`.
- Privacy is a requirement, not a feature: owner-only files and folders, `umask 077`, no network sockets, nothing
  uploaded. OBS is controlled through files in `$XDG_RUNTIME_DIR/duotape/obs/`, never obs-websocket.
- Never SIGKILL OBS (it starts in Safe Mode next time, which disables the control script).
- The only desktop-specific code is `src/duotape/data/gnome-shortcut.sh`.
- Test fixtures are sanitized `pw-dump` snapshots: replace every MAC with `AA:BB:CC:DD:EE:FF`.
- Red (`#e01b24`) means the room is being recorded; nothing else is red.
- A change a user would notice gets a line under `## [Unreleased]` in CHANGELOG.md, whose sections are the release
  notes.
