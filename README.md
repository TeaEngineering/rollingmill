RollingMill
======

<img src="logo.png" width="35%" align="left" alt="RollingMill logo">

Open-source USB control stack for Roland DG MDX-series desktop mills, tested on the MDX-40A.

RollingMill communicates directly with the machine over libusb, replacing both the proprietary Windows kernel driver and the VPanel control application. It provides a terminal application that:

* Shows live machine state read-out
* Jogs four axes at variable speed, with cancel
* Moves to stored origins, view position, or arbitrary coordinates
* Controls spindle speed and rotary-axis drilling
* Sets workspace origins and tool diameter offsets
* Streams saved G-code (`.nc` files) to the mill
* Runs on Linux and macOS

![Python versions](https://img.shields.io/pypi/pyversions/rollingmill.svg) ![GitHub Actions Workflow Status](https://img.shields.io/github/actions/workflow/status/TeaEngineering/rollingmill/ci.yml) [![PyPI version](https://badge.fury.io/py/rollingmill.svg)](https://badge.fury.io/py/rollingmill)

<br clear="all">

https://github.com/user-attachments/assets/d28e8a8f-c5a4-4877-8cd2-d2d479c63437

Reverse Engineering
------
The MDX USB protocol was reverse engineered from the official Windows driver stack using Ghidra (and the MCP bridge) and [documented here in this respository](docs/). It should be stated that the Roland DG corporation neither authorised or approved of this work.

The official Windows stack consists of:

* RD25D — kernel-mode USB and printer filter driver
* VPanel — user-space control application

RollingMill implements both layers in Python, and works great on macOS.

Getting started
-----

This library is available from PyPi as `rollingmill`.

    $ pip install rollingmill                                # core: TUI + RML/G-code stream
    $ pip install "rollingmill[maze]"                        # adds maze generator (needs cairo headers on Linux)
    $ pip install "rollingmill[relief]"                      # adds image-carving deps (numpy/pillow/scipy)
    $ pip install "rollingmill[vcarve]"                      # adds SVG V-carving deps (numpy/scipy/scikit-image/svgelements)
    $ rollingmill                                            # launch TUI on real hardware
    $ rollingmill --file sample-nc/example-doc-part.gcode    # stream an NC file

The interactive TUI exposes the following keybindings:

**Jogging**

| Key | Action |
|-----|--------|
| <kbd>←</kbd> / <kbd>→</kbd> | X axis −/+ |
| <kbd>↑</kbd> / <kbd>↓</kbd> | Y axis −/+ |
| <kbd>a</kbd> / <kbd>z</kbd> | Z axis +/− (`a` raises, `z` lowers) |
| <kbd>[</kbd> / <kbd>]</kbd> | A axis −/+ |
| <kbd>Esc</kbd> | cancel an in-flight jog |
| <kbd>f</kbd> | cycle jog speed: vslow / slow / medium / fast |
| <kbd>1</kbd>…<kbd>5</kbd> | step size: XYZ 0.01 / 0.1 / 1.0 / 10.0 / 50.0 mm — A 0.01 / 0.1 / 1.0 / 10.0 / 90.0° |

**Speeds & Feeds**

| Key | Action |
|-----|--------|
| <kbd>s</kbd> | spindle on / off |
| <kbd>d</kbd> | A-axis rotary drilling on / off |
| <kbd>&lt;</kbd> / <kbd>&gt;</kbd> | spindle target RPM −500 / +500 |
| <kbd>o</kbd> | choose what <kbd>-</kbd> / <kbd>+</kbd> adjust: spindle, feed or both |
| <kbd>-</kbd> / <kbd>+</kbd> | selected override % −10 / +10 |

**Dialogs**

| Key | Action |
|-----|--------|
| <kbd>c</kbd> | coordinate systems (activate / move-to / overwrite) |
| <kbd>m</kbd> | Move-To picker (presets + User Specify numeric entry) |
| <kbd>t</kbd> | tool diameter offsets |
| <kbd>n</kbd> | command mode: RML-1 / NC Code / automatic, plus the NC Code preferences (tool-diameter offset paths Type A / Type B, decimal-point method, optional block); <kbd>Space</kbd> selects, <kbd>Enter</kbd> applies |
| <kbd>b</kbd> | Z0 sensor probe dialog (sets the Z origin of User, EXOFS or G54–G59 using probe) |
| <kbd>q</kbd> | quit |

**Cut panel** (only when `--file` is given)

| Key | Action |
|-----|--------|
| <kbd>r</kbd> | run — stream the file continuously to the end |
| <kbd>x</kbd> | step — send one block; or, while running, stop after the current block |


Resuming a job part-way
-----

    $ rollingmill --file part.nc --resume-line 615

starts the job at line 615 instead of the top, for picking up after a stop or a snapped bit. The blocks before that line are replayed in memory (units, distance mode, plane, work offset, feed, spindle, tool position) and replaced by a short preamble: restore that state, rapid up to a clearance Z, move across to the X/Y the program had reached, and descend in Z at the program's own plunge feed. The original blocks from line 615 on are then sent unchanged. The plan is shown in the log pane, and nothing moves until you press <kbd>r</kbd>.

If line 615 is inside something that can't be joined mid-way (cutter compensation, a canned cycle, or a position that isn't known yet), the start is walked back block by block to the nearest line where it can, and the log says how far and why. Resume is refused if G92 or G50/G51 appear before the line, or if the line is past the program's `M30`.

