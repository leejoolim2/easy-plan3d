# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Joolim Lee
"""Contours + other heights + buildings -> DEM and DSM.

collect_heights() and collect_buildings() read QGIS layers and must run in the main thread.
run() uses only the collected data and can run in a background task.
"""
import csv
import math
import os
import re
import shutil
import tempfile

import numpy as np
from osgeo import gdal, ogr, osr
from qgis.core import (QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform,
                       QgsFeatureRequest, QgsGeometry, QgsProcessingContext, QgsProcessingFeedback,
                       QgsProject, QgsRectangle, QgsWkbTypes)

MAX_CELLS = 25_000_000   # keeps memory use reasonable on an 8 GB laptop
NODATA = -9999.0
PAD_M = 50.0             # computed around the output so that the edge cells have neighbours
REACH_M = 1000.0         # height data up to this distance outside the site is used
FLAT_SLOPE = 1e-4        # rise over run below this counts as perfectly flat

FLAT_MIN, FLAT_MEAN, ADD = "flat_min", "flat_mean", "add"
SRC_HEIGHT, SRC_FLOORS, SRC_ASSUMED = "height", "floors", "assumed"


class SurfaceError(Exception):
    """The code selects the message shown in the window."""

    def __init__(self, code, detail=""):
        super().__init__(f"{code} {detail}".strip())
        self.code = code
        self.detail = detail


class Cancelled(Exception):
    pass


def number(v):
    """A finite float from a number or numeric text, otherwise None."""
    if v is None:
        return None
    if isinstance(v, str):
        v = v.strip()
        if re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d+)?", v):
            v = v.replace(",", "")
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _wkt(crs):
    # WKT2: the older form of some national systems (for example EPSG:5179) does not match its own EPSG code.
    return crs.toWkt(QgsCoordinateReferenceSystem.WktVariant.WKT_PREFERRED)


def is_metric(crs):
    """Projected in metres, without the stretched distances of Web Mercator."""
    if not crs.isValid() or crs.isGeographic() or crs.authid() == "EPSG:3857":
        return False
    s = osr.SpatialReference()
    return s.ImportFromWkt(_wkt(crs)) == 0 and abs(s.GetLinearUnits() - 1) < 1e-6


def pick_crs(crss):
    """The first CRS measured in metres."""
    for c in crss:
        if is_metric(c):
            return c
    raise SurfaceError("no_metric_crs")


def snap(rect, px):
    """Grow a rectangle to whole cells."""

    def f(v, r):
        return r(round(v / px, 6)) * px

    return QgsRectangle(f(rect.xMinimum(), math.floor), f(rect.yMinimum(), math.floor),
                        f(rect.xMaximum(), math.ceil), f(rect.yMaximum(), math.ceil))


def _features(layer, crs, rect):
    if not layer.crs().isValid():
        raise SurfaceError("layer_no_crs", layer.name())
    t = QgsCoordinateTransform(layer.crs(), crs, QgsProject.instance())
    req = QgsFeatureRequest().setFilterRect(t.transformBoundingBox(rect, QgsCoordinateTransform.TransformDirection.ReverseTransform))
    for f in layer.getFeatures(req):
        g = QgsGeometry(f.geometry())
        if g.isEmpty():
            continue
        if not t.isShortCircuited():
            g.transform(t)
        yield f, g


def collect_heights(specs, crs, site):
    """specs: [{"layer", "field"} or {"layer", "value"} or {"layer", "use_z": True}].

    Whole lines are kept, never cut at the site: cutting them leaves empty strips at the edge.
    """
    rect = site.buffered(REACH_M)
    out = {"lines": [], "points": [], "layers": []}
    for s in specs:
        layer = s["layer"]
        dim = QgsWkbTypes.geometryType(layer.wkbType())
        used = skipped = 0
        zs = []
        for f, g in _features(layer, crs, rect):
            z = None if s.get("use_z") else (s["value"] if s.get("value") is not None else number(f[s["field"]]))
            if z is None and not s.get("use_z"):
                skipped += 1
                continue
            if dim == QgsWkbTypes.GeometryType.PolygonGeometry:
                g = QgsGeometry(g.constGet().boundary())
            for part in g.constParts():
                p = [(v.x(), v.y(), v.z() if s.get("use_z") else z) for v in part.vertices()]
                p = [q for q in p if math.isfinite(q[2])]
                if not p:
                    continue
                zs += (min(q[2] for q in p), max(q[2] for q in p))
                if len(p) == 1:
                    out["points"].append(p[0])
                else:
                    out["lines"].append(p)
            used += 1
        out["layers"].append({"name": layer.name(), "used": used, "skipped": skipped,
                              "min": min(zs) if zs else None, "max": max(zs) if zs else None,
                              "how": "geometry Z" if s.get("use_z") else
                              (f"set value {s['value']:g} m" if s.get("value") is not None else f"field {s['field']}")})
    if not out["lines"] and not out["points"]:
        raise SurfaceError("no_heights")
    return out


