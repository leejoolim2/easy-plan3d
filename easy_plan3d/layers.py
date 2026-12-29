# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Joolim Lee
"""The slow part of one run, for a background task: ground, buildings on the ground, and the files of the map layers."""
import json
import math
import os

import numpy as np
from osgeo import ogr, osr
from qgis.core import QgsGeometry
from shapely import wkb

from . import engine, fill, masses

SINK = 1.0          # buildings start this far below the lowest ground, so that none seems to float
INT, REAL, TEXT = ogr.OFTInteger, ogr.OFTReal, ogr.OFTString
TABLES = {
    # The first fields are those of a design layer of Easy Massing.
    "buildings": (ogr.wkbMultiPolygon, (("uid", TEXT), ("name", TEXT), ("floors", INT), ("storey_m", REAL), ("above_m", REAL), ("lot_id", INT), ("kind", TEXT),
                                        ("height_m", REAL), ("households", INT), ("floor_area", REAL), ("ground_m", REAL), ("base_m", REAL), ("body_m", REAL))),
    "floor_lines": (ogr.wkbLineString25D, (("name", TEXT), ("level", INT))),
    "trees": (ogr.wkbMultiPolygon, (("base_m", REAL), ("height_m", REAL))),
    "paths": (ogr.wkbMultiPolygon, (("lot_id", INT),)),
    "greens": (ogr.wkbMultiPolygon, (("lot_id", INT),)),
    "yards": (ogr.wkbMultiPolygon, (("lot_id", INT), ("part", TEXT))),
    "roads": (ogr.wkbMultiPolygon, (("id", INT),)),
    "lots": (ogr.wkbMultiPolygon, (("lot_id", INT), ("block_name", TEXT), ("land_use", TEXT), ("fill_type", TEXT), ("area_m2", REAL), ("bcr", REAL),
                                   ("bcr_max", REAL), ("far", REAL), ("far_max", REAL), ("floors", INT), ("households", INT), ("notes", TEXT))),
    "block_sides": (ogr.wkbPolygon25D, (("side", INT),)),
}


def to_shape(g):
    return wkb.loads(bytes(g.asWkb()))


def to_qgis(s):
    g = QgsGeometry()
    g.fromWkb(wkb.dumps(s))
    return g


def write(folder, name, rows, crs_wkt):
    """rows: (WKB, {field: value}). One GeoPackage for every layer: several open connections to one file get in each other's way."""
    srs = osr.SpatialReference()
    srs.ImportFromWkt(crs_wkt)
    srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    path = os.path.join(folder, name + ".gpkg")
    kind, fields = TABLES[name]
    ds = ogr.GetDriverByName("GPKG").CreateDataSource(path)
    if ds is None:
        raise engine.SurfaceError("write", path)
    lyr = ds.CreateLayer(name, srs, kind)
    for n, t in fields:
        lyr.CreateField(ogr.FieldDefn(n, t))
    ds.StartTransaction()
    for shape, values in rows:
        f = ogr.Feature(lyr.GetLayerDefn())
        for k, v in values.items():
            if v is not None:
                f.SetField(k, v)
        g = ogr.CreateGeometryFromWkb(shape)
        f.SetGeometry(ogr.ForceToMultiPolygon(g) if kind == ogr.wkbMultiPolygon else g)
        lyr.CreateFeature(f)
    ds.CommitTransaction()
    lyr = ds = None


def stand(buildings, ground, site, px):
    """Ground level of every building. A block on another one takes the level of the block under it."""
    low, lost = {}, []
    for b in buildings:
        b["qg"] = masses.multi(to_qgis(b["geom"]))
        if b["above"] <= 0:
            z = masses.ground_range(b["qg"], ground, site, px)
            b["ground"] = z[0] if z else None
            low.setdefault(b["lot"], []).append(b)
    for b in buildings:
        if b["above"] > 0:
            under = [(p["geom"].intersection(b["geom"]).area, i) for i, p in enumerate(low.get(b["lot"], ()))]
            hit = max(under, default=(0, 0))
            if hit[0] > 0:
                b["ground"] = low[b["lot"]][hit[1]]["ground"]
            else:
                z = masses.ground_range(b["qg"], ground, site, px)
                b["ground"] = z[0] if z else None
        if b["ground"] is None:
            lost.append(b["name"])
    return [b for b in buildings if b["ground"] is not None], lost


def _building_rows(buildings):
    for i, b in enumerate(buildings, 1):
        h, sink = b["floors"] * b["storey"], SINK if b["above"] <= 0 else 0.0
        b["base"] = b["ground"] + b["above"]
        yield bytes(b["qg"].asWkb()), {"uid": f"plan{b['lot']}-{i}", "name": b["name"], "floors": b["floors"], "storey_m": b["storey"], "above_m": b["above"],
                                       "lot_id": b["lot"], "kind": b["kind"], "height_m": h, "households": b.get("units") or 0,
                                       "floor_area": round(b["geom"].area * b["floors"], 1), "ground_m": round(b["ground"], 2), "base_m": b["base"] - sink,
                                       "body_m": h + sink}


