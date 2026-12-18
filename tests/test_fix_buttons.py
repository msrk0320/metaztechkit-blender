"""Validator fix buttons: blender -b --factory-startup --python-exit-code 1 --python tests/test_fix_buttons.py"""
import sys
import tempfile
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import metaztechkit
from metaztechkit.validator import deliverable_extras, move_deliverable_extras, delete_deliverable_extras

SKU = "TEST001"


def job_with_extras(root: Path) -> Path:
    job = root / "job"
    deliv = job / SKU
    (deliv / "Textures").mkdir(parents=True)
    (deliv / f"{SKU}.fbx").write_bytes(b"x")
    (deliv / f"{SKU}_HP.glb").write_bytes(b"hp")
    (deliv / "old stuff").mkdir()
    (deliv / "old stuff" / "a.txt").write_text("a")
    return job


with tempfile.TemporaryDirectory() as td:
    job = job_with_extras(Path(td))
    assert [p.name for p in deliverable_extras(job, SKU)] == [f"{SKU}_HP.glb", "old stuff"]
    (job / f"{SKU}_HP.glb").write_bytes(b"older")  # never overwritten
    moved = move_deliverable_extras(job, SKU)
    assert [p.name for p in moved] == [f"{SKU}_HP (1).glb", "old stuff"], moved
    assert (job / f"{SKU}_HP.glb").read_bytes() == b"older"
    assert (job / "old stuff" / "a.txt").exists() and not deliverable_extras(job, SKU)
    assert sorted(p.name for p in (job / SKU).iterdir()) == [f"{SKU}.fbx", "Textures"]
print("PASS move keeps everything")

with tempfile.TemporaryDirectory() as td:
    job = job_with_extras(Path(td))
    assert delete_deliverable_extras(job, SKU) == [f"{SKU}_HP.glb", "old stuff"]
    assert sorted(p.name for p in (job / SKU).iterdir()) == [f"{SKU}.fbx", "Textures"]
print("PASS delete leaves only fbx and Textures")

# The operator, the panel's check line and the summary
metaztechkit.register()
try:
    with tempfile.TemporaryDirectory() as td:
        job = job_with_extras(Path(td))
        p = bpy.context.scene.mz_kit
        p.job_dir, p.sku_code = str(job), SKU
        for cid, status in (("deliv_clean", "FAIL"), ("polycount", "PASS"), ("required_shots", "WARN")):
            it = p.checks.add()
            it.check_id, it.status, it.label = cid, status, cid
        p.last_overall, p.last_summary = "FAIL", "FAIL — 1 PASS, 1 WARN, 1 FAIL"
        assert bpy.ops.mz.fix_deliverable(action="MOVE") == {"FINISHED"}
        assert not deliverable_extras(job, SKU) and (job / f"{SKU}_HP.glb").exists()
        assert p.checks[0].status == "PASS", p.checks[0].status
        assert p.last_overall == "WARN" and p.last_summary == "WARN — 2 PASS, 1 WARN, 0 FAIL", p.last_summary
        assert bpy.ops.mz.fix_deliverable(action="DELETE") == {"FINISHED"}  # nothing left: no error
finally:
    metaztechkit.unregister()
print("PASS fix_deliverable operator updates the panel")
print("ALL FIX BUTTON TESTS PASSED")
