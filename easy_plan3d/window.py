# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Joolim Lee
"""The Easy Plan3D window."""
import html
import json
import os
import tempfile
import time

from qgis.core import (QgsApplication, QgsCoordinateTransform, QgsFeedback, QgsGeometry, QgsMapLayerProxyModel, QgsPointXY, QgsProject, QgsRectangle, QgsSettings,
                       QgsTask, QgsWkbTypes)
from qgis.gui import QgsCollapsibleGroupBox, QgsFileWidget, QgsMapLayerComboBox, QgsRubberBand
from qgis.PyQt import sip
from qgis.PyQt.QtCore import QPoint, QSize, Qt, QTimer, QUrl
from qgis.PyQt.QtGui import QColor, QDesktopServices
from qgis.PyQt.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog, QFormLayout, QGridLayout,
                                 QGroupBox, QHBoxLayout, QHeaderView, QLabel, QProgressBar, QPushButton, QRadioButton, QScrollArea, QSlider, QSpinBox,
                                 QTableWidget, QTableWidgetItem, QTabWidget, QTextBrowser, QVBoxLayout, QWidget)

from . import engine, fill, layers, masses, scene
from .texts import tr

BLOCK_FIELDS = ("BLOCK_NAME", "블록명", "BLOCK", "가구번호", "획지명", "NAME", "이름")
USE_FIELDS = ("LAND_USE", "세부용도", "용지구분", "토지이용", "용도", "LANDUSE", "USE")
ID_FIELDS = ("LOT_ID",)
GROUND_FIELDS = ("ELEV", "ELEVATION", "HEIGHT", "Z", "CONT", "CONTOUR", "등고수치", "높이", "표고", "수치")
GEOM_Z = "\0z"
MARK = "#FFF3D6"            # behind numbers that are assumptions
ERRORS = {
    "no_metric_crs": "No layer uses a coordinate system in metres. Reproject one layer first (for example EPSG:5179 or UTM).",
    "layer_no_crs": "Layer {d} has no coordinate system. Set it first.",
    "no_heights": "No ground heights were found in or near the lots.",
    "no_ground": "No ground heights were found in or near the lots.",
    "too_big": "The grid would have {d} million cells (limit 25). Use a larger cell.",
    "write": "Could not write {d}.",
    "open_dem": "Could not read the DEM {d}.",
    "no_lots": "The layer has no lots with a shape.",
    "empty_table": "The table is empty.",
    "no_names": "The first line of the table needs a column block_name or land_use. Found: {d}",
}


def find_field(layer, names):
    have = {f.name().upper(): f.name() for f in layer.fields()} if layer else {}
    return next((have[n] for n in names if n in have), None)


def spin(value, lo, hi, step, suffix=" m", decimals=1):
    s = QDoubleSpinBox()
    s.setDecimals(decimals)
    s.setRange(lo, hi)
    s.setSingleStep(step)
    s.setValue(value)
    s.setSuffix(suffix)
    return s


def whole(value, lo, hi, suffix=""):
    s = QSpinBox()
    s.setRange(lo, hi)
    s.setValue(value)
    s.setSuffix(suffix)
    return s


def wrapped(text="", color="gray"):
    w = QLabel(text)
    w.setWordWrap(True)
    w.setStyleSheet(f"color: {color}")
    return w


def text_of(v):
    """A field value as text; NULL gives an empty text."""
    t = "" if v is None else str(v).strip()
    return "" if t == "NULL" else t


def type_combo(first=None):
    c = QComboBox()
    if first:
        c.addItem(first, None)
    for t in fill.TYPES:
        c.addItem(tr("type_" + t), t)
    return c


class BuildTask(QgsTask):
    def __init__(self, kwargs, done):
        super().__init__("Easy Plan3D", QgsTask.Flag.CanCancel)
        self.kwargs, self.done = kwargs, done
        self.feedback = QgsFeedback()
        self.feedback.progressChanged.connect(self.setProgress)
        self.result = self.error = None

    def run(self):
        try:
            self.result = layers.run(feedback=self.feedback, **self.kwargs)
            return True
        except (engine.Cancelled, fill.Cancelled):
            return False
        except Exception as x:  # shown in the window
            self.error = x
            return False

    def cancel(self):
        self.feedback.cancel()
        super().cancel()

    def finished(self, good):
        if self.done:
            self.done(self)


