"""Operation planners: layer geometry + tool + parameters -> :class:`OpPlan`."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path

from shapely.geometry import LineString, Polygon, box
from shapely.geometry.polygon import orient
from shapely.ops import unary_union

from rollingmill.cam import paths as pth
from rollingmill.cam.ir import ENTRY_MODES, Builder, OpPlan
from rollingmill.cam.layers import LayerGeom, load_chains, load_layer, svg_size_mm
from rollingmill.tools import Tool

OP_TYPES = ("facing", "vcarve", "pocket", "profile", "roundover")


@dataclass
class Context:
    svg: Path
    stock_w: float
    stock_h: float
    thickness: float
    svg_origin: tuple[float, float]
    z_safe: float
    tools: dict[str, Tool]
    page_w: float = 0.0
    page_h: float = 0.0
    ops: list = field(default_factory=list)  # the project's operation dicts, in order
    _geoms: dict | None = None

    def __post_init__(self):
        self.page_w, self.page_h = svg_size_mm(self.svg)
        self._geoms = {}

    def layer(self, name: str | None, elements=None, exclude=None) -> LayerGeom:
        key = (name, tuple(elements or ()), tuple(exclude or ()))
        if key not in self._geoms:
            self._geoms[key] = load_layer(
                self.svg, self.page_h, self.svg_origin[0], self.svg_origin[1], name, elements, exclude
            )
        return self._geoms[key]

    def chains(self, name: str | None, elements=None, exclude=None) -> list:
        """Closed line/arc contours of a layer (see :func:`rollingmill.cam.layers.load_chains`)."""
        key = ("chains", name, tuple(elements or ()), tuple(exclude or ()))
        if key not in self._geoms:
            self._geoms[key] = load_chains(
                self.svg, self.page_h, self.svg_origin[0], self.svg_origin[1], name, elements, exclude
            )
        return self._geoms[key]

    def tool(self, op: dict) -> Tool:
        tid = op.get("tool")
        if tid not in self.tools:
            raise ValueError(f"operation {op.get('id')!r}: unknown tool {tid!r} (known: {sorted(self.tools)})")
        return self.tools[tid]


# --- helpers -------------------------------------------------------------------


def _polys(g) -> list[Polygon]:
    if g is None or g.is_empty:
        return []
    if isinstance(g, Polygon):
        return [g]
    return [p for p in getattr(g, "geoms", []) for p in _polys(p)]


def _rings(g, cw: bool = True) -> list[list[tuple[float, float]]]:
    """Closed rings of ``g`` as point lists. Exteriors run CW and holes CCW when ``cw`` (climb)."""
    out = []
    for p in _polys(g):
        p = orient(p, sign=-1.0 if cw else 1.0)  # sign=-1 -> exterior CW, holes CCW
        out.append(list(p.exterior.coords))
        out += [list(h.coords) for h in p.interiors]
    return out


def _rotate_to(ring: list[tuple[float, float]], at: tuple[float, float]) -> list[tuple[float, float]]:
    pts = ring[:-1]
    i = min(range(len(pts)), key=lambda k: (pts[k][0] - at[0]) ** 2 + (pts[k][1] - at[1]) ** 2)
    pts = pts[i:] + pts[:i]
    return pts + [pts[0]]


def _emit_polyline(b: Builder, pts, z_of, arc_tol: float = 0.02, line_tol: float = 0.01, arcs: bool = True) -> None:
    """Cut a polyline (first point == current position) at constant ``z`` using arc fitting."""
    from rollingmill.ops.vcarve import _fit_arcs

    if arcs:
        # The arc fitter only tests polyline *vertices*; long straight edges with few vertices can be
        # mistaken for an arc that bows away from them. Densify so every chord is checked.
        pts = _densify(pts, 0.25)
    if arcs and len(pts) >= 4:
        vidx, amap = _fit_arcs(pts, arc_tol, line_tol)
    else:
        vidx, amap = list(range(len(pts))), {}
    verts = [pts[i] for i in vidx]
    for i in range(len(verts) - 1):
        x, y = verts[i + 1]
        z = z_of(x, y)
        a = amap.get(i)
        if a is not None:
            b.arc(x, y, z, a[0], a[1], a[2])
        else:
            b.line(x, y, z)


def _densify(pts, step: float):
    out = [pts[0]]
    for a, b in zip(pts, pts[1:], strict=False):
        n = max(1, math.ceil(math.dist(a, b) / step))
        out += [(a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n) for k in range(1, n + 1)]
    return out


def _cut_ring(b: Builder, ring, z: float, link_ok=None, helix=None) -> None:
    """Cut one closed ring at depth ``z``: link to its start, or (if it cannot be reached at depth) spiral down onto it.

    ``helix`` = ``(z_from, ramp_deg)`` gives that spiral entry; without it the tool plunges."""
    start = ring[0]
    if b.pos is None or (abs(b.pos[0] - start[0]) > 1e-6 or abs(b.pos[1] - start[1]) > 1e-6):
        if b.pos is not None and b.pos[2] <= z + 1e-6 and link_ok is not None and link_ok((b.pos[0], b.pos[1]), start):
            b.line(start[0], start[1], z)
        elif helix is not None:
            b.ramp_ring(ring, helix[0], z, helix[1])
            return
        else:
            b.move_to_xy(*start)
            b.rapid(start[0], start[1], min(b.z_safe, 0.5))
            b.plunge_to(z)
    elif b.pos[2] > z + 1e-6:
        if helix is not None:
            b.ramp_ring(ring, helix[0], z, helix[1])
            return
        b.plunge_to(z)
    _emit_polyline(b, ring, lambda x, y: z)


def _entry_mode(op: dict, default: str, allowed: tuple[str, ...]) -> str:
    """The operation's ``entry``: how it gets down to depth (helix / ramp / drop), checked against what it supports."""
    mode = str(op.get("entry", default)).lower()
    if mode not in ENTRY_MODES:
        raise ValueError(f"{op['id']}: entry must be one of {', '.join(ENTRY_MODES)}, got {mode!r}")
    if mode not in allowed:
        raise ValueError(f"{op['id']}: a {op['type']} operation supports entry {' or '.join(allowed)}, not {mode!r}")
    return mode


def _levels(depth: float, step: float) -> list[float]:
    n = max(1, math.ceil(depth / step - 1e-9))
    return [-min(depth, (k + 1) * step) for k in range(n)]


