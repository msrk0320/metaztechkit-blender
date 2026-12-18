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


# Pack ZIP: textures that are JPGs on disk, loaded already, packed, or unreadable
from metaztechkit.validator import _place_texture, _save_image_as_png


def jpg(path, colour=0.5):
    img = bpy.data.images.new("tmp", 64, 64)
    img.generated_color = (colour, colour, colour, 1)
    img.filepath_raw, img.file_format = str(path), "JPEG"
    img.save()
    bpy.data.images.remove(img)
    return path


PNG = b"\x89PNG\r\n\x1a\n"
with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    _place_texture(jpg(td / "a.jpg"), td / "a.png", rename=False)
    assert (td / "a.png").read_bytes()[:8] == PNG
    loaded = bpy.data.images.load(str(jpg(td / "b.jpg")))
    loaded.size[:]  # already in memory, as in the open .blend: Image.copy() of it has no pixels
    fmt, path = loaded.file_format, loaded.filepath
    _save_image_as_png(loaded, td / "b.png")
    assert (td / "b.png").read_bytes()[:8] == PNG
    assert (loaded.file_format, loaded.filepath) == (fmt, path), "the user's image is left as it was"
    loaded.pack()
    _save_image_as_png(loaded, td / "c.png")
    assert (td / "c.png").read_bytes()[:8] == PNG
    (td / "bad.jpg").write_bytes(b"not an image")
    try:
        _place_texture(td / "bad.jpg", td / "bad.png", rename=False)
        raise SystemExit("an unreadable texture must stop the pack")
    except ValueError as e:
        assert "can't read" in str(e) and "bad.jpg" in str(e), e
print("PASS JPG, loaded and packed textures become PNG; unreadable ones say which file")
print("ALL FIX BUTTON TESTS PASSED")
