# SPDX-License-Identifier: GPL-2.0-or-later
# Copyright (C) 2026 Joolim Lee
"""Where to put the buildings of an apartment estate.

The rules follow what was measured on 790 estates with 8,179 buildings in ten Korean new towns (OpenStreetMap, December 2026):
- up to about 15 floors 83 % of the buildings are slabs, at 20 to 25 floors 41 %, above 30 floors 5 %. The others are mostly angled, open to the north;
- the distance to the next building in front is 1.0 times its height (median), .9 at 25 to 30 floors and .8 at 30 to 40 floors;
- buildings are spread over the whole estate, about two per hectare, 12 m from its edge, and follow its direction as long as they face about south.
Distances are measured straight out from the walls with the living rooms. No QGIS classes are used here.
"""
import math

import numpy as np
import shapely
from shapely.affinity import rotate, translate
from shapely.geometry import MultiPoint, Polygon, box

STEP = 3.0              # metres; every position is a cell of this grid
SLAB, ANGLED = "slab", "angled"
LEAST = .5              # rows are never put closer than this share of the height
SHARES = ((18, 1.0), (22, .5), (26, .3), (31, .15), (999, 0.0))      # up to this many floors: share of slabs


def form(kind, plate, depth):
    """(footprint around (0, 0), [strip in front of each main wall for one metre of distance]). South is down."""
    if kind == SLAB:
        w = plate / depth
        return box(-w / 2, -depth / 2, w / 2, depth / 2), [((-.45 * w, -depth / 2), (.45 * w, -depth / 2), (0.0, -1.0))]
    # two equal wings at a right angle: area = 2 w d - d²
    w = (plate + depth * depth) / (2 * depth)
    a = Polygon([(0, 0), (w, 0), (w, depth), (depth, depth), (depth, w), (0, w)])
    c = a.centroid
    a = rotate(translate(a, -c.x, -c.y), 45, origin=(0, 0))         # the corner points south, the wings open to the north
    p = list(a.exterior.coords)
    s = min(p, key=lambda q: q[1])
    e, v = max(p, key=lambda q: (round(q[0], 6), -q[1])), min(p, key=lambda q: (round(q[0], 6), q[1]))
    r = math.sqrt(.5)

    def part(q):
        return (s[0] + .08 * (q[0] - s[0]), s[1] + .08 * (q[1] - s[1])), (s[0] + .95 * (q[0] - s[0]), s[1] + .95 * (q[1] - s[1]))

    return a, [(*part(e), (r, -r)), (*part(v), (-r, -r))]


def strips(walls, reach):
    return [Polygon([a, b, (b[0] + n[0] * reach, b[1] + n[1] * reach), (a[0] + n[0] * reach, a[1] + n[1] * reach)]) for a, b, n in walls]


class Rules:
    """Which differences in position two buildings may have: a table for every pair of forms."""

    def __init__(self, forms, reach, side):
        self.forms, self.reach, self.side = forms, reach, side
        size = max(max(map(abs, f.bounds)) for f, _ in forms.values())
        self.n = int(math.ceil((reach + 2 * size + side) / STEP)) + 1
        self.table = {}

    def get(self, a, b):
        if (a, b) not in self.table:
            (fa, wa), (fb, wb) = self.forms[a], self.forms[b]
            k = np.arange(-self.n, self.n + 1) * STEP
            dx, dy = np.meshgrid(k, k)
            d = np.stack([dx.ravel(), dy.ravel()], 1)

            def meets(shape, other, sign):
                """Whether other, moved by sign * d, touches shape. Both are convex, so the sum of the two shapes tells."""
                q = np.array([(x - u, y - v) for x, y in shape.exterior.coords for u, v in other.exterior.coords])
                hull = MultiPoint(q).convex_hull
                shapely.prepare(hull)
                return shapely.intersects_xy(hull, sign * d[:, 0], sign * d[:, 1])

            def pieces(f):
                h = f.convex_hull
                if h.area < f.area * 1.01:
                    return [f]
                return [q for q in shapely.get_parts(shapely.constrained_delaunay_triangles(f))] if hasattr(shapely, "constrained_delaunay_triangles") else [
                    t for t in shapely.get_parts(shapely.delaunay_triangles(f)) if f.contains(t.representative_point())]

            bad = np.zeros(len(d), bool)
            near = [big_hull(p, self.side) for p in pieces(fa)]
            for p in near:
                for q in pieces(fb):
                    bad |= meets(p, q, 1)
            for s in strips(wa, self.reach):
                for q in pieces(fb):
                    bad |= meets(s, q, 1)
            for s in strips(wb, self.reach):
                for q in pieces(fa):
                    bad |= meets(s, q, -1)
            self.table[a, b] = ~bad.reshape(dx.shape)
        return self.table[a, b]

    def ok(self, a, p, b, q):
        dx, dy = q[0] - p[0], q[1] - p[1]
        return abs(dx) > self.n or abs(dy) > self.n or self.get(a, b)[dy + self.n, dx + self.n]