def _new_plan(op: dict, ctx: Context, tool: Tool, label: str) -> tuple[OpPlan, Builder]:
    feed = float(op.get("feed", tool.feed_mm_min))
    plunge = float(op.get("plunge_feed", tool.plunge_feed_mm_min))
    plan = OpPlan(
        id=op["id"],
        type=op["type"],
        label=label,
        tool=tool,
        layer=op.get("layer"),
        params={k: v for k, v in op.items()},
        z_safe=ctx.z_safe,
        spindle_rpm=int(op.get("spindle_rpm", tool.spindle_rpm)),
    )
    return plan, Builder(plan, ctx.z_safe, feed, plunge)


def _step(op: dict, tool: Tool, default: float) -> float:
    return float(op.get("stepdown", tool.max_doc_mm or default))


# --- V-carve -----------------------------------------------------------------------


def plan_vcarve(op: dict, ctx: Context, prior: dict[str, OpPlan]) -> OpPlan:
    from rollingmill.ops import vcarve as vc

    tool = ctx.tool(op)
    if tool.type not in ("v_bit", "engraver"):
        raise ValueError(f"{op['id']}: vcarve needs a v_bit/engraver tool, got {tool.type}")
    plan, b = _new_plan(op, ctx, tool, op.get("label") or f"V-carve {op.get('layer') or 'all layers'}")
    tan_t = math.tan(math.radians(tool.half_angle_deg))
    want = float(op.get("max_depth", 3.0))
    caps = {"requested max_depth": want, "tool flute length": tool.flute_length_mm, "bit radius at tip": tool.diameter_mm / 2 / tan_t}
    eff = min(caps.values())
    if eff < want - 1e-9:
        limiter = min(caps, key=caps.get)
        plan.warnings.append(f"max depth limited to {eff:.2f} mm by the {limiter} (asked {want:.2f} mm)")
    stepdown = _step(op, tool, 0.6)
    over: list = []
    opts = vc.VCarveOpts(
        page_w_mm=ctx.page_w,
        page_h_mm=ctx.page_h,
        half_angle_deg=tool.half_angle_deg,
        max_depth_mm=eff,
        min_depth_mm=float(op.get("min_depth", 0.0)),
        stepdown_mm=stepdown,
        x0=ctx.svg_origin[0],
        y0=ctx.svg_origin[1],
        feed=b.feed,
        plunge_feed=b.plunge,
        z_safe=ctx.z_safe,
        medial_step_mm=float(op.get("medial_step", 0.15)),
        fill_arcs=bool(op.get("fill_arcs", False)),
        markers=False,
        layer=op.get("layer"),
        elements=op.get("elements"),
        exclude=op.get("exclude"),
        overwidth=over,
    )
    _ids, strokes, fill_elems = vc.parse_svg_features(ctx.svg, opts)
    paths = vc.build_fill_toolpaths(fill_elems, opts) if fill_elems else []
    for spec in strokes:
        paths += vc._stroke_toolpaths(spec, opts)

    geom = ctx.layer(op.get("layer"), op.get("elements"), op.get("exclude"))
    r_cap = eff * tan_t
    plan.regions["target"] = unary_union([geom.fills, *geom.closed]) if (not geom.fills.is_empty or geom.closed) else Polygon()
    excess = geom.fills.buffer(-r_cap) if not geom.fills.is_empty else Polygon()
    mode = op.get("overwidth", "flat")
    if over:
        worst = max(c for _x, _y, c in over)
        n_fill = 0 if excess.is_empty else len(_polys(excess))
        plan.warnings.append(
            f"{len(over)} groove points are wider than the {tool.id} can cut: needs up to "
            f"{worst / tan_t:.1f} mm depth (clearance {worst:.1f} mm) but the cap is {eff:.2f} mm "
            f"(clearance {r_cap:.2f} mm). "
            + (
                "V passes follow the contour of the unreachable core at the capped depth, so the groove walls still reach the "
                "outline; the core is left raised (a midrib) unless cleared with a pocket op "
                f'{{"region": {{"from_vcarve": "{op["id"]}"}}}}.'
                if mode == "flat"
                else "Clamped to a flat groove floor along the midline only: nothing is cut around the unreachable core, "
                'so the groove edges stop short of the outline. Use "overwidth": "flat" to cut its contour.'
            )
        )
        plan.regions["excess"] = excess
        plan.notes.append(f"{n_fill} region(s) exceed the cutter's reach (excess area {excess.area:.1f} mm²)")
    plan.params["effective_max_depth"] = eff
    plan.params["excess_inset"] = r_cap

    join_layer = op.get("join_to")
    if join_layer:
        paths = _join_to_stroke(
            paths, ctx.layer(join_layer), tan_t, eff, plan, join_layer, float(op.get("join_reach", 0.35)), geom.fills
        )
    if mode == "flat" and over:
        paths = _flat_mode(paths, excess, eff, opts, vc, geom.fills.boundary, tan_t)
    paths = vc._order_paths(paths)

    pos = None
    surface = float(op.get("surface", 0.0))
    # Carving inside a pocket: hop between grooves just above the pocket floor instead of retracting to the safe
    # height (a lot of wasted Z travel over lettering), but only where the straight hop stays inside the pocket.
    lowz, safe_hop = None, None
    if surface > 0:
        clearance = float(op.get("travel_clearance", 1.0))
        pocket = _find_pocket(op, ctx, surface, plan.regions.get("target"), plan)
        if pocket is not None and clearance > 0:
            lowz = min(ctx.z_safe, clearance)
            r_top = max(0.0, surface - clearance) * tan_t  # cone radius where the tool crosses the stock top

            def safe_hop(a, c, region=pocket, r=r_top):
                return region.contains(LineString([a, c]).buffer(r + 0.05))

    for gi, path in enumerate(paths):
        passes = list(vc._passes_for(path, opts))
        for k, (seg, arcs) in enumerate(passes):
            b.group(f"groove {gi + 1} pass {k + 1}/{len(passes)}", "groove")
            sx, sy, sz = seg[0]
            if k == 0 or pos is None or abs(pos[0] - sx) > 1e-6 or abs(pos[1] - sy) > 1e-6:
                if lowz is not None and b.pos is not None and b.pos[2] <= lowz + 1e-9 and safe_hop((b.pos[0], b.pos[1]), (sx, sy)):
                    b.rapid(sx, sy, lowz)
                else:
                    b.move_to_xy(sx, sy)
                b.rapid(sx, sy, min(ctx.z_safe, 0.5, lowz if lowz is not None else 0.5))
            b.plunge_to(sz) if abs((b.pos[2] if b.pos else 0) - sz) > 1e-9 else None
            for i in range(len(seg) - 1):
                x, y, z = seg[i + 1]
                a = arcs.get(i)
                if a is not None:
                    b.arc(x, y, z, a[0], a[1], a[2])
                else:
                    b.line(x, y, z)
            pos = (seg[-1][0], seg[-1][1])
        if lowz is not None:
            if b.pos[2] < lowz:
                b.rapid(b.pos[0], b.pos[1], lowz)
        else:
            b.retract()
        pos = None
    b.retract()
    if surface:
        _lower_surface(plan, surface, ctx.z_safe)
    return plan


