from PySide6.QtCore import Qt
from PySide6.QtWidgets import QWidget

from ok.ui.qt.kit.theme import theme
from ok.ui.qt.kit.window import TitleBar


class BaseWindow(QWidget):
    """Frameless host for app windows that manage their own top-level layout."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._size_limits = None
        self.updateFrameless()
        self.titleBar = TitleBar(self)
        self.windowTitleChanged.connect(self.titleBar.set_title)
        self.windowIconChanged.connect(self.titleBar.set_icon)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        theme.install(self)

    def updateFrameless(self):
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)

    def setResizeEnabled(self, enabled):
        if not enabled and self._size_limits is None:
            self._size_limits = self.minimumSize(), self.maximumSize()
            self.setFixedSize(self.size())
        elif enabled and self._size_limits is not None:
            minimum, maximum = self._size_limits
            self.setMinimumSize(minimum)
            self.setMaximumSize(maximum)
            self._size_limits = None

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.titleBar.resize(self.width(), self.titleBar.height())
