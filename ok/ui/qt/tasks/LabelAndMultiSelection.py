from PySide6.QtCore import Qt

from ok import og
from ok.ui.qt.tasks.ConfigLabelAndWidget import ConfigLabelAndWidget
from ok.ui.qt.widget.FlowLayout import FlowLayout


class LabelAndMultiSelection(ConfigLabelAndWidget):

    def __init__(self, config_desc, options, config, key: str):
        from qfluentwidgets import CheckBox

        super().__init__(config_desc, config, key)
        self.key = key
        self.tr_dict = {}
        self.tr_options = []
        self.user_action = True
        for option in options:
            tr = og.app.tr(option)
            self.tr_options.append(tr)
            self.tr_dict[tr] = option
        self.content_layout = FlowLayout(alignment=Qt.AlignRight, max_columns=2)
        self.add_widget(self.content_layout, stretch=1)
        # The base row reserves a spacer before controls. Let this control
        # take that space so its single-line labels can flow into columns.
        self.layout.setStretch(1, 0)
        self.layout.setStretch(2, 1)
        self.check_boxes = []
        for option in self.tr_options:
            checkbox = CheckBox(option)
            checkbox.checkStateChanged.connect(self.check_changed)
            self.check_boxes.append(checkbox)
            self.content_layout.add_widget(checkbox)
        self.update_value()

    def check_changed(self, checked):
        options = []
        for checkbox in self.check_boxes:
            if checkbox.isChecked():
                option = self.tr_dict.get(checkbox.text())
                options.append(option)
        if self.user_action:
            self.update_config(options)

    def update_value(self):
        self.user_action = False
        for checkbox in self.check_boxes:
            checkbox.setChecked(self.tr_dict[checkbox.text()] in self.config[self.key])
        self.user_action = True
