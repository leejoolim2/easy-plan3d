# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Joolim Lee
"""Make examples/sample_plan.gpkg and sample_rules.csv: an invented plan on invented ground. Run with the Python of QGIS."""
import csv
import math
import pathlib

from osgeo import ogr, osr

root = pathlib.Path(__file__).resolve().parent.parent / "examples"
out = root / "sample_plan.gpkg"
if out.exists():
    out.unlink()
X, Y = 500000.0, 1200000.0
W, H = 860.0, 620.0


def box(x0, y0, x1, y1):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


LOTS = [("A1", "공동주택용지", box(20, 330, 250, 600)), ("A2", "공동주택용지", box(275, 330, 500, 600)),
        ("A3", "공동주택용지", [(20, 20), (250, 20), (250, 160), (160, 160), (160, 305), (20, 305)]),
        ("M1", "주상복합용지", box(525, 330, 640, 455)), ("C1", "상업용지", box(660, 330, 740, 385)), ("C2", "상업용지", box(760, 330, 840, 385)),
        ("C3", "상업용지", box(660, 400, 740, 455)), ("C4", "상업용지", box(760, 400, 840, 455)), ("B1", "업무용지", box(525, 480, 670, 600)), ("B2", "업무용지", box(695, 480, 840, 600)),
        ("P1", "근린공원", [(275, 20), (420, 20), (500, 110), (500, 305), (275, 305)]), ("S1", "학교", box(525, 170, 670, 305)), ("G1", "공공청사", box(695, 235, 840, 305)),
        ("K1", "주차장", box(695, 170, 760, 215)), ("N1", "근린생활시설용지", box(780, 170, 840, 215)), ("R1", "단독주택용지", box(525, 95, 840, 150)), ("R2", "단독주택용지", box(525, 20, 840, 75))]
srs = osr.SpatialReference()
srs.ImportFromEPSG(5179)
srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
ds = ogr.GetDriverByName("GPKG").CreateDataSource(str(out))
lyr = ds.CreateLayer("lots", srs, ogr.wkbMultiPolygon)
for n, t in (("lot_id", ogr.OFTInteger), ("block_name", ogr.OFTString), ("land_use", ogr.OFTString), ("area_m2", ogr.OFTReal), ("status", ogr.OFTString)):
    lyr.CreateField(ogr.FieldDefn(n, t))
for i, (b, u, p) in enumerate(LOTS, 1):
    ring = ogr.Geometry(ogr.wkbLinearRing)
    for x, y in p + p[:1]:
        ring.AddPoint_2D(X + x, Y + y)
    g = ogr.Geometry(ogr.wkbPolygon)
    g.AddGeometry(ring)
    f = ogr.Feature(lyr.GetLayerDefn())
    f["lot_id"], f["block_name"], f["land_use"], f["area_m2"], f["status"] = i, b, u, g.GetArea(), "auto"
    f.SetGeometry(ogr.ForceToMultiPolygon(g))
    lyr.CreateFeature(f)
lyr = ds.CreateLayer("spot_heights", srs, ogr.wkbPoint)
lyr.CreateField(ogr.FieldDefn("elev", ogr.OFTReal))
for i in range(-4, 48):
    for j in range(-4, 36):
        x, y = i * 20.0, j * 20.0
        z = 18 + 14 * math.exp(-((x - 120) ** 2 + (y - 560) ** 2) / 90000) + 8 * math.exp(-((x - 800) ** 2 + (y - 60) ** 2) / 60000) + y * .012
        g = ogr.Geometry(ogr.wkbPoint)
        g.AddPoint_2D(X + x, Y + y)
        f = ogr.Feature(lyr.GetLayerDefn())
        f["elev"] = round(z, 2)
        f.SetGeometry(g)
        lyr.CreateFeature(f)
lyr = ds = None
with open(root / "sample_rules.csv", "w", newline="", encoding="utf-8-sig") as f:
    w = csv.writer(f)
    w.writerow(("block_name", "land_use", "bcr_max", "far_max", "floors_max", "households", "unit_area_m2", "fill_type", "source"))
    w.writerows((("A1", "", 25, 200, 25, 1050, 112, "", "invented"), ("A2", "", 25, 200, 25, 1000, 112, "", "invented"), ("A3", "", 25, 180, 20, 700, 105, "", "invented"),
                 ("M1", "", 60, 400, 35, 380, 115, "", "invented"), ("", "상업용지", 70, 500, 15, "", "", "", "invented"), ("", "업무용지", 60, 400, 15, "", "", "", "invented"),
                 ("G1", "", 50, 250, 6, "", "", "", "invented"), ("N1", "", 60, 200, 4, "", "", "", "invented"), ("R1", "", 60, 150, 3, "", "", "", "invented"),
                 ("R2", "", 60, 150, 3, "", "", "", "invented")))
print(out, len(LOTS), "lots")
