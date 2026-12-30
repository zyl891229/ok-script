"""Darwin-only Quartz and AppKit primitives. No activation or permission prompts."""
import logging
import subprocess
import tempfile
import threading
from concurrent.futures import Future

import numpy as np
import Quartz as Q
from AppKit import NSMakeRect, NSRunningApplication, NSWindow, NSWindowStyleMaskTitled, NSWorkspace
from ApplicationServices import AXIsProcessTrusted
from Foundation import NSActivityIdleDisplaySleepDisabled, NSActivityIdleSystemSleepDisabled, NSProcessInfo

from ok.device.macos import MacFocusPending, Window
from ok.device.playcover import InputBlocked


_power = threading.local()


def prevent_idle_sleep(enable):
    # Calls can nest (the executor and the application's login hook).
    tokens = getattr(_power, 'tokens', None)
    if tokens is None:
        tokens = _power.tokens = []
    process = NSProcessInfo.processInfo()
    if enable:
        options = NSActivityIdleDisplaySleepDisabled | NSActivityIdleSystemSleepDisabled
        tokens.append(process.beginActivityWithOptions_reason_(options, 'ok-script task'))
    elif tokens:
        process.endActivity_(tokens.pop())


# US ANSI hardware key positions (HIToolbox/Events.h).
KEYCODES = {
    # Letters
    "a": 0x00,
    "s": 0x01,
    "d": 0x02,
    "f": 0x03,
    "h": 0x04,
    "g": 0x05,
    "z": 0x06,
    "x": 0x07,
    "c": 0x08,
    "v": 0x09,
    "b": 0x0B,
    "q": 0x0C,
    "w": 0x0D,
    "e": 0x0E,
    "r": 0x0F,
    "y": 0x10,
    "t": 0x11,
    "o": 0x1F,
    "u": 0x20,
    "i": 0x22,
    "p": 0x23,
    "l": 0x25,
    "j": 0x26,
    "k": 0x28,
    "n": 0x2D,
    "m": 0x2E,
    # Digits
    "1": 0x12,
    "2": 0x13,
    "3": 0x14,
    "4": 0x15,
    "5": 0x17,
    "6": 0x16,
    "7": 0x1A,
    "8": 0x1C,
    "9": 0x19,
    "0": 0x1D,
    # Punctuation
    "=": 0x18,
    "-": 0x1B,
    "]": 0x1E,
    "[": 0x21,
    "'": 0x27,
    ";": 0x29,
    "\\": 0x2A,
    ",": 0x2B,
    "/": 0x2C,
    ".": 0x2F,
    "`": 0x32,
    # Whitespace & editing
    "return": 0x24,
    "enter": 0x24,
    "tab": 0x30,
    "space": 0x31,
    " ": 0x31,
    "backspace": 0x33,
    "delete": 0x75,
    "escape": 0x35,
    "esc": 0x35,
    # Modifiers
    "command": 0x37,
    "cmd": 0x37,
    "cmd_r": 0x36,
    "shift": 0x38,
    "capslock": 0x39,
    "option": 0x3A,
    "alt": 0x3A,
    "control": 0x3B,
    "ctrl": 0x3B,
    "right_shift": 0x3C,
    "right_option": 0x3D,
    "right_control": 0x3E,
    # Arrows
    "left": 0x7B,
    "right": 0x7C,
    "down": 0x7D,
    "up": 0x7E,
    # Function keys
    "f1": 0x7A,
    "f2": 0x78,
    "f3": 0x63,
    "f4": 0x76,
    "f5": 0x60,
    "f6": 0x61,
    "f7": 0x62,
    "f8": 0x64,
    "f9": 0x65,
    "f10": 0x6D,
    "f11": 0x67,
    "f12": 0x6F,
    "f13": 0x69,
    "f14": 0x6B,
    "f15": 0x71,
    "f16": 0x6A,
    "f17": 0x40,
    "f18": 0x4F,
    "f19": 0x50,
    "f20": 0x5A,
}

KEYCODES.update({'home': 115, 'end': 119, 'pageup': 116, 'pagedown': 121,
                 'lshift': 56, 'rshift': 60, 'lctrl': 59, 'rctrl': 62, 'lalt': 58, 'ralt': 61})


def accessible():
    return AXIsProcessTrusted()


def key_pressed(key_name):
    code = KEYCODES[key_name.lower()]
    return Q.CGEventSourceKeyState(Q.kCGEventSourceStateHIDSystemState, code)


