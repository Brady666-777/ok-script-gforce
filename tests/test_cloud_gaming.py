import ctypes
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from ok.device.interaction_methods.cloud_gaming import (
    CloudGamingInteraction, CloudInputError, WindowsCloudInput, INPUT, KEYBDINPUT, MOUSEINPUT,
)
from ok.device.capture_methods.browser import BrowserCaptureMethod


@pytest.fixture
def cloud():
    capture = SimpleNamespace(hwnd=10, width=1280, height=720, exit_event=Event(),
                              get_viewport_rect=Mock(return_value=(-1800, 160, -520, 880)))
    driver = Mock()
    driver.foreground.return_value = True
    driver.physical_pixels.side_effect = nullcontext
    driver.position.return_value = (-1700, 260)
    backend = CloudGamingInteraction(capture, driver, watch=False)
    backend._state = Mock(return_value=dict(focused=True, locked=False, fake=False,
                                           identity=['https://example.test/game', 1], dpr=1, scale=1))
    backend.on_run()
    yield backend
    backend.driver.key.side_effect = None
    backend.driver.mouse.side_effect = None
    backend.on_destroy()


def test_new_backend_is_disarmed(cloud):
    cloud.on_pause()
    with pytest.raises(CloudInputError):
        cloud.send_key_down('w')
    cloud.driver.key.assert_not_called()


def test_capture_pixel_origin_includes_negative_monitor_and_toolbar(cloud):
    cloud.move(0, 0)
    cloud.driver.move_to.assert_called_once_with(-1800, 160)
    cloud.capture.get_viewport_rect.return_value = (200, 260, 1480, 980)
    cloud.move(1279, 719)
    cloud.driver.move_to.assert_called_with(1479, 979)


@pytest.mark.parametrize('point', [(-1, 2), (1280, 0), (0, 720), (float('nan'), 4)])
def test_invalid_point_never_moves(cloud, point):
    with pytest.raises(ValueError):
        cloud.move(*point)
    cloud.driver.move_to.assert_not_called()


def test_clipped_renderer_fails_closed(cloud):
    cloud.capture.get_viewport_rect.return_value = (0, 0, 1280, 680)
    with pytest.raises(CloudInputError):
        cloud.move(100, 100)
    cloud.driver.move_to.assert_not_called()


def test_relative_requires_native_lock_and_uses_only_move_flag(cloud):
    with pytest.raises(CloudInputError):
        cloud.move_mouse_relative(120, -10)
    cloud.driver.mouse.assert_not_called()
    cloud._state.return_value['locked'] = True
    cloud.on_run()
    cloud.move_mouse_relative(120, -10)
    cloud.driver.mouse.assert_called_once_with(1, 120, -10)
    cloud.driver.move_to.assert_not_called()


def test_absolute_move_with_pointer_lock_is_rejected(cloud):
    cloud._state.return_value['locked'] = True
    with pytest.raises(CloudInputError):
        cloud.move(10, 10)
    cloud.driver.move_to.assert_not_called()


@pytest.mark.parametrize('change', ['foreground', 'page', 'navigate', 'reload', 'exit', 'fake', 'zoom'])
def test_watchdog_releases_and_latches_after_session_loss(cloud, change):
    cloud.send_key_down('w')
    cloud.mouse_down()
    if change == 'foreground':
        cloud.driver.foreground.return_value = False
    elif change == 'page':
        cloud._state.return_value['focused'] = False
    elif change == 'navigate':
        cloud._state.return_value['identity'] = ['https://example.test/login', 1]
    elif change == 'reload':
        cloud._state.return_value['identity'] = ['https://example.test/game', 2]
    elif change == 'exit':
        cloud.capture.exit_event.set()
    elif change == 'fake':
        cloud._state.return_value['fake'] = True
    else:
        cloud._state.return_value['dpr'] = 1.25
    with pytest.raises(CloudInputError):
        cloud._watch_once()
    cloud.driver.key.assert_called_with(ord('W'), up=True)
    cloud.driver.mouse.assert_called_with(4, data=0)
    assert not cloud._keys and not cloud._buttons and not cloud._armed
    cloud.driver.foreground.return_value = True
    with pytest.raises(CloudInputError):
        cloud.send_key_down('w')


def test_lock_loss_after_relative_motion_releases_keys(cloud):
    cloud._state.return_value['locked'] = True
    cloud.move_mouse_relative(20, 0)
    cloud.send_key_down('w')
    cloud._state.return_value['locked'] = False
    with pytest.raises(CloudInputError):
        cloud._watch_once()
    assert not cloud._keys


def test_release_bypasses_focus_but_only_releases_owned_keys(cloud):
    cloud.send_key_down('ctrl')
    cloud.driver.foreground.return_value = False
    cloud.send_key_up('w')
    cloud.send_key_up('ctrl')
    assert cloud.driver.key.call_count == 2
    cloud.driver.key.assert_called_with(17, up=True)


def test_duplicate_down_and_pause_release(cloud):
    cloud.send_key_down('w')
    cloud.send_key_down('w')
    cloud.mouse_down(key='xbutton1')
    cloud.on_pause()
    assert cloud.driver.key.call_count == 2
    cloud.driver.mouse.assert_called_with(256, data=1)
    assert not cloud._armed


def test_failed_release_remains_tracked_and_other_releases_are_attempted(cloud):
    cloud.send_key_down('w')
    cloud.mouse_down()
    cloud.driver.key.side_effect = OSError('blocked')
    with pytest.raises(CloudInputError):
        cloud.on_pause()
    assert cloud._keys == {ord('W')}
    assert not cloud._buttons
    cloud.driver.key.side_effect = None
    cloud._watch_once()
    assert not cloud._keys


