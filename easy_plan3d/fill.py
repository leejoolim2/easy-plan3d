# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Joolim Lee
"""Fill the lots of a land use plan with buildings, from a table of rules.

For every lot: a fill type, the limits (coverage, floor area ratio, floors, households), and a simple arrangement of blocks
that comes as close to the limits as the shape of the lot allows. What does not fit is reported, never hidden.
The arrangements are illustrations, not a check against building law. No QGIS classes are used here, so this file can be tested alone.
"""
import csv
import math
import re
from collections import Counter, defaultdict

import numpy as np
from shapely import STRtree, force_2d, make_valid
from shapely.affinity import rotate
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import unary_union
from shapely.prepared import prep

try:
    from . import homes
except ImportError:       # tested alone
    import homes

SLABS, BLOCKS, SCHOOL, PARK, EMPTY, OWN = TYPES = ("slabs", "blocks", "school", "park", "empty", "own")
BUILT = (SLABS, BLOCKS, SCHOOL)
COLUMNS = ("block_name", "land_use", "bcr_max", "far_max", "floors_max", "households", "unit_area_m2", "fill_type", "source")
VALUES = ("bcr", "far", "floors", "households", "unit_area")
FROM_TABLE, FROM_USE, FROM_TYPED, FROM_DEFAULT, FROM_DERIVED = "table", "table_use", "typed", "default", "derived"
LIMIT = 80              # floors, when no limit is given
MAX_TREES = 9000
OPTIONS = {"share": 1.0, "setback": 3.0, "row_ratio": 1.0, "form": "auto", "depth": 11.5, "units_floor": 4, "end_gap": 10.0, "slab_storey": 3.0,
           "block_storey": 4.0, "podium": 3, "gap": 6.0, "trees": True, "roads": True, "seed": 7}

# First hit wins, so the more specific words come first. The numbers are assumptions to start from, not legal limits.
#        words                                                       type    bcr  far  floors  largest footprint of one block
PROFILES = (
    (("주상복합", "복합", "mixed"),                                BLOCKS, 60, 400, 35, 2600),
    (("근린생활", "근생", "neighbourhood", "neighborhood"),            BLOCKS, 60, 200, 5, 700),
    (("단독", "detached", "single"),                                   BLOCKS, 60, 150, 3, 160),
    (("공동주택", "아파트", "apt", "apartment", "연립", "residential", "housing"), SLABS, 30, 200, 25, 0),
    (("상업", "commercial", "retail"),                                 BLOCKS, 60, 500, 20, 2400),
    (("도시지원", "자족", "업무", "office", "business"),               BLOCKS, 60, 400, 15, 2600),
    (("산업", "industrial", "industry"),                               BLOCKS, 60, 250, 7, 4000),
    (("공원", "녹지", "park", "green"),                                PARK, 0, 0, 0, 0),
    (("유치원", "kindergarten"),                                       BLOCKS, 40, 100, 3, 1200),
    (("학교", "school"),                                               SCHOOL, 30, 100, 5, 1500),
    (("교육", "education"),                                            BLOCKS, 40, 150, 5, 1500),
    (("청사", "문화", "의료", "종교", "public", "medical", "religious", "cultur"), BLOCKS, 50, 250, 6, 1800),
)
PARKING = (("주차", "parking"), BLOCKS, 70, 280, 5, 2600)
# Uses that are known to carry no buildings. Any other use without a profile is unknown.
BARE = ("도로", "보행", "광장", "하천", "저류", "유수", "철도", "배수", "공급처리", "수도", "road", "street", "rail", "river", "water", "plaza", "square")


class PlanError(Exception):
    """The code selects the message shown in the window."""

    def __init__(self, code, detail=""):
        super().__init__(f"{code} {detail}".strip())
        self.code, self.detail = code, detail


class Cancelled(Exception):
    pass


# ---------------------------------------------------------------- the table of rules
def profile(use):
    """Starting values for a land use: (type, bcr, far, floors, largest block). Unknown uses, roads and water stay empty."""
    t = (use or "").lower()
    for words, *rest in (PARKING,) + PROFILES:
        if any(w in t for w in words):
            return tuple(rest)
    return EMPTY, 0, 0, 0, 0


HEADS = {"block_name": ("block_name", "block", "블록명", "블록", "가구번호", "획지명", "lot"), "land_use": ("land_use", "use", "용도", "용지", "용지구분", "토지이용"),
         "bcr_max": ("bcr_max", "bcr", "건폐율", "coverage"), "far_max": ("far_max", "far", "용적률", "용적율"),
         "floors_max": ("floors_max", "floors", "최고층수", "층수", "층수제한"), "households": ("households", "units", "세대수", "계획세대수"),
         "unit_area_m2": ("unit_area_m2", "unit_area", "평균공급면적", "공급면적", "세대당면적"), "fill_type": ("fill_type", "type", "유형", "채우기유형"),
         "source": ("source", "근거", "출처", "비고")}
