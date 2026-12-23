"""CAM package: layer selection, <text> rendering, planning, post-processing, lint."""
import json
import math

import pytest

pytest.importorskip("shapely")
pytest.importorskip("svgelements")

from rollingmill.cam import post, svgprep  # noqa: E402
from rollingmill.cam.project import Project  # noqa: E402
from rollingmill.cutjob import load_nc_blocks  # noqa: E402

SVG = """<svg xmlns="http://www.w3.org/2000/svg" xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape"
 width="60mm" height="40mm" viewBox="0 0 60 40">
 <g id="plate" inkscape:groupmode="layer" inkscape:label="01 plate">
  <rect id="r" x="5" y="5" width="50" height="30" rx="4" style="fill:none;stroke:#000;stroke-width:0.5"/>
 </g>
 <g id="groove" inkscape:groupmode="layer" inkscape:label="02 groove">
  <path id="p" d="M 15 20 H 45" style="fill:none;stroke:#000;stroke-width:1.5"/>
  <rect id="fat" x="10" y="8" width="40" height="8" style="fill:#000"/>
 </g>
 <g id="off" inkscape:groupmode="layer" inkscape:label="03 off" style="display:none">
  <circle cx="30" cy="20" r="3"/>
 </g>
</svg>"""


@pytest.fixture
def project(tmp_path):
    (tmp_path / "a.svg").write_text(SVG)
    prj = {
        "svg": "a.svg",
        "output": "nc",
        "stock": {"width": 60, "height": 40, "thickness": 12},
        # self-contained: do not depend on whatever is in the user's ~/.rollingmill/tools.json
        "tools": [
            {"id": "ball_3mm", "name": "3mm ball", "type": "ball_nose", "diameter_mm": 3.0, "length_mm": 38.0,
             "flute_length_mm": 12.0, "shank_diameter_mm": 3.175, "flutes": 2, "firmware_slot": 2,
             "feed_mm_min": 400.0, "plunge_feed_mm_min": 80.0, "spindle_rpm": 12000},
        ],
        "operations": [
            {"id": "carve", "type": "vcarve", "layer": "groove", "tool": "vbit_90", "max_depth": 2},
            {"id": "clear", "type": "pocket", "region": {"from_vcarve": "carve"}, "tool": "end_2mm", "stepdown": 1},
            {"id": "round", "type": "roundover", "layer": "plate", "tool": "ball_3mm", "radius": 2, "step_deg": 15},
            {"id": "cut", "type": "profile", "layer": "plate", "side": "outside", "tool": "end_2mm",
             "depth": "through", "tabs": {"count": 2, "width": 4, "height": 1}},
        ],
    }
    f = tmp_path / "project.json"
    f.write_text(json.dumps(prj))
    return f


def test_list_layers_and_hidden(tmp_path):
    f = tmp_path / "a.svg"
    f.write_text(SVG)
    layers = {la.id: la for la in svgprep.list_layers(f)}
    assert set(layers) == {"plate", "groove", "off"}
    assert layers["off"].hidden and not layers["plate"].hidden


def test_layer_not_found_lists_layers(tmp_path):
    f = tmp_path / "a.svg"
    f.write_text(SVG)
    with pytest.raises(svgprep.SvgPrepError, match="groove"):
        svgprep.prepare_svg(f, layer="nope")


def test_text_becomes_paths(tmp_path):
    f = tmp_path / "t.svg"
    f.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="50mm" height="20mm" viewBox="0 0 50 20">'
        '<text id="t" x="5" y="15" style="font-size:10px;font-family:sans-serif">Hi</text></svg>'
    )
    out = svgprep.prepare_svg(f)
    assert "<text" not in out and "<path" in out