def building_height(f, height_field, floors_field, storey, assumed):
    """(height in m, source). Zero and negative values count as missing."""
    h = number(f[height_field]) if height_field else None
    if h is not None and h > 0:
        return h, SRC_HEIGHT
    n = number(f[floors_field]) if floors_field else None
    if n is not None and n > 0:
        return n * storey, SRC_FLOORS
    return assumed, SRC_ASSUMED


def collect_buildings(layer, crs, site, height_field=None, floors_field=None, storey=3.0, assumed=3.0):
    """Buildings completely within the site, and the number left out because they cross its edge.

    A building cut by the edge would be only partly in the surface.
    """
    out, crossing = [], 0
    area = QgsGeometry.fromRect(site)
    for f, g in _features(layer, crs, site):
        if not g.isGeosValid():
            g = g.makeValid()
        g.convertToMultiType()
        if g.isEmpty() or g.type() != QgsWkbTypes.GeometryType.PolygonGeometry:
            continue
        if not g.within(area):
            crossing += g.intersects(area)
            continue
        h, src = building_height(f, height_field, floors_field, storey, assumed)
        out.append({"fid": f.id(), "wkb": bytes(g.asWkb()), "h": h, "src": src})
    return out, crossing


def _tin(heights, crs, ext, px, tmp, feedback):
    srs = osr.SpatialReference()
    srs.ImportFromWkt(_wkt(crs))
    path = os.path.join(tmp, "heights.gpkg")
    ds = ogr.GetDriverByName("GPKG").CreateDataSource(path)
    data = []
    for name, typ, kind in (("lines", ogr.wkbLineString25D, 1), ("points", ogr.wkbPoint25D, 0)):
        if not heights[name]:
            continue
        lyr = ds.CreateLayer(name, srs, typ)
        lyr.StartTransaction()
        for item in heights[name]:
            g = ogr.Geometry(typ)
            for v in (item if name == "lines" else [item]):
                g.AddPoint(*v)
            f = ogr.Feature(lyr.GetLayerDefn())
            f.SetGeometry(g)
            lyr.CreateFeature(f)
        lyr.CommitTransaction()
        lyr = None
        # value source 1 = Z coordinate; kind 0 = points, 1 = structure lines
        data.append(f"{path}|layername={name}::~::1::~::-1::~::{kind}")
    ds = None
    reg = QgsApplication.processingRegistry()
    # QGIS 4.0 has only the older qgis: version of the same tool.
    alg = reg.algorithmById("native:tininterpolation") or reg.algorithmById("qgis:tininterpolation")
    if alg is None:
        raise SurfaceError("no_tin")
    ctx, log = QgsProcessingContext(), QgsProcessingFeedback()
    if feedback:
        feedback.canceled.connect(log.cancel)
    res, good = alg.run({"INTERPOLATION_DATA": "::|::".join(data), "METHOD": 0, "EXTENT": ext,
                         "PIXEL_SIZE": px, "OUTPUT": os.path.join(tmp, "tin.tif")}, ctx, log)
    if feedback and feedback.isCanceled():
        raise Cancelled()
    if not good:
        raise SurfaceError("tin_failed", log.textLog()[-300:])
    return _read(res["OUTPUT"], ext, px)


def _read(path, ext, px):
    ds = gdal.Open(path)
    a = ds.GetRasterBand(1).ReadAsArray().astype(np.float32)
    nd = ds.GetRasterBand(1).GetNoDataValue()
    if nd is not None:
        a[np.isclose(a, nd)] = np.nan
    a[~np.isfinite(a) | (a < -9000)] = np.nan
    rows, cols = round(ext.height() / px), round(ext.width() / px)
    if a.shape != (rows, cols):
        raise SurfaceError("grid", f"{a.shape} {rows}x{cols}")
    return a


def _warp(dem, crs, ext, px, tmp):
    out = os.path.join(tmp, "dem.tif")
    ds = gdal.Warp(out, dem["path"], srcSRS=dem["wkt"], dstSRS=_wkt(crs), xRes=px, yRes=px,
                   outputBounds=[ext.xMinimum(), ext.yMinimum(), ext.xMaximum(), ext.yMaximum()],
                   resampleAlg="bilinear", dstNodata=NODATA, outputType=gdal.GDT_Float32)
    if ds is None:
        raise SurfaceError("open_dem", dem["path"])
    ds = None
    return _read(out, ext, px)


