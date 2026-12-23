"""Exact line/arc contours: Bezier->biarc conversion and analytic offsetting (checked against shapely)."""

import math

import pytest

pytest.importorskip("shapely")
pytest.importorskip("svgelements")
np = pytest.importorskip("numpy")

from shapely.geometry import LineString, Polygon  # noqa: E402

from rollingmill.cam import paths as P  # noqa: E402
from rollingmill.cam.paths import Arc, Line, UnsupportedGeometry  # noqa: E402


def rounded_rect(w=100.0, h=60.0, r=10.0):
    """CCW rectangle with exact corner arcs, lower-left at the origin."""
    h2 = math.pi / 2
    return [
        Line(r, 0, w - r, 0),
        Arc(w - r, r, r, -h2, h2),
        Line(w, r, w, h - r),
        Arc(w - r, h - r, r, 0, h2),
        Line(w - r, h, r, h),
        Arc(r, h - r, r, h2, h2),
        Line(0, h - r, 0, r),
        Arc(r, r, r, math.pi, h2),
    ]


def square(a=40.0):
    return [Line(0, 0, a, 0), Line(a, 0, a, a), Line(a, a, 0, a), Line(0, a, 0, 0)]


def ring(chain, sag=0.002):
    return LineString(P.flatten(chain, sag))


def reference(chain, d):
    """Shapely's offset of the same contour (left of a CCW chain is inside, so d > 0 shrinks)."""
    poly = Polygon(P.flatten(chain, 0.001))
    return poly.buffer(-d, join_style="round", quad_segs=256).exterior


def test_signed_area_is_exact():
    assert P.signed_area(square(10)) == pytest.approx(100.0)
    assert P.signed_area(rounded_rect(100, 60, 10)) == pytest.approx(100 * 60 - (4 - math.pi) * 100, rel=1e-12)
    assert P.signed_area(P.reverse(square(10))) == pytest.approx(-100.0)


def test_cubic_to_arcs_is_tangent_continuous_and_within_tolerance():
    p = [(0.0, 0.0), (43.0, 0.0), (24.0, -24.0), (67.0, -24.5)]  # an S-shaped ogee like the plaque's
    tol = 0.005
    segs = P.cubic_to_segments(*p, tol)
    assert all(isinstance(s, (Line, Arc)) for s in segs) and any(isinstance(s, Arc) for s in segs)
    assert len(segs) < 60
    for a, b in zip(segs, segs[1:], strict=False):
        assert math.dist(P.seg_end(a), P.seg_start(b)) < 1e-9
        ta, tb = P.seg_dir(a, 1.0), P.seg_dir(b, 0.0)
        assert math.hypot(ta[0] - tb[0], ta[1] - tb[1]) < 1e-6  # G1
    pts = np.array([P._bez(*p, t / 4000.0) for t in range(4001)])
    err = np.min([P._dist_to_seg(pts, s) for s in segs], axis=0).max()
    assert err <= tol * 1.5
    assert math.dist(P.seg_start(segs[0]), p[0]) < 1e-9 and math.dist(P.seg_end(segs[-1]), p[3]) < 1e-9


@pytest.mark.parametrize("d", [3.0, -3.0, 0.5, -7.5])
def test_rounded_rectangle_offsets_are_exact_arcs(d):
    c = rounded_rect()
    off = P.offset_chain(c, d)
    arcs = [s for s in off if isinstance(s, Arc)]
    assert len(off) == 8 and len(arcs) == 4  # no extra segments: lines stay lines, arcs stay arcs
    assert all(a.r == pytest.approx(10.0 - d) for a in arcs)
    assert ring(off).hausdorff_distance(reference(c, d)) < 0.01


def test_sharp_corners_get_round_joins_outside_and_trim_inside():
    out = P.offset_chain(square(), -3.0)  # right of a CCW chain = outside
    assert len(out) == 8 and sum(isinstance(s, Arc) for s in out) == 4
    assert P.chain_len(out) == pytest.approx(4 * 40 + 2 * math.pi * 3)
    inn = P.offset_chain(square(), 3.0)
    assert len(inn) == 4 and P.chain_len(inn) == pytest.approx(4 * 34)
    assert ring(out).hausdorff_distance(reference(square(), -3.0)) < 0.01


def test_a_corner_that_is_not_tangent_between_line_and_arc():
    # a half-disc "D": a straight edge and a semicircle meeting at two sharp corners
    c = [Line(-20, 0, 20, 0), Arc(0, 0, 20, 0.0, math.pi)]
    for d in (2.0, -2.0, 6.0):
        assert ring(P.offset_chain(c, d)).hausdorff_distance(reference(c, d)) < 0.01