def test_plan_and_write_nc(project):
    prj = Project.load(project)
    plans = prj.plan_all()
    assert prj.errors == {}
    assert [p.id for p in plans] == ["carve", "clear", "round", "cut"]
    carve, clear, round_, cut = plans
    # 8 mm wide slab needs 4 mm depth with a 90 deg bit -> flagged and clamped to 2 mm
    assert carve.warnings and "excess" in carve.regions
    assert min(m.z for m in carve.moves) == pytest.approx(-2.0, abs=1e-6)
    # pocket clears exactly the excess region, to the vcarve's capped depth
    assert clear.regions["cleared"].area > 0
    assert min(m.z for m in clear.moves) == pytest.approx(-2.0)
    # roundover: the ball tip ends R + ball radius down (beside the wall, in waste stock)
    assert min(m.z for m in round_.moves) == pytest.approx(-(2.0 + 1.5), abs=1e-6)
    # through profile cuts past the stock thickness
    assert min(m.z for m in cut.moves) < -12

    files = prj.write_nc()
    assert [f.name for f in files] == ["01_carve.nc", "02_clear.nc", "03_round.nc", "04_cut.nc"]
    for f in files:
        load_nc_blocks(f.read_bytes())  # raises NCLintError on MDX dialect problems


def test_layer_selection_limits_geometry(project):
    prj = Project.load(project)
    ctx = prj.context()
    only_fat = ctx.layer("groove", elements=["fat"])
    assert only_fat.lines == [] and only_fat.fills.area == pytest.approx(40 * 8, rel=1e-3)
    no_fat = ctx.layer("groove", exclude=["fat"])
    assert no_fat.fills.is_empty and len(no_fat.lines) == 1


def test_arc_ij_relative_to_start():
    from rollingmill.cam.ir import Builder, OpPlan
    from rollingmill.tools import load

    tool = next(iter(load()))
    plan = OpPlan("a", "pocket", "a", tool, None, {})
    b = Builder(plan, 5.0, 300.0, 100.0)
    b.rapid(10, 0, 0)
    b.arc(0, 10, 0, 0, 0, False)
    txt = post.emit(plan)
    assert "G03 X0.0 Y10.0 Z0.0 I-10.0 J0.0" in txt
    assert math.isclose(plan.stats()["cut_mm"], 10 * math.pi / 2, abs_tol=0.1)


def test_bounds_warning(project):
    d = json.loads(project.read_text())
    d["stock"].update(width=30, height=20)
    project.write_text(json.dumps(d))
    plans = Project.load(project).plan_all()
    assert any("leaves the stock" in w for p in plans for w in p.warnings)


def test_pocket_stays_inside_permitted_area(project):
    """Arc fitting must not bow a long straight ring edge outside the tool-centre region."""
    from shapely.geometry import Point

    from rollingmill.cam.serve import _arc_pts

    plans = {p.id: p for p in Project.load(project).plan_all()}
    pl = plans["clear"]
    allowed = pl.regions["target"].buffer(-pl.tool.diameter_mm / 2)
    px = py = None
    for m in pl.moves:
        if m.kind == "rapid" or m.z >= 0:
            px, py = m.x, m.y
            continue
        pts = [(x, y) for x, y, _ in _arc_pts(px, py, m, 0.05)] if m.kind == "arc" else [
            (px + (m.x - px) * k / 20, py + (m.y - py) * k / 20) for k in range(21)]
        assert max(allowed.distance(Point(p)) for p in pts) < 0.03
        px, py = m.x, m.y


def test_shared_origin_enforced_and_in_headers(project):
    d = json.loads(project.read_text())
    prj = Project.load(project)
    plans = prj.plan_all()
    for pl in plans:
        txt = prj.gcode(pl)
        assert "G54" in txt.splitlines()[:25] and "shared by every operation" in txt
    su = prj.setup(plans)
    assert su["workspace"] == "G54" and su["tool_changes"] >= 1 and su["warnings"] == []
    d["operations"][0]["workspace"] = "G55"
    project.write_text(json.dumps(d))
    with pytest.raises(Exception, match="shares one project origin"):
        Project.load(project)


def test_every_tab_is_cut_even_on_long_straight_edges(project):
    d = json.loads(project.read_text())
    d["operations"][-1]["tabs"] = {"count": 4, "width": 4, "height": 1}
    project.write_text(json.dumps(d))
    cut = {p.id: p for p in Project.load(project).plan_all()}["cut"]
    floor = -(12 - 1)  # stock thickness 12, tab leaves 1 mm
    last = [m for m in cut.moves if m.group == max(mm.group for mm in cut.moves)]
    plateaus, on = 0, False
    for m in last:
        up = abs(m.z - floor) < 1e-6
        plateaus += up and not on
        on = up
    assert plateaus == 4


