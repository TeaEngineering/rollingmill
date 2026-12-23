"""Serve the web UI for a CAM project: view the plan, and edit the project file from the page.

    python -m rollingmill.cam.serve project.json [--port 8765] [--no-open]

The project JSON and SVG are re-read whenever they change on disk, so edit them
in your editor / Inkscape and the page refreshes itself.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from shapely.geometry import LineString

from rollingmill import tools as _tools
from rollingmill.cam import schema, svgprep
from rollingmill.cam.ir import OpPlan
from rollingmill.cam.ops import _polys
from rollingmill.cam.project import Project, ProjectError

WEB = Path(__file__).parent / "web"
MIME = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8", ".css": "text/css", ".svg": "image/svg+xml", ".json": "application/json"}


def _arc_pts(px, py, m, step=0.25):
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
    n = max(2, int(abs(sweep) * r / step))
    return [(m.cx + r * math.cos(a0 + sweep * k / n), m.cy + r * math.sin(a0 + sweep * k / n), 0.0) for k in range(1, n + 1)]


def _geom_json(g) -> list:
    return [[[[round(x, 3), round(y, 3)] for x, y in ring.coords] for ring in [p.exterior, *p.interiors]] for p in _polys(g)]


def plan_viz(plan: OpPlan, with_paths: bool = True) -> dict:
    d = {
        "id": plan.id,
        "type": plan.type,
        "label": plan.label,
        "layer": plan.layer,
        "tool": plan.tool.to_dict(),
        "params": plan.params,
        "warnings": plan.warnings,
        "notes": plan.notes,
        "stats": plan.stats(),
        "groups": [{"label": g.label, "kind": g.kind, "z_min": round(g.z_min, 3)} for g in plan.groups],
        "regions": {k: _geom_json(v) for k, v in plan.regions.items() if not v.is_empty},
    }
    if with_paths:
        paths, cur, grp, px, py, pz = [], [], None, None, None, None
        rap = []

        def flush():
            nonlocal cur
            if len(cur) > 1:
                ls = LineString([(x, y) for x, y, _ in cur]).simplify(0.02)
                keep = {(round(x, 4), round(y, 4)) for x, y in ls.coords}
                pts = [[round(x, 2), round(y, 2), round(z, 2)] for x, y, z in cur if (round(x, 4), round(y, 4)) in keep]
                paths.append({"g": grp, "pts": pts})
            cur = []

        for m in plan.moves:
            if m.kind == "rapid":
                flush()
                if px is not None and (abs(m.x - px) > 1e-6 or abs(m.y - py) > 1e-6):
                    rap.append([[round(px, 2), round(py, 2)], [round(m.x, 2), round(m.y, 2)]])
                px, py, pz = m.x, m.y, m.z
                continue
            if m.group != grp or not cur:
                flush()
                grp = m.group
                cur = [(px, py, pz)] if px is not None else []
            if m.kind == "arc":
                for x, y, _ in _arc_pts(px, py, m):
                    cur.append((x, y, m.z))
            else:
                cur.append((m.x, m.y, m.z))
            px, py, pz = m.x, m.y, m.z
        flush()
        d["paths"], d["rapids"] = paths, rap
    return d


class State:
    """Plans for the project, recomputed when any input file changes."""

    def __init__(self, path: Path, root: Path | None = None):
        self.path = path
        self.root = (root or path.parent).resolve()  # the UI may only create / open / upload files below this
        self.lock = threading.Lock()
        self._sig = None
        self.project: Project | None = None
        self.plans: list[OpPlan] = []
        self.error: str | None = None
        self._layer_cache: dict = {}
        self.bind_host = "127.0.0.1"

    def _signature(self):
        sig = []
        try:
            sig.append(self.path.stat().st_mtime_ns)
            data = json.loads(self.path.read_text())
            svg = (self.path.parent / data.get("svg", "")).resolve()
            sig.append(svg.stat().st_mtime_ns)
        except (OSError, json.JSONDecodeError):
            pass
        try:
            sig.append(_tools.default_path().stat().st_mtime_ns)
        except OSError:
            pass
        return tuple(sig)

    def refresh(self) -> bool:
        with self.lock:
            sig = self._signature()
            if sig == self._sig and self.project is not None:
                return False
            self._sig = sig
            self._layer_cache.clear()
            try:
                self.project = Project.load(self.path)
                self.plans = self.project.plan_all()
                self.error = None
            except (ProjectError, OSError) as e:
                self.error, self.plans = str(e), []
            return True

    def switch(self, path: Path) -> None:
        with self.lock:
            self.path, self._sig, self.project, self.plans, self.error = path, None, None, [], None
            self._layer_cache.clear()

    def inside(self, rel: str | Path) -> Path:
        """Resolve ``rel`` (relative to the root) and refuse anything that escapes it."""
        p = (self.root / rel).resolve()
        if p != self.root and self.root not in p.parents:
            raise ValueError(f"{rel} is outside {self.root}")
        return p

    def files(self) -> dict:
        skip = {".venv", "venv", "node_modules", "__pycache__", ".git", "nc"}
        svgs, projects = [], []
        for dirpath, dirs, names in os.walk(self.root):
            dirs[:] = sorted(d for d in dirs if d not in skip and not d.startswith("."))
            depth = len(Path(dirpath).relative_to(self.root).parts)
            if depth > 3:
                dirs[:] = []
            for n in sorted(names):
                f = Path(dirpath) / n
                rel = str(f.relative_to(self.root))
                if n.lower().endswith(".svg"):
                    svgs.append(rel)
                elif n.lower().endswith(".json"):
                    try:
                        d = json.loads(f.read_text())
                        if isinstance(d, dict) and "svg" in d and "operations" in d:
                            projects.append(rel)
                    except (OSError, ValueError, TypeError):
                        pass
        cur = str(self.path.relative_to(self.root)) if self.root in self.path.parents else str(self.path)
        return {"root": str(self.root), "svgs": svgs, "projects": projects, "current": cur}

    def save_config(self, data: dict) -> None:
        """Validate and atomically write the whole project file; refuses (writes nothing) if it is unusable."""
        if not isinstance(data, dict) or not isinstance(data.get("operations", []), list):
            raise ProjectError("project must be an object with an 'operations' list")
        for o in data.get("operations", []):
            if not isinstance(o, dict):
                raise ProjectError("every operation must be an object")
        Project(self.path, data).validate()
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(data, indent=2) + "\n")
        os.replace(tmp, self.path)
        self._sig = None  # force a re-plan on the next read

    def layer_svg(self, layer: str) -> str:
        if layer not in self._layer_cache:
            self._layer_cache[layer] = svgprep.prepare_svg(self.project.svg_path, layer=layer)
        return self._layer_cache[layer]

    def overview(self) -> dict:
        p = self.project
        if p is None:
            return {"error": self.error}
        from rollingmill.cam.layers import svg_size_mm

        w, h = svg_size_mm(p.svg_path)
        used = {o.get("tool") for o in p.data.get("operations", [])}  # from the config, so ops that fail to plan still count
        lib = p.tool_library()
        base_ids = {t.id for t in _tools.load()}  # tools that exist without this project's own definitions
        return {
            "name": p.data.get("name", p.path.stem),
            "file": p.path.name,
            "error": self.error,
            "sig": list(self._sig),
            "stock": p.stock,
            "svg": {"w": w, "h": h, "path": str(p.svg_path)},
            "layers": [{"id": ly.id, "label": ly.label, "hidden": ly.hidden} for ly in svgprep.list_layers(p.svg_path)],
            "tools": [dict(t.to_dict(), used=t.id in used, in_library=t.id in base_ids) for t in lib.values()],
            "errors": p.errors,
            "setup": p.setup(self.plans),
            "operations": [
                dict({k: v for k, v in plan_viz(pl, with_paths=False).items() if k != "regions"}, tool_change=i == 0 or pl.tool.id != self.plans[i - 1].tool.id)
                for i, pl in enumerate(self.plans)
            ],
            "output_dir": str(p.output_dir),
        }


def make_handler(state: State):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # quiet
            pass

        def _send(self, body: bytes, ctype: str, code: int = 200):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(json.dumps(obj).encode(), MIME[".json"], code)

        def handle(self):
            try:
                super().handle()
            except (BrokenPipeError, ConnectionResetError):
                pass  # client went away mid-response

        def _guard(self) -> bool:
            """Writes need a same-origin page: a plain webpage elsewhere cannot send our custom header (CORS
            preflight fails), and a rebinding attack arrives with a foreign Host."""
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
            if host not in ("127.0.0.1", "localhost", "::1") and host != state.bind_host:
                self._json({"error": "bad Host header"}, 403)
                return False
            if self.headers.get("X-Rollingmill") != "1":
                self._json({"error": "missing X-Rollingmill header"}, 403)
                return False
            return True

        def _body(self, limit=64 << 20) -> bytes:
            n = int(self.headers.get("Content-Length") or 0)
            if n > limit:
                raise ValueError("request too large")
            return self.rfile.read(n)

        def do_PUT(self):
            self.do_POST()

        def do_POST(self):
            url = urlparse(self.path)
            route = unquote(url.path)
            try:
                if not route.startswith("/api/"):
                    return self._json({"error": "not found"}, 404)
                if not self._guard():
                    return None
                return self.write_api(route[5:], url.query)
            except (ProjectError, ValueError, KeyError, TypeError) as e:
                self._json({"error": f"{type(e).__name__}: {e}"}, 400)
            except Exception as e:
                self._json({"error": f"{type(e).__name__}: {e}"}, 500)

        def write_api(self, route: str, query: str):
            if route == "config":
                state.save_config(json.loads(self._body() or b"{}"))
                state.refresh()
                return self._json({"ok": True})
            if route == "new":
                req = json.loads(self._body())
                name = str(req.get("name") or "Untitled").strip()
                slug = re.sub(r"[^A-Za-z0-9._-]+", "-", str(req.get("file") or name)).strip("-.") or "project"
                if not slug.endswith(".json"):
                    slug += ".json"
                target = state.inside(slug)
                if target.exists():
                    return self._json({"error": f"{slug} already exists; open it or choose another file name"}, 409)
                svg = state.inside(req["svg"])
                if not svg.is_file():
                    raise ValueError(f"svg not found: {req['svg']}")
                rel = os.path.relpath(svg, target.parent)
                target.write_text(json.dumps(schema.new_project(name, rel), indent=2) + "\n")
                state.switch(target)
                state.refresh()
                return self._json({"ok": True, "file": slug})
            if route == "open":
                target = state.inside(json.loads(self._body())["path"])
                Project.load(target)
                state.switch(target)
                state.refresh()
                return self._json({"ok": True})
            if route == "upload":
                name = re.sub(r"[^A-Za-z0-9._-]+", "-", parse_qs(query).get("name", ["upload.svg"])[0]).strip("-.")
                if not name.lower().endswith(".svg"):
                    raise ValueError("only .svg files can be uploaded")
                data = self._body(32 << 20)
                if b"<svg" not in data[:4096]:
                    raise ValueError("that does not look like an SVG file")
                dest = state.inside(Path("svg") / name)
                if dest.exists():
                    return self._json({"error": f"svg/{name} already exists; rename the file or pick it from the list"}, 409)
                dest.parent.mkdir(exist_ok=True)
                dest.write_bytes(data)
                return self._json({"ok": True, "path": str(dest.relative_to(state.root))})
            if route == "build":
                state.refresh()
                if state.project is None:
                    raise ProjectError(state.error or "no project loaded")
                files = state.project.write_nc(plans=state.plans)
                return self._json({"ok": True, "dir": str(state.project.output_dir), "files": [f.name for f in files],
                                   "errors": state.project.errors})
            return self._json({"error": "unknown api route"}, 404)

        def do_GET(self):
            path = unquote(urlparse(self.path).path)
            try:
                if path.startswith("/api/"):
                    return self.api(path[5:])
                f = "index.html" if path in ("", "/") else path.lstrip("/")
                target = (WEB / f).resolve()
                if WEB.resolve() not in target.parents or not target.is_file():
                    return self._send(b"not found", "text/plain", 404)
                self._send(target.read_bytes(), MIME.get(target.suffix, "application/octet-stream"))
            except Exception as e:  # surface planner errors to the page
                self._json({"error": f"{type(e).__name__}: {e}"}, 500)

        def api(self, route: str):
            state.refresh()
            if route == "status":
                return self._json({"sig": list(state._sig or ())})
            if route == "project":
                return self._json(state.overview())
            if route == "config":
                return self._json({"config": state.project.data if state.project else None, "error": state.error})
            if route == "schema":
                return self._json(schema.schema())
            if route == "files":
                return self._json(state.files())
            if route.startswith("layer/"):
                return self._send(state.layer_svg(route[6:].removesuffix(".svg")).encode(), MIME[".svg"])
            if route.startswith("plan/"):
                oid = route[5:]
                for pl in state.plans:
                    if pl.id == oid:
                        return self._json(plan_viz(pl))
                return self._json({"error": f"no operation {oid!r}"}, 404)
            if route.startswith("nc/"):
                oid = route[3:].removesuffix(".nc")
                for pl in state.plans:
                    if pl.id == oid:
                        return self._send(state.project.gcode(pl).encode(), "text/plain; charset=utf-8")
                return self._json({"error": f"no operation {oid!r}"}, 404)
            self._json({"error": "unknown api route"}, 404)

    return H


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Web UI for a rollingmill CAM project")
    ap.add_argument("project", type=Path)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--no-open", action="store_true", help="do not open a browser")
    ap.add_argument("--root", type=Path, default=None, help="folder the UI may create/open projects and SVGs in (default: the project's folder)")
    args = ap.parse_args(argv)
    state = State(args.project.resolve(), args.root)
    state.bind_host = args.host
    state.refresh()
    if state.error:
        print(f"warning: {state.error}")
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    url = f"http://{args.host}:{args.port}/"
    print(f"serving {args.project} at {url}  (Ctrl-C to stop)")
    if not args.no_open:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