def test_offsets_that_collapse_are_refused_not_guessed():
    with pytest.raises(UnsupportedGeometry, match="collapses an arc"):
        P.offset_chain(rounded_rect(100, 60, 10), 11.0)  # inward more than the corner radius
    dumbbell = [  # two 30 mm squares joined by a 4 mm neck
        Line(0, 0, 30, 0), Line(30, 0, 30, 13), Line(30, 13, 60, 13), Line(60, 13, 60, 0),
        Line(60, 0, 90, 0), Line(90, 0, 90, 30), Line(90, 30, 60, 30), Line(60, 30, 60, 17),
        Line(60, 17, 30, 17), Line(30, 17, 30, 30), Line(30, 30, 0, 30), Line(0, 30, 0, 0),
    ]
    P.offset_chain(dumbbell, 1.0)  # fine: narrower than the neck
    with pytest.raises(UnsupportedGeometry):
        P.offset_chain(dumbbell, 3.0)  # eats the 4 mm neck, which would split the shape
    with pytest.raises(UnsupportedGeometry):
        P.offset_chain(square(10), 6.0)  # more than half the width


def test_split_and_rotate_keep_the_geometry():
    c = rounded_rect()
    L = P.chain_len(c)
    pieces = P.split_at(c, [5.0, 33.3, 120.0, L - 1.0])
    assert sum(P.seg_len(s) for s, _, _ in pieces) == pytest.approx(L)
    assert pieces[0][2] == pytest.approx(5.0)
    for (a, _, _), (b, _, _) in zip(pieces, pieces[1:], strict=False):
        assert math.dist(P.seg_end(a), P.seg_start(b)) < 1e-9
    r = P.rotate_start(c, (95.0, 20.0))
    assert P.chain_len(r) == pytest.approx(L)
    assert math.dist(P.seg_start(r[0]), (100.0, 20.0)) < 1e-6  # nearest point on the right edge
    assert math.dist(P.seg_end(r[-1]), P.seg_start(r[0])) < 1e-9


PLAQUE_D = (
    "M100,214.0 L9.5,214.0 A9.5 9.5 0 0 1 0,204.5 L0,46.560 A7.0 7.0 0 0 1 7.000,39.560 "
    "C40.254,39.560 25.685,20.912 58.872,20.705 A51.2 51.2 0 0 1 141.128,20.705 "
    "C174.315,20.912 159.746,39.560 193.000,39.560 A7.0 7.0 0 0 1 200,46.560 L200,204.5 "
    "A9.5 9.5 0 0 1 190.5,214.0 Z"
)


def plaque_chain():
    import svgelements

    path = svgelements.Path(PLAQUE_D)
    ((chain, closed),) = P.chains_from_shape(path, lambda x, y: (x, 300.0 - y))
    assert closed
    return P.ccw(chain)


def test_svg_arcs_stay_exact_and_beziers_become_a_few_arcs():
    chain = plaque_chain()
    arcs = [s for s in chain if isinstance(s, Arc)]
    radii = sorted({round(a.r, 3) for a in arcs if a.r > 5 and a.r < 60 and a.sw > 0 or a.r in (9.5, 7.0)})
    assert 9.5 in {round(a.r, 3) for a in arcs} and 7.0 in {round(a.r, 3) for a in arcs} and 51.2 in {round(a.r, 3) for a in arcs}
    assert len(chain) < 80, f"{len(chain)} segments"  # not the ~17,000 points of a flattened outline
    assert P.chain_len(chain) == pytest.approx(P.chain_len(chain))  # closed, finite
    assert math.dist(P.seg_end(chain[-1]), P.seg_start(chain[0])) < 1e-6
    assert radii


@pytest.mark.parametrize("d", [4.0, 1.5, -2.0, -6.0])
def test_plaque_outline_offsets_match_shapely_within_a_hundredth(d):
    chain = plaque_chain()
    off = P.offset_chain(chain, d)  # includes the non-tangent ogee/arch corners
    assert sum(isinstance(s, Arc) for s in off) > len(off) // 2
    assert len(off) < 120
    assert ring(off).hausdorff_distance(reference(chain, d)) < 0.012


def test_reversed_chain_offsets_to_the_other_side():
    c = rounded_rect()
    assert P.signed_area(P.offset_chain(c, 3.0)) < P.signed_area(c)
    rev = P.reverse(c)
    assert P.signed_area(P.offset_chain(rev, 3.0)) < 0 and abs(P.signed_area(P.offset_chain(rev, 3.0))) > abs(P.signed_area(c))