def test_profile_and_roundover_keep_the_svg_arcs_as_arcs(project):
    plans = {p.id: p for p in Project.load(project).plan_all()}
    for pid in ("round", "cut"):
        kinds = [m.kind for m in plans[pid].moves]
        assert kinds.count("arc") >= 4, pid  # the four rx=4 corners, exactly, on every pass
    # roundover pass at theta=90: tool centre 1.5 mm outside the wall, so the corner arc radius is 4 + 1.5
    radii = {round(math.hypot(m.x - m.cx, m.y - m.cy), 2) for m in plans["round"].moves if m.kind == "arc"}
    assert 5.5 in radii, radii


def test_roundover_ramps_down_instead_of_plunging(project):
    d = json.loads(project.read_text())
    d["operations"][2]["ramp_deg"] = 30
    project.write_text(json.dumps(d))
    plan = {p.id: p for p in Project.load(project).plan_all()}["round"]
    assert sum(m.kind == "rapid" for m in plan.moves) == 3  # one approach for the whole loop, not one per step
    prev, descents = None, []
    for m in plan.moves[2:]:
        if prev and m.kind == "line" and m.z < prev.z - 1e-6:
            descents.append(math.degrees(math.atan2(prev.z - m.z, math.hypot(m.x - prev.x, m.y - prev.y))))
        prev = m
    assert descents and max(descents) == pytest.approx(30.0, abs=0.1)  # nothing steeper than the ramp angle
    # the very first entry is angled too: no purely vertical move anywhere in the operation
    assert not any(a.kind == "line" and (a.x, a.y) == (c.x, c.y) and c.z < a.z - 1e-6
                   for a, c in zip(plan.moves, plan.moves[1:], strict=False))


def test_profile_ramps_in_and_keeps_tabs_fixed_between_levels(project):
    d = json.loads(project.read_text())
    d["operations"][-1]["tabs"] = {"count": 4, "width": 4, "height": 1}
    d["operations"][-1]["ramp_deg"] = 30
    project.write_text(json.dumps(d))
    cut = {p.id: p for p in Project.load(project).plan_all()}["cut"]
    assert not any(a.kind == "line" and (a.x, a.y) == (c.x, c.y) and c.z < a.z - 1e-6
                   for a, c in zip(cut.moves, cut.moves[1:], strict=False))  # no vertical plunge anywhere
    floor = -(12 - 1)
    for g in sorted({m.group for m in cut.moves})[-2:]:  # the last two levels are both below the tab floor
        ms = [m for m in cut.moves if m.group == g]
        assert sum(abs(c.z - floor) < 1e-6 and abs(a.z - floor) > 1e-6 for a, c in zip(ms, ms[1:], strict=False)) == 4


def test_pocket_levels_spiral_down_on_a_plain_helix(tmp_path):
    f = _write_svg_project(tmp_path, '<rect x="10" y="5" width="30" height="25" style="fill:#000"/>',
                           {"type": "pocket", "depth": 3, "stepdown": 1.5, "ramp_deg": 8, "helix_dia": 5})
    plan = {p.id: p for p in Project.load(f).plan_all()}["op"]
    helix = [m for m in plan.moves if m.kind == "arc" and plan.groups[m.group].label.endswith("helix")]
    assert helix, "no helix entry"
    radii = {round(math.hypot(m.x - m.cx, m.y - m.cy), 3) for m in helix}
    assert radii == {2.5}  # one circle, 5 mm across, for every level
    prev, vertical, worst = None, 0, 0.0
    for m in plan.moves:
        if prev and m.z < prev.z - 1e-6:
            if m.kind == "arc":
                worst = max(worst, math.degrees(math.atan2(prev.z - m.z, 2.5 * math.pi / 2)))
            elif m.kind == "line" and math.hypot(m.x - prev.x, m.y - prev.y) < 1e-9:
                vertical += 1
        prev = m
    assert vertical == 0 and 0 < worst <= 8.1


def test_pocket_too_narrow_for_the_helix_shrinks_it_or_spirals_a_ring(project):
    plan = {p.id: p for p in Project.load(project).plan_all()}["clear"]  # a 2 mm wide groove core
    prev = None
    for m in plan.moves:
        assert not (prev and m.kind == "line" and m.z < prev.z - 1e-6 and (m.x, m.y) == (prev.x, prev.y))
        prev = m