def physical_key_listener(window, keys, callback):
    """Deliver selected physical keys only while the bound window is active.

    A callback returning True consumes the event. Always pass injected events
    through, and balance a pending release on focus loss without suppressing it.
    """
    from pynput._util.darwin import ListenerMixin
    from pynput.keyboard import Listener

    # Physical hotkeys need only the Quartz tap. Translating keyboard layouts
    # invokes main-queue-only TIS APIs from pynput's listener thread.
    class PhysicalListener(Listener):
        _run = ListenerMixin._run

        def _handle_message(self, *args):
            pass  # Raw events go directly to intercept.
    names = {KEYCODES[name]: name for name in keys}
    held = set()

    def intercept(kind, event):
        if kind not in (Q.kCGEventKeyDown, Q.kCGEventKeyUp, Q.kCGEventFlagsChanged):
            return event
        code = Q.CGEventGetIntegerValueField(event, Q.kCGKeyboardEventKeycode)
        if code not in names or Q.CGEventGetIntegerValueField(event, Q.kCGEventSourceUnixProcessID):
            return event
        name = names[code]
        down = key_pressed(name) if kind == Q.kCGEventFlagsChanged else kind == Q.kCGEventKeyDown
        target = window()
        active = target is not None and target.is_foreground()
        if down:
            if not active:
                return event
            held.add(name)
        elif name in held:
            held.remove(name)
        else:
            return event
        if callback(name, down) and active:
            return None
        return event

    return PhysicalListener(darwin_intercept=intercept)


def screen_access():
    return Q.CGPreflightScreenCaptureAccess()


def _visible(*, strict=False):
    session = Q.CGSessionCopyCurrentDictionary()
    if not session or session.get("CGSSessionScreenIsLocked"):
        if strict:
            raise InputBlocked("screen locked" if session else "desktop session unavailable")
        return ()
    return Q.CGWindowListCopyWindowInfo(
        Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements,
        Q.kCGNullWindowID) or ()


def _rect(info):
    b = info['kCGWindowBounds']
    return tuple(float(b[k]) for k in ('X', 'Y', 'Width', 'Height'))


def windows(*, strict=False):
    for info in _visible(strict=strict):
        if info['kCGWindowLayer'] != 0 or not info.get('kCGWindowAlpha', 1):
            continue
        rect = _rect(info)
        if min(rect[2:]) < 40:
            continue
        pid = int(info['kCGWindowOwnerPID'])
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if not app or app.isTerminated():
            continue
        url = app.executableURL()
        yield Window(int(info['kCGWindowNumber']), pid, str(app.bundleIdentifier() or ''),
                     str(info.get('kCGWindowOwnerName') or ''), str(url.lastPathComponent() if url else ''),
                     str(info.get('kCGWindowName') or ''), rect)


def titled_content_height(width, height):
    rect = NSWindow.contentRectForFrameRect_styleMask_(NSMakeRect(0, 0, width, height), NSWindowStyleMaskTitled)
    return float(rect.size.height)


def foreground(window, *, report_transition=False, snapshot=None):
    app = NSWorkspace.sharedWorkspace().frontmostApplication()
    # PID-scoped keyboard events reach the application's front window.
    records = windows() if snapshot is None else snapshot
    first = next((w for w in records if w.pid == window.pid), None)
    if first is None or first.id != window.id or first.bundle_id != window.bundle_id or first.rect != window.rect:
        return None
    if not app:
        if report_transition:
            raise MacFocusPending("macOS has no foreground application during focus transition")
        return None
    return app.processIdentifier() == window.pid


def activate(window):
    app = NSRunningApplication.runningApplicationWithProcessIdentifier_(window.pid)
    if not app or app.bundleIdentifier() != window.bundle_id:
        return False
    app.activateWithOptions_(0)
    return foreground(window)


def uncovered(window, point):
    """Only use global pointer events on the topmost verified target at this point."""
    px, py = point
    verified = False
    for info in _visible():
        if not info.get('kCGWindowAlpha', 1):
            continue
        x, y, w, h = _rect(info)
        if x <= px < x+w and y <= py < y+h:
            if info['kCGWindowNumber'] == window.id:
                return info['kCGWindowOwnerPID'] == window.pid and (x, y, w, h) == window.rect
            if info['kCGWindowLayer'] <= 0:
                return False
            if not verified:
                import ApplicationServices as ax
                error, element = ax.AXUIElementCopyElementAtPosition(
                    ax.AXUIElementCreateSystemWide(), px, py, None)
                if error or not element or ax.AXUIElementGetPid(element, None) != (0, window.pid):
                    return False
                verified = True
    return False


_capture_lock = threading.Lock()
_capture_timeout = .6


def _fallback_frame(window_id):
    import cv2
    # screencapture needs a seekable file. Keep the image in a private temporary directory.
    with tempfile.TemporaryDirectory() as folder:
        path = f'{folder}/window.tiff'
        try:
            subprocess.run(['/usr/sbin/screencapture', '-xo', '-t', 'tiff', f'-l{window_id}', path],
                           check=True, timeout=1.5, stderr=subprocess.DEVNULL)
        except subprocess.SubprocessError:
            return None
        return cv2.imread(path, cv2.IMREAD_COLOR)


