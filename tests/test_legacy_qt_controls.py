import os
import unittest
from importlib.util import find_spec
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from ok import og
from ok.ui.qt.tasks.ModifyListDialog import ModifyListDialog
from ok.ui.qt.widget.BaseWindow import BaseWindow
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication


class Config(dict):
    def get_default(self, key):
        return self[key]


class TestLegacyControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.enterContext(patch.object(og, 'app', SimpleNamespace(tr=lambda value: value)))
        self.addCleanup(QApplication.sendPostedEvents, None, QEvent.Type.DeferredDelete)

    def test_frameless_window_supports_app_owned_splash(self):
        window = BaseWindow()
        self.addCleanup(window.deleteLater)
        limits = (window.minimumSize(), window.maximumSize())
        window.titleBar.hide()
        window.setResizeEnabled(False)
        window.setWindowFlags(window.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        window.updateFrameless()
        window.setFixedSize(420, 150)
        self.assertEqual(window.minimumSize(), window.maximumSize())
        self.assertTrue(window.titleBar.isHidden())
        self.assertTrue(window.windowFlags() & Qt.WindowType.FramelessWindowHint)
        self.assertTrue(window.windowFlags() & Qt.WindowType.WindowStaysOnTopHint)
        window.setResizeEnabled(True)
        self.assertEqual((window.minimumSize(), window.maximumSize()), limits)

    def test_legacy_list_panel_and_cancel(self):
        parent = BaseWindow()
        self.addCleanup(parent.deleteLater)
        dialog = ModifyListDialog(['old'], parent, ['first', 'second'])
        self.assertIs(dialog.widget, dialog.panel)
        results = []
        dialog.list_modified.connect(results.append)
        dialog.add_available_item('first')
        dialog.cancel()
        self.assertEqual(results, [['old']])

    @unittest.skipUnless(find_spec('qfluentwidgets'), 'optional Fluent controls')
    def test_legacy_control_factory_and_writeback(self):
        from ok.ui.qt.tasks.ConfigItemFactory import config_widget
        from ok.ui.qt.tasks.LabelAndWidget import LabelAndWidget

        config = Config(flag=False, count=0, choice='a', selected=['a'])
        schema = {
            'count': {'min': 0, 'max': 10},
            'choice': {'type': 'drop_down', 'options': ['a', 'b']},
            'selected': {'type': 'multi_selection', 'options': ['a', 'b']},
        }
        rows = {}
        for key, value in config.items():
            row = config_widget(schema, {key: 'Description'}, config, key, value, None)
            self.addCleanup(row.deleteLater)
            self.assertIsInstance(row, LabelAndWidget)
            self.assertEqual(row.title.text(), key)
            self.assertEqual(row.contentLabel.text(), 'Description')
            rows[key] = row
        rows['flag'].switch_button.setChecked(True)
        rows['count'].spin_box.setValue(12)
        rows['choice'].combo_box.setCurrentIndex(1)
        rows['selected'].check_boxes[1].setChecked(True)
        self.assertEqual(config, {'flag': True, 'count': 10, 'choice': 'b', 'selected': ['a', 'b']})
