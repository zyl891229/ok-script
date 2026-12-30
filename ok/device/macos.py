"""macOS desktop support. Quartz is loaded only when a Mac target is requested."""
import logging
import math
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import PureWindowsPath

from ok.device.capture_methods.base import BaseCaptureMethod
from ok.device.interaction_methods.base import BaseInteraction
from ok.device.interaction_methods.drag import drag_path, perform_drag
from ok.device.playcover import InputBlocked, button_point, mapped_button, mapping_session, movement_keys
from ok.util.collection import parse_ratio
from ok.util.os_support import MACOS, require_os

logger = logging.getLogger(__name__)
STREAM_FRAME_TIMEOUT = .6


def native_api():
    require_os("macOS desktop", MACOS)
    from ok.device import macos_native
    return macos_native


def resolve_target(config):
    """Reuse portable selectors only. Never construct a Windows interaction on Darwin."""
    target = _desktop_target(config)
    if target and 'insets' not in target:
        ratio = parse_ratio((config.get('supported_resolution') or {}).get('ratio'))
        if ratio:
            target['content_ratio'] = ratio
    return target


def _desktop_target(config):
    if 'macos' in config:
        target = config['macos']
        if target is False or target is None:
            return None
        if not isinstance(target, dict) or not any(target.get(k) for k in ('bundle_id', 'exe', 'owner', 'title')):
            raise ValueError("macos needs a bundle_id, exe, owner or title")
        return dict(target)
    windows = config.get('windows') or {}
    key = 'exe' if windows.get('exe') else 'title'
    if not windows.get(key):
        return None
    target = {key: windows[key]}
    interaction = windows.get('interaction')
    for item in interaction if isinstance(interaction, list) else [interaction]:
        if isinstance(item, type) and issubclass(item, MacInteraction):
            target['interaction'] = item
            break
    return target


@dataclass(frozen=True)
class Window:
    id: int
    pid: int
    bundle_id: str
    owner: str
    executable: str
    title: str
    rect: tuple[float, float, float, float]

    def matches(self, spec):
        for name in ('bundle_id', 'owner', 'title', 'exe'):
            values = spec.get(name)
            if not values:
                continue
            if isinstance(values, str):
                values = [values]
            if name == 'exe':
                values = [PureWindowsPath(s).name.lower().removesuffix('.exe') for s in values]
                if not {self.executable.lower(), self.owner.lower()}.intersection(values):
                    return False
            elif getattr(self, name) not in values:
                return False
        return True


def _content_insets(window, spec, api):
    if 'insets' in spec:
        return spec['insets']
    ratio = spec.get('content_ratio')
    width, height = window.rect[2:]
    # Only infer window chrome when AppKit's client size matches the declared
    # aspect ratio to within one logical point. Leave fullscreen and other layouts intact.
    if ratio and abs(height - width / ratio) > 1:
        content = api.titled_content_height(width, height)
        if 0 < content < height and abs(content - width / ratio) <= 1:
            return (0, height - content, 0, 0)
    return (0, 0, 0, 0)


def discover(spec):
    api = native_api()
    matches = [w for w in api.windows() if w.matches(spec)]
    # Enumeration is front to back. Keep distinct instances independently selectable.
    devices = {}
    for w in matches:
        left, top, right, bottom = _content_insets(w, spec, api)
        width, height = int(w.rect[2] - left - right), int(w.rect[3] - top - bottom)
        imei = f'mac_{w.id}'
        devices[imei] = dict(imei=imei, device='macos', capture='ScreenCaptureKit', nick=w.title or w.owner,
                             model=w.bundle_id, address='', connected=True, width=width, height=height,
                             resolution=f'{width}x{height}', window_id=w.id, pid=w.pid)
    return devices


