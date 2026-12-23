"""python -m rollingmill.cam.build project.json [--out DIR] [--only OPID ...] [--no-lint]"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from rollingmill.cam.project import Project, ProjectError


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Plan a rollingmill CAM project and write one .nc per operation")
    ap.add_argument("project", type=Path)
    ap.add_argument("--out", type=Path, default=None, help="output directory (default: project 'output' or ./nc)")
    ap.add_argument("--no-lint", action="store_true", help="skip the MDX NC lint of the generated files")
    args = ap.parse_args(argv)
    try:
        prj = Project.load(args.project)
    except ProjectError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    plans = prj.plan_all()
    for oid, msg in prj.errors.items():
        print(f"ERROR  {oid}: {msg}", file=sys.stderr)
    files = prj.write_nc(args.out, plans)
    rc = 1 if prj.errors else 0
    for plan, f in zip(plans, files, strict=True):
        st = plan.stats()
        print(f"{f.name:34} {plan.tool.id:10} {st['est_minutes']:6.1f} min  z {st['min_z']:6.2f}  {plan.label}")
        for w in plan.warnings:
            print(f"    warning: {w}")
        if not args.no_lint:
            from rollingmill.cutjob import NCLintError, load_nc_blocks

            try:
                load_nc_blocks(f.read_bytes())
            except NCLintError as e:
                rc = 1
                print(f"    LINT FAILED: {len(e.warnings)} warning(s), first: {e.warnings[0]}", file=sys.stderr)
    print(f"wrote {len(files)} file(s) to {files[0].parent if files else prj.output_dir}")
    return rc


if __name__ == "__main__":
    sys.exit(main())
