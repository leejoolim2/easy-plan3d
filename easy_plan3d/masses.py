# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Joolim Lee
"""New buildings (masses), their numbers, and the content of the map layers.

A mass is {"name", "geom" (QgsGeometry in the working CRS), "floors", "storey", "above"}.
"above" is the height in metres between the ground and the underside, for a tower on a podium or a piloti.
"""
import csv
import math
import os

import numpy as np
from osgeo import gdal, ogr, osr
from qgis.core import (Qgis, QgsFeature, QgsGeometry, QgsLineString, QgsPoint, QgsPointXY, QgsPolygon, QgsWkbTypes)

from . import engine

SINK = 1.5          # existing buildings start this far below the ground, so that none seems to float
CLASSES = ((0, 6), (6, 12), (12, 24), (24, 45), (45, None))
PLANE = 'LOCAL_CS["plane",UNIT["metre",1]]'     # burning one footprint needs no real CRS, but an empty one is an error in QGIS
POLYGON, LINE = QgsWkbTypes.GeometryType.PolygonGeometry, QgsWkbTypes.GeometryType.LineGeometry
INT, REAL, TEXT = ogr.OFTInteger, ogr.OFTReal, ogr.OFTString
TABLES = {
    "existing": (ogr.wkbMultiPolygon, (("source_fid", ogr.OFTInteger64), ("height_m", REAL), ("height_from", TEXT), ("ground_m", REAL),
                                       ("base_m", REAL), ("body_m", REAL))),
    "new_buildings": (ogr.wkbMultiPolygon, (("name", TEXT), ("floors", INT), ("storey_m", REAL), ("above_m", REAL), ("height_m", REAL),
                                            ("ground_m", REAL), ("base_m", REAL), ("top_m", REAL), ("footprint", REAL), ("floor_area", REAL))),
    "floor_lines": (ogr.wkbLineString25D, (("name", TEXT), ("level", INT))),
    "lot": (ogr.wkbMultiPolygon, (("area", REAL),)),
    "contours": (ogr.wkbMultiLineString, (("elev", REAL), ("major", INT))),
    "block_sides": (ogr.wkbPolygon25D, (("side", INT),)),
}


def height(m):
    return m["floors"] * m["storey"]


def multi(geom):
    """A valid, flat multipolygon, or None."""
    g = QgsGeometry(geom)
    if not g.isGeosValid():
        g = g.makeValid()
    if g.isNull() or g.isEmpty():
        return None
    if g.type() != POLYGON:
        parts = [p for p in g.asGeometryCollection() if p.type() == POLYGON]
        if not parts:
            return None
        g = QgsGeometry.unaryUnion(parts)
    g.convertToMultiType()
    g.get().dropZValue()
    g.get().dropMValue()
    return g if g.area() > 0 else None


def ground_range(geom, ground, site, px):
    """Lowest and highest ground under a footprint. A footprint smaller than a cell uses the cell it stands in."""
    x0, y1 = site.xMinimum(), site.yMaximum()
    b = geom.boundingBox()
    c0, c1 = max(0, int((b.xMinimum() - x0) / px)), min(ground.shape[1], int(math.ceil((b.xMaximum() - x0) / px)))
    r0, r1 = max(0, int((y1 - b.yMaximum()) / px)), min(ground.shape[0], int(math.ceil((y1 - b.yMinimum()) / px)))
    if c0 >= c1 or r0 >= r1:
        return None
    part = ground[r0:r1, c0:c1]
    ids = engine._burn([{"wkb": bytes(geom.asWkb())}], [0], part.shape, (x0 + c0 * px, px, 0.0, y1 - r0 * px, 0.0, -px), PLANE)
    v = part[(ids > 0) & np.isfinite(part)]
    if not v.size:
        p = geom.pointOnSurface().asPoint()
        r, c = int((y1 - p.y()) / px), int((p.x() - x0) / px)
        if not (0 <= r < ground.shape[0] and 0 <= c < ground.shape[1]) or not np.isfinite(ground[r, c]):
            return None
        v = ground[r:r + 1, c:c + 1]
    return float(v.min()), float(v.max())


def starts(masses):
    """Where every mass starts, in metres above the ground. "above" None: on the highest roof under its middle, else on the ground."""
    area = [m["geom"].area() for m in masses]
    out = [0.0] * len(masses)
    done = []
    for i in sorted(range(len(masses)), key=lambda k: -area[k]):
        m = masses[i]
        if m["above"] is None:
            p = m["geom"].pointOnSurface()
            out[i] = max((out[k] + height(masses[k]) for k in done if area[k] > area[i] + .01 and masses[k]["geom"].contains(p)), default=0.0)
        else:
            out[i] = m["above"]
        done.append(i)
    return out