def prepare_window(capture, resolution, requested, cancelled):
    """Resize a window-frame-based target before binding the task's input session."""
    if capture.exit_event.is_set() or cancelled():
        return False
    if not capture.connected():
        raise RuntimeError("The selected game window changed before resize")
    target = capture.window
    x, y, width, height = target.rect
    ratio = parse_ratio(resolution.get('ratio'))
    min_w, min_h = resolution.get('min_size') or (0, 0)
    if (not requested or tuple(requested) == (width, height)) and width >= min_w and height >= min_h:
        if not ratio or abs(width - height * ratio) <= 1:
            return True
    left, top, available_w, available_h = capture.api.visible_area(target)
    choices = [requested] if requested else resolution.get('resize_to', [])
    size = next(((w, h) for w, h in choices if min_w <= w <= available_w and min_h <= h <= available_h
                 and (not ratio or abs(w - h * ratio) <= 1)), None)
    if not size:
        raise RuntimeError("No supported window size fits the display's usable area")
    w, h = size
    rect = (min(max(x, left), left + available_w - w), min(max(y, top), top + available_h - h), w, h)
    capture.api.resize_window(target, rect)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        if capture.exit_event.wait(.1) or cancelled():
            return False
        current = next((v for v in capture.api.windows() if v.id == target.id), None)
        if not current or (current.pid, current.bundle_id) != (target.pid, target.bundle_id):
            raise RuntimeError("The selected game window changed during resize")
        if current.rect == rect:
            return True
    raise RuntimeError("The game did not accept the requested window size")


def bind(device, spec, exit_event):
    api = native_api()
    window = next((w for w in api.windows() if w.id == device['window_id']
                   and w.pid == device['pid'] and w.matches(spec)), None)
    if window is None:
        raise RuntimeError("Selected macOS window disappeared")
    capture = MacCapture(window, exit_event, api, _content_insets(window, spec, api))
    interaction = spec.get('interaction', MacInteraction)
    if not isinstance(interaction, type) or not issubclass(interaction, MacInteraction):
        raise ValueError("macos.interaction must be a MacInteraction subclass")
    return capture, interaction(capture, mode=spec.get('input_mode', 'foreground'),
                                bindings=spec.get('bindings'), profile=spec.get('profile'),
                                camera=spec.get('camera'), movement=spec.get('movement'),
                                camera_step=spec.get('camera_step'),
                                foreground_keys=spec.get('foreground_keys', ()))


class _WindowMissing(InputBlocked):
    """No observable window or competing identity in this sample."""


