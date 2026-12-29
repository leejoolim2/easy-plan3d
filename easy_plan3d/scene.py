# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Joolim Lee
"""The look: map layers in grey tones and the settings of the 3D view."""
import math
import os

from qgis._3d import (Qgs3DMapSettings, Qgs3DTypes, QgsCameraPose, QgsDemTerrainSettings, QgsDirectionalLightSettings, QgsFlatTerrainSettings,
                      QgsLayoutItem3DMap, QgsLine3DSymbol, QgsPolygon3DSymbol, QgsRuleBased3DRenderer, QgsVectorLayer3DRenderer)
from qgis.core import (Qgis, QgsAbstract3DSymbol, QgsBilinearRasterResampler, QgsCategorizedSymbolRenderer, QgsFillSymbol,
                       QgsLayoutExporter, QgsLayoutSize, QgsLineSymbol, QgsPrintLayout, QgsProperty,
                       QgsPropertyCollection, QgsRasterLayer, QgsReadWriteContext, QgsRendererCategory,
                       QgsSingleBandGrayRenderer, QgsSingleSymbolRenderer, QgsVector3D, QgsVectorLayer)
from qgis.PyQt.QtCore import QRectF, Qt
from qgis.PyQt.QtGui import QColor, QFont, QImage, QPainter
from qgis.PyQt.QtXml import QDomDocument

from .texts import tr

try:
    from qgis.core import QgsPhongMaterialSettings, QgsSimpleLineMaterialSettings
except ImportError:  # before QGIS 4.2 or so they were in the 3D module
    from qgis._3d import QgsPhongMaterialSettings, QgsSimpleLineMaterialSettings

BACK, BUILDING, LINE = "#FFFFFF", "#FFFFFF", "#8F8F8D"
LOOK = {"opacity": .9, "azimuth": 290.0, "altitude": 38.0, "shadows": True, "floor_lines": True, "trees": True, "parallel": False}
VIEWS = {"SW": 45.0, "SE": -45.0, "NE": -135.0, "NW": 135.0}
FACES = Qgis.ExtrusionFace
NAMES = {"floor_lines": "Floor lines", "buildings": "Plan buildings", "trees": "Trees (for the picture only)", "paths": "Paths (for the picture only)",
         "greens": "Parks", "yards": "School yards (for the picture only)", "roads": "Between the lots (roads, for the picture only)", "lots": "Lots by fill type", "block_sides": "Block sides", "relief": "Ground shading", "dem": "Ground (DEM)"}
ROLE = "easy_plan3d/role"
#         on the map and on the ground of the 3D view
FILLS = {"slabs": "#F1EADB", "blocks": "#ECE6E6", "school": "#EFE6D2", "park": "#D3DDC4", "empty": "#E3E3E1", "own": "#E4E8EE"}

YARDS = {"yard": "#E8DCC0", "track": "#D9A886", "field": "#BFD0A4"}


def material(color, opacity, ambient, diffuse):
    c = QColor(color)
    m = QgsPhongMaterialSettings()
    m.setAmbient(c)
    m.setDiffuse(c)
    m.setSpecular(QColor("#FFFFFF"))
    m.setAmbientCoefficient(ambient)
    m.setDiffuseCoefficient(diffuse)
    m.setSpecularCoefficient(0.0)
    m.setShininess(1.0)
    m.setOpacity(opacity)
    return m


def block(color, opacity, faces, ambient, diffuse, base, body, edge):
    """A flat-topped block at absolute levels, read from two fields."""
    s = QgsPolygon3DSymbol()
    s.setAltitudeClamping(Qgis.AltitudeClamping.Absolute)
    s.setAltitudeBinding(Qgis.AltitudeBinding.Centroid)
    s.setExtrusionFaces(faces)
    s.setCullingMode(Qgs3DTypes.CullingMode.Back)
    s.setMaterialSettings(material(color, opacity, ambient, diffuse))
    s.setEdgesEnabled(edge is not None)
    if edge is not None:
        s.setEdgeColor(QColor(edge))
        s.setEdgeWidth(1.0)
    p = QgsPropertyCollection()
    p.setProperty(QgsAbstract3DSymbol.Property.PropertyHeight, QgsProperty.fromField(base))
    p.setProperty(QgsAbstract3DSymbol.Property.PropertyExtrusionHeight, QgsProperty.fromField(body))
    s.setDataDefinedProperties(p)
    return s


def show_blocks(layer, color, opacity, base, body, edge):
    if opacity >= 1:
        r = QgsVectorLayer3DRenderer(block(color, 1.0, FACES.Walls | FACES.Roof, .46, .62, base, body, edge))
    else:
        # QGIS does not light see-through objects, so roofs and walls get their own tones.
        root = QgsRuleBased3DRenderer.Rule(None)
        root.appendChild(QgsRuleBased3DRenderer.Rule(block(color, opacity, FACES.Walls, .74, .2, base, body, edge)))
        root.appendChild(QgsRuleBased3DRenderer.Rule(block(color, opacity, FACES.Roof, .97, .05, base, body, None)))
        r = QgsRuleBased3DRenderer(root)
    r.setLayer(layer)
    layer.setRenderer3D(r)


