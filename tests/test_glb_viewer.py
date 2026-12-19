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


def get(url, host=None, data=None):
    req = urllib.request.Request(url, data=data, headers={"Host": host} if host else {})
    with urllib.request.urlopen(req, timeout=120) as r:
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
assert sorted(p.name for p in (job / SKU).iterdir()) == ["Textures"], "the deliverable folder gets no GLBs"
assert (job / f"{SKU}_HP.glb").is_file() and (job / f"{SKU}_LP.glb").is_file()
assert opened == [f"http://127.0.0.1:{links.glb_viewer.port}/"]
assert links.read_session(SKU)["viewer_port"] == links.glb_viewer.port

# with the textures loaded, AO is multiplied in Blender but must stay out of the GLB, as in the CMS's own
bpy.ops.mz.load_textures_folder()
assert mat.node_tree.nodes.get("MZ_AOMultiply")
bpy.ops.mz.export_glb()
hp, hp_sizes, _ = glb(job / f"{SKU}_HP.glb")
lp, lp_sizes, lp_images = glb(job / f"{SKU}_LP.glb")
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
state = json.loads(get(url + "state?page=tab1"))  # the open page polls
assert state["sku"] == SKU and set(state["files"]) == {"HP", "LP"}
assert get(url + "HP.glb?1") == (job / f"{SKU}_HP.glb").read_bytes()
assert b"<!doctype html>" in get(url)[:20]
for bad, host in (("../x", None), ("secret", None), ("state", "evil.example")):
    try:
        get(url + bad, host)
        raise SystemExit(f"{bad} must not be served")
    except urllib.error.HTTPError as e:
        assert e.code == 404
bpy.ops.mz.export_glb(preview=True)
assert len(opened) == 1, "an open page reloads itself, no second tab"
assert json.loads(get(url + "state?page=tab1")) != state, "the page sees the new export"
bpy.ops.mz.preview_glb()
assert len(opened) == 1, "no second tab within OPEN_GAP"
links.glb_viewer.opened -= links.OPEN_GAP + 1
links.glb_viewer.pages["tab1"] -= 60  # a tab in the background may ask only once a minute
bpy.ops.mz.preview_glb()
assert len(opened) == 1, "no second tab while the first is open in the background"
assert get(url + "bye?page=tab1", data=b"") == b"ok"  # the tab was closed
bpy.ops.mz.preview_glb()
assert len(opened) == 2, "Preview opens the page again once the tab was closed"

def fails(address, code, text=b""):
    try:
        get(url + address)
    except urllib.error.HTTPError as e:
        body = e.read()
        assert e.code == code and text in body, (address, e.code, body)
        return
    raise SystemExit(f"{address} must fail")


# what Claude uses
ref = job / "Reference" / "photo.png"
ref.parent.mkdir()
red = bpy.data.images.new("photo", 100, 50)
red.pixels = [c for i in range(5000) for c in ((1, 0, 0, 1) if i % 100 < 50 else (0, 0, 1, 1))]
red.filepath_raw, red.file_format = str(ref), "PNG"
red.save()
info = json.loads(get(url + "info"))
assert info["references"] == [str(ref)] and info["glbs"]["HP"]["materials"] == ["Wood"], info
assert json.loads(get(url + "color?image=Reference/photo.png&box=0,0,0.5,1"))["hex"] == "#ff0000"
assert json.loads(get(url + "color?image=Reference/photo.png&box=0.5,0,1,1"))["hex"] == "#0000ff"
fails("color?image=Reference/photo.png&box=0,0,2,1", 400, b"box")
(td / "outside.png").write_bytes(ref.read_bytes())
fails("color?image=../outside.png", 400, b"job folder")
fails("render?view=inside", 400, b"three-quarter")
fails("render?file=XX", 400, b"export_glb")
fails("render?w=9", 400, b"64")
for view in ("front", "three-quarter"):
    png = urllib.request.urlopen(url + f"render?view={view}&w=300&h=200", timeout=120).read()
    assert png[:4] == b"\x89PNG" and struct.unpack(">II", png[16:24]) == (300, 200)
    (job / f"{view}.png").write_bytes(png)
