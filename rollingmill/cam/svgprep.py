"""SVG preparation: layer selection and ``<text>`` -> path conversion.

The V-carve reader (and the CAM project code) want an SVG that contains only
the geometry of *one layer*, with every ``<text>`` element already turned into
filled ``<path>`` outlines.  This module does both, in memory, without touching
the source file -- so the design stays editable in Inkscape:

* ``list_layers(svg)``         -> ``[Layer(id, label, hidden)]``
* ``prepare_svg(svg, layer=…)`` -> SVG source (str) with only that layer's
  content, hidden elements removed and text rendered as paths.

A *layer* is an ``inkscape:groupmode="layer"`` group (a plain top-level
``<g id=…>`` also works).  It is selected by id, by exact label, or by a label
prefix such as ``"03"`` / ``"04 Park"``.  ``elements`` / ``exclude`` further
filter the selected layer by element id (e.g. only the ``7`` ``<text>``).

Text support covers what Inkscape writes: ``font-family`` / ``font-weight`` /
``font-style`` / ``font-size``, ``letter-spacing``, ``word-spacing``,
``text-anchor``, per-``<tspan>`` ``x`` / ``y`` / ``dx`` / ``dy``.  Fonts are
found through fontconfig (``fc-match``), shaped with HarfBuzz (kerning) and
outlined with fontTools.  Units are SVG user units (``px`` == user unit).
"""

from __future__ import annotations

import functools
import re
import shutil
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

SVG_NS = "http://www.w3.org/2000/svg"
INK_NS = "http://www.inkscape.org/namespaces/inkscape"
SODI_NS = "http://sodipodi.sourceforge.net/DTD/sodipodi-0.dtd"
XLINK_NS = "http://www.w3.org/1999/xlink"

_NS_REG = {"": SVG_NS, "inkscape": INK_NS, "sodipodi": SODI_NS, "xlink": XLINK_NS}
for _p, _u in _NS_REG.items():
    ET.register_namespace(_p, _u)


def _q(tag: str) -> str:
    return f"{{{SVG_NS}}}{tag}"


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if isinstance(tag, str) else ""


class SvgPrepError(ValueError):
    pass


# --- style handling ----------------------------------------------------------


def _style_dict(el: ET.Element) -> dict[str, str]:
    """Presentation attributes overridden by the inline ``style`` (CSS order)."""
    d: dict[str, str] = {}
    for k, v in el.attrib.items():
        if "}" not in k:
            d[k] = v
    for decl in (el.get("style") or "").split(";"):
        if ":" in decl:
            k, v = decl.split(":", 1)
            d[k.strip()] = v.strip()
    return d


def _is_hidden(el: ET.Element) -> bool:
    s = _style_dict(el)
    return s.get("display", "").strip() == "none" or s.get("visibility", "").strip() == "hidden"


def _unhide(el: ET.Element) -> None:
    style = el.get("style")
    if style:
        decls = [d for d in style.split(";") if d.strip() and d.split(":")[0].strip() != "display"]
        el.set("style", ";".join(decls))
        if not decls:
            del el.attrib["style"]
    if el.get("display") == "none":
        del el.attrib["display"]


# --- layers ------------------------------------------------------------------


@dataclass
class Layer:
    id: str
    label: str
    hidden: bool


def _is_layer(g: ET.Element) -> bool:
    return _local(g.tag) == "g" and g.get(f"{{{INK_NS}}}groupmode") == "layer"


def _top_level_groups(root: ET.Element) -> list[ET.Element]:
    """Layer groups (``inkscape:groupmode=layer``), else plain ``<g>`` children of the root."""
    layers = [g for g in root.iter() if _is_layer(g)]
    if layers:
        return layers
    return [g for g in root if _local(g.tag) == "g"]


def list_layers(svg_path: str | Path) -> list[Layer]:
    root = ET.parse(str(svg_path)).getroot()
    return [
        Layer(g.get("id") or "", g.get(f"{{{INK_NS}}}label") or "", _is_hidden(g))
        for g in _top_level_groups(root)
    ]