def style_floor_lines(layer):
    c = QColor(LINE)
    layer.setRenderer(QgsSingleSymbolRenderer(QgsLineSymbol.createSimple({"color": c.name(), "width": "0.1"})))
    s = QgsLine3DSymbol()
    s.setAltitudeClamping(Qgis.AltitudeClamping.Absolute)
    s.setRenderAsSimpleLines(True)
    s.setWidth(1.0)
    m = QgsSimpleLineMaterialSettings()
    m.setAmbient(c)
    s.setMaterialSettings(m)
    r = QgsVectorLayer3DRenderer(s)
    r.setLayer(layer)
    layer.setRenderer3D(r)


def style_sides(layer):
    layer.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple({"style": "no", "outline_color": "#8E8E8C", "outline_width": "0.2"})))
    s = QgsPolygon3DSymbol()
    s.setAltitudeClamping(Qgis.AltitudeClamping.Absolute)
    s.setCullingMode(Qgs3DTypes.CullingMode.NoCulling)
    s.setMaterialSettings(material("#C9C9C7", 1.0, .50, .18))
    r = QgsVectorLayer3DRenderer(s)
    r.setLayer(layer)
    layer.setRenderer3D(r)


def style_relief(layer):
    r = QgsSingleBandGrayRenderer(layer.dataProvider(), 1)      # no stretch: the tones are in the file
    layer.setRenderer(r)
    layer.resampleFilter().setZoomedInResampler(QgsBilinearRasterResampler())
    layer.resampleFilter().setZoomedOutResampler(QgsBilinearRasterResampler())


def sun(look):
    """Light travelling away from the given compass direction."""
    a, h = math.radians(look["azimuth"]), math.radians(look["altitude"])
    s = QgsDirectionalLightSettings()
    s.setColor(QColor("#FFFFFF"))
    s.setIntensity(1.0)
    s.setDirection(QgsVector3D(-math.sin(a) * math.cos(h), -math.cos(a) * math.cos(h), -math.sin(h)))
    return s


def terrain(layer):
    # The view takes ownership of the object, so each use needs a new one.
    t = QgsDemTerrainSettings()
    t.setLayer(layer)
    t.setResolution(64)
    t.setSkirtHeight(0)
    t.setMapTileResolution(1024)
    t.setMaximumScreenError(1.0)
    t.setMaximumGroundError(.25)
    return t


def configure(s, layers, look, site, crs, project, first=True):
    """Fill the settings of a 3D view. Shadows and corner shading have no Python setter, so they go through XML."""
    if first:
        s.setCrs(crs)
        s.setTransformContext(project.transformContext())
        s.setPathResolver(project.pathResolver())
        s.setMapThemeCollection(project.mapThemeCollection())
        s.setOrigin(QgsVector3D(site.center().x(), site.center().y(), 0))
        s.setExtent(site)
        s.setTerrainSettings(terrain(layers["dem"]))
    changed = [x.id() for x in s.layers()] != [x.id() for x in shown(layers, look)]
    light = sun(look)
    light_id = light.id() if hasattr(light, "id") else None      # QGIS 4.0 takes the first light
    s.setLightSources([light])
    d, ctx = QDomDocument(), QgsReadWriteContext()
    root = s.writeXml(d, ctx)
    for name, values in (
            # the shadow distance has to be a whole number
            ("shadow-rendering", {"shadow-rendering-enabled": int(look["shadows"]), "light-source": light_id, "shadow-bias": "0.0005",
                                  "max-shadow-rendering-distance": int(3 * max(site.width(), site.height()))}),
            ("screen-space-ambient-occlusion", {"enabled": 1, "intensity": "0.35", "radius": 12, "threshold": "0.4"}),
            ("camera", {"projection-type": 0 if look["parallel"] else 1}),      # as in Qt: 0 parallel, 1 perspective
            ("axis3d", {"mode": "Off"})):
        e = root.elementsByTagName(name).at(0).toElement()
        for k, v in values.items():
            if v is not None:
                e.setAttribute(k, str(v))
    s.readXml(root, ctx)
    s.resolveReferences(project)
    s.setTerrainSettings(terrain(layers["dem"]))
    want = shown(layers, look)
    if first or changed:
        s.setLayers([])
    s.setLayers(want)
    for name in ("ambientOcclusionSettingsChanged", "shadowSettingsChanged", "axisSettingsChanged"):
        if hasattr(s, name):
            getattr(s, name).emit()     # reading XML does not tell an open view about these
    s.setBackgroundColor(QColor(BACK))
    s.setFieldOfView(28.0)
    if hasattr(s, "setProjectionType"):     # missing in QGIS 4.0
        s.setProjectionType(Qgis.Map3DProjectionType.Orthographic if look["parallel"] else Qgis.Map3DProjectionType.Perspective)
    else:
        s.projectionTypeChanged.emit()
    return s