corner = json.loads(get(url + "color?image=front.png&box=0,0,0.05,0.05"))
middle = json.loads(get(url + "color?image=front.png&box=0.45,0.45,0.55,0.55"))
assert corner["hex"] == "#ffffff" and max(middle["rgb"]) < 250, (corner, middle)
assert (job / "front.png").read_bytes() != (job / "three-quarter.png").read_bytes()

# Painter's textures on the exported mesh, without touching the delivery folder
fails("render?file=Painter", 400, b"refresh")
fails("refresh", 400, b"Painter isn't open")
painted, asked, real = td / "painted", [], (links.link_call, links.painter_running)
painted.mkdir()
for kind, colour in (("BaseColor", 0.2), ("Roughness", 0.4), ("Metalness", 0.8), ("Normal", 0.5)):
    img = bpy.data.images.new("p" + kind, 64, 64)
    img.generated_color = (colour, colour, colour, 1)
    img.filepath_raw, img.file_format = str(painted / f"{SKU}_Wood_{kind}.png"), "PNG"
    img.save()
answer = {"files": [str(p) for p in painted.iterdir()], "project": SKU}


def fake_link(_port, path, data, timeout):
    asked.append((path, data["folder"], data["preset"]))
    return answer


before = {p: p.read_bytes() for p in (job / SKU).rglob("*") if p.is_file()}
links.link_call, links.painter_running = fake_link, lambda _sku: True
links.write_session(SKU, painter_link_port=1)
links.glb_viewer.pages.clear()
assert "skipped" in json.loads(get(url + f"refresh?sku={SKU}&saved=1")) and not asked, "no page open: no work on save"
get(url + "state?page=tab1")
fails("refresh?sku=OTHER", 400, b"not OTHER")
assert json.loads(get(url + f"refresh?sku={SKU}&saved=1"))["materials_without_textures"] == []
assert asked == [("/export", str(links.sessions_dir().parent / "live" / SKU / "Textures"), "MetaExp 4 5 19")], asked
doc, sizes, images = glb(links.glb_viewer.files()["Painter"])
m = doc["materials"][0]
assert {k: v for k, v in m.items() if "Texture" not in k and k != "pbrMetallicRoughness"} == \
    {k: v for k, v in hp["materials"][0].items() if "Texture" not in k and k != "pbrMetallicRoughness"}
assert sizes == [(64, 64)] * 3 and doc["meshes"] == hp["meshes"], "the old images are gone, the mesh is the same"
for tex, want in ((m["pbrMetallicRoughness"]["baseColorTexture"], (51, 51, 51)),
                  (m["pbrMetallicRoughness"]["metallicRoughnessTexture"], (255, 102, 204))):
    (job / "t.png").write_bytes(images[doc["textures"][tex["index"]]["source"]])
    got = links.average_color(job / "t.png", (0, 0, 1, 1))["rgb"]
    assert max(abs(a - b) for a, b in zip(got, want)) <= 1, (got, want)
assert set(json.loads(get(url + "state"))["files"]) == {"HP", "LP", "Painter"}
assert get(url + "render?file=Painter&w=200&h=200")[:4] == b"\x89PNG"
answer["project"] = "OTHERJOB"
fails("refresh", 400, b"OTHERJOB")
assert before == {p: p.read_bytes() for p in (job / SKU).rglob("*") if p.is_file()}, "delivery files must not change"
links.link_call, links.painter_running = real

launcher = links.claude_launcher(SKU, "claude.exe", job / "x.json", links.claude_notes(SKU)).read_text(encoding="utf-8")
assert f'--append-system-prompt-file "{links.sessions_dir() / (SKU + ".claude.md")}"' in launcher, launcher

other = links.GlbViewer()  # a second Blender
assert other.show(job, SKU) != url
other.stop()
port = links.glb_viewer.port
metaztechkit.unregister()
assert links.port_free(port), "the port is given back"
print("GLB VIEWER TEST PASSED")