def _find_layer(root: ET.Element, name: str) -> ET.Element:
    groups = _top_level_groups(root)

    def label(g):
        return g.get(f"{{{INK_NS}}}label") or ""

    for pick in (
        lambda g: g.get("id") == name,
        lambda g: label(g) == name,
        lambda g: label(g).startswith(name),
        lambda g: label(g).split(" ")[0] == name,
    ):
        hits = [g for g in groups if pick(g)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise SvgPrepError(f"layer {name!r} is ambiguous: {[g.get('id') for g in hits]}")
    avail = ", ".join(f"{g.get('id')} ({label(g)})" for g in groups)
    raise SvgPrepError(f"no layer {name!r} in SVG; layers: {avail}")


# --- text -> path ------------------------------------------------------------

_FC_WEIGHT = [(700, "bold"), (600, "demibold"), (500, "medium"), (300, "light"), (0, "regular")]


def _css_weight(v: str | None) -> int:
    if not v:
        return 400
    v = v.strip().lower()
    if v == "bold":
        return 700
    if v == "normal":
        return 400
    if v in ("bolder",):
        return 700
    if v in ("lighter",):
        return 300
    try:
        return int(float(v))
    except ValueError:
        return 400


def _num(v: str | None, default: float = 0.0) -> float:
    """Parse a CSS length in user units (``px``/unitless; ``mm`` assumed == user unit)."""
    if v is None or v == "":
        return default
    m = re.match(r"\s*(-?[\d.]+(?:e-?\d+)?)\s*([a-z%]*)", v)
    if not m:
        return default
    x = float(m.group(1))
    unit = m.group(2)
    if unit == "pt":
        return x * 96 / 72
    if unit == "em":
        return x  # caller scales by font-size where it matters
    return x


@functools.lru_cache(maxsize=64)
def resolve_font(family: str, weight: int = 400, italic: bool = False, spec: str | None = None):
    """Return (file, index, matched_family) via fontconfig for the CSS font."""
    fc = shutil.which("fc-match")
    if fc is None:
        raise SvgPrepError("fontconfig (fc-match) not found; cannot locate fonts for <text>")
    fam = family.split(",")[0].strip().strip("'\"")
    wname = next(n for w, n in _FC_WEIGHT if weight >= w)
    patterns = []
    if spec:  # inkscape's -inkscape-font-specification, e.g. 'Quattrocento Bold'
        patterns.append(spec.strip("'\" "))
    patterns.append(f"{fam}:{wname}" + (":italic" if italic else ""))
    for pat in patterns:
        out = subprocess.run(
            [fc, "-f", "%{file}\n%{index}\n%{family}\n", pat], capture_output=True, text=True
        ).stdout.split("\n")
        generic = fam.lower() in {"sans-serif", "serif", "monospace", "sans", "cursive", "fantasy"}
        if len(out) >= 3 and out[0] and (generic or fam.lower() in out[2].lower()):
            return out[0], int(out[1] or 0), out[2]
    raise SvgPrepError(
        f"font {fam!r} (weight {weight}) is not installed (fontconfig has no match); "
        "install it or change the <text> font-family"
    )


@dataclass
class _Run:
    text: str
    size: float
    family: str
    weight: int
    italic: bool
    spec: str | None
    letter_spacing: float
    word_spacing: float
    fill: str
    abs_x: float | None
    abs_y: float | None
    dx: float
    dy: float
    anchor: str
    el_id: str | None


def _runs_for_text(text_el: ET.Element) -> list[_Run]:
    def make(el: ET.Element, inherited: dict[str, str], txt: str, first: bool) -> _Run:
        st = dict(inherited)
        st.update(_style_dict(el))
        size = _num(st.get("font-size"), 16.0)
        ls = st.get("letter-spacing", "0")
        ws = st.get("word-spacing", "0")

        def first_num(v):  # SVG x/y lists: use the first value
            if v is None:
                return None
            parts = re.split(r"[\s,]+", v.strip())
            return _num(parts[0]) if parts and parts[0] else None

        return _Run(
            text=txt,
            size=size,
            family=st.get("font-family", "serif"),
            weight=_css_weight(st.get("font-weight")),
            italic=st.get("font-style", "normal") in ("italic", "oblique"),
            spec=st.get("-inkscape-font-specification"),
            letter_spacing=0.0 if ls == "normal" else _num(ls),
            word_spacing=0.0 if ws == "normal" else _num(ws),
            fill=st.get("fill", "#000000"),
            abs_x=first_num(el.get("x")),
            abs_y=first_num(el.get("y")),
            dx=first_num(el.get("dx")) or 0.0,
            dy=first_num(el.get("dy")) or 0.0,
            anchor=st.get("text-anchor", "start"),
            el_id=el.get("id"),
        )

    runs: list[_Run] = []

    def walk(el: ET.Element, inherited: dict[str, str], is_root: bool):
        st = dict(inherited)
        st.update(_style_dict(el))
        if el.text and el.text.strip("\n") != "":
            r = make(el, inherited if is_root else st, el.text, True)
            if not is_root:
                r.abs_x = _first(el.get("x"))
            runs.append(r)
        for ch in el:
            if _local(ch.tag) == "tspan":
                walk(ch, st, False)
                if ch.tail and ch.tail.strip("\n") != "":
                    t = make(el, st, ch.tail, False)
                    t.abs_x = t.abs_y = None
                    t.dx = t.dy = 0.0
                    runs.append(t)
            elif ch.tail and ch.tail.strip("\n") != "":
                t = make(el, st, ch.tail, False)
                t.abs_x = t.abs_y = None
                t.dx = t.dy = 0.0
                runs.append(t)

    def _first(v):
        if v is None:
            return None
        parts = re.split(r"[\s,]+", v.strip())
        return _num(parts[0]) if parts and parts[0] else None

    walk(text_el, {}, True)
    # runs from the <text> element itself inherit its x/y; children override
    tx, ty = _first(text_el.get("x")), _first(text_el.get("y"))
    for i, r in enumerate(runs):
        if r.abs_x is None and i == 0:
            r.abs_x = tx
        if r.abs_y is None and i == 0:
            r.abs_y = ty
    if runs and runs[0].abs_y is None:
        runs[0].abs_y = ty
    return runs


def _layout_run(run: _Run, pen_x: float, pen_y: float):
    """Shape one run; return (glyph outline path-d fragments, new pen x, advance)."""
    import uharfbuzz as hb
    from fontTools.pens.svgPathPen import SVGPathPen
    from fontTools.pens.transformPen import TransformPen

    path, idx, _fam = resolve_font(run.family, run.weight, run.italic, run.spec)
    tt = _load_tt(path, idx)
    gs = tt.getGlyphSet()
    order = tt.getGlyphOrder()
    upem = tt["head"].unitsPerEm
    scale = run.size / upem
    face = _load_hb(path, idx)
    font = hb.Font(face)
    buf = hb.Buffer()
    buf.add_str(run.text.replace("\n", " "))
    buf.guess_segment_properties()
    hb.shape(font, buf, {"kern": True, "liga": run.letter_spacing == 0})
    d_parts: list[str] = []
    x = pen_x
    chars = run.text.replace("\n", " ")
    for info, pos in zip(buf.glyph_infos, buf.glyph_positions, strict=False):
        gname = order[info.codepoint]
        pen = SVGPathPen(gs, ntos=lambda v: f"{v:.4f}".rstrip("0").rstrip("."))
        tp = TransformPen(
            pen,
            (scale, 0, 0, -scale, x + pos.x_offset * scale, pen_y - pos.y_offset * scale),
        )
        gs[gname].draw(tp)
        cmd = pen.getCommands()
        if cmd:
            d_parts.append(cmd)
        x += pos.x_advance * scale + run.letter_spacing
        ch = chars[info.cluster] if info.cluster < len(chars) else ""
        if ch == " ":
            x += run.word_spacing
    return d_parts, x, x - pen_x


@functools.lru_cache(maxsize=16)
def _load_tt(path: str, idx: int):
    from fontTools.ttLib import TTFont

    return TTFont(path, fontNumber=idx, lazy=True)


@functools.lru_cache(maxsize=16)
def _load_hb(path: str, idx: int):
    import uharfbuzz as hb

    return hb.Face(hb.Blob.from_file_path(path), idx)


def text_to_group(text_el: ET.Element) -> ET.Element:
    """Return a ``<g>`` holding one ``<path>`` per text run, positioned like the text."""
    runs = _runs_for_text(text_el)
    # group runs into anchor chunks: a new chunk starts at each absolute x
    chunks: list[list[_Run]] = []
    for r in runs:
        if r.abs_x is not None or not chunks:
            chunks.append([r])
        else:
            chunks[-1].append(r)
    out = ET.Element(_q("g"))
    if text_el.get("id"):
        out.set("id", text_el.get("id"))
    for k in ("transform",):
        if text_el.get(k):
            out.set(k, text_el.get(k))
    pen_x = pen_y = 0.0
    for chunk in chunks:
        r0 = chunk[0]
        if r0.abs_x is not None:
            pen_x = r0.abs_x
        if r0.abs_y is not None:
            pen_y = r0.abs_y
        # pass 1: measure the chunk for text-anchor
        start_x, start_y = pen_x, pen_y
        px, py = pen_x, pen_y
        laid: list[tuple[_Run, list[str], float, float]] = []
        for r in chunk:
            px += r.dx
            py += r.dy
            parts, nx, _adv = _layout_run(r, px, py)
            laid.append((r, parts, px, py))
            px = nx
        width = px - (start_x + chunk[0].dx)
        shift = {"start": 0.0, "middle": -width / 2.0, "end": -width}.get(r0.anchor, 0.0)
        # pass 2: re-layout shifted (cheap; avoids transforming path strings)
        px, py = start_x + shift, start_y
        for r in chunk:
            px += r.dx
            py += r.dy
            parts, nx, _adv = _layout_run(r, px, py)
            p = ET.SubElement(out, _q("path"))
            p.set("d", " ".join(parts))
            p.set("fill", r.fill if r.fill != "none" else "#000000")
            p.set("stroke", "none")
            if r.el_id:
                p.set("id", r.el_id + "_path")
            px = nx
        pen_x, pen_y = px - shift, py
    return out


# --- prepare ------------------------------------------------------------------


def _strip_hidden(parent: ET.Element) -> None:
    for ch in list(parent):
        if _local(ch.tag) in ("defs", "metadata", "namedview"):
            continue
        if _is_hidden(ch):
            parent.remove(ch)
        else:
            _strip_hidden(ch)


def _filter_ids(layer: ET.Element, keep: set[str] | None, drop: set[str]) -> None:
    def prune(el: ET.Element) -> bool:
        """True if el (or a descendant) survives."""
        eid = el.get("id")
        if eid in drop:
            return False
        if keep is not None and eid in keep:
            return True
        kids = [c for c in list(el) if prune(c) is False and not el.remove(c)]  # noqa: F841
        has_kid = len(list(el)) > 0 and any(_local(c.tag) not in ("title", "desc") for c in el)
        if keep is None:
            return True
        return has_kid

    prune(layer)


def _convert_text(root: ET.Element) -> None:
    for parent in list(root.iter()):
        for ch in list(parent):
            if _local(ch.tag) == "text":
                g = text_to_group(ch)
                idx = list(parent).index(ch)
                parent.remove(ch)
                parent.insert(idx, g)


def prepare_svg(
    svg_path: str | Path,
    layer: str | None = None,
    elements: list[str] | None = None,
    exclude: list[str] | None = None,
) -> str:
    """Return SVG markup for ``layer`` (or everything visible) with text as paths."""
    tree = ET.parse(str(svg_path))
    root = tree.getroot()
    if layer is not None:
        target = _find_layer(root, layer)
        _unhide(target)
        for g in _top_level_groups(root):
            if g is not target:
                _drop(root, g)
        # drop any non-layer drawing content outside the selected layer
        for ch in list(root):
            if _local(ch.tag) in ("g", "path", "rect", "circle", "ellipse", "polygon", "polyline", "line", "text", "use"):
                if not _contains(ch, target):
                    root.remove(ch)
    _strip_hidden(root)
    if elements or exclude:
        scope = _find_layer(root, layer) if layer is not None else root
        _filter_ids(scope, set(elements) if elements else None, set(exclude or ()))
    _convert_text(root)
    return ET.tostring(root, encoding="unicode")


def _contains(a: ET.Element, b: ET.Element) -> bool:
    return a is b or any(_contains(c, b) for c in a)


def _drop(root: ET.Element, victim: ET.Element) -> None:
    for parent in root.iter():
        if victim in list(parent):
            parent.remove(victim)
            return