def _find_pocket(op: dict, ctx: Context, surface: float, target, plan: OpPlan):
    """The outline of the earlier pocket this carving sits in: ``op["pocket"]`` (an op id), else the pocket op before
    it whose depth equals ``surface`` and whose outline holds the carving. Read from the project's operations rather
    than their plans, because V-carves are planned before pockets. None (with a note) when there isn't one."""
    want = op.get("pocket")
    for other in ctx.ops:
        if other.get("id") == op.get("id"):
            break
        if other.get("type") != "pocket" or other.get("enabled", True) is False or not other.get("layer"):
            continue
        if want is not None and other.get("id") != want:
            continue
        if want is None and abs(float(other.get("depth", -1.0)) - surface) > 1e-6:
            continue
        region = ctx.layer(other["layer"], other.get("elements"), other.get("exclude")).shapes
        if want is None and target is not None and not target.is_empty and not region.buffer(0.05).contains(target):
            continue
        return region.buffer(-0.05)
    plan.notes.append(
        "surface is set but no earlier pocket of that depth holds this carving"
        + (f" (op {want!r} not found)" if want else "")
        + ": retracting to the safe height between grooves"
    )
    return None


def _lower_surface(plan: OpPlan, surface: float, z_safe: float) -> None:
    """Re-reference a plan planned from the top (Z0) to a surface ``surface`` mm lower, e.g. the floor of a pocket
    the carving sits in: every cutting depth and approach height moves down by that much; safe-height rapids stay."""
    for m in plan.moves:
        if not (m.kind == "rapid" and m.z >= z_safe - 1e-9):
            m.z -= surface
    for g in plan.groups:
        g.z_min -= surface
    plan.params["surface"] = surface
    plan.notes.append(f"carved from a surface {surface:g} mm below Z0 (e.g. the floor of a pocket)")


def _join_to_stroke(paths, g, tan_t, eff, plan, name, tol, art=None):
    """Start grooves that end on the edge of a stroke layer (e.g. the border) from that stroke's centreline.

    A fill that merely touches the edge of a stroked groove ends in a ramp up to the surface, which leaves a
    V-shaped ridge between the two grooves. Here the path is extended onto the stroke's centreline at the
    stroke's own groove depth, then eases to the stem's depth, so the two grooves open into each other.
    """
    from shapely.geometry import LineString, Point
    from shapely.ops import nearest_points

    if g.stroke_width is None or (not g.closed and not g.lines):
        plan.warnings.append(f"join_to {name!r}: that layer has no stroked paths to join to")
        return paths
    cl = unary_union([*[p.boundary for p in g.closed], *g.lines])
    hw = g.stroke_width / 2
    d_b = min(hw / tan_t, eff)

    allowed = unary_union([cl.buffer(hw), art]).buffer(0.4) if art is not None and not art.is_empty else cl.buffer(hw + 1)

    def head(pts):
        x, y, _ = pts[0]
        d = cl.distance(Point(x, y))
        if d > hw + tol or d < 1e-6 or len(pts) < 2:
            return pts, False
        # the stem's own depth: deepest point within the first 3 mm of the path
        run, cmax = 0.0, pts[0][2]
        for a, b in zip(pts, pts[1:], strict=False):
            run += math.dist(a[:2], b[:2])
            if run > 3.0:
                break
            cmax = max(cmax, b[2])
        d_start = min(d_b, cmax)
        k = 0
        while k < len(pts) and pts[k][2] < d_start - 1e-9:
            k += 1
        if k >= len(pts) or d_start <= 1e-6:
            return pts, False
        q = nearest_points(cl, Point(x, y))[0]
        # preferred: straight from the border centreline to the first stem point already as deep as the border
        deeper = next((i for i, pt in enumerate(pts) if pt[2] >= d_b - 1e-9), None)
        if deeper is not None and deeper > 0:
            if allowed.contains(LineString([(q.x, q.y), pts[deeper][:2]])):
                return [(q.x, q.y, d_b), *pts[deeper:]], True
        # otherwise keep the stem's own ramp vertices, levelled to the groove depth, and drop onto the centreline
        q = _ray_hit(cl, pts, 6.0) or q
        return [(q.x, q.y, d_b), *[(px, py, d_start) for px, py, _ in pts[:k]], *pts[k:]], True

    out, n = [], 0
    for p in paths:
        if p.arcs:  # arc-fitted groove: only plain polylines are rewritten
            out.append(p)
            continue
        pts, a = head(list(p.pts))
        pts, b = head(pts[::-1])
        pts = pts[::-1]
        n += a + b
        out.append(type(p)(pts) if (a or b) else p)
    if n:
        plan.notes.append(f"{n} groove end(s) joined to the {name} groove at {d_b:.2f} mm depth")
    return out


def _ray_hit(cl, pts, reach):
    """Where the path, continued past its first point along its own heading, first meets ``cl`` (or None)."""
    from shapely.geometry import LineString, Point

    x, y, _ = pts[0]
    ref = next((p for p in pts[1:] if math.dist(p[:2], (x, y)) >= 0.5), None)
    if ref is None:
        return None
    dx, dy = x - ref[0], y - ref[1]
    n = math.hypot(dx, dy)
    ray = LineString([(x, y), (x + dx / n * reach, y + dy / n * reach)])
    hit = ray.intersection(cl)
    if hit.is_empty:
        return None
    parts = list(getattr(hit, "geoms", [hit]))
    pt = min((q for q in parts if q.geom_type == "Point"), key=lambda q: q.distance(Point(x, y)), default=None)
    return pt


