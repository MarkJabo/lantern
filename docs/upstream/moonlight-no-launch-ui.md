# Draft: moonlight-stream/moonlight-qt pull request (not submitted yet)

Status: draft for review. Nothing has been sent upstream.

## Title

CLI: add `--no-launch-ui` to keep the window blank while a stream starts and quits

## Body

When `moonlight stream <host> <app>` is launched by a frontend (a TV launcher,
a Steam/ES-DE shortcut, a kiosk), the frontend usually shows its own "starting"
screen. Moonlight then briefly shows its own UI on top: "Establishing
connection to PC...", "Starting <app>..." with a spinner and the quit-combo
tip, and "Quitting <app>..." at the end. On a TV this reads as a flash of a
second, different app between the launcher and the game.

This adds a stream toggle, `--launch-ui` / `--no-launch-ui` (default: on, so
nothing changes unless you ask for it). With `--no-launch-ui`:

- the window stays plain black during connection, app lookup, the
  `Starting/Resuming %1...` stage and the quit segue (no labels, spinner, hint
  or toolbar);
- **errors are unchanged**: launch failures, stage failures, port-test
  warnings and the "Are you sure you want to quit %1?" prompt still show their
  dialogs, so a quiet launch never fails silently;
- launch warnings (`session.launchWarnings`) still appear as toasts, since they
  explain degraded sessions.

It's a launch-time option only and isn't saved to the user's preferences, like
`--quit-after` from the CLI's point of view.

### Changes

- `app/cli/commandlineparser.cpp`: `parser.addToggleOption("launch-ui", "show Moonlight's connecting/starting/quitting screens");`
  and expose the value to the CLI launcher (not written into
  `StreamingPreferences`).
- `app/cli/startstream.{h,cpp}`: carry the flag, add a `Q_PROPERTY(bool launchUi ...)`
  on the launcher so QML can read it.
- `app/gui/CliStartStreamSegue.qml`: when `!launcher.launchUi`, hide
  `stageSpinner` / `stageLabel`; pass `launchUi` to `StreamSegue.qml` and
  `QuitSegue.qml`.
- `app/gui/StreamSegue.qml`: new `property bool launchUi: true`; when false,
  keep `stageLabel`, `stageSpinner` and `hintText` invisible. Error paths
  (`stageFailed`, `displayLaunchError`, `sessionFinished` with error text)
  untouched.
- `app/gui/QuitSegue.qml`: same property; hide its label and spinner.
- Docs: the CLI `--help` text comes from the option description.

### Testing

- `moonlight stream host "Desktop"` - unchanged.
- `moonlight stream host "Desktop" --no-launch-ui` - black window until the
  first frame, black while quitting with `--quit-after`.
- Unreachable host, bad app name, blocked ports - error dialogs still appear
  with `--no-launch-ui`.
- Gamepad quit combo and `Ctrl+Alt+Shift+Q` still end the session.

## Notes for submitting (not part of the PR)

- Needs a fork of moonlight-qt on GitHub to open the PR from, and a build to
  test the patch (Linux desktop build is enough; the QML is shared).
- The exact property plumbing in `startstream.cpp` should be checked against
  current `master` when writing the code; the QML element ids above
  (`stageSpinner`, `stageLabel`, `hintText`) are from current `master`.
- Lantern already checks which flags the installed Moonlight supports before
  passing them, so once a release ships the flag, Lantern can pass
  `--no-launch-ui` with no other maintenance.
- Upstream may prefer a different name (e.g. `--quiet`); the behaviour is
  what matters.
