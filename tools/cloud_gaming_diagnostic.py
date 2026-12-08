"""Run from the checkout: python tools/cloud_gaming_diagnostic.py --help.

Uses the production WGC and input backend. No extensions, fake lock, WebRTC taps,
login automation, or service restriction workarounds.
"""
import argparse
import asyncio
import importlib.metadata
import json
from pathlib import Path
import platform
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--channel', choices=['chrome', 'msedge'], default='msedge')
    parser.add_argument('--url', default='https://play.geforcenow.com/')
    parser.add_argument('--width', type=int, default=1280)
    parser.add_argument('--height', type=int, default=720)
    parser.add_argument('--output', type=Path, default=Path('cloud-diagnostics'))
    parser.add_argument('--focus-timeout', type=float, default=10, help='Seconds to focus the local self-test page manually')
    parser.add_argument('--self-test', action='store_true', help='Test a local page, not GFN; sends W, click and relative motion')
    return parser.parse_args()


def run(args):
    import ctypes
    # Match the framework startup, before browser/WGC threads are created.
    ctypes.windll.shcore.SetProcessDpiAwareness(2)
    import cv2
    from ok.device.capture_methods.browser import BrowserCaptureMethod
    from ok.device.interaction_methods.cloud_gaming import CloudGamingInteraction, WindowsCloudInput

    args.output.mkdir(parents=True, exist_ok=True)
    report = {'platform': platform.platform(), 'python': sys.version, 'channel': args.channel,
              'scope': 'local Windows browser' if args.self_test else 'manual cloud service',
              'versions': {}, 'results': {name: 'NOT RUN' for name in
                 ('capture', 'keyboard', 'click', 'relative', 'focus_release')}, 'gfn_verified': False}
    for package in ('ok-script', 'playwright', 'pywin32', 'numpy', 'opencv-python'):
        report['versions'][package] = importlib.metadata.version(package)
    exit_event = threading.Event()
    capture = BrowserCaptureMethod(dict(url='data:text/html,<title>Cloud Input Local Test</title>' if args.self_test else args.url,
        resolution=(args.width, args.height), channels=[args.channel], capture='wgc',
        input='cloud-gaming', fake_pointer_lock=False), exit_event)
    backend = CloudGamingInteraction(capture)

    def page_call(coro):
        future = asyncio.run_coroutine_threadsafe(coro, capture.loop)
        try:
            return future.result(timeout=10)
        except BaseException:
            future.cancel()
            raise

    def screenshot(expected_color=None):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            frame = capture.get_frame()
            if frame is not None:
                if frame.shape[:2] != (args.height, args.width):
                    raise RuntimeError(f'Unexpected capture shape {frame.shape}')
                if expected_color is not None and max(abs(frame[300, 300].astype(int) - expected_color)) > 10:
                    time.sleep(0.1)  # WGC can initially return a pre-navigation compositor frame.
                    continue
                if not cv2.imwrite(str(args.output / 'capture.png'), frame):
                    raise RuntimeError('Could not save capture')
                report['frame_shape'] = list(frame.shape)
                return
            time.sleep(0.1)
        raise RuntimeError('WGC did not return a frame within 10 seconds')

    def countdown():
        print('Focus the game page now. Starting in 5 seconds...', flush=True)
        time.sleep(5)
        backend.on_run()

    try:
        capture.start_browser()
        if not capture.connected():
            raise RuntimeError('Browser startup failed; see runtime log')
        if args.self_test:
            import win32gui
            page_call(capture.page.set_content('''<!doctype html><html><head><title>Cloud Input Local Test</title></head>
                <body style="margin:0;background:rgb(20,80,140)"><button id="target"
                style="position:absolute;left:100px;top:100px;width:200px;height:100px">Native lock test</button>
                <script>window.seen=[]; for (const type of ['keydown','keyup','mousedown','mouseup','mousemove'])
                document.addEventListener(type,e=>seen.push({type,key:e.key,x:e.clientX,y:e.clientY,
                dx:e.movementX,dy:e.movementY,trusted:e.isTrusted}));
                document.querySelector('button').onmousedown=()=>document.body.requestPointerLock();</script></body></html>'''))
            page_call(capture.page.bring_to_front())
            screenshot(expected_color=[140, 80, 20])
            frame = cv2.imread(str(args.output / 'capture.png'))
            pixel = frame[300, 300].astype(int)
            if max(abs(pixel - [140, 80, 20])) > 10:
                raise RuntimeError(f'WGC crop/color check failed: {pixel.tolist()}')
            report['results']['capture'] = 'PASS: WGC dimensions and known page color'
            try:
                win32gui.SetForegroundWindow(capture.hwnd)
            except Exception:
                pass  # Windows may refuse activation; the backend must still verify focus.
            print('Focus the Cloud Input Local Test browser window to test native input.', flush=True)
            deadline = time.monotonic() + max(0, args.focus_timeout)
            while not backend.driver.foreground(capture.hwnd) and time.monotonic() < deadline:
                time.sleep(0.1)
            time.sleep(0.5)
            backend.on_run()
            backend.send_key('w', 0.05)
            backend.click(150, 150, down_time=0.05)
            deadline = time.monotonic() + 3
            while not backend._state()['locked'] and time.monotonic() < deadline:
                time.sleep(0.05)
            backend.move_mouse_relative(40, -15)
            time.sleep(0.2)
            events = page_call(capture.page.evaluate('window.seen'))
            report['events'] = events
            for event_type in ('keydown', 'keyup'):
                if not any(e['type'] == event_type and e.get('key') == 'w' and e['trusted'] for e in events):
                    raise RuntimeError(f'Missing native {event_type}')
            report['results']['keyboard'] = 'PASS: trusted W down/up observed'
            if not any(e['type'] == 'mousedown' and e['x'] == 150 and e['y'] == 150 and e['trusted'] for e in events):
                raise RuntimeError('Click coordinates or native event failed')
            report['results']['click'] = 'PASS: trusted click at capture pixel (150,150)'
            if not any(e['type'] == 'mousemove' and e['dx'] > 0 and e['dy'] < 0 and e['trusted'] for e in events):
                raise RuntimeError('No native relative movement observed')
            report['results']['relative'] = 'PASS: native pointer lock and trusted movement observed'
            # Genuine browser blur while a key is held; watchdog must release without another action.
            backend.send_key_down('w')
            other = page_call(capture.browser.new_page())
            page_call(other.bring_to_front())
            deadline = time.monotonic() + 3
            while backend._keys and time.monotonic() < deadline:
                time.sleep(0.05)
            if backend._keys or backend._armed or WindowsCloudInput().user32.GetAsyncKeyState(ord('W')) & 0x8000:
                raise RuntimeError('Held W was not released after page blur')
            report['results']['focus_release'] = 'PASS: page blur disarmed backend and released W'
        else:
            print('Log in and launch the game manually. Use a safe test area; leave browser zoom at 100%.')
            input('Press Enter here when ready to capture. ')
            countdown()
            screenshot()
            backend.on_pause()
            verdict = input('Inspect capture.png: correct game viewport? [p/f/s] ').lower()
            report['results']['capture'] = {'p': 'PASS (user observed)', 'f': 'FAIL (user observed)'}.get(verdict, 'SKIP')
            actions = [('keyboard', lambda: backend.send_key('w', 0.25)),
                       ('click', lambda: backend.click()),
                       ('relative', lambda: backend.move_mouse_relative(40, 0))]
            for name, action in actions:
                print(f'{name}: keyboard sends W; click uses current cursor; relative requires native lock.')
                if input('Run this test? [y/N] ').lower() != 'y':
                    report['results'][name] = 'SKIP'
                    continue
                try:
                    countdown()
                    action()
                    time.sleep(0.3)
                    report['results'][name] = 'INPUT SENT; game response unverified'
                except Exception as error:
                    report['results'][name] = f'FAIL: {error}'
                    continue
                finally:
                    backend.on_pause()
                verdict = input('Did the game respond correctly? [p/f/s] ').lower()
                report['results'][name] = {'p': 'PASS (user observed)', 'f': 'FAIL (user observed)'}.get(verdict, 'SKIP')
            # Explicitly leave full GFN compatibility unverified: four I/O tests are not end-to-end task validation.
    except Exception as error:
        report['error'] = f'{type(error).__name__}: {error}'
    finally:
        try:
            backend.on_destroy()
            capture.close()
        except Exception as error:
            report['cleanup_error'] = str(error)
        (args.output / 'results.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
        print(json.dumps(report, indent=2))
    return 1 if 'error' in report or 'cleanup_error' in report or any(
        str(value).startswith('FAIL') for value in report['results'].values()) else 0


if __name__ == '__main__':
    raise SystemExit(run(parse_args()))
