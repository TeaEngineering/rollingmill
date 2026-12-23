"""Abstract toolpath IR.

Operations (V-carve, pocket, profile, roundover) plan into an :class:`OpPlan`: a
flat list of :class:`Move` (rapid / line / arc) in *machine* millimetres
(X right, Y up from the stock's front-left corner, Z=0 at the stock top, negative
into the material), grouped into labelled :class:`Group` s (a depth pass, a ring,
a groove...) plus the *regions* the operation works on.  The post-processor turns
this into G-code; the web UI draws it directly.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

from rollingmill.tools import Tool


@dataclass
class Move:
    kind: str  # "rapid" | "line" | "arc"
    x: float
    y: float
    z: float
    feed: float | None = None  # mm/min (None for rapids)
    cx: float | None = None  # arc centre (absolute), kind == "arc"
    cy: float | None = None
    cw: bool | None = None  # True -> G02, False -> G03
    group: int = 0


@dataclass
class Group:
    label: str
    kind: str  # "pass" | "ring" | "groove" | "step" | "contour"
    z_min: float = 0.0  # deepest Z in the group (<= 0)


@dataclass
class OpPlan:
    id: str
    type: str
    label: str
    tool: Tool
    layer: str | None
    params: dict[str, Any]
    moves: list[Move] = field(default_factory=list)
    groups: list[Group] = field(default_factory=list)
    # Named geometry (shapely, machine mm): "target" = shape being worked, "excess" = area
    # a V-bit cannot reach, "cleared" = area pocketed, ...
    regions: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    z_safe: float = 5.0
    spindle_rpm: int = 10000

    # -- statistics ---------------------------------------------------------
    def stats(self) -> dict[str, float]:
        cut = rapid = 0.0
        t_cut = 0.0
        t_rapid = 0.0
        px = py = pz = None
        zmin = 0.0
        for m in self.moves:
            if px is not None:
                d = _move_len(m, px, py, pz)
                if m.kind == "rapid":
                    rapid += d
                    t_rapid += d / 3000.0
                else:
                    cut += d
                    t_cut += d / (m.feed or 300.0)
            zmin = min(zmin, m.z)
            px, py, pz = m.x, m.y, m.z
        return {
            "cut_mm": round(cut, 1),
            "rapid_mm": round(rapid, 1),
            "est_minutes": round(t_cut + t_rapid, 2),
            "min_z": round(zmin, 3),
            "moves": len(self.moves),
        }


def _move_len(m: Move, px: float, py: float, pz: float) -> float:
    if m.kind == "arc" and m.cx is not None:
        r = math.hypot(px - m.cx, py - m.cy)
        a0 = math.atan2(py - m.cy, px - m.cx)
        a1 = math.atan2(m.y - m.cy, m.x - m.cx)
        sweep = a1 - a0
        if m.cw:
            while sweep >= 0:
                sweep -= 2 * math.pi
        else:
            while sweep <= 0:
                sweep += 2 * math.pi
        return math.hypot(abs(sweep) * r, m.z - pz)
    return math.dist((px, py, pz), (m.x, m.y, m.z))


#: How an operation gets down to each cutting depth. ``helix``: a circular helix in open space; ``ramp``: descend
#: along the path being cut; ``drop``: plunge straight down. See :meth:`Builder.helix_down`, :meth:`Builder.ramp_ring`
#: and :meth:`Builder.drop`.
ENTRY_MODES = ("helix", "ramp", "drop")


class Builder:
    """Small helper to append moves with sensible retract/plunge behaviour."""

    def __init__(self, plan: OpPlan, z_safe: float, feed: float, plunge: float):
        self.plan = plan
        self.z_safe = z_safe
        self.feed = feed
        self.plunge = plunge
        self.pos: tuple[float, float, float] | None = None
        self.gi = -1

    def group(self, label: str, kind: str) -> None:
        self.plan.groups.append(Group(label, kind))
        self.gi = len(self.plan.groups) - 1

    def _add(self, m: Move) -> None:
        m.group = max(self.gi, 0)
        self.plan.moves.append(m)
        self.pos = (m.x, m.y, m.z)
        if self.plan.groups:
            g = self.plan.groups[m.group]
            g.z_min = min(g.z_min, m.z)

    def rapid(self, x: float, y: float, z: float) -> None:
        self._add(Move("rapid", x, y, z))

    def retract(self) -> None:
        if self.pos is not None and self.pos[2] < self.z_safe - 1e-9:
            self.rapid(self.pos[0], self.pos[1], self.z_safe)

    def move_to_xy(self, x: float, y: float) -> None:
        self.retract()
        self.rapid(x, y, self.z_safe)

    def plunge_to(self, z: float) -> None:
        self._add(Move("line", self.pos[0], self.pos[1], z, self.plunge))

    def line(self, x: float, y: float, z: float, feed: float | None = None) -> None:
        self._add(Move("line", x, y, z, feed or self.feed))

    def arc(self, x: float, y: float, z: float, cx: float, cy: float, cw: bool) -> None:
        self._add(Move("arc", x, y, z, self.feed, cx, cy, cw))

    # -- entry moves: ways of getting down to a cutting depth ---------------------------------
    def drop(self, x: float, y: float, z_from: float, z: float) -> None:
        """Straight plunge at (x, y): rapid to ``z_from`` then feed down to ``z``."""
        self.move_to_xy(x, y)
        self.rapid(x, y, z_from)
        self.plunge_to(z)

    def helix_down(
        self, cx: float, cy: float, r: float, z_from: float, z: float, ramp_deg: float, cw: bool, start_angle: float = 0.0,
        z_clear: float | None = None,
    ) -> None:
        """Descend from ``z_from`` to ``z`` on a circular helix (tool-centre path), then one flat lap at ``z``.

        Written as quarter-circle G02/G03 arcs with Z falling linearly with angle, at most ``ramp_deg`` steep. Starts
        at ``start_angle`` on the circle and ends there, at ``z``. With ``z_clear`` the tool rapids down to that height
        first and then feeds to ``z_from`` before the helix, e.g. to start the helix exactly on a surface."""
        sign = -1.0 if cw else 1.0
        sx, sy = cx + r * math.cos(start_angle), cy + r * math.sin(start_angle)
        self.move_to_xy(sx, sy)
        self.rapid(sx, sy, z_from if z_clear is None else z_clear)
        if z_clear is not None and z_clear > z_from + 1e-9:
            self.plunge_to(z_from)
        need = (z_from - z) / math.tan(math.radians(ramp_deg))  # path length of the ramp
        quarters = max(4, math.ceil(need / r / (math.pi / 2) - 1e-9))
        ang = start_angle
        for k in range(quarters):
            ang += sign * math.pi / 2
            self.arc(cx + r * math.cos(ang), cy + r * math.sin(ang), z_from + (z - z_from) * (k + 1) / quarters, cx, cy, cw)
        for _ in range(4):  # one lap at full depth cleans up the ramp
            ang += sign * math.pi / 2
            self.arc(cx + r * math.cos(ang), cy + r * math.sin(ang), z, cx, cy, cw)

    def ramp_ring(self, ring, z_from: float, z: float, ramp_deg: float) -> int:
        """Descend by spiralling round ``ring`` (a closed point list) as many laps as ``ramp_deg`` needs, then one flat
        lap at ``z`` to clean up. Starts and ends at the ring's first point. Returns the laps of the ramp."""
        start = ring[0]
        self.move_to_xy(*start)
        self.rapid(start[0], start[1], z_from)
        seg = [math.dist(ring[i], ring[i + 1]) for i in range(len(ring) - 1)]
        perim = sum(seg)
        need = (z_from - z) / math.tan(math.radians(ramp_deg))
        laps = max(1, math.ceil(need / perim)) if perim > 1e-9 else 1
        total = laps * perim
        s = 0.0
        for _ in range(laps):
            for i, d in enumerate(seg):
                s += d
                x, y = ring[i + 1]
                self.line(x, y, z_from + (z - z_from) * min(1.0, s / total))
        for x, y in ring[1:]:
            self.line(x, y, z)
        return laps