* `--resume-safe-z Z` sets the clearance height (default: the highest `G00` Z in the program, which the program itself already uses).
* `--resume-plunge-feed F` sets the descent feed.
* `python -m rollingmill.resume part.nc 615 -o resumed.nc` writes the rewritten program out so you can read it first.

Check the tool, Z0 and work offset are the same as the original run: nothing can detect that they moved.

Gotchas/Notes using the mill
-----

* If your NC-code 'crashes' the Z position above absolute machine zero (i.e. at the top of the machine), then the machine's interpreter starts running all future G codes as rapid moves flattened against Z=0 (all feeds become rapid moves, descending is inhibited) until the end of the program. This is quite terrifying should it happen, but is a machine feature.
* If you send NC-code (i.e. G-code) in RML-1 mode, it will hang. Recovery for now is a power-cycle.
* The progress display during a cutting job is that of filling the machine buffer, rather than the actual block being executed, which usually runs a few blocks behind. It's a shame there are not two counters so that this could be made 100% accurate.
* There might be an issue with storing A-axis values in workspace offsets and recalling them, as sometimes I get an extra +360° rotation on recall.
* The geometry of the mill means that without tooling, it is fairly difficult (but not impossible) to crash. The rotary axis makes this much easier as the firmware allow the collet to hit the vice area.
* Be warned that bad, terrible things could happen driving your hardware with this experimental software, due to known or unknown bugs or defects, for which you entirely agree to take all risks in operating and hold the contributors blameless.


MDX GCode Intepreter Notes
----

* G-codes must be two digits (`G01`, `G00` etc)
* Dont forget to turn the spindle on (Sxxxx M03) otherwise the machine will fault on the first `G01` operation
* Ensure all `XYZ` values have a decimal point, and no more than 3 digits of precision
* Feed rates need a decimal point too
* Machine coordinate moves `G53` must be always given in `G90` absolute programming. Specifying G53 in G91 incremental results in an error.
* No embedded parenthesis within a G-code comment
* Decimal G-codes (e.g. `G38.2`, `G90.1`) are not supported
* Comments must be on their own line: no inline comments after code, e.g. `G01 X1.0 (note)`

`rollingmill.check` lints an NC file, and prints an estimate of the milling time. `rollingmill --file` refuses to stream a file that fails.

```
$ python -m rollingmill.check sample-nc/hole47.gcode
sample-nc/hole47.gcode: OK (140 blocks)
Estimated time: 2m 57s (cutting 2m 44s, rapid 12s, dwell 0s, commands 0s; 97 moves, 1017 mm path)
```

