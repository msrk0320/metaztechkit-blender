"""Inches: blender -b --factory-startup --python-exit-code 1 --python tests/test_units.py"""
import sys
import tempfile
from pathlib import Path

import bpy
from mathutils import Vector

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import metaztechkit
from metaztechkit.alignment import use_inches
from metaztechkit.captures import _dimension_lines

metaztechkit.register()
td = Path(tempfile.mkdtemp())


def units():
    u = bpy.context.scene.unit_settings
    return u.system, u.length_unit, round(u.scale_length, 4)


INCH = ("IMPERIAL", "INCHES", 1.0)


def saved(path, sku=""):
    bpy.ops.wm.read_factory_settings()
    bpy.context.scene.unit_settings.system = "METRIC"
    bpy.context.scene.mz_kit.sku_code = sku
    path.parent.mkdir(parents=True, exist_ok=True)
    bpy.ops.wm.save_as_mainfile(filepath=str(path))
    bpy.ops.wm.read_factory_settings()
    bpy.ops.wm.open_mainfile(filepath=str(path))
    return units()


assert saved(td / "MAYA1" / "MAYA1.blend") == INCH
assert saved(td / "x" / "chair.blend", sku="ABC") == INCH
(td / "y").mkdir()
(td / "y" / "job_spec.json").write_text("{}")
assert saved(td / "y" / "chair.blend") == INCH
assert saved(td / "other" / "glasses.blend")[0] == "METRIC", "unrelated files must not change"

labels = [x[0] for x in _dimension_lines(Vector((0, 0, 0)), Vector((0.0254, 0.254, 0.0003)))]
assert labels == ["Width: 1.00 in", "Length: 10.00 in", "Height: 0.01 in"], labels


def fbx_size():
    bpy.ops.export_scene.fbx(filepath=str(td / "a.fbx"), apply_scale_options="FBX_SCALE_ALL", bake_space_transform=True)
    before = set(bpy.data.objects)
    bpy.ops.import_scene.fbx(filepath=str(td / "a.fbx"))
    new = [o for o in bpy.data.objects if o not in before and o.type == "MESH"][0]
    size = tuple(round(v, 5) for v in new.dimensions)
    for o in set(bpy.data.objects) - before:
        bpy.data.objects.remove(o)
    return size


bpy.ops.wm.read_factory_settings()
metric = fbx_size()
use_inches(bpy.context.scene)
assert fbx_size() == metric, "FBX size must not change"
metaztechkit.unregister()
assert not any(h.__name__ == "_inches_on_load" for h in bpy.app.handlers.load_post)
print("ALL UNIT TESTS PASSED", metric)