def _flat_mode(paths, excess, eff, opts, vc, boundary=None, tan_t=1.0):
    """Keep only the part of each medial path shallower than the cap, then add the capped-depth rim.

    A segment that crosses the cap is cut at the crossing (depth is linear along a segment), so
    ramps run all the way down to where they meet the rim contour instead of stopping short.
    """
    full = eff - 1e-6
    kept = []
    for p in paths:
        run: list = []
        pts = p.pts
        for k, pt in enumerate(pts):
            if pt[2] < full:
                if not run and k > 0 and pts[k - 1][2] >= full:
                    run.append(_cross(pts[k - 1], pt, eff, boundary, tan_t))  # re-entering from the capped zone
                run.append(pt)
                continue
            if run:  # leaving: end the ramp exactly at the cap
                run.append(_cross(run[-1], pt, eff, boundary, tan_t))
                if len(run) >= 2:
                    kept.append(vc.ToolPath(run))
                run = []
        if len(run) >= 2:
            kept.append(vc.ToolPath(run))
    for ring in _rings(excess):
        kept.append(_rim_toolpath(vc, ring, eff))
    return kept


def _rim_toolpath(vc, ring, z: float, arc_tol: float = 0.02, line_tol: float = 0.01):
    """Constant-depth rim ring as a ToolPath, with straight runs merged and circular runs fitted to arcs.

    The shapely ring has a vertex every ~0.05 mm; streamed one block each the mill never builds a
    look-ahead queue and stalls, so decimate to ``line_tol`` / ``arc_tol`` first.
    """
    pts = _densify(ring, 0.25)  # the arc fitter only tests vertices: make sure every chord is checked
    if len(pts) >= 4:
        vidx, arcs = vc._fit_arcs(pts, arc_tol, line_tol)
    else:
        vidx, arcs = list(range(len(pts))), {}
    return vc.ToolPath([(pts[i][0], pts[i][1], z) for i in vidx], arcs)


def _cross(a, b, z, boundary=None, tan_t=1.0):
    """Point on segment a->b where the groove depth reaches ``z``.

    Vertex depths are already clamped at the cap, so the true clearance beyond the cap is unknown:
    when the shape boundary is given, bisect on the real distance to it (depth = distance / tan).
    The end of the segment that is under the cap is ``a`` or ``b`` (whichever has depth < z).
    """
    lo, hi = (a, b) if a[2] < b[2] else (b, a)  # lo: under the cap, hi: at/over it
    if boundary is not None:
        from shapely.geometry import Point

        t0, t1 = 0.0, 1.0  # parameter along lo -> hi
        for _ in range(30):
            tm = (t0 + t1) / 2
            x, y = lo[0] + tm * (hi[0] - lo[0]), lo[1] + tm * (hi[1] - lo[1])
            if boundary.distance(Point(x, y)) / tan_t >= z:
                t1 = tm
            else:
                t0 = tm
        t = t1
    else:
        t = (z - lo[2]) / (hi[2] - lo[2]) if hi[2] != lo[2] else 1.0
    t = min(1.0, max(0.0, t))
    return (lo[0] + t * (hi[0] - lo[0]), lo[1] + t * (hi[1] - lo[1]), z)


# --- Pocket --------------------------------------------------------------------------