def place(masses, ground, site, px):
    """Give every mass its ground level. Returns the masses that can be drawn and the names of the others.

    A mass that starts above the ground takes the level of the mass under it, so a tower meets its podium.
    """
    good, lost = [], []
    area = QgsGeometry.fromRect(site)
    for m in masses:
        g = multi(m["geom"])
        z = ground_range(g, ground, site, px) if g is not None and g.within(area) else None
        if z is None or height(m) <= 0:
            lost.append(m["name"])
            continue
        good.append({**m, "geom": g, "ground": z[0], "ground_high": z[1]})
    low = [m for m in good if m["above"] <= 0]
    for m in good:
        if m["above"] > 0 and low:
            shared = [(n["geom"].intersection(m["geom"]).area(), i) for i, n in enumerate(low)]
            best, i = max(shared)
            if best > 0:
                m["ground"] = low[i]["ground"]
    for m in good:
        m["base"] = m["ground"] + m["above"]
        m["top"] = m["base"] + height(m)
    return good, lost


def cleared(buildings, masses, lot=None):
    """Split existing buildings into (kept, removed). Removed: overlapped by a new mass, or standing mostly in the lot."""
    areas = [(m["geom"], m["geom"].boundingBox()) for m in masses]
    box = lot.boundingBox() if lot is not None else None
    kept, gone = [], []
    for b in buildings:
        g = QgsGeometry()
        g.fromWkb(b["wkb"])
        bb = g.boundingBox()
        hit = any(bb.intersects(r) and g.intersection(a).area() > .01 for a, r in areas)
        if not hit and box is not None and bb.intersects(box):
            hit = g.intersection(lot).area() > g.area() / 2
        (gone if hit else kept).append(b)
    return kept, gone


def numbers(masses, lot=None):
    """Footprint, floor area and, with a lot, coverage and floor area ratio in percent. "top" only once the ground is known."""
    if not masses:
        return None
    union = QgsGeometry.unaryUnion([m["geom"] for m in masses])
    foot = union.area()
    gfa = sum(m["geom"].area() * m["floors"] for m in masses)
    out = {"masses": len(masses), "footprint": foot, "gfa": gfa, "height": max(m["above"] + height(m) for m in masses)}
    if all("top" in m for m in masses):
        out["top"] = max(m["top"] for m in masses)
    if lot is not None:
        out.update(lot=lot.area(), bcr=100 * foot / lot.area(), far=100 * gfa / lot.area(),
                   outside=foot - union.intersection(lot).area())
    return out


def clashes(masses):
    """Pairs of masses that fill the same space, whose floor area is counted twice."""
    out = []
    for i, a in enumerate(masses):
        for b in masses[i + 1:]:
            if min(a["top"], b["top"]) - max(a["base"], b["base"]) > .01 and a["geom"].intersection(b["geom"]).area() > .5:
                out.append((a["name"], b["name"]))
    return out


def status(buildings, site_area):
    """The existing buildings by height class: (from, to, number, footprint), and totals."""
    a = []
    for b in buildings:
        g = QgsGeometry()
        g.fromWkb(b["wkb"])
        a.append((b["h"], g.area()))
    rows = []
    for lo, hi in CLASSES:
        s = [area for h, area in a if lo < h <= (hi or math.inf)]
        rows.append((lo, hi, len(s), sum(s)))
    total = sum(s for _, s in a)
    return {"rows": rows, "number": len(a), "footprint": total, "cover": 100 * total / site_area,
            "mean": sum(h * s for h, s in a) / total if total else 0.0, "max": max((h for h, _ in a), default=0.0)}


# ---- ground picture
def _blur(a, r):
    """Three box means, close to a Gaussian."""
    if r < 1:
        return a
    for axis in (0, 1, 0, 1, 0, 1):
        w = [(0, 0), (0, 0)]
        w[axis] = (r + 1, r)
        c = np.cumsum(np.pad(a, w, mode="edge"), axis=axis, dtype=np.float64)
        n = 2 * r + 1
        a = (np.take(c, range(n, c.shape[axis]), axis) - np.take(c, range(0, c.shape[axis] - n), axis)) / n
    return a


