# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Joolim Lee
"""Run with any Python that has numpy and shapely 2: python tests/test_fill.py"""
import importlib.util
import math
import os
import random
import sys
import tempfile
import time

from shapely.affinity import rotate, translate
from shapely.geometry import MultiPolygon, Point, Polygon, box

here = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(here, "..", "easy_plan3d"))
spec = importlib.util.spec_from_file_location("fill", os.path.join(here, "..", "easy_plan3d", "fill.py"))
fill = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fill)
count = 0


def ok(what, good, info=""):
    global count
    count += 1
    if not good:
        print("FAIL", what, info)
        sys.exit(1)


def lot(i, use, geom, block=""):
    return {"id": i, "block": block or f"B{i}", "use": use, "geom": geom}


L = Polygon([(0, 0), (260, 0), (260, 90), (110, 90), (110, 230), (0, 230)])
split = MultiPolygon([box(0, 0, 120, 150), box(132, 0, 260, 150)])           # a walkway divides the lot
bow = Polygon([(0, 0), (100, 100), (100, 0), (0, 100)])                       # an invalid shape
LOTS = [lot(1, "공동주택용지", rotate(box(0, 0, 240, 170), 17)), lot(2, "공동주택용지", L), lot(3, "공동주택용지", split), lot(4, "상업용지", box(0, 0, 60, 45)),
        lot(5, "업무용지", rotate(box(0, 0, 150, 90), 40)), lot(6, "근린공원", box(0, 0, 160, 90)), lot(7, "도로", box(0, 0, 300, 20)),
        lot(8, "단독주택용지", box(0, 0, 160, 60)), lot(9, "학교", box(0, 0, 120, 110)), lot(10, "Commercial", bow), lot(11, "공동주택용지", box(0, 0, 25, 18)),
        lot(12, "주차장", box(0, 0, 50, 40)), lot(13, "Residential", Polygon([(0, 0), (220, 10), (200, 160), (60, 190), (-10, 90)]))]