def _vertical_feeds(plan):
    prev, n = None, 0
    for m in plan.moves:
        if prev and m.kind == "line" and m.z < prev.z - 1e-6 and math.hypot(m.x - prev.x, m.y - prev.y) < 1e-9:
            n += 1
        prev = m
    return n


@pytest.mark.parametrize("entry", ["helix", "ramp", "drop"])
def test_pocket_entry_modes(tmp_path, entry):
    f = _write_svg_project(tmp_path, '<rect x="10" y="5" width="30" height="25" style="fill:#000"/>',
                           {"type": "pocket", "depth": 3, "stepdown": 1.5, "entry": entry})
    plan = {p.id: p for p in Project.load(f).plan_all()}["op"]
    labels = [g.label for g in plan.groups]
    assert any(label.endswith("helix") for label in labels) == (entry == "helix")
    assert (_vertical_feeds(plan) > 0) == (entry == "drop")
    assert plan.params and min(m.z for m in plan.moves) == pytest.approx(-3.0)


def test_facing_entry_modes(tmp_path):
    def plan_for(entry):
        f = _write_svg_project(tmp_path, '<rect x="10" y="5" width="30" height="25" style="fill:#000"/>',
                               {"type": "facing", "depth": 1, "stepdown": 0.5, "entry": entry})
        return {p.id: p for p in Project.load(f).plan_all()}["op"]

    def deepest_drop(plan):  # longest purely vertical feed
        prev, best = None, 0.0
        for m in plan.moves:
            if prev and m.kind == "line" and math.hypot(m.x - prev.x, m.y - prev.y) < 1e-9:
                best = max(best, prev.z - m.z)
            prev = m
        return best

    # the helix starts on the previous floor (a 0.5 mm feed through cleared air); a drop plunges into the stock
    assert deepest_drop(plan_for("helix")) <= 0.5 + 1e-9
    assert deepest_drop(plan_for("drop")) >= 1.0 - 1e-9


def test_contour_entry_drop_and_unsupported_modes(tmp_path):
    body = '<rect x="10" y="5" width="30" height="25" style="fill:#000"/>'
    f = _write_svg_project(tmp_path, body, {"type": "profile", "side": "outside", "depth": 3, "entry": "drop"})
    prj = Project.load(f)
    plan = {p.id: p for p in prj.plan_all()}["op"]
    assert _vertical_feeds(plan) > 0
    for op, bad in (({"type": "profile", "depth": 3}, "helix"), ({"type": "pocket", "depth": 3}, "sideways")):
        f = _write_svg_project(tmp_path, body, dict(op, entry=bad))
        prj = Project.load(f)
        prj.plan_all()
        assert "entry" in prj.errors["op"]


def test_vcarve_in_a_pocket_hops_low_between_grooves(tmp_path):
    def build(with_pocket):
        body = ('<rect id="pk" x="5" y="5" width="50" height="30" style="fill:none;stroke:#f0f;stroke-width:0.2"/>'
                '<path id="l1" d="M 12 15 H 22" style="fill:none;stroke:#000;stroke-width:1.5"/>'
                '<path id="l2" d="M 32 25 H 42" style="fill:none;stroke:#000;stroke-width:1.5"/>')
        f = _write_svg_project(tmp_path, body, {"type": "pocket", "id": "pocket", "depth": 1, "elements": ["pk"]})
        d = json.loads(f.read_text())
        d["tools"].append({"id": "v90", "name": "V", "type": "v_bit", "diameter_mm": 6.0, "length_mm": 30.0,
                           "flute_length_mm": 10.0, "shank_diameter_mm": 6.0, "flutes": 2, "firmware_slot": 2,
                           "feed_mm_min": 300.0, "plunge_feed_mm_min": 80.0, "spindle_rpm": 12000, "half_angle_deg": 45})
        carve = {"id": "carve", "type": "vcarve", "layer": "g", "elements": ["l1", "l2"], "tool": "v90",
                 "max_depth": 0.7, "surface": 1}
        d["operations"] = ([d["operations"][0]] if with_pocket else []) + [carve]
        f.write_text(json.dumps(d))
        prj = Project.load(f)
        plans = {p.id: p for p in prj.plan_all()}
        assert not prj.errors, prj.errors
        return plans["carve"]

    low = build(True)
    heights = sorted({round(m.z, 3) for m in low.moves if m.kind == "rapid"})
    assert 5.0 in heights and 0.0 in heights  # safe height only to start/finish; hops at 1 mm above the floor
    assert sum(m.kind == "rapid" and m.z == 5.0 for m in low.moves) <= 2
    high = build(False)  # no pocket to hop inside: full retracts, and it says so
    assert sum(m.kind == "rapid" and m.z == 5.0 for m in high.moves) > 2
    assert any("no earlier pocket" in n for n in high.notes)


