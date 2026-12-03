# Security policy

duotape records rooms and calls. A flaw that exposes a recording, or keeps one running after it should have stopped,
is a security issue.

## Reporting a vulnerability

Report it privately through GitHub: on the repository's **Security** tab, choose **Report a vulnerability**. Please
don't open a public issue for it. Say what an attacker could do, and how to reproduce it.

duotape has one maintainer, so replies are best effort. A fix ships as a new release, with the issue described in
the changelog once the release is out.

## Supported versions

Only the latest release gets security fixes.

## What counts

- A recording, transcript or meeting title that another user of the same computer can read, through file modes,
  process arguments, or files left in a shared place.
- A recording that keeps running after it was stopped, or after duotape's supervisor died. OBS must stop recording
  within about 15 seconds of the supervisor's last heartbeat.
- Anything that sends audio, a transcript or a title off the computer.

## What does not

- A program running as your own user. It can already read your recordings and write duotape's control files.
- Flaws in OBS Studio, PipeWire, WirePlumber, ffmpeg or whisper.cpp themselves; please report those to their
  projects. If duotape uses one of them in an unsafe way, that does count.
- Recording someone without their consent, which is up to the person recording (see "Recording and consent" in the
  README).
- Where duotape's own commands show a meeting's name or path to other users of the computer. The README's
  [privacy list](https://github.com/ZviBaratz/duotape#privacy-and-backups) has the detail; in short:
  - the `notify-send` arguments of a notification;
  - `xdg-open`, when no file manager answers over D-Bus for the folder;
  - Play and Open transcript: the file goes to the desktop portal as a file descriptor; with no portal, `xdg-open`
    gets the path; and the application that opens the file may hold the path;
  - `duotape start --title` and `duotape transcribe <file>`, while they run.
