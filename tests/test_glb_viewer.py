"""GLB export and viewer page: blender -b --factory-startup --python-exit-code 1 --python tests/test_glb_viewer.py"""
import json
import os
import struct
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
td = Path(tempfile.mkdtemp())
os.environ["LOCALAPPDATA"] = str(td / "appdata")
import metaztechkit
from metaztechkit import apps, links, validator

SKU = "MAYA00000001"
job = td / SKU
textures = job / SKU / "Textures"
textures.mkdir(parents=True)
for kind, colour in (("BaseColor", 0.8), ("Roughness", 0.3), ("Metalness", 0.6), ("Normal", 0.5), ("Occlusion", 0.1)):
    img = bpy.data.images.new(kind, 256, 256)
    img.generated_color = (colour, colour, colour, 1)
    img.filepath_raw, img.file_format = str(textures / f"{SKU}_Wood_{kind}.png"), "PNG"
    img.save()


def glb(path):
    data = path.read_bytes()
    assert struct.unpack_from("<I", data, 8)[0] == len(data)
    n = struct.unpack_from("<I", data, 12)[0]
    doc, blob = json.loads(data[20:20 + n]), data[28 + n:]
    images = []
    for i in doc["images"]:
        v = doc["bufferViews"][i["bufferView"]]
        images.append(blob[v["byteOffset"]:v["byteOffset"] + v["byteLength"]])
    return doc, [struct.unpack(">II", i[16:24]) for i in images], images


def get(url, host=None):
    req = urllib.request.Request(url, headers={"Host": host} if host else {})
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.read()


bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.mesh.primitive_cube_add()
cube = bpy.context.object
cube.name = SKU
mat = bpy.data.materials.new("Wood")
mat.use_nodes = mat.use_backface_culling = True
cube.data.materials.append(mat)
bpy.ops.wm.save_as_mainfile(filepath=str(job / f"{SKU}.blend"))

metaztechkit.register()
opened = []
apps.webbrowser.open = opened.append
validator.LP_TEXTURE_PX = 128
try:
    bpy.ops.mz.preview_glb()
    raise SystemExit("Preview must fail without a GLB")
except RuntimeError as e:
    assert "Export & Preview first" in str(e), e
assert not opened

nodes = len(mat.node_tree.nodes)
assert bpy.ops.mz.export_glb(preview=True) == {"FINISHED"}
assert len(mat.node_tree.nodes) == nodes, "textures from the folder are only connected during the export"
assert sorted(p.name for p in (job / SKU).iterdir()) == [f"{SKU}_HP.glb", f"{SKU}_LP.glb", "Textures"]
assert opened == [f"http://127.0.0.1:{links.glb_viewer.port}/"]
assert links.read_session(SKU)["viewer_port"] == links.glb_viewer.port

# with the textures loaded, AO is multiplied in Blender but must stay out of the GLB, as in the CMS's own
bpy.ops.mz.load_textures_folder()
assert mat.node_tree.nodes.get("MZ_AOMultiply")
bpy.ops.mz.export_glb()
hp, hp_sizes, _ = glb(job / SKU / f"{SKU}_HP.glb")
lp, lp_sizes, lp_images = glb(job / SKU / f"{SKU}_LP.glb")
m = hp["materials"][0]
assert m["doubleSided"] and lp["materials"] == hp["materials"], "the CMS makes every material double-sided"
assert "occlusionTexture" not in m and "baseColorFactor" not in m["pbrMetallicRoughness"], m
assert {"baseColorTexture", "metallicRoughnessTexture"} <= set(m["pbrMetallicRoughness"]) and "normalTexture" in m
assert set(hp_sizes) == {(256, 256)} and set(lp_sizes) == {(128, 128)}, (hp_sizes, lp_sizes)
assert hp["accessors"] == lp["accessors"]
base = td / "base.png"
base.write_bytes(lp_images[lp["textures"][m["pbrMetallicRoughness"]["baseColorTexture"]["index"]]["source"]])
img = bpy.data.images.load(str(base))
src = bpy.data.images.load(str(textures / f"{SKU}_Wood_BaseColor.png"))
assert abs(img.pixels[0] - src.pixels[0]) < 0.003, "scaling down must not shift the colours"

url = opened[0]
state = json.loads(get(url + "state"))
assert state["sku"] == SKU and set(state["files"]) == {"HP", "LP"}
assert get(url + "HP.glb?1") == (job / SKU / f"{SKU}_HP.glb").read_bytes()
assert b"<!doctype html>" in get(url)[:20]
for bad, host in (("../x", None), ("secret", None), ("state", "evil.example")):
    try:
        get(url + bad, host)
        raise SystemExit(f"{bad} must not be served")
    except urllib.error.HTTPError as e:
        assert e.code == 404
bpy.ops.mz.export_glb(preview=True)
assert len(opened) == 1, "an open page reloads itself, no second tab"
assert json.loads(get(url + "state")) != state, "the page sees the new export"
bpy.ops.mz.preview_glb()
assert len(opened) == 2

other = links.GlbViewer()  # a second Blender
assert other.show(job / SKU, SKU) != url
other.stop()
port = links.glb_viewer.port
metaztechkit.unregister()
assert links.port_free(port), "the port is given back"
print("GLB VIEWER TEST PASSED")