def run(lots, options, own, site, crs, px, azimuth, out_dir, heights=None, dem=None, old_ground=None, share_texts=None, record=None, feedback=None):
    """Everything between the collected input and the files. Without heights and dem the ground is level.

    old_ground: (ground, site) of the last run, used again when nothing about the ground changed.
    """
    say = share_texts or (lambda code: code)

    def step(p):
        if feedback:
            if feedback.isCanceled():
                raise engine.Cancelled()
            feedback.setProgress(p)

    step(2)
    if old_ground is not None:
        ground, site = old_ground
        empty = float(100 * (~np.isfinite(ground)).mean())
    elif heights or dem:
        r = engine.run(site, crs, px, heights=heights, dem=dem)
        ground, site, empty = r["ground"], r["site"], r["stats"]["empty_pct"]
    else:
        site = engine.snap(site, px)
        rows, cols = round(site.height() / px), round(site.width() / px)
        if rows * cols > engine.MAX_CELLS:
            raise engine.SurfaceError("too_big", f"{rows * cols / 1e6:.0f}")
        ground, empty = np.zeros((rows, cols), np.float32), 0.0
    step(35)
    plan = fill.build(lots, options, own)
    step(65)
    found = fill.faults(plan, lots)
    good, lost = stand(plan["buildings"], ground, site, px)
    step(75)
    wkt = engine._wkt(crs)
    tables = os.path.join(out_dir, "layers")
    os.makedirs(tables, exist_ok=True)
    files = {"dem": os.path.join(out_dir, "dem.tif"), "relief": os.path.join(out_dir, "relief.tif"), "tables": tables,
             "checks": os.path.join(out_dir, "check_table.csv"), "record": os.path.join(out_dir, "run.json")}
    engine._save(files["dem"], ground, (site.xMinimum(), px, 0.0, site.yMaximum(), 0.0, -px), wkt)
    masses.save_relief(files["relief"], masses.relief(ground, px, azimuth), site, px, wkt)
    write(tables, "buildings", _building_rows(good), wkt)
    write(tables, "floor_lines", ((bytes(g.asWkb()), v) for g, v in masses.floor_rows([{**b, "geom": b["qg"]} for b in good])), wkt)
    step(88)
    trees = []
    for t in plan["trees"]:
        c = t["geom"].centroid
        i, j = int((site.yMaximum() - c.y) / px), int((c.x - site.xMinimum()) / px)
        if 0 <= i < ground.shape[0] and 0 <= j < ground.shape[1] and math.isfinite(ground[i, j]):
            trees.append((wkb.dumps(t["geom"]), {"base_m": float(ground[i, j]) - .3, "height_m": t["height"] + .3}))
            trees.append((wkb.dumps(t["cap"]), {"base_m": float(ground[i, j]), "height_m": t["top"]}))
    write(tables, "trees", trees, wkt)
    for name in ("greens", "paths"):
        write(tables, name, ((wkb.dumps(x["geom"]), {"lot_id": x["lot"]}) for x in plan[name] if not x["geom"].is_empty), wkt)
    write(tables, "yards", ((wkb.dumps(x["geom"]), {"lot_id": x["lot"], "part": x["part"]}) for x in plan["yards"]), wkt)
    write(tables, "roads", ((wkb.dumps(p), {"id": i}) for i, p in enumerate(fill.polygons(plan["roads"]), 1)), wkt)
    shape = {x["id"]: x["geom"] for x in lots}
    write(tables, "lots", ((wkb.dumps(fill.clean(shape[c["lot"]])), {
        "lot_id": c["lot"], "block_name": c["block"], "land_use": c["use"], "fill_type": c["type"], "area_m2": round(c["area"], 1), "bcr": round(c["bcr"], 1),
        "bcr_max": c["bcr_max"], "far": round(c["far"], 1), "far_max": c["far_max"], "floors": c["floors"], "households": None if "own_households" in c["notes"] else c["units"],
        "notes": "; ".join(say(n) for n in c["notes"])}) for c in plan["checks"] if not fill.clean(shape[c["lot"]]).is_empty), wkt)
    write(tables, "block_sides", ((bytes(g.asWkb()), v) for g, v in masses.side_rows(ground, site, px)), wkt)
    fill.save_checks(files["checks"], plan["checks"], say)
    with open(files["record"], "w", encoding="utf-8") as f:
        json.dump({**(record or {}), "options": {**fill.OPTIONS, **options}, "crs": crs.authid(), "cell_m": px,
                   "ground": "contours" if heights else "dem" if dem else "level"}, f, ensure_ascii=False, indent=1, default=str)
    step(100)
    return {"files": files, "ground": ground, "site": site, "checks": plan["checks"], "faults": found, "lost": lost, "empty_pct": empty,
            "buildings": [{k: v for k, v in b.items() if k != "qg"} for b in good], "trees": len(trees) // 2, "trees_cut": plan.get("trees_cut", False)}