class MacCapture(BaseCaptureMethod):
    name = 'ScreenCaptureKit'
    # The framework exposes the selected native window through task.hwnd.
    # A Quartz window number is not a Win32 handle or a process id.
    exe_full_path = None

    @property
    def hwnd_window(self):
        return self

    @property
    def hwnd(self):
        return self.window.id

    @property
    def hwnd_title(self):
        return self.window.title

    @property
    def exists(self):
        return self.connected()

    def is_foreground(self):
        return self.clickable()

    def bring_to_front(self):
        return self.connected() and (self.clickable() or (self.allow_activation and self.api.activate(self.window)))

    def __init__(self, window, exit_event, api, insets=(0, 0, 0, 0)):
        super().__init__()
        self.window = window
        self.api = api
        self.exit_event = exit_event
        self.allow_activation = True
        self.closed = False
        if len(insets) != 4 or any(type(n) not in (float, int) or not math.isfinite(n) or n < 0 for n in insets):
            raise ValueError("insets must be four non-negative point offsets")
        self.insets = tuple(insets)
        self._geometry = None
        self._source_lock = threading.Lock()
        self._source = api.window_stream(window, exit_event)

    def connected(self):
        if self.closed or self.exit_event.is_set():
            return False
        target = self.window
        return any((w.id, w.pid, w.bundle_id, w.rect) == (target.id, target.pid, target.bundle_id, target.rect)
                   for w in self.api.windows())

    def focus(self, *, strict=False):
        """Use one fresh Quartz enumeration for target identity and process window order."""
        if self.exit_event.is_set() or self._source.input_blocked is True:
            if strict:
                raise InputBlocked("capture stopped or awaiting a verified frame")
            return None
        return self._window_focus(strict=strict)

    def _window_focus(self, *, strict=False):
        target = self.window
        try:
            if self.closed:
                raise InputBlocked("capture closed")
            snapshot = tuple(w for w in self.api.windows(strict=strict)
                             if w.pid == target.pid or w.id == target.id)
            selected = next((w for w in snapshot if w.id == target.id), None)
            if selected is not None:
                if selected.pid != target.pid:
                    raise InputBlocked(f"PID changed to {selected.pid}")
                if selected.bundle_id != target.bundle_id:
                    raise InputBlocked(f"bundle changed from {target.bundle_id!r} to {selected.bundle_id!r}")
                if selected.rect != target.rect:
                    raise InputBlocked(f"bounds changed from {target.rect} to {selected.rect}")
            if not snapshot:
                raise _WindowMissing("target missing from visible window list")
            if snapshot[0].id != target.id:
                raise InputBlocked(f"front window changed to {snapshot[0].id}")
            front = self.api.foreground(target, report_transition=strict, snapshot=snapshot)
            if front is None and strict:
                raise InputBlocked("foreground verification unavailable")
            return front
        except InputBlocked as error:
            if strict:
                raise type(error)(f"window={target.id} pid={target.pid}: {error}") from error
            return None

    def clickable(self):
        return self.focus() is True

    def do_get_frame(self):
        if not self.connected():
            return None
        with self._source_lock:
            source = self._source
        frame = source.read()
        if (frame is None and source.retry_pending is True and source is self._source
                and self.connected()):
            frame = source.read()
        if frame is None or source is not self._source or not self.connected():
            return None
        h, w = frame.shape[:2]
        sx, sy = w/self.window.rect[2], h/self.window.rect[3]
        left, top, right, bottom = self.insets
        x, y = round(left*sx), round(top*sy)
        x1, y1 = w-round(right*sx), h-round(bottom*sy)
        if x1-x <= 10 or y1-y <= 10:
            raise ValueError("macOS content insets leave no usable frame")
        self._geometry = (sx, sy, x, y, x1-x, y1-y)
        return frame[y:y1, x:x1].copy() if any(self.insets) else frame

    @property
    def title_bar_pixels(self):
        if not self._geometry or self.insets[1]:
            return 0
        return round(self.api.title_bar_height(self.window) * self._geometry[1])

    def get_abs_cords(self, x, y):
        if not self._geometry:
            raise RuntimeError("Capture a valid frame before sending pointer input")
        sx, sy, left, top, width, height = self._geometry
        if not (0 <= x < width and 0 <= y < height):
            raise ValueError("Point outside captured content")
        return (self.window.rect[0] + (x+left)/sx, self.window.rect[1] + (y+top)/sy)

    def select_window(self):
        with self._source_lock:
            if not self.connected():
                raise RuntimeError("Selected macOS window disappeared")
            source = self.api.window_stream(self.window, self.exit_event)
            old, self._source = self._source, source
            self._geometry = None
            old.close()
            try:
                source.present_picker()
            except Exception:
                source.close()
                raise

    def close(self):
        with self._source_lock:
            if self.closed:
                return
            self.closed = True
            self._geometry = None
            self._source.close()

    def stop(self):
        self.close()


class MacFocusError(RuntimeError):
    """Foreground or pointer ownership changed during input."""


class MacFocusPending(MacFocusError):
    """The target is verified but NSWorkspace cannot yet report the active app."""


class _GestureEnded(Exception):
    """Interrupt the shared drag loop so its release runs before the next action."""


