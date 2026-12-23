"""Planar contours made of straight lines and circular arcs, with exact offsetting.

Shapely stores only straight segments, so an arc that goes through it comes out as a polyline and has to be
guessed back as arcs afterwards. The finishing operations (profile, roundover) instead keep the geometry as
:class:`Line` / :class:`Arc` segments from the SVG all the way to the G-code:

* an SVG ``A`` arc (or a circle / rounded rectangle) is already an exact :class:`Arc`;
* a cubic Bezier is converted once, within a stated tolerance, to a chain of tangent-continuous arcs (biarcs);
* a line offsets to a parallel line and an arc to a concentric arc, so :func:`offset_chain` is exact;
* nodes that are not tangent get a round join (outside of the turn) or a trim (inside of it).

When the offset cannot be built reliably (an arc collapses, a segment is consumed, the offset curve comes
closer to the shape than the offset distance, or crosses itself) :class:`UnsupportedGeometry` is raised. There
is no silent fallback to a polygon engine.

A *chain* is a closed ``list[Line | Arc]``; chains used here are normalised counter-clockwise, so the left of
the direction of travel is the inside of the shape.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

TAU = 2.0 * math.pi
_EPS = 1e-9


class UnsupportedGeometry(ValueError):
    """The contour cannot be handled analytically; the operation must not guess."""


@dataclass(frozen=True)
class Line:
    x0: float
    y0: float
    x1: float
    y1: float


@dataclass(frozen=True)
class Arc:
    """Circle arc about (cx, cy): starts at angle ``a0`` and sweeps ``sw`` radians (counter-clockwise > 0)."""

    cx: float
    cy: float
    r: float
    a0: float
    sw: float


Seg = Line | Arc
Chain = list


# --- segment primitives -----------------------------------------------------------------------------


def seg_len(s: Seg) -> float:
    return math.hypot(s.x1 - s.x0, s.y1 - s.y0) if isinstance(s, Line) else s.r * abs(s.sw)


def seg_pt(s: Seg, u: float) -> tuple[float, float]:
    if isinstance(s, Line):
        return (s.x0 + (s.x1 - s.x0) * u, s.y0 + (s.y1 - s.y0) * u)
    a = s.a0 + s.sw * u
    return (s.cx + s.r * math.cos(a), s.cy + s.r * math.sin(a))


def seg_start(s: Seg) -> tuple[float, float]:
    return seg_pt(s, 0.0)


def seg_end(s: Seg) -> tuple[float, float]:
    return seg_pt(s, 1.0)


def seg_dir(s: Seg, u: float) -> tuple[float, float]:
    """Unit tangent in the direction of travel."""
    if isinstance(s, Line):
        L = seg_len(s)
        return ((s.x1 - s.x0) / L, (s.y1 - s.y0) / L)
    a = s.a0 + s.sw * u
    k = 1.0 if s.sw > 0 else -1.0
    return (-math.sin(a) * k, math.cos(a) * k)


def seg_sub(s: Seg, u0: float, u1: float) -> Seg:
    if isinstance(s, Line):
        a, b = seg_pt(s, u0), seg_pt(s, u1)
        return Line(a[0], a[1], b[0], b[1])
    return Arc(s.cx, s.cy, s.r, s.a0 + s.sw * u0, s.sw * (u1 - u0))


def seg_rev(s: Seg) -> Seg:
    if isinstance(s, Line):
        return Line(s.x1, s.y1, s.x0, s.y0)
    return Arc(s.cx, s.cy, s.r, s.a0 + s.sw, -s.sw)


def reverse(chain: Chain) -> Chain:
    return [seg_rev(s) for s in reversed(chain)]


def chain_len(chain: Chain) -> float:
    return sum(seg_len(s) for s in chain)


def signed_area(chain: Chain) -> float:
    """Exact signed area (positive = counter-clockwise)."""
    a = 0.0
    for s in chain:
        if isinstance(s, Line):
            a += s.x0 * s.y1 - s.x1 * s.y0
        else:
            x0, y0 = seg_start(s)
            x1, y1 = seg_end(s)
            a += s.r * s.r * s.sw + s.cx * (y1 - y0) - s.cy * (x1 - x0)
    return a / 2.0


def ccw(chain: Chain) -> Chain:
    return chain if signed_area(chain) >= 0 else reverse(chain)


def flatten(chain: Chain, sag: float = 0.01) -> list[tuple[float, float]]:
    """Closed polyline (first point repeated at the end) within ``sag`` mm of the chain. For display / checks."""
    pts = [seg_start(chain[0])]
    for s in chain:
        if isinstance(s, Line):
            pts.append(seg_end(s))
        else:
            step = 2.0 * math.acos(max(0.0, 1.0 - sag / s.r)) if s.r > sag else math.pi / 2
            n = max(2, math.ceil(abs(s.sw) / max(step, 1e-3)))
            pts += [seg_pt(s, k / n) for k in range(1, n + 1)]
    pts[-1] = pts[0]  # the chain is closed: snap away float dust that GEOS would read as a self-intersection
    return pts


def _arc_u(a: Arc, p: tuple[float, float]) -> float:
    """Parameter of the point of the circle nearest ``p`` along the arc (0..1 inside the sweep)."""
    ang = math.atan2(p[1] - a.cy, p[0] - a.cx)
    rel = (ang - a.a0) % TAU if a.sw > 0 else (a.a0 - ang) % TAU
    if rel > TAU - 1e-9:
        rel -= TAU
    return rel / abs(a.sw)


def _line_u(s: Line, p) -> float:
    dx, dy = s.x1 - s.x0, s.y1 - s.y0
    return ((p[0] - s.x0) * dx + (p[1] - s.y0) * dy) / (dx * dx + dy * dy)


def seg_u(s: Seg, p) -> float:
    return _line_u(s, p) if isinstance(s, Line) else _arc_u(s, p)


def split_at(chain: Chain, lengths: list[float]) -> list[tuple[Seg, float, float]]:
    """Split ``chain`` at the given distances along it; returns ``(piece, s_start, s_end)`` in order."""
    marks = sorted(set(lengths))
    out, c0 = [], 0.0
    for s in chain:
        L = seg_len(s)
        c1 = c0 + L
        cuts = [0.0] + [(m - c0) / L for m in marks if c0 + 1e-9 < m < c1 - 1e-9] + [1.0]
        for a, b in zip(cuts, cuts[1:], strict=False):
            out.append((seg_sub(s, a, b), c0 + a * L, c0 + b * L))
        c0 = c1
    return out


def rotate_by(chain: Chain, dist: float) -> Chain:
    """The same closed chain re-started ``dist`` mm further along it."""
    total = chain_len(chain)
    dist %= total
    if dist < 1e-9:
        return list(chain)
    pieces = split_at(chain, [dist])
    return [p for p, s0, _ in pieces if s0 >= dist - 1e-9] + [p for p, s0, s1 in pieces if s1 <= dist + 1e-9]


def rotate_start(chain: Chain, p: tuple[float, float]) -> Chain:
    """The same closed chain re-started at the point of it nearest ``p`` (the segment is split there)."""
    best = (math.inf, 0, 0.0)
    for i, s in enumerate(chain):
        if isinstance(s, Line):
            u = min(1.0, max(0.0, _line_u(s, p)))
        else:
            u = _arc_u(s, p)
            if not 0.0 <= u <= 1.0:
                u = 0.0 if math.dist(p, seg_start(s)) <= math.dist(p, seg_end(s)) else 1.0
        d = math.dist(p, seg_pt(s, u))
        if d < best[0] - 1e-12:
            best = (d, i, u)
    _, i, u = best
    s = chain[i]
    head, tail = chain[:i], chain[i + 1 :]
    first = [seg_sub(s, u, 1.0)] if u < 1.0 - 1e-9 else []
    last = [seg_sub(s, 0.0, u)] if u > 1e-9 else []
    return first + tail + head + last


# --- distance helpers (numpy, vectorised) ---------------------------------------------------------------


def _dist_to_seg(pts, s: Seg):
    import numpy as np

    px, py = pts[:, 0], pts[:, 1]
    if isinstance(s, Line):
        dx, dy = s.x1 - s.x0, s.y1 - s.y0
        t = np.clip(((px - s.x0) * dx + (py - s.y0) * dy) / (dx * dx + dy * dy), 0.0, 1.0)
        return np.hypot(px - (s.x0 + t * dx), py - (s.y0 + t * dy))
    ang = np.arctan2(py - s.cy, px - s.cx)
    rel = np.mod(ang - s.a0, TAU) if s.sw > 0 else np.mod(s.a0 - ang, TAU)
    rel = np.where(rel > TAU - 1e-9, rel - TAU, rel)
    inside = rel <= abs(s.sw)
    radial = np.abs(np.hypot(px - s.cx, py - s.cy) - s.r)
    x0, y0 = seg_start(s)
    x1, y1 = seg_end(s)
    ends = np.minimum(np.hypot(px - x0, py - y0), np.hypot(px - x1, py - y1))
    return np.where(inside, radial, ends)


def _sample(chain: Chain, step: float):
    import numpy as np

    pts = []
    for s in chain:
        n = max(2, math.ceil(seg_len(s) / step))
        pts += [seg_pt(s, k / n) for k in range(n + 1)]
    return np.array(pts)


# --- cubic Bezier -> arcs (biarcs) -----------------------------------------------------------------------


def _unit(x: float, y: float):
    n = math.hypot(x, y)
    return None if n < 1e-12 else (x / n, y / n)


def _arc_from_tangent(p, t, q) -> Seg | None:
    """Arc (or line) that starts at ``p`` heading ``t`` and ends at ``q``."""
    cx, cy = q[0] - p[0], q[1] - p[1]
    L = math.hypot(cx, cy)
    if L < 1e-12:
        return None
    phi = math.atan2(t[0] * cy - t[1] * cx, t[0] * cx + t[1] * cy)
    if abs(math.sin(phi)) < 1e-9 and math.cos(phi) > 0:
        return Line(p[0], p[1], q[0], q[1])
    if abs(phi) > math.pi / 2 + 1e-9:  # more than a half circle: let the caller subdivide instead
        return None
    R = L / (2.0 * math.sin(phi))
    cen = (p[0] + (-t[1]) * R, p[1] + t[0] * R)
    return Arc(cen[0], cen[1], abs(R), math.atan2(p[1] - cen[1], p[0] - cen[0]), 2.0 * phi)


def _biarc(p0, p1, t0, t1) -> list[Seg] | None:
    """G1 biarc from p0 (heading t0) to p1 (heading t1); the joint is the midpoint of the 'equal legs' tangent
    intersection (Bolton). None when the construction degenerates."""
    vx, vy = p1[0] - p0[0], p1[1] - p0[1]
    c = vx * vx + vy * vy
    if c < 1e-18:
        return None
    vt = vx * (t0[0] + t1[0]) + vy * (t0[1] + t1[1])
    a = 2.0 * (1.0 - (t0[0] * t1[0] + t0[1] * t1[1]))
    if a < 1e-10:
        if vt <= 1e-12:
            return None
        d = c / (2.0 * vt)
    else:
        d = (math.sqrt(vt * vt + a * c) - vt) / a
    if not math.isfinite(d) or d <= 0:
        return None
    c0 = (p0[0] + d * t0[0], p0[1] + d * t0[1])
    c1 = (p1[0] - d * t1[0], p1[1] - d * t1[1])
    j = ((c0[0] + c1[0]) / 2.0, (c0[1] + c1[1]) / 2.0)
    first = _arc_from_tangent(p0, t0, j)
    back = _arc_from_tangent(p1, (-t1[0], -t1[1]), j)
    if first is None or back is None:
        return None
    return [first, seg_rev(back)]


def _bez(p0, p1, p2, p3, t: float):
    u = 1.0 - t
    return (
        u**3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t**3 * p3[0],
        u**3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t**3 * p3[1],
    )


def _split_bez(p0, p1, p2, p3):
    m = lambda a, b: ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)  # noqa: E731
    a, b, c = m(p0, p1), m(p1, p2), m(p2, p3)
    d, e = m(a, b), m(b, c)
    f = m(d, e)
    return (p0, a, d, f), (f, e, c, p3)


def cubic_to_segments(p0, p1, p2, p3, tol: float = 0.005, _depth: int = 0) -> list[Seg]:
    """Approximate a cubic Bezier by lines/arcs, tangent-continuous, within ``tol`` mm."""
    import numpy as np

    t0 = _unit(p1[0] - p0[0], p1[1] - p0[1]) or _unit(p2[0] - p0[0], p2[1] - p0[1]) or _unit(p3[0] - p0[0], p3[1] - p0[1])
    t1 = _unit(p3[0] - p2[0], p3[1] - p2[1]) or _unit(p3[0] - p1[0], p3[1] - p1[1]) or _unit(p3[0] - p0[0], p3[1] - p0[1])
    if t0 is None or t1 is None:
        return []  # a point
    samples = np.array([_bez(p0, p1, p2, p3, k / 48.0) for k in range(49)])

    def err(segs) -> float:
        return float(np.min([_dist_to_seg(samples, s) for s in segs], axis=0).max())

    line = [Line(p0[0], p0[1], p3[0], p3[1])]
    if err(line) <= tol:
        return line
    segs = _biarc(p0, p3, t0, t1)
    if segs is not None and err(segs) <= tol:
        return segs
    if _depth >= 14:
        raise UnsupportedGeometry(f"cannot approximate a Bezier near ({p0[0]:.2f}, {p0[1]:.2f}) by arcs within {tol} mm")
    a, b = _split_bez(p0, p1, p2, p3)
    return cubic_to_segments(*a, tol, _depth + 1) + cubic_to_segments(*b, tol, _depth + 1)


# --- SVG -> chains ---------------------------------------------------------------------------------------


def chains_from_shape(shape, flip, tol: float = 0.005) -> list[tuple[Chain, bool]]:
    """Convert a svgelements shape to ``(chain, explicitly_closed)`` per subpath, keeping lines and circular
    arcs exact. ``flip(x, y)`` maps SVG page mm to machine mm (and so reverses arc sense)."""
    out: list[tuple[Chain, bool]] = []
    cur: list[Seg] = []
    start = None

    def finish(closed_explicit: bool):
        nonlocal cur, start
        if cur and start is not None:
            e = seg_end(cur[-1])
            returns = math.dist(e, start) <= 1e-6
            if not returns:
                cur.append(Line(e[0], e[1], start[0], start[1]))
            out.append((cur, closed_explicit or returns))
        cur, start = [], None

    for seg in shape.segments():
        name = type(seg).__name__
        if name == "Move":
            finish(False)
            start = flip(float(seg.end.x), float(seg.end.y))
            continue
        if name == "Close":
            finish(True)
            continue
        p0 = flip(float(seg.start.x), float(seg.start.y))
        p1 = flip(float(seg.end.x), float(seg.end.y))
        if start is None:
            start = p0
        if name == "Line":
            if math.dist(p0, p1) > _EPS:
                cur.append(Line(p0[0], p0[1], p1[0], p1[1]))
        elif name == "Arc":
            cur += _arc_segments(seg, flip, tol)
        elif name == "CubicBezier":
            c1 = flip(float(seg.control1.x), float(seg.control1.y))
            c2 = flip(float(seg.control2.x), float(seg.control2.y))
            cur += cubic_to_segments(p0, c1, c2, p1, tol)
        elif name == "QuadraticBezier":
            q = flip(float(seg.control.x), float(seg.control.y))
            c1 = (p0[0] + 2 / 3 * (q[0] - p0[0]), p0[1] + 2 / 3 * (q[1] - p0[1]))
            c2 = (p1[0] + 2 / 3 * (q[0] - p1[0]), p1[1] + 2 / 3 * (q[1] - p1[1]))
            cur += cubic_to_segments(p0, c1, c2, p1, tol)
        else:
            raise UnsupportedGeometry(f"unsupported SVG segment {name}")
    finish(False)
    return out


def _arc_segments(seg, flip, tol: float) -> list[Seg]:
    rx, ry = float(seg.rx), float(seg.ry)
    if abs(rx - ry) <= 1e-6 * max(rx, ry, 1.0):
        c = flip(float(seg.center.x), float(seg.center.y))
        s = flip(float(seg.start.x), float(seg.start.y))
        e = flip(float(seg.end.x), float(seg.end.y))
        a0 = math.atan2(s[1] - c[1], s[0] - c[0])
        sw = -float(seg.sweep)  # flipping Y reverses the sense of rotation
        end = (c[0] + rx * math.cos(a0 + sw), c[1] + rx * math.sin(a0 + sw))
        if math.dist(end, e) <= 1e-4 * max(1.0, rx) and abs(sw) > _EPS:
            return [Arc(c[0], c[1], rx, a0, sw)]
    # elliptical / rotated: approximate by cubics, then by arcs
    out: list[Seg] = []
    for cb in seg.as_cubic_curves():
        pts = [flip(float(q.x), float(q.y)) for q in (cb.start, cb.control1, cb.control2, cb.end)]
        out += cubic_to_segments(*pts, tol)
    return out


# --- offsetting --------------------------------------------------------------------------------------------


def _offset_seg(s: Seg, d: float, where: str) -> Seg:
    if isinstance(s, Line):
        L = seg_len(s)
        nx, ny = -(s.y1 - s.y0) / L, (s.x1 - s.x0) / L  # left normal
        return Line(s.x0 + nx * d, s.y0 + ny * d, s.x1 + nx * d, s.y1 + ny * d)
    r = s.r - d if s.sw > 0 else s.r + d  # left of a ccw arc is toward the centre
    if r <= 1e-6:
        raise UnsupportedGeometry(
            f"offset {d:+.3f} mm collapses an arc of radius {s.r:.3f} mm near ({seg_start(s)[0]:.2f}, {seg_start(s)[1]:.2f})"
        )
    return Arc(s.cx, s.cy, r, s.a0, s.sw)


def _intersections(a: Seg, b: Seg) -> list[tuple[float, float]]:
    if isinstance(a, Line) and isinstance(b, Line):
        ux, uy = a.x1 - a.x0, a.y1 - a.y0
        vx, vy = b.x1 - b.x0, b.y1 - b.y0
        den = ux * vy - uy * vx
        if abs(den) < 1e-12:
            return []
        t = ((b.x0 - a.x0) * vy - (b.y0 - a.y0) * vx) / den
        return [(a.x0 + t * ux, a.y0 + t * uy)]
    if isinstance(a, Arc) and isinstance(b, Line):
        return _line_circle(b, a)
    if isinstance(a, Line) and isinstance(b, Arc):
        return _line_circle(a, b)
    d = math.hypot(b.cx - a.cx, b.cy - a.cy)
    if d < 1e-12 or d > a.r + b.r + 1e-9 or d < abs(a.r - b.r) - 1e-9:
        return []
    x = (d * d + a.r * a.r - b.r * b.r) / (2 * d)
    h = math.sqrt(max(0.0, a.r * a.r - x * x))
    ex, ey = (b.cx - a.cx) / d, (b.cy - a.cy) / d
    mx, my = a.cx + ex * x, a.cy + ey * x
    return [(mx - ey * h, my + ex * h), (mx + ey * h, my - ex * h)] if h > 1e-12 else [(mx, my)]


def _line_circle(ln: Line, ar: Arc) -> list[tuple[float, float]]:
    L = seg_len(ln)
    ux, uy = (ln.x1 - ln.x0) / L, (ln.y1 - ln.y0) / L
    fx, fy = ln.x0 - ar.cx, ln.y0 - ar.cy
    b = fx * ux + fy * uy
    disc = b * b - (fx * fx + fy * fy - ar.r * ar.r)
    if disc < 0:
        return []
    sq = math.sqrt(disc)
    ts = [-b - sq, -b + sq] if sq > 1e-12 else [-b]
    return [(ln.x0 + t * ux, ln.y0 + t * uy) for t in ts]


def offset_chain(chain: Chain, d: float) -> Chain:
    """Closed chain offset by ``d`` mm to the left (``d < 0``: right). Raises :class:`UnsupportedGeometry`."""
    if abs(d) < 1e-12:
        return list(chain)
    n = len(chain)
    off = [_offset_seg(s, d, "") for s in chain]
    lo, hi = [0.0] * n, [1.0] * n
    joins: list[Seg | None] = [None] * n
    for i in range(n):
        j = (i + 1) % n
        e, s = seg_end(off[i]), seg_start(off[j])
        if math.dist(e, s) < 1e-6:
            continue  # tangent-continuous node: the offsets already meet
        node = seg_end(chain[i])
        t0, t1 = seg_dir(chain[i], 1.0), seg_dir(chain[j], 0.0)
        cross, dot = t0[0] * t1[1] - t0[1] * t1[0], t0[0] * t1[0] + t0[1] * t1[1]
        if cross * d < 0:  # the corner turns away from the offset side: a gap, closed with a round join
            sw = math.atan2(cross, dot)
            if abs(sw) * abs(d) < 0.01:
                joins[i] = Line(e[0], e[1], s[0], s[1])
            else:
                joins[i] = Arc(node[0], node[1], abs(d), math.atan2(e[1] - node[1], e[0] - node[0]), sw)
            continue
        # the corner turns toward the offset side: the offsets overlap, trim them to their intersection
        best = None
        for p in _intersections(off[i], off[j]):
            ui, uj = seg_u(off[i], p), seg_u(off[j], p)
            ei = 1e-7 / max(seg_len(off[i]), 1e-9)
            ej = 1e-7 / max(seg_len(off[j]), 1e-9)
            if -ei <= ui <= 1 + ei and -ej <= uj <= 1 + ej:
                dn = math.dist(p, node)
                if best is None or dn < best[0]:
                    best = (dn, ui, uj)
        if best is None:
            raise UnsupportedGeometry(
                f"offset {d:+.3f} mm consumes a segment at the corner near ({node[0]:.2f}, {node[1]:.2f}); "
                "the feature is smaller than the offset"
            )
        hi[i] = min(hi[i], max(0.0, min(1.0, best[1])))
        lo[j] = max(lo[j], max(0.0, min(1.0, best[2])))
    out: Chain = []
    for i in range(n):
        if hi[i] - lo[i] <= 1e-9:
            p = seg_start(chain[i])
            raise UnsupportedGeometry(
                f"offset {d:+.3f} mm removes a whole segment near ({p[0]:.2f}, {p[1]:.2f}); the feature is smaller than the offset"
            )
        out.append(seg_sub(off[i], lo[i], hi[i]))
        if joins[i] is not None:
            out.append(joins[i])
    check_offset(chain, out, d)
    return out


def check_offset(orig: Chain, off: Chain, d: float, tol: float = 5e-4) -> None:
    """Every point of a correct offset is exactly |d| from the original contour, and it must not cross itself."""
    import numpy as np

    e, s = seg_end(off[-1]), seg_start(off[0])
    if math.dist(e, s) > 1e-5:
        raise UnsupportedGeometry(f"offset {d:+.3f} mm does not close ({math.dist(e, s):.4f} mm gap)")
    pts = _sample(off, 0.2)
    dist = np.min([_dist_to_seg(pts, s_) for s_ in orig], axis=0)
    bad = np.abs(dist - abs(d)) > tol + 1e-3 * abs(d)
    if bad.any():
        k = int(np.argmax(np.where(bad, np.abs(dist - abs(d)), -1.0)))
        raise UnsupportedGeometry(
            f"offset {d:+.3f} mm is invalid near ({pts[k][0]:.2f}, {pts[k][1]:.2f}): the offset curve is {dist[k]:.3f} mm "
            "from the shape (the shape is too narrow or too detailed for this offset)"
        )
    from shapely.geometry import LinearRing

    if not LinearRing(flatten(off, 0.02)).is_simple:
        raise UnsupportedGeometry(f"offset {d:+.3f} mm crosses itself")


def check_disjoint(chains: list[Chain], what: str) -> None:
    """Several closed contours are only supported when they neither touch, overlap nor nest."""
    from shapely.geometry import Polygon

    polys = [Polygon(flatten(c, 0.02)).buffer(0) for c in chains]
    for i in range(len(polys)):
        for j in range(i + 1, len(polys)):
            if polys[i].intersects(polys[j]):
                raise UnsupportedGeometry(
                    f"{what}: contours {i + 1} and {j + 1} touch, overlap or nest; only separate closed shapes are supported"
                )