TYPE_WORDS = {SLABS: ("slabs", "apartments", "homes", "판상형", "아파트", "판상형아파트"), BLOCKS: ("blocks", "podium", "tower", "저층부+타워", "저층부타워", "블록"),
              SCHOOL: ("school", "학교"), PARK: ("park", "공원", "녹지"), EMPTY: ("empty", "none", "비움", "없음"), OWN: ("own", "직접", "직접그림")}


def key(text):
    return re.sub(r"\s+", "", str(text if text is not None else "")).upper()


def _head(text):
    t = re.sub(r"\(.*?\)|[\s%_㎡·]", "", str(text)).lower()
    for col, names in HEADS.items():
        if any(t == re.sub(r"[\s_]", "", n) for n in names):
            return col
    return None


def value(text):
    """A number from "60", "60%", "1,200" or "25층". None when empty, PlanError when it is something else."""
    t = str(text if text is not None else "").strip()
    if t.lower() in ("", "-", "–", "nan", "null", "none"):
        return None
    m = re.fullmatch(r"([\d,]*\.?\d+)\s*(%|층|세대|㎡|m2|m²|F)?\s*(이하)?", t)
    if not m:
        raise PlanError("bad_number", t)
    v = float(m.group(1).replace(",", ""))
    return v if math.isfinite(v) else None


