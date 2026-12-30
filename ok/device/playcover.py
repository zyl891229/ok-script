"""Scoped PlayCover keymaps. No application identifiers or game controls live here."""
import logging
import math
import os
from pathlib import Path
import plistlib
from contextlib import contextmanager
from tempfile import NamedTemporaryFile
from urllib.parse import unquote, urlparse

from ok.task.exceptions import TaskDisabledException

logger = logging.getLogger(__name__)


class InputBlocked(TaskDisabledException, RuntimeError):
    """Unsafe to retry or to transfer this input to another window."""


def movement_keys(dx, dy, directions):
    """Convert a screen-space vector to one or two keys (up, right, down, left)."""
    if not dx and not dy:
        return ()
    up, right, down, left = directions
    sector = round(math.atan2(dx, -dy) / (math.pi / 4)) % 8
    return ((up,), (up, right), (right,), (down, right),
            (down,), (down, left), (left,), (up, left))[sector]


def button_point(profile, key, width, height):
    """A coordinate-free desktop press corresponds to a unique mapped touch button."""
    if not profile or not key:
        raise InputBlocked('No touch point for this control')
    try:
        buttons = plistlib.loads(Path(profile).read_bytes())['buttonModels']
        transform, = [b['transform'] for b in buttons if b['keyName'].lower() == key.lower()]
        x, y = transform['xCoord'], transform['yCoord']
        if 0 <= x < 1 and 0 <= y < 1 and width and height:
            return int(x * width), int(y * height)
    except (OSError, plistlib.InvalidFileException, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise InputBlocked('Invalid or ambiguous PlayCover touch binding') from exc
    raise InputBlocked('PlayCover touch point outside captured content')


def _selected(folder):
    index = folder / '.config.plist'
    if folder.is_symlink() or index.is_symlink() or not index.is_file():
        raise InputBlocked('Import a single default PlayCover keymap first')
    config = plistlib.loads(index.read_bytes())
    order = config.get('keymapOrder', [])
    if not isinstance(order, list) or len(order) != 1 or order[0] != config.get('defaultKm'):
        raise InputBlocked('Ambiguous PlayCover keymap selection')
    url = urlparse(order[0]['relative'])
    path = Path(unquote(url.path))
    if (url.scheme not in ('', 'file') or url.netloc or path.parent != folder
            or path.suffix != '.plist' or path.name.startswith('.') or path.is_symlink() or not path.is_file()):
        raise InputBlocked('Invalid PlayCover keymap path')
    return path


def _unchanged(path, data):
    return not path.is_symlink() and path.is_file() and path.read_bytes() == data


@contextmanager
def mapping_session(profile, bundle, reload, *, folder=None):
    """Use a matching profile or temporarily populate one empty, unambiguous default."""
    try:
        template = Path(profile).read_bytes()
        data = plistlib.loads(template)
        if not bundle or Path(bundle).name != bundle or bundle in ('.', '..') or data['bundleIdentifier'] != bundle:
            raise InputBlocked('PlayCover profile does not belong to the selected application')
        folder = folder or Path.home() / 'Library/Containers/io.playcover.PlayCover/Keymapping' / bundle
        path = _selected(folder)
        original = path.read_bytes()
        current = plistlib.loads(original)
        installed = current == data
        sections = ('buttonModels', 'joystickModel', 'mouseAreaModel', 'draggableButtonModels')
        if not installed and (current.get('bundleIdentifier') != bundle or current.get('version') != data['version']
                              or any(current.get(k) != [] for k in sections)):
            raise InputBlocked('Existing PlayCover bindings will not be overwritten')
    except (OSError, plistlib.InvalidFileException, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise InputBlocked('Cannot validate the active PlayCover profile') from exc

    with _profile_scope(path, original, original if installed else template, reload, 'backup') as verify:
        yield verify


@contextmanager
def mapped_button(verify, profile, key, x, y, reload, *, stick_size=None):
    """Temporarily move a named button or the sole keyboard joystick (key=None)."""
    if not (0 <= x < 1 and 0 <= y < 1):
        raise ValueError('PlayCover coordinates outside content')
    path, original = verify()
    data = plistlib.loads(original)
    if data != plistlib.loads(Path(profile).read_bytes()):
        raise InputBlocked('PlayCover base profile changed')
    if key is None:
        matches = [b for b in data['joystickModel'] if b['keyName'] == 'Keyboard']
    else:
        matches = [b for b in data['buttonModels'] if b['keyName'].lower() == key.lower()]
    if len(matches) != 1:
        raise InputBlocked('Expected one coordinate binding in PlayCover')
    matches[0]['transform'].update(xCoord=float(x), yCoord=float(y))
    if stick_size is not None:
        if key is not None or not 0 < stick_size <= 100:
            raise ValueError('Invalid scroll stick size')
        matches[0]['transform']['size'] = float(stick_size)
    with _profile_scope(path, original, plistlib.dumps(data), reload, 'button-backup') as check:
        yield check


@contextmanager
def _profile_scope(path, original, template, reload, suffix):
    folder = path.parent

    def verify():
        try:
            if _selected(folder) != path or not _unchanged(path, template):
                raise InputBlocked('PlayCover bindings changed during the task')
            return path, template
        except (OSError, plistlib.InvalidFileException, KeyError, ValueError, TypeError, AttributeError) as exc:
            raise InputBlocked('Cannot verify the active PlayCover profile') from exc

    backup = folder / ('.' + path.name + '.ok-script-' + suffix)
    if backup.exists():
        raise InputBlocked(f'Outstanding PlayCover backup at {backup}')
    if original == template:
        verify()
        reload()
        verify()
        yield verify
        return

    try:
        with backup.open('xb') as stream:
            stream.write(original)
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        raise InputBlocked(f'Cannot create exclusive PlayCover backup at {backup}') from exc

    replaced = False
    try:
        stream = NamedTemporaryFile(dir=folder, delete=False)
        temp = Path(stream.name)
        try:
            with stream:
                stream.write(template)
                stream.flush()
                os.fsync(stream.fileno())
            if _selected(folder) != path or not _unchanged(path, original):
                raise InputBlocked('PlayCover bindings changed before activation')
            os.replace(temp, path)
            replaced = True
        finally:
            temp.unlink(missing_ok=True)
        reload()
        verify()
        yield verify
    finally:
        if not replaced:
            if _unchanged(backup, original):
                backup.unlink()
        elif _unchanged(path, template) and _unchanged(backup, original):
            os.replace(backup, path)
            try:
                if _selected(folder) == path:
                    reload()
            except (InputBlocked, OSError, ValueError, KeyError, TypeError, AttributeError, plistlib.InvalidFileException):
                logger.warning('PlayCover profile restored on disk, reload unavailable', exc_info=True)
        else:
            logger.warning('External changes preserved. Original PlayCover backup: %s', backup)
