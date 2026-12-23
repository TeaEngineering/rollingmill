"""SVG layer geometry in machine space (shapely)."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from shapely.geometry import LineString, Polygon
from shapely.ops import unary_union


def svg_size_mm(svg_path: Path) -> tuple[float, float]:
    """Page size in mm from the root ``width``/``height`` (falls back to the viewBox)."""
    root = ET.parse(str(svg_path)).getroot()
    vb = [float(v) for v in re.split(r"[\s,]+", (root.get("viewBox") or "").strip()) if v] or None

    def mm(v: str | None, fallback: float | None) -> float:
        if not v:
            if fallback is None:
                raise ValueError("SVG has neither width/height nor viewBox")
            return fallback
        m = re.match(r"\s*([\d.]+)\s*([a-z%]*)", v)
        x, unit = float(m.group(1)), m.group(2)
        return x * {"mm": 1.0, "cm": 10.0, "in": 25.4, "pt": 25.4 / 72, "px": 25.4 / 96, "": 25.4 / 96}.get(unit, 1.0)

    return mm(root.get("width"), vb[2] if vb else None), mm(root.get("height"), vb[3] if vb else None)


@dataclass
class LayerGeom:
    """Everything an SVG layer contributes, converted to machine mm (Y up)."""

    fills: object  # shapely geometry: union of filled shapes (even-odd per element)
    closed: list[Polygon] = field(default_factory=list)  # closed stroke-only paths as polygons
    lines: list[LineString] = field(default_factory=list)  # open stroke-only paths
    stroke_width: float | None = None  # widest stroke on the layer (mm), for join depths

    @property
    def shapes(self):
        """Polygons for pocket/profile: fills if any, else closed stroke paths."""
        parts = [g for g in ([self.fills] if not self.fills.is_empty else []) + self.closed]
        return unary_union(parts) if parts else Polygon()


def load_layer(
    svg_path: Path,
    page_h: float,
    x0: float,
    y0: float,
    layer: str | None,
    elements: list[str] | None = None,
    exclude: list[str] | None = None,
    tol_mm: float = 0.05,
) -> LayerGeom:
    from rollingmill.ops import vcarve

    opts = vcarve.VCarveOpts(
        page_h_mm=page_h,
        x0=x0,
        y0=y0,
        medial_step_mm=tol_mm,
        stroke_flatten_mm=tol_mm,
        layer=layer,
        elements=elements,
        exclude=exclude,
    )
    _ids, strokes, fill_elems = vcarve.parse_svg_features(svg_path, opts)

    def flip(p):
        return (x0 + p[0], y0 + (page_h - p[1]))

    fill_polys = []
    for _eid, rings in fill_elems:
        acc = Polygon()
        for ring in rings:
            pg = Polygon([flip(p) for p in ring]).buffer(0)  # even-odd across rings of one element
            acc = acc.symmetric_difference(pg)
        if not acc.is_empty:
            fill_polys.append(acc)
    closed: list[Polygon] = []
    lines: list[LineString] = []
    for spec in strokes:
        for sp in spec.subpaths:
            pts = [flip(p) for p in sp]
            if len(pts) >= 4 and abs(pts[0][0] - pts[-1][0]) < 1e-6 and abs(pts[0][1] - pts[-1][1]) < 1e-6:
                closed.append(Polygon(pts).buffer(0))
            elif len(pts) >= 2:
                lines.append(LineString(pts))
    widths = [spec.width_mm for spec in strokes if not spec.is_marker]
    return LayerGeom(
        unary_union(fill_polys) if fill_polys else Polygon(), closed, lines, max(widths) if widths else None
    )


def load_chains(
    svg_path: Path,
    page_h: float,
    x0: float,
    y0: float,
    layer: str | None,
    elements: list[str] | None = None,
    exclude: list[str] | None = None,
) -> list:
    """The closed contours of a layer as exact line/arc chains in machine mm, normalised counter-clockwise.

    Used by the finishing operations (profile, roundover), which keep arcs as arcs instead of going through a
    polygon. Filled shapes count as closed whatever their path ends with; stroke-only paths only when closed.
    A filled element with several sub-paths (counters) is not simple, and the caller's disjointness check
    rejects it."""
    from rollingmill.cam import paths
    from rollingmill.ops import vcarve

    def flip(x: float, y: float) -> tuple[float, float]:
        return (x0 + x, y0 + (page_h - y))

    chains = []
    for _svgelements, e in vcarve._svg_shapes(svg_path, layer, elements, exclude):
        kind = vcarve._classify(e)
        if kind is None:
            continue
        for chain, closed in paths.chains_from_shape(e, flip):
            if (kind == "fill" or closed) and len(chain) >= 2:
                chains.append(paths.ccw(chain))
    return chains