def frame(window_id):
    # ScreenCaptureKit can block for a minute. Keep at most one outstanding
    # Quartz call, and never hand a late frame to a subsequent request.
    if not _capture_lock.acquire(blocking=False):
        return _fallback_frame(window_id)
    result = Future()

    def capture():
        try:
            result.set_result(_quartz_frame(window_id))
        except Exception as error:
            result.set_exception(error)
        finally:
            _capture_lock.release()

    try:
        threading.Thread(target=capture, name='QuartzCapture', daemon=True).start()
    except Exception:
        _capture_lock.release()
        raise
    try:
        return result.result(timeout=_capture_timeout)
    except TimeoutError:
        logging.getLogger(__name__).warning('Quartz stalled, using screencapture for window %s', window_id)
        return _fallback_frame(window_id)


def _quartz_frame(window_id):
    image = Q.CGWindowListCreateImage(Q.CGRectNull, Q.kCGWindowListOptionIncludingWindow,
                                      window_id, Q.kCGWindowImageBoundsIgnoreFraming)
    if image is None:
        return None
    width, height = Q.CGImageGetWidth(image), Q.CGImageGetHeight(image)
    stride = Q.CGImageGetBytesPerRow(image)
    bits = Q.CGImageGetBitsPerPixel(image)
    if Q.CGImageGetBitsPerComponent(image) != 8 or bits not in (24, 32):
        raise ValueError("Unsupported Quartz pixel format")
    channels = bits // 8
    data = Q.CGDataProviderCopyData(Q.CGImageGetDataProvider(image))
    if not data or stride < width*channels or len(data) < height*stride:
        raise ValueError("Incomplete Quartz image")
    # Row alignment is in bytes, including for packed 24-bit images.
    pixels = np.ndarray((height, width, channels), dtype=np.uint8, buffer=data,
                        strides=(stride, channels, 1))
    if channels == 3:
        return pixels[:, :, ::-1].copy()
    info = Q.CGImageGetBitmapInfo(image)
    little = info & Q.kCGBitmapByteOrderMask in (Q.kCGBitmapByteOrder32Little, Q.kCGBitmapByteOrderDefault)
    first = info & Q.kCGBitmapAlphaInfoMask in (Q.kCGImageAlphaPremultipliedFirst,
                                                Q.kCGImageAlphaFirst, Q.kCGImageAlphaNoneSkipFirst)
    rgb = pixels[:, :, :3] if first == little else pixels[:, :, 1:]
    return (rgb if little else rgb[:, :, ::-1]).copy()


def _post(event, pid=None, flags=0):
    if event is None:
        raise RuntimeError("Could not create a Quartz event")
    Q.CGEventSetFlags(event, flags)
    if pid is not None:
        Q.CGEventPostToPid(pid, event)
    else:
        Q.CGEventPost(Q.kCGHIDEventTap, event)


_MODIFIER_FLAGS = {KEYCODES[name]: mask for keys, mask in (
    (('cmd', 'cmd_r'), Q.kCGEventFlagMaskCommand),
    (('shift', 'rshift'), Q.kCGEventFlagMaskShift),
    (('ctrl', 'rctrl'), Q.kCGEventFlagMaskControl),
    (('alt', 'ralt'), Q.kCGEventFlagMaskAlternate),
) for name in keys}


def key(pid, key_name, down, *, held=()):
    code = KEYCODES.get(key_name.lower())
    if code is None:
        raise ValueError(f"Unsupported macOS key: {key_name}")
    # Do not inherit the user's foreground modifiers in PID-scoped events.
    flags = _MODIFIER_FLAGS.get(code, 0) if down else 0
    for name in held:
        flags |= _MODIFIER_FLAGS.get(KEYCODES[name.lower()], 0)
    _post(Q.CGEventCreateKeyboardEvent(None, code, down), pid, flags)


def text(pid, value):
    for character in value:
        for down in (True, False):
            event = Q.CGEventCreateKeyboardEvent(None, 0, down)
            Q.CGEventKeyboardSetUnicodeString(event, len(character.encode('utf-16-le'))//2, character)
            _post(event, pid)


def cursor():
    position = Q.CGEventGetLocation(Q.CGEventCreate(None))
    return position.x, position.y


def mouse(action, point, button, pid=None):
    buttons = {
        "left": (Q.kCGMouseButtonLeft, Q.kCGEventLeftMouseDown, Q.kCGEventLeftMouseDragged, Q.kCGEventLeftMouseUp),
        "right": (Q.kCGMouseButtonRight, Q.kCGEventRightMouseDown, Q.kCGEventRightMouseDragged, Q.kCGEventRightMouseUp),
        "middle": (Q.kCGMouseButtonCenter, Q.kCGEventOtherMouseDown, Q.kCGEventOtherMouseDragged, Q.kCGEventOtherMouseUp),
    }
    code, down, drag, up = buttons[button]
    kind = {'move': Q.kCGEventMouseMoved, 'down': down, 'drag': drag, 'up': up}[action]
    _post(Q.CGEventCreateMouseEvent(None, kind, point, code), pid)


def scroll(amount):
    _post(Q.CGEventCreateScrollWheelEvent(None, Q.kCGScrollEventUnitLine, 1, int(amount)))
