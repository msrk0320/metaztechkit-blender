"""Load from Textures folder: blender -b --factory-startup --python-exit-code 1 --python tests/test_load_folder.py"""
import os
import sys
import tempfile
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
td = Path(tempfile.mkdtemp())
os.environ["LOCALAPPDATA"] = str(td)
import metaztechkit

metaztechkit.register()
SKU = "MAYA00000001"
tex = td / SKU / SKU / "Textures"
tex.mkdir(parents=True)
bpy.ops.mesh.primitive_cube_add()
obj = bpy.context.object
mat = bpy.data.materials.new("Mat")
obj.data.materials.clear()
obj.data.materials.append(mat)
for o in list(bpy.data.objects):
    if o is not obj:
        bpy.data.objects.remove(o)
bpy.ops.wm.save_as_mainfile(filepath=str(td / SKU / f"{SKU}.blend"))


def refused():
    try:
        return bpy.ops.mz.load_textures_folder() == {"CANCELLED"}
    except RuntimeError as e:
        return "No textures in" in str(e)


assert refused(), "an empty folder is an error"


def image(name, age):
    img = bpy.data.images.new("t", 4, 4)
    img.file_format = "JPEG" if name.endswith(".jpg") else "PNG"
    img.filepath_raw = str(tex / name)
    img.save()
    bpy.data.images.remove(img)
    os.utime(tex / name, (1_000_000 - age, 1_000_000 - age))


for kind in ("BaseColor", "Roughness", "Metalness", "Normal", "Occlusion"):
    image(f"{SKU}_Mat_{kind}.png", 100)
image(f"{SKU}_Mat_BaseColor.jpg", 5)
(tex / "notes.txt").write_text("x")
for _ in range(2):  # again: same nodes, not more
    assert bpy.ops.mz.load_textures_folder() == {"FINISHED"}
nodes = {n.name: n.image for n in mat.node_tree.nodes if n.type == "TEX_IMAGE"}
assert sorted(nodes) == ["MZ_BaseColor", "MZ_Metalness", "MZ_Normal", "MZ_Occlusion", "MZ_Roughness"]
assert nodes["MZ_BaseColor"].filepath.endswith(".jpg"), "the newest file wins"
assert nodes["MZ_BaseColor"].colorspace_settings.name == "sRGB"
assert all(i.colorspace_settings.name == "Non-Color" for k, i in nodes.items() if k != "MZ_BaseColor")
links = {(l.from_node.name, l.to_socket.name) for l in mat.node_tree.links}
assert {("MZ_BaseColor", "A"), ("MZ_Occlusion", "B"), ("MZ_AOMultiply", "Base Color"), ("MZ_Roughness", "Roughness"),
        ("MZ_Metalness", "Metallic"), ("MZ_Normal", "Color"), ("MZ_NormalMap", "Normal")} <= links
mix = mat.node_tree.nodes["MZ_AOMultiply"]
assert (mix.data_type, mix.blend_type, mix.clamp_factor) == ("RGBA", "MULTIPLY", True)
assert mix.inputs["Factor"].default_value == 0.5
print("ALL FOLDER TESTS PASSED")
