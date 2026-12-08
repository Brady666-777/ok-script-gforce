"""Opt-in foreground browser input. No DOM input or pointer-lock emulation.

Copyright (c) 2026 ok-oldking and contributors. See LICENSE.txt.
"""
import asyncio
import ctypes
from ctypes import wintypes
from contextlib import contextmanager
import math
import threading
import time
from functools import wraps

import win32gui

from ok.device.interaction_methods.base import BaseInteraction
from ok.device.interaction_methods.drag import perform_drag
from ok.device.interaction_methods.keys import vk_key_dict, MOUSE_BUTTON_MAP
from ok.util.logger import Logger

logger = Logger.get_logger(__name__)


class CloudInputError(RuntimeError):
    """Input refused; restore the page and explicitly resume the task."""


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [('dx', wintypes.LONG), ('dy', wintypes.LONG),
                ('mouseData', wintypes.DWORD), ('dwFlags', wintypes.DWORD),
                ('time', wintypes.DWORD), ('dwExtraInfo', ctypes.c_size_t)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [('wVk', wintypes.WORD), ('wScan', wintypes.WORD),
                ('dwFlags', wintypes.DWORD), ('time', wintypes.DWORD),
                ('dwExtraInfo', ctypes.c_size_t)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [('uMsg', wintypes.DWORD), ('wParamL', wintypes.WORD), ('wParamH', wintypes.WORD)]


class _InputUnion(ctypes.Union):
    _fields_ = [('mi', MOUSEINPUT), ('ki', KEYBDINPUT), ('hi', HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ('data',)
    _fields_ = [('type', wintypes.DWORD), ('data', _InputUnion)]


BUTTONS = {'left': (2, 4, 0), 'right': (8, 16, 0), 'middle': (32, 64, 0),
           'mouse4': (128, 256, 1), 'mouse5': (128, 256, 2)}


class WindowsCloudInput:
    """Documented user32 input, with checked return counts and pointer-sized ABI."""
    def __init__(self):
        self.user32 = ctypes.WinDLL('user32', use_last_error=True)
        self.user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        self.user32.SendInput.restype = wintypes.UINT
        self.user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        self.user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p

    @contextmanager
    def physical_pixels(self):
        previous = self.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        if not previous:
            raise CloudInputError('Cannot establish per-monitor DPI coordinates')
        try:
            yield
        finally:
            self.user32.SetThreadDpiAwarenessContext(previous)

    def foreground(self, hwnd):
        return bool(hwnd and win32gui.IsWindow(hwnd) and not win32gui.IsIconic(hwnd)
                    and win32gui.GetForegroundWindow() == hwnd)

    def send(self, event):
        ctypes.set_last_error(0)
        if self.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT)) != 1:
            raise CloudInputError(f'SendInput failed (error {ctypes.get_last_error()}); '
                                  'check desktop and integrity level; no automatic elevation')

    def mouse(self, flags, dx=0, dy=0, data=0):
        self.send(INPUT(type=0, mi=MOUSEINPUT(dx, dy, data & 0xffffffff, flags, 0, 0)))

    def key(self, vk, up=False):
        scan = self.user32.MapVirtualKeyW(vk, 4)  # MAPVK_VK_TO_VSC_EX
        if not scan:
            raise ValueError(f'No scan code for virtual key {vk}')
        flags = 8 | (2 if up else 0) | (1 if scan & 0xff00 == 0xe000 else 0)
        self.send(INPUT(type=1, ki=KEYBDINPUT(0, scan & 0xff, flags, 0, 0)))

    def position(self):
        with self.physical_pixels():
            return win32gui.GetCursorPos()

    def move_to(self, x, y):
        with self.physical_pixels():
            left, top, width, height = [self.user32.GetSystemMetrics(i) for i in (76, 77, 78, 79)]
            if not (width > 1 and height > 1 and left <= x < left + width and top <= y < top + height):
                raise CloudInputError('Point is outside the virtual desktop')
            self.mouse(0x8000 | 0x4000 | 1, round((x-left)*65535/(width-1)),
                       round((y-top)*65535/(height-1)))


PAGE_STATE = """() => ({focused: document.hasFocus() && document.visibilityState === 'visible',
    locked: !!document.pointerLockElement, fake: window.__okFakePointerLock !== undefined,
    identity: [location.href, performance.timeOrigin], dpr: devicePixelRatio,
    scale: visualViewport ? visualViewport.scale : 1})"""


def release_on_error(action):
    @wraps(action)
    def guarded(self, *args, **kwargs):
        try:
            return action(self, *args, **kwargs)
        except Exception:
            self.on_pause()
            raise
    return guarded


class CloudGamingInteraction(BaseInteraction):
    """Capture coordinates are WGC viewport pixels, including any video letterbox.

    on_run arms a session; focus loss, navigation, pause or close disarms it.
    Only releases bypass focus checks (to clear our own held state).
    """
    def __init__(self, capture, driver=None, watch=True):
        super().__init__(capture)
        self.driver = driver or WindowsCloudInput()
        self._lock = threading.RLock()
        self._keys, self._buttons = set(), set()
        self._armed = False
        self._closed = False
        self._identity = None
        self._relative_active = False
        self._stop = threading.Event()
        self._watcher = None
        capture._cloud_interaction = self
        if watch:
            self._watcher = threading.Thread(target=self._watch, name='CloudInputSafety', daemon=True)
            self._watcher.start()

    def _state(self):
        async def read():
            return await self.capture.page.evaluate(PAGE_STATE)
        if not self.capture.loop.is_running():
            raise CloudInputError('Browser loop is not running')
        future = asyncio.run_coroutine_threadsafe(read(), self.capture.loop)
        try:
            return future.result(timeout=0.5)
        except Exception as error:
            future.cancel()
            raise CloudInputError('Browser state unavailable') from error

    def _check(self):
        if self._closed or self.capture.exit_event.is_set() or not self.driver.foreground(self.capture.hwnd):
            raise CloudInputError('Target browser must remain in the foreground')
        state = self._state()
        if not state['focused'] or state['fake'] or state['dpr'] != 1 or state['scale'] != 1:
            raise CloudInputError('Focus the game page; native pointer lock and browser zoom 100% are required')
        if self._identity is not None and self._identity != state['identity']:
            raise CloudInputError('Page navigated; resume explicitly after checking the game')
        return state

    def _guard(self, relative=False):
        try:
            if not self._armed:
                raise CloudInputError('Cloud input is disarmed; focus the game and resume')
            state = self._check()
            if (relative or self._relative_active) and not state['locked']:
                raise CloudInputError('Acquire native pointer lock by clicking the game first')
            # Recheck immediately before sending; Windows cannot make this atomic with SendInput.
            if not self.driver.foreground(self.capture.hwnd):
                raise CloudInputError('Browser lost foreground focus')
            return state
        except Exception:
            self._armed = False
            self.release_all()
            raise

    def on_run(self):
        with self._lock:
            self._armed = False
            self.release_all()
            self._identity = None
            self._relative_active = False
            state = self._check()
            self._identity = state['identity']
            self._armed = True

    def on_pause(self):
        with self._lock:
            self._armed = False
            self.release_all()

    def on_resume(self):
        self.on_run()

    def _watch_once(self):
        with self._lock:
            if self._armed:
                self._guard()
            elif self._keys or self._buttons:
                self.release_all()

    def _watch(self):
        while not self._stop.wait(0.05):
            try:
                self._watch_once()
            except Exception as error:
                logger.warning(f'Cloud input stopped: {error}')

    def release_all(self):
        with self._lock:
            errors = []
            for vk in list(self._keys):
                try:
                    self.driver.key(vk, up=True)
                    self._keys.remove(vk)
                except Exception as error:
                    errors.append(error)
            for button in list(self._buttons):
                try:
                    _, up, data = BUTTONS[button]
                    self.driver.mouse(up, data=data)
                    self._buttons.remove(button)
                except Exception as error:
                    errors.append(error)
            if errors:
                raise CloudInputError(f'Could not release all held inputs: {errors}')

    def on_destroy(self):
        with self._lock:
            self._closed = True
            self._armed = False
            self.release_all()
            self._stop.set()
        if self._watcher and threading.current_thread() != self._watcher:
            self._watcher.join(timeout=1)

    def _vk(self, key):
        key = str(key).upper()
        if key in vk_key_dict:
            return vk_key_dict[key]
        if len(key) == 1 and ('A' <= key <= 'Z' or '0' <= key <= '9'):
            return ord(key)
        raise ValueError(f'Unsupported physical key: {key}')

    @release_on_error
    def send_key_down(self, key):
        if str(key).lower() in MOUSE_BUTTON_MAP:
            return self.mouse_down(key=key)
        vk = self._vk(key)
        with self._lock:
            self._guard()
            if vk not in self._keys:
                self.driver.key(vk)
                self._keys.add(vk)

    def send_key_up(self, key):
        if str(key).lower() in MOUSE_BUTTON_MAP:
            return self.mouse_up(key=key)
        vk = self._vk(key)
        with self._lock:
            if vk in self._keys:
                self.driver.key(vk, up=True)
                self._keys.remove(vk)

    def send_key(self, key, down_time=0.02):
        self.send_key_down(key)
        try:
            time.sleep(max(0, down_time))
        finally:
            self.send_key_up(key)

    def _point(self, x, y):
        if not (math.isfinite(x) and math.isfinite(y) and
                0 <= x < self.capture.width and 0 <= y < self.capture.height):
            raise ValueError('Point must be within the captured viewport')
        with self.driver.physical_pixels():
            rect = self.capture.get_viewport_rect()
        if not rect or rect[2]-rect[0] < self.capture.width or rect[3]-rect[1] < self.capture.height:
            raise CloudInputError('Viewport is clipped; restore the configured browser size')
        return rect[0] + int(x), rect[1] + int(y)

    @release_on_error
    def move(self, x, y):
        with self._lock:
            state = self._guard()
            if state['locked']:
                raise CloudInputError('Absolute movement requires exiting pointer lock first')
            point = self._point(x, y)
            self._guard()
            self.driver.move_to(*point)

    @release_on_error
    def move_mouse_relative(self, dx, dy):
        if not all(isinstance(v, int) and -(2**31) <= v < 2**31 for v in (dx, dy)):
            raise ValueError('Relative motion requires signed 32-bit integer deltas')
        with self._lock:
            self._guard(relative=True)
            self.driver.mouse(1, dx, dy)  # MOUSEEVENTF_MOVE; deliberately no ABSOLUTE flag
            self._relative_active = True

    def _button(self, key):
        key = str(key).lower()
        key = {'xbutton1': 'mouse4', 'xbutton2': 'mouse5'}.get(key, key)
        if key not in BUTTONS:
            raise ValueError(f'Unsupported mouse button: {key}')
        return key

    @release_on_error
    def mouse_down(self, x=-1, y=-1, name=None, key='left'):
        button = self._button(key)
        with self._lock:
            state = self._guard()
            if x != -1 or y != -1:
                self.move(x, y)
            elif not state['locked']:
                px, py = self.driver.position()
                left, top = self._point(0, 0)
                if not (left <= px < left+self.capture.width and top <= py < top+self.capture.height):
                    raise CloudInputError('Cursor must be inside the game viewport')
            self._guard()
            if button not in self._buttons:
                down, _, data = BUTTONS[button]
                self.driver.mouse(down, data=data)
                self._buttons.add(button)

    def mouse_up(self, key='left'):
        button = self._button(key)
        with self._lock:
            if button in self._buttons:
                _, up, data = BUTTONS[button]
                self.driver.mouse(up, data=data)
                self._buttons.remove(button)

    def click(self, x=-1, y=-1, move_back=False, name=None, down_time=0.01, move=True, key='left'):
        if move_back:
            raise ValueError('Cursor restoration is unsupported in foreground cloud mode')
        self.mouse_down(x if move else -1, y if move else -1, name, key)
        try:
            time.sleep(max(0, down_time))
        finally:
            self.mouse_up(key)

    @release_on_error
    def scroll(self, x, y, scroll_amount):
        with self._lock:
            if x != -1 or y != -1:
                self.move(x, y)
            else:
                px, py = self.driver.position()
                left, top = self._point(0, 0)
                if not (left <= px < left+self.capture.width and top <= py < top+self.capture.height):
                    raise CloudInputError('Cursor must be inside the game viewport')
            self._guard()
            self.driver.mouse(0x800, data=round(scroll_amount * 120))

    def swipe(self, x1, y1, x2, y2, duration, settle_time=0):
        perform_drag(x1, y1, x2, y2, duration/1000, settle_time=settle_time,
                     move_held=self.move, down=lambda x, y: self.mouse_down(),
                     up=lambda x, y: self.mouse_up())

    def input_text(self, text):
        raise NotImplementedError('Enter login/chat text manually; cloud input uses physical game keys')

    def should_capture(self):
        return self.driver.foreground(self.capture.hwnd)