def _burn(buildings, order, shape, gt, wkt):
    """Cell -> building number (1-based). Later buildings overwrite earlier ones."""
    r = gdal.GetDriverByName("MEM").Create("", shape[1], shape[0], 1, gdal.GDT_Int32)
    r.SetGeoTransform(gt)
    r.SetProjection(wkt)
    srs = osr.SpatialReference()
    srs.ImportFromWkt(wkt)
    v = ogr.GetDriverByName("MEM").CreateDataSource("b")
    lyr = v.CreateLayer("b", srs, ogr.wkbMultiPolygon)
    lyr.CreateField(ogr.FieldDefn("n", ogr.OFTInteger))
    for i in order:
        f = ogr.Feature(lyr.GetLayerDefn())
        f["n"] = int(i) + 1
        f.SetGeometry(ogr.CreateGeometryFromWkb(buildings[i]["wkb"]))
        lyr.CreateFeature(f)
    gdal.RasterizeLayer(r, [1], lyr, options=["ATTRIBUTE=n"])
    return r.GetRasterBand(1).ReadAsArray()


def flat_mask(a, px):
    gy, gx = np.gradient(a, px)
    return np.hypot(gx, gy) < FLAT_SLOPE


def add_buildings(ground, buildings, method, gt, wkt):
    """Return (surface, building-number grid). Adds base, roof, cells and status to each building."""
    n = len(buildings)
    surface = ground.copy()
    if not n:
        return surface, np.zeros(ground.shape, np.int32)
    h = np.array([b["h"] for b in buildings], float)
    ids = _burn(buildings, np.argsort(h, kind="stable"), ground.shape, gt, wkt)
    ok = (ids > 0) & np.isfinite(ground)
    k, g = ids[ok] - 1, ground[ok].astype(float)
    cells = np.bincount(ids[ids > 0] - 1, minlength=n)
    known = np.bincount(k, minlength=n)
    lo, hi = np.full(n, np.inf), np.full(n, -np.inf)
    np.minimum.at(lo, k, g)
    np.maximum.at(hi, k, g)
    with np.errstate(invalid="ignore", divide="ignore"):
        mean = np.bincount(k, weights=g, minlength=n) / known
    base = np.where(known > 0, mean if method == FLAT_MEAN else lo, np.nan)
    roof = base + h
    if method == ADD:
        surface[ok] += h[k].astype(np.float32)
    else:
        # Where footprints overlap, the higher roof wins.
        ids = _burn(buildings, np.argsort(np.where(np.isfinite(roof), roof, -np.inf), kind="stable"),
                    ground.shape, gt, wkt)
        ok = (ids > 0) & np.isfinite(ground)
        r = roof[ids[ok] - 1]
        surface[ok] = np.where(np.isfinite(r), np.fmax(r, ground[ok]), ground[ok])
    for i, b in enumerate(buildings):
        b["cells"] = int(cells[i])
        b["base"] = float(base[i]) if known[i] else None
        b["roof"] = float(roof[i]) if known[i] else None
        b["status"] = ("too_small" if not cells[i] else "no_ground" if not known[i] else
                       "ground_above_roof" if method != ADD and hi[i] > roof[i] else "ok")
    return surface, ids


def _save(path, a, gt, wkt):
    ds = gdal.GetDriverByName("GTiff").Create(path, a.shape[1], a.shape[0], 1, gdal.GDT_Float32,
                                              ["COMPRESS=DEFLATE", "PREDICTOR=3", "TILED=YES"])
    if ds is None:
        raise SurfaceError("write", path)
    ds.SetGeoTransform(gt)
    ds.SetProjection(wkt)
    ds.GetRasterBand(1).SetNoDataValue(NODATA)
    ds.GetRasterBand(1).WriteArray(np.where(np.isfinite(a), a, NODATA).astype(np.float32))
    ds.FlushCache()


