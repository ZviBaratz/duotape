# Changelog

All notable changes to duotape are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html): while the version is 0.x, a minor release may change the
command line or the configuration, and says so here.

## [Unreleased]

### Added

- "Recent recordings" in the tray's menu: the 10 newest meetings, by when each started, each with "Play", "Watch the
  video", "Open the transcript" and "Open folder", as far as those files exist (#4).
- A transcript or a listening copy that a logout, a power-off or a crash cut short is made when the tray app next
  starts, or after the next recording, as after a stop. A listening copy made this way shows no "Saved"; it appears
  under "Recent recordings". A job you stop yourself stays stopped.

### Changed

- Two recordings that end close together are transcribed one after the other, instead of both at once.
- A transcription whose whisper.cpp is still working after four times the length of its audio, and at least 30
  minutes, is stopped and reported as "Transcription failed", so a stuck one no longer holds up every later
  transcript. It is not tried again; `duotape transcribe` typed in a terminal has no time limit (#24).
- OBS's window no longer flashes on screen as a video recording ends: duotape closes OBS with its window hidden,
  where OBS allows it (#7).
- The "Play" and "Open transcript" buttons of the "Saved" and "Transcript ready" notices no longer open a file that
  is a link, and neither does "Recent recordings": duotape never writes links into a meeting folder, so one there was
  put there by something else.

### Fixed

- A transcription that could not start because systemd-run could not be run, or because it was interrupted, no longer
  leaves its job file, which names the meeting, behind in the runtime folder (`$XDG_RUNTIME_DIR/duotape/`) (#27).
  When a transcription or a listening copy cannot start and its job file cannot be deleted either, the notice still
  says why it did not start.
- The tray icon no longer stays hidden when the last recording's folder cannot be looked at: inside a folder that
  cannot be opened, or on a network folder whose connection dropped (Python 3.11 to 3.13).
- The tray app's idle icon no longer shows beside the recording's red one for up to 30 s when systemd was slow to
  answer as the tray app started and its user manager restarts later (an upgrade of systemd, for example).
- The tray app no longer takes a recording as ended, and shows its idle icon beside the red one, when systemd is slow
  to answer a few of its checks but has said in between that the recording goes on.
- `duotape status` says "Discarding…" during a discard, as the tray does, instead of "Saving…". As a recording ends,
  it says how the session ended at once, instead of "cancelled · audio only" or "saved · audio only" for a moment.
- "Open recordings folder" in the tray says why when the folder cannot be created ("Cannot open the recordings
  folder"), instead of doing nothing.
- After OBS refused to record (it was already recording), a discard says "Recording discarded", or only that OBS could
  not be closed. It no longer deletes, or tells you to delete, a recording you had made in that OBS yourself.
- When OBS starts recording only after duotape has gone on with audio only, saving moves that short video into the
  meeting folder. Before, it stayed in OBS's folder and was never mentioned.
- If duotape stops in the middle of discarding such a recording, the notice no longer says "Recording discarded": it
  says where to look for the video.
- When a recording that went on audio only ends, an OBS that duotape started and could not close is named ("OBS could
  not be closed", or first "OBS may still be recording"), even one that recorded nothing for the meeting: it keeps the
  microphone in use. A save does not name it while a recording you started in it yourself is running.
- After duotape gave up waiting for OBS to start recording and could not close it, the end no longer names that OBS
  once it has exited later in the meeting, nor says "OBS may still be recording" in a discard while you record in it
  yourself. A discard then deletes the short video OBS began late, instead of telling you to close OBS and delete it,
  and the question before a discard names that video too (#20).
- If duotape stops unexpectedly during a recording that went on audio only because OBS began recording too late, the
  short video OBS made is moved into the meeting folder, or named in the notice when it cannot be. Before, it stayed
  in OBS's folder and was never mentioned (#20).
- A transcription that a crash or a power-off cut short no longer leaves a copy of the meeting's audio in a hidden
  folder (`.transcribe-…`) in the meeting folder for good: it is deleted when the tray app next starts, after the
  next recording, or when that recording is next transcribed.

## [0.1.0] - 2026-12-03

The first public release, an alpha. Tested on Ubuntu 26.04 with GNOME on an Intel GPU; best effort elsewhere.

### Added

- duotape in the tray: opening it from the app grid shows its icon, with a menu to start a recording (in video mode
  too, once OBS is set up), open the last recording or the recordings folder. It records nothing until asked. A
  recording started from the launcher's right-click menu (its first action, "Start recording") leaves it in the tray
  too (`[launcher] stay_in_tray`, on by default). `duotape tray` does the same from a terminal. `duotape doctor` says
  whether the tray app runs and warns about a launcher entry that still starts a recording on a click;
  `duotape uninstall-desktop` stops the tray app and removes its autostart entry.
- Discard a recording, after a confirmation: from the tray's "Discard recording…", or with `duotape discard`. Its
  files are deleted, and the end notice names anything that could not be.
- Buttons after a recording: "Saved" gets Play, once the listening copy is ready, and Open folder; "Transcript ready"
  gets Open transcript and Open folder.
- A recording stops and saves when the desktop session ends: a logout, or a crash of the desktop.
- One toggle that starts and stops a recording: a keyboard shortcut, or `duotape toggle`.
- The other side and your microphone, recorded as two lossless tracks.
- A visible sign from the moment audio records: a red tray icon, with a yellow badge while something needs your
  attention, or a notification that stays on screen. The tray's menu shows the time recorded and the mode ("Recording
  12:34 · audio only"), a line for each warning, and "Open this meeting's folder".
- Health checks while recording: a dead microphone, a track that stops receiving audio, a disconnected headset, a
  call playing through another speaker, a recorder that stopped, or the video stopping. A session with nothing left
  recording stops by itself and saves what it has. Each warning names the device, and has a Stop and save button.
- A guard against forgotten recordings, which asks whether to stop once the call ends, and a soft cap on long ones.
- A local transcript after every stop, made with whisper.cpp, with your lines and the other side's apart. "Saved"
  says that the transcript follows once the call has ended, or, without whisper.cpp, that there will be none.
- After a stop that saved both tracks, a small copy with both sides mixed, to listen to: `<name>_mixed.opus`,
  about 0.5 MB a minute.
- Screen video through OBS Studio, **experimental** and off by default: set `mode = "video"` under `[recording]`, or
  start one recording with `duotape start --video`. After a crash, duotape stops OBS's recording, moves the video
  into the meeting folder, and closes OBS. OBS's own recording also stops within 15 seconds if duotape's supervisor
  stops answering.
- `duotape doctor`, a read-only check of the machine, and `install-desktop`, `setup-obs` and `gnome-shortcut` to set
  it up. `duotape status` shows how long the recording has run, the devices and the folder (`--json` for a status
  bar).
- Install from PyPI with pipx, from the Debian package attached to each GitHub release, or from the AUR.

[Unreleased]: https://github.com/ZviBaratz/duotape/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/ZviBaratz/duotape/releases/tag/v0.1.0
