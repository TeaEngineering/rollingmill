"""The web UI's write API: new / open / save / upload / build, and the guards around them."""

import json
import threading
import urllib.error
import urllib.request

import pytest

pytest.importorskip("shapely")
pytest.importorskip("svgelements")

from http.server import ThreadingHTTPServer  # noqa: E402

from rollingmill.cam import schema  # noqa: E402
from rollingmill.cam.ops import OP_TYPES  # noqa: E402
from rollingmill.cam.serve import State, make_handler  # noqa: E402
from tests.test_cam import SVG  # noqa: E402


@pytest.fixture
def server(tmp_path):
    (tmp_path / "svg").mkdir()
    (tmp_path / "svg" / "a.svg").write_text(SVG)
    seed = tmp_path / "seed.json"
    seed.write_text(json.dumps({"version": 1, "svg": "svg/a.svg", "operations": []}))
    state = State(seed, tmp_path)
    state.refresh()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", tmp_path, state
    srv.shutdown()


def call(base, method, path, body=None, headers=None, raw=False):
    h = {"X-Rollingmill": "1", **(headers or {})}
    data = body if raw else (None if body is None else json.dumps(body).encode())
    req = urllib.request.Request(base + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_every_op_type_has_a_schema_and_tool_hint():
    assert set(schema.OP_SCHEMA) == set(OP_TYPES) == set(schema.OP_TOOL_TYPES)
    for t, s in schema.OP_SCHEMA.items():
        keys = [f["key"] for f in s["fields"]]
        assert len(keys) == len(set(keys)), t


def test_writes_need_the_custom_header_and_a_local_host(server):
    base, _, _ = server
    s, j = call(base, "POST", "/api/build", headers={"X-Rollingmill": ""})
    assert s == 403
    s, j = call(base, "POST", "/api/build", headers={"Host": "evil.example"})
    assert s == 403 and "Host" in j["error"]


def test_new_project_then_edit_everything_from_the_api(server):
    base, root, state = server
    s, j = call(base, "POST", "/api/new", {"name": "My Sign", "svg": "svg/a.svg"})
    assert s == 200 and (root / j["file"]).exists()
    assert call(base, "POST", "/api/new", {"name": "My Sign", "svg": "svg/a.svg"})[0] == 409
    cfg = call(base, "GET", "/api/config")[1]["config"]
    assert cfg["svg"] == "svg/a.svg" and cfg["operations"] == []

    cfg["tools"] = [{"id": "end_3mm", "name": "3mm", "type": "end_mill", "diameter_mm": 3, "length_mm": 38,
                     "flute_length_mm": 12, "shank_diameter_mm": 3.175, "flutes": 2, "feed_mm_min": 400,
                     "plunge_feed_mm_min": 100, "spindle_rpm": 12000}]
    cfg["operations"] = [
        {"id": "face", "type": "facing", "tool": "end_3mm", "depth": 0.5},
        {"id": "cut", "type": "profile", "layer": "plate", "tool": "end_3mm", "side": "outside", "depth": "through"},
    ]
    assert call(base, "PUT", "/api/config", cfg) == (200, {"ok": True})
    proj = call(base, "GET", "/api/project")[1]
    assert [o["id"] for o in proj["operations"]] == ["face", "cut"] and proj["errors"] == {}

    s, j = call(base, "POST", "/api/build")
    assert s == 200 and j["files"] == ["01_face.nc", "02_cut.nc"]
    assert (root / "nc" / "01_face.nc").exists()


def test_invalid_config_is_refused_and_nothing_is_written(server):
    base, root, state = server
    before = state.path.read_text()
    bad = {"svg": "svg/a.svg", "operations": [{"id": "a", "type": "nope", "tool": "x"}]}
    s, j = call(base, "PUT", "/api/config", bad)
    assert s == 400 and "type must be one of" in j["error"]
    assert state.path.read_text() == before
    assert call(base, "PUT", "/api/config", {"svg": "svg/missing.svg", "operations": []})[0] == 400
    assert call(base, "PUT", "/api/config", {"svg": "svg/a.svg", "operations": ["x"]})[0] == 400


def test_paths_cannot_escape_the_root(server):
    base, root, _ = server
    assert call(base, "POST", "/api/new", {"name": "x", "svg": "../../etc/hosts"})[0] == 400
    assert call(base, "POST", "/api/open", {"path": "../outside.json"})[0] == 400
    s, j = call(base, "POST", "/api/upload?name=../../evil.svg", SVG.encode(), raw=True)
    assert s == 200 and j["path"] == "svg/evil.svg" and not (root.parent / "evil.svg").exists()
    assert call(base, "POST", "/api/upload?name=a.svg", b"hello", raw=True)[0] == 400
    assert call(base, "POST", "/api/upload?name=a.svg", SVG.encode(), raw=True)[0] == 409  # no overwrite


def test_open_switches_project_and_files_lists_choices(server):
    base, root, _ = server
    call(base, "POST", "/api/new", {"name": "Other", "svg": "svg/a.svg"})
    files = call(base, "GET", "/api/files")[1]
    assert "svg/a.svg" in files["svgs"] and {"seed.json", "Other.json"} <= set(files["projects"])
    assert call(base, "POST", "/api/open", {"path": "seed.json"})[0] == 200
    assert call(base, "GET", "/api/project")[1]["file"] == "seed.json"


def test_tool_used_flag_counts_operations_that_fail_to_plan(server):
    base, root, state = server
    cfg = call(base, "GET", "/api/config")[1]["config"]
    cfg["operations"] = [{"id": "cut", "type": "profile", "layer": "plate", "tool": "gone_tool"},
                         {"id": "v", "type": "vcarve", "layer": "groove", "tool": "vbit_90"}]
    assert call(base, "PUT", "/api/config", cfg)[0] == 200
    proj = call(base, "GET", "/api/project")[1]
    assert "cut" in proj["errors"]  # the unknown tool is reported, not silently dropped
    tools = {t["id"]: t for t in proj["tools"]}
    assert tools["vbit_90"]["used"] and not tools["end_2mm"]["used"] and tools["vbit_90"]["in_library"]