def plan_pocket(op: dict, ctx: Context, prior: dict[str, OpPlan]) -> OpPlan:
    tool = ctx.tool(op)
    if tool.type not in ("end_mill", "bull_nose", "ball_nose"):
        raise ValueError(f"{op['id']}: pocket needs an end mill, got {tool.type}")
    region = op.get("region") or {}
    src = None
    mask = None
    depth = op.get("depth")
    if "from_vcarve" in region:
        ids = region["from_vcarve"]
        ids = [ids] if isinstance(ids, str) else list(ids)
        srcs = [prior.get(i) for i in ids]
        if not ids or any(sp is None or "excess" not in sp.regions for sp in srcs):
            raise ValueError(
                f"{op['id']}: region.from_vcarve {ids!r} must name earlier vcarve ops that have over-width regions"
            )
        src = srcs[0]
        target = unary_union([sp.regions["excess"] for sp in srcs])
        depths = {round(sp.params["effective_max_depth"], 6) for sp in srcs}
        if depth is None and len(depths) > 1:
            raise ValueError(f"{op['id']}: sources have different max depths {sorted(depths)}; give an explicit depth or split the op")
        depth = depth if depth is not None else srcs[0].params["effective_max_depth"]
        label = op.get("label") or "Clear over-width area of " + ", ".join(ids)
    elif "uncleared_by" in region:
        src = prior.get(region["uncleared_by"])
        if src is None or "cleared" not in src.regions:
            raise ValueError(f"{op['id']}: region.uncleared_by {region['uncleared_by']!r} must name an earlier pocket op")
        target = src.regions["target"]
        left = target.difference(src.regions["cleared"]).buffer(-0.02).buffer(0.02)  # ignore numeric slivers
        mask = left
        depth = depth if depth is not None else src.params.get("effective_depth")
        label = op.get("label") or f"Corner cleanup after {src.id}"
    else:
        g = ctx.layer(op.get("layer"), op.get("elements"), op.get("exclude"))
        target = g.shapes
        label = op.get("label") or f"Pocket {op.get('layer')}"
    if depth is None:
        raise ValueError(f"{op['id']}: pocket needs a depth")
    depth = float(depth)
    plan, b = _new_plan(op, ctx, tool, label)
    plan.params["effective_depth"] = depth
    plan.regions["target"] = target
    r = tool.diameter_mm / 2
    allowance = float(op.get("allowance", 0.0)) + float(region.get("inset", 0.0))
    centers = target.buffer(-(r + allowance))
    if mask is not None:
        centers = centers.intersection(mask.buffer(r + 0.02))
    if centers.is_empty:
        plan.warnings.append(f"region is narrower than the {tool.diameter_mm} mm tool; nothing to cut")
        return plan
    cleared = centers.buffer(r)
    if mask is not None:
        cleared = cleared.union(src.regions["cleared"])
    plan.regions["cleared"] = cleared
    miss = target.difference(cleared).buffer(-0.02).buffer(0.02)
    if miss.area > 0.05:
        plan.regions["uncleared"] = miss
        plan.notes.append(
            f"{miss.area:.1f} mm2 of the region is out of reach of the {tool.diameter_mm:g} mm tool (sharp corners)"
            + ("; add a smaller-tool pocket with region.uncleared_by to clean them up" if mask is None else "")
        )
    step = float(op.get("stepover", 0.45)) * tool.diameter_mm
    # coverage guard: bands between rings are <= stepover*dia < dia, fine.
    stepdown = _step(op, tool, 0.5)
    levels = _levels(depth, stepdown)
    # Separate pockets are cut one after another (all levels of one, then the next), not level by level across
    # all of them, so the cutter does not keep travelling between them. Nearest-neighbour order.
    parts = sorted(_polys(centers), key=lambda g: (g.centroid.x, g.centroid.y))
    ordered = []
    here = None
    while parts:
        k = 0 if here is None else min(range(len(parts)), key=lambda i: math.dist(parts[i].centroid.coords[0], here))
        ordered.append(parts.pop(k))
        here = ordered[-1].centroid.coords[0]
    total_rings = 0
    mode = _entry_mode(op, "helix", ("helix", "ramp", "drop"))
    min_helix = float("inf")
    helix_dia = float(op.get("helix_dia", 5.0))
    ramp_deg = float(op.get("ramp_deg", 5.0))
    if not 0.5 <= ramp_deg <= 90.0:
        raise ValueError(f"{op['id']}: ramp_deg must be between 0.5 and 90, got {ramp_deg:g}")
    for pi, part in enumerate(ordered):
        rings_by_level: list = []
        cur = part
        while not cur.is_empty:
            rings_by_level.append(cur)
            cur = cur.buffer(-step)
        # cut inner -> outer so the last pass is the finishing pass along the wall
        sequence = []
        for lvl in reversed(rings_by_level):
            sequence += _rings(lvl, cw=not op.get("conventional", False))
        total_rings += len(sequence)
        safe = part.buffer(1e-4)

        def link_ok(a, bb, safe=safe):
            return safe.contains(LineString([a, bb]))

        tag = f"pocket {pi + 1}/{len(ordered)} " if len(ordered) > 1 else ""
        # How each level gets down (op "entry"): a plain helix in the roomiest spot (default), a ramp round one ring,
        # or a plunge. A pocket too narrow for the helix falls back to the ring ramp.
        from shapely.ops import polylabel

        helix = None
        if mode == "helix":
            try:
                c = polylabel(part, tolerance=0.05)
                rh = min(helix_dia / 2.0, part.boundary.distance(c) - 0.05)
                if rh >= 0.4:
                    helix = (c.x, c.y, rh)
            except Exception:  # noqa: BLE001 - degenerate sliver
                helix = None
            if helix is None:
                plan.warnings.append(
                    f"{tag or 'pocket '}is too narrow for a {helix_dia:g} mm helix; entering by spiralling round a ring"
                )
            else:
                min_helix = min(min_helix, 2 * helix[2])
        ring_entry = mode == "ramp" or (mode == "helix" and helix is None)
        order = list(range(len(sequence)))
        if ring_entry:  # start on the innermost ring long enough to ramp round
            lengths = [sum(math.dist(r[i], r[i + 1]) for i in range(len(r) - 1)) for r in sequence]
            big = [i for i, ln in enumerate(lengths) if ln >= 3 * tool.diameter_mm]
            first = big[0] if big else max(order, key=lengths.__getitem__)
            order = [first] + [i for i in order if i != first]
        for li, z in enumerate(levels):
            z_from = min((levels[li - 1] if li else 0.0) + 0.5, ctx.z_safe)
            if helix is not None:
                b.group(f"{tag}level {li + 1}/{len(levels)} helix", "entry")
                b.helix_down(*helix, z_from, z, ramp_deg, cw=not op.get("conventional", False))
            for ri in order:
                b.group(f"{tag}level {li + 1}/{len(levels)} ring {ri + 1}", "ring")
                ring = _rotate_to(sequence[ri], b.pos[:2]) if b.pos else sequence[ri]
                _cut_ring(b, ring, z, link_ok, helix=None if mode == "drop" else (z_from, ramp_deg))
            b.retract()
    plan.notes.append(
        f"{len(levels)} level(s) x {total_rings} ring(s)"
        + (f" in {len(ordered)} separate pockets, cut one after another" if len(ordered) > 1 else "")
        + f", stepover {step:.2f} mm; entry: "
        + (f"{min_helix:g} mm helix ({ramp_deg:g} deg)" if mode == "helix" and min_helix < float("inf") else
           f"ramp round a ring ({ramp_deg:g} deg)" if mode != "drop" else "plunge")
    )
    return plan


# --- Profile --------------------------------------------------------------------------


def _finishing_chains(op: dict, ctx: Context, what: str) -> list:
    """The layer's closed contours for an arc-preserving operation, or a clear error (no polygon fallback)."""
    chains = ctx.chains(op.get("layer"), op.get("elements"), op.get("exclude"))
    if not chains:
        raise ValueError(f"{op['id']}: layer {op.get('layer')!r} has no closed shapes to {what}")
    try:
        pth.check_disjoint(chains, f"{op['id']}: layer {op.get('layer')!r}")
    except pth.UnsupportedGeometry as e:
        raise ValueError(str(e)) from None
    return chains


def _offset(op: dict, chain, d: float):
    try:
        return pth.offset_chain(chain, d)
    except pth.UnsupportedGeometry as e:
        raise ValueError(f"{op['id']}: {e}") from None


def _oriented(chain, conventional: bool):
    """Climb milling runs outside contours clockwise (the chain is counter-clockwise), conventional the reverse."""
    return chain if conventional else pth.reverse(chain)


def _poly(chains):
    return unary_union([Polygon(pth.flatten(c, 0.02)).buffer(0) for c in chains])


def _emit_seg(b: Builder, s, z: float) -> None:
    x, y = pth.seg_end(s)
    if isinstance(s, pth.Line):
        b.line(x, y, z)
    else:
        b.arc(x, y, z, s.cx, s.cy, s.sw < 0)


def _tab_depth(total: float, z: float, floor: float, tabs: dict):
    """z along a contour with ``count`` tabs: rises to ``floor`` over a ramp (45 deg by default), holds ``width``.

    Returns ``(z_at(s), marks)`` where ``marks`` are the distances at which z changes slope."""
    n, w = int(tabs.get("count", 4)), float(tabs.get("width", 6.0))
    h = max(0.01, floor - z) if floor > z else 0.01  # rise
    ramp = float(tabs.get("ramp", h))  # horizontal length of each ramp
    centers = [(k + 0.5) * total / n for k in range(n)]

    def zf(sv: float) -> float:
        best = z
        for c in centers:
            d = abs(sv - c)
            if d <= w / 2:
                best = max(best, floor)
            elif d < w / 2 + ramp:
                best = max(best, z + (floor - z) * (1 - (d - w / 2) / ramp))
        return best

    marks = []
    for c in centers:
        marks += [c - w / 2 - ramp, c - w / 2, c + w / 2, c + w / 2 + ramp]
    return zf, [m for m in marks if 0.0 < m < total]


