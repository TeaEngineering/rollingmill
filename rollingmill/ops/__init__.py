"""G-code generators: each module turns parameters (or an image / SVG) into an MDX-40A program.

They are stand-alone command line tools (``python -m rollingmill.ops.<name> --help``) built on the shared
tool library in :mod:`rollingmill.tools`; the machine driver (:mod:`rollingmill.machine`) and the TUI
(:mod:`rollingmill.tui`) do not depend on them.

    arc_test   arc-direction diagnostic          pocket    spiral-out rectangular pocket
    cuthole    tabbed round through-hole         relief3D  greyscale image -> 3D relief
    maze       random maze, single line          spiral    hypotrochoid, single line
    text       Hershey stroke-font text          totem     rotary-axis turned spindles
    vcarve     SVG -> medial-axis V-carve
"""