def test_overlapping_contours_in_one_fill_are_merged_not_cancelled(tmp_path):
    """Fonts draw a serif over a stem as overlapping contours: nonzero fills the overlap, even-odd would punch a hole."""
    def area(rule):
        d = "M 5 5 H 25 V 25 H 5 Z M 15 15 H 35 V 35 H 15 Z"  # two squares, same direction, overlapping 10x10
        body = f'<path id="p" d="{d}" style="fill:#000;fill-rule:{rule}"/>'
        f = _write_svg_project(tmp_path, body, {"type": "pocket", "depth": 1})
        return Project.load(f).context().layer("g").shapes.area

    assert area("nonzero") == pytest.approx(400 + 400 - 100, abs=1.0)
    assert area("evenodd") == pytest.approx(400 + 400 - 2 * 100, abs=1.0)


def test_separate_pockets_are_cut_one_after_another(tmp_path):
    body = ('<rect x="5" y="5" width="12" height="12" style="fill:#000"/>'
            '<rect x="40" y="5" width="12" height="12" style="fill:#000"/>')
    f = _write_svg_project(tmp_path, body, {"type": "pocket", "depth": 3, "stepdown": 1})
    plan = {p.id: p for p in Project.load(f).plan_all()}["op"]
    xs = [m.x for m in plan.moves if m.kind != "rapid" and m.z < -0.1]
    switches = sum((a < 30) != (b < 30) for a, b in zip(xs, xs[1:], strict=False))
    assert switches == 1  # all levels of the first pocket, then all of the second


def test_arcs_under_tabs_become_helices(project):
    d = json.loads(project.read_text())
    d["operations"][-1]["tabs"] = {"count": 3, "width": 5, "height": 1}
    project.write_text(json.dumps(d))
    cut = {p.id: p for p in Project.load(project).plan_all()}["cut"]
    last = [m for m in cut.moves if m.group == max(mm.group for mm in cut.moves)]
    assert sum(m.kind == "arc" for m in last) >= 4
    zs = {round(m.z, 3) for m in last if m.kind == "arc"}
    assert len(zs) > 1  # arcs that cross a tab ramp change z along the arc


def _write_svg_project(tmp_path, body, op):
    (tmp_path / "a.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape" '
        'width="60mm" height="40mm" viewBox="0 0 60 40">'
        f'<g id="g" inkscape:groupmode="layer" inkscape:label="g">{body}</g></svg>'
    )
    prj = {
        "svg": "a.svg", "output": "nc", "stock": {"width": 60, "height": 40, "thickness": 12},
        "tools": [{"id": "e2", "name": "2mm", "type": "end_mill", "diameter_mm": 2.0, "length_mm": 38.0,
                   "flute_length_mm": 10.0, "shank_diameter_mm": 3.175, "flutes": 2, "firmware_slot": 1,
                   "feed_mm_min": 400.0, "plunge_feed_mm_min": 80.0, "spindle_rpm": 12000}],
        "operations": [dict(op, id="op", layer="g", tool="e2")],
    }
    f = tmp_path / "project.json"
    f.write_text(json.dumps(prj))
    return f