def plan_profile(op: dict, ctx: Context, prior: dict[str, OpPlan]) -> OpPlan:
    tool = ctx.tool(op)
    if tool.type not in ("end_mill", "bull_nose"):
        raise ValueError(f"{op['id']}: profile needs a flat end mill, got {tool.type}")
    plan, b = _new_plan(op, ctx, tool, op.get("label") or f"Profile {op.get('layer')} ({op.get('side', 'outside')})")
    chains = _finishing_chains(op, ctx, "profile")
    plan.regions["target"] = _poly(chains)
    side = op.get("side", "outside")
    r = tool.diameter_mm / 2 + float(op.get("allowance", 0.0))
    d = -r if side == "outside" else r if side == "inside" else 0.0  # left of a CCW chain is its inside
    loops = [_offset(op, c, d) for c in chains]
    depth = op.get("depth", "through")
    depth = ctx.thickness + float(op.get("breakthrough", 0.3)) if depth == "through" else float(depth)
    if depth > ctx.thickness + 1.0:
        plan.warnings.append(f"depth {depth:.2f} mm is deeper than the stock ({ctx.thickness:.2f} mm)")
    plan.regions["toolpath"] = _poly(loops)
    tabs = op.get("tabs")
    floor = -(min(depth, ctx.thickness) - float(tabs["height"])) if tabs else None  # tab = `height` of stock left
    stepdown = _step(op, tool, 1.0)
    levels = _levels(depth, stepdown)
    conventional = bool(op.get("conventional", False))
    mode = _entry_mode(op, "ramp", ("ramp", "drop"))
    ramp_deg = float(op.get("ramp_deg", 45.0))
    if not 1.0 <= ramp_deg <= 90.0:
        raise ValueError(f"{op['id']}: ramp_deg must be between 1 and 90, got {ramp_deg:g}")
    if mode == "drop":
        ramp_deg = 90.0
    tan = math.tan(math.radians(ramp_deg))
    clearance = min(ctx.z_safe, 0.5)
    for ri, loop in enumerate(loops):
        loop = _oriented(loop, conventional)
        total = pth.chain_len(loop)
        straight = max((s for s in loop if isinstance(s, pth.Line)), key=pth.seg_len, default=None)
        deepest = [clearance] + levels
        ramps = [(deepest[k] - deepest[k + 1]) / tan if ramp_deg < 90 else 0.0 for k in range(len(levels))]
        if straight is not None:
            usable = pth.seg_len(straight) - 2.0 - max(ramps)
            spacing = usable / max(1, len(levels) - 1)  # spread the ramps along the longest straight edge
            if usable > 0:
                loop = pth.rotate_start(loop, pth.seg_pt(straight, min(0.5, 1.0 / pth.seg_len(straight))))
            else:
                plan.warnings.append(f"loop {ri + 1}: the longest straight edge is too short to space the ramps; they bunch up")
                spacing = 0.01 * total
        else:
            spacing = 0.01 * total  # no straight edge: move each ramp on by 1% of the contour
            plan.warnings.append(f"loop {ri + 1} has no straight edge; ramps are spaced by 1% of its length instead")
        if b.pos and straight is None:
            loop = pth.rotate_start(loop, b.pos[:2])
        canon, shift = loop, 0.0  # tabs are fixed to the canonical loop; each level restarts `shift` mm further on
        for li, z in enumerate(levels):
            b.group(f"loop {ri + 1} level {li + 1}/{len(levels)}", "contour")
            this = pth.rotate_by(canon, shift)
            z_from = clearance if li == 0 else b.pos[2]
            ramp = (z_from - z) / tan if ramp_deg < 90 else 0.0
            advance = max(spacing, ramp)
            floor_fn, marks = None, ()
            if tabs is not None and z < floor - 1e-9:
                zf, tab_marks = _tab_depth(total, z, floor, tabs)
                off = shift
                floor_fn = lambda sv, zf=zf, off=off, tot=total: zf((sv + off) % tot)  # noqa: E731
                marks = [(m - off) % total for m in tab_marks]
            _ramped_loop(b, this, z_from, z, ramp, advance, first_step=(li == 0), floor_fn=floor_fn, marks_extra=marks)
            shift += min(advance, total / 2.0)
        b.retract()
    arcs = sum(isinstance(s, pth.Arc) for lp in loops for s in lp)
    plan.notes.append(f"{len(loops)} loop(s), {len(levels)} level(s), side={side}; exact contour of {arcs} arc(s) and "
                      f"{sum(len(lp) for lp in loops) - arcs} line(s)")
    if tabs:
        plan.notes.append(f"{tabs.get('count', 4)} tabs, {tabs.get('width', 6)} mm wide, {tabs['height']} mm high")
    return plan


# --- Facing --------------------------------------------------------------------------------------


