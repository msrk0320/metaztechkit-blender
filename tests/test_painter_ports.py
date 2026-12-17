"""Each job's Painter gets free ports: blender -b --factory-startup --python-exit-code 1 --python tests/test_painter_ports.py"""
import os
import socket
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
td = Path(tempfile.mkdtemp())
os.environ["LOCALAPPDATA"] = str(td)
from metaztechkit import links

exe = td / "painter.exe"
exe.write_bytes(b"")
links.install_painter_plugin = lambda: None
envs = []


class _Popen:
    pid = 1

    def __init__(self, args, env=None, **kw):
        envs.append(env)


def listen(port):
    s = socket.socket()
    s.bind(("127.0.0.1", int(port)))
    s.listen()
    return s


KEYS = ("MZ_LINK_PORT", "SP_BRIDGE_PORT", "SP_MCP_BRIDGE_PORT")
real, links.subprocess.Popen = links.subprocess.Popen, _Popen
os.environ["OCIO"] = r"C:\Blender\datafiles\colormanagement\config.ocio"  # Blender sets this for itself
try:
    links.start_painter("JOB1", str(exe))
    links.start_painter("JOB1", str(exe))
    assert [envs[0][k] for k in KEYS[:2]] == [envs[1][k] for k in KEYS[:2]], "free ports are kept"
    held = [listen(envs[0][k]) for k in KEYS]  # another job's Painter has them now
    links.start_painter("JOB1", str(exe))
finally:
    links.subprocess.Popen = real
assert not {envs[0][k] for k in KEYS} & {envs[2][k] for k in KEYS}
assert len({envs[2][k] for k in KEYS}) == 3 and envs[2]["SP_MCP_BRIDGE_PORT"] != "60043"
s = links.read_session("JOB1")
assert [str(s["painter_link_port"]), str(s["painter_bridge_port"])] == [envs[2][k] for k in KEYS[:2]]
assert all("OCIO" not in e for e in envs), "Painter must not get Blender's OCIO"
print("ALL PORT TESTS PASSED")