The rules are:

| Rule | Checks |
|------|--------|
| 1 | no embedded parenthesis within a comment |
| 2 | a comment that opens with `(` must close with `)` |
| 3 | G-codes must have two digits (`G01`, not `G1`) |
| 4 | no `G01`/`G02`/`G03` cutting move before the spindle is started with `M03` |
| 5 | no inline comments: a `(` comment must be on a line of its own |
| 6 | no decimal G-codes (`G38.2`, `G90.1`) |
| 7 | only supported G-codes (e.g. `G64` is rejected) |
| 8 | only supported M-codes (e.g. `M04` and `M08` are rejected) |

The supported G- and M-code lists for rules 7 and 8 come from section 2-7 "List of Words" (printed pages 63–64) of Roland's NC Code Reference Manual.

If the file breaks a rule, each problem is shown gcc-style with the offending line and a caret, and the exit code is 1 (0 is clean, 2 is an I/O error):

```
Input file failed validation:
broken.gcode:1:4: [rule 1] embedded parenthesis in comment
(a (b)
   ^
broken.gcode: 1 warning(s)
```

The estimate assumes the tool starts at the workspace origin and moves at the programmed feed, with no acceleration model. Every move or dwell is counted as taking at least 150 ms, roughly the streamer's per-block pace, which keeps files made of thousands of tiny moves within about 5% of real run time. The defaults were fitted to recorded USB traces of completed jobs (rapid XY ~3000 mm/min, rapid Z ~1800 mm/min); jobs made of long blocks still vary by ±20–30% with the UI feed override (`-`/`+`), which the static estimate cannot know. Set them for your machine if it differs:

| Option | Default | Meaning |
|--------|---------|---------|
| `--rapid-xy MM_MIN` | 3000 | XY rapid speed (`G00`) |
| `--rapid-z MM_MIN` | 1800 | Z rapid speed (`G00`) |
| `--feed-override PCT` | 100 | cutting feed override, as set on the TUI with <kbd>-</kbd> / <kbd>+</kbd> |
| `--min-op SEC` | 0.15 | minimum time for any move or dwell |
| `--spindle-up SEC` | 4 | wait after `M03`/`M04` starts a stopped spindle (measured: motion begins ~4 s after `M03`) |
| `--no-estimate` | | lint only |

For example, with the feed override at 80% the same file takes longer:

```
$ python -m rollingmill.check --feed-override 80 sample-nc/hole47.gcode
sample-nc/hole47.gcode: OK (140 blocks)
Estimated time: 3m 38s (cutting 3m 25s, rapid 12s, dwell 0s, commands 0s; 97 moves, 1017 mm path)
```