for n, x in enumerate(LOTS):
    x["geom"] = translate(x["geom"], 700 * (n % 4), 700 * (n // 4))


def run(lots, rows=(), options=None, **kw):
    a, facts = fill.attach(lots, rows, **kw)
    r = fill.build(a, options)
    f = fill.faults(r, a)
    ok("no faults", not f, f)
    for c in r["checks"]:
        ok("limits", not {"over_bcr", "over_far", "over_floors", "failed"} & set(c["notes"]), (c["block"], c["notes"], c["error"]))
    return r, facts


r, facts = run(LOTS)
by = {c["lot"]: c for c in r["checks"]}
for c in r["checks"]:
    print(f"{c['lot']:3} {c['type']:7} n{c['buildings']:3} bcr {c['bcr']:5.1f}/{c['bcr_max']:3} far {c['far']:6.1f}/{c['far_max']:3} floors {c['floors']:2}/{c['floors_max']} "
          f"units {c['units']}/{c['households']} gap {c['row_gap']} {c['notes']}")
ok("types", [by[i]["type"] for i in range(1, 14)] == ["slabs"] * 3 + ["blocks"] * 2 + ["park", "empty"] + ["blocks", "school", "blocks"] + ["slabs", "blocks", "slabs"])
ok("tiny lot is reported", by[11]["buildings"] == 0 and "no_room" in by[11]["notes"])
ok("both halves are used", all(any(p.contains(b["geom"].centroid) for b in r["buildings"] if b["lot"] == 3) for p in LOTS[2]["geom"].geoms))
ok("commercial reaches its ratio", by[4]["far"] > .97 * by[4]["far_max"], by[4]["far"])
ok("nothing on roads and parks", by[6]["buildings"] == by[7]["buildings"] == 0 and any(g["lot"] == 6 for g in r["greens"]))
ok("trees stay clear of buildings", all(t["geom"].centroid.distance(b["geom"]) > 2 for t in r["trees"][::7] for b in r["buildings"]))

# rows of slabs keep their distance
for i in (1, 2, 3, 13):
    s = [b for b in r["buildings"] if b["lot"] == i]
    for a in s:
        for b in s:
            if a is not b:
                d = a["geom"].distance(b["geom"])
                ok("end distance", d >= 9.99, d)
    ok("front distance", by[i]["gap_ratio"] >= .99 or "rows_closer" in by[i]["notes"] and by[i]["gap_ratio"] >= .49, by[i])
r1, _ = run(LOTS, options={"form": "slab"})
ok("only slabs", {b["form"] for b in r1["buildings"] if b["kind"] == "slab"} == {"slab"})
r1, _ = run([lot(1, "공동주택", box(0, 0, 200, 200))], by_use={"공동주택": {"floors": 15}})
ok("low estates are slabs", {b["form"] for b in r1["buildings"]} == {"slab"})
r1, _ = run([lot(1, "공동주택", box(0, 0, 200, 200))], by_use={"공동주택": {"floors": 40, "far": 280}})
ok("high estates are angled", {b["form"] for b in r1["buildings"]} == {"angled"})
c = [b["geom"].centroid for b in r1["buildings"]]
ok("spread over the lot", all(any(q.contains(p) for p in c) for q in (box(0, 0, 100, 200), box(100, 0, 200, 200), box(0, 0, 200, 100), box(0, 100, 200, 200))))

# schools keep a yard south of the classrooms
f = [y for y in r["yards"] if y["lot"] == 9]
s = [b for b in r["buildings"] if b["lot"] == 9]
ok("school yard", f and max(y["geom"].bounds[3] for y in f) < min(b["geom"].bounds[1] for b in s) and all(LOTS[8]["geom"].contains(y["geom"]) for y in f))

# roads lie between the lots, never on them
z = [lot(1, "상업", box(0, 0, 80, 60)), lot(2, "상업", box(100, 0, 180, 60)), lot(3, "상업", box(0, 80, 80, 140)), lot(4, "상업", box(100, 80, 180, 140))]
r1, _ = run(z)
ok("road", r1["roads"].contains(Point(90, 70)) and r1["roads"].contains(Point(90, 30)) and all(r1["roads"].intersection(x["geom"]).area < .1 for x in z), r1["roads"].area)
ok("no roads if not wanted", run(z, options={"roads": False})[0]["roads"].is_empty)

# the same input gives the same result
q, _ = run(LOTS)
ok("repeatable", [b["geom"].wkb for b in q["buildings"]] == [b["geom"].wkb for b in r["buildings"]] and [t["geom"].wkb for t in q["trees"]] == [t["geom"].wkb for t in r["trees"]])

# the table of rules
tmp = tempfile.mkdtemp()
p = os.path.join(tmp, "rules.csv")
text = ("블록명,용도,건폐율(%),용적률(%),최고층수,세대수,평균공급면적(㎡),유형,근거\nB1,공동주택용지,25%,\"180\",20층,400,105,,신청서 12쪽\nb 4,상업용지,70,600,,,,,\n"
        ",업무용지,55,350,12,,,,조례\nB5x,,60,200,,,,,\nB9,학교,삼십,100,,,,공원,\nB8,,120,150,,,,이상한유형,\nB4,,70,500,,,,,\n")
for enc in ("utf-8-sig", "cp949"):
    with open(p, "w", encoding=enc) as f:
        f.write(text)
    rows, bad = fill.read_rules(p)
    ok("rows read", len(rows) == 6, len(rows))
    ok("problems named", sorted(b[1] for b in bad) == ["bad_number", "bad_type", "bcr_over", "double_row"], bad)
r, facts = run(LOTS, rows)
by = {c["lot"]: c for c in r["checks"]}
ok("row by block", by[1]["households"] == 400 and by[1]["bcr_max"] == 25 and by[1]["from"]["far"] == "table" and by[1]["units"] == 400, by[1])
ok("block names ignore spaces and case", by[4]["far_max"] == 600)
ok("row by land use", by[5]["far_max"] == 350 and by[5]["from"]["far"] == "table_use" and by[5]["floors"] <= 12)
ok("type from the table", by[9]["type"] == "park")
ok("unused rows named", facts["unused"] == ["B5x"], facts)
ok("missing values are marked as assumed", by[2]["assumed"] and not by[1]["assumed"] and 2 in facts["assumed"])

r, _ = run(LOTS, rows, by_lot={1: "park", 7: "blocks"}, by_use={"상업용지": {"bcr": 50, "typed": ("bcr",)}})
by = {c["lot"]: c for c in r["checks"]}
ok("one lot changed", by[1]["type"] == "park" and by[1]["buildings"] == 0 and by[7]["type"] == "blocks" and by[7]["far_max"] > 0)
r, _ = run(LOTS, by_use={"상업용지": {"bcr": 50, "typed": ("bcr",)}})
ok("typed value", {c["lot"]: c for c in r["checks"]}[4]["from"]["bcr"] == "typed")
r80, _ = run(LOTS, options={"share": .8})
ok("share", all(c["far"] <= .8 * c["far_max"] + .05 for c in r80["checks"]))

# a block drawn as two lots shares its households
two = [lot(1, "공동주택", box(0, 0, 200, 150), "A1"), lot(2, "공동주택", translate(box(0, 0, 100, 150), 300), "A1")]
rows = [{"line": 2, "block": "A1", "use": "", "source": "", "type": None, "bcr": 30, "far": 200, "floors": 25, "households": 300, "unit_area": 100}]
r, _ = run(two, rows)
ok("households are divided", sum(c["units"] for c in r["checks"]) <= 300 and r["checks"][0]["units"] > r["checks"][1]["units"] and "shared_households" in r["checks"][0]["notes"])

# too many households for the lot
rows[0].update(households=3000)
r, _ = run(two[:1], rows)
ok("too many households are reported", {"households_over_far"} <= set(r["checks"][0]["notes"]) and r["checks"][0]["units"] < 3000, r["checks"][0])

# land uses the plugin does not know
odd = [lot(1, "특별계획구역", box(0, 0, 90, 60), "Z1"), lot(2, "특별계획구역", translate(box(0, 0, 90, 60), 200), "Z2"), lot(3, "도로", translate(box(0, 0, 90, 60), 400), "Z3")]
r, _ = run(odd, [{"line": 2, "block": "Z1", "use": "", "source": "", "type": None, "bcr": 50, "far": 200, "floors": None, "households": None, "unit_area": None}])
ok("limits in the table are enough to build", r["checks"][0]["type"] == "blocks" and r["checks"][0]["far"] > 190)
ok("an unknown use is reported, a road is not", r["checks"][1]["notes"] == ["unknown_use"] and r["checks"][2]["notes"] == [])

# own buildings
a, _ = fill.attach(two[:1], (), by_lot={1: "own"})
r = fill.build(a, own=[{"geom": box(10, 10, 60, 30), "floors": 7, "storey": 3.0, "above": 0.0}, {"geom": box(900, 0, 910, 9), "floors": 2, "storey": 3.0, "above": 0.0}])
ok("own buildings", len(r["buildings"]) == 1 and r["checks"][0]["floors"] == 7)

ok("households of own buildings are named as not counted", "own_households" in r["checks"][0]["notes"] and fill.totals(r["checks"])["uncounted"] == 1)

# households below the plan are never silent
def homes_row(**kw):
    return [{"line": 2, "block": "A1", "use": "", "source": "", "type": None, "bcr": 25, "far": 200, "floors": 25, "households": None, "unit_area": 112, **kw}]


big = [lot(1, "공동주택", box(0, 0, 300, 250), "A1")]
for want, options, units in ((1050, None, 1048), (1048, None, 1048), (563, None, 560), (1000, {"share": .8}, 800)):
    c = run(big, homes_row(households=want), options)[0]["checks"][0]
    ok("fewer households are noted", c["units"] == units and ("fewer_households" in c["notes"]) == (units < want), (want, c["units"], c["notes"]))
c = run(big, homes_row())[0]["checks"][0]
ok("derived households carry no such note", c["from"]["households"] == "derived" and "fewer_households" not in c["notes"], c["notes"])

# a park with the name of the block takes no households
pair = [lot(1, "공동주택", box(0, 0, 300, 250), "A1"), lot(2, "근린공원", box(400, 0, 500, 100), "A1")]
c = run(pair, homes_row(households=1000))[0]["checks"]
ok("households stay with the homes", c[0]["units"] == 1000 and "shared_households" not in c[0]["notes"] and not c[1]["households"], c)

# doubtful numbers in the table
with open(p, "w", encoding="utf-8") as f:
    f.write("block_name,land_use,bcr_max,far_max,floors_max,households\nA1,,0.25,2.0,25,500\n,공동주택,25,200,25,500\nP1,,0,0,,\n")
rows, bad = fill.read_rules(p)
ok("ratios and households by land use are reported", [b[1] for b in bad] == ["as_ratio", "as_ratio", "use_households"] and rows[0]["bcr"] is None and rows[2]["bcr"] == 0, bad)

# files
fill.write_template(os.path.join(tmp, "t.csv"), LOTS)
t = open(os.path.join(tmp, "t.csv"), encoding="utf-8-sig").read().splitlines()
ok("empty table has the building lots only", len(t) == 1 + 11, len(t))
fill.save_checks(os.path.join(tmp, "c.csv"), q["checks"])
with open(os.path.join(tmp, "c.csv"), encoding="utf-8-sig") as f:
    t = f.read().splitlines()
ok("result table", "unit_area" in t[0].split(",") and len(t) == 1 + len(LOTS) + 1, t[0])

# many random lots
rnd = random.Random(3)
many = []
uses = ["공동주택용지", "상업용지", "업무용지", "근린생활시설용지", "단독주택용지", "산업시설용지", "학교", "공원", "Mixed use"]
for i in range(160):
    k = rnd.randint(3, 9)
    s = rnd.choice((15, 30, 60, 120, 200))
    pts = [(s * rnd.uniform(.4, 1.2) * math.cos(2 * math.pi * j / k), s * rnd.uniform(.4, 1.2) * math.sin(2 * math.pi * j / k)) for j in range(k)]
    g = Polygon(pts)
    if rnd.random() < .2:
        g = g.difference(Point(s * .1, 0).buffer(s * .25))
    many.append(lot(i, rnd.choice(uses), translate(g, 600 * (i % 13), 600 * (i // 13))))
t0 = time.time()
r, _ = run(many)
print("random lots", len(many), "buildings", len(r["buildings"]), "trees", len(r["trees"]), f"{time.time() - t0:.1f} s", fill.totals(r["checks"]))
worst = sorted((c["far"] / c["far_max"], c["use"], round(c["area"]), c["notes"]) for c in r["checks"] if c["type"] in ("blocks", "slabs"))
print("lowest", worst[:6], "median", worst[len(worst) // 2][0])
print("all passed:", count, "checks")
if len(sys.argv) > 1:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, axs = plt.subplots(3, 4, figsize=(20, 14))
    for ax, x in zip(axs.flat, [x for x in LOTS if x["id"] != 7]):
        for g in fill.polygons(fill.clean(x["geom"])):
            ax.fill(*g.exterior.xy, "#eee", ec="k")
        for t in (q["greens"] + q["paths"]):
            if t["lot"] == x["id"]:
                for g in fill.polygons(t["geom"]):
                    ax.fill(*g.exterior.xy, "#cdb" if t in q["greens"] else "#fff")
        for b in q["buildings"]:
            if b["lot"] == x["id"]:
                ax.fill(*b["geom"].exterior.xy, "w" if b["above"] == 0 else "#9ab", ec="k", lw=.7)
                ax.text(b["geom"].centroid.x, b["geom"].centroid.y, b["floors"], fontsize=6)
        ax.set_aspect("equal")
        ax.set_title(f"{x['id']}", fontsize=9)
    fig.savefig(sys.argv[1], dpi=60)