class PlanWindow(QDialog):
    SIZE = QSize(620, 700)

    def __init__(self, iface):
        super().__init__(iface.mainWindow())
        self.iface = iface
        self.task = self.canvas = self.study = self.source = self.ground = None
        self.rows, self.rules_path = [], ""
        self.typed, self.by_lot = {}, {}        # {land use: {name: value}}, {lot id: type}
        self.placed = self.filling = False
        self.band = QgsRubberBand(iface.mapCanvas(), QgsWkbTypes.GeometryType.PolygonGeometry)
        self.band.setFillColor(QColor(0, 0, 0, 0))
        self.band.setStrokeColor(QColor("#D0021B"))
        self.band.setWidth(3)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(300)
        self.timer.timeout.connect(self.relook)
        self.setWindowTitle("Easy Plan3D")
        self.tabs = QTabWidget()
        self.tabs.addTab(self._scroll(self._setup_tab()), tr("Set up"))
        self.tabs.addTab(self._result_tab(), tr("Result"))
        self.report = QTextBrowser()
        self.report.setMaximumHeight(130)
        self.bar = QProgressBar()
        self.bar.hide()
        self.btn_cancel, self.btn_help, self.btn_run = (QPushButton(tr(t)) for t in ("Cancel", "Help", "Create 3D"))
        self.btn_cancel.hide()
        self.btn_cancel.clicked.connect(lambda *_: self.task and self.task.cancel())
        self.btn_help.clicked.connect(self.show_help)
        self.btn_run.clicked.connect(self.start)
        self.btn_run.setStyleSheet("font-weight: bold")
        foot = QHBoxLayout()
        foot.addWidget(self.btn_help)
        foot.addWidget(self.bar, 1)
        foot.addStretch()
        foot.addWidget(self.btn_cancel)
        foot.addWidget(self.btn_run)
        main = QVBoxLayout(self)
        main.setContentsMargins(6, 6, 6, 6)
        main.addWidget(self.tabs, 1)
        main.addWidget(self.report)
        main.addLayout(foot)
        for b in self.findChildren(QPushButton):        # Enter confirms a number and must not start anything
            b.setAutoDefault(False)
        for c in self.findChildren(QComboBox):          # long layer names must not widen the window
            c.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            c.setMinimumContentsLength(8)
        P = QgsProject.instance()
        P.cleared.connect(self.reset)
        P.layersAdded.connect(self.layers_added)
        iface.projectRead.connect(self.restore)
        self.exclude()
        self.suggest()
        self.lots_changed()

    # ---- parts of the window
    @staticmethod
    def _scroll(w):
        s = QScrollArea()
        s.setWidgetResizable(True)
        s.setFrameShape(QScrollArea.Shape.NoFrame)
        s.setWidget(w)
        return s

    @staticmethod
    def _layer_combo(kind):
        c = QgsMapLayerComboBox()
        c.setFilters(kind)
        c.setAllowEmptyLayer(True)
        c.setLayer(None)
        return c

    def _setup_tab(self):
        body = QWidget()
        col = QVBoxLayout(body)
        K = QgsMapLayerProxyModel.Filter
        # 1
        box = QGroupBox(tr("1  Lots"))
        form = QFormLayout(box)
        self.lots, self.f_block, self.f_use = self._layer_combo(K.PolygonLayer), QComboBox(), QComboBox()
        self.lots_info = wrapped()
        form.addRow(tr("Layer with the lots"), self.lots)
        form.addRow(tr("Block name"), self.f_block)
        form.addRow(tr("Land use"), self.f_use)
        form.addRow(self.lots_info)
        self.lots.layerChanged.connect(self.lots_changed)
        self.f_block.currentIndexChanged.connect(self.read_lots)
        self.f_use.currentIndexChanged.connect(self.read_lots)
        col.addWidget(box)
        # 2
        box = QGroupBox(tr("2  Table of rules"))
        v = QVBoxLayout(box)
        line = QHBoxLayout()
        self.btn_template, self.btn_open, self.btn_clear = (QPushButton(tr(t)) for t in ("Make an empty table…", "Open a table…", "Without a table"))
        for b, f in ((self.btn_template, self.make_table), (self.btn_open, self.ask_table), (self.btn_clear, lambda *_: self.set_table(""))):
            b.clicked.connect(f)
            line.addWidget(b)
        line.addStretch()
        v.addLayout(line)
        self.rules_info = wrapped()
        v.addWidget(self.rules_info)
        col.addWidget(box)
        # 3
        box = QGroupBox(tr("3  How to fill the lots"))
        v = QVBoxLayout(box)
        self.uses = QTableWidget(0, 6)
        self.uses.setHorizontalHeaderLabels([tr(t) for t in ("Land use", "Lots", "Fill with", "Coverage %", "Floor area ratio %", "Floors")])
        self.uses.verticalHeader().hide()
        self.uses.setEditTriggers(QAbstractItemView.EditTrigger.AllEditTriggers)
        self.uses.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.uses.setMinimumHeight(170)
        self.uses.itemChanged.connect(self.typed_value)
        v.addWidget(self.uses)
        v.addWidget(wrapped(tr("Used where the table of rules says nothing. Yellow numbers are assumptions of the plugin, not legal limits.")))
        col.addWidget(box)
        # 4
        box = QGroupBox(tr("4  Ground"))
        g = QGridLayout(box)
        self.by_flat, self.by_dem, self.by_lines = (QRadioButton(tr(t)) for t in ("Level ground", "DEM", "Contours or spot heights"))
        self.by_flat.setChecked(True)
        self.dem, self.lines, self.f_lines = self._layer_combo(K.RasterLayer), self._layer_combo(K.HasGeometry), QComboBox()
        g.addWidget(self.by_flat, 0, 0)
        g.addWidget(self.by_dem, 1, 0)
        g.addWidget(self.dem, 1, 1, 1, 2)
        g.addWidget(self.by_lines, 2, 0)
        g.addWidget(self.lines, 2, 1)
        g.addWidget(self.f_lines, 2, 2)
        g.setColumnStretch(1, 2)
        g.setColumnStretch(2, 1)
        self.lines.layerChanged.connect(self.lines_changed)
        self.dem.layerChanged.connect(lambda x: x and self.by_dem.setChecked(True))
        col.addWidget(box)
        # more
        box = QgsCollapsibleGroupBox(tr("More settings"))
        form = QFormLayout(box)
        o = fill.OPTIONS
        self.share = whole(100, 10, 100, " %")
        self.row_ratio = spin(o["row_ratio"], .3, 2.0, .1, " ×", 2)
        self.setback = spin(o["setback"], 0, 30, .5)
        self.unit_area = whole(110, 30, 400, " m²")
        self.units_floor = whole(o["units_floor"], 1, 12)
        self.slab_storey, self.block_storey = spin(o["slab_storey"], 2.5, 6, .1), spin(o["block_storey"], 2.5, 8, .1)
        self.podium = whole(o["podium"], 1, 10)
        self.trees = QCheckBox(tr("Trees and paths (for the picture only)"))
        self.trees.setChecked(True)
        self.roads = QCheckBox(tr("Colour the strips between the lots as roads (for the picture only)"))
        self.roads.setChecked(True)
        self.form = QComboBox()
        for k, t in (("auto", "By the number of floors"), ("slab", "Slabs"), ("angled", "Angled buildings")):
            self.form.addItem(tr(t), k)
        self.own = self._layer_combo(K.PolygonLayer)
        self.cell = spin(2, .5, 50, 1)
        self.folder = QgsFileWidget()
        self.folder.setStorageMode(QgsFileWidget.StorageMode.GetDirectory)
        self.folder.lineEdit().setPlaceholderText(tr("Next to the project if empty"))
        for name, w in (("Share of the floor area ratio to use", self.share), ("Distance of buildings from the lot line", self.setback),
                        ("Apartments: distance in front of a building, times the height", self.row_ratio), ("Apartments: shape of the buildings", self.form), ("Apartments: floor area of one household", self.unit_area),
                        ("Apartments: households on one floor", self.units_floor), ("Apartments: floor height", self.slab_storey),
                        ("Podiums and towers: floor height", self.block_storey), ("Floors of a podium", self.podium),
                        ("Layer with own buildings", self.own), ("Cell size of the ground", self.cell), ("Save in", self.folder)):
            form.addRow(tr(name), w)
        form.addRow(self.trees)
        form.addRow(self.roads)
        self.numbers = {"share": self.share, "row_ratio": self.row_ratio, "setback": self.setback, "unit_area": self.unit_area, "units_floor": self.units_floor,
                        "slab_storey": self.slab_storey, "block_storey": self.block_storey, "podium": self.podium, "cell": self.cell}
        box.setCollapsed(True)
        col.addWidget(box)
        col.addStretch()
        return body

    def _result_tab(self):
        body = QWidget()
        v = QVBoxLayout(body)
        self.checks = QTableWidget(0, 9)
        self.checks.setHorizontalHeaderLabels([tr(t) for t in ("Block", "Land use", "Fill with", "Coverage %", "Floor area ratio %", "Floors", "Households", "Spacing", "Notes")])
        self.checks.verticalHeader().hide()
        self.checks.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.checks.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.checks.horizontalHeader().setStretchLastSection(True)
        self.checks.itemSelectionChanged.connect(self.picked)
        v.addWidget(wrapped(tr("Each cell reads: result / limit. Click a row to see the lot. Yellow: the limit is an assumption.")))
        v.addWidget(self.checks, 1)
        line = QHBoxLayout()
        self.only_notes = QCheckBox(tr("Only lots with notes"))
        self.only_notes.toggled.connect(self.filter_checks)
        self.btn_from_map = QPushButton(tr("Take the lots selected on the map"))
        self.btn_from_map.clicked.connect(self.from_map)
        line.addWidget(self.only_notes)
        line.addStretch()
        line.addWidget(self.btn_from_map)
        v.addLayout(line)
        line = QHBoxLayout()
        self.new_type, self.btn_type = type_combo(tr("(as in the table)")), QPushButton(tr("Change and create again"))
        self.btn_type.clicked.connect(self.change_type)
        self.btn_massing = QPushButton(tr("Edit in Easy Massing"))
        self.btn_massing.clicked.connect(self.to_massing)
        line.addWidget(QLabel(tr("Selected lots:")))
        line.addWidget(self.new_type)
        line.addWidget(self.btn_type)
        line.addWidget(self.btn_massing)
        line.addStretch()
        v.addLayout(line)
        line = QHBoxLayout()
        line.addWidget(QLabel(tr("View")))
        for k, t in (("SE", "From SE"), ("SW", "From SW"), ("NW", "From NW"), ("NE", "From NE"), ("top", "From above")):
            b = QPushButton(tr(t))
            b.clicked.connect(lambda *_, k=k: self.look_from(k))
            line.addWidget(b)
        self.near = QCheckBox(tr("Selected lot"))
        line.addWidget(self.near)
        line.addStretch()
        v.addLayout(line)
        line = QHBoxLayout()
        self.opacity = QSlider(Qt.Orientation.Horizontal)
        self.opacity.setRange(40, 100)
        self.opacity.setValue(round(100 * scene.LOOK["opacity"]))
        self.opacity.sliderReleased.connect(self.timer.start)
        self.see_shadows, self.see_floors, self.see_trees = (QCheckBox(tr(t)) for t in ("Shadows", "Floor lines", "Trees"))
        line.addWidget(QLabel(tr("Building opacity")))
        line.addWidget(self.opacity)
        for c in (self.see_shadows, self.see_floors, self.see_trees):
            c.setChecked(True)
            c.toggled.connect(lambda *_: self.timer.start())
            line.addWidget(c)
        self.btn_image, self.btn_folder = QPushButton(tr("Save image")), QPushButton(tr("Open folder"))
        self.btn_image.clicked.connect(self.ask_image)
        self.btn_folder.clicked.connect(lambda *_: self.study and QDesktopServices.openUrl(QUrl.fromLocalFile(self.study["out_dir"])))
        line.addWidget(self.btn_image)
        line.addWidget(self.btn_folder)
        v.addLayout(line)
        v.addWidget(wrapped(tr("disclaimer"), "#8A5A00"))
        return body

    # ---- window
    def opened(self):
        if self.placed:
            return
        self.placed = True
        room = self.screen().availableGeometry()
        self.resize(min(self.SIZE.width(), room.width() - 40), min(self.SIZE.height(), room.height() - 60))
        saved, corner = QgsSettings().value("easy_plan3d/pos"), self.iface.mainWindow().mapToGlobal(QPoint(8, 60))
        if saved is not None and any(s.availableGeometry().contains(saved + QPoint(40, 20)) for s in QApplication.screens()):
            corner = saved
        self.move(corner)
        self.restore()

    def closeEvent(self, event):
        QgsSettings().setValue("easy_plan3d/pos", self.pos())
        self.band.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
        super().closeEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:        # must not close the window
            return event.accept()
        super().keyPressEvent(event)

    def say(self, text, warn=False):
        self.report.setHtml(f'<span style="color:{"#B00020" if warn else "#333"}">{text}</span>')

    def fail(self, x):
        code = getattr(x, "code", None)
        d = html.escape(str(getattr(x, "detail", "") or x))
        self.say(tr(ERRORS[code]).format(d=d) if code in ERRORS else tr("Could not finish: {d}").format(d=html.escape(f"{type(x).__name__}: {x}")), warn=True)

    # ---- project
    def exclude(self):
        """Results of the plugin are not offered as input."""
        own = [x for x in QgsProject.instance().mapLayers().values() if x.customProperty(scene.ROLE) == "result"]
        for c in (self.lots, self.dem, self.lines, self.own):
            c.setExceptedLayerList(own)

    def layers_added(self, *_):
        QTimer.singleShot(0, self._new_layers)

    def _new_layers(self):
        self.exclude()
        if self.lots.currentLayer() is None:
            self.suggest()

    def suggest(self):
        """Take the lots of Easy CAD2Lots when they are open."""
        for lyr in QgsProject.instance().mapLayers().values():
            if lyr.customProperty(scene.ROLE) != "result" and hasattr(lyr, "fields") and lyr.isSpatial() and lyr.geometryType() == QgsWkbTypes.GeometryType.PolygonGeometry \
                    and find_field(lyr, ("BLOCK_NAME",)) and find_field(lyr, ("LAND_USE",)):
                return self.lots.setLayer(lyr)

    def reset(self):
        self.timer.stop()
        self.study = self.ground = None
        self.typed, self.by_lot = {}, {}
        self.rows, self.rules_path = [], ""
        self.checks.setRowCount(0)
        self.report.clear()
        self.band.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
        self.read_lots()

    def keep(self):
        """Choices are kept with the project."""
        ids = {k: c.currentLayer().id() if c.currentLayer() else "" for k, c in (("layer", self.lots), ("dem", self.dem), ("lines", self.lines), ("own", self.own))}
        QgsProject.instance().writeEntry("easy_plan3d", "state", json.dumps(
            {**ids, "block": self.f_block.currentData(), "use": self.f_use.currentData(), "ground": "dem" if self.by_dem.isChecked() else "lines" if self.by_lines.isChecked() else "flat",
             "elev": self.f_lines.currentData(), "rules": self.rules_path, "typed": self.typed, "by_lot": {str(k): v for k, v in self.by_lot.items()},
             "numbers": {k: w.value() for k, w in self.numbers.items()}, "trees": self.trees.isChecked(), "roads": self.roads.isChecked(), "form": self.form.currentData()}, ensure_ascii=False))

    def restore(self, *_):
        text = QgsProject.instance().readEntry("easy_plan3d", "state")[0]
        try:
            s = json.loads(text) if text else None
        except ValueError:
            s = None
        if not s:
            return
        for k, c in (("layer", self.lots), ("dem", self.dem), ("lines", self.lines), ("own", self.own)):
            lyr = QgsProject.instance().mapLayer(s.get(k, ""))
            if lyr is not None:
                c.setLayer(lyr)
        for k, c in (("block", self.f_block), ("use", self.f_use), ("elev", self.f_lines)):
            if k in s and c.findData(s[k]) >= 0:
                c.setCurrentIndex(c.findData(s[k]))
        {"dem": self.by_dem, "lines": self.by_lines}.get(s.get("ground"), self.by_flat).setChecked(True)
        for k, v in s.get("numbers", {}).items():
            if k in self.numbers:
                self.numbers[k].setValue(v)
        self.trees.setChecked(s.get("trees", True))
        self.roads.setChecked(s.get("roads", True))
        self.form.setCurrentIndex(max(0, self.form.findData(s.get("form", "auto"))))
        self.source = self.lots.currentLayer()
        self.typed, self.by_lot = s.get("typed", {}), {int(k): v for k, v in s.get("by_lot", {}).items()}
        if s.get("rules") and os.path.exists(s["rules"]):
            self.set_table(s["rules"], keep=False)
        else:
            self.read_lots()

    # ---- 1 lots
    def lots_changed(self, *_):
        lyr = self.lots.currentLayer()
        for c, names in ((self.f_block, BLOCK_FIELDS), (self.f_use, USE_FIELDS)):
            c.blockSignals(True)
            c.clear()
            c.addItem(tr("(none)"), None)
            for f in lyr.fields() if lyr else ():
                c.addItem(f.name(), f.name())
            c.setCurrentIndex(max(0, c.findData(find_field(lyr, names))))
            c.blockSignals(False)
        if lyr is not self.source:
            if self.source is not None:         # choices for single lots belong to the old layer
                self.by_lot = {}
            self.source = lyr
        self.read_lots()

    def collect(self, crs=None):
        """The lots of the layer as shapes in crs, or without shapes for the overview."""
        lyr = self.lots.currentLayer()
        if lyr is None:
            return []
        fb, fu, fi, fs = self.f_block.currentData(), self.f_use.currentData(), find_field(lyr, ID_FIELDS), find_field(lyr, ("STATUS",))
        t = QgsCoordinateTransform(lyr.crs(), crs, QgsProject.instance()) if crs else None
        out, seen = [], set()
        for f in lyr.getFeatures():
            g = QgsGeometry(f.geometry())
            if g.isEmpty():
                continue
            i = f[fi] if fi else None
            i = int(i) if isinstance(i, int) and i not in seen else f.id()
            while i in seen:
                i += 1000000
            seen.add(i)
            x = {"id": i, "fid": f.id(), "block": text_of(f[fb]) if fb else "", "use": text_of(f[fu]) if fu else "", "open": bool(fs) and text_of(f[fs]) == "check"}
            if t:
                if QgsWkbTypes.isCurvedType(g.wkbType()):
                    g.convertToStraightSegment()
                g.transform(t)
                x["geom"] = fill.clean(layers.to_shape(g))
            out.append(x)
        return out

    def read_lots(self, *_):
        found = self.collect()
        uses, blocks = {}, [x["block"] for x in found if x["block"]]
        for x in found:
            uses[x["use"]] = uses.get(x["use"], 0) + 1
        n = sum(x["open"] for x in found)
        text = ""
        if self.lots.currentLayer() is not None:
            text = tr("{n} lots, {b} with a block name.").format(n=len(found), b=len(blocks))
            if n:
                text += " " + tr("{n} lots are still marked \"check\" in Easy CAD2Lots. Look at them first, or go on with their present values.").format(n=n)
            if self.f_use.currentData() is None:
                text += " " + tr("Choose the field with the land use. Without it, only lots named in the table are built on.")
        self.lots_info.setText(text or tr("Choose a layer. Lots made with Easy CAD2Lots are recognised."))
        self.filling = True
        self.uses.setRowCount(0)
        self.combos = {}
        for r, (u, n) in enumerate(sorted(uses.items(), key=lambda t: -t[1])):
            self.uses.insertRow(r)
            typ, bcr, far, floors, _ = fill.profile(u)
            mine = self.typed.get(u, {})
            for c, v in enumerate((u or tr("(empty)"), str(n))):
                i = QTableWidgetItem(v)
                i.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                i.setData(Qt.ItemDataRole.UserRole, u)
                self.uses.setItem(r, c, i)
            combo = type_combo()
            combo.setCurrentIndex(combo.findData(mine.get("type", typ)))
            combo.currentIndexChanged.connect(lambda _, u=u, c=combo: self.typed_type(u, c.currentData()))
            self.uses.setCellWidget(r, 2, combo)
            self.combos[u] = combo
            for c, (k, v) in enumerate((("bcr", bcr), ("far", far), ("floors", floors)), 3):
                i = QTableWidgetItem(f"{mine.get(k, v):g}" if mine.get(k, v) else "")
                i.setData(Qt.ItemDataRole.UserRole, k)
                if k not in mine and v:
                    i.setBackground(QColor(MARK))
                    i.setForeground(QColor("#222222"))
                self.uses.setItem(r, c, i)
        self.uses.resizeColumnsToContents()
        self.uses.setColumnWidth(2, 170)
        self.uses.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.filling = False
        self.tell_match(found)

    def typed_type(self, use, typ):
        self.typed.setdefault(use, {})["type"] = typ
        self.keep()
        self.tell_match()

    def typed_value(self, item):
        if self.filling or item.column() < 3:
            return
        use, k = self.uses.item(item.row(), 0).data(Qt.ItemDataRole.UserRole), item.data(Qt.ItemDataRole.UserRole)
        try:
            v = fill.value(item.text())
            if v is not None and (v <= 0 or k == "bcr" and v > 100 or k == "floors" and v > 200):
                raise fill.PlanError("bad_number", item.text())
        except fill.PlanError:
            self.say(tr("\"{d}\" is not a number that can be used here.").format(d=html.escape(item.text())), warn=True)
            v = self.typed.get(use, {}).get(k)
        mine = self.typed.setdefault(use, {})
        if v is None:
            mine.pop(k, None)
        else:
            mine[k] = v
        self.keep()
        QTimer.singleShot(0, self.read_lots)

    # ---- 2 table
    def make_table(self, *_):
        found = self.collect()
        if not found:
            return self.say(tr("Choose the layer with the lots first."), warn=True)
        start = os.path.join(QgsProject.instance().homePath() or os.path.expanduser("~"), "plan_rules.csv")
        path, _ = QFileDialog.getSaveFileName(self, tr("Make an empty table…"), start, "CSV (*.csv)")
        if not path:
            return
        try:
            fill.write_template(path, found, {u: {"type": c.currentData()} for u, c in self.combos.items()})
        except OSError:
            return self.fail(engine.SurfaceError("write", path))
        self.say(tr("Saved {p}. Fill in the numbers in a spreadsheet, note the document and page under source, save it as CSV, then press Open a table.").format(p=html.escape(path)))
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def ask_table(self, *_):
        path, _ = QFileDialog.getOpenFileName(self, tr("Open a table…"), self.rules_path or QgsProject.instance().homePath(), "CSV (*.csv *.txt *.tsv)")
        if path:
            self.set_table(path)

    def set_table(self, path, keep=True):
        self.problems = []
        try:
            rows, self.problems = fill.read_rules(path) if path else ([], [])
        except (OSError, fill.PlanError) as x:
            self.fail(x)
            return False
        self.rows, self.rules_path = rows, path
        if keep:
            self.keep()
        self.tell_match()
        return True

    def tell_match(self, found=None):
        found = self.collect() if found is None else found
        if not self.rules_path:
            return self.rules_info.setText(tr("No table: every number is an assumption of the plugin. Block names join the table to the lots, or land uses where the block name is empty."))
        facts = fill.attach([{**x, "geom": _NoShape} for x in found], self.rows, self.values(), self.by_lot)[1]
        parts = [f"<b>{html.escape(os.path.basename(self.rules_path))}</b>",
                 tr("{a} of {n} building lots have coverage and floor area ratio from the table.").format(a=facts["from_table"], n=facts["build"])]
        if facts["unused"]:
            parts.append(tr("Rows without a lot: {d}.").format(d=html.escape(", ".join(facts["unused"][:12])) + (" …" if len(facts["unused"]) > 12 else "")))
        bad = getattr(self, "problems", [])
        for line, code, text in bad[:6]:
            parts.append(tr("Line {n}: {d}").format(n=line, d=tr("p_" + code).format(d=html.escape(text))))
        if len(bad) > 6:
            parts.append("<b>" + tr("… and {n} more lines with a problem.").format(n=len(bad) - 6) + "</b>")
        self.rules_info.setText("<br>".join(parts))

    def values(self):
        return {u: {**v, "typed": tuple(v)} for u, v in self.typed.items()}

    # ---- 4 ground
    def lines_changed(self, lyr):
        self.f_lines.clear()
        if lyr is None:
            return
        for f in lyr.fields():
            if f.isNumeric() or f.typeName().lower() in ("string", "text", "varchar"):
                self.f_lines.addItem(f.name(), f.name())
        if QgsWkbTypes.hasZ(lyr.wkbType()):
            self.f_lines.addItem(tr("Z of the geometry"), GEOM_Z)
        self.f_lines.setCurrentIndex(max(0, self.f_lines.findData(find_field(lyr, GROUND_FIELDS))))
        self.by_lines.setChecked(True)

    # ---- run
    def own_buildings(self, crs):
        lyr = self.own.currentLayer()
        if lyr is None:
            return []
        f_f, f_s, f_a = (find_field(lyr, n) for n in (("FLOORS", "층수", "지상층수", "GRND_FLR"), ("STOREY_M", "STOREY"), ("ABOVE_M", "ABOVE")))
        t, out = QgsCoordinateTransform(lyr.crs(), crs, QgsProject.instance()), []
        for f in lyr.getFeatures():
            g = QgsGeometry(f.geometry())
            if g.isEmpty():
                continue
            g.transform(t)
            g = masses.multi(g)
            if g is None:
                continue
            n, s, a = (engine.number(f[k]) if k else None for k in (f_f, f_s, f_a))
            out.append({"geom": g, "floors": max(1, min(200, round(n))) if n else 5, "storey": s if s and 1 <= s <= 50 else 3.3, "above": a if a is None else max(0.0, a)})
        for m, z in zip(out, masses.starts(out)):
            m["above"] = z
        return [{**m, "geom": layers.to_shape(m["geom"]), "units": 0} for m in out]

    def options(self):
        return {"share": self.share.value() / 100, "row_ratio": self.row_ratio.value(), "setback": self.setback.value(), "units_floor": self.units_floor.value(),
                "slab_storey": self.slab_storey.value(), "block_storey": self.block_storey.value(), "podium": self.podium.value(), "trees": self.trees.isChecked(),
                "form": self.form.currentData(), "roads": self.roads.isChecked()}

    def start(self, *_):
        if self.task:
            return
        lyr = self.lots.currentLayer()
        dem = self.dem.currentLayer() if self.by_dem.isChecked() else None
        line = self.lines.currentLayer() if self.by_lines.isChecked() else None
        msg = ("Choose the layer with the lots first." if lyr is None else "Choose a DEM, or use level ground." if self.by_dem.isChecked() and dem is None else
               "Choose a layer with ground heights, or use level ground." if self.by_lines.isChecked() and (line is None or self.f_lines.currentData() is None) else None)
        if msg:
            self.tabs.setCurrentIndex(0)
            return self.say(tr(msg), warn=True)
        if self.rules_path:         # the table may have been changed in a spreadsheet since it was opened
            if not os.path.isfile(self.rules_path):
                self.tabs.setCurrentIndex(0)
                return self.say(tr("The table {d} is no longer there. Open it again, or press Without a table.").format(d=html.escape(self.rules_path)), warn=True)
            if not self.set_table(self.rules_path, keep=False):
                return self.tabs.setCurrentIndex(0)
        QgsApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            if not lyr.crs().isValid():
                raise engine.SurfaceError("layer_no_crs", lyr.name())
            crs = engine.pick_crs([x.crs() for x in (lyr, line, dem) if x is not None] + [QgsProject.instance().crs()])
            found = [x for x in self.collect(crs) if not x["geom"].is_empty]
            if not found:
                raise engine.SurfaceError("no_lots")
            box = QgsRectangle()
            box.setNull()
            for x in found:
                box.combineExtentWith(QgsRectangle(*x["geom"].bounds))
            px = self.cell.value()
            site = engine.snap(box.buffered(max(30.0, .04 * max(box.width(), box.height()))), px)
            ready, facts = fill.attach(found, self.rows, self.values(), self.by_lot)
            for x in ready:
                if not x["unit_area"]:
                    x["unit_area"] = self.unit_area.value()
                    x["from"]["unit_area"] = fill.FROM_DEFAULT if x["unit_area"] == 110 else fill.FROM_TYPED
            kw = {"lots": ready, "options": self.options(), "own": self.own_buildings(crs), "site": site, "crs": crs, "px": px, "azimuth": scene.LOOK["azimuth"],
                  "out_dir": self._out_dir(), "share_texts": tr,
                  "record": {"plugin": "Easy Plan3D 0.2.1", "made": time.strftime("%Y-%m-%d %H:%M"), "lots": lyr.source(), "rules": self.rules_path,
                             "typed": self.typed, "by_lot": self.by_lot, "unit_area_m2": self.unit_area.value()}}
            key = (site.toString(3), crs.toWkt(), px, dem.source() if dem else None, line.source() if line else None, self.f_lines.currentData() if line else None,
                   os.path.getmtime(line.source().split("|")[0]) if line and os.path.exists(line.source().split("|")[0]) else None)
            if self.ground and self.ground[0] == key and not (line and line.isEditable()):
                kw["old_ground"] = self.ground[1]
            elif dem:
                kw["dem"] = {"path": dem.source(), "wkt": engine._wkt(dem.crs()), "has_buildings": False}
            elif line:
                src = self.f_lines.currentData()
                kw["heights"] = engine.collect_heights([{"layer": line, "use_z": True} if src == GEOM_Z else {"layer": line, "field": src}], crs, site)
            self.ground_key, self.facts = key, facts
        except Exception as x:
            return self.fail(x)
        finally:
            QgsApplication.restoreOverrideCursor()
        self.keep()
        self.task = BuildTask(kw, self.finish)
        self.task.progressChanged.connect(lambda p: self.bar.setValue(int(p)))
        self._busy(True)
        QgsApplication.taskManager().addTask(self.task)

    def _out_dir(self):
        base = self.folder.filePath().strip() or QgsProject.instance().homePath()
        self.temporary = not base
        base = os.path.join(base or tempfile.gettempdir(), "easy_plan3d_results")
        stamp = path = os.path.join(base, time.strftime("%Y%m%d_%H%M%S"))
        n = 2
        while os.path.exists(path):
            path = f"{stamp}_{n}"
            n += 1
        return path

    def _busy(self, on):
        self.bar.setVisible(on)
        self.bar.setValue(0)
        self.btn_cancel.setVisible(on)
        for b in (self.btn_run, self.btn_type, self.btn_massing):
            b.setEnabled(not on)
        if on:
            self.say(tr("Working…"))

    def finish(self, task):
        self.task = None
        self._busy(False)
        if task.error:
            return self.fail(task.error)
        if task.result is None:
            return self.say(tr("Cancelled."))
        kw, r, old = task.kwargs, task.result, self.study
        try:
            made = scene.load(r["files"])
            self.study = {**r, "crs": kw["crs"], "layers": made, "out_dir": kw["out_dir"], "options": kw["options"], "shapes": {x["id"]: x["geom"] for x in kw["lots"]},
                          "fids": {x["fid"]: x["id"] for x in kw["lots"]}, "group": None}
            self._add_to_map(made)
            scene.restyle(made, self.look())
            self.open_view(old is None)
        except Exception as x:
            if self.canvas_alive():
                scene.empty(self.canvas.mapSettings())
            if self.study is not old and self.study.get("group") is not None:
                self._remove(self.study)
            self.study = old
            return self.fail(x)
        self.ground = (self.ground_key, (r["ground"], r["site"]))
        if old:
            self._remove(old)
        for g in QgsProject.instance().layerTreeRoot().findGroups():      # a result that came with a reopened project
            if g.customProperty("easy_plan3d/result") and g.name() != self.study["group"].name():
                ids = [n.layerId() for n in g.findLayers()]
                for c in self.views(set(ids)):          # a view must let go of a layer before it is removed, or QGIS closes
                    if c is not self.canvas:
                        scene.empty(c.mapSettings())
                QgsProject.instance().removeMapLayers(ids)
                g.parent().removeChildNode(g)
        self.show_checks()
        self.tell()
        self.tabs.setCurrentIndex(1)

    def _add_to_map(self, made):
        P = QgsProject.instance()
        group = P.layerTreeRoot().insertGroup(0, "Easy Plan3D " + os.path.basename(self.study["out_dir"]))
        group.setCustomProperty("easy_plan3d/result", 1)
        self.study["group"] = group
        for k, lyr in made.items():
            P.addMapLayer(lyr, False)
            node = group.addLayer(lyr)
            node.setItemVisibilityChecked(k in ("buildings", "trees", "paths", "greens", "yards", "roads", "lots", "relief"))
            node.setExpanded(k == "lots")

    @staticmethod
    def _remove(study):
        """Take the layers of the previous run off the map. Its files stay."""
        QgsProject.instance().removeMapLayers([x.id() for x in study["layers"].values() if not sip.isdeleted(x)])
        if not sip.isdeleted(study["group"]) and study["group"].parent():
            study["group"].parent().removeChildNode(study["group"])

    def alive(self):
        return self.study is not None and not any(sip.isdeleted(x) for x in self.study["layers"].values())

    # ---- result
    def tell(self):
        s = self.study
        t = fill.totals(s["checks"])
        out = ["<b>" + tr("{b} buildings on {n} lots, floor area {g:,.0f} m², {u:,} households.").format(
            b=t["buildings"], n=sum(bool(c["buildings"]) for c in s["checks"]), g=t["gfa"], u=t["units"]) + "</b>"]
        warn = []
        if t["assumed"]:
            warn.append(tr("{n} lots use coverage or floor area ratio assumed by the plugin, not from your table.").format(n=t["assumed"]))
        if t["uncounted"]:
            warn.append(tr("{n} lots with own buildings are not in the number of households.").format(n=t["uncounted"]))
        if t["noted"]:
            warn.append(tr("{n} lots have notes. See the table.").format(n=t["noted"]))
        if s["faults"]:
            warn.append(tr("Buildings overlap or leave their lot: {d}").format(d=html.escape("; ".join(n for _, n in s["faults"][:5]))))
        if s["lost"]:
            warn.append(tr("{n} buildings stand where there is no ground height and are not drawn.").format(n=len(s["lost"])))
        if s["empty_pct"] > .5:
            warn.append(tr("{p:.0f}% of the area has no ground height and stays empty.").format(p=s["empty_pct"]))
        if s["trees_cut"]:
            warn.append(tr("Only the first {n:,} trees are drawn.").format(n=fill.MAX_TREES))
        if s["options"]["share"] < 1:
            out.append(tr("{p:.0f}% of the floor area ratio is used.").format(p=100 * s["options"]["share"]))
        out += [f'<span style="color:#8A5A00">{w}</span>' for w in warn]
        out.append(tr("Saved in {p}").format(p=html.escape(s["out_dir"])) + (" " + tr("This is a temporary folder. Save the project first to keep results next to it.") if self.temporary else ""))
        self.report.setHtml("<br>".join(out))

    def show_checks(self):
        rows = [c for c in self.study["checks"] if c["type"] != fill.EMPTY or c["notes"] or c["lot"] in self.by_lot]
        self.checks.blockSignals(True)
        self.checks.setRowCount(len(rows))

        def pair(a, b, d=0):
            return f"{a:,.{d}f} / {b:,.0f}" if b else f"{a:,.{d}f}" if a else ""
        for r, c in enumerate(rows):
            built = c["type"] in fill.BUILT + (fill.OWN,)
            cells = (c["block"] or f"#{c['lot']}", c["use"], tr("type_" + c["type"]), pair(c["bcr"], c["bcr_max"], 1) if built else "",
                     pair(c["far"], c["far_max"], 1) if built else "", pair(c["floors"], c["floors_max"]) if built else "",
                     ("–" + (f" / {c['households']:,.0f}" if c["households"] else "") if "own_households" in c["notes"] else pair(c["units"], c["households"])) if built else "",
                     f"{c['gap_ratio']:.2f} / {c['gap_want']:g}" if c["gap_ratio"] is not None and c["gap_want"] else "", "; ".join(tr(n) for n in c["notes"]) + (f" ({c['error']})" if c["error"] else ""))
            for k, v in enumerate(cells):
                i = QTableWidgetItem(v)
                i.setData(Qt.ItemDataRole.UserRole, c["lot"])
                name = {3: "bcr", 4: "far", 5: "floors", 6: "households"}.get(k)
                if name and v:
                    i.setToolTip(tr("Limit from: {d}").format(d=tr(c["from"][name])) + (f"\n{c['source']}" if c["source"] else ""))
                    if c["type"] in fill.BUILT and c["from"][name] in (fill.FROM_DEFAULT, fill.FROM_DERIVED) and c[name + "_max" if name != "households" else name]:
                        i.setBackground(QColor(MARK))
                        i.setForeground(QColor("#222222"))
                elif k == 7 and v:
                    i.setToolTip(tr("Smallest distance in front of a building, times the height of the building there ({m:.0f} m)").format(m=c["row_gap"]))
                elif k == 8:
                    i.setToolTip(v)
                self.checks.setItem(r, k, i)
        self.checks.blockSignals(False)
        self.checks.resizeColumnsToContents()
        self.checks.setColumnWidth(1, min(130, self.checks.columnWidth(1)))
        self.filter_checks()

    def filter_checks(self, *_):
        for r in range(self.checks.rowCount()):
            self.checks.setRowHidden(r, self.only_notes.isChecked() and not self.checks.item(r, 8).text())

    def chosen(self):
        return list(dict.fromkeys(i.data(Qt.ItemDataRole.UserRole) for i in self.checks.selectedItems() if not self.checks.isRowHidden(i.row())))

    def picked(self):
        self.band.reset(QgsWkbTypes.GeometryType.PolygonGeometry)
        ids = self.chosen()
        if not ids or not self.alive():
            return
        c, t = self.iface.mapCanvas(), QgsCoordinateTransform(self.study["crs"], self.iface.mapCanvas().mapSettings().destinationCrs(), QgsProject.instance())
        box = QgsRectangle()
        box.setNull()
        for i in ids:
            g = layers.to_qgis(self.study["shapes"][i])
            g.transform(t)
            self.band.addGeometry(g, None)
            box.combineExtentWith(g.boundingBox())
        if not c.extent().contains(box):
            box.scale(2.5)
            c.setExtent(box)
            c.refresh()
        if len(ids) == 1:
            c = next(c for c in self.study["checks"] if c["lot"] == ids[0])
            if c["notes"] or c["source"]:
                self.say(f"<b>{html.escape(c['block'] or '#' + str(c['lot']))}</b> " + html.escape("; ".join(tr(n) for n in c["notes"])) +
                         (" " + tr("Source: {d}").format(d=html.escape(c["source"])) if c["source"] else ""))
        if self.near.isChecked():
            self.look_from("SE")

    def from_map(self, *_):
        """Rows for the lots that are selected with the QGIS tools, in the input layer or in the layer of the result."""
        if not self.alive():
            return self.say(tr("Press Create 3D first."), warn=True)
        ids = {f["lot_id"] for f in self.study["layers"]["lots"].selectedFeatures()}
        lyr = self.lots.currentLayer()
        ids |= {self.study["fids"].get(f) for f in (lyr.selectedFeatureIds() if lyr else ())}
        self.checks.blockSignals(True)
        self.checks.clearSelection()
        self.checks.setSelectionMode(QAbstractItemView.SelectionMode.MultiSelection)
        hit = 0
        for r in range(self.checks.rowCount()):
            if self.checks.item(r, 0).data(Qt.ItemDataRole.UserRole) in ids:
                self.checks.setRowHidden(r, False)
                self.checks.selectRow(r)
                hit += 1
        self.checks.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.checks.blockSignals(False)
        self.picked()
        if not hit:
            self.say(tr("No lot is selected on the map. Use the QGIS selection tool on the layer with the lots."), warn=True)

    def change_type(self, *_):
        ids, typ = self.chosen(), self.new_type.currentData()
        if not ids:
            return self.say(tr("Select one or more rows of the table first."), warn=True)
        for i in ids:
            if typ is None:
                self.by_lot.pop(i, None)
            else:
                self.by_lot[i] = typ
        self.start()

    def to_massing(self, *_):
        """Give the buildings of the selected lots to Easy Massing and use its layer for these lots from now on."""
        from qgis.utils import plugins
        ids = [i for i in self.chosen() if self.by_lot.get(i) != fill.OWN]
        if not ids or not self.alive():
            return self.say(tr("Select one or more rows of the table first."), warn=True)
        blds = [b for b in self.study["buildings"] if b["lot"] in ids]
        if not blds:
            return self.say(tr("The selected lots have no buildings."), warn=True)
        if len(blds) > 300:
            return self.say(tr("These lots have {n} buildings. Select fewer lots (300 buildings at most).").format(n=len(blds)), warn=True)
        em = plugins.get("easy_massing")
        if em is None:
            return self.say(tr("Easy Massing is not installed or not switched on. It is in the QGIS plugin list."), warn=True)
        try:
            em.show()
            w, s = em.window, self.study
            box = QgsRectangle()
            box.setNull()
            for i in ids:
                box.combineExtentWith(QgsRectangle(*s["shapes"][i].bounds))
            w.set_site(box.buffered(max(40.0, .3 * max(box.width(), box.height()))).intersect(s["site"]), s["crs"])
            w.by_dem.setChecked(True)
            w.dem.setLayer(s["layers"]["dem"])
            if not w.ready():
                return
            t = QgsCoordinateTransform(s["crs"], w.design.layer.crs(), QgsProject.instance())
            shapes = []
            for b in blds:
                g = layers.to_qgis(b["geom"])
                g.transform(t)
                shapes.append({"geom": g, "name": b["name"], "floors": b["floors"], "storey": b["storey"], "above": b["above"]})
            if not w.design.add(shapes):
                return self.say(tr("Easy Massing did not take the buildings. Finish editing its layer first."), warn=True)
        except Exception as x:
            return self.fail(x)
        self.own.setLayer(w.design.layer)
        self.by_lot.update({i: fill.OWN for i in ids})
        self.keep()
        self.say(tr("{n} buildings are now in Easy Massing. Change them there. These lots use its layer from now on: press Create 3D here to take the changes in.").format(n=len(blds)))

    # ---- 3D view
    def canvas_alive(self):
        return self.canvas is not None and not sip.isdeleted(self.canvas)

    def look(self):
        return {**scene.LOOK, "opacity": self.opacity.value() / 100, "shadows": self.see_shadows.isChecked(), "floor_lines": self.see_floors.isChecked(),
                "trees": self.see_trees.isChecked()}

    def views(self, ids):
        """Open 3D views that show any of these layers. QGIS opens the views of a project again together with the project."""
        out = []
        for c in self.iface.mapCanvases3D():
            s = c.mapSettings()
            ground = s.terrainSettings() if s is not None else None
            dem = ground.layer() if hasattr(ground, "layer") else None
            if s is not None and any(x.id() in ids for x in s.layers() + ([dem] if dem else [])):
                out.append(c)
        return out

    def open_view(self, aim=True):
        s = self.study
        if not self.canvas_alive():
            old = {x.id() for x in QgsProject.instance().mapLayers().values() if x.customProperty(scene.ROLE) == "result"}
            self.canvas = next(iter(self.views(old)), None)
        made = not self.canvas_alive()
        if made:
            self.canvas = self.iface.createNewMapCanvas3D("Easy Plan3D 3D")
            if self.canvas is None:
                raise RuntimeError(tr("QGIS could not open a 3D view."))
        scene.configure(self.canvas.mapSettings(), s["layers"], self.look(), s["site"], s["crs"], QgsProject.instance())
        # Layers that are off on the map reach a new view only when their 3D style is set again a little later.
        self.timer.start()
        if made:
            for w in QgsApplication.topLevelWidgets():
                if w.isVisible() and w is not self and w is not self.iface.mainWindow() and "Easy Plan3D" in w.windowTitle():
                    room = self.iface.mainWindow().screen().availableGeometry()
                    width, height = min(1000, int(.5 * room.width())), min(900, room.height() - 60)
                    w.resize(width, height)
                    w.move(room.right() - width - 4, room.top() + 34)
        if made or aim:
            self.look_from("SE", whole=True)

    def relook(self):
        if self.task or not self.study:
            return
        if not self.alive():
            self.study = None
            self.checks.setRowCount(0)
            return self.say(tr("The layers of this result were removed. Press Create 3D again."), warn=True)
        try:
            s = self.study
            scene.restyle(s["layers"], self.look())
            if self.canvas_alive():
                scene.configure(self.canvas.mapSettings(), s["layers"], self.look(), s["site"], s["crs"], QgsProject.instance(), first=False)
        except Exception as x:
            self.fail(x)

    def look_from(self, key, whole=False):
        if not self.alive():
            return self.say(tr("Press Create 3D first."), warn=True)
        try:
            if not self.canvas_alive():
                return self.open_view()
            s, ids = self.study, self.chosen()
            level, center, close = s.get("level"), s["site"].center(), .76
            if key != "top":        # a little towards the viewer, so that the near corner is not cut off
                step = .05 * max(s["site"].width(), s["site"].height())
                center = QgsPointXY(center.x() + (step if "E" in key else -step), center.y() + (step if "N" in key else -step))
            if level is None:
                ok = [b["ground"] for b in s["buildings"]]
                level = s["level"] = sum(ok) / len(ok) if ok else 0.0
            if self.near.isChecked() and ids and not whole:
                box = QgsRectangle()
                box.setNull()
                for i in ids:
                    box.combineExtentWith(QgsRectangle(*s["shapes"][i].bounds))
                on = [b for b in s["buildings"] if b["lot"] in ids]
                level = sum(b["ground"] for b in on) / len(on) if on else level
                tall = max((b["above"] + b["floors"] * b["storey"] for b in on), default=20)
                size = max(.8 * (box.width() + box.height()), 1.6 * tall)
                level += .3 * tall
                center, close = box.center(), min(.76, 1.15 * size / max(s["site"].width(), s["site"].height()))
            self.canvas.cameraController().setCameraPose(scene.pose(s["site"], center, level, key, close, self.canvas.mapSettings().origin(),
                                                                          46.0 if self.near.isChecked() and ids and not whole else 56.0))
        except Exception as x:
            self.fail(x)

    def ask_image(self, *_):
        if not self.alive() or not self.canvas_alive():
            return self.say(tr("Open the 3D view first (press a view button)."), warn=True)
        path, _ = QFileDialog.getSaveFileName(self, tr("Save image"), os.path.join(self.study["out_dir"], time.strftime("view_%H%M%S.png")), "PNG (*.png)")
        if path:
            self.save_image(path)

    def save_image(self, path):
        note = tr("disclaimer")
        t = fill.totals(self.study["checks"])
        if self.study["options"]["share"] < 1:
            note += "  " + tr("{p:.0f}% of the floor area ratio is used.").format(p=100 * self.study["options"]["share"])
        if t["assumed"]:
            note += "  " + tr("{n} lots with assumed limits.").format(n=t["assumed"])
        QgsApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            good = scene.save_image(self.canvas.mapSettings(), self.canvas.cameraController().cameraPose(), path, QgsProject.instance(), note)
        except Exception as x:
            return self.fail(x)
        finally:
            QgsApplication.restoreOverrideCursor()
        self.say(tr("Saved in {p}").format(p=html.escape(path)) if good else tr(ERRORS["write"]).format(d=html.escape(path)), warn=not good)

    def show_help(self, *_):
        ko = tr("Cancel") != "Cancel"
        QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.join(os.path.dirname(__file__), "help_ko.html" if ko else "help.html")))

    def cleanup(self):
        self.timer.stop()
        P = QgsProject.instance()
        for sig, slot in ((P.cleared, self.reset), (P.layersAdded, self.layers_added), (self.iface.projectRead, self.restore)):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass
        if self.task:
            self.task.done = None
            self.task.cancel()
            self.task = None
        self.iface.mapCanvas().scene().removeItem(self.band)


class _Area:
    area = 1.0


_NoShape = _Area()          # matching the table needs no shapes
