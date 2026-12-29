# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Joolim Lee
"""Plugin entry point: one toolbar button that opens the Easy Plan3D window."""
import os

from qgis.PyQt.QtGui import QAction, QIcon

MENU = "Easy Plan3D"


class EasyPlan3D:
    def __init__(self, iface):
        self.iface = iface
        self.window = None
        self.action = None

    def initGui(self):
        self.action = QAction(QIcon(os.path.join(os.path.dirname(__file__), "icon.svg")), MENU, self.iface.mainWindow())
        self.action.triggered.connect(self.show)
        self.iface.addToolBarIcon(self.action)
        self.iface.addPluginToMenu(MENU, self.action)

    def show(self, *_):
        if self.window is None:
            from .window import PlanWindow
            self.window = PlanWindow(self.iface)
        self.window.show()
        self.window.opened()
        self.window.raise_()
        self.window.activateWindow()

    def unload(self):
        if self.window is not None:
            self.window.cleanup()
            self.window.close()
            self.window.deleteLater()
            self.window = None
        self.iface.removePluginMenu(MENU, self.action)
        self.iface.removeToolBarIcon(self.action)
