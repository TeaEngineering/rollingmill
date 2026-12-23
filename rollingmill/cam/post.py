"""IR -> Roland MDX NC code (RS-274 dialect used elsewhere in rollingmill)."""

from __future__ import annotations

from rollingmill.cam.ir import OpPlan


def _fmtp(v: float) -> str:
    s = f"{v:.3f}".rstrip("0")
    if s.endswith("."):
        s += "0"
    return "0.0" if s in ("-0.0", "") else s


def _c(text: str) -> str:
    """MDX comments may not contain parentheses."""
    return text.replace("(", "[").replace(")", "]")


def emit(
    plan: OpPlan, workspace: str | None = "G54", z_offset: float = 0.0, project: str = "", setup: list[str] | None = None
) -> str:
    """Render one operation. ``z_offset`` is added to every Z (e.g. stock thickness when Z0 is the bed)."""
    out: list[str] = []
    w = out.append
    st = plan.stats()
    w(f"(rollingmill.cam: {_c(plan.label)})")
    if project:
        w(f"(Project: {_c(project)})")
    w(f"(Operation: {plan.type}, layer: {_c(str(plan.layer or '-'))})")
    w(f"(Tool: {_c(plan.tool.id)} {plan.tool.type} dia {_fmtp(plan.tool.diameter_mm)} mm)")
    w(f"(Est: {st['est_minutes']} min, cut {st['cut_mm']} mm, min Z {st['min_z']})")
    for line in setup or []:
        w(f"({_c(line)})")
    for note in plan.warnings:
        w("(WARNING: " + _c(note) + ")")
    w("%")
    w("O00000001")
    w("G21")
    w("G90")
    w("G17")
    if workspace:
        w(workspace)
    w(f"S{plan.spindle_rpm}")
    w("M03")
    w(f"G00 Z{_fmtp(plan.z_safe + z_offset)}")
    cur_feed: float | None = None
    px, py = 0.0, 0.0
    for m in plan.moves:
        z = _fmtp(m.z + z_offset)
        if m.kind == "rapid":
            if m.x is None:
                continue
            w(f"G00 X{_fmtp(m.x)} Y{_fmtp(m.y)} Z{z}")
            px, py = m.x, m.y
            continue
        feed = f" F{_fmtp(m.feed)}" if m.feed is not None and m.feed != cur_feed else ""
        if m.feed is not None:
            cur_feed = m.feed
        if m.kind == "line":
            w(f"G01 X{_fmtp(m.x)} Y{_fmtp(m.y)} Z{z}{feed}")
        else:
            i, j = m.cx - px, m.cy - py
            w(f"{'G02' if m.cw else 'G03'} X{_fmtp(m.x)} Y{_fmtp(m.y)} Z{z} I{_fmtp(i)} J{_fmtp(j)}{feed}")
        px, py = m.x, m.y
    w("M05")
    w("M30")
    return "\n".join(out) + "\n"