def test_input_exception_releases_other_held_inputs(cloud):
    cloud.send_key_down('w')
    cloud.driver.mouse.side_effect = OSError('blocked')
    with pytest.raises(OSError):
        cloud.mouse_down()
    assert not cloud._keys and not cloud._armed


def test_click_releases_even_if_wait_is_interrupted(cloud):
    with patch('ok.device.interaction_methods.cloud_gaming.time.sleep', side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            cloud.click(10, 20)
    assert not cloud._buttons
    cloud.driver.mouse.assert_called_with(4, data=0)


def test_unpositioned_click_outside_renderer_does_not_click_toolbar(cloud):
    cloud.driver.position.return_value = (-1700, 100)
    with pytest.raises(CloudInputError):
        cloud.mouse_down()
    cloud.driver.mouse.assert_not_called()


def test_close_is_idempotent_and_cannot_rearm(cloud):
    cloud.send_key_down('w')
    cloud.on_destroy()
    cloud.on_destroy()
    assert cloud.driver.key.call_count == 2
    with pytest.raises(CloudInputError):
        cloud.on_run()


def test_browser_state_error_fails_closed(cloud):
    cloud.send_key_down('w')
    cloud._state.side_effect = CloudInputError('timed out')
    with pytest.raises(CloudInputError):
        cloud.move(1, 1)
    assert not cloud._keys


@pytest.mark.parametrize('config', [{'fake_pointer_lock': True}, {'capture': 'webrtc'}])
def test_cloud_config_rejects_fake_lock_and_webrtc(config):
    with pytest.raises(ValueError):
        BrowserCaptureMethod(dict(input='cloud-gaming', **config), Event())


def test_windows_abi_and_sendinput_failure():
    assert ctypes.sizeof(INPUT) == (40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28)
    driver = WindowsCloudInput()
    driver.user32 = Mock()
    driver.user32.SendInput.return_value = 0
    with pytest.raises(CloudInputError):
        driver.mouse(1, -120, 50)
    event = driver.user32.SendInput.call_args.args[1]._obj
    assert event.mi.dx == -120 and event.mi.dy == 50 and event.mi.dwFlags == 1
    assert isinstance(event.mi, MOUSEINPUT)


def test_extended_scan_code_and_key_up():
    driver = WindowsCloudInput()
    driver.user32 = Mock()
    driver.user32.MapVirtualKeyW.return_value = 0xe04d
    driver.send = Mock()
    driver.key(0x27, up=True)
    event = driver.send.call_args.args[0]
    assert isinstance(event.ki, KEYBDINPUT)
    assert (event.type, event.ki.wVk, event.ki.wScan, event.ki.dwFlags) == (1, 0, 0x4d, 11)


def test_virtual_desktop_absolute_coordinates():
    driver = WindowsCloudInput()
    driver.physical_pixels = nullcontext
    driver.user32 = Mock()
    driver.user32.GetSystemMetrics.side_effect = [-1920, 0, 3840, 1080]
    driver.mouse = Mock()
    driver.move_to(-1920, 0)
    driver.mouse.assert_called_once_with(0xc001, 0, 0)


@pytest.mark.parametrize('enabled', [False, True])
def test_device_manager_selects_cloud_only_when_opted_in(enabled):
    from ok.device.DeviceManager import DeviceManager
    from ok.device.interaction_methods.browser import BrowserInteraction
    capture = BrowserCaptureMethod.__new__(BrowserCaptureMethod)
    capture.input_mode = 'cloud-gaming' if enabled else None
    capture.connected = Mock(return_value=True)
    manager = DeviceManager.__new__(DeviceManager)
    manager.capture_method = capture
    manager.interaction = None
    manager.browser_config = {'input': capture.input_mode}
    manager._leave_child_session = Mock()
    preferred = {'device': 'browser'}
    manager.get_preferred_device = Mock(return_value=preferred)
    try:
        manager.do_start(notify=False)
        assert type(manager.interaction) is (CloudGamingInteraction if enabled else BrowserInteraction)
        assert preferred['connected']
        first = manager.interaction
        manager.do_start(notify=False)
        assert manager.interaction is first
    finally:
        if manager.interaction:
            manager.interaction.on_destroy()


def test_executor_pause_releases_cloud_input(cloud):
    from ok.task.TaskExecutor import TaskExecutor
    cloud.send_key_down('w')
    executor = SimpleNamespace(paused=False, interaction=cloud, _wake_executor=Mock(), reset_scene=Mock())
    TaskExecutor.pause(executor)
    assert not cloud._keys and not cloud._armed


def test_individual_task_pause_releases_cloud_input(cloud):
    from ok.task.TaskExecutor import TaskExecutor
    cloud.send_key_down('w')
    task = object()
    executor = SimpleNamespace(current_task=task, interaction=cloud)
    TaskExecutor.pause(executor, task)
    assert not cloud._keys and not cloud._armed


def test_resume_checks_focus_before_rearming(cloud):
    cloud.on_pause()
    cloud.driver.foreground.return_value = False
    with pytest.raises(CloudInputError):
        cloud.on_resume()
    assert not cloud._armed
    cloud.driver.foreground.return_value = True
    cloud.on_resume()
    assert cloud._armed


def test_browser_close_releases_before_stopping_loop(cloud):
    capture = BrowserCaptureMethod.__new__(BrowserCaptureMethod)
    capture._cloud_interaction = cloud
    capture._webrtc = None
    capture.wgc_capture = None
    capture.loop = Mock()
    capture.loop.is_running.return_value = False
    capture.loop.is_closed.return_value = True
    capture.loop_thread = Mock()
    capture.loop_thread.is_alive.return_value = False
    cloud.send_key_down('w')
    capture.close()
    assert not cloud._keys and cloud._closed