You can visualise the MDX toolpaths with my [online G-code viewer](https://shucksmith.uk/NCviewer/).

ZCL-40A 4th Axis
----
When this unit is installed, the X-, Y-, and Z-axis travel of the MDX-40A is reduced:

| Axis | MDX-40A     | MDX-40A + ZCL-40A      |
|------|-------------|------------------------|
| X    | 0 → 305 mm  | 34 → 305 mm            |
| Y    | 0 → 305 mm  | 0 → 305 mm             |
| Z    | 0 → −105 mm | 0 → −68 mm             |
| A    | —           | 0 → 360° (continuous)  |

These limits are enforced in firmware, including from the physical jog controls on the machine itself. The X-restriction clears the rotary axis body, but not the rotary vice or tailstock, so care is needed.


Tool library
-----

The path emitters (`relief3D`, `totem`, `maze`, `spiral`, `text`, `cuthole`, `pocket`) share a host-side cutting-tool library at `~/.rollingmill/tools.json`. Each entry carries geometry (type, diameter, length, V-bit half-angle, etc.) plus suggested feeds and spindle speed, and may reference one of the 8 firmware diameter-offset slots.

```
$ python -m rollingmill.tools init     # seed with a 6mm end mill, 3mm ball nose, 60° V-bit
$ python -m rollingmill.tools list
$ python -m rollingmill.tools show ball_3mm
```

Emitters accept `--tool <id>` to pull defaults for `--feed`, `--plunge-feed` and `--spindle-rpm` (and for `totem`, `--tool-diameter`). Explicit flags always override the tool's defaults. The file is plain JSON and can be hand-edited; the `relief3D` carver requires `--tool` since it needs the cutter's tip shape for collision-free path planning.


Engraving text
-----

`rollingmill.ops.text` renders a text string to a G-code file using a Hershey stroke font from the `pyhershey` library. Glyphs carry per-character advance-width metrics, so spacing is naturally kerned. The output is plain RS-274 intended to be streamed via the TUI's `--file` flow.

```
python -m rollingmill.ops.text \
    --text "Parcels" \
    --out /tmp/label.gcode \
    --height 8 \
    --z-cut -0.1 --z-safe 2 \
    --feed 200 \
    --workspace G54
```

`--workspace G54..G59` is optional; when set, the matching WCS-select word is emitted in the header so the cut runs against that work-offset.

Then load on the machine: `rollingmill --file /tmp/label.gcode`.

The default font is `roman_simplex`. List all available fonts with `--list-fonts`; pass any name (e.g. `--font gothic_german_triplex`) to switch. Use `--letter-spacing 1.5` to add (or, with a negative value, remove) extra mm of gap after each glyph's natural advance.

 ![Engraving text](docs/screenshots/engraving-text.png)

Drawing spirals
-----

`rollingmill.ops.spiral` renders [hypotrochoids](https://en.wikipedia.org/wiki/Hypotrochoid), the curve traced when a small toothed wheel rolls inside a fixed toothed ring. You give it the two gear tooth counts and a pen-arm length, and it emits a single closed pen-down/pen-up loop scaled to fit your requested overall radius.

```
python -m rollingmill.ops.spiral \
    --ring 96 --rotor 52 --pen 30 \
    --radius 40 --x0 100 --y0 100 \
    --out /tmp/spiral.gcode \
    --workspace G54
```

`--ring R` and `--rotor r` are tooth counts (`R` strictly greater than `r`). `--pen d` is the pen-arm length measured in the *same* tooth-count units as the rotor: `d < r` gives smooth curtate lobes, `d = r` gives a hypocycloid with cusps, `d > r` gives prolate loops. `--radius` is the desired max radial extent of the finished drawing in mm, centred on `(--x0, --y0)`. The curve closes exactly after `2π · r / gcd(R, r)` of the rolling parameter.

The output uses `G02` / `G03` arcs with incremental I/J offsets — each arc is fitted adaptively to the true hypotrochoid, with maximum deviation bounded by `--chord-tol` (default 0.05 mm).

Then load on the machine: `rollingmill --file /tmp/spiral.gcode`.

 ![Drawing spirals](docs/screenshots/spirals.png)

Cutting holes
-----

`rollingmill.ops.cuthole` mills a round through-hole of a given outer diameter in thin sheet, centred on the workspace origin, leaving a few break-off tabs so the disc stays captive until you finish it with a scalpel/craft knife. The tool follows the *inside* of the hole (cutter-centre radius `OD/2 − tool_dia/2`), so the finished hole diameter equals `--od`.

```
python -m rollingmill.ops.cuthole \
    --od 47 \
    --out /tmp/hole.gcode \
    --tool-dia 5 \
    --thickness 1.5 \
    --tabs 4 --tab-frac 0.05 \
    --z-step 0.1 \
    --workspace G54
```

`--od` is the finished hole diameter in mm; `--tool-dia` is the end-mill diameter (default 5, or pulled from `--tool`). The cut ramps down in flat passes of `--z-step` mm (default 0.1) until it breaks through `--thickness` (default 1.5) plus a small `--overcut` (default 0.1) into the backing. `--tabs` sets the number of evenly spaced tabs (default 4, at N/S/E/W) and `--tab-frac` their width as a fraction of the OD (default 0.05 = 5%); tabs are left at full thickness, the tool lifting clear over each one on every pass. Pass `--x0`/`--y0` if the hole centre isn't the work-offset origin.

With `--helix` the tool descends continuously along the arcs (one `--z-step` of pitch per revolution) instead of stepping in flat passes, finishing with one flat pass at full depth. 

Roughing a pocket
-----

`rollingmill.ops.pocket` roughs/flattens a rectangular area down to a given depth, stepping down `--z-step` mm per level. Each level is entered by a helical ramp round the centre (no straight plunge), then spirals outwards in G02/G03 arcs (rounded-rectangle turns spaced `--stepover` × tool diameter apart), then squares the corners with a perimeter pass. The cutter stays inside the rectangle, so `--width` × `--height` is the finished pocket size.

```
python -m rollingmill.ops.pocket \
    --width 60 --height 40 --depth 2 \
    --out /tmp/pocket.gcode \
    --tool-dia 3 --stepover 0.45 --z-step 0.5 \
    --workspace G54
```

The workspace origin (X0 Y0 Z0 = top of stock) is the pocket's lower-left corner; pass `--center-origin` if it is the centre instead. Climb milling by default; `--conventional` reverses the spiral.

Drawing mazes
-----

`rollingmill.ops.maze` carves a random rectangular maze using the [`erbsland-maze`](https://pypi.org/project/erbsland-maze/) library, extracts the wall *centerlines* (one stroke per wall, not the outline of a thick wall), and emits a G-code program to scribe the walls. Start- and end-of-path rooms are flagged with small marker squares.

```
python -m rollingmill.ops.maze \
    --out /tmp/maze.gcode \
    --width 100 --height 100 \
    --cell 4 --wall 1.7 \
    --seed 42 \
    --x0 100 --y0 100 \
    --feed 200 \
    --workspace G54
```

`--width` and `--height` set the overall canvas in mm; `--cell` is the grid pitch and `--wall` is the wall thickness used when laying out the cells. `--seed` makes the maze reproducible (a random seed is chosen and echoed into the header if omitted). `--endpoints {none,outline,filled}` selects how the two path-end rooms are marked (default `outline`).

Then load on the machine: `rollingmill --file /tmp/maze.gcode`.

 ![Drawing mazes](docs/screenshots/mazes.png)

3D relief carving
-----

`rollingmill.ops.relief3D` takes a 2D greyscale image and carves it as a depth-modulated relief: white pixels stay at the top of the stock, black pixels are cut down to the deepest Z. The chosen cutter's tip shape (ball-nose dome, V-bit cone, end-mill disc) is convolved into the heightmap so the finishing pass never tries to dive into detail the bit can't physically reach. The result is a single boustrophedon raster.

This is a v1 *finishing pass only* — no roughing, no tool change. Use a ball-nose cutter, and rough out deep regions yourself first if your `--z-min` is more than a millimetre or two below the surface.

Image-carving needs the `relief` extra:

```
pip install "rollingmill[relief]"
```

Then:

```
python -m rollingmill.ops.relief3D \
    --image my-photo.png \
    --tool ball_3mm \
    --stock-width 80 --stock-height 30 \
    --z-min -1.5 \
    --workspace G54 \
    --out /tmp/relief.gcode
```

The image is rescaled to fit `--stock-width × --stock-height` at the resampling pitch (`--pitch`, default = tool radius / 4). `--stepover` controls raster row spacing (default = tool diameter × 0.3). `--gamma` applies a tone curve to the heightmap, and `--invert` flips the brightness-to-depth mapping. Defaults for feed, plunge feed and spindle RPM are pulled from the `--tool` entry.

Then load on the machine: `rollingmill --file /tmp/relief.gcode`.

V-carving an SVG
-----

`rollingmill.ops.vcarve` is a general-purpose SVG → G-code converter for a V-bit. It classifies every shape as either a **filled region** or a **stroke-only path** and carves each the right way. A V-bit's groove width and depth are locked together by its half-angle (`depth = clearance / tan(half_angle)`), so:

* **filled regions** (bold letterforms, solid logos) are carved along their **medial axis** — plunging deeper where the shape is wider, tapering to sharp points at terminals (classic sign-carving). The medial axis is computed **directly from the vector outline** — the interior of the boundary's Voronoi diagram (`--medial-step` sets how finely the outline is sampled, default 0.15 mm) — with no rasterisation. That is robust where a raster skeletoniser fails: it keeps a clean convex glyph like a diamond (◆) as its full cross instead of collapsing it to a dot, and never loses a tiny dot like the one on a colon. Optionally, `--fill-arcs` fits curved medial runs (the bowls of O/C/S/R) to **G02/G03 arcs**, emitted as **helices** (`G0{2,3} X Y Z I J`) where the fill's depth ramps along the curve (`--fill-arc-tol` sets the tolerance); by default fills emit `G01` only. And
* **stroke-only paths** (a logo outline, an arrow) are carved along their **vector centreline** at a *constant* depth read directly from the declared stroke width. Using the vector width — rather than rasterising the stroke — avoids cutting too deep where anti-aliased edges blur the line, or where strokes cross and their filled union looks wider than the line really is. Marker arrowheads (`marker-start`/`marker-end`) are expanded and carved too.

  Where a run of a stroke lies on a circle, it is emitted as a native **G02/G03 arc** rather than a chain of short line moves — faster and more accurate on the mill, and a smaller program. Only **curve-origin** geometry (SVG `A` arcs, or Bézier curves, and medial runs) is an arc candidate; straight **line** segments are never arc-fitted, so a sharp corner between two lines (e.g. a triangle vertex) stays a crisp corner instead of being rounded into a tiny arc. `--arc-tol` sets the fitting tolerance (default 0.02 mm) and `--no-arcs` disables it.

  A plain centreline groove would round off convex corners (by half the stroke width) and line ends. To recover the sharp features, the stroke's **join and cap style** drives short *sharpening spurs* that ramp the cut to zero depth right at the point: a **miter** join gets a spur along the outer bisector to the miter tip (falling back to **bevel** past `stroke-miterlimit`), **butt**/**square** caps get squared ends, and **round** joins/caps are left as-is (the V-bit already rounds them). So a stroked triangle carves with crisp corners, not radiused ones.

Prep the SVG in Inkscape first: convert text to paths (`Path ▸ Object to Path`), delete any raster tracing images, and set the document size to your workspace. Fills *and* strokes (any colour) are carved; a stroke's depth follows its width, so set line weights deliberately (e.g. 1 mm ≈ 0.87 mm deep with a 60° bit).

V-carving needs the `vcarve` extra (everything is read from the SVG vectors — no Inkscape at run time):

```
pip install "rollingmill[vcarve]"
```

Then:

```
python -m rollingmill.ops.vcarve \
    --svg drawing.svg \
    --tool vbit_60 \
    --page-w 300 --page-h 300 \
    --max-depth 3 --stepdown 0.6 --min-depth 0.3 \
    --workspace G54 \
    --out /tmp/vcarve.gcode
```

The page is mapped 1:1 onto the bed with the SVG's top-left at `(--x0, --y0)` and the Y axis flipped to the machine's front-left origin. `--medial-step` sets how finely a filled outline is sampled for the Voronoi medial (mm, default 0.15); finer resolves narrow necks and small counters at the cost of speed. Depth is clamped to `--max-depth` and reached in `--stepdown` roughing passes; `--min-depth` floors faint filled grooves without blunting the sharp letter terminals (it does not affect strokes, whose depth is exact from their width). `--stroke-flatten` controls how finely curved strokes are sampled, and `--no-markers` skips arrowhead expansion. `--preview` writes **two** companion files: a carved-surface **PNG** — modelling the swath the V-bit actually removes (a cone of radius `depth × tan(half_angle)` around each toolpath), colouring every pixel by the *deepest* cut reaching it (deep = blue, shallow = pale), supersampled and antialiased — and a vector **SVG** of the recovered toolpath centrelines, each a thin depth-coloured line (tool placement vs the PNG's removed area). Both are in the drawing's orientation; they default to `<out>.png`/`<out>.svg`, or pass `--preview path.png`. `--preview-pitch` sets the PNG resolution in mm/px (default 0.25 → ~1200 px for a 300 mm page; smaller makes a larger image). `--half-angle`, feeds and RPM default from the `--tool` entry. Pass `--png <mask.png>` instead of `--svg` to medial-axis a pre-rendered raster mask directly (the raster skeletoniser fallback, mainly for testing); `--pitch` then sets its mm/pixel resolution.

Then load on the machine: `rollingmill --file /tmp/vcarve.gcode`.

Turning totems on the rotary axis
-----

`rollingmill.ops.totem` renders a stack of turned-spindle shapes as 4-axis g-code for the MDX-40A with the ZCL-40A rotary attachment. The workpiece extends along **X**, the **A** axis rotates it around X, and each section of the totem is a cross-section shape (cylinder, ellipse, donut, or regular polygon) stacked along the length.

```
python -m rollingmill.ops.totem \
    --out /tmp/totem.gcode \
    --shape cylinder:10:20 \
    --shape hex:12:15 \
    --shape donut:14:25 \
    --shape square:11:18 \
    --shape empty:10 \
    --stock-radius 15 --safe-radius 20 \
    --tool end_6mm \
    --workspace G54
```

Each `--shape NAME:SIZE:LENGTH` stacks one section on the totem in command-line order, starting at `--x0`. `SIZE` is the **circumscribed / maximum radius** in mm (distance from the rotation axis to a polygon corner, or to the cylinder/ellipse outer radius). `LENGTH` is the extent along X in mm. Valid shapes are `cylinder`, `ellipse`, `donut` (a half-sine bead bulging from `size/2` at the ends to `size` at the centre), the regular polygons `triangle` / `square` / `pentagon` / `hex` / `octagon`, and `empty` (a no-cut spacer specified as `empty:LENGTH`).

Round shapes step A finely (`--angle-step`, default 5°) and sweep X back-and-forth at each Z depth. Polygon shapes index A to one position per face and raster the face rectangle in X/Y at descending Z; each face overshoots the inset rectangle in Y toward its next-to-be-cut neighbour to pre-clear the shared corner so no unsupported wedge of stock is left behind, with the per-pass overshoot sized to the cylindrical stock's half-chord at the current Z (full extension at the deepest pass, none near the stock surface). Every A-axis rotation is preceded by a retract to `--safe-radius` (absolute Z clearance, must be ≥ `--stock-radius`) and a return to Y=0 so the tool clears the partly-cut workpiece.

Then load on the machine: `rollingmill --file /tmp/totem.gcode`.

See also
----
* [10maurycy10/gcode2rml](https://github.com/10maurycy10/gcode2rml) can translate g-code to RML
* [fibasile/pi.mill](https://github.com/fibasile/pi.mill) can stream RML over serial ports to the MDX15/MDX20 previous generation


## CAM projects (`rollingmill.cam`)

A project JSON describes the stock and an ordered list of operations; each one is planned into an abstract toolpath
(rapid / line / arc plus the regions it works on), then post-processed to one MDX `.nc` file per operation.

```
pip install -e '.[cam]'
python -m rollingmill.cam.build project.json        # writes <output>/NN_<op id>.nc and lints them
python -m rollingmill.cam.serve project.json        # web UI on http://127.0.0.1:8765/
```

Operation types: `vcarve` (medial carve of a layer, strokes at constant depth), `pocket` (flat clear of a layer, or
of a V-carve's over-width area via `"region": {"from_vcarve": "<id>"}`), `profile` (inside/outside/on, `"depth": "through"`,
optional `tabs`), `roundover` (ball nose, `radius`) — **profile and roundover keep the SVG's lines and arcs exact**: Bézier curves are converted once to tangent-continuous arcs (within 0.005 mm), offsets are computed analytically (lines stay lines, arcs stay concentric arcs, round joins at sharp convex corners), and the result is written as `G01`/`G02`/`G03` (helical under tabs). **V-carving inside a pocket** (`surface` set, e.g. lettering in a recess): between grooves the cutter hops `travel_clearance` (default 1 mm) above the pocket floor instead of retracting to the safe height, whenever the straight hop stays inside the pocket (found automatically from an earlier pocket op of that depth, or named with `pocket`); otherwise it retracts fully. **Entry** (`entry`: how an operation gets down to each cutting depth; `Builder.helix_down` / `ramp_ring` / `drop` in `cam/ir.py`): `helix` — a plain circular helix (`helix_dia`, default 5 mm, at `ramp_deg`, default 5°) in the roomiest spot, shrinking to fit narrow ones; `ramp` — descend along the path being cut (pocket: spiral round one ring; profile/roundover: along the longest straight edge at `ramp_deg`, default 45°, each level starting further along the edge — spread over its length, or 1% of the contour if there is none — and re-cutting the ramp at full depth as it closes the loop); `drop` — a straight plunge. Defaults and what each supports: `pocket` helix (helix/ramp/drop), `facing` helix (helix/drop), `profile` and `roundover` ramp (ramp/drop). Separate pockets are cut one after another. If a contour cannot be offset reliably (the tool is bigger than a feature, shapes touch or nest, a layer has counters), the operation fails with a message rather than falling back to a polygon approximation, `facing` (skim a bowed top flat, see below). Each takes `layer` (id or Inkscape label) and optionally
`elements` / `exclude` (SVG element ids). `<text>` is rendered to outlines automatically, so the SVG stays editable.
Tools come from `~/.rollingmill/tools.json` plus an inline `tools` list in the project.

**Editing in the web UI.** `python -m rollingmill.cam.serve project.json` serves the plan *and* an editor: every
project, stock, tool and operation value can be changed in the page (Edit, or ✎ on an operation), operations can be
added, duplicated, reordered and deleted, and **New project…** builds a project from an SVG (pick one under the
project folder, or upload it) with no hand-written JSON. Edits are validated and written to the project file (the
file stays the source of truth: edit it by hand and the page follows). **Write NC** writes the `.nc` files. The UI can
only create, open and upload files below `--root` (default: the project's folder), and write requests must come from
the page itself (custom header + local Host check).

`facing` ports `rollingmill.ops.pocket`'s spiral (helical entry per level, climb milled, sharp perimeter pass) to the IR.
Touch Z0 off on the highest spot; `"depth": 1.0` is how much to remove below it, cut from Z0 down to `-depth`. Then
re-touch Z0 on the faced surface before the next op. The area is `region.rect` `[x0,y0,x1,y1]` (machine mm), else the
bounds of `layer`, else the whole stock; `margin` / `inset` grow or shrink it; `overhang` is how far the cutter body reaches past the area edge (default one tool radius = centre on the edge; `0` = cutter edge flush, e.g. facing exactly to the stock edge); `stepdown` (default 0.5), `stepover`
(fraction of tool, 0.5).

V-carves cap their depth at the tool's flute length / `max_depth`. Where a shape is wider than the bit can cut, the
op warns and by default (`"overwidth": "flat"`) follows the contour of the unreachable core at the capped depth, so the groove walls still reach the outline and the core is left as a raised midrib (`"clamp"` just flattens the groove floor along the midline), and exposes the
unreachable area as the `excess` region for a pocket op to clear.

A V-carve can also take `"join_to": "<layer>"` (e.g. `"border"`): grooves that end on the edge of that layer's stroked groove start instead on its centreline at its depth, so the two grooves open into each other without a ridge.

The same layer selection works on the standalone tool: `python -m rollingmill.ops.vcarve --list-layers x.svg`,
`--layer NAME`, `--element ID`, `--exclude ID`.
