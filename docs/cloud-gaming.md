# Foreground cloud gaming (experimental)

This opt-in Windows backend reuses `BrowserCaptureMethod` / WGC and sends native
Windows input. The first target is GeForce NOW in windowed Chrome or Edge. It is
service-independent: no extension, modified browser, fake Pointer Lock, WebRTC
interception, authentication automation, or service restriction bypass is added.
Successful local input tests do **not** establish GFN or game compatibility.

## Enable

```python
config['browser'] = {
    'url': 'https://play.geforcenow.com/',
    'resolution': (1280, 720),
    'channels': ['chrome', 'msedge'],
    'capture': 'wgc',
    'input': 'cloud-gaming',
    'fake_pointer_lock': False,
}
```

Select the browser device. Log in and start the game manually, keep the game page
foreground and zoom at 100%, and start/resume the task with the game's window
focused (for example using the application's start hotkey). No input backend
automatically brings it forward. A separate `cache/playwright-cloud` profile
avoids retaining fake Pointer Lock from ordinary browser sessions. Browser profiles
and diagnostics may contain personal data and must not be committed.

The ordinary browser backend remains unchanged unless `input` is `cloud-gaming`.
Cloud mode rejects WebRTC capture and `fake_pointer_lock=True`. It does not
implement text entry, restore-cursor clicks, or background input. Unknown physical
keys fail explicitly; letters, digits, existing virtual-key names and mouse4/5
are supported. Login and chat text should be entered manually.

## Coordinates and native lock

`move(x,y)` and positioned clicks use pixels of the **captured viewport**, not
encoded video pixels. Toolbar borders are excluded using the live renderer origin.
Video letterboxing remains part of the image; feature coordinates from that image
already include the bars. Do not independently rescale coordinates from the remote
video resolution. A clipped viewport or unsupported zoom fails closed.

Window moves and negative monitor origins are handled with per-monitor physical
coordinates and virtual-desktop absolute input. Multi-monitor DPI combinations
still require hardware verification. The supported first configuration is the
configured fixed viewport in a normal browser window, not fullscreen.

Acquire **native** Pointer Lock by clicking the game's own surface. Then use
`interaction.move_mouse_relative(dx,dy)` with signed integer deltas. It sends
`SendInput` with `MOUSEEVENTF_MOVE` and no `MOUSEEVENTF_ABSOLUTE`. This is synthetic
Windows relative motion, not hardware raw input; acceleration and browser/game
behavior can affect the result. Absolute movement while locked is rejected;
exit lock and explicitly resume before positioned UI interactions.

API references: [SendInput](https://learn.microsoft.com/en-us/windows/win32/api/winuser/nf-winuser-sendinput),
[MOUSEINPUT](https://learn.microsoft.com/en-us/windows/win32/api/winuser/ns-winuser-mouseinput).
Return counts are checked. Windows integrity restrictions are respected; the
backend never elevates automatically and does not guarantee that a service accepts
synthetic input.

## Safety and lifecycle

Every action verifies the foreground HWND, page focus/visibility, navigation
identity, native-lock state where needed, and zoom. A watchdog checks every 50 ms
while armed; browser queries have a 500 ms timeout. Focus loss, navigation/reload,
lock loss after relative motion, pause and shutdown disarm the session and release
only keys/buttons it owns. Explicit `on_run()` is needed to rearm. Task completion
and exceptions release held inputs. Failed releases stay tracked and are retried
by the watchdog; errors are reported.

Releases deliberately remain allowed after losing focus so Windows held state
does not stick. Another focused application can therefore receive those releases.
The foreground check and `SendInput` cannot be atomic; the watchdog is bounded
best effort, not a guarantee against arbitrary desktop races or process termination.
It cannot guarantee that a disconnected remote game receives a release.

## Reproduce tests

From the checkout, use its virtual environment. Python >=3.11 is supported by the
framework. For editable builds, supply an explicit development version to avoid
the upstream automatic release-version lookup:

```powershell
$env:OK_SCRIPT_BUILD_VERSION = '3.0.20+cloud.dev0'
uv venv .venv --python 3.11
uv pip install --python .venv/Scripts/python.exe -e '.[default]' pytest opencv-python playwright
.\.venv\Scripts\python.exe -m pytest tests/test_cloud_gaming.py tests/test_browser_geometry.py tests/test_browser_launch_options.py tests/test_device_manager.py
.\.venv\Scripts\python.exe tools/cloud_gaming_diagnostic.py --self-test --channel chrome
.\.venv\Scripts\python.exe tools/cloud_gaming_diagnostic.py --self-test --channel msedge
```

The local self-test creates a dedicated page and checks WGC pixels, trusted native
W down/up, click coordinates, native lock/relative movement, and release on page
blur. Windows can refuse foreground activation: this is a failed/not-run input
test, never a pass. Do not run it while interacting with another application.

For GFN use the same implementation interactively:

```powershell
.\.venv\Scripts\python.exe tools/cloud_gaming_diagnostic.py --channel chrome --output cloud-diagnostics/gfn-chrome
```

The tool waits for manual login and game launch. Each input test is explicitly
selected and preceded by a 5-second focus countdown. Test W in a safe area; place
the pointer over a safe button for clicking; click the game to acquire lock before
the relative test. Inspect `capture.png`; record the **game response** as pass,
fail, or skip. `results.json` separates OS/page observations from user observations
and never marks full GFN compatibility as proven.

Remaining acceptance matrix: Chrome and Edge; WGC viewport/menu overlays and moving
video; W/down/up and all required game bindings; positioned and locked clicks;
relative movement in both axes; Alt-Tab while holding keys/buttons; minimize,
reload, disconnect, pause, stop and browser exit; 100/125/150% desktop DPI and a
negative-origin second monitor; repeated camera movement without cursor-edge
saturation. Test one non-destructive ok-nte task only after the I/O checks pass.
Measure network/game response latency separately; this backend adds no guessed
delay compensation.

## ok-nte findings and integration

Inspected `BnanZ0/ok-nte` at `15ff6a406e6e86e0b4ae620399ce3270c70307aa`.
Its `pyproject.toml` requires Python >=3.12,<3.13 and pins
`ok-script[ocr,qt]==3.0.20`. Its exported requirements pin Playwright 1.65.2,
pywin32 311, pydirectinput 1.0.4, and pyappify 1.0.13. This framework checkout
requires pyappify >=1.0.25, so do not overlay the old locked environment blindly.
Use a separate Python 3.12 project environment, resolve the fork as a local
dependency with the needed OCR/Qt extras, and verify the resolved dependency set.
The local framework tests were run under Python 3.11, not that downstream runtime.

`src/config.py` already has a browser mode targeting `https://yh.wanmei.com/cloud/`.
`src/tasks/BaseNTETask.py:move_mouse_relative` calls only `NTEInteraction`, silently
skipping every other backend. `examples/cloud-gaming/ok-nte.patch` adds explicit
cloud dispatch and replaces that browser target/config for a separate test checkout.
Apply it only after checking the downstream SHA. It preserves the native-game path.
The patch is an integration starting point, not a claim that NTE login, UI assets,
launcher behavior, or tasks work on GFN. Other platform-specific UI/task assumptions
still need live inspection. This change does not establish that NTE is available
on the user's GFN region/account.

## Attribution

The framework remains derived from [ok-oldking/ok-script](https://github.com/ok-oldking/ok-script).
`LICENSE.txt`, existing author metadata and attribution are retained. The project
uses Apache 2.0 as modified by Commons Clause and its additional terms; see the
actual license rather than treating it as unmodified Apache 2.0.