def plan_facing(op: dict, ctx: Context, prior: dict[str, OpPlan]) -> OpPlan:
    """Skim a bowed top surface flat: Z0 is set on the highest spot, and this cuts from Z0 down to ``-depth``.

    Ported from ``rollingmill.ops.pocket``: a rounded-rectangle spiral that grows out from the middle of the
    region, entered at each level by a helical ramp, climb-milled, ending with a sharp-cornered perimeter
    pass. Afterwards Z0 is re-touched-off on the faced surface, so the later operations are unaffected. ``depth``
    (alias ``trim``) is how much to remove below the highest spot, which you find by probing.
    """
    from rollingmill.ops.pocket import _radii

    tool = ctx.tool(op)
    if tool.type not in ("end_mill", "bull_nose"):
        raise ValueError(f"{op['id']}: facing needs a flat end mill, got {tool.type}")
    if "depth" not in op and "trim" not in op:
        raise ValueError(f"{op['id']}: facing needs 'depth': mm to remove below the highest spot (Z0)")
    trim = float(op.get("depth", op.get("trim")))
    if trim <= 0:
        raise ValueError(f"{op['id']}: depth must be positive (got {trim})")
    plan, b = _new_plan(op, ctx, tool, op.get("label") or f"Face {trim:g} mm off the highest spot")

    # region to face (machine mm): explicit rect, bounding box of a layer, or the whole stock
    region = op.get("region") or {}
    if "rect" in region:
        x0, y0, x1, y1 = (float(v) for v in region["rect"])
    elif op.get("layer"):
        bx = ctx.layer(op["layer"], op.get("elements"), op.get("exclude")).shapes
        if bx.is_empty:
            raise ValueError(f"{op['id']}: layer {op['layer']!r} has no shapes to face")
        x0, y0, x1, y1 = bx.bounds
    else:
        x0, y0, x1, y1 = 0.0, 0.0, ctx.stock_w, ctx.stock_h
    grow = float(op.get("margin", 0.0)) - float(op.get("inset", 0.0))  # margin grows it, inset shrinks it
    x0, y0, x1, y1 = x0 - grow, y0 - grow, x1 + grow, y1 + grow
    if x1 - x0 <= 0 or y1 - y0 <= 0:
        raise ValueError(f"{op['id']}: the region to face is empty")
    dia = tool.diameter_mm
    plan.regions["target"] = box(x0, y0, x1, y1)  # the area to face
    # how far the cutter body reaches past the area's edge: default one radius (centre on the edge); 0 puts the
    # cutter's edge flush with the area's edge, so nothing outside it is touched
    overhang = float(op.get("overhang", dia / 2))
    if not 0 <= overhang <= dia:
        raise ValueError(f"{op['id']}: overhang must be between 0 and the tool diameter ({dia:g} mm)")
    d = overhang - dia / 2  # cutter-centre rectangle = the area moved by d (inward when d < 0)
    x0, y0, x1, y1 = x0 - d, y0 - d, x1 + d, y1 + d
    wc, hc = x1 - x0, y1 - y0
    if wc <= 0 or hc <= 0:
        raise ValueError(f"{op['id']}: the region to face is smaller than the tool")
    plan.regions["cleared"] = box(x0, y0, x1, y1).buffer(dia / 2, join_style="mitre")  # swept by the body

    stepover = float(op.get("stepover", 0.5))
    if not 0.0 < stepover <= 1.0:
        raise ValueError(f"{op['id']}: stepover must be in (0, 1]")
    stepdown = float(op.get("stepdown", min(tool.max_doc_mm or 0.5, 0.5)))
    n = max(1, math.ceil(trim / stepdown - 1e-9))
    inc = trim / n
    levels = [-inc * i for i in range(1, n + 1)]
    levels[-1] = -trim  # the last pass is exactly -depth

    pitch = stepover * dia
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    swap = hc > wc
    big_a, big_b = max(wc, hc) / 2.0, min(wc, hc) / 2.0  # half-sizes of the centre rectangle, A >= B
    mirror = not op.get("conventional", False)
    ccw = (int(mirror) + int(swap)) % 2 == 0
    corner_cap = dia
    rhos = _radii(big_b, pitch)

    def world(u: float, v: float) -> tuple[float, float]:
        if mirror:
            v = -v
        return (cx + v, cy + u) if swap else (cx + u, cy + v)

    cur = [0.0, 0.0]

    def line_to(u: float, v: float, z: float) -> None:
        b.line(*world(u, v), z)

    def arc_to(u0, v0, u1, v1, uc, vc, z) -> None:
        x1_, y1_ = world(u1, v1)
        xc, yc = world(uc, vc)
        b.arc(x1_, y1_, z, xc, yc, not ccw)

    def rounded_loop(rho: float, z: float) -> None:  # one turn of the spiral (see pocket.emit_gcode)
        a, bb = (big_a - big_b) + rho, rho
        c = min(rho, corner_cap)
        s_, t_ = a - c, bb - c
        corners = [
            ((s_, -bb), (a, -t_), (s_, -t_)),
            ((a, t_), (s_, bb), (s_, t_)),
            ((-s_, bb), (-a, t_), (-s_, t_)),
            ((-a, -t_), (-s_, -bb), (-s_, -t_)),
        ]
        for (u0, v0), (u1, v1), (uc, vc) in corners:
            if math.hypot(u0 - cur[0], v0 - cur[1]) > 1e-6:
                line_to(u0, v0, z)
            if c > 1e-6:
                arc_to(u0, v0, u1, v1, uc, vc, z)
            else:
                line_to(u1, v1, z)
            cur[0], cur[1] = u1, v1
        if abs(cur[0]) > 1e-6 or abs(cur[1] + bb) > 1e-6:
            line_to(0.0, -bb, z)
        cur[0], cur[1] = 0.0, -bb

    r_h = rhos[0]
    mode = _entry_mode(op, "helix", ("helix", "drop"))
    ramp_deg = float(op.get("ramp_deg", 5.0))
    if not 0.5 <= ramp_deg <= 90.0:
        raise ValueError(f"{op['id']}: ramp_deg must be between 0.5 and 90, got {ramp_deg:g}")
    z_prev = 0.0  # Z0 = highest spot, so the first level starts in air / at the surface
    sx, sy = world(0.0, -r_h)
    wcx, wcy = world(0.0, 0.0)
    for i, z in enumerate(levels, 1):
        b.group(f"level {i}/{n} (Z{z:.2f})", "pass")
        if mode == "helix":  # down to this level on a helix round the middle, starting where the spiral starts
            b.helix_down(wcx, wcy, r_h, z_prev, z, ramp_deg, cw=not ccw, start_angle=math.atan2(sy - wcy, sx - wcx), z_clear=z_prev + 0.5)
        else:
            b.drop(sx, sy, z_prev + 0.5, z)
        z_prev = z
        cur[0], cur[1] = 0.0, -r_h
        for rho in rhos:
            rounded_loop(rho, z)
        for u, v in [(big_a, -big_b), (big_a, big_b), (-big_a, big_b), (-big_a, -big_b), (0.0, -big_b)]:
            line_to(u, v, z)  # sharp perimeter pass squares up the corners
        b.retract()

    plan.params["levels"] = [round(v, 4) for v in levels]
    plan.notes.append(
        f"{n} level(s) from Z0 to Z-{trim:g} ({inc:.2f} mm each), stepover {pitch:.2f} mm, "
        f"region {x1 - x0:.0f} x {y1 - y0:.0f} mm; the cutter body reaches {overhang:g} mm past the region edge"
    )
    plan.notes.append(
        "Set Z0 on the HIGHEST spot before this op; afterwards re-touch Z0 on the faced surface "
        "before the next op (this op is the only one that works from the unfaced Z0)"
    )
    t = plan.stats()["est_minutes"]
    if t > 60:
        plan.warnings.append(f"facing takes about {t:.0f} min with a {dia:g} mm cutter; use a larger tool or a smaller region")
    if trim > tool.flute_length_mm:
        plan.warnings.append(f"depth {trim:g} mm exceeds the tool's flute length ({tool.flute_length_mm:g} mm)")
    return plan


# --- Roundover -------------------------------------------------------------------------