def relief(ground, px, azimuth):
    """Soft grey shading, 1 to 255; 0 where there is no ground. Level ground gets one middle tone."""
    ok = np.isfinite(ground)
    a = np.where(ok, ground, ground[ok].mean() if ok.any() else 0).astype(np.float64)
    a = _blur(a, min(round(3 / px), min(a.shape) // 4))
    gy, gx = np.gradient(a, px)
    gy = -gy                                    # rows run south
    az, alt = math.radians(azimuth), math.radians(48)
    n = np.sqrt(gx ** 2 + gy ** 2 + 1)
    light = (-gx * math.sin(az) * math.cos(alt) - gy * math.cos(az) * math.cos(alt) + math.sin(alt)) / n
    tone = .75 + .21 * (light - math.sin(alt)) - .08 * (1 - 1 / n)
    return np.where(ok, np.clip(tone, .60, .90) * 255, 0).astype(np.uint8)


def save_relief(path, a, site, px, wkt):
    """Write the picture, or replace its pixels when the file is already on the map."""
    if os.path.exists(path):
        ds = gdal.Open(path, gdal.GA_Update)
    else:
        ds = gdal.GetDriverByName("GTiff").Create(path, a.shape[1], a.shape[0], 1, gdal.GDT_Byte)
        if ds is None:
            raise engine.SurfaceError("write", path)
        ds.SetGeoTransform((site.xMinimum(), px, 0.0, site.yMaximum(), 0.0, -px))
        ds.SetProjection(wkt)
        ds.GetRasterBand(1).SetNoDataValue(0)
    ds.GetRasterBand(1).WriteArray(a)
    ds.FlushCache()


# ---- layers
def create_tables(folder, wkt):
    """One empty GeoPackage for every layer: several open connections to one file get in each other's way."""
    os.makedirs(folder, exist_ok=True)
    srs = osr.SpatialReference()
    srs.ImportFromWkt(wkt)
    for name, (kind, fields) in TABLES.items():
        path = os.path.join(folder, name + ".gpkg")
        ds = ogr.GetDriverByName("GPKG").CreateDataSource(path)
        if ds is None:
            raise engine.SurfaceError("write", path)
        lyr = ds.CreateLayer(name, srs, kind)
        for n, t in fields:
            lyr.CreateField(ogr.FieldDefn(n, t))
        lyr = ds = None


def fill(layer, rows):
    """Replace the content of a layer with (geometry, {field: value}) rows."""
    pr = layer.dataProvider()
    fields = layer.fields()
    feats = []
    for g, values in rows:
        f = QgsFeature(fields)
        f.setGeometry(g)
        for k, v in values.items():
            f[k] = v
        feats.append(f)
    if layer.featureCount():
        pr.truncate()
    if feats and not pr.addFeatures(feats)[0]:
        raise engine.SurfaceError("write", layer.name())
    layer.updateExtents()
    layer.triggerRepaint()


def existing_rows(buildings):
    for b in buildings:
        if b.get("base") is None:
            continue
        g = QgsGeometry()
        g.fromWkb(b["wkb"])
        yield g, {"source_fid": b["fid"], "height_m": round(b["h"], 2), "height_from": b["src"], "ground_m": round(b["base"], 2),
                  "base_m": b["base"] - SINK, "body_m": b["h"] + SINK}


def design_rows(masses):
    for m in masses:
        a = m["geom"].area()
        yield m["geom"], {"name": m["name"], "floors": m["floors"], "storey_m": m["storey"], "above_m": m["above"], "height_m": height(m),
                          "ground_m": round(m["ground"], 2), "base_m": m["base"], "top_m": m["top"], "footprint": round(a, 1),
                          "floor_area": round(a * m["floors"], 1)}


def floor_rows(masses):
    """Outlines between floors. They stand 6 cm outside the walls, otherwise they flicker."""
    for m in masses:
        rim = m["geom"].buffer(.06, 1, Qgis.EndCapStyle.Square, Qgis.JoinStyle.Miter, 2)
        polys = rim.asMultiPolygon() if rim.isMultipart() else [rim.asPolygon()]
        for k in range(1, m["floors"]):
            z = m["base"] + k * m["storey"]
            for ring in (r for p in polys for r in p):
                yield QgsGeometry(QgsLineString([QgsPoint(p.x(), p.y(), z) for p in ring])), {"name": m["name"], "level": k}


def contour_step(lo, hi):
    """At most 20 steps between the lowest and highest ground."""
    return next((s for s in (1, 2, 5, 10, 20, 50, 100) if (hi - lo) / s <= 20), 200)


def contour_rows(heights, dem, site):
    """The given contours cut to the site, or contours made from the DEM when there are none."""
    lines = [p for p in (heights or {}).get("lines", ()) if len({v[2] for v in p}) == 1]
    found = []
    if lines:
        zs = sorted({p[0][2] for p in lines})
        step = min((b - a for a, b in zip(zs, zs[1:]) if b - a > .01), default=5)
        area = QgsGeometry.fromRect(site)
        for p in lines:
            g = QgsGeometry.fromPolylineXY([QgsPointXY(x, y) for x, y, _ in p])
            if g.boundingBox().intersects(site):
                found.append((g.intersection(area), p[0][2]))
    else:
        r = gdal.Open(dem)
        band = r.GetRasterBand(1)
        step = contour_step(*band.ComputeRasterMinMax(False))
        mem = ogr.GetDriverByName("MEM").CreateDataSource("c")
        lyr = mem.CreateLayer("c", None, ogr.wkbLineString)
        lyr.CreateField(ogr.FieldDefn("id", INT))
        lyr.CreateField(ogr.FieldDefn("elev", REAL))
        gdal.ContourGenerate(band, step, 0, [], 1, engine.NODATA, lyr, 0, 1)
        lyr.ResetReading()
        for f in lyr:
            g = QgsGeometry()
            g.fromWkb(bytes(f.GetGeometryRef().ExportToWkb()))
            found.append((g, f["elev"]))
    for g, z in found:
        for part in g.asGeometryCollection():
            if part.type() == LINE and part.length() > 0:
                part.convertToMultiType()
                yield part, {"elev": z, "major": int(abs(z / (5 * step) - round(z / (5 * step))) < 1e-6)}


def side_rows(ground, site, px):
    """Four upright faces around the site, so that the ground reads as the block of a site model."""
    ok = np.isfinite(ground)
    if not ok.any():
        return
    low = float(ground[ok].min())
    bottom = low - max(4.0, .02 * max(site.width(), site.height()))
    x0, x1, y0, y1 = site.xMinimum(), site.xMaximum(), site.yMinimum(), site.yMaximum()
    xs = x0 + px * (np.arange(ground.shape[1]) + .5)
    ys = y1 - px * (np.arange(ground.shape[0]) + .5)
    for i, (z, pos, ends, at) in enumerate(((ground[-1], xs, (x0, x1), lambda t: (t, y0)), (ground[:, -1][::-1], ys[::-1], (y0, y1), lambda t: (x1, t)),
                                            (ground[0][::-1], xs[::-1], (x1, x0), lambda t: (t, y1)), (ground[:, 0], ys, (y1, y0), lambda t: (x0, t)))):
        z = np.where(np.isfinite(z), z, low)
        keep = np.unique(np.linspace(0, len(z) - 1, min(len(z), 400)).astype(int))
        top = [(ends[0], z[0])] + [(pos[k], z[k]) for k in keep] + [(ends[1], z[-1])]
        ring = [(ends[0], bottom)] + top + [(ends[1], bottom), (ends[0], bottom)]
        pts = []
        for t, h in ring:
            x, y = at(float(t))
            pts.append(QgsPoint(x, y, float(h)))
        poly = QgsPolygon()
        poly.setExteriorRing(QgsLineString(pts))
        yield QgsGeometry(poly), {"side": i}


def build(site, crs, px, out_dir, azimuth, feedback=None, **kw):
    """The slow part, for a background task: ground, building levels and the ground picture."""
    r = engine.run(site, crs, px, feedback=feedback, **kw)
    wkt = engine._wkt(crs)
    s = r["site"]
    for b in kw.get("buildings") or ():
        if b.get("base") is None:       # smaller than a cell
            g = QgsGeometry()
            g.fromWkb(b["wkb"])
            z = ground_range(g, r["ground"], s, px)
            b["base"] = z[0] if z else None
    os.makedirs(out_dir, exist_ok=True)
    files = {"dem": os.path.join(out_dir, "dem.tif"), "relief": os.path.join(out_dir, "relief.tif"),
             "tables": os.path.join(out_dir, "layers"), "numbers": os.path.join(out_dir, "numbers.csv")}
    engine._save(files["dem"], r["ground"], (s.xMinimum(), px, 0.0, s.yMaximum(), 0.0, -px), wkt)
    save_relief(files["relief"], relief(r["ground"], px, azimuth), s, px, wkt)
    create_tables(files["tables"], wkt)
    r["files"] = files
    return r


def save_numbers(path, rows):
    try:
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.writer(fh)
            w.writerow(("item", "value"))
            w.writerows((k, round(v, 2) if isinstance(v, float) else v) for k, v in rows)
    except OSError:                     # open in a spreadsheet
        return False
    return True
