"""Synthetic keymaps and window snapshots only. Never touch the user's PlayCover directory."""
import plistlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np

from ok.device.macos import MacCapture, MacInteraction, Window
from ok.device.playcover import InputBlocked, mapping_session, movement_keys
from ok.task.exceptions import TaskDisabledException


class StopSignal(TaskDisabledException):
    pass


class ProfileTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.profile = self.root / 'sample.playmap'
        self.target = self.root / 'local.plist'
        self.config = self.root / '.config.plist'
        ref = {'relative': self.target.as_uri()}
        self.config.write_bytes(plistlib.dumps(dict(defaultKm=ref, keymapOrder=[ref])))
        data = dict(bundleIdentifier='demo', version='2', buttonModels=[], joystickModel=[],
                    mouseAreaModel=[], draggableButtonModels=[])
        self.original = plistlib.dumps(data, fmt=plistlib.FMT_BINARY)
        self.target.write_bytes(self.original)
        self.profile.write_bytes(plistlib.dumps(dict(data, buttonModels=[{'keyName': 'F2'}])))
        self.reload = Mock()

    def session(self, bundle='demo'):
        return mapping_session(self.profile, bundle, self.reload, folder=self.root)

    def test_stop_restores_original_bytes(self):
        with self.assertRaises(StopSignal), self.session():
            self.assertEqual(self.target.read_bytes(), self.profile.read_bytes())
            raise StopSignal()
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.reload.call_count, 2)

    def test_target_loss_during_reload_restores_original(self):
        self.reload.side_effect = InputBlocked('lost')
        with self.assertRaises(InputBlocked), self.session():
            self.fail('must not run')
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_existing_profile_stays_in_place(self):
        self.target.write_bytes(self.profile.read_bytes())
        with self.session():
            pass
        self.reload.assert_called_once()
        self.assertEqual(self.target.read_bytes(), self.profile.read_bytes())

    def test_unrelated_bundle_custom_and_ambiguous_profiles_are_untouched(self):
        with self.assertRaises(InputBlocked), self.session('other'):
            self.fail()
        data = plistlib.loads(self.original)
        custom = plistlib.dumps(dict(data, joystickModel=[{'name': 'existing'}]))
        self.target.write_bytes(custom)
        with self.assertRaises(InputBlocked), self.session():
            self.fail()
        self.assertEqual(self.target.read_bytes(), custom)
        self.target.write_bytes(self.original)
        self.config.write_bytes(plistlib.dumps({'keymapOrder': []}))
        with self.assertRaises(InputBlocked), self.session():
            self.fail()
        self.reload.assert_not_called()

    def test_external_change_preserves_backup(self):
        with self.session() as verify:
            self.target.write_bytes(b'external edit')
            with self.assertRaises(InputBlocked):
                verify()
        self.assertEqual(self.target.read_bytes(), b'external edit')
        self.assertIn(self.original, [p.read_bytes() for p in self.root.iterdir() if p.is_file()])

    def test_symlink_is_not_followed(self):
        other = self.root / 'other.plist'
        self.target.rename(other)
        self.target.symlink_to(other)
        with self.assertRaises(InputBlocked), self.session():
            self.fail()
        self.assertEqual(other.read_bytes(), self.original)

    def test_stale_backup_cannot_be_overwritten(self):
        backup = self.root / '.local.plist.ok-script-backup'
        backup.write_bytes(b'previous session')
        with self.assertRaises(InputBlocked), self.session():
            self.fail()
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(backup.read_bytes(), b'previous session')
        self.reload.assert_not_called()


class RoutingTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        window = Window(9, 42, 'demo', 'Demo', 'Demo', '', (0, 0, 800, 600))
        self.api.windows.return_value = [window]
        self.api.foreground.return_value = False
        self.api.frame.return_value = np.zeros((600, 800, 3), np.uint8)
        self.capture = MacCapture(window, threading.Event(), self.api)
        self.capture.get_frame()
        self.device = MacInteraction(self.capture, mode='auto', bindings={'mouse:left': 'f2', 'x': 'f3'},
                                     camera=('up', 'right', 'down', 'left'), movement=('i', 'l', 'k', 'j'))
        self.task = Mock(paused=False)
        self.task.executor.paused = False
        self.task.executor.interaction = self.device
        self.enterContext(self.device.input_session(self.task))
        self.addCleanup(self.device.on_destroy)

    def events(self):
        return [c.args for c in self.api.key.call_args_list]

    def test_keyboard_and_mouse_follow_focus(self):
        self.device.click(down_time=0)
        self.device.send_key('x', 0)
        self.api.mouse.assert_not_called()
        self.assertEqual(self.events(), [(42, 'f2', True), (42, 'f2', False), (42, 'f3', True), (42, 'f3', False)])
        self.api.foreground.return_value = True
        self.device.click(80, 70, down_time=0)
        self.assertEqual(self.api.mouse.call_count, 3)
        self.device.send_key('x', 0)
        self.assertEqual(self.events()[-1], (42, 'x', False))

    def test_hold_releases_original_key_even_after_focus_change(self):
        self.device.mouse_down()
        self.api.foreground.return_value = True
        self.device.mouse_up()
        self.assertEqual(self.events(), [(42, 'f2', True), (42, 'f2', False)])
        self.api.mouse.assert_not_called()

    def test_motion_and_camera(self):
        self.assertEqual(movement_keys(80, 90, self.device.movement), ('k', 'l'))
        self.assertEqual(movement_keys(0, 0, self.device.movement), ())
        self.device.move_direction(-1, -1, 0)
        self.assertEqual(self.events(), [(42, 'i', True), (42, 'j', True), (42, 'j', False), (42, 'i', False)])
        with patch.object(self.device, '_wait', return_value=True):
            self.device.move_relative(450, 1)
        self.assertEqual(self.events()[4:], [(42, 'right', True), (42, 'right', False)] * 3)
        self.api.mouse.assert_not_called()

    def test_cancel_chord_releases_in_reverse_order(self):
        with patch.object(self.device, 'watch', side_effect=StopSignal()), self.assertRaises(StopSignal):
            self.device.move_direction(1, 1, .4)
        self.assertEqual(self.events()[-2:], [(42, 'l', False), (42, 'k', False)])
        self.assertFalse(self.device.has_held_inputs)

    def test_wait_for_pointer_keeps_monitoring(self):
        def resume():
            self.api.mouse.assert_not_called()
            self.api.foreground.return_value = True
        with patch.object(self.device, 'watch', side_effect=resume) as watch:
            self.device.click(80, 70, down_time=0)
        watch.assert_called()
        self.api.key.assert_not_called()
        self.assertEqual(self.api.mouse.call_count, 3)

    def test_background_rejects_unknown_input_without_activation(self):
        self.device.mode = 'background'
        self.api.foreground.return_value = True
        with self.assertRaises(InputBlocked):
            self.device.click(30, 10)
        self.api.mouse.assert_not_called()
        self.api.activate.assert_not_called()

    def test_stop_during_wait_never_replays(self):
        with patch.object(self.device, 'watch', side_effect=StopSignal()), self.assertRaises(StopSignal):
            self.device.swipe(5, 5, 60, 50, 300)
        self.api.mouse.assert_not_called()
        self.api.key.assert_not_called()

    def test_lost_target_stops_instead_of_waiting(self):
        self.api.windows.return_value = []
        with self.assertRaises(InputBlocked):
            self.device.send_key_down('x')
        self.api.key.assert_not_called()

    def test_focus_change_during_keyboard_turn_does_not_replay_as_drag(self):
        def focus(*args, **kwargs):
            self.api.foreground.return_value = True
        self.api.key.side_effect = focus
        self.device.move_relative(380, 0)
        self.assertEqual(self.events(), [(42, 'right', True), (42, 'right', False)])
        self.api.mouse.assert_not_called()

    def test_calibrated_camera_waits_for_feedback_before_a_second_pulse(self):
        self.device.camera_step = 300
        with patch.object(self.device, '_wait', return_value=True):
            self.device.move_relative(-600, 0)
        self.assertEqual(self.events(), [(42, 'left', True), (42, 'left', False)])

    def test_focus_change_during_drag_releases_only_the_target(self):
        self.api.foreground.return_value = True
        def switch(action, *args, **kwargs):
            if action == 'drag':
                self.api.foreground.return_value = False
        self.api.mouse.side_effect = switch
        self.device.move_relative(90, 0)
        self.assertEqual([c.args[0] for c in self.api.mouse.call_args_list], ['down', 'drag', 'up'])
        self.assertEqual(self.api.mouse.call_args.kwargs['pid'], 42)
        self.api.key.assert_not_called()

    def test_manual_stop_during_wait_never_activates_or_clicks(self):
        self.task.executor.check_enabled.side_effect = [None, None, StopSignal()]
        with self.assertRaises(StopSignal):
            self.device.click(13, 37)
        self.api.mouse.assert_not_called()
        self.api.activate.assert_not_called()

    def test_unknown_front_window_stops_all_input(self):
        self.api.foreground.return_value = None
        with self.assertRaises(InputBlocked):
            self.device.send_key('x')
        self.api.key.assert_not_called()

    def test_transient_workspace_gap_rechecks_before_posting(self):
        from ok.device.macos import MacFocusPending
        self.api.foreground.side_effect = [MacFocusPending(), False, False]
        with patch.object(self.device, 'watch') as watch:
            self.device.send_key('x', 0)
        watch.assert_called_once()
        self.assertEqual(self.events(), [(42, 'f3', True), (42, 'f3', False)])
        self.api.mouse.assert_not_called()
        self.api.activate.assert_not_called()

    def test_stop_during_workspace_gap_is_final(self):
        from ok.device.macos import MacFocusPending
        self.api.foreground.side_effect = MacFocusPending()
        with patch.object(self.device, 'watch', side_effect=StopSignal()), self.assertRaises(StopSignal):
            self.device.send_key('x')
        self.api.key.assert_not_called()

    def test_pointer_check_never_waits_or_resumes_to_background(self):
        from ok.device.macos import MacFocusError, MacFocusPending
        self.api.foreground.side_effect = MacFocusPending()
        with patch.object(self.device, 'watch') as watch, self.assertRaises(MacFocusError) as interrupted:
            self.device._guard((100, 100))
        watch.assert_not_called()
        self.api.foreground.side_effect = None
        self.assertFalse(self.device.can_resume_input(interrupted.exception))
        self.api.mouse.assert_not_called()

    def test_reload_rechecks_workspace_but_teardown_skips_unknown_target(self):
        from ok.device.macos import MacFocusPending
        self.api.foreground.side_effect = [MacFocusPending(), False]
        with patch('ok.device.macos.time.sleep'):
            self.device._reload_profile()
        self.assertEqual(self.events(), [(42, ']', True), (42, ']', False)])
        self.api.foreground.side_effect = None
        self.api.foreground.return_value = None
        with self.assertRaises(InputBlocked):
            self.device._reload_profile(restoring=True)
        self.assertEqual(len(self.events()), 2)

    def test_pending_focus_timeout_requires_recovery_without_posting(self):
        from ok.device.macos import MacFocusPending
        self.api.foreground.side_effect = MacFocusPending()
        with patch('ok.device.macos.time.monotonic', side_effect=[0, 1]), self.assertRaises(MacFocusPending):
            self.device.send_key_down('x')
        self.api.key.assert_not_called()
        self.api.foreground.side_effect = None
        self.assertTrue(self.device.can_resume_input(MacFocusPending()))
        self.assertFalse(self.device.can_resume_input(RuntimeError()))
        self.device.mode = 'foreground'
        self.assertFalse(self.device.can_resume_input(MacFocusPending()))

    def test_workspace_gap_with_held_input_unwinds_without_replay(self):
        from ok.device.macos import MacFocusPending
        self.api.foreground.side_effect = [False, False, MacFocusPending()]
        with self.assertRaises(MacFocusPending):
            self.device.send_key('x', .01)
        self.assertEqual(self.events(), [(42, 'f3', True), (42, 'f3', False)])
        self.assertFalse(self.device.has_held_inputs)

    def test_target_lost_during_workspace_gap_stops_before_retry(self):
        from ok.device.macos import MacFocusPending
        self.api.foreground.side_effect = [MacFocusPending(), False]
        with patch.object(self.device, 'watch', side_effect=lambda: setattr(self.api.windows, 'return_value', [])):
            with self.assertRaises(InputBlocked):
                self.device.send_key('x', 0)
        self.api.key.assert_not_called()

    def test_holding_during_pause_releases_and_preserves_the_task(self):
        def pause(*args, **kwargs):
            self.task.executor.paused = True
        self.api.key.side_effect = pause
        self.device.send_key('x', .4)
        self.assertEqual(self.events(), [(42, 'f3', True), (42, 'f3', False)])
        self.assertFalse(self.device.has_held_inputs)
        self.task.disable.assert_not_called()