def _ramped_loop(
    b: Builder, loop, z_from: float, z: float, ramp: float, advance: float, first_step: bool,
    floor_fn=None, marks_extra=(),
) -> None:
    """Cut a closed loop going from ``z_from`` down to ``z`` along its first ``ramp`` mm, never plunging.

    The loop is run once with z falling linearly over the ramp, then the ramp stretch is cut again at full depth, so
    the pass finishes the ramp as it closes the loop. The pass carries on along its own (already cut) path until it is
    ``advance`` mm past where it started; that is where the next step begins, so the ramps are spread out along the
    edge instead of stacking up in one place.

    ``floor_fn(s)`` (tabs) is the shallowest z allowed at distance ``s`` along ``loop``; ``marks_extra`` are the
    distances where it changes slope, so the loop is split exactly there."""
    start = pth.seg_start(loop[0])
    if first_step:
        b.move_to_xy(*start)
        b.rapid(start[0], start[1], z_from)  # z_from is the clearance height: the first ramp starts there
    elif b.pos is not None and math.dist(b.pos[:2], start) > 1e-6:
        b.line(start[0], start[1], z_from)  # small sideways link at the previous depth
    total = pth.chain_len(loop)
    ramp = min(ramp, total / 2.0)
    advance = min(max(advance, ramp), total / 2.0)

    def z_at(sv: float) -> float:
        r = z if ramp <= 1e-9 else z_from + (z - z_from) * min(1.0, sv / ramp)
        return r if floor_fn is None else max(r, floor_fn(sv))

    def z_full(sv: float) -> float:
        return z if floor_fn is None else max(z, floor_fn(sv))

    if ramp <= 1e-9 and b.pos is not None and b.pos[2] > z + 1e-9:
        b.plunge_to(z)
    marks = [m for m in (ramp, advance, *marks_extra) if m > 1e-9]
    pieces = pth.split_at(loop, marks)
    for piece, _s0, s1 in pieces:
        _emit_seg(b, piece, z_at(s1))
    for piece, _s0, s1 in pieces:  # again at full depth: finishes the ramp, then moves on to the next start
        if s1 > advance + 1e-9:
            break
        _emit_seg(b, piece, z_full(s1))


def plan_roundover(op: dict, ctx: Context, prior: dict[str, OpPlan]) -> OpPlan:
    tool = ctx.tool(op)
    if tool.type != "ball_nose":
        raise ValueError(f"{op['id']}: roundover needs a ball_nose tool, got {tool.type}")
    plan, b = _new_plan(op, ctx, tool, op.get("label") or f"Roundover R{op.get('radius')} on {op.get('layer')}")
    R = float(op["radius"])
    rb = tool.diameter_mm / 2
    if R + rb > ctx.thickness:
        plan.warnings.append(f"roundover radius + ball radius ({R + rb:.1f} mm) exceeds stock thickness {ctx.thickness} mm")
    chains = _finishing_chains(op, ctx, "round over")
    shapes = _poly(chains)
    plan.regions["target"] = shapes
    step_deg = float(op.get("step_deg", 5.0))
    n = max(2, math.ceil(90.0 / step_deg))
    spots = []
    for k in range(1, n + 1):  # theta=0 only touches the surface; start one step in
        th = math.radians(90.0 * k / n)
        dist = R - (R + rb) * math.sin(th)  # tool-centre offset inside the edge (negative = outside)
        z = -R + (R + rb) * math.cos(th) - rb
        spots.append((th, dist, z))
    conventional = bool(op.get("conventional", False))
    mode = _entry_mode(op, "ramp", ("ramp", "drop"))
    ramp_deg = float(op.get("ramp_deg", 45.0))
    if not 1.0 <= ramp_deg <= 90.0:
        raise ValueError(f"{op['id']}: ramp_deg must be between 1 and 90, got {ramp_deg:g}")
    if mode == "drop":
        ramp_deg = 90.0
    # every offset is computed before any move is written, so an unsupported shape aborts the whole operation
    steps = [[_offset(op, c, dist) for c in chains] for _th, dist, _z in spots]
    clearance = min(ctx.z_safe, 0.5)
    zs = [clearance] + [z for _th, _dist, z in spots]  # the first ramp comes down from just above the surface
    ramp_len = [(zs[k] - zs[k + 1]) / math.tan(math.radians(ramp_deg)) if ramp_deg < 90 else 0.0 for k in range(len(spots))]
    for ci in range(len(chains)):
        loops = [_oriented(steps[k][ci], conventional) for k in range(len(spots))]
        straight = max((s for s in loops[0] if isinstance(s, pth.Line)), key=pth.seg_len, default=None)
        total = pth.chain_len(loops[0])
        if straight is not None:
            usable = pth.seg_len(straight) - 2.0 - max(ramp_len)
            spacing = usable / max(1, len(spots) - 1)  # spread the ramps over the whole straight edge
            if usable <= 0:
                plan.warnings.append(
                    f"contour {ci + 1}: the longest straight edge ({pth.seg_len(straight):.1f} mm) is too short to space "
                    "the ramps; they bunch together and may run round the corners"
                )
                spacing = 0.01 * total
        else:
            spacing = 0.01 * total  # no straight edge: move each ramp on by 1% of the contour
            plan.warnings.append(f"contour {ci + 1} has no straight edge; ramps are spaced by 1% of its length instead")
        for k, (th, _dist, z) in enumerate(spots):
            b.group(f"step {k + 1}/{len(spots)} ({math.degrees(th):.0f} deg)", "step")
            loop = loops[k]
            if k == 0:
                if straight is not None:
                    loop = pth.rotate_start(loop, pth.seg_pt(straight, min(0.5, 1.0 / pth.seg_len(straight))))
                elif b.pos:
                    loop = pth.rotate_start(loop, b.pos[:2])
            else:
                loop = pth.rotate_start(loop, b.pos[:2])
            _ramped_loop(b, loop, zs[k], z, ramp_len[k], spacing, first_step=(k == 0))
        b.retract()
    plan.regions["toolpath"] = shapes.buffer(R, join_style="round")
    plan.notes.append(
        f"R{R} edge with a {tool.diameter_mm} mm ball: {len(spots)} contour steps of {90 / n:.1f} deg "
        f"(scallop ~{((R + rb) * math.radians(90 / n)) ** 2 / (8 * rb):.3f} mm); run BEFORE the profile cut"
    )
    return plan


PLANNERS = {
    "facing": plan_facing,
    "vcarve": plan_vcarve,
    "pocket": plan_pocket,
    "profile": plan_profile,
    "roundover": plan_roundover,
}
