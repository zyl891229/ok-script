"""One ScreenCaptureKit stream per verified macOS window. Imported only on Darwin."""
import logging
import threading
import time
import weakref

import CoreMedia as CM
import dispatch
import numpy as np
import objc
import Quartz as Q
import ScreenCaptureKit as SC
from Foundation import NSDate, NSObject, NSOperationQueue, NSRunLoop

from ok.core.notifications import alert_error
from ok.device.macos import STREAM_FRAME_TIMEOUT

logger = logging.getLogger(__name__)


def _stop(stream, output, queue):
    # Unregister before interpreter teardown. Otherwise the system may call
    # into a Python delegate after Py_Finalize() has started.
    try:
        stream.removeStreamOutput_type_error_(output, SC.SCStreamOutputTypeScreen, None)
    finally:
        stream.stopCaptureWithCompletionHandler_(None)
    drained = threading.Event()
    dispatch.dispatch_async(queue, drained.set)
    drained.wait(.5)


def _matches(window, target):
    owner = window.owningApplication()
    return (window.windowID() == target.id and owner is not None and owner.processID() == target.pid
            and (not target.bundle_id or owner.bundleIdentifier() == target.bundle_id))


def _copy_bgr(buffer):
    if Q.CVPixelBufferGetPixelFormatType(buffer) != Q.kCVPixelFormatType_32BGRA:
        raise ValueError('Unexpected ScreenCaptureKit pixel format')
    flags = Q.kCVPixelBufferLock_ReadOnly
    if Q.CVPixelBufferLockBaseAddress(buffer, flags):
        raise RuntimeError('Could not lock screen buffer')
    try:
        width, height = Q.CVPixelBufferGetWidth(buffer), Q.CVPixelBufferGetHeight(buffer)
        stride = Q.CVPixelBufferGetBytesPerRow(buffer)
        if stride < width * 4:
            raise ValueError('Invalid ScreenCaptureKit row stride')
        data = Q.CVPixelBufferGetBaseAddress(buffer).as_buffer(stride * height)
        pixels = np.ndarray((height, width, 4), np.uint8, buffer=data, strides=(stride, 4, 1))
        return pixels[:, :, :3].copy()
    finally:
        Q.CVPixelBufferUnlockBaseAddress(buffer, flags)


class OKStreamOutput(NSObject, protocols=[objc.protocolNamed('SCStreamOutput'),
                                          objc.protocolNamed('SCStreamDelegate')]):
    def stream_didOutputSampleBuffer_ofType_(self, stream, sample, kind):
        owner = self.owner()
        if owner is None or kind != SC.SCStreamOutputTypeScreen:
            return
        try:
            info = CM.CMSampleBufferGetSampleAttachmentsArray(sample, False)
            if not info or info[0].get(SC.SCStreamFrameInfoStatus) != SC.SCFrameStatusComplete:
                return
            buffer = CM.CMSampleBufferGetImageBuffer(sample)
            if buffer is not None:
                owner.publish(stream, buffer)
        except Exception as exc:
            owner.fail(stream, exc)

    def stream_didStopWithError_(self, stream, error):
        owner = self.owner()
        if owner is not None:
            owner.fail(stream, error)


def _validate_selection(content_filter, target):
    if content_filter.style() != SC.SCShareableContentStyleWindow:
        raise ValueError('Choose a single game window, not a display or application')
    windows = content_filter.includedWindows()
    if len(windows) != 1 or not _matches(windows[0], target):
        raise ValueError('The shared window does not match the selected game window')


class OKWindowPicker(NSObject, protocols=[objc.protocolNamed('SCContentSharingPickerObserver')]):
    @objc.typedSelector(b'v@:@')
    def expire_(self, unused):
        if not self.detached:
            self.finish(None, 'The macOS window picker timed out', None)

    def contentSharingPicker_didUpdateWithFilter_forStream_(self, picker, content_filter, stream):
        self.finish(content_filter, None, stream)

    def contentSharingPicker_didCancelForStream_(self, picker, stream):
        self.finish(None, None, stream)

    def contentSharingPickerStartDidFailWithError_(self, error):
        self.finish(None, error, None)

    @objc.python_method
    def finish(self, content_filter, error, stream):
        def complete():
            owner = self.owner()
            if not owner or owner.picker is not self or (stream is not None and stream is not owner.stream):
                return
            try:
                if error is not None:
                    raise RuntimeError(str(error))
                if content_filter is None:
                    owner.fail(None, 'Window selection cancelled')
                else:
                    owner.accept_selection(content_filter)
            except Exception as exc:
                owner.fail(owner.stream, exc)
                alert_error(str(exc))
            finally:
                self.detach()

        NSOperationQueue.mainQueue().addOperationWithBlock_(complete)

    @objc.python_method
    def detach(self):
        if self.detached:
            return
        self.detached = True
        NSObject.cancelPreviousPerformRequestsWithTarget_(self)
        picker = SC.SCContentSharingPicker.sharedPicker()
        picker.removeObserver_(self)
        picker.setActive_(False)
        picker.setDefaultConfiguration_(self.previous_config)
        picker.setMaximumStreamCount_(self.previous_limit)
        owner = self.owner()
        if owner and owner.picker is self:
            owner.picker = None


