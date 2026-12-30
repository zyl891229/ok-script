"""Headless tests: no window enumeration, event posting, or permission prompts."""
import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np

from ok.device.DeviceManager import DeviceManager
from ok.device.macos import MacCapture, MacInteraction, Window, resolve_target
from ok.util.os_support import IS_MACOS


class MacTests(unittest.TestCase):
    def setUp(self):
        self.window = Window(10, 20, 'demo.bundle', 'Demo', 'Demo', 'Example', (100, 200, 400, 300))
        self.api = Mock()
        self.api.windows.return_value = [self.window]
        self.api.foreground.return_value = True
        self.api.accessible.return_value = True
        self.api.window_stream.return_value.read.return_value = np.zeros((600, 800, 3), np.uint8)
        self.capture = MacCapture(self.window, threading.Event(), self.api)
        self.input = MacInteraction(self.capture)
        self.addCleanup(self.input.on_destroy)

    def test_target_resolution(self):
        win = {'exe': ['Demo.exe'], 'capture_method': ['WGC'], 'interaction': ['PostMessage']}
        self.assertEqual(resolve_target({'windows': win}), {'exe': ['Demo.exe']})
        self.assertIsNone(resolve_target({'windows': win, 'macos': False}))
        self.assertIsNone(resolve_target({'adb': {}}))
        self.assertEqual(resolve_target({'windows': win, 'macos': {'bundle_id': 'demo.bundle'}}),
                         {'bundle_id': 'demo.bundle'})
        self.assertEqual(win['capture_method'], ['WGC'])

    def test_windowed_resize_preserves_supported_geometry_and_target(self):
        from dataclasses import replace
        from ok.device.macos import prepare_window

        full = replace(self.window, rect=(100, 200, 1920, 1080))
        resolution = {'ratio': '16:9', 'min_size': (1600, 900),
                      'resize_to': [(2560, 1440), (1920, 1080), (1600, 900)]}
        self.api.visible_area.return_value = (0, 30, 2560, 1340)
        self.api.windows.side_effect = [[self.window], [full]]
        self.assertTrue(prepare_window(self.capture, resolution, None, lambda: False))
        self.api.resize_window.assert_called_once_with(self.window, (100, 200, 1920, 1080))
        self.api.resize_window.reset_mock()
        self.api.windows.side_effect = None
        self.api.windows.return_value = [full]
        self.capture.window = full
        self.assertTrue(prepare_window(self.capture, resolution, None, lambda: False))
        self.assertFalse(prepare_window(self.capture, resolution, (1600, 900), lambda: True))
        self.api.windows.return_value = [replace(full, pid=99)]
        with self.assertRaises(RuntimeError):
            prepare_window(self.capture, resolution, (1600, 900), lambda: False)
        self.api.resize_window.assert_not_called()

    def test_window_stream_lifetime_is_the_binding_not_the_frame(self):
        source = self.api.window_stream.return_value
        self.capture.get_frame()
        self.capture.get_frame()
        self.api.window_stream.assert_called_once_with(self.window, self.capture.exit_event)
        self.assertGreaterEqual(source.read.call_count, 2)
        self.capture.close()
        self.capture.close()
        source.close.assert_called_once()
        self.assertIsNone(self.capture.get_frame())

    def test_retina(self):
        self.assertEqual(self.capture.get_frame().shape, (600, 800, 3))
        self.assertEqual(self.capture.get_abs_cords(50, 100), (125, 250))
        with self.assertRaises(ValueError):
            self.capture.get_abs_cords(800, 1)

    def test_native_title_bar_only_when_content_matches_target_ratio(self):
        from dataclasses import replace
        from ok.device.macos import bind, discover

        self.api.titled_content_height.side_effect = lambda w, h: h - 24
        config = {'macos': {'bundle_id': self.window.bundle_id}, 'supported_resolution': {'ratio': '16:9'}}
        with patch('ok.device.macos.native_api', return_value=self.api):
            for height, explicit, expected_top in ((384, None, 24), (360, None, 0), (430, None, 0),
                                                   (384, (0, 0, 0, 0), 0)):
                with self.subTest(height=height, explicit=explicit):
                    self.api.windows.return_value = [replace(self.window, rect=(100, 200, 640, height))]
                    self.api.window_stream.return_value.read.return_value = np.zeros((height * 2, 1280, 3), np.uint8)
                    spec = resolve_target(config)
                    if explicit is not None:
                        spec['insets'] = explicit
                    device, = discover(spec).values()
                    cap, _ = bind(device, spec, threading.Event())
                    self.assertEqual(cap.get_frame().shape, ((height - expected_top) * 2, 1280, 3))
                    self.assertEqual(cap.get_abs_cords(10, 12), (105, 206 + expected_top))
                    self.assertEqual(device['height'], height - expected_top)

    def test_background_never_sends_mouse(self):
        self.capture.get_frame()
        self.api.foreground.return_value = False
        self.input = MacInteraction(self.capture, mode="auto", bindings={"confirm": "enter"})
        self.input.click(50, 100, name="confirm", down_time=0)
        self.assertEqual([c.args for c in self.api.key.call_args_list],
                         [(20, "enter", True), (20, "enter", False)])
        with self.assertRaises(RuntimeError):
            self.input.click(50, 100)
        self.api.mouse.assert_not_called()

    def test_identity_and_release(self):
        from dataclasses import replace
        self.capture.get_frame()
        self.input.send_key_down("w")
        self.api.windows.return_value = [replace(self.window, pid=21)]
        self.assertFalse(self.capture.connected())
        with self.assertRaises(RuntimeError):
            self.input.send_key_down("a")
        self.input.on_destroy()
        self.api.key.assert_called_with(20, "w", False, held=set())

    def test_pointer_never_falls_back_to_another_window(self):
        self.capture.get_frame()
        self.api.uncovered.return_value = False
        with self.assertRaises(RuntimeError):
            self.input.click(20, 30)
        self.api.mouse.assert_not_called()
        self.api.uncovered.return_value = True
        self.input.mouse_down(20, 30)
        self.api.foreground.return_value = False
        with self.assertRaises(RuntimeError):
            self.input.move(21, 31)
        self.input.release_inputs()
        self.api.mouse.assert_called_with('up', (110, 215), 'left', pid=20)
        self.assertFalse(self.input.has_held_inputs)

    def test_release_keeps_original_binding_until_all_sources_let_go(self):
        self.input.resolve_key = Mock(return_value='f')
        self.input.send_key_down('a')
        self.input.send_key_down('b')
        self.input.resolve_key.return_value = 'g'
        self.input.send_key_up('a')
        self.assertEqual(self.api.key.call_count, 1)
        self.input.send_key_up('b')
        self.assertEqual([c.args for c in self.api.key.call_args_list],
                         [(20, 'f', True), (20, 'f', False)])

    def _start_manager(self, config):
        for override in (
            patch('ok.device.DeviceManager.IS_MACOS', True),
            patch('ok.device.DeviceManager.IS_WINDOWS', False),
            patch('ok.device.DeviceManager.Config', side_effect=lambda _, defaults: defaults.copy()),
            patch('ok.device.DeviceManager.Handler'),
            patch('ok.device.macos.native_api', return_value=self.api),
        ):
            self.enterContext(override)
        manager = DeviceManager(config, threading.Event())
        self.addCleanup(manager.close)
        manager.do_refresh()
        manager.do_start(notify=False)
        return manager

    def test_manager_uses_existing_device_lifecycle(self):
        manager = self._start_manager({'windows': {'exe': 'Demo.exe'}})
        self.assertEqual(manager.get_preferred_device()['device'], 'macos')
        self.assertIsInstance(manager.capture_method, MacCapture)
        self.assertIsInstance(manager.interaction, MacInteraction)
        self.assertTrue(manager.device_connected())
        self.assertIsNone(manager.get_local_overlay_source())
        self.assertEqual(manager.get_preferred_capture(), 'ScreenCaptureKit')
        self.assertEqual(manager.capture_method.get_frame().shape[:2], (600, 800))
        self.api.windows.return_value = []
        manager.do_refresh()
        self.assertFalse(manager.device_connected())

    def test_pausing_and_starting_other_tasks_keep_the_picked_window(self):
        manager = self._start_manager({'macos': {'bundle_id': self.window.bundle_id}})
        capture = manager.capture_method
        selected = Mock()
        self.api.window_stream.return_value = selected
        capture.select_window()
        selected.input_blocked = True
        with self.assertRaises(RuntimeError):
            manager.interaction.send_key_down('a')
        self.api.key.assert_not_called()
        selected.input_blocked = False
        selected.read.return_value = np.zeros((600, 800, 3), np.uint8)
        manager.executor = Mock()
        for paused in (False, True, False):
            manager.executor.paused = paused
            manager.do_start(notify=False)
            self.assertIs(manager.capture_method, capture)
            self.assertIsNotNone(capture.get_frame())
        selected.present_picker.assert_called_once()
        selected.close.assert_not_called()
        manager.close()
        selected.close.assert_called_once()

    def test_active_refresh_cannot_redirect_input_to_reused_window(self):
        from dataclasses import replace
        manager = self._start_manager({'macos': {'bundle_id': self.window.bundle_id}})
        original = manager.interaction
        original.send_key_down('w')
        manager.executor = Mock(paused=False)
        self.api.windows.return_value = [replace(self.window, pid=21)]
        manager.do_refresh()
        manager.do_refresh()
        self.assertFalse(manager.device_connected())
        self.assertFalse(original.has_held_inputs)
        with self.assertRaises(RuntimeError):
            original.send_key_down('a')
        self.assertEqual([c.args for c in self.api.key.call_args_list],
                         [(20, 'w', True), (20, 'w', False)])
        manager.executor.paused = True
        manager.do_refresh()
        self.assertTrue(manager.device_connected())
        self.assertEqual(manager.capture_method.window.pid, 21)


