"""Editable-field schema for project files, used by the web UI to build forms.

Each field is ``{key, label, type, ...}``. ``key`` is a dotted path into the operation / project dict
(``tabs.count`` -> ``op["tabs"]["count"]``). A blank field removes the key so the planner default applies;
``default`` is shown as the placeholder. Types: ``number``, ``int``, ``bool``, ``text``, ``select`` (``options``),
``layer`` (an SVG layer id), ``tool`` (a tool id), ``ids`` (comma list, stored as a string or a list),
``numtext`` (a number, or a word such as ``through``), ``rect`` (four comma separated numbers).
"""

from __future__ import annotations

from rollingmill.cam.ops import OP_TYPES


def _f(key, label, type="number", default=None, help=None, required=False, **kw):
    d = {"key": key, "label": label, "type": type, "required": required}
    if default is not None:
        d["default"] = default
    if help:
        d["help"] = help
    d.update(kw)
    return d


_LAYER = [
    _f("layer", "Layer", "layer", help="SVG layer (Inkscape layer id or label)"),
    _f("elements", "Only elements", "ids", help="element ids to keep, comma separated (blank = whole layer)"),
    _f("exclude", "Exclude elements", "ids", help="element ids to leave out, comma separated"),
]
_ADV = [
    _f("feed", "Feed (mm/min)", help="overrides the tool's feed", group="Overrides"),
    _f("plunge_feed", "Plunge feed (mm/min)", group="Overrides"),
    _f("spindle_rpm", "Spindle (rpm)", "int", group="Overrides"),
]
_STEPDOWN = _f("stepdown", "Step down (mm)", help="depth of cut per level (default: the tool's max DOC)")
_CONV = _f("conventional", "Conventional milling", "bool", default=False, help="default is climb")

OP_SCHEMA: dict[str, dict] = {
    "facing": {
        "label": "Facing (skim the top flat)",
        "help": "Set Z0 on the HIGHEST spot, then this cuts from Z0 down to -depth. Re-touch Z0 on the faced surface afterwards.",
        "fields": [
            _f("depth", "Depth below Z0 (mm)", required=True, default=1.0, help="how much to remove below the highest spot", min=0.01),
            _f("layer", "Area from layer", "layer", help="face the bounds of this layer (blank = whole stock, or the rectangle below)"),
            _f("region.rect", "…or rectangle x0,y0,x1,y1", "rect", help="machine mm; overrides the layer"),
            _f("margin", "Margin (mm)", default=0.0, help="grow the faced area"),
            _f("inset", "Inset (mm)", default=0.0, help="shrink the faced area"),
            _f("overhang", "Cutter overhang (mm)", default="tool radius", min=0,
               help="how far the cutter reaches past the area's edge; 0 = cutter edge flush with the edge"),
            _f("stepover", "Stepover (fraction of tool)", default=0.5, min=0.05, max=1, step=0.05),
            _f("entry", "Entry", "select", default="helix", options=["helix", "drop"],
               help="how each level is reached: a helix round the middle, or a straight plunge"),
            _f("ramp_deg", "Ramp angle (deg)", default=5.0, min=0.5, max=90, help="steepness of the entry helix"),
            _STEPDOWN,
            _CONV,
            *_ADV,
        ],
    },
    "roundover": {
        "label": "Roundover (ball nose)",
        "fields": [
            *_LAYER,
            _f("radius", "Radius (mm)", required=True, default=2.0, min=0.1),
            _f("step_deg", "Step (deg)", default=5.0, help="angular step of the profile"),
            _f("entry", "Entry", "select", default="ramp", options=["ramp", "drop"],
               help="ramp: descend along the contour on its longest straight; drop: straight plunge"),
            _f("ramp_deg", "Ramp angle (deg)", default=45.0, min=1, max=90,
               help="each step ramps down this steeply along the longest straight edge, never plunges; 90 = plunge"),
            _CONV,
            *_ADV,
        ],
    },
    "pocket": {
        "label": "Pocket (flat clear)",
        "fields": [
            *_LAYER,
            _f("region.from_vcarve", "Clear V-carve excess of", "ids", help="ids of v-carve ops whose over-width core to clear (instead of a layer)"),
            _f("region.uncleared_by", "Corner cleanup after", "text", help="id of an earlier pocket op"),
            _f("region.inset", "Region inset (mm)", default=0.0),
            _f("depth", "Depth (mm)", help="default: the V-carve's capped depth"),
            _f("allowance", "Wall allowance (mm)", default=0.0),
            _f("stepover", "Stepover (fraction of tool)", default=0.45, min=0.05, max=1, step=0.05),
            _f("entry", "Entry", "select", default="helix", options=["helix", "ramp", "drop"],
               help="helix: a helix in the roomiest spot; ramp: spiral down round one ring; drop: straight plunge"),
            _f("helix_dia", "Entry helix diameter (mm)", default=5.0, min=1,
               help="each level is entered by a helix this wide (tool-centre path) in the roomiest spot, never a plunge"),
            _f("ramp_deg", "Ramp angle (deg)", default=5.0, min=0.5, max=90, help="steepness of the entry helix"),
            _STEPDOWN,
            _CONV,
            *_ADV,
        ],
    },
    "profile": {
        "label": "Profile (cut out)",
        "fields": [
            *_LAYER,
            _f("side", "Side", "select", default="outside", options=["outside", "inside", "on"]),
            _f("depth", "Depth", "numtext", default="through", help='mm, or "through"'),
            _f("breakthrough", "Break-through (mm)", default=0.3, help="extra depth past the stock when through"),
            _f("allowance", "Allowance (mm)", default=0.0),
            _STEPDOWN,
            _f("entry", "Entry", "select", default="ramp", options=["ramp", "drop"],
               help="ramp: descend along the contour on its longest straight; drop: straight plunge"),
            _f("ramp_deg", "Ramp angle (deg)", default=45.0, min=1, max=90,
               help="each level ramps down this steeply along the longest straight edge, never plunges; 90 = plunge"),
            _CONV,
            _f("tabs.count", "Tabs: count", "int", help="blank = no tabs", group="Tabs"),
            _f("tabs.width", "Tabs: width (mm)", default=6.0, group="Tabs"),
            _f("tabs.height", "Tabs: height (mm)", default=2.0, group="Tabs"),
            _f("tabs.ramp", "Tabs: ramp length (mm)", help="default: 45 degrees", group="Tabs"),
            *_ADV,
        ],
    },
    "vcarve": {
        "label": "V-carve",
        "fields": [
            *_LAYER,
            _f("max_depth", "Max depth (mm)", default=3.0),
            _f("min_depth", "Min depth (mm)", default=0.0),
            _f("surface", "Surface below Z0 (mm)", default=0.0,
               help="carve from a surface this far below Z0, e.g. the floor of a pocket the text is set into"),
            _f("travel_clearance", "Travel height in pocket (mm)", default=1.0, min=0,
               help="when carving inside a pocket (surface above), hop between grooves this far above the pocket floor "
                    "instead of retracting to the safe height; 0 = always retract fully"),
            _f("pocket", "Pocket op", "text", help="id of the pocket op the carving sits in (blank = find it automatically)"),
            _f("overwidth", "Over-width shapes", "select", default="flat", options=["flat", "clamp"],
               help="flat: follow the unreachable core's contour; clamp: flatten the groove along the midline"),
            _f("join_to", "Join grooves to layer", "layer", help="start grooves that end on this layer's stroke at its depth"),
            _f("join_reach", "Join reach (mm)", default=0.35),
            _f("medial_step", "Medial step (mm)", default=0.15),
            _f("fill_arcs", "Fit arcs", "bool", default=False),
            *_ADV,
        ],
    },
}
assert set(OP_SCHEMA) == set(OP_TYPES), "schema out of step with ops.OP_TYPES"

