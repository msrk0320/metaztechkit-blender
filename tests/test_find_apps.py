"""Finding Windows Terminal and Painter: blender -b --factory-startup --python-exit-code 1 --python tests/test_find_apps.py"""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from metaztechkit import links

td = Path(tempfile.mkdtemp())


def touch(p):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"")
    return str(p)


# wt.exe is found in WindowsApps when PATH doesn't have that folder (or has it as a literal %USERPROFILE%)
os.environ["PATH"] = r"%USERPROFILE%\AppData\Local\Microsoft\WindowsApps"
os.environ["LOCALAPPDATA"] = str(td / "Local")
assert links.find_wt() == ""
wt = touch(td / "Local" / "Microsoft" / "WindowsApps" / "wt.exe")
assert links.find_wt() == wt

# wt gets one program and no arguments: an administrator profile would quote them into the program name
cmd = links.claude_launcher("SKU1", r"C:\a b\claude.exe", td / "c.json", td / "notes.md")
args = links.wt_args("F:\\job", "t", cmd, wt)
assert args[0] == wt and args[-2:] == ["F:\\job", str(cmd)]
assert f'"C:\\a b\\claude.exe" --mcp-config "{td / "c.json"}" --strict-mcp-config' in cmd.read_text(encoding="utf-8")

# a Terminal that runs as administrator is noticed
assert not links.terminal_runs_as_admin()
conf = td / "Local" / "Packages" / "Microsoft.WindowsTerminal_x" / "LocalState" / "settings.json"
touch(conf)
conf.write_text('{"profiles": {"defaults": {"elevate": false}}} // comment')
assert not links.terminal_runs_as_admin()
conf.write_text('{"profiles": {"defaults": {"elevate": true}}} // comment')
assert links.terminal_runs_as_admin()

# the Painter in preferences wins; a wrong path falls back to Program Files
os.environ["ProgramFiles"] = str(td / "PF")
painter = touch(td / "PF" / "Adobe" / "Adobe Substance 3D Painter" / "Adobe Substance 3D Painter.exe")
mine = touch(td / "mine.exe")
assert links.find_painter(mine) == mine
assert links.find_painter(str(td / "missing.exe")) == painter
print("PASS find apps")