@unittest.skipUnless(IS_MACOS, "requires Quartz")
class TestQuartz(unittest.TestCase):
    def test_input_uses_one_native_list_per_check_without_caching(self):
        from ok.device import macos_native as native
        from ok.device.playcover import InputBlocked
        w = Window(2, 20, 'demo', 'Demo', 'Demo', 'Main', (0, 0, 800, 600))
        device = MacInteraction(MacCapture(w, threading.Event(), native), mode='auto')
        with (patch.object(native, 'windows', side_effect=[[w], []]) as windows,
              patch.object(native, 'NSWorkspace') as ws, patch.object(native, 'accessible', return_value=True)):
            ws.sharedWorkspace.return_value.frontmostApplication.return_value.processIdentifier.return_value = 30
            self.assertTrue(device.keyboard())
            self.assertEqual(windows.call_count, 1)
            with self.assertRaisesRegex(InputBlocked, 'missing'):
                device.keyboard()
            self.assertEqual(windows.call_count, 2)

    def test_locked_session_never_retries_an_empty_list(self):
        from ok.device import macos_native as native
        from ok.device.playcover import InputBlocked
        w = Window(2, 20, 'demo', 'Demo', 'Demo', 'Main', (0, 0, 800, 600))
        device = MacInteraction(MacCapture(w, threading.Event(), native), mode='auto')
        with (patch.object(native.Q, 'CGSessionCopyCurrentDictionary', return_value={'CGSSessionScreenIsLocked': True}),
              patch.object(native.Q, 'CGWindowListCopyWindowInfo') as windows,
              patch.object(native, 'accessible', return_value=True)):
            with self.assertRaisesRegex(InputBlocked, 'locked'):
                device.keyboard()
            windows.assert_not_called()

    def test_overlay_requires_a_verified_hit_on_the_game(self):
        import ApplicationServices as ax
        from ok.device import macos_native as native
        target = Window(2, 20, 'demo', 'Demo', 'Demo', 'Main', (0, 0, 800, 600))
        overlay = dict(kCGWindowNumber=5, kCGWindowOwnerPID=50, kCGWindowLayer=10,
                       kCGWindowBounds=dict(X=0, Y=0, Width=800, Height=600))
        game = dict(overlay, kCGWindowNumber=2, kCGWindowOwnerPID=20, kCGWindowLayer=0)
        with (patch.object(native, '_visible', return_value=[overlay, game]),
              patch.object(ax, 'AXUIElementCreateSystemWide'),
              patch.object(ax, 'AXUIElementCopyElementAtPosition', return_value=(0, object())),
              patch.object(ax, 'AXUIElementGetPid', return_value=(0, 20)) as owner):
            self.assertTrue(native.uncovered(target, (100, 200)))
            owner.return_value = (0, 50)
            self.assertFalse(native.uncovered(target, (100, 200)))
            owner.return_value = (0, 20)
            overlay['kCGWindowLayer'] = 0
            self.assertFalse(native.uncovered(target, (100, 200)))

    def test_display_and_system_idle_assertions_are_balanced_when_nested(self):
        from Foundation import NSActivityIdleDisplaySleepDisabled, NSActivityIdleSystemSleepDisabled
        from ok.device import macos_native as native
        from ok.util.process import prevent_sleeping
        with patch.object(native, 'NSProcessInfo') as info, patch.object(native, '_power', threading.local()):
            process = info.processInfo.return_value
            process.beginActivityWithOptions_reason_.side_effect = ['outer', 'inner']
            prevent_sleeping(True)
            prevent_sleeping(True)
            expected = NSActivityIdleDisplaySleepDisabled | NSActivityIdleSystemSleepDisabled
            self.assertEqual([c.args[0] for c in process.beginActivityWithOptions_reason_.call_args_list],
                             [expected, expected])
            prevent_sleeping(False)
            process.endActivity_.assert_called_once_with('inner')
            prevent_sleeping(False)
            prevent_sleeping(False)
            self.assertEqual([c.args for c in process.endActivity_.call_args_list], [('inner',), ('outer',)])

    def test_another_front_window_of_same_process_is_not_the_target(self):
        from ok.device import macos_native as native
        target = Window(2, 20, 'demo', 'Demo', 'Demo', 'Main', (0, 0, 800, 600))
        with patch.object(native, 'NSWorkspace') as workspace, patch.object(native, 'windows') as visible:
            workspace.sharedWorkspace.return_value.frontmostApplication.return_value.processIdentifier.return_value = 20
            visible.return_value = [Window(1, 20, 'demo', 'Demo', 'Demo', 'Other', (0, 0, 400, 300)), target]
            self.assertIsNone(native.foreground(target))
            workspace.sharedWorkspace.return_value.frontmostApplication.return_value.processIdentifier.return_value = 99
            self.assertIsNone(native.foreground(target))
            visible.return_value = [target]
            self.assertIs(native.foreground(target), False)
            workspace.sharedWorkspace.return_value.frontmostApplication.return_value.processIdentifier.return_value = 20
            self.assertTrue(native.foreground(target))

    def test_missing_active_app_requires_verified_target_before_retry(self):
        from ok.device import macos_native as native
        from ok.device.macos import MacFocusPending
        target = Window(2, 20, 'demo', 'Demo', 'Demo', 'Main', (0, 0, 800, 600))
        with patch.object(native, 'NSWorkspace') as workspace, patch.object(native, 'windows') as visible:
            workspace.sharedWorkspace.return_value.frontmostApplication.return_value = None
            visible.return_value = []
            self.assertIsNone(native.foreground(target, report_transition=True))
            visible.return_value = [target]
            self.assertIsNone(native.foreground(target))
            with self.assertRaises(MacFocusPending):
                native.foreground(target, report_transition=True)

    def test_keyboard_events_keep_modifier_state_and_target_pid(self):
        from ok.device import macos_native as native
        q = native.Q
        with patch.object(q, 'CGEventPostToPid') as post, patch.object(q, 'CGEventPost') as global_post:
            native.key(42, 'shift', True)
            native.key(42, 'w', True, held={'shift'})
            native.key(42, 'shift', False)
            native.text(42, '测')
            global_post.assert_not_called()
            self.assertEqual([call.args[0] for call in post.call_args_list], [42]*5)
            flags = [q.CGEventGetFlags(call.args[1]) for call in post.call_args_list]
            self.assertEqual(flags, [q.kCGEventFlagMaskShift]*2 + [0]*3)

    def test_shortcuts_ignore_injected_keys_and_other_windows(self):
        from ok.device import macos_native as native
        q = native.Q
        target, callback = Mock(), Mock(return_value=True)
        from pynput._util.darwin import ListenerMixin
        listener = native.physical_key_listener(lambda: target, ['a'], callback)
        self.assertIs(type(listener)._run, ListenerMixin._run)
        intercept = listener._intercept
        event = q.CGEventCreateKeyboardEvent(None, native.KEYCODES['a'], True)
        target.is_foreground.return_value = True
        q.CGEventSetIntegerValueField(event, q.kCGEventSourceUnixProcessID, 7)
        self.assertIs(intercept(q.kCGEventKeyDown, event), event)
        target.is_foreground.return_value = False
        q.CGEventSetIntegerValueField(event, q.kCGEventSourceUnixProcessID, 0)
        self.assertIs(intercept(q.kCGEventKeyDown, event), event)
        callback.assert_not_called()
        target.is_foreground.return_value = True
        self.assertIsNone(intercept(q.kCGEventKeyDown, event))
        target.is_foreground.return_value = False
        self.assertIs(intercept(q.kCGEventKeyUp, event), event)
        self.assertEqual([call.args for call in callback.call_args_list], [('a', True), ('a', False)])