# which tool types suit each operation (the UI preselects the first match)
OP_TOOL_TYPES = {
    "facing": ["end_mill", "bull_nose"],
    "roundover": ["ball_nose"],
    "pocket": ["end_mill", "bull_nose"],
    "profile": ["end_mill", "bull_nose"],
    "vcarve": ["v_bit", "engraver"],
}

TOOL_FIELDS = [
    _f("id", "Id", "text", required=True),
    _f("name", "Name", "text"),
    _f("type", "Type", "select", required=True, options=["end_mill", "ball_nose", "v_bit", "engraver", "bull_nose"]),
    _f("diameter_mm", "Diameter (mm)", required=True, min=0.01),
    _f("length_mm", "Overall length (mm)", required=True),
    _f("flute_length_mm", "Flute length (mm)", required=True),
    _f("shank_diameter_mm", "Shank (mm)", required=True),
    _f("flutes", "Flutes", "int", required=True),
    _f("feed_mm_min", "Feed (mm/min)", required=True),
    _f("plunge_feed_mm_min", "Plunge feed (mm/min)", required=True),
    _f("spindle_rpm", "Spindle (rpm)", "int", required=True),
    _f("half_angle_deg", "Half angle (deg)", help="v-bits / engravers"),
    _f("corner_radius_mm", "Corner radius (mm)", help="bull nose"),
    _f("max_doc_mm", "Max depth of cut (mm)"),
]

PROJECT_FIELDS = [
    _f("name", "Project name", "text"),
    _f("stock.width", "Stock width X (mm)", help="blank = the SVG page width"),
    _f("stock.height", "Stock length Y (mm)", help="blank = the SVG page height"),
    _f("stock.thickness", "Thickness (mm)", default=20.0, required=True),
    _f("stock.material", "Material", "text"),
    _f("stock.svg_origin.0", "SVG origin X (mm)", default=0.0, help="where the SVG page's bottom-left sits on the stock"),
    _f("stock.svg_origin.1", "SVG origin Y (mm)", default=0.0),
    _f("stock.workspace", "Work coordinates", "select", default="G54", options=["G54", "G55", "G56", "G57", "G58", "G59"]),
    _f("stock.z_zero", "Z0 is the stock", "select", default="top", options=["top", "bottom"]),
    _f("machine.z_safe", "Safe Z (mm)", default=5.0),
    _f("output", "Output folder", "text", default="nc", help="relative to the project file"),
]


def schema() -> dict:
    return {
        "op_types": list(OP_TYPES),
        "ops": OP_SCHEMA,
        "op_tool_types": OP_TOOL_TYPES,
        "tool_fields": TOOL_FIELDS,
        "project_fields": PROJECT_FIELDS,
    }


def new_project(name: str, svg_rel: str) -> dict:
    """A minimal valid project for an SVG: no operations yet, sensible stock and machine defaults."""
    return {
        "version": 1,
        "name": name,
        "svg": svg_rel,
        "stock": {"thickness": 20.0, "material": "", "z_zero": "top", "workspace": "G54", "svg_origin": [0.0, 0.0]},
        "machine": {"z_safe": 5.0},
        "output": "nc",
        "tools": [],
        "operations": [],
    }
