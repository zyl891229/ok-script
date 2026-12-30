"""Offline ScreenCaptureKit lifecycle tests. Never present the system picker."""
import threading
import unittest
from unittest.mock import Mock, patch

import numpy as np

from ok.device.macos import Window
from ok.util.os_support import IS_MACOS

if IS_MACOS:
    from ok.device import macos_stream as sck


@unittest.skipUnless(IS_MACOS, 'ScreenCaptureKit')
class ScreenStreamTests(unittest.TestCase):
    def setUp(self):
        self.target = Window(12, 41, 'demo.game', 'Demo', 'Demo', '', (50, 100, 640, 360))
        self.source = sck.WindowStream(self.target, threading.Event())
        self.addCleanup(self.source.close)
        self.window = Mock()
        self.window.windowID.return_value = self.target.id
        owner = self.window.owningApplication.return_value
        owner.processID.return_value = self.target.pid
        owner.bundleIdentifier.return_value = self.target.bundle_id
        self.selection = Mock()
        self.selection.style.return_value = sck.SC.SCShareableContentStyleWindow
        self.selection.includedWindows.return_value = [self.window]

    def test_user_filter_skips_full_screen_permission_and_enumeration(self):
        with patch.object(self.source, '_attach') as attach, patch.object(sck.Q, 'CGPreflightScreenCaptureAccess') as access:
            self.source.accept_selection(self.selection)
            self.source.accept_selection(self.selection)
            attach.assert_called_once_with(self.selection)
            access.assert_not_called()

    def test_picker_rejects_displays_other_processes_and_reused_ids(self):
        with patch.object(self.source, '_attach') as attach:
            self.selection.style.return_value = sck.SC.SCShareableContentStyleDisplay
            with self.assertRaises(ValueError):
                self.source.accept_selection(self.selection)
            self.selection.style.return_value = sck.SC.SCShareableContentStyleWindow
            for windows in ([], [self.window, self.window]):
                self.selection.includedWindows.return_value = windows
                with self.assertRaises(ValueError):
                    self.source.accept_selection(self.selection)
            self.selection.includedWindows.return_value = [self.window]
            self.window.owningApplication.return_value.processID.return_value = 99
            with self.assertRaises(ValueError):
                self.source.accept_selection(self.selection)
            attach.assert_not_called()

    def test_missing_permission_never_requests_global_access(self):
        with patch.object(sck.Q, 'CGPreflightScreenCaptureAccess', return_value=False):
            with self.assertRaises(PermissionError):
                self.source.read()
        self.assertFalse(self.source.started)

    def test_cancelled_picker_does_not_fall_back_to_global_capture(self):
        with (patch.object(sck, 'SC') as system, patch.object(sck, 'NSOperationQueue') as queues,
              patch.object(sck.Q, 'CGPreflightScreenCaptureAccess') as access):
            picker = system.SCContentSharingPicker.sharedPicker.return_value
            picker.isActive.return_value = False
            picker.maximumStreamCount.return_value = 1
            queues.mainQueue.return_value.addOperationWithBlock_.side_effect = lambda fn: fn()
            self.source.present_picker()
            self.assertIsNone(self.source.read())
            observer = self.source.picker
            observer.contentSharingPicker_didCancelForStream_(picker, None)
            self.assertIsNone(self.source.picker)
            picker.removeObserver_.assert_called_once_with(observer)
            picker.setMaximumStreamCount_.assert_called_with(1)
            with self.assertRaisesRegex(RuntimeError, 'cancelled'):
                self.source.read()
            access.assert_not_called()

    def test_waiter_rejects_cached_frames_and_ignores_late_callbacks(self):
        self.source.started = True
        stream = self.source.stream = object()
        self.source.publish(stream, 'old')
        with patch.object(sck, 'STREAM_FRAME_TIMEOUT', .01):
            self.assertIsNone(self.source.read())
        with patch.object(sck, '_copy_bgr', side_effect=lambda b: b):
            with patch.object(self.source.condition, 'wait', side_effect=lambda _: self.source.publish(stream, 'new')):
                self.assertEqual(self.source.read(), 'new')
        self.source.close()
        self.source.publish(stream, 'late')
        self.assertIsNone(self.source.buffer)
        self.assertIsNone(self.source.read())

    def test_stop_invalidates_buffer_and_prevents_automatic_restart(self):
        self.source.started = True
        stream = self.source.stream = object()
        self.source.publish(stream, 'old')
        self.source.fail(stream, 'user stopped')
        self.source.publish(stream, 'late')
        self.assertIsNone(self.source.buffer)
        with self.assertRaisesRegex(RuntimeError, 'user stopped'):
            self.source.read()

    def test_padded_rows_and_independent_bgr_copies(self):
        raw = bytearray([1, 2, 3, 255, 0, 0, 0, 0, 4, 5, 6, 255, 0, 0, 0, 0])
        with patch.object(sck, 'Q') as q:
            q.CVPixelBufferGetPixelFormatType.return_value = q.kCVPixelFormatType_32BGRA
            q.CVPixelBufferLockBaseAddress.return_value = 0
            q.CVPixelBufferGetWidth.return_value = 1
            q.CVPixelBufferGetHeight.return_value = 2
            q.CVPixelBufferGetBytesPerRow.return_value = 8
            q.CVPixelBufferGetBaseAddress.return_value.as_buffer.return_value = raw
            result = sck._copy_bgr(object())
            q.CVPixelBufferUnlockBaseAddress.assert_called_once()
        raw[0] = 100
        np.testing.assert_array_equal(result, [[[1, 2, 3]], [[4, 5, 6]]])

    def test_transport_interruption_retries_only_the_original_filter_once(self):
        self.source.started = True
        stream = self.source.stream = object()
        self.source._filter = self.selection
        self.source._picked = True
        shutdown = self.source._shutdown = Mock()
        error = Mock()
        error.domain.return_value = sck.SC.SCStreamErrorDomain
        error.code.return_value = sck.SC.SCStreamErrorFailedApplicationConnectionInterrupted
        self.source.fail(stream, error)
        self.assertTrue(self.source.input_blocked)
        self.assertGreater(self.source._resume_at, 0)
        self.source._resume_at = 0
        replacement = object()

        def attach(selection):
            self.assertIs(selection, self.selection)
            self.source.stream = replacement

        def on_wait(_):
            self.source.publish(stream, 'old')
            self.assertIsNone(self.source.buffer)
            self.source.publish(replacement, 'new')

        with (patch.object(self.source, '_attach', side_effect=attach),
              patch.object(sck, '_copy_bgr', side_effect=lambda b: b),
              patch.object(sck.threading, 'current_thread', return_value=Mock()),
              patch.object(self.source.condition, 'wait', side_effect=on_wait)):
            self.assertEqual(self.source.read(), 'new')
        shutdown.assert_called_once()
        self.source.fail(replacement, error)
        with self.assertRaises(RuntimeError):
            self.source.read()

    def test_stable_replacement_rearms_only_transport_recovery(self):
        self.source._retried = True
        stream = self.source.stream = object()
        for _ in range(29):
            self.source.publish(stream, 'sample')
        self.assertTrue(self.source._retried)
        self.source.publish(stream, 'sample')
        self.assertFalse(self.source._retried)
        self.source.fail(stream, 'user stopped')
        self.assertFalse(self.source.retry_pending)
