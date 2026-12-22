"""CAM layer: project files, high-level operations, an abstract toolpath IR,
a G-code post-processor and a small web UI to inspect it all.

    python -m rollingmill.cam.build project.json      # -> <output>/NN_<op>.nc
    python -m rollingmill.cam.serve project.json      # -> http://127.0.0.1:8765/
"""
