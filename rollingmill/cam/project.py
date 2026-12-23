"""Project file (JSON): stock, machine, tools and the ordered operations.

Example::

    {
      "version": 1,
      "name": "7 Park Avenue",
      "svg": "svg/plaque.svg",
      "stock": {"thickness": 20, "material": "oak", "z_zero": "top", "workspace": "G54",
                "svg_origin": [0, 0]},
      "machine": {"z_safe": 5},
      "tools": [{"id": "end_3mm", "type": "end_mill", "diameter_mm": 3, ...}],
      "output": "nc",
      "operations": [
        {"id": "roundover", "type": "roundover", "layer": "outline", "tool": "ball_3mm", "radius": 4},
        {"id": "carve-text", "type": "vcarve", "layer": "text", "tool": "vbit_90", "max_depth": 2.5}
      ]
    }

Operations run in list order and each produces one ``NN_<id>.nc``.  Paths are
relative to the project file.  Stock origin: X/Y zero at the stock's front-left
corner (Y up); ``svg_origin`` places the SVG page's bottom-left on the stock.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from rollingmill import tools as _tools
from rollingmill.cam import post
from rollingmill.cam.ir import OpPlan
from rollingmill.cam.layers import svg_size_mm
from rollingmill.cam.ops import OP_TYPES, PLANNERS, Context

VERSION = 1


class ProjectError(ValueError):
    pass


@dataclass
class Project:
    path: Path
    data: dict
    errors: dict[str, str] = field(default_factory=dict)

    # -- loading ------------------------------------------------------------
    @classmethod
    def load(cls, path: str | Path) -> Project:
        p = Path(path)
        try:
            data = json.loads(p.read_text())
        except json.JSONDecodeError as e:
            raise ProjectError(f"{p}: invalid JSON: {e}") from e
        prj = cls(p, data)
        prj.validate()
        return prj

    @property
    def base(self) -> Path:
        return self.path.parent

    @property
    def svg_path(self) -> Path:
        return (self.base / self.data["svg"]).resolve()

    @property
    def output_dir(self) -> Path:
        return (self.base / self.data.get("output", "nc")).resolve()

    def validate(self) -> None:
        d = self.data
        if d.get("version", VERSION) != VERSION:
            raise ProjectError(f"unsupported project version {d.get('version')}")
        if "svg" not in d:
            raise ProjectError("project needs an 'svg' path")
        if not self.svg_path.exists():
            raise ProjectError(f"svg not found: {self.svg_path}")
        ids = set()
        for i, op in enumerate(d.get("operations", [])):
            for k in ("id", "type", "tool"):
                if k not in op:
                    raise ProjectError(f"operation #{i + 1} is missing {k!r}")
            if op["type"] not in OP_TYPES:
                raise ProjectError(f"operation {op['id']!r}: type must be one of {OP_TYPES}")
            for k in ("workspace", "origin", "svg_origin", "z_zero"):
                if k in op:
                    raise ProjectError(
                        f"operation {op['id']!r}: {k!r} is a stock-level setting; every operation shares one project origin"
                    )
            if op["id"] in ids:
                raise ProjectError(f"duplicate operation id {op['id']!r}")
            ids.add(op["id"])

    # -- model ------------------------------------------------------------------
    @property
    def stock(self) -> dict:
        w, h = svg_size_mm(self.svg_path)
        s = {"width": w, "height": h, "thickness": 20.0, "z_zero": "top", "workspace": "G54",
             "svg_origin": [0.0, 0.0], "material": "", "origin": "front-left"}
        s.update(self.data.get("stock", {}))
        return s

    def setup(self, plans: list[OpPlan] | None = None) -> dict:
        """Describe the single work coordinate system every operation shares (for the UI and .nc headers)."""
        s = self.stock
        warnings = []
        if s["z_zero"] != "top":
            warnings.append(
                f"z_zero is {s['z_zero']!r}: the setup assumes Z0 is re-touched on the stock TOP after each tool change; "
                'use "z_zero": "top"'
            )
        if s.get("origin", "front-left") != "front-left":
            warnings.append("only the stock front-left corner is supported as the XY origin")
        prev, changes = None, 0
        for pl in plans or []:
            if pl.tool.id != prev:
                changes += 1
            prev = pl.tool.id
        return {
            "workspace": s.get("workspace") or "G54",
            "xy": "stock front-left corner (X right, Y back)",
            "z": "top surface of the stock (set per tool with the Z0 sensor on a clear area)",
            "tool_changes": max(0, changes - 1),
            "warnings": warnings,
        }

    def tool_library(self) -> dict[str, _tools.Tool]:
        lib = {t.id: t for t in _tools.load()}
        for t in self.data.get("tools", []):
            tool = _tools.Tool.from_dict(t)
            lib[tool.id] = tool
        return lib

    def context(self) -> Context:
        s = self.stock
        return Context(
            svg=self.svg_path,
            stock_w=s["width"],
            stock_h=s["height"],
            thickness=float(s["thickness"]),
            svg_origin=tuple(s["svg_origin"]),
            z_safe=float(self.data.get("machine", {}).get("z_safe", 5.0)),
            tools=self.tool_library(),
        )

    # -- planning -------------------------------------------------------------------
    def plan_all(self) -> list[OpPlan]:
        """Plan every operation in order; a failing op is recorded in ``errors`` and skipped."""
        self.errors = {}
        ctx = self.context()
        ops = [op for op in self.data.get("operations", []) if op.get("enabled", True) is not False]
        ctx.ops = ops
        planned: dict[str, OpPlan] = {}
        # V-carves first: pockets may clear a V-carve's over-width region (even one that runs after them)
        for phase in (lambda o: o["type"] == "vcarve", lambda o: o["type"] != "vcarve"):
            for op in filter(phase, ops):
                try:
                    plan = planned[op["id"]] = PLANNERS[op["type"]](op, ctx, planned)
                    self._check_bounds(plan, ctx)
                except Exception as e:  # keep going so the UI can show the rest
                    self.errors[op["id"]] = f"{type(e).__name__}: {e}"
        return [planned[op["id"]] for op in ops if op["id"] in planned]

    @staticmethod
    def _check_bounds(plan: OpPlan, ctx: Context) -> None:
        if not plan.moves:
            return
        xs = [m.x for m in plan.moves]
        ys = [m.y for m in plan.moves]
        over = max(-min(xs), -min(ys), max(xs) - ctx.stock_w, max(ys) - ctx.stock_h)
        if over > 1e-6:
            plan.warnings.append(
                f"toolpath leaves the stock ({ctx.stock_w:g} x {ctx.stock_h:g} mm) by up to {over:.2f} mm; "
                "enlarge the stock or move svg_origin"
            )

    def gcode(self, plan: OpPlan) -> str:
        s = self.stock
        z_off = float(s["thickness"]) if s["z_zero"] == "bottom" else 0.0
        setup = [
            f"Setup: {s.get('workspace') or 'G54'} shared by every operation, X0 Y0 = stock front-left corner",
            "Z0 = top surface of the stock: re-set Z0 with the sensor on a clear area after any tool change",
        ]
        return post.emit(plan, s.get("workspace"), z_off, self.data.get("name", ""), setup)

    def write_nc(self, outdir: Path | None = None, plans: list[OpPlan] | None = None) -> list[Path]:
        out = Path(outdir) if outdir else self.output_dir
        out.mkdir(parents=True, exist_ok=True)
        plans = plans if plans is not None else self.plan_all()
        written = []
        for old in out.glob("[0-9][0-9]_*.nc"):
            old.unlink()
        for i, plan in enumerate(plans, 1):
            f = out / f"{i:02d}_{plan.id}.nc"
            f.write_text(self.gcode(plan))
            written.append(f)
        return written