def _save_buildings(path, buildings, wkt):
    srs = osr.SpatialReference()
    srs.ImportFromWkt(wkt)
    ds = ogr.GetDriverByName("GPKG").CreateDataSource(path)
    if ds is None:
        raise SurfaceError("write", path)
    lyr = ds.CreateLayer("buildings", srs, ogr.wkbMultiPolygon)
    for name, t in (("source_fid", ogr.OFTInteger64), ("height_m", ogr.OFTReal), ("height_from", ogr.OFTString),
                    ("ground_m", ogr.OFTReal), ("roof_m", ogr.OFTReal), ("status", ogr.OFTString)):
        lyr.CreateField(ogr.FieldDefn(name, t))
    lyr.StartTransaction()
    for b in buildings:
        f = ogr.Feature(lyr.GetLayerDefn())
        f["source_fid"], f["height_m"], f["height_from"], f["status"] = b["fid"], b["h"], b["src"], b["status"]
        if b["base"] is not None:
            f["ground_m"], f["roof_m"] = round(b["base"], 2), round(b["roof"], 2)
        f.SetGeometry(ogr.CreateGeometryFromWkb(b["wkb"]))
        lyr.CreateFeature(f)
    lyr.CommitTransaction()


def run(site, crs, px, heights=None, dem=None, buildings=None, method=FLAT_MIN, out_dir=None, feedback=None,
        crossing=0, notes=()):
    """Build the surfaces. Without out_dir nothing is saved (used by Check).

    dem: {"path", "wkt", "has_buildings"} replaces heights.
    crossing: buildings left out by collect_buildings(), for the report.
    notes: extra (item, value) rows for the check table.
    """
    if dem and dem.get("has_buildings") and method == ADD:
        raise SurfaceError("double_count")
    site = snap(site, px)
    pad = math.ceil(PAD_M / px)
    ext = site.buffered(pad * px)
    rows, cols = round(ext.height() / px), round(ext.width() / px)
    if rows * cols > MAX_CELLS:
        raise SurfaceError("too_big", f"{rows * cols / 1e6:.0f}")

    def step(p):
        if feedback:
            if feedback.isCanceled():
                raise Cancelled()
            feedback.setProgress(p)

    wkt = _wkt(crs)
    gt = (ext.xMinimum(), px, 0.0, ext.yMaximum(), 0.0, -px)
    inner = (slice(pad, rows - pad), slice(pad, cols - pad))
    tmp = tempfile.mkdtemp(prefix="easy_surface_")
    try:
        step(5)
        ground = _warp(dem, crs, ext, px, tmp) if dem else _tin(heights, crs, ext, px, tmp, feedback)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if not np.isfinite(ground[inner]).any():
        raise SurfaceError("no_ground")
    step(50)
    blds = buildings or []
    surface, ids = add_buildings(ground, blds, method, gt, wkt)
    step(75)
    flat = flat_mask(ground, px)[inner]
    ground, surface, on = ground[inner], surface[inner], ids[inner] > 0
    ok = np.isfinite(ground)

    def share(m, of):
        return float(100 * (m & of).sum() / of.sum()) if of.any() else None

    def count(key, val):
        return sum(b[key] == val for b in blds)

    st = {
        "rows": ground.shape[0], "cols": ground.shape[1], "cell_m": px,
        "ground_min": float(np.nanmin(ground)), "ground_max": float(np.nanmax(ground)),
        "empty_pct": float(100 * (~ok).mean()), "flat_pct": share(flat, ok), "flat_buildings_pct": share(flat, on & ok),
        "buildings": len(blds), "crossing_edge": crossing, **{"from_" + s: count("src", s) for s in (SRC_HEIGHT, SRC_FLOORS, SRC_ASSUMED)},
        **{s: count("status", s) if blds else 0 for s in ("too_small", "no_ground", "ground_above_roof")},
    }
    files = {}
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        g2 = (site.xMinimum(), px, 0.0, site.yMaximum(), 0.0, -px)
        files["dem"] = os.path.join(out_dir, "dem.tif")
        _save(files["dem"], ground, g2, wkt)
        if blds:
            files["dsm"] = os.path.join(out_dir, "dsm.tif")
            _save(files["dsm"], surface, g2, wkt)
            files["buildings"] = os.path.join(out_dir, "buildings_used.gpkg")
            _save_buildings(files["buildings"], blds, wkt)
        files["flat"] = os.path.join(out_dir, "flat_ground.tif")
        _save(files["flat"], np.where(flat & ok, 1.0, np.nan), g2, wkt)
        files["check"] = os.path.join(out_dir, "check.csv")
        with open(files["check"], "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(("item", "value"))
            for x in (heights or {}).get("layers", ()):
                w.writerow((f"height data: {x['name']}", f"{x['how']}; {x['used']} features, {x['skipped']} without a value"))
            w.writerows(notes)
            w.writerows([("method", method), ("crs", crs.authid())])
            w.writerows((k, round(v, 2) if isinstance(v, float) else v) for k, v in st.items())
            w.writerow(("not included", "trees, roof shapes, walls and cut slopes"))
    step(100)
    return {"stats": st, "files": files, "ground": ground, "surface": surface, "site": site}
