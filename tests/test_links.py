"""Painter start and project lookup: blender -b --factory-startup --python-exit-code 1 --python tests/test_links.py"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from metaztechkit import links

job = Path(tempfile.mkdtemp())
assert links.newest_spp(job, "MAYA1") is None, "no Substance Saves folder yet"
saves = job / "Substance Saves"
assert links.new_spp(job, "MAYA1") == saves / "MAYA1.spp" and saves.is_dir()
(saves / "_backup").mkdir(parents=True)


def spp(path, age):
    path.write_bytes(b"x")
    os.utime(path, (1_000_000 - age, 1_000_000 - age))
    return path


spp(saves / "_backup" / "MAYA1.spp", 0)
spp(saves / "MAYA1_autosave_1.spp", 0)
spp(saves / "OTHER.spp", 0)
assert links.newest_spp(job, "MAYA1") is None
in_saves = spp(saves / "MAYA1.spp", 10)
assert links.newest_spp(job, "maya1") == in_saves
spp(job / "MAYA1.spp", 20)
assert links.newest_spp(job, "MAYA1") == in_saves
in_job = spp(job / "MAYA1.spp", 5)
assert links.newest_spp(job, "MAYA1") == in_job

# Painter crashes when it inherits C:\Windows\system32 as its working folder
started = {}
links.install_painter_plugin = lambda: None
links.painter_ports = lambda sku: {"painter_link_port": 1, "painter_bridge_port": 2}
links.write_session = lambda sku, **kw: kw


class _Popen:
    pid = 1

    def __init__(self, args, **kw):
        started.update(kw)


real, links.subprocess.Popen = links.subprocess.Popen, _Popen
try:
    links.start_painter("MAYA1", str(in_job))
finally:
    links.subprocess.Popen = real
assert started["cwd"] == str(job)
print("ALL LINK TESTS PASSED")
