import threading
import unittest
from unittest.mock import MagicMock, patch

from ok.device.DeviceManager import DeviceManager
from ok.util.handler import ExitEvent, Handler
from ok.util.os_support import IS_MACOS, IS_WINDOWS


@unittest.skipUnless(IS_WINDOWS or IS_MACOS, 'native desktop tracking')
class TestWindowUpdate(unittest.TestCase):
    def test_target_change_invalidates_previous_window_before_refresh(self):
        if IS_MACOS:
            self._check_mac_target_change()
        else:
            self._check_windows_class_change()

    def _check_mac_target_change(self):
        from ok.device.macos import Window
        api = MagicMock()
        api.windows.return_value = [
            Window(i, i + 10, label, label, label, 'Window', (0, 0, 800, 600))
            for i, label in enumerate(('first', 'second'), 1)
        ]
        with (patch('ok.device.macos.native_api', return_value=api),
              patch('ok.device.DeviceManager.Handler'),
              patch('ok.device.DeviceManager.Config', side_effect=lambda _, value: value.copy())):
            dm = DeviceManager({'macos': {'bundle_id': 'first'}}, threading.Event())
            self.addCleanup(dm.close)
            dm.handler.thread = threading.current_thread()
            dm.ensure_capture({'macos': {'bundle_id': 'first'}})
            first = dm.capture_method
            self.assertEqual(first.window.id, 1)
            dm.update_capture({'macos': {'bundle_id': 'second'}})
            self.assertTrue(first.closed)
            self.assertEqual(dm.capture_method.window.id, 2)
            self.assertNotIn('mac_1', dm.device_dict)

    def _check_windows_class_change(self):
        from ok.device.capture_methods.hwnd_window import HwndWindow
        win = object.__new__(HwndWindow)
        win.frame_width = 0
        win.frame_height = 0
        win.frame_aspect_ratio = 0
        win.hwnd = 123
        win.hwnd_class = 'UnrealWindow'
        win.top_hwnd_class = None

        seen = {}

        def fake_do_update_window_size():
            seen['exe_names'] = list(win.exe_names)
            seen['hwnd_class'] = win.hwnd_class
            seen['top_hwnd_class'] = win.top_hwnd_class
            seen['hwnd_before_find'] = win.hwnd

        win.do_update_window_size = fake_do_update_window_size

        win.update_window(
            title=None,
            exe_name=['NTEGame.exe'],
            frame_width=0,
            frame_height=0,
            player_id=-1,
            hwnd_class='Qt51517QWindowOwnDC',
            top_hwnd_class=['Qt51517QWindowToolSaveBitsOwnDC'],
        )

        self.assertEqual(seen['exe_names'], ['NTEGame.exe'])
        self.assertEqual(seen['hwnd_class'], 'Qt51517QWindowOwnDC')
        self.assertEqual(seen['top_hwnd_class'], ['Qt51517QWindowToolSaveBitsOwnDC'])
        self.assertEqual(seen['hwnd_before_find'], 0)


class TestDeviceManagerEnsureCaptureSync(unittest.TestCase):
    @patch("ok.device.DeviceManager.IS_WINDOWS", True)
    def test_ensure_capture_waits_for_do_start_on_handler_thread(self):
        exit_event = ExitEvent()
        handler = Handler(exit_event, name='TestRefreshAdb', daemon=True)
        try:
            dm = object.__new__(DeviceManager)
            dm.exit_event = exit_event
            dm.handler = handler
            dm.config = {'selected_hwnd': 0, 'preferred': '', 'pc_full_path': '', 'capture': 'WGC', 'interaction': ''}
            dm.device_dict = {}
            dm.resolution_dict = {}
            dm._device = None
            dm.windows_capture_config = {
                'exe': ['HTGame.exe'],
                'hwnd_class': 'UnrealWindow',
                'capture_method': ['WGC', 'BitBlt_RenderFull'],
                'interaction': ['PostMessage'],
            }
            dm.child_session_config = None
            dm.in_child_session = False
            dm.hwnd_window = MagicMock(width=1280, height=720)

            started_on_handler = []

            def fake_update_pc_device():
                dm.device_dict['pc_999'] = {
                    'imei': 'pc_999',
                    'device': 'windows',
                    'connected': True,
                    'real_hwnd': 999,
                    'exe': ['NTEGame.exe'],
                }
                return 'pc_999'

            def fake_do_start(notify=True):
                started_on_handler.append(
                    (
                        threading.current_thread() is handler.thread,
                        dm.config.get('preferred'),
                        dm.windows_capture_config.get('hwnd_class'),
                    )
                )

            dm.update_pc_device = fake_update_pc_device
            dm.do_start = fake_do_start

            dm.ensure_capture({
                'windows': {
                    'exe': ['NTEGame.exe'],
                    'hwnd_class': 'Qt51517QWindowOwnDC',
                    'top_hwnd_class': ['Qt51517QWindowToolSaveBitsOwnDC'],
                    'interaction': 'PostMessage',
                    'capture_method': 'WGC',
                }
            })

            self.assertTrue(started_on_handler)
            self.assertEqual(
                started_on_handler[-1],
                (True, 'pc_999', 'Qt51517QWindowOwnDC'),
            )
            dm.hwnd_window.do_update_window_size.assert_called()
        finally:
            exit_event.set()
            handler.join(timeout=2)


if __name__ == '__main__':
    unittest.main()