class MacInteraction(BaseInteraction):
    """Keep keyboard events PID-scoped. Only a verified foreground target accepts pointer input."""
    mapped_tap_seconds = .09

    def __init__(self, capture, mode='foreground', bindings=None, *, profile=None, camera=None,
                 movement=None, foreground_keys=(), camera_step=None):
        super().__init__(capture)
        if mode not in ('foreground', 'auto', 'background'):
            raise ValueError("Invalid macOS input_mode")
        self.mode = mode
        capture.allow_activation = mode == 'foreground'
        self.bindings = dict(bindings or {})
        self.profile = profile
        self.camera = tuple(camera or ())
        if camera_step is not None and (not math.isfinite(camera_step) or camera_step <= 0):
            raise ValueError('camera_step must be a positive number of input units per pulse')
        self.camera_step = camera_step
        self.movement = tuple(movement or ())
        if any(keys and len(keys) != 4 for keys in (self.camera, self.movement)):
            raise ValueError('Direction keys must be ordered up, right, down, left')
        self.foreground_keys = frozenset(foreground_keys)
        self._pointer = threading.local()
        self._task = self._session = self._verify = None
        self._owner = self._backend = None
        self._mapped_button = None
        self._held = {}
        self._button = None
        self._point = None
        self.input_lock = threading.RLock()

    @property
    def hwnd_window(self):
        return self.capture.hwnd_window

    @property
    def has_held_inputs(self):
        with self.input_lock:
            return bool(self._held or self._button)

    def should_capture(self):
        return self.mode != 'foreground' or self.capture.clickable()

    @contextmanager
    def input_session(self, task):
        with self.input_lock:
            if self._session is not None:
                raise InputBlocked('Another task owns the input session')
            session = self._session = ExitStack()
            self._task = task
            self._owner = threading.get_ident()
        try:
            yield
        finally:
            with self.input_lock:
                if self._session is session:
                    self._finish_session()

    def _finish_session(self):
        session = self._session
        self._session = self._task = self._owner = self._verify = self._backend = None
        try:
            self.release_inputs()
        finally:
            if session is not None:
                session.close()

    _reload_press = .08
    _reload_settle = .45

    @property
    def input_setup_seconds(self):
        """Completed keymap wait intervals on this input thread, excluding gameplay."""
        return getattr(self._pointer, 'setup_seconds', 0.0)

    def pointer_setup_budget(self, clicks):
        """Allow two map reloads and one bounded stream wait per verified tap."""
        if not self.mapped_pointer_enabled or not self.keyboard():
            return 0.0
        return max(0, clicks) * (2 * (self._reload_press + self._reload_settle) + STREAM_FRAME_TIMEOUT)

    def _reload_profile(self, *, restoring=False):
        c = self.capture
        if not restoring and self._session is not None:
            self._guard()
        # Shutdown sets exit_event before the profile context unwinds. Only
        # the restoration shortcut may run then, after a fresh ownership check.
        elif not c.api.accessible() or (c._window_focus() if restoring else c.focus()) is None:
            raise InputBlocked('Cannot reload PlayCover for a stale or locked target')
        c.api.key(c.window.pid, ']', True, held={'cmd'})
        try:
            time.sleep(self._reload_press)
        finally:
            c.api.key(c.window.pid, ']', False)
        time.sleep(self._reload_settle)
        self._pointer.setup_seconds = self.input_setup_seconds + self._reload_press + self._reload_settle

    def _profile_reload(self):
        restoring = False

        def reload():
            nonlocal restoring
            initial = not restoring
            restoring = True
            self._reload_profile(restoring=not initial)

        return reload

    def _ensure_profile(self):
        if not self.profile:
            return
        if self._session is None:
            raise InputBlocked('PlayCover input requires an active task')
        if self._verify is None:
            # A failed activation may roll back before enter_context returns.
            # Cleanup must not run the task's frame callbacks a second time.
            self._verify = self._session.enter_context(
                mapping_session(self.profile, self.capture.window.bundle_id, self._profile_reload()))
        else:
            self._verify()

    def _check_task(self):
        task = self._task
        if task is None:
            return
        executor = task.executor
        if executor.interaction is not self or self.capture.exit_event.is_set():
            raise InputBlocked('The selected input device changed or stopped')
        if self._owner == threading.get_ident():
            executor.check_enabled(check_pause=False)

    def _paused(self):
        return self._task is not None and (self._task.executor.paused is True or self._task.paused is True)

    @property
    def session_task(self):
        return self._task if self._owner == threading.get_ident() else None

    def watch(self):
        """Cancellation and application frame checks while a gesture or foreground wait is pending."""
        self._check_task()
        if self._task is not None and self._owner == threading.get_ident():
            self._task.executor.check_enabled()

    def _set_backend(self, backend):
        if self._backend != backend:
            logger.info('macOS input: %s', backend)
            self._backend = backend

    def keyboard(self):
        use_keys = not self._guard() or self.mode == 'background'
        self._set_backend('keyboard' if use_keys else 'touch')
        return use_keys

    def foreground_only(self, action):
        if self.mode == 'background':
            raise InputBlocked(f'{action} requires foreground input')
        if not self.keyboard():
            return
        if self._task is None or self._owner != threading.get_ident() or self.has_held_inputs:
            raise InputBlocked(f'Cannot wait safely for {action}')
        self._set_backend('waiting')
        logger.info('Waiting for the target to return to the foreground: %s', action)
        while not self._guard():
            self.watch()
            self.capture.exit_event.wait(.25)
        self._set_backend('touch')

    def can_drive(self):
        front = self.capture.focus()
        return front is not None and (self.mode != 'foreground' or front)

    def can_resume_input(self, cause):
        """Only a workspace transition permits recovery to the PID keyboard backend."""
        try:
            front = self._input_focus(can_wait=False)
        except MacFocusPending:
            return False
        return front or (isinstance(cause, MacFocusPending) and self.mode != 'foreground')

    def authorize(self, control):
        """Application policy hook, never applied to releases."""

    def resolve_key(self, key):
        return key.lower()

    def normalize_key(self, key):
        return key.lower()

    def _post_key(self, target, down):
        held = {name for name, _ in self._held.values() if name != target}
        self.capture.api.key(self.capture.window.pid, target, down, held=held)

    def _input_focus(self, *, can_wait):
        c = self.capture
        # Same polling budget as the desktop focus check. Never wait with a
        # held gesture, or replay a pointer action computed from an older frame.
        deadline = time.monotonic() + 1.0
        rechecked = False
        while True:
            self._check_task()
            if not c.api.accessible():
                raise InputBlocked(f"window={c.hwnd} pid={c.window.pid}: Accessibility permission unavailable")
            try:
                front = c.focus(strict=True)
            except _WindowMissing as error:
                # Never wait on a held input or a pointer target. A missing sample
                # cannot safely be used for a frame check, either.
                if rechecked or not can_wait or self.session_task is None or self.has_held_inputs:
                    raise
                logger.warning("%s; rechecking before input", error)
                if c.exit_event.wait(.02) or time.monotonic() >= deadline:
                    raise
                rechecked = True
                continue
            except MacFocusPending:
                if not can_wait or self.session_task is None or self.has_held_inputs or time.monotonic() >= deadline:
                    raise
                if c.exit_event.wait(.02):
                    raise InputBlocked("Stopped during focus transition")
                self.watch()
                if time.monotonic() >= deadline:
                    raise
                continue
            return front

    def _guard(self, point=None):
        c = self.capture
        try:
            front = self._input_focus(can_wait=point is None)
        except MacFocusPending as exc:
            if point is not None or (self._button and not self._mapped_button):
                raise MacFocusError("Cannot confirm foreground during pointer input") from exc
            raise
        if not front and (self.mode == 'foreground' or getattr(self._pointer, 'text_entry', False)):
            raise MacFocusError("macOS target lost focus")
        if point is not None and (self.mode == 'background' or not front or not c.api.uncovered(c.window, point)):
            raise MacFocusError("Pointer input requires an unobstructed foreground target")
        return front

    def send_key_down(self, key, *, activate=False):
        with self.input_lock:
            key = self.normalize_key(key)
            self.authorize(key)
            mapped = self.mapped_pointer_enabled and key in self._pointer.mapping[1]
            if key in self.foreground_keys and not mapped:
                self.foreground_only(key)
            if self.keyboard():
                target = self.bindings.get(key, key if key in self.movement or mapped else None)
                if target is None and self.profile:
                    raise InputBlocked(f'No confirmed background binding for {key}')
                self._ensure_profile()
                if self.keyboard() and target is not None:
                    return self._press(key, target)
            target = key if getattr(self._pointer, 'text_entry', False) else self.resolve_key(key)
            return self._press(key, target)

    def _press(self, key, target):
        target, count = self._held.get(key, (target, 0))
        if not any(held == target for held, _ in self._held.values()):
            self._post_key(target, True)
        self._held[key] = (target, count + 1)
        return True

    def send_key_up(self, key):
        with self.input_lock:
            key = self.normalize_key(key)
            if key in self._held:
                target, count = self._held[key]
                if count > 1:
                    self._held[key] = (target, count-1)
                    return True
                if not any(k != key and held == target for k, (held, _) in self._held.items()):
                    self._post_key(target, False)
                del self._held[key]
            return True

    def release_physical_key(self, key):
        """Balance a physical press passed through before a shortcut took ownership."""
        with self.input_lock:
            if not self._guard():
                raise RuntimeError("Physical key release requires a foreground target")
            self._post_key(key, False)

    def _wait(self, seconds, *, keyboard=None):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            time.sleep(max(0, min(.09, end - time.monotonic())))
            self._check_task()
            if self._paused():
                return False
            if keyboard is not None and self.keyboard() != keyboard:
                return False
            # keyboard() already checked identity and focus for this tick.
            # A physical drag still needs to check the actual pointer target.
            if self._button and not self._mapped_button:
                self._guard(self._point)
            elif keyboard is None:
                self._guard()
            if time.monotonic() < end:
                self.watch()
        return True

    def _hold(self, keys, duration):
        with self.input_lock, ExitStack() as held:
            if not self.keyboard():
                return False
            self._ensure_profile()
            for key in keys:
                if self._paused() or not self.keyboard():
                    return False
                self._press(key, key)
                held.callback(self.send_key_up, key)
            return self._wait(duration, keyboard=True)

    def move_direction(self, dx, dy, duration):
        """Translate a joystick movement only when the application's keyboard route is active."""
        if not self.movement or not self.keyboard():
            return False
        keys = movement_keys(dx, dy, self.movement)
        for key in keys:
            self.authorize(key)
        if keys:
            self._hold(keys, duration)
        return True

    def send_key(self, key, down_time=.02):
        with self.input_lock:
            self.send_key_down(key)
            try:
                if (self._backend == 'keyboard' and self.mapped_pointer_enabled
                        and self.normalize_key(key) in self._pointer.mapping[1]):
                    down_time = max(down_time, self.mapped_tap_seconds)
                self._wait(down_time, keyboard=self._backend == 'keyboard')
            finally:
                self.send_key_up(key)
            return True

    def move(self, x, y, down_btn=0):
        with self.input_lock:
            if self._mapped_button:
                raise InputBlocked('Cannot start a pointer drag from a keyboard press')
            if not self._button:
                self.foreground_only('pointer movement')
            point = self.capture.get_abs_cords(x, y)
            self._guard(point)
            self.capture.api.mouse('drag' if self._button else 'move', point, self._button or 'left')
            self._point = point

    def _mouse_binding(self, x, y, name, key):
        # Only a coordinate-free button press or an explicitly named action may map to a key.
        if name in self.bindings:
            return self.bindings[name]
        if x == y == -1:
            return self.bindings.get('mouse:' + key)

    def _button_point(self, key):
        return button_point(self.profile, self.bindings.get('mouse:' + key), self.capture.width, self.capture.height)

    def mouse_down(self, x=-1, y=-1, name=None, key='left', *, activate=False, keep_cursor=False):
        with self.input_lock:
            self.authorize('mouse:' + key)
            if self._button:
                raise RuntimeError("Mouse button already held")
            if self.keyboard():
                binding = self._mouse_binding(x, y, name, key)
                if binding:
                    self._ensure_profile()
                    if self.keyboard():
                        source = 'mouse:' + key
                        self._press(source, binding)
                        self._button, self._mapped_button = key, source
                        return True
                else:
                    self.foreground_only(name or 'pointer press')
            if x == y == -1:
                x, y = self._button_point(key)
                key = 'left'  # PlayCover buttons describe a tap, even for another logical mouse button.
            point = self.capture.get_abs_cords(x, y)
            self._guard(point)
            self.capture.api.mouse('down', point, key)
            self._button, self._point = key, point
            return True

    def mouse_up(self, key='left', name=None):
        with self.input_lock:
            if self._mapped_button:
                self.send_key_up(self._mapped_button)
                self._button = self._mapped_button = None
            elif self._button:
                c = self.capture
                pid = None if c.clickable() and c.api.uncovered(c.window, self._point) else c.window.pid
                c.api.mouse('up', self._point, self._button, pid=pid)
                self._button = None
            return True

    @contextmanager
    def mapped_pointer(self, key, shortcuts=()):
        previous = getattr(self._pointer, 'mapping', None)
        self._pointer.mapping = (key, frozenset(shortcuts))
        try:
            yield
        finally:
            self._pointer.mapping = previous

    @contextmanager
    def foreground_text_keys(self):
        """Require fresh field recognition after waiting and never redirect digits to a background action."""
        if self.keyboard():
            self.foreground_only('text input')
            yield False
            return
        previous = getattr(self._pointer, 'text_entry', False)
        self._pointer.text_entry = True
        try:
            yield True
        finally:
            self._pointer.text_entry = previous

    @property
    def mapped_pointer_enabled(self):
        return bool(self.profile and self.session_task is not None and getattr(self._pointer, 'mapping', None))

    def _mapped_tap(self, x, y, duration):
        c = self.capture
        c.get_abs_cords(x, y)
        if self.has_held_inputs:
            raise InputBlocked('Cannot reload a pointer binding during a held gesture')
        self._ensure_profile()
        key = self._pointer.mapping[0]
        with mapped_button(self._verify, self.profile, key, x/c.width, y/c.height, self._profile_reload()) as verify:
            self.watch()
            verify()
            if self._paused() or not self.keyboard():
                return False
            self._press(key, key)
            try:
                self._wait(max(self.mapped_tap_seconds, duration), keyboard=True)
            finally:
                self.send_key_up(key)
        self._verify()
        return True

    def pan(self, dx, dy):
        """Use one joystick displacement. The caller measures the next frame before repeating."""
        with self.input_lock:
            self.authorize('drag')
            if not self.mapped_pointer_enabled or not self.camera or not self.keyboard():
                return False
            if self.has_held_inputs:
                raise InputBlocked('Cannot pan during another gesture')
            up, right, down, left = self.camera
            key = (right if dx > 0 else left) if abs(dx) > abs(dy) else (down if dy > 0 else up)
            if dx or dy:
                self._hold((key,), .22)
            return True

    def click(self, x=-1, y=-1, move_back=False, name=None, down_time=.05, move=True, key="left", *, keep_cursor=False):
        with self.input_lock:
            self.authorize('mouse:' + key)
            if self.mapped_pointer_enabled and key == 'left' and x >= 0 and y >= 0 and self.keyboard():
                return self._mapped_tap(x, y, down_time)
            if not self._mouse_binding(x, y, name, key):
                self.foreground_only(name or 'pointer click')
            pointer = not self.keyboard()
            old = self.capture.api.cursor() if pointer and move_back else None
            if pointer and move and not keep_cursor and (x, y) != (-1, -1):
                self.move(x, y)
            self.mouse_down(x, y, name, key)
            try:
                self._wait(down_time, keyboard=bool(self._mapped_button))
            finally:
                self.mouse_up(key=key)
            if old and self.capture.clickable():
                self.capture.api.mouse('move', old, 'left')
            return True

    def swipe(self, from_x, from_y, to_x, to_y, duration, settle_time=0):
        def wait(seconds):
            if not self._wait(seconds, keyboard=False):
                raise _GestureEnded()

        with self.input_lock:
            self.authorize("drag")
            self.foreground_only('swipe')
            self.capture.get_abs_cords(to_x, to_y)
            try:
                self._perform_swipe(from_x, from_y, to_x, to_y, duration, settle_time, wait)
            except _GestureEnded:
                return False

    def _perform_swipe(self, from_x, from_y, to_x, to_y, duration, settle_time, wait):
        perform_drag(from_x, from_y, to_x, to_y, duration/1000,
                     down=self.mouse_down, up=lambda *_: self.mouse_up(), move_held=self.move,
                     move=self.move, settle_time=settle_time, sleep=wait)

    def smooth_drag(self, start, end, duration=.12):
        """Move an already pressed pointer. The caller owns the matching release."""
        with self.input_lock:
            self.authorize('drag')
            if not self._button:
                raise RuntimeError("Drag requires a held pointer")
            path = drag_path(*start, *end, duration)
            for x, y in path:
                if self.keyboard():
                    break
                self.move(x, y)
                if not self._wait(duration / len(path), keyboard=False):
                    break
            return True

    def move_relative(self, dx, dy, *, steps=1, delay=0):
        """Relative camera motion on a touch surface, in captured pixels."""
        with self.input_lock:
            self.authorize('drag')
            if not dx and not dy:
                return True
            if self.camera and self.keyboard():
                up, right, down, left = self.camera
                key = (right if dx > 0 else left) if abs(dx) > abs(dy) else (down if dy > 0 else up)
                amount = math.hypot(dx, dy) / (self.camera_step or 115)
                # A calibrated joystick step is the largest turn before the caller
                # needs a fresh heading. Keep multi-pulse gestures for uncalibrated maps.
                pulses = 1 if self.camera_step else max(1, min(3, round(amount)))
                duration = min(.16, max(.02, .16 * amount)) if self.camera_step else .16
                for _ in range(pulses):
                    if not self._hold((key,), duration) or not self._wait(.08, keyboard=True):
                        break
                return True
            self.foreground_only('relative pointer movement')
            start = (self.capture.width // 2, self.capture.height // 2)
            end = (start[0] + dx, start[1] + dy)
            self.capture.get_abs_cords(*end)
            self.mouse_down(*start)
            try:
                return self.smooth_drag(start, end, max(.05, steps*delay))
            finally:
                self.mouse_up()

    def _scroll_touch(self, direction):
        # Starting a stick only places a touch. Reverse it before lifting to
        # produce a continuous vertical drag without moving the system cursor.
        up, _, down, _ = self.camera
        first, last = (down, up) if direction < 0 else (up, down)
        with ExitStack() as held:
            self._press(first, first)
            held.callback(self.send_key_up, first)
            if not self._wait(.14, keyboard=True):
                return False
            self._press(last, last)
            held.callback(self.send_key_up, last)
            if not self._wait(.08, keyboard=True):
                return False
            self.send_key_up(first)
            return self._wait(.24, keyboard=True)

    scroll_stick = None  # (wheel ticks per drag, PlayCover stick size) from the application

    def _mapped_scroll(self, x, y, amount):
        if not amount:
            return
        if self.has_held_inputs:
            raise InputBlocked('Cannot scroll during a held gesture')
        c = self.capture
        c.get_abs_cords(x, y)
        self._ensure_profile()
        ticks, size = self.scroll_stick
        strokes = math.ceil(abs(amount) / ticks)
        size *= abs(amount) / (ticks * strokes)
        with mapped_button(self._verify, self.profile, None, x/c.width, y/c.height,
                           self._profile_reload(), stick_size=size) as verify:
            for index in range(strokes):
                if index and not self._wait(.27, keyboard=True):
                    return
                self.watch()
                verify()
                if self._paused() or not self.keyboard() or not self._scroll_touch(amount):
                    return

    def scroll(self, x, y, scroll_amount):
        with self.input_lock:
            self.authorize("scroll")
            if self.mapped_pointer_enabled and self.camera and self.scroll_stick and self.keyboard():
                return self._mapped_scroll(x, y, scroll_amount)
            self.move(x, y)
            self._guard(self._point)
            self.capture.api.scroll(scroll_amount)

    def input_text(self, text, activate=False):
        with self.input_lock:
            self.authorize("text")
            self.foreground_only('text input')
            for char in text:
                if self.keyboard():
                    raise InputBlocked("Focus lost during text input")
                self.capture.api.text(self.capture.window.pid, char)

    def release_inputs(self):
        with self.input_lock:
            with ExitStack() as releases:
                releases.callback(self.mouse_up)
                for key in tuple(self._held):
                    self._held[key] = (self._held[key][0], 1)
                    releases.callback(self.send_key_up, key)

    def on_destroy(self):
        with self.input_lock:
            self._finish_session()