def big_hull(p, d):
    return p.buffer(d, join_style="mitre")


class Site:
    """The lot, turned so that the buildings face straight down."""

    def __init__(self, lot, region, forms, angle):
        self.angle = angle
        self.region, self.lot = rotate(region, -angle, origin=(0, 0)), rotate(lot, -angle, origin=(0, 0))
        x0, y0, x1, y1 = self.region.bounds
        self.x0, self.y0 = x0, y0
        nx, ny = int((x1 - x0) / STEP) + 1, int((y1 - y0) / STEP) + 1
        gx, gy = np.meshgrid(x0 + STEP * np.arange(nx), y0 + STEP * np.arange(ny))
        shapely.prepare(self.region)
        self.free = {}
        for k, (f, _) in forms.items():
            c = np.array(f.exterior.coords)
            all_in = shapely.contains(self.region, shapely.polygons(c[None, :, :] + np.stack([gx.ravel(), gy.ravel()], 1)[:, None, :]))
            self.free[k] = all_in.reshape(gx.shape)
        u = max(4.0, math.sqrt(self.lot.area / 500))
        a, b = np.meshgrid(np.arange(*self.lot.bounds[::2], u), np.arange(*self.lot.bounds[1::2], u))
        keep = shapely.contains_xy(self.lot, a.ravel(), b.ravel())
        self.sample = np.stack([(a.ravel()[keep] - x0) / STEP, (b.ravel()[keep] - y0) / STEP], 1)

    def far(self, pts):
        """How badly the buildings are spread: mean square distance of the ground to the nearest one."""
        d = self.sample[:, None, :] - np.asarray(pts, float)[None, :, :]
        return float((d ** 2).sum(2).min(1).mean())

    def can(self, k, p):
        f = self.free[k]
        return 0 <= p[1] < f.shape[0] and 0 <= p[0] < f.shape[1] and f[p[1], p[0]]


