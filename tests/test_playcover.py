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
        self.profile.write_bytes(plistlib.dumps(dict(data, buttonModels=[{'keyName': 'F2', 'transform': {}}])))
        self.reload = Mock()

    def session(self, bundle='demo'):
        return mapping_session(self.profile, bundle, self.reload, folder=self.root)

    def test_stop_restores_original_bytes(self):
        with self.assertRaises(StopSignal), self.session():
            self.assertEqual(self.target.read_bytes(), self.profile.read_bytes())
            raise StopSignal()
        self.assertEqual(self.target.read_bytes(), self.original)
        self.assertEqual(self.reload.call_count, 2)

    def test_scoped_button_restores_both_layers_on_stop(self):
        from ok.device.playcover import mapped_button
        with self.session() as verify:
            with self.assertRaises(StopSignal), mapped_button(verify, self.profile, 'f2', .2, .7, self.reload) as check:
                check()
                button = plistlib.loads(self.target.read_bytes())['buttonModels'][0]
                self.assertEqual(button['transform']['xCoord'], .2)
                self.assertEqual(button['transform']['yCoord'], .7)
                raise StopSignal()
            verify()
            self.assertEqual(self.target.read_bytes(), self.profile.read_bytes())
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_scoped_scroll_preserves_stick_size_and_restores_both_layers(self):
        from ok.device.playcover import mapped_button
        data = plistlib.loads(self.profile.read_bytes())
        data['joystickModel'] = [{'keyName': 'Keyboard', 'transform': {'size': 25}}]
        self.profile.write_bytes(plistlib.dumps(data))
        with self.session() as verify:
            with mapped_button(verify, self.profile, None, .4, .6, self.reload) as check:
                _, current = check()
                self.assertEqual(plistlib.loads(current)['joystickModel'][0]['transform'],
                                 {'size': 25, 'xCoord': .4, 'yCoord': .6})
            verify()
        self.assertEqual(self.target.read_bytes(), self.original)

    def test_scoped_button_preserves_external_change(self):
        from ok.device.playcover import mapped_button
        with self.session() as verify:
            with mapped_button(verify, self.profile, 'f2', .3, .4, self.reload) as check:
                self.target.write_bytes(b'external')
                with self.assertRaises(InputBlocked):
                    check()
        self.assertEqual(self.target.read_bytes(), b'external')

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
        self.api.window_stream.return_value.read.return_value = np.zeros((600, 800, 3), np.uint8)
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

    def test_scroll_reverses_one_touch_and_releases_on_stop(self):
        with patch.object(self.device, '_wait', return_value=True):
            self.device._scroll_touch(-1)
        self.assertEqual(self.events(), [(42, 'down', True), (42, 'up', True),
                                         (42, 'down', False), (42, 'up', False)])
        with patch.object(self.device, '_wait', side_effect=[True, StopSignal()]):
            with self.assertRaises(StopSignal):
                self.device._scroll_touch(1)
        self.assertFalse(self.device.has_held_inputs)

    def test_background_scroll_uses_application_scale_and_never_moves_cursor(self):
        self.device.profile = 'test.playmap'
        self.device._verify = Mock()
        self.device.scroll_stick = (8, 60)
        with (patch('ok.device.macos.mapped_button') as binding,
              patch.object(self.device, '_wait', return_value=True),
              self.device.mapped_pointer('f2', ('m',))):
            self.device.scroll(400, 150, -12)
            self.assertEqual(binding.call_args.args[2:5], (None, .5, .25))
            self.assertEqual(binding.call_args.kwargs['stick_size'], 45)
            self.assertEqual(len(self.events()), 8)
        self.api.mouse.assert_not_called()
        self.api.scroll.assert_not_called()

    def test_only_background_mapped_clicks_budget_both_keymap_reloads(self):
        self.device.profile = 'test.playmap'
        self.assertEqual(self.device.pointer_setup_budget(3), 0)
        with self.device.mapped_pointer('f2'):
            self.assertAlmostEqual(self.device.pointer_setup_budget(3), 3 * (2 * (.08 + .45) + .6))
            self.api.foreground.return_value = True
            self.assertEqual(self.device.pointer_setup_budget(3), 0)

    def test_missing_sample_requires_fresh_same_identity(self):
        self.api.windows.reset_mock()
        self.api.windows.side_effect = [[], [self.capture.window]]
        with self.assertLogs('ok.device.macos', level='WARNING') as logs:
            self.assertFalse(self.device._guard())
        self.assertEqual(self.api.windows.call_count, 2)
        self.assertIn("window=9", " ".join(logs.output))
        self.assertIn("pid=42", " ".join(logs.output))
        self.api.key.assert_not_called()

    def test_scoped_coordinates_background_only(self):
        self.device.profile = 'test.playmap'
        self.device._verify = Mock()
        with patch('ok.device.macos.mapped_button') as button:
            with self.device.mapped_pointer('f2', ('m',)):
                self.device.click(400, 150, down_time=0)
                self.assertEqual(button.call_args.args[2:5], ('f2', .5, .25))
                self.assertEqual(self.events(), [(42, 'f2', True), (42, 'f2', False)])
                with self.assertRaises(ValueError):
                    self.device.click(801, 100)
                self.assertEqual(button.call_count, 1)
            self.assertFalse(self.device.mapped_pointer_enabled)
        self.api.mouse.assert_not_called()

    def test_recheck_does_not_approve_a_new_owner_or_send_to_a_stale_point(self):
        from dataclasses import replace
        target = self.capture.window
        self.api.windows.side_effect = [[], [replace(target, pid=43)]]
        with self.assertRaisesRegex(InputBlocked, 'PID changed'):
            self.device.send_key_down('x')
        self.api.windows.reset_mock()
        self.api.windows.side_effect = [[], [target]]
        with self.assertRaisesRegex(InputBlocked, 'missing'):
            self.device._guard((120, 160))
        self.assertEqual(self.api.windows.call_count, 1)
        self.api.key.assert_not_called()
        self.api.mouse.assert_not_called()

    def test_repeated_absence_stops_after_one_recheck(self):
        self.api.windows.reset_mock()
        self.api.windows.side_effect = [[], [], [self.capture.window]]
        with self.assertRaisesRegex(InputBlocked, 'missing'):
            self.device.send_key_down('x')
        self.assertEqual(self.api.windows.call_count, 2)
        self.api.key.assert_not_called()

    def test_stop_during_missing_sample_is_not_retried(self):
        self.api.windows.reset_mock()
        self.api.windows.side_effect = [[], [self.capture.window]]
        with patch.object(self.capture.exit_event, 'wait', return_value=True), self.assertRaises(InputBlocked):
            self.device.send_key_down('x')
        self.assertEqual(self.api.windows.call_count, 1)
        self.api.key.assert_not_called()

    def test_changed_identity_does_not_wait_for_replacement(self):
        from dataclasses import replace
        w = self.capture.window
        for windows, reason in (
            ([replace(w, pid=33)], 'PID changed'),
            ([replace(w, bundle_id='other')], 'bundle changed'),
            ([replace(w, rect=(10, 0, 800, 600))], 'bounds changed'),
            ([replace(w, id=10), w], 'front window changed'),
            ([replace(w, id=10)], 'front window changed'),
        ):
            with self.subTest(reason=reason):
                self.api.windows.side_effect = [windows, [w]]
                with self.assertRaisesRegex(InputBlocked, reason):
                    self.device.send_key_down('x')
        self.api.key.assert_not_called()

    def test_missing_sample_while_held_releases_without_retry(self):
        self.device.send_key_down('x')
        self.api.windows.side_effect = [[], [self.capture.window]]
        with self.assertRaisesRegex(InputBlocked, 'missing'):
            self.device.keyboard()
        self.device.release_inputs()
        self.assertEqual(self.events(), [(42, 'f3', True), (42, 'f3', False)])

    def test_each_turn_wait_tick_checks_one_snapshot(self):
        self.api.windows.reset_mock()
        self.assertTrue(self.device._wait(.005, keyboard=True))
        self.api.windows.assert_called_once()

    def test_window_loss_during_turn_still_releases_without_replay(self):
        def lose_target(*args, **kwargs):
            self.api.windows.return_value = []

        self.api.key.side_effect = lose_target
        with self.assertRaisesRegex(InputBlocked, 'missing'):
            self.device.move_relative(100, 0)
        self.assertEqual(self.events(), [(42, 'right', True), (42, 'right', False)])
        self.assertFalse(self.device.has_held_inputs)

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

    def test_shutdown_only_reloads_restored_map_for_same_visible_owner(self):
        from dataclasses import replace
        self.capture.exit_event.set()
        with self.assertRaises(InputBlocked):
            self.device.send_key_down("x")
        with patch("ok.device.macos.time.sleep"):
            self.device._reload_profile(restoring=True)
            self.api.windows.return_value = [replace(self.capture.window, pid=43)]
            with self.assertRaises(InputBlocked):
                self.device._reload_profile(restoring=True)
        self.assertEqual(self.events(), [(42, "]", True), (42, "]", False)])
        self.assertAlmostEqual(self.device.input_setup_seconds, .53)
        self.api.mouse.assert_not_called()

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