class WindowStream:
    """Hold just the last complete surface. A read always waits for a new sample."""

    def __init__(self, target, exit_event):
        self.target = target
        self.exit_event = exit_event
        self.condition = threading.Condition()
        self.stream = self.output = self.queue = None
        self._shutdown = None
        self._filter = None
        self._picked = False
        self._request = None
        self._interrupted = self._retried = False
        self._resume_at = 0
        self.buffer = self.error = self.picker = None
        self.started = self.closed = False
        self.sequence = 0

    @property
    def input_blocked(self):
        return (self.closed or self.picker is not None or bool(self.error)
                or (self.started and self.buffer is None))

    @property
    def retry_pending(self):
        return self._interrupted or (self._retried and not self.started and not self.error)

    def present_picker(self):
        """Called only by the user's explicit Qt action, never by polling or refresh."""
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError('The system picker requires the application main thread')
        if not SC.SCContentFilter.instancesRespondToSelector_(b'includedWindows'):
            raise RuntimeError('This macOS version cannot verify the picked window. Allow Screen Recording instead.')
        picker = SC.SCContentSharingPicker.sharedPicker()
        with self.condition:
            if self.closed or self.exit_event.is_set():
                return
            if picker.isActive():
                raise RuntimeError('The macOS window picker is already open')
            config = SC.SCContentSharingPickerConfiguration.new()
            config.setAllowedPickerModes_(SC.SCContentSharingPickerModeSingleWindow)
            config.setAllowsChangingSelectedContent_(False)
            observer = OKWindowPicker.new()
            observer.previous_config = picker.defaultConfiguration()
            observer.previous_limit = picker.maximumStreamCount()
            observer.detached = False
            observer.owner = weakref.ref(self)
            self.picker = observer
            try:
                # A shared launcher can own both an existing game stream and
                # the new window selection. Restore the app's policy on detach.
                if observer.previous_limit is not None and observer.previous_limit < 2:
                    picker.setMaximumStreamCount_(2)
                picker.setDefaultConfiguration_(config)
                picker.addObserver_(observer)
                picker.setActive_(True)
                picker.presentPickerUsingContentStyle_(SC.SCShareableContentStyleWindow)
                # A disconnected sharing service may never report cancellation.
                observer.performSelector_withObject_afterDelay_('expire:', None, 150)
            except Exception:
                observer.detach()
                raise

    def accept_selection(self, content_filter):
        with self.condition:
            if self.closed or self.started or self.error or self.exit_event.is_set():
                return
            _validate_selection(content_filter, self.target)
            self._picked = True
            self.started = True
            self._attach(content_filter)

    def _start(self):
        if not Q.CGPreflightScreenCaptureAccess():
            raise PermissionError('Select the game window in the macOS system picker or allow Screen Recording')
        request = self._request = object()

        def listed(content, error):
            with self.condition:
                if self.closed or self.error or self.exit_event.is_set() or self._request is not request:
                    return
                self._request = None
                try:
                    if error or content is None:
                        self.fail(None, error or 'No shareable windows')
                        return
                    window = next((w for w in content.windows() if _matches(w, self.target)), None)
                    if window is None:
                        raise RuntimeError('The selected game window is no longer available')
                    self._attach(SC.SCContentFilter.alloc().initWithDesktopIndependentWindow_(window))
                except Exception as exc:
                    self.fail(self.stream, exc)

        SC.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
            True, True, listed)
        self.started = True

    def _attach(self, content_filter):
        config = SC.SCStreamConfiguration.new()
        if not hasattr(config, 'setIgnoreShadowsSingleWindow_'):
            raise RuntimeError('Window capture requires macOS 14 or later')
        scale = content_filter.pointPixelScale()
        size = content_filter.contentRect().size
        if (abs(size.width - self.target.rect[2]) > 1 or abs(size.height - self.target.rect[3]) > 1
                or scale <= 0):
            raise RuntimeError('Capture geometry changed before streaming')
        config.setWidth_(round(size.width * scale))
        config.setHeight_(round(size.height * scale))
        config.setPixelFormat_(Q.kCVPixelFormatType_32BGRA)
        config.setShowsCursor_(False)
        config.setCapturesAudio_(False)
        config.setIgnoreShadowsSingleWindow_(True)
        config.setMinimumFrameInterval_(CM.CMTimeMake(1, 30))
        config.setQueueDepth_(3)
        output = OKStreamOutput.new()
        output.owner = weakref.ref(self)
        stream = SC.SCStream.alloc().initWithFilter_configuration_delegate_(content_filter, config, output)
        queue = dispatch.dispatch_queue_create(b'ok.screen.frames', None)
        ok, error = stream.addStreamOutput_type_sampleHandlerQueue_error_(
            output, SC.SCStreamOutputTypeScreen, queue, None)
        if not ok:
            raise RuntimeError(str(error or 'Cannot register screen stream output'))
        self.stream, self.output, self.queue = stream, output, queue
        self._filter = content_filter
        self._shutdown = weakref.finalize(self, _stop, stream, output, queue)

        def started(error):
            if error:
                self.fail(stream, error)

        stream.startCaptureWithCompletionHandler_(started)

    def publish(self, stream, buffer):
        with self.condition:
            if stream is self.stream and not (self.closed or self.error or self.exit_event.is_set()):
                self.buffer = buffer
                self.sequence += 1
                # One retry per interruption, rearmed only after a full second
                # of complete frames. Permission and user stops never qualify.
                if self.sequence >= 30:
                    self._retried = False
                self.condition.notify_all()

    def fail(self, stream, error):
        with self.condition:
            if stream is not self.stream or self.closed or self.error:
                return
            self.error = str(error)
            self._interrupted = (not self._retried
                                 and callable(getattr(error, 'domain', None))
                                 and error.domain() == SC.SCStreamErrorDomain
                                 and error.code() == SC.SCStreamErrorFailedApplicationConnectionInterrupted)
            if self._interrupted:
                # ReplayKit invalidates all outstanding calls in a burst. Do
                # not create a replacement while it is still disconnecting.
                self._resume_at = time.monotonic() + .75
            self.buffer = None
            self.condition.notify_all()
        logger.warning('ScreenCaptureKit window %s: %s', self.target.id, error)

    def read(self):
        with self.condition:
            if self.closed or self.exit_event.is_set():
                return None
            if self.picker is not None:
                return None
            while self._interrupted and (delay := self._resume_at - time.monotonic()) > 0:
                self.condition.wait(min(.1, delay))
                if self.closed or self.exit_event.is_set():
                    return None
            if self._interrupted and self._filter is None:
                # The window catalogue service disconnected before any stream existed.
                self._retried = True
                self.started = self._interrupted = False
                self.error = None
            elif self._interrupted:
                # A user-selected grant can only use its original filter. For
                # a preauthorized stream, resolve a fresh SCWindow after XPC loss.
                self._retried = True
                self._interrupted = False
                self.stream = None
                self.sequence = 0
                self.error = None
                shutdown, self._shutdown = self._shutdown, None
                # An old output callback can be waiting on this same lock.
                self.condition.release()
                try:
                    shutdown()
                finally:
                    self.condition.acquire()
                if self.closed or self.exit_event.is_set():
                    return None
                try:
                    if self._picked:
                        self._attach(self._filter)
                    else:
                        self._filter = None
                        self.started = False
                        self._start()
                except Exception as exc:
                    self.fail(self.stream, exc)
                    raise
            if self.error:
                raise RuntimeError(self.error)
            if not self.started:
                self._start()
            previous = self.sequence
            deadline = time.monotonic() + (2 if not previous else STREAM_FRAME_TIMEOUT)
            while self.sequence == previous and not self.error:
                if self.closed or self.exit_event.is_set():
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if self._request is not None and not self._retried:
                        # Invalidate the old callback. StartController may request
                        # one more enumeration within its five-second budget.
                        self._request = None
                        self.started = False
                        self._retried = True
                    elif not previous:
                        self.fail(self.stream, 'ScreenCaptureKit timed out waiting for the first frame')
                    return None
                if threading.current_thread() is threading.main_thread() and not previous:
                    # Startup completions may need the Cocoa run loop in a CLI host.
                    self.condition.release()
                    try:
                        NSRunLoop.currentRunLoop().runUntilDate_(NSDate.dateWithTimeIntervalSinceNow_(.01))
                    finally:
                        self.condition.acquire()
                else:
                    self.condition.wait(min(.1, remaining))
            if self._interrupted:
                return None
            if self.error:
                raise RuntimeError(self.error)
            if self.closed or self.exit_event.is_set():
                return None
            buffer = self.buffer
        image = _copy_bgr(buffer)
        with self.condition:
            if self.error or self.closed or self.exit_event.is_set():
                return None
        return image

    def close(self):
        with self.condition:
            if self.closed:
                return
            self.closed = True
            self.stream = None
            self.buffer = self.output = self.queue = self._filter = None
            self.condition.notify_all()
        if self.picker is not None:
            if threading.current_thread() is threading.main_thread():
                self.picker.detach()
            else:
                NSOperationQueue.mainQueue().addOperationWithBlock_(self.picker.detach)
        if self._shutdown is not None:
            self._shutdown()