def lattices(site, rules, k, n):
    """Regular rows, straight or staggered, that hold n buildings: [(spread, points)], best first."""
    free, m = site.free[k], rules.n
    ny, nx = free.shape
    if not free.any():
        return []
    allowed = rules.get(k, k)

    def fine(dx, dy):
        return abs(dx) > m or abs(dy) > m or (allowed[dy + m, dx + m] and allowed[-dy + m, -dx + m])

    w = max(nx, ny)
    across = [d for d in range(3, min(m, w) + 1) if fine(d, 0)]
    across = across[:1] + across[2::3] + [w + m]
    found = []
    for px in across:
        for shift in (0, px // 2, px // 3):
            down = [d for d in range(3, min(m, ny) + 1) if all(fine(shift + i * px, d) for i in range(-3, 3))]
            for py in dict.fromkeys(down[:1] + down[2:14:3] + [ny + m]):
                for oy in range(0, min(py, ny), 3):
                    rows = np.arange(oy, ny, py)
                    for ox in range(0, min(px, nx), 3):
                        pts = [(x, y) for i, y in enumerate(rows) for x in range((ox + i * shift) % px, nx, px) if free[y, x]]
                        if len(pts) >= n:
                            found.append((len(pts), pts))
    if not found:
        return []

    def apart(pts):
        """Only neighbours were looked at so far."""
        p = np.array(pts)
        d = p[None, :, :] - p[:, None, :]
        i = np.triu_indices(len(p), 1)
        dx, dy = d[..., 0][i], d[..., 1][i]
        near = (abs(dx) <= m) & (abs(dy) <= m)
        return bool(allowed[dy[near] + m, dx[near] + m].all())

    found.sort(key=lambda t: t[0])
    pick = [f for f in found[:: max(1, len(found) // 240)] if apart(f[1])][:60]
    out = []
    for _, pts in pick:
        pts = list(pts)
        while len(pts) > n:             # leave out the one that is missed least
            if len(pts) > n + 12:
                pts.pop(len(pts) // 2)
                continue
            i = min(range(len(pts)), key=lambda i: site.far(pts[:i] + pts[i + 1:]))
            pts.pop(i)
        out.append((site.far(pts), pts))
    out.sort(key=lambda t: t[0])
    return out


def settle(site, rules, kinds, pts, free_moves):
    """Move buildings a little at a time to where the estate is emptiest. Slabs only slide along their row."""
    pts, now = [tuple(map(int, p)) for p in pts], site.far(pts)
    for size in (6, 3, 1):
        for _ in range(12):
            better = False
            for i, p in enumerate(pts):
                ways = [(size, 0), (-size, 0)] + ([(0, size), (0, -size)] if free_moves else [])
                for d in ways:
                    q = (p[0] + d[0], p[1] + d[1])
                    if site.can(kinds[i], q) and all(rules.ok(kinds[i], q, kinds[j], r) for j, r in enumerate(pts) if j != i):
                        new = site.far(pts[:i] + [q] + pts[i + 1:])
                        if new < now - 1e-6:
                            pts[i], now, p, better = q, new, q, True
            if not better:
                break
    return pts, now


def add(site, rules, k, pts, n):
    """Fill up to n buildings: each time the free place farthest from all others."""
    pts = list(pts)
    ys, xs = np.nonzero(site.free[k])
    while len(pts) < n:
        good = np.ones(len(xs), bool)
        for p in pts:
            dx, dy, m = xs - p[0], ys - p[1], rules.n
            near = (abs(dx) <= m) & (abs(dy) <= m)
            t = rules.get(k, k)
            good[near] &= t[dy[near] + m, dx[near] + m]
        if not good.any():
            break
        i = np.nonzero(good)[0]
        d = np.min([(xs[i] - p[0]) ** 2 + (ys[i] - p[1]) ** 2 for p in pts], 0) if pts else -((xs[i] - xs.mean()) ** 2 + (ys[i] - ys.mean()) ** 2)
        j = i[int(np.argmin(d))] if pts else i[int(np.argmax(d))]      # close packing holds more
        pts.append((int(xs[j]), int(ys[j])))
    return pts


def arrange(lot, region, angles, n, height, plate, depth, ratio, side, floors, kind=None):
    """n buildings on the lot, or None. Returns [(polygon, kind)] and the most that fit."""
    share = next(s for f, s in SHARES if floors <= f)
    main = kind or (SLAB if share == 1 else ANGLED)
    forms = {main: form(main, plate, depth)}
    if kind is None and 0 < share < 1:
        forms[SLAB] = form(SLAB, plate, depth)
    rules = Rules(forms, ratio * height, side)
    best, most = None, 0
    for turn, a in enumerate(angles):
        site = Site(lot, region, forms, a)
        found = lattices(site, rules, main, n)
        if not found:
            start = add(site, rules, main, [], n)
            most = max(most, len(start))
            if len(start) < n:
                continue
            found = [(site.far(start), start)]
        for _, pts in found[:3]:
            pts, spread = settle(site, rules, [main] * n, pts, main == ANGLED)
            spread *= 1 + .15 * turn            # the direction of the lot comes first
            if best is None or spread < best[0]:
                best = (spread, pts, site)
        if best and turn == 0 and best[0]:
            break
    if best is None:
        return None, most
    _, pts, site = best
    kinds = [main] * n
    if SLAB in forms and main != SLAB:
        want = round(share * n)
        for i in sorted(range(n), key=lambda i: -pts[i][1]):        # slabs along the north side
            if want and site.can(SLAB, pts[i]) and all(rules.ok(SLAB, pts[i], kinds[j], pts[j]) for j in range(n) if j != i):
                kinds[i], want = SLAB, want - 1
    out = [(rotate(translate(forms[k][0], site.x0 + STEP * p[0], site.y0 + STEP * p[1]), site.angle, origin=(0, 0)), k) for p, k in zip(pts, kinds)]
    return (out, site.angle), most


def spacing(buildings, plate, depth, angle):
    """Measured again from the result: the smallest distance in front of a main wall, and the smallest share of the height of the building there."""
    least, share = None, None
    for i, b in enumerate(buildings):
        f, walls = form(b["form"], plate, depth)
        c = rotate(b["geom"], -angle, origin=(0, 0)).centroid
        for s, (_, _, n) in zip(strips(walls, 400), walls):
            s = rotate(translate(s, c.x - f.centroid.x, c.y - f.centroid.y), angle, origin=(0, 0))
            t = math.radians(angle)
            nx, ny = n[0] * math.cos(t) - n[1] * math.sin(t), n[0] * math.sin(t) + n[1] * math.cos(t)
            wall = max(x * nx + y * ny for x, y in b["geom"].exterior.coords)
            for j, o in enumerate(buildings):
                if j != i and s.intersects(o["geom"]):
                    p = shapely.get_coordinates(s.intersection(o["geom"]))
                    d = float((p[:, 0] * nx + p[:, 1] * ny).min() - wall)
                    r = d / (o["floors"] * o["storey"])
                    least, share = d if least is None else min(least, d), r if share is None else min(share, r)
    return least, share