def empty(s):
    """Let go of all layers. Done before layers are removed after a failure, because an open view may still be reading them."""
    s.setLayers([])
    s.setTerrainSettings(QgsFlatTerrainSettings())


def pose(site, center, ground_level, view="SE", close=1.0, origin=None, tilt=56.0):
    """Camera looking at a point of the map. view: a corner of VIEWS, or "top".

    origin: the present origin of the 3D view. QGIS moves it while the camera travels, far when the project is large."""
    o = QgsVector3D(site.center().x(), site.center().y(), 0) if origin is None else origin
    p = QgsCameraPose()
    p.setCenterPoint(QgsVector3D(center.x() - o.x(), center.y() - o.y(), ground_level - o.z()))
    p.setDistanceFromCenterPoint(close * 2.3 * max(site.width(), site.height()))
    p.setPitchAngle(0.0 if view == "top" else tilt)
    p.setHeadingAngle(0.0 if view == "top" else VIEWS[view])
    return p


def plain(layer, color, outline=None, width=.2):
    d = {"color": color, "outline_style": "no"} if outline is None else {"color": color, "outline_color": outline, "outline_width": str(width)}
    layer.setRenderer(QgsSingleSymbolRenderer(QgsFillSymbol.createSimple(d)))


def style_lots(layer):
    cats = [QgsRendererCategory(k, QgsFillSymbol.createSimple({"color": c, "outline_color": "#5B5B59", "outline_width": "0.25"}), tr("type_" + k))
            for k, c in FILLS.items()]
    layer.setRenderer(QgsCategorizedSymbolRenderer("fill_type", cats))


def load(files):
    """The map layers of one run, from top to bottom."""
    out = {k: QgsVectorLayer(os.path.join(files["tables"], k + ".gpkg"), tr(NAMES[k]), "ogr")
           for k in ("floor_lines", "buildings", "trees", "paths", "greens", "yards", "lots", "roads", "block_sides")}
    out["relief"] = QgsRasterLayer(files["relief"], tr(NAMES["relief"]))
    out["dem"] = QgsRasterLayer(files["dem"], tr(NAMES["dem"]))
    style_lots(out["lots"])
    plain(out["greens"], "#CBD8B9")
    plain(out["paths"], "#F3EEE2")
    plain(out["roads"], "#8D8F92")
    out["yards"].setRenderer(QgsCategorizedSymbolRenderer("part", [
        QgsRendererCategory(k, QgsFillSymbol.createSimple({"color": c, "outline_style": "no"}), "") for k, c in YARDS.items()]))
    plain(out["trees"], "#93A884")
    plain(out["buildings"], "#FFFFFF", "#4A4A48", .2)
    style_relief(out["relief"])
    for lyr in out.values():
        lyr.setCustomProperty(ROLE, "result")
        if isinstance(lyr, QgsVectorLayer):
            lyr.setReadOnly(True)       # made anew by every run, so changes by hand would be lost
    return out


def restyle(layers, look):
    """Set the 3D styles. A new 3D style is also what makes an open 3D view read a layer again."""
    show_blocks(layers["buildings"], BUILDING, look["opacity"], "base_m", "body_m", "#A2A2A0")
    show_blocks(layers["trees"], "#A9BC98", 1.0, "base_m", "height_m", None)
    style_floor_lines(layers["floor_lines"])
    style_sides(layers["block_sides"])


def shown(layers, look):
    """Layers for the 3D view. Those without a 3D symbol are drawn on the ground. An empty layer is left out."""
    hide = {"dem"} | {k for k in ("trees", "floor_lines") if not look[k]}
    return [lyr for k, lyr in layers.items() if k not in hide and (not isinstance(lyr, QgsVectorLayer) or lyr.featureCount())]


def save_image(settings, camera, path, project, note, width=3840, height=2160):
    """Draw the scene once more at the wanted size, with a line that says what the picture is. Returns True when the file was written."""
    lay = QgsPrintLayout(project)
    lay.initializeDefaults()
    dpi = 254           # ten pixels to a millimetre, so the size comes out exact
    w, h = width / dpi * 25.4, height / dpi * 25.4
    lay.pageCollection().page(0).setPageSize(QgsLayoutSize(w, h))
    item = QgsLayoutItem3DMap(lay)
    lay.addLayoutItem(item)
    item.attemptResize(QgsLayoutSize(w, h))
    item.setMapSettings(Qgs3DMapSettings(settings))
    item.setCameraPose(camera)
    item.refresh()
    st = QgsLayoutExporter.ImageExportSettings()
    st.dpi = dpi
    if QgsLayoutExporter(lay).exportToImage(path, st) != QgsLayoutExporter.ExportResult.Success or not os.path.exists(path):
        return False
    img = QImage(path)
    p = QPainter(img)
    font = QFont()
    font.setPixelSize(max(12, img.height() // 60))
    p.setFont(font)
    p.setPen(QColor("#555553"))
    m = img.height() // 50
    p.drawText(QRectF(m, img.height() - 3 * m, img.width() - 2 * m, 2 * m), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), note)
    p.end()
    return img.save(path)