def test_unsupported_regions_abort_instead_of_guessing(tmp_path):
    nested = (
        '<rect x="5" y="5" width="50" height="30" style="fill:#000"/>'
        '<rect x="15" y="12" width="20" height="10" style="fill:none;stroke:#000;stroke-width:0.5"/>'
    )
    f = _write_svg_project(tmp_path, nested, {"type": "profile", "side": "outside", "depth": 3})
    prj = Project.load(f)
    prj.plan_all()
    assert "nest" in prj.errors["op"]
    # an inside profile that is narrower than the tool cannot be offset
    thin = '<rect x="5" y="5" width="1.5" height="30" style="fill:#000"/>'
    f = _write_svg_project(tmp_path, thin, {"type": "profile", "side": "inside", "depth": 3})
    prj = Project.load(f)
    prj.plan_all()
    assert "op" in prj.errors and "smaller than the offset" in prj.errors["op"] or "collapse" in prj.errors["op"]


def test_rim_toolpath_decimates_dense_ring():
    """A finely sampled circle (a vertex every ~0.05 mm) must collapse to a few arc/line blocks:
    streaming thousands of tiny G01s starves the mill's look-ahead and locks it up."""
    from rollingmill.cam import ops
    from rollingmill.ops import vcarve as vc

    r, n = 10.0, 1257  # ~0.05 mm chords
    ring = [(50 + r * math.cos(2 * math.pi * k / n), 50 + r * math.sin(2 * math.pi * k / n)) for k in range(n)]
    ring.append(ring[0])
    tp = ops._rim_toolpath(vc, ring, 2.5)
    assert len(tp.pts) < 200  # was 1257
    assert all(p[2] == 2.5 for p in tp.pts)
    assert tp.pts[0][:2] == pytest.approx(ring[0]) and tp.pts[-1][:2] == pytest.approx(ring[-1])


def test_pocket_can_clear_several_vcarves_in_one_pass(project):
    d = json.loads(project.read_text())
    d["operations"][1]["region"] = {"from_vcarve": ["carve", "carve"]}
    project.write_text(json.dumps(d))
    prj = Project.load(project)
    plans = {p.id: p for p in prj.plan_all()}
    assert prj.errors == {}
    assert plans["clear"].regions["target"].area == pytest.approx(plans["carve"].regions["excess"].area, rel=1e-6)


JOIN_SVG = """<svg xmlns="http://www.w3.org/2000/svg" xmlns:inkscape="http://www.inkscape.org/namespaces/inkscape"
 width="80mm" height="40mm" viewBox="0 0 80 40">
 <g id="bord" inkscape:groupmode="layer"><path id="b" d="M 5 30 H 75" style="fill:none;stroke:#000;stroke-width:4"/></g>
 <g id="stem" inkscape:groupmode="layer"><rect id="s" x="40" y="8" width="3" height="20" style="fill:#000"/></g>
</svg>"""


def test_join_to_starts_flourish_on_the_border_groove(tmp_path):
    (tmp_path / "j.svg").write_text(JOIN_SVG)
    ops = [{"id": "stem", "type": "vcarve", "layer": "stem", "tool": "vbit_90", "max_depth": 3}]
    centre_y = 40 - 30  # machine Y of the border centreline

    def deepest_on_centreline(join):
        op = dict(ops[0], **({"join_to": "bord"} if join else {}))
        f = tmp_path / "p.json"
        f.write_text(json.dumps({"svg": "j.svg", "stock": {"width": 80, "height": 40, "thickness": 10}, "operations": [op]}))
        plan = Project.load(f).plan_all()[0]
        return min((m.z for m in plan.moves if abs(m.y - centre_y) < 1e-3 and m.kind != "rapid"), default=0.0), plan

    z_no, _ = deepest_on_centreline(False)
    z_yes, plan = deepest_on_centreline(True)
    assert z_no == 0.0  # without the join the stem ends at the border edge and never reaches the centreline
    assert z_yes == pytest.approx(-2.0)  # border groove depth: half of the 4 mm stroke at 45 deg
    assert any("joined" in n for n in plan.notes)


