# macOS desktop adapter

`DeviceManager` uses the host OS to select the native backend. On macOS an existing
`windows.exe` list matches executable or owner names without the `.exe` suffix.
If no executable is configured it uses the exact window title. The application
must already have a visible window. Windows-only interaction classes, window
classes and launcher commands are ignored on macOS.

Install the framework in the consuming application's own virtual environment.
This command assumes the framework is in a sibling directory named `ok-script-mac`.

```sh
OK_SCRIPT_BUILD_VERSION=3.0.36+macos.1 uv pip install --python .venv/bin/python -e '../ok-script-mac[default,qt,ocr]' opencv-python
```

Use one Qt distribution and one OpenCV variant per environment. Omit the `qt`
extra if the application supplies PySide6 Essentials. Keep the editable install
when starting an application with `uv run --no-sync`. A normal sync restores
the dependencies in that application's lock file.

## Window sharing

On macOS 14 and later, the framework uses a ScreenCaptureKit window stream.
With Screen Recording permission, the first frame request binds the selected
game window automatically. To share just one window, pause the executor, open
the connection panel, click **macOS · Game Window…**, then select that same
window and confirm sharing. This requires a system version that exposes
`SCContentFilter.includedWindows`. The picker rejects other windows, applications
and full displays. The command-line runner requires existing recording permission.

Each process keeps its own stream across tasks and pauses. Screen sharing can
remain visible in the menu bar while idle. Ending sharing, quitting the process
or replacing the device ends that session. A new window or a bounds change can
require a new binding. The system picker grant is session-specific. Keep the
application running between tasks if you want to reuse it.

Frames contain video only, without the cursor or window shadow. A stale frame
is never substituted for a new capture. The driver can retry an interrupted
system connection once for the same window. It does not restart sharing after
a user stop or a permission denial.

## Target and input

During one-time tasks, including queues, the executor prevents both display
sleep and idle system sleep with a native macOS activity (equivalent to
`caffeinate -di`). Nested activities are released individually on exit.
This does not unlock the screen or override manual sleep.

To override the selectors on macOS, supply a `macos` dictionary at the top
level of the application config. Set `macos` to `False` to disable native
desktop discovery when using ADB or another backend.

```python
config["macos"] = {
    "bundle_id": "org.example.demo",
    "insets": (0, 0, 0, 0),
    "input_mode": "foreground",
}
```

- The supported selectors are `bundle_id`, `exe`, `owner` and `title`. Each
  supplied selector must match. To retain an application-specific adapter
  when overriding the target, set `interaction` to its `MacInteraction` subclass.
- Without explicit insets, the adapter removes the title bar only when the
  AppKit content size matches the application's declared aspect ratio and the
  full window does not. Manual insets are left, top, right and bottom in logical
  screen points. Task coordinates remain pixels relative to the cropped capture.
- Foreground mode is the default. Input requires Accessibility permission
  separately from screen sharing. The adapter rejects stale windows,
  changed bounds and locked sessions. Pointer actions require an unobstructed
  foreground window. Physical shortcut listeners also require input monitoring.
- Keyboard events target the selected PID. In `auto` mode the adapter checks
  focus at each action. A background task waits for the user to restore focus
  when a pointer or a foreground-only key is required. A mode change ends an
  in-progress gesture without replaying it. In `background` mode pointer
  input stays disabled even with focus and unsupported actions stop the task.
  Neither of these modes activates the target window.

## PlayCover

Keep the profile and logical key assignments in the consuming application.
The framework does not ship game data. The following optional settings belong
in the application's `macos` dictionary.

| Setting | Meaning |
| --- | --- |
| `profile` | Local path to the application's trusted PlayCover `.playmap` file |
| `bindings` | Logical keys, named clicks or coordinate-free buttons such as `mouse:left` mapped to physical keys |
| `movement`, `camera` | Four keys in up, right, down, left order for each control |
| `foreground_keys` | Controls that require focus even when they are keyboard shortcuts |

The first background action using a profile verifies the target bundle and
the single selected default in PlayCover. An identical mapping is reused.
For an empty matching default the adapter creates an exclusive backup, installs
the temporary profile and sends the reload shortcut only to the selected PID.
It refuses custom or ambiguous profiles. At task exit, cancellation or error it
releases the original held inputs, restores the original bytes and attempts a
reload if the target is still available. If another program edited the profile,
the edit and the hidden `.ok-script-backup` file are preserved for review.
Forced process termination can also leave a backup. Check both files before
resuming. A locked desktop or minimized window cannot be used.

The task executor owns the session. Code that calls an interaction directly
must provide `with interaction.input_session(task)` before using a temporary
profile or waiting for foreground. The application may extend `watch()` to run
its existing frame checks. Stop exceptions propagate out of the session.

## Offline verification

Run the following in the framework checkout with the default and Qt extras,
an OpenCV variant and pytest installed. The macOS tests use artificial window
records, synthetic pixels and intercepted event posting.

```sh
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q tests/test_playcover.py tests/test_macos_backend.py tests/test_os_support.py tests/test_ensure_capture.py tests/test_start_controller.py tests/test_shell.py::TestConnectionOptions
```