def read_rules(path):
    """Read the table. Returns (rows, problems); a problem is (line, code, text)."""
    raw = open(path, "rb").read()
    for enc in ("utf-8-sig", "cp949", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    first = text.split("\n", 1)[0]
    sep = max(",;\t", key=first.count)
    lines = list(csv.reader(text.splitlines(), delimiter=sep))
    if not lines:
        raise PlanError("empty_table", path)
    cols = [_head(h) for h in lines[0]]
    if "block_name" not in cols and "land_use" not in cols:
        raise PlanError("no_names", ", ".join(lines[0]))
    rows, bad, seen = [], [], {}
    for n, line in enumerate(lines[1:], 2):
        d = {c: v.strip() for c, v in zip(cols, line) if c}
        if not any(d.values()):
            continue
        r = {"line": n, "block": d.get("block_name", ""), "use": d.get("land_use", ""), "source": d.get("source", ""), "type": None}
        for name, col in zip(VALUES, ("bcr_max", "far_max", "floors_max", "households", "unit_area_m2")):
            r[name] = None
            try:
                r[name] = value(d.get(col))
            except PlanError as x:
                bad.append((n, "bad_number", f"{col}: {x.detail}"))
        if r["bcr"] is not None and r["bcr"] > 100:
            bad.append((n, "bcr_over", f"{r['bcr']:g}"))
            r["bcr"] = None
        for name, most in (("bcr", 1), ("far", 10)):
            if r[name] and r[name] <= most:         # 0.25 or 2.0 was meant as a ratio: as a percentage nothing could be built
                bad.append((n, "as_ratio", f"{name}_max {r[name]:g}"))
                r[name] = None
        if r["households"] and not r["block"]:
            bad.append((n, "use_households", f"{r['households']:g}"))
        t = re.sub(r"\s", "", d.get("fill_type", "")).lower()
        if t:
            r["type"] = next((k for k, w in TYPE_WORDS.items() if t in w), None)
            if r["type"] is None:
                bad.append((n, "bad_type", d["fill_type"]))
        k = ("b", key(r["block"])) if r["block"] else ("u", key(r["use"]))
        if k in seen and any(rows[seen[k]][v] != r[v] for v in VALUES + ("type",)):
            bad.append((n, "double_row", r["block"] or r["use"]))       # the first row counts
        elif k not in seen:
            seen[k] = len(rows)
            rows.append(r)
    return rows, bad


def write_template(path, lots, by_use=None):
    """A table with one row for every block that can be built on, for the user to complete. Starting values are not written in:
    a number in this table should come from a document."""
    seen = set()
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        for x in lots:
            k = (key(x["block"]), key(x["use"]) if not x["block"] else "")
            t = ((by_use or {}).get(x["use"]) or {}).get("type") or profile(x["use"])[0]
            if k in seen or t in (PARK, EMPTY):
                continue
            seen.add(k)
            w.writerow((x["block"], x["use"], "", "", "", "", "", "", ""))


def attach(lots, rows=(), by_use=None, by_lot=None):
    """Give every lot its values and remember where each one came from.

    by_use: {land use: {"type", "bcr", "far", "floors", "typed": names changed by the user}}. by_lot: {lot id: type}.
    Order: a choice for one lot, the row of its block, the row of its land use, the window, the starting values.
    Returns (lots, facts about the match).
    """
    blocks = {key(r["block"]): r for r in rows if r["block"]}
    uses = {key(r["use"]): r for r in rows if not r["block"] and r["use"]}
    hit, out = set(), []
    same = defaultdict(list)
    for x in lots:
        y = {**x, "from": {}, "source": "", "notes": []}
        row, tag = blocks.get(key(x["block"])) if x["block"] else None, FROM_TABLE
        if row is None:
            row, tag = uses.get(key(x["use"])), FROM_USE
        if row is not None:
            hit.add(id(row))
            y["source"] = row["source"]
        typ, bcr, far, floors, plate = profile(x["use"])
        base = {"type": typ, "bcr": bcr, "far": far, "floors": floors, "households": None, "unit_area": None}
        mine = (by_use or {}).get(x["use"]) or {}
        for k in ("type",) + VALUES:
            if row is not None and row[k] is not None:
                y[k], y["from"][k] = row[k], tag
            elif mine.get(k) is not None:
                y[k], y["from"][k] = mine[k], FROM_TYPED if k in mine.get("typed", ()) else FROM_DEFAULT
            else:
                y[k], y["from"][k] = base[k], FROM_DEFAULT
        if by_lot and x["id"] in by_lot:
            y["type"], y["from"]["type"] = by_lot[x["id"]], FROM_TYPED
        if y["type"] in BUILT and not (y["bcr"] and y["far"]):
            # A park or an unknown use was changed into a building lot: it needs limits to start from.
            d = profile("공동주택" if y["type"] == SLABS else "업무")
            for k, v in zip(("bcr", "far", "floors"), d[1:4]):
                if not y[k]:
                    y[k], y["from"][k] = v, FROM_DEFAULT
            plate = plate or d[4]
        if y["type"] == EMPTY and y["from"]["type"] == FROM_DEFAULT and not any(w in x["use"].lower() for w in BARE):
            if row is not None and row["bcr"] and row["far"]:
                y["type"] = BLOCKS              # the table gives limits, so something is to be built
            else:
                y["notes"].append("unknown_use")
        y["plate"] = plate or 2400
        if y["households"] and y["from"]["households"] == FROM_TABLE:
            same[key(x["block"])].append(y)
        if y["from"]["households"] == FROM_USE:
            y["households"], y["from"]["households"] = None, FROM_DEFAULT        # a number for a whole land use says nothing about one lot
        out.append(y)
    for ys in same.values():        # one block drawn as several lots: only the lots with homes share its households
        kinds = (SLABS, OWN) if any(y["type"] == SLABS for y in ys) else (BLOCKS, OWN)
        area = sum(y["geom"].area for y in ys if y["type"] in kinds)
        if len(ys) < 2 or area <= 0:
            continue
        for y in ys:
            if y["type"] not in kinds:
                y["households"], y["from"]["households"] = None, FROM_DEFAULT
            elif area > y["geom"].area * 1.0001:
                y["households"] *= y["geom"].area / area
                y["notes"].append("shared_households")
    build = [y for y in out if y["type"] in BUILT]
    ready = [y for y in build if y["from"]["bcr"] in (FROM_TABLE, FROM_USE) and y["from"]["far"] in (FROM_TABLE, FROM_USE)]
    return out, {"lots": len(out), "build": len(build), "from_table": len(ready), "assumed": [y["id"] for y in build if y not in ready],
                 "unused": [r["block"] or r["use"] for r in rows if id(r) not in hit]}


# ---------------------------------------------------------------- shapes
def polygons(g, least=0.0):
    if g is None or g.is_empty:
        return []
    if g.geom_type == "Polygon":
        return [g] if g.area > least else []
    return [q for h in getattr(g, "geoms", ()) for q in polygons(h, least)]


def clean(g):
    g = force_2d(g)
    if not g.is_valid:
        g = make_valid(g)
    p = polygons(g)
    return unary_union(p) if p else Polygon()


def big(g):
    p = polygons(g)
    return max(p, key=lambda q: q.area) if p else Polygon()


def inset(p, d):
    """p pulled in by d with sharp corners. In narrow, bent shapes the sharp corners alone could come out on the other side."""
    if d <= 0:
        return p
    return p.buffer(-d, join_style="mitre").intersection(p.buffer(-d * .999))


def axis(p):
    """Direction of the longer side of the tightest box, in degrees from east, -90 to 90."""
    c = list(p.minimum_rotated_rectangle.exterior.coords) if p.area > 0 else [(0, 0), (1, 0), (1, 1)]
    a, b, d = c[:3]
    u, v = (b[0] - a[0], b[1] - a[1]), (d[0] - b[0], d[1] - b[1])
    x, y = u if math.hypot(*u) >= math.hypot(*v) else v
    t = math.degrees(math.atan2(y, x))
    return (t + 90) % 180 - 90


def cut(p, area, deg):
    """Divide p by a line across the direction deg. Returns (first part with the given area, rest).

    The line is turned, not the shape: turning a shape to and fro moves its corners a little, and the parts no longer fit together.
    """
    if p.area <= area * 1.0005:
        return p, Polygon()
    t = math.radians(deg)
    ux, uy = math.cos(t), math.sin(t)
    c = p.centroid
    at = [(x - c.x) * ux + (y - c.y) * uy for q in polygons(p) for x, y in q.exterior.coords]
    lo, hi = min(at), max(at)
    w = 2 * (p.bounds[2] - p.bounds[0] + p.bounds[3] - p.bounds[1]) + 1

    def half(s):
        x, y = c.x + ux * s, c.y + uy * s
        return Polygon([(x - uy * w, y + ux * w), (x + uy * w, y - ux * w), (x + uy * w - ux * w, y - ux * w - uy * w), (x - uy * w - ux * w, y + ux * w - uy * w)])

    for _ in range(32):
        m = (lo + hi) / 2
        lo, hi = (m, hi) if p.intersection(half(m)).area < area else (lo, m)
    h = half(lo)
    return clean(p.intersection(h)), clean(p.difference(h))


def cells(p, n):
    """Divide p into n parts of about the same size, always across the longer side."""
    if n <= 1 or p.is_empty:
        return [p] if not p.is_empty else []
    k = n // 2
    a, b = cut(p, p.area * k / n, axis(p))
    return cells(a, k) + cells(b, n - k)


def shrink(parts, target, least):
    """Pull all parts in by the same distance, at least "least", until their area is down to target."""
    def at(d):
        return [big(inset(q, d)) for q in parts]

    got = at(least)
    if sum(q.area for q in got) <= target:
        return [q for q in got if q.area > 1]
    lo, hi = least, 200.0
    for _ in range(32):
        m = (lo + hi) / 2
        lo, hi = (m, hi) if sum(q.area for q in at(m)) > target else (lo, m)
    return [q for q in at(hi) if q.area > 1]


# ---------------------------------------------------------------- fill types
def blocks(lot, o):
    """Podiums up to the coverage limit, towers with the floor area that is left."""
    g, out, notes = lot["geom"], [], []
    area, foot = g.area, g.area * lot["bcr"] / 100
    gfa, top = area * lot["far"] / 100 * o["share"], int(lot["floors"] or LIMIT)
    if foot <= 0 or gfa <= 0:
        return out, ["no_limits"]
    parts = polygons(inset(g, o["setback"]), 20)
    if not parts:
        return out, ["no_room"]
    low = min(o["podium"], top)
    flat = gfa / foot <= low + 1 or top <= low
    if flat:
        low = min(top, max(1, math.ceil(gfa / foot - 1e-9)))
        foot = min(foot, gfa / low)
    room = sum(q.area for q in parts)
    small = lot["plate"] < 400
    gap = min(o["gap"], 3.0) if small else o["gap"]
    pieces = []
    for q in parts:
        n = max(1, min(300, round(foot * q.area / room / lot["plate"])))
        pieces += [c for c in cells(q, n) if not c.is_empty] if n > 1 else [q]
    base = shrink(pieces, foot, gap / 2 if len(pieces) > 1 else 0.0)
    base = [q for q in base if q.area >= 25]
    if not base:
        return out, ["no_room"]
    got = sum(q.area for q in base)
    if flat:
        for i, q in enumerate(base, 1):
            out.append({"kind": "block", "n": i, "geom": q, "floors": low, "storey": o["block_storey"], "above": 0.0, "units": 0})
        return out, notes
    left = gfa - low * got
    for i, q in enumerate(base, 1):
        out.append({"kind": "podium", "n": i, "geom": q, "floors": low, "storey": o["block_storey"], "above": 0.0, "units": 0})
        share, inner = left * q.area / got, big(inset(q, 1.5))
        if share < 60 or inner.area < 60:
            continue
        plate = min(max(.45 * q.area, 350.0), 1600.0, inner.area)
        n = max(1, math.ceil(share / plate - 1e-9))
        if n > top - low:
            n = top - low
        plate = min(share / n, inner.area)
        t = big(cut(inner, plate, axis(inner) + (180 if i % 2 else 0))[0])
        if t.area > 30:
            out.append({"kind": "tower", "n": i, "geom": t, "floors": n, "storey": o["block_storey"], "above": low * o["block_storey"], "units": 0})
    if lot["households"]:
        tower = sum(b["geom"].area * b["floors"] for b in out if b["kind"] == "tower")
        lot["units_possible"] = int(tower / (lot["unit_area"] or 110.0))
    return out, notes


def slabs(lot, o):
    """An apartment estate: slabs or angled buildings facing about south, spread over the lot with a distance that follows their height."""
    g, notes = lot["geom"], []
    unit, k, depth, storey = lot["unit_area"] or 110.0, o["units_floor"], o["depth"], o["slab_storey"]
    plate = unit * k
    limit, top = g.area * lot["far"] / 100, int(lot["floors"] or LIMIT)
    if lot["far"] <= 0 or lot["bcr"] <= 0:
        return [], ["no_limits"]
    by_far = int(limit / plate + 1e-6)
    if lot["households"]:
        want = int(lot["households"] * o["share"] / k + 1e-6)
        if want > by_far:
            notes.append("households_over_far")
        total = min(want, by_far)
    else:
        total = int(limit * o["share"] / plate + 1e-6)
        lot["households"], lot["from"]["households"] = float(int(limit / unit)), FROM_DERIVED
    most = min(int(g.area * lot["bcr"] / 100 / plate + 1e-6), 150)
    if total < 1 or most < 1:
        return [], notes + ["no_room"]
    kind = {"slab": homes.SLAB, "angled": homes.ANGLED}.get(o["form"])
    a = (axis(g) + 45) % 90 - 45
    angles = list(dict.fromkeys((round(max(-30.0, min(30.0, a)), 1), 0.0)))

    def high(n):
        return min(top, math.ceil(total / n) + (2 if n > 2 else 0))

    def attempt(n, ratio, floors=None):
        f = floors or high(n)
        for edge in (max(8.0, 2 * o["setback"]), max(.01, o["setback"])):
            region = inset(g, edge)
            if region.is_empty:
                continue
            got, held = homes.arrange(g, region, angles, n, f * storey, plate, depth, ratio, o["end_gap"], f, kind)
            if got:
                return got, held
        return None, held if not region.is_empty else 0

    n0 = max(1, math.ceil(total / top))
    ratios = [o["row_ratio"]] + [r / 20 for r in range(19, 9, -1) if r / 20 < o["row_ratio"] - .01]
    got = None
    for ratio in ratios:
        for n in dict.fromkeys((n0, n0 + 1, round(n0 * 1.25))):
            if n <= most and n <= total:
                got, _ = attempt(n, ratio)
                if got:
                    break
        if got:
            break
    if not got:
        best = (0, 0, None)
        for f in sorted({top, round(top * .8), round(top * .6), round(top * .4), 5, 3, 1} & set(range(1, top + 1)), reverse=True):
            n = min(attempt(10 ** 6, ratios[-1], f)[1], most, total)
            while n > 0 and min(n * f, total) > best[0]:
                got, held = attempt(n, ratios[-1], f)
                if got:
                    best = (min(n * f, total), f, got)
                    break
                n = min(n - 1, held)
        if best[2] is None:
            return [], notes + ["no_room"]
        notes.append("not_all_fit")
        total, cap, got = best
    placed, angle = got
    n = len(placed)
    cap = high(n) if "not_all_fit" not in notes else cap
    t = math.radians(angle)
    placed.sort(key=lambda s: s[0].centroid.x * math.sin(t) - s[0].centroid.y * math.cos(t))        # north first
    mean = total / n
    floors = [max(1, min(cap, round(mean + (2 - 4 * i / (n - 1) if n > 2 else 0)))) for i in range(n)]
    i = 0
    while sum(floors) != total:
        s = 1 if sum(floors) < total else -1
        if 1 <= floors[i % n] + s <= cap:
            floors[i % n] += s
        i += 1
    out = [{"kind": "slab", "form": form, "n": j, "geom": q, "floors": f, "storey": storey, "above": 0.0, "units": f * k}
           for j, ((q, form), f) in enumerate(zip(placed, floors), 1)]
    gap, share = homes.spacing(out, plate, depth, angle)
    lot["row_gap"], lot["gap_ratio"] = (round(gap, 1), round(share, 2)) if gap is not None else (None, None)
    if share is not None and share < o["row_ratio"] - .01:
        notes.append("rows_closer")
    return out, notes


def school(lot, o):
    """Classroom wings along the north side, the sports field in the sun south of them. The limits are not filled up: a school needs its yard."""
    g = lot["geom"]
    top = min(5, int(lot["floors"] or 5))
    if lot["bcr"] <= 0 or lot["far"] <= 0:
        return [], ["no_limits"]
    region = big(inset(g, max(5.0, o["setback"])))
    a = (axis(g) + 45) % 90 - 45
    d = a if abs(a) <= 30 else 0.0
    q = rotate(region, -d, origin=(0, 0))
    if q.is_empty:
        return [], ["no_room"]
    x0, y0, x1, y1 = q.bounds
    deep, court, tall = 13.0, 20.0, y1 - y0
    foot = g.area * min(lot["bcr"], 18.0) / 100
    foot = min(foot, g.area * lot["far"] * o["share"] / 100 / top)
    wings, y, floor = [], y1 - deep, y0 + .48 * tall             # nothing south of this line
    while y >= floor and foot > 150 and len(wings) < 4:
        strip = box(x0 - 1, y, x1 + 1, y + deep)
        taken = sorted(h.bounds[::2] for h in polygons(strip.difference(q), 1e-6))
        end, free = x0 - 1, []
        for u, v in taken + [(x1 + 1, x1 + 1)]:
            if u > end:
                free.append((end, u))
            end = max(end, v)
        u, v = max(free, key=lambda s: s[1] - s[0], default=(0, 0))
        long = min(v - u, 95.0, foot / deep)
        if v - u < min(45.0, .55 * (x1 - x0)) or long < 14:
            y -= 3
            continue
        m = (u + v) / 2 if not wings else min(max((wings[0].bounds[0] + long / 2), u + long / 2), v - long / 2)
        wings.append(box(m - long / 2, y, m + long / 2, y + deep))
        foot -= long * deep
        y -= deep + court
    if not wings:
        return [], ["no_room"]
    if len(wings) > 1:                                          # a lower link between the wings, with the hall
        u, v = max(w.bounds[0] for w in wings[:2]), min(w.bounds[2] for w in wings[:2])
        link = 12 * (wings[0].bounds[1] - wings[1].bounds[3])
        used = sum(w.area for w in wings)
        if v - u > 14 and used + link <= g.area * lot["bcr"] / 100 and used * top + link * min(2, top) <= g.area * lot["far"] * o["share"] / 100:
            wings.append(box(u, wings[1].bounds[3], u + 12, wings[0].bounds[1]))
    south = min(w.bounds[1] for w in wings) - 8
    ground = q.intersection(box(x0 - 1, y0 - 1, x1 + 1, south))
    out = [{"kind": "school", "n": i, "geom": rotate(w, d, origin=(0, 0)), "floors": top if i <= 4 and w.bounds[3] - w.bounds[1] < 13.1 and w.bounds[2] - w.bounds[0] > 12.1 else min(2, top),
            "storey": 3.6, "above": 0.0, "units": 0} for i, w in enumerate(wings, 1)]
    # the largest field in proportion, found on a coarse grid
    best = None
    ok = prep(ground)
    for wide in np.arange(100, 24, -4.0):
        for ratio in (.62, .5, .8, 1.0, 1.5):
            high = wide * ratio
            if best and wide * high <= best[0]:
                continue
            for x in np.arange(x0, x1 - wide + .1, 4):
                for y in np.arange(south - high, y0 - .1, -4):
                    if ok.contains(box(x, y, x + wide, y + high)):
                        best = (wide * high, (x, y, x + wide, y + high))
                        break
                if best and best[0] >= wide * high:
                    break
    if best is None or best[0] < 800:
        return out, ["no_yard"]
    b = box(*best[1])
    r = .42 * min(b.bounds[2] - b.bounds[0], b.bounds[3] - b.bounds[1])
    track = b.buffer(-r).buffer(r)
    lot["yard"] = [("yard", rotate(b, d, origin=(0, 0)).difference(rotate(track, d, origin=(0, 0)))), ("track", rotate(track.difference(track.buffer(-5)), d, origin=(0, 0))),
                   ("field", rotate(track.buffer(-5), d, origin=(0, 0)))]
    return out, ["school_yard"]


def roads(lots, reach=26.0):
    """The strips between the lots, up to twice the reach wide, and the lots that are roads themselves. A drawing aid: nobody measured these roads."""
    shapes = [clean(x["geom"]) for x in lots]
    whole = unary_union([s for s in shapes if not s.is_empty])
    if whole.is_empty:
        return Polygon()
    gaps = whole.buffer(reach).buffer(-reach).difference(whole)
    own = unary_union([s.buffer(reach).buffer(-reach).difference(s.buffer(.5)) for s in shapes if not s.is_empty])   # bays of a single lot are not roads
    gaps = unary_union(polygons(gaps.difference(own).buffer(-1.2).buffer(1.2).intersection(gaps), 60))
    joined = unary_union([whole, gaps]).buffer(1.5).buffer(-1.5)
    holes = [Polygon(h) for p in polygons(joined) for h in p.interiors]         # crossings
    gaps = unary_union([gaps] + [h.buffer(2).difference(whole) for h in holes if h.area < 4000])
    drawn = [s for s, x in zip(shapes, lots) if x["type"] == EMPTY and any(w in x["use"].lower() for w in ("도로", "보행", "road", "street"))]
    return clean(unary_union([gaps] + drawn))


def scatter(area, step, rng, most):
    """Trees on a loose grid: denser and thinner patches, never evenly spaced."""
    out = []
    if area.is_empty or area.area < 4:
        return out
    ok = prep(area)
    x0, y0, x1, y1 = area.bounds
    for x in np.arange(x0, x1, step):
        for y in np.arange(y0, y1, step):
            u, v, w, z = rng.random(4)
            px, py = x + u * step, y + v * step
            dense = .5 + .25 * (math.sin(px / 19 + math.sin(py / 27) * 1.7) + math.sin(py / 16 + math.cos(px / 23) * 1.9))
            if w < .25 + .75 * dense and ok.contains(Point(px, py)):
                r = 1.6 + 1.5 * z
                a = [u * .78 + i * math.pi / 4 for i in range(8)]
                # a wide body and a narrower top read as a crown, one prism reads as a post
                out.append({"geom": Polygon([(px + r * math.cos(t), py + r * math.sin(t)) for t in a]), "height": round(1.55 * r, 1),
                            "cap": Polygon([(px + .62 * r * math.cos(t), py + .62 * r * math.sin(t)) for t in a]), "top": round(2.3 * r, 1)})
                if len(out) >= most:
                    return out
    return out


def paths(p):
    """Two winding paths through a larger park."""
    if p.area < 3000:
        return Polygon()
    c, t = p.representative_point(), math.radians(axis(p))
    ux, uy = math.cos(t), math.sin(t)
    s = np.arange(-900, 901, 6.0)
    a = LineString([(c.x + ux * v - uy * math.sin(v / 28) * 12, c.y + uy * v + ux * math.sin(v / 28) * 12) for v in s])
    b = LineString([(c.x - uy * v + ux * math.sin(v / 20) * 8, c.y + ux * v + uy * math.sin(v / 20) * 8) for v in s])
    return unary_union([a.buffer(1.6), b.buffer(1.3)]).intersection(p)


# ---------------------------------------------------------------- the whole plan
def build(lots, options=None, own=(), feedback=None):
    """lots: from attach(). own: dicts with geom, floors, storey, above (and units, kind, lot) used for lots of type "own".

    Returns {"buildings", "greens", "paths", "trees", "checks"}.
    """
    o = {**OPTIONS, **(options or {})}
    rng = np.random.default_rng(o["seed"])
    out = {"buildings": [], "greens": [], "paths": [], "trees": [], "checks": [], "yards": [], "roads": roads(lots) if o["roads"] else Polygon()}
    tree = STRtree([b["geom"] for b in own]) if own else None
    for i, x in enumerate(lots):
        if feedback:
            if feedback.isCanceled():
                raise Cancelled()
            feedback.setProgress(100 * i / len(lots))
        lot = {**x, "geom": clean(x["geom"]), "from": dict(x["from"])}
        g, kind = lot["geom"], lot["type"]
        found, notes = [], list(lot.get("notes", ()))
        if g.is_empty:
            notes.append("no_shape")
        elif kind in BUILT:
            try:
                found, more = {SLABS: slabs, BLOCKS: blocks, SCHOOL: school}[kind](lot, o)
                notes += more
            except Exception as err:        # one strange shape must not stop the other lots, but it has to be seen
                notes.append("failed")
                lot["error"] = f"{type(err).__name__}: {err}"
        elif kind == OWN:
            for k in sorted(tree.query(g)) if tree else ():
                b = own[k]
                if g.contains(b["geom"].representative_point()):
                    found.append({"kind": "own", "units": 0, **b, "n": len(found) + 1})
            if not found:
                notes.append("no_own")
            elif lot["households"] or profile(lot["use"])[0] == SLABS:
                notes.append("own_households")
        label = lot["block"] or f"#{lot['id']}"
        for b in found:
            b.update(lot=lot["id"], name=f"{label}-{b['n']}" + {"podium": " P", "tower": " T"}.get(b["kind"], ""))
        out["buildings"] += found
        out["yards"] += [{"lot": lot["id"], "part": k, "geom": q} for k, q in lot.get("yard", ()) if not q.is_empty]
        free = MAX_TREES - len(out["trees"])
        if kind == PARK and not g.is_empty:
            way = paths(g)
            out["greens"].append({"lot": lot["id"], "geom": g.difference(way) if not way.is_empty else g})
            if not way.is_empty:
                out["paths"].append({"lot": lot["id"], "geom": way})
            if o["trees"] and free > 0:
                out["trees"] += scatter(g.buffer(-2.5).difference(way.buffer(2.5)), 7.0, rng, free)
        elif found and o["trees"] and free > 0:
            built = unary_union([b["geom"] for b in found] + [q for _, q in lot.get("yard", ())]).buffer(4)
            out["trees"] += scatter(g.buffer(-2.8).difference(built), 9.0, rng, free)
        out["checks"].append(check(lot, found, notes, o))
    if len(out["trees"]) >= MAX_TREES:
        out["trees_cut"] = True
    if feedback:
        feedback.setProgress(100)
    return out


def check(lot, found, notes, o):
    """One row of the result table, measured again from the shapes that were made."""
    a = lot["geom"].area
    ground = [b["geom"] for b in found if b["above"] <= 0]
    foot = unary_union(ground).area if ground else 0.0
    gfa = sum(b["geom"].area * b["floors"] for b in found)
    units = sum(b.get("units") or 0 for b in found)
    if lot.get("units_possible") is not None:
        units = min(int(lot["households"]), lot["units_possible"])
    levels = [b["floors"] + (max((p["floors"] for p in found if p["kind"] == "podium" and p["n"] == b["n"]), default=0) if b["kind"] == "tower" else 0)
              for b in found]
    r = {"lot": lot["id"], "block": lot["block"], "use": lot["use"], "type": lot["type"], "area": a, "buildings": len(ground), "footprint": foot, "gfa": gfa,
         "bcr": 100 * foot / a if a else 0.0, "far": 100 * gfa / a if a else 0.0, "floors": max(levels, default=0),
         "height": max((b["above"] + b["floors"] * b["storey"] for b in found), default=0.0), "units": units, "bcr_max": lot["bcr"], "far_max": lot["far"],
         "floors_max": lot["floors"], "households": lot["households"], "from": lot["from"], "source": lot["source"], "error": lot.get("error", ""),
         "row_gap": lot.get("row_gap"), "gap_ratio": lot.get("gap_ratio"), "gap_want": o["row_ratio"] if lot["type"] == SLABS else None,
         "unit_area": (lot["unit_area"] or 110.0) if lot["type"] == SLABS or lot["type"] == BLOCKS and lot["households"] else None}
    if lot["type"] in BUILT + (OWN,) and found:
        if lot["bcr"] and r["bcr"] > lot["bcr"] + .05:
            notes.append("over_bcr")
        if lot["far"] and r["far"] > lot["far"] + .05:
            notes.append("over_far")
        if lot["floors"] and r["floors"] > lot["floors"]:
            notes.append("over_floors")
    if lot["type"] in BUILT and found:
        far = r["far"] / (lot["far"] * o["share"])
        if lot["type"] == BLOCKS and far < .97 or lot["type"] == SLABS and lot["from"]["households"] == FROM_DERIVED and far < .9 and "not_all_fit" not in notes:
            notes.append("below_far")
        if lot["households"] and units < int(lot["households"] + 1e-6):
            if lot["type"] == BLOCKS:
                notes.append("below_households")
            elif lot["type"] == SLABS and lot["from"]["households"] != FROM_DERIVED and not {"not_all_fit", "households_over_far"} & set(notes):
                notes.append("fewer_households")        # whole floors only, or a share below 100 %
    r["notes"] = list(dict.fromkeys(notes))
    r["assumed"] = lot["type"] in BUILT and any(lot["from"][k] == FROM_DEFAULT for k in ("bcr", "far"))
    return r


def faults(result, lots):
    """An independent look at the shapes: buildings outside their lot, and buildings on the ground that overlap."""
    area = {x["id"]: clean(x["geom"]) for x in lots}
    out = [("outside", b["name"]) for b in result["buildings"] if b["kind"] != "own" and b["geom"].difference(area[b["lot"]].buffer(.01)).area > .01]
    low = [b for b in result["buildings"] if b["above"] <= 0]
    tree = STRtree([b["geom"] for b in low]) if low else None
    for i, b in enumerate(low):
        out += [("overlap", f"{b['name']} / {low[k]['name']}") for k in tree.query(b["geom"]) if k > i and low[k]["geom"].intersection(b["geom"]).area > .01]
    pod = {(b["lot"], b["n"]): b["geom"] for b in result["buildings"] if b["kind"] == "podium"}
    out += [("off_podium", b["name"]) for b in result["buildings"] if b["kind"] == "tower" and b["geom"].difference(pod[b["lot"], b["n"]].buffer(.01)).area > .01]
    return out


def totals(checks):
    c = Counter(r["type"] for r in checks)
    return {"lots": len(checks), "types": dict(c), "buildings": sum(r["buildings"] for r in checks), "gfa": sum(r["gfa"] for r in checks),
            "units": sum(r["units"] for r in checks), "assumed": sum(r["assumed"] for r in checks), "noted": sum(bool(r["notes"]) for r in checks),
            "uncounted": sum("own_households" in r["notes"] for r in checks)}


def save_checks(path, checks, say=lambda code: code):
    """The result table with the origin of every limit."""
    cols = ("lot", "block", "use", "type", "area", "buildings", "bcr", "bcr_max", "far", "far_max", "floors", "floors_max", "units", "households", "footprint",
            "gfa", "height", "row_gap", "gap_ratio")
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow([say(c) for c in cols] + [say(c) for c in ("bcr_from", "far_from", "floors_from", "households_from", "unit_area", "unit_area_from", "source", "notes")])
        for r in checks:
            w.writerow([say(r[c]) if c == "type" else "" if c == "units" and "own_households" in r["notes"] else round(r[c], 1) if isinstance(r[c], float) else r[c] for c in cols] +
                       [say(r["from"][k]) if r[k + "_max" if k != "households" else k] else "" for k in ("bcr", "far", "floors", "households")] +
                       ([round(r["unit_area"], 1), say(r["from"]["unit_area"])] if r["unit_area"] else ["", ""]) +
                       [r["source"], "; ".join(say(n) for n in r["notes"]) + (f" ({r['error']})" if r["error"] else "")])
        w.writerow([say("disclaimer")])