def _facing_project(tmp_path, **op):
    (tmp_path / "a.svg").write_text(SVG)
    face = {"id": "face", "type": "facing", "tool": "end_3mm", "depth": 1.0, "stepdown": 0.5, **op}
    prj = {"svg": "a.svg", "output": "nc", "stock": {"width": 60, "height": 40, "thickness": 12},
           "tools": [{"id": "end_3mm", "name": "3mm end mill", "type": "end_mill", "diameter_mm": 3.0,
                      "length_mm": 38.0, "flute_length_mm": 12.0, "shank_diameter_mm": 3.175, "flutes": 2,
                      "feed_mm_min": 400.0, "plunge_feed_mm_min": 100.0, "spindle_rpm": 12000, "max_doc_mm": 1.5}],
           "operations": [face]}
    f = tmp_path / "project.json"
    f.write_text(json.dumps(prj))
    return Project.load(f)


def test_facing_stays_at_or_above_z0_and_ends_on_z0(tmp_path):
    p = _facing_project(tmp_path, region={"rect": [0, 0, 60, 40]})
    (pl,) = p.plan_all()
    assert not p.errors
    zs = [m.z for m in pl.moves if m.kind != "rapid"]
    assert min(zs) == -1.0 and max(zs) == 0.0
    assert pl.params["levels"] == [-0.5, -1.0]
    assert pl.regions["target"].area == pytest.approx(2400)
    assert pl.z_safe >= 2.0


def test_facing_rejects_bad_trim_and_tool(tmp_path):
    for bad in ({"depth": 0}, {"depth": -1}, {"tool": "vbit_90"}):
        p = _facing_project(tmp_path, **bad)
        p.plan_all()
        assert "face" in p.errors, bad


def test_facing_nc_lints_and_never_cuts_below_z0(tmp_path):
    p = _facing_project(tmp_path, depth=0.8, layer="plate")
    (f,) = p.write_nc()
    text = f.read_text()
    load_nc_blocks(f.read_bytes())
    zs = [float(t[1:]) for ln in text.splitlines() if not ln.startswith("(") for t in ln.split() if t.startswith("Z")]
    assert min(zs) == -0.8 and max(zs) > 0


def test_facing_overhang_zero_puts_the_cutter_edge_flush_with_the_stock_edge(tmp_path):
    r = 1.5  # 3 mm cutter
    for overhang, inset in ((None, 0.0), (0, r)):  # default: centre on the edge; 0: centre one radius inside
        extra = {} if overhang is None else {"overhang": overhang}
        p = _facing_project(tmp_path, **extra)  # no layer/region -> the whole 60 x 40 stock
        (pl,) = p.plan_all()
        xs = [m.x for m in pl.moves if m.kind != "rapid"]
        ys = [m.y for m in pl.moves if m.kind != "rapid"]
        assert min(xs) == pytest.approx(inset, abs=0.01) and max(xs) == pytest.approx(60 - inset, abs=0.01)
        assert min(ys) == pytest.approx(inset, abs=0.01) and max(ys) == pytest.approx(40 - inset, abs=0.01)
        assert pl.regions["target"].area == pytest.approx(60 * 40)  # the faced area is the stock either way
    p = _facing_project(tmp_path, overhang=-1)
    p.plan_all()
    assert "face" in p.errors


def test_engraver_vcarves_like_a_v_bit_and_needs_a_half_angle(tmp_path):
    from rollingmill import tools as T

    base = dict(name="x", length_mm=38, flute_length_mm=5, shank_diameter_mm=6, flutes=1, feed_mm_min=500,
                plunge_feed_mm_min=80, spindle_rpm=12000, diameter_mm=3.45)
    with pytest.raises(ValueError, match="half_angle_deg"):
        T.Tool(id="e", type="engraver", **base)
    eng = T.Tool(id="eng", type="engraver", half_angle_deg=20.0, **base).to_dict()
    vb = {**eng, "id": "vb", "type": "v_bit"}
    (tmp_path / "a.svg").write_text(SVG)
    prj = {"svg": "a.svg", "output": "nc", "stock": {"width": 60, "height": 40, "thickness": 12}, "tools": [eng, vb],
           "operations": [{"id": "e", "type": "vcarve", "layer": "groove", "tool": "eng", "max_depth": 1},
                          {"id": "v", "type": "vcarve", "layer": "groove", "tool": "vb", "max_depth": 1}]}
    f = tmp_path / "p.json"
    f.write_text(json.dumps(prj))
    p = Project.load(f)
    pe, pv = p.plan_all()
    assert not p.errors and pe.stats()["cut_mm"] == pytest.approx(pv.stats()["cut_mm"])
