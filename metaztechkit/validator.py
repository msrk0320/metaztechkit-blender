"""MetaZtech Studio Validator v2 (21 checks including local LP GLB <= 15 MB probe) & ZIP Packer."""
from __future__ import annotations

import json
import re
import shutil
import struct
import tempfile
import zipfile
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import bpy

from .alignment import not_delivered, to_object_mode
from .hygiene import inspect_meshes, model_checksum
from .links import glb_bytes, newest_spp, read_glb

CORE_MAPS = ["BaseColor", "Metalness", "Normal", "Occlusion", "Roughness"]
OPTIONAL_MAPS = ["Opacity", "Emissive", "Height"]
VALID_POT_SIZES = {256, 512, 1024, 2048, 4096}
MAX_FBX_MB = 10.0
MAX_LP_GLB_MB = 15.0
MAX_HP_GLB_MB = 50.0
HP_TEXTURE_PX = 4096
LP_TEXTURE_PX = 2048
# Where Blender's FBX exporter puts each map on a material
FBX_SLOTS = {"BaseColor": b"DiffuseColor", "Metalness": b"ReflectionFactor", "Roughness": b"ShininessExponent", "Normal": b"NormalMap"}
LEFT_OUT_HELP = "Show and select them, or turn on 'Disable in Viewports' for meshes that are not part of the product."


def _read_png_dimensions(path: Path) -> tuple[int, int] | None:
    try:
        with path.open("rb") as f:
            sig = f.read(24)
            if len(sig) < 24 or sig[:8] != b"\x89PNG\r\n\x1a\n":
                return None
            w, h = struct.unpack(">II", sig[16:24])
            return int(w), int(h)
    except Exception:
        return None


@contextmanager
def _only_selected(objs: list[bpy.types.Object]):
    """Select exactly these objects for an exporter, then restore the user's selection."""
    to_object_mode(bpy.context)
    old_sel = list(bpy.context.selected_objects)
    old_active = bpy.context.view_layer.objects.active
    try:
        bpy.ops.object.select_all(action="DESELECT")
        for o in objs:
            o.select_set(True)
        bpy.context.view_layer.objects.active = objs[0]
        skipped = [o.name for o in objs if not o.select_get()]
        if skipped:
            raise ValueError(f"Hidden or locked mesh(es) cannot be exported: {', '.join(skipped)}")
        yield
    finally:
        bpy.ops.object.select_all(action="DESELECT")
        for o in old_sel:
            o.select_set(True)
        bpy.context.view_layer.objects.active = old_active


@contextmanager
def _single_mesh(objs: list[bpy.types.Object], sku: str):
    """One temporary mesh named <SKU> joined from copies of objs. The parts in the scene stay separate: the Painter
    geometry masks need their names."""
    bare = [o.name for o in objs if not any(s.material for s in o.material_slots)]
    if bare and len(bare) < len(objs):
        # Joined, they would take over the first material of another part
        raise ValueError(f"Give these a material first: {', '.join(bare[:8])}")
    depsgraph = bpy.context.evaluated_depsgraph_get()
    layer = bpy.context.view_layer
    meshes, renamed = [], []
    try:
        for o in objs:
            eo = o.evaluated_get(depsgraph)
            me = bpy.data.meshes.new_from_object(eo, preserve_all_data_layers=True, depsgraph=depsgraph)
            meshes.append(me)
            me.transform(eo.matrix_world)
            if eo.matrix_world.determinant() < 0:
                me.flip_normals()
            if len(me.uv_layers) == 1:
                me.uv_layers[0].name = "UVMap"  # joining keeps one UV map per name
        for data in (bpy.data.objects, bpy.data.meshes):
            if sku in data:
                renamed.append(data[sku])
                data[sku].name = "_MZ_renamed"
        bpy.ops.object.select_all(action="DESELECT")
        copies = [bpy.data.objects.new("_MZ_joined", me) for me in meshes]
        for c in copies:
            bpy.context.scene.collection.objects.link(c)
            c.select_set(True)
        layer.objects.active = copies[0]
        if len(copies) > 1:
            bpy.ops.object.join()
        one = layer.objects.active
        one.name = one.data.name = sku
        yield one
    finally:
        for me in meshes:
            bpy.data.meshes.remove(me)  # takes its object with it
        for data in renamed:
            data.name = sku


@contextmanager
def _textures_connected(objs: list[bpy.types.Object], textures_dir: Path | None, sku: str, force: bool = False):
    """Connect <SKU>/Textures to materials that have no image yet, then put the materials back as they were.

    force: to every material, straight into the shader. The FBX exporter skips an image behind another node, such as
    the AO Multiply.
    """
    temp_nodes = []
    cut_links = []  # the user's own links that the temporary textures replace

    try:
        if textures_dir and textures_dir.exists():
            seen = set()
            for o in objs:
                for mat in o.data.materials:
                    if not mat or mat in seen:
                        continue
                    seen.add(mat)
                    if hasattr(mat, "use_nodes") and not mat.use_nodes:
                        try:
                            mat.use_nodes = True
                        except AttributeError:
                            pass
                    nt = mat.node_tree
                    if not nt:
                        continue
                    has_tex = any(n.type == "TEX_IMAGE" and n.image for n in nt.nodes)
                    if has_tex and not force:
                        continue
                    bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
                    if not bsdf:
                        continue
                    for map_name, inp_name, cs in (
                        ("BaseColor", "Base Color", "sRGB"),
                        ("Metalness", "Metallic", "Non-Color"),
                        ("Roughness", "Roughness", "Non-Color"),
                        ("Normal", "Normal", "Non-Color"),
                    ):
                        p = textures_dir / f"{sku}_{mat.name}_{map_name}.png"
                        if not p.exists():
                            continue
                        cut_links += [(nt, l.from_socket, l.to_socket) for l in bsdf.inputs[inp_name].links]
                        img = bpy.data.images.load(str(p), check_existing=True)
                        img.colorspace_settings.name = cs
                        node = nt.nodes.new("ShaderNodeTexImage")
                        node.image = img
                        temp_nodes.append((nt, node))
                        if map_name == "Normal":
                            nm = nt.nodes.new("ShaderNodeNormalMap")
                            temp_nodes.append((nt, nm))
                            nt.links.new(node.outputs["Color"], nm.inputs["Color"])
                            nt.links.new(nm.outputs["Normal"], bsdf.inputs["Normal"])
                        else:
                            nt.links.new(node.outputs["Color"], bsdf.inputs[inp_name])
        yield
    finally:
        for nt, node in reversed(temp_nodes):
            try:
                nt.nodes.remove(node)
            except Exception:
                pass
        for nt, src, dest in cut_links:
            nt.links.new(src, dest)


def _export_glb(path: Path, **options) -> None:
    """The selected meshes as a GLB, set up like the CMS makes its own."""
    bpy.ops.export_scene.gltf(
        filepath=str(path),
        export_format="GLB",
        use_selection=True,
        export_apply=True,
        export_materials="EXPORT",
        **options,
    )


def _build_temp_glb_sizes_mb(objs: list[bpy.types.Object], textures_dir: Path | None, sku: str) -> tuple[float | None, float | None, str]:
    """Export temporary local HP GLB (raw PNGs <= 50 MB) and LP GLB (WebP + Draco <= 15 MB)."""
    if not objs:
        return None, None, "No target meshes"

    try:
        with _textures_connected(objs, textures_dir, sku), _only_selected(objs), tempfile.TemporaryDirectory() as td:
            hp_path = Path(td) / f"{sku}_hp.glb"
            lp_path = Path(td) / f"{sku}_lp.glb"
            _export_glb(hp_path, export_image_format="AUTO")
            _export_glb(lp_path, export_image_format="WEBP", export_image_quality=80,
                        export_draco_mesh_compression_enable=True)
            hp_mb = round(hp_path.stat().st_size / (1024 * 1024), 2) if hp_path.exists() else None
            lp_mb = round(lp_path.stat().st_size / (1024 * 1024), 2) if lp_path.exists() else None
            return hp_mb, lp_mb, "OK"
    except Exception as exc:
        return None, None, str(exc)


def _shrink_image(data: bytes, max_px: int) -> bytes:
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "image"
        path.write_bytes(data)
        img = bpy.data.images.load(str(path))
        try:
            w, h = img.size
            if max(w, h) <= max_px:
                return data
            k = max_px / max(w, h)
            img.scale(max(1, round(w * k)), max(1, round(h * k)))
            img.save()
            return path.read_bytes()
        finally:
            bpy.data.images.remove(img)


def _cms_glb(src: Path, dest: Path, max_px: int) -> None:
    """Copy a GLB the way the CMS makes it: every material double-sided, textures at most max_px."""
    doc, parts = read_glb(src)
    for m in doc.get("materials", []):
        m["doubleSided"] = True
    for i in {i["bufferView"] for i in doc.get("images", [])}:
        parts[i] = _shrink_image(parts[i], max_px)
    dest.write_bytes(glb_bytes(doc, parts))


def export_glbs(objs: list[bpy.types.Object], job_dir: Path, sku: str, lock) -> tuple[float, float]:
    """Write <SKU>_HP.glb (4K textures at most) and _LP.glb (same single mesh, 2K textures) in the job folder, like the
    CMS's own pair. Not in <SKU>/, which must hold only the FBX and Textures/.

    AO is not in them, as in the CMS's GLBs: the exporter takes BaseColor alone from the AO Multiply node.
    Holds `lock` while swapping the files in, so the viewer never reads half a pair. Returns both sizes in MB.
    """
    deliv_dir = job_dir / sku
    job_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=job_dir) as td:
        hp, lp = Path(td) / f"{sku}_HP.glb", Path(td) / f"{sku}_LP.glb"
        with _only_selected(objs), _single_mesh(objs, sku) as one, _textures_connected([one], deliv_dir / "Textures", sku):
            _export_glb(hp, export_image_format="AUTO")
        _cms_glb(hp, lp, LP_TEXTURE_PX)
        _cms_glb(hp, hp, HP_TEXTURE_PX)
        sizes = tuple(p.stat().st_size / (1024 * 1024) for p in (hp, lp))
        with lock:
            for p in (hp, lp):
                p.replace(job_dir / p.name)
                old = deliv_dir / p.name  # where 1.3.2 and older put them
                if old.is_file():
                    old.unlink()
    return sizes


def _pack_info(zip_path: Path) -> dict:
    """What export_fbx_and_pack_zip noted in the ZIP comment; empty for ZIPs made another way or before 1.0.5."""
    try:
        with zipfile.ZipFile(zip_path) as zf:
            info = json.loads(zf.comment or b"{}")
        return info if isinstance(info, dict) else {}
    except (OSError, ValueError, zipfile.BadZipFile):
        return {}


def _check_zip(zip_path: Path, deliv_dir: Path, sku: str, materials: list[str], objs: list[bpy.types.Object]) -> tuple[str, str]:
    """The ZIP must hold the same files as the deliverable folder, every required map, and the current model."""
    try:
        with zipfile.ZipFile(zip_path) as zf:
            packed = {i.filename: i.CRC for i in zf.infolist() if not i.is_dir()}
            if zf.testzip():
                return "FAIL", f"{sku}.zip is damaged. Pack it again."
    except (OSError, zipfile.BadZipFile) as exc:
        return "FAIL", f"Corrupt ZIP: {exc}"
    required = {f"{sku}/{sku}.fbx"} | {f"{sku}/Textures/{sku}_{m}_{k}.png" for m in materials for k in CORE_MAPS}
    optional = {f"{sku}/Textures/{sku}_{m}_{k}.png" for m in materials for k in OPTIONAL_MAPS}
    files = {n: deliv_dir.parent / n for n in required | optional | set(packed)}
    disk = {n: zlib.crc32(p.read_bytes()) for n, p in files.items() if p.is_file()}
    problems = [
        f"{what}: {', '.join(sorted(Path(n).name for n in names))}"
        for what, names in (
            ("missing", (required | set(disk)) - set(packed)),
            ("not in the deliverable folder", set(packed) - set(disk)),
            ("changed since packing", {n for n in packed if n in disk and packed[n] != disk[n]}),
        )
        if names
    ]
    if problems:
        return "FAIL", f"{sku}.zip {'; '.join(problems)}. Pack it again."
    size = f"{zip_path.stat().st_size / (1024 * 1024):.2f} MB, 1 FBX + {len(packed) - 1} PNGs"
    model = _pack_info(zip_path).get("model")
    if model is None:
        return "PASS", f"{sku}.zip matches the deliverable folder ({size}). Packed before 1.0.5, so the model was not compared."
    if model != model_checksum(objs):
        return "WARN", f"The model changed after {sku}.zip was packed. Pack it again."
    return "PASS", f"{sku}.zip matches the model and the deliverable folder ({size})"


def inspect_fbx(path: Path) -> tuple[list[str], dict[str, dict[bytes, str]]]:
    """What the file really holds: mesh names, and per material the texture file name in each slot."""
    from io_scene_fbx import parse_fbx

    root, _ = parse_fbx.parse(str(path))
    parts = {e.id: e for e in root.elems}
    meshes, mats, files = [], {}, {}
    for e in parts[b"Objects"].elems:
        name = e.props[1].split(b"\0")[0].decode("utf-8", "replace") if len(e.props) > 1 else ""
        if e.id == b"Model" and e.props[2] == b"Mesh":
            meshes.append(name)
        elif e.id == b"Material":
            mats[e.props[0]] = (name, {})
        elif e.id == b"Texture":
            rel = next((s.props[0] for s in e.elems if s.id == b"RelativeFilename"), b"")
            files[e.props[0]] = re.split(r"[\\/]", rel.decode("utf-8", "replace"))[-1]
    for c in parts[b"Connections"].elems:
        if c.props[0] == b"OP" and c.props[1] in files and c.props[2] in mats:
            mats[c.props[2]][1][c.props[3]] = files[c.props[1]]
    return meshes, dict(mats.values())


def fbx_problems(path: Path, sku: str) -> tuple[str, str]:
    """The two hard rules, read back from the FBX: (single-mesh problem, material problem), "" when kept."""
    try:
        meshes, mats = inspect_fbx(path)
    except Exception as exc:  # noqa: BLE001
        return (f"{path.name} can't be read: {exc}",) * 2
    mesh = "" if meshes == [sku] else f"must hold one mesh named {sku}, has {len(meshes)}: {', '.join(meshes[:4])}"
    bad = []
    for name, slots in mats.items():
        miss = [k for k, slot in FBX_SLOTS.items() if slots.get(slot) != f"{sku}_{name}_{k}.png"]
        if miss:
            bad.append(f"{name}: {', '.join(miss)}")
    material = "" if mats and not bad else f"textures not connected: {'; '.join(bad)}" if bad else "no materials"
    return mesh, material


def deliverable_extras(job_dir: Path, sku: str) -> list[Path]:
    """Everything in <SKU>/ except <SKU>.fbx and Textures/, which the Deliverable Cleanliness check fails on."""
    deliv_dir = Path(job_dir) / sku
    if not deliv_dir.is_dir():
        return []
    allowed = {f"{sku}.fbx", "Textures"}
    return sorted((p for p in deliv_dir.iterdir() if p.name not in allowed), key=lambda p: p.name)


def _free_name(dest: Path) -> Path:
    """dest, or 'name (1).ext', 'name (2).ext'... when something is already there."""
    n = 1
    out = dest
    while out.exists():
        out = dest.with_name(f"{dest.stem} ({n}){dest.suffix}")
        n += 1
    return out


def move_deliverable_extras(job_dir: Path, sku: str) -> list[Path]:
    """Move the extras out of <SKU>/ into the job folder itself, never overwriting. Returns where they went."""
    moved = []
    for src in deliverable_extras(job_dir, sku):
        dest = _free_name(Path(job_dir) / src.name)
        shutil.move(str(src), str(dest))
        moved.append(dest)
    return moved


def _to_recycle_bin(path: Path) -> None:
    """Send one file or folder to the Windows Recycle Bin, so a wrong click can be undone."""
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]

    FO_DELETE, FOF_SILENT, FOF_NOCONFIRMATION, FOF_ALLOWUNDO, FOF_NOERRORUI = 3, 0x4, 0x10, 0x40, 0x400
    op = SHFILEOPSTRUCTW(wFunc=FO_DELETE, pFrom=str(path.resolve()) + "\0",
                         fFlags=FOF_SILENT | FOF_NOCONFIRMATION | FOF_ALLOWUNDO | FOF_NOERRORUI)
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if code or op.fAnyOperationsAborted or path.exists():
        raise OSError(f"Could not send {path.name} to the Recycle Bin (code {code})")


def delete_deliverable_extras(job_dir: Path, sku: str) -> list[str]:
    """Remove the extras from <SKU>/. On Windows they go to the Recycle Bin. Returns their names."""
    import sys
    gone = []
    for p in deliverable_extras(job_dir, sku):
        if sys.platform == "win32":
            _to_recycle_bin(p)
        elif p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
        gone.append(p.name)
    return gone


def run_validator_v2(
    context: bpy.types.Context,
    objs: list[bpy.types.Object],
    job_dir: Path,
    sku: str,
    mount_type: str = "FLOOR",
    complexity: str = "Medium",
    target_dims_in: tuple[float, float, float] | None = None,
    run_glb_probe: bool = True,
    strict_submission: bool = False,
) -> dict:
    """Run all 23 MetaZtech v2.1 QA checks (21 core + Single 4K Material + .spp deliverable) and write <SKU>_qa_report_v2.json."""
    checks: list[dict] = []

    def add(cid: str, cat: str, label: str, status: str, detail: str) -> None:
        checks.append({"check_id": cid, "category": cat, "label": label, "status": status, "detail": detail})

    geo = inspect_meshes(objs)
    poly_cap = 400000 if "complex" in (complexity or "").lower() else 200000

    deliv_dir = job_dir / sku
    fbx_path = deliv_dir / f"{sku}.fbx"
    tex_dir = deliv_dir / "Textures"
    zip_path = job_dir / f"{sku}.zip"

    # 1. FBX File Size
    fbx_bytes = fbx_path.stat().st_size if fbx_path.exists() else 0
    if not fbx_path.exists():
        add("fbx_size", "DELIVERABLE", "FBX File Size", "WARN", f"{sku}.fbx not exported yet (expected in {deliv_dir})")
    elif fbx_bytes < 5000:
        add("fbx_size", "DELIVERABLE", "FBX File Size", "FAIL", f"{sku}.fbx is only {fbx_bytes} bytes (likely empty export!)")
    elif fbx_bytes / (1024 * 1024) > MAX_FBX_MB:
        add("fbx_size", "DELIVERABLE", "FBX File Size", "FAIL", f"{fbx_bytes/(1024*1024):.2f} MB exceeds {MAX_FBX_MB:.0f} MB limit")
    else:
        add("fbx_size", "DELIVERABLE", "FBX File Size", "PASS", f"{sku}.fbx — {fbx_bytes/(1024*1024):.2f} MB (limit {MAX_FBX_MB:.0f} MB)")

    # 2. Local HP GLB (<= 50 MB) & LP GLB (<= 15 MB) Probes (NEW v2!)
    hp_glb_mb, lp_glb_mb = None, None
    if run_glb_probe and objs:
        hp_glb_mb, lp_glb_mb, probe_msg = _build_temp_glb_sizes_mb(objs, tex_dir if tex_dir.exists() else None, sku)
        if lp_glb_mb is None or hp_glb_mb is None:
            add("lp_glb_size", "CMS_MIRROR", "Local LP/HP GLB Probe", "WARN", f"Probe skipped: {probe_msg}")
        elif lp_glb_mb > MAX_LP_GLB_MB or hp_glb_mb > MAX_HP_GLB_MB:
            add(
                "lp_glb_size",
                "CMS_MIRROR",
                "Local LP/HP GLB Size",
                "FAIL",
                f"LP GLB={lp_glb_mb:.2f} MB (max {MAX_LP_GLB_MB:.0f}) | HP GLB={hp_glb_mb:.2f} MB (max {MAX_HP_GLB_MB:.0f}) — reduce textures or tris!",
            )
        else:
            add(
                "lp_glb_size",
                "CMS_MIRROR",
                "Local LP/HP GLB Size",
                "PASS",
                f"LP GLB={lp_glb_mb:.2f} MB (max {MAX_LP_GLB_MB:.0f}) | HP GLB={hp_glb_mb:.2f} MB (max {MAX_HP_GLB_MB:.0f})",
            )
    else:
        add("lp_glb_size", "CMS_MIRROR", "Local LP/HP GLB Size", "INFO", "GLB probe skipped")

    # 3. Deliverable Root Cleanliness
    if deliv_dir.exists():
        extra = [p.name for p in deliverable_extras(job_dir, sku)]
        if extra:
            add("deliv_clean", "DELIVERABLE", "Deliverable Cleanliness", "FAIL", f"Unexpected items in {sku}/: {', '.join(extra)}")
        else:
            add("deliv_clean", "DELIVERABLE", "Deliverable Cleanliness", "PASS", f"Only '{sku}.fbx' and 'Textures/' present")
    else:
        add("deliv_clean", "DELIVERABLE", "Deliverable Cleanliness", "WARN", f"Deliverable folder '{sku}/' not created yet")

    # 4. Polycount (Complexity-tiered!)
    tris = geo["tris"]
    pct = (tris / poly_cap * 100.0) if poly_cap else 0.0
    if tris == 0:
        add("polycount", "GEOMETRY", "Polycount (Tris)", "FAIL", "0 triangles detected")
    elif tris > poly_cap:
        add("polycount", "GEOMETRY", "Polycount (Tris)", "FAIL", f"{tris:,} / {poly_cap:,} tris ({pct:.1f}%) — exceeds {complexity} limit!")
    else:
        add("polycount", "GEOMETRY", "Polycount (Tris)", "PASS", f"{tris:,} / {poly_cap:,} tris ({pct:.1f}%) [{complexity}]")

    # 5. N-gons
    if geo["ngons"] > 0:
        add("ngons", "GEOMETRY", "N-gons", "FAIL", f"{geo['ngons']} n-gon(s) detected (must be 0)")
    else:
        add("ngons", "GEOMETRY", "N-gons", "PASS", "0 n-gons detected")

    # 6. UV Maps
    bad_uvs = [f"{n}({c})" for n, c in geo["uv_counts"] if c != 1]
    if bad_uvs:
        add("uvs", "GEOMETRY", "UV Maps", "FAIL", f"Must have exactly 1 UV map per mesh: {', '.join(bad_uvs)}")
    else:
        add("uvs", "GEOMETRY", "UV Maps", "PASS", f"All {geo['mesh_count']} mesh(es) have 1 UV map")

    # 7. Materials
    if not geo["materials"]:
        add("materials", "GEOMETRY", "Materials", "FAIL", "No materials assigned")
    else:
        add("materials", "GEOMETRY", "Materials", "PASS", f"{len(geo['materials'])} material(s): {', '.join(geo['materials'])}")

    # 8. Every product mesh is checked and can be exported
    left_out = not_delivered(context, objs)
    if left_out:
        add("all_parts", "GEOMETRY", "All Parts Included", "FAIL", f"Not selected, hidden or locked: {', '.join(left_out)}. {LEFT_OUT_HELP}")
    else:
        add("all_parts", "GEOMETRY", "All Parts Included", "PASS", f"All {len(objs)} product mesh(es) included")

    # 9. Mesh Health
    if geo["loose_verts"] > 0 or geo["zero_area_faces"] > 0:
        add("mesh_health", "GEOMETRY", "Mesh Cleanup", "FAIL", f"Loose verts={geo['loose_verts']}, zero-area faces={geo['zero_area_faces']}")
    else:
        add("mesh_health", "GEOMETRY", "Mesh Cleanup", "PASS", "No loose vertices or zero-area faces")

    # 10. Alignment (Floor / Wall / Ceiling — UPGRADED v2!)
    mn = geo["min_m"]
    mx = geo["max_m"]
    cx = (mn[0] + mx[0]) * 0.5
    cy = (mn[1] + mx[1]) * 0.5
    cz = (mn[2] + mx[2]) * 0.5
    mt = mount_type.upper()
    tol_m = 0.002  # 2 mm
    if mt == "WALL":
        err_plane, err_c1, err_c2 = abs(mx[1]), abs(cx), abs(cz)
        detail = f"Wall: max Y={mx[1]*1000:.1f} mm, center X={cx*1000:.1f} mm, Z={cz*1000:.1f} mm"
    elif mt == "CEILING":
        err_plane, err_c1, err_c2 = abs(mx[2]), abs(cx), abs(cy)
        detail = f"Ceiling: max Z={mx[2]*1000:.1f} mm, center X={cx*1000:.1f} mm, Y={cy*1000:.1f} mm"
    else:
        err_plane, err_c1, err_c2 = abs(mn[2]), abs(cx), abs(cy)
        detail = f"Floor: min Z={mn[2]*1000:.1f} mm, center X={cx*1000:.1f} mm, Y={cy*1000:.1f} mm"
    if err_plane > tol_m or err_c1 > tol_m or err_c2 > tol_m:
        add("alignment", "ALIGNMENT", f"Alignment ({mt.title()})", "FAIL", detail + " — run Snap Align!")
    else:
        add("alignment", "ALIGNMENT", f"Alignment ({mt.title()})", "PASS", "Snapped & centered (" + detail + ")")

    # 11. Dimensions & Aspect Ratios vs Target (UPGRADED v2!)
    d_in = geo["dims_in"]
    d_cm = geo["dims_cm"]
    dim_str = f"X={d_in[0]:.2f} x Y={d_in[1]:.2f} x Z={d_in[2]:.2f} in ({d_cm[0]:.1f}x{d_cm[1]:.1f}x{d_cm[2]:.1f} cm)"
    if target_dims_in and all(v > 0 for v in target_dims_in):
        t_sorted = sorted(target_dims_in)
        r_sorted = sorted(d_in)
        max_rel = max(abs(a - b) / max(a, b, 0.01) for a, b in zip(t_sorted, r_sorted))
        target_h = target_dims_in[2]
        if max_rel <= 0.03 and abs(d_in[2] - target_h) / max(d_in[2], target_h, 0.01) > 0.03:
            add("dimensions", "ALIGNMENT", "Dimensions vs Target", "FAIL", f"{dim_str}: sizes match but the height should be {target_h} in. The model is lying on the wrong side.")
        elif max_rel > 0.03:
            add("dimensions", "ALIGNMENT", "Dimensions vs Target", "FAIL", f"{dim_str} differs {max_rel*100:.1f}% from target {target_dims_in} in")
        else:
            add("dimensions", "ALIGNMENT", "Dimensions vs Target", "PASS", f"{dim_str} matches target within {max_rel*100:.1f}%")
    else:
        add("dimensions", "ALIGNMENT", "Dimensions (IN)", "INFO", f"{dim_str} | Base={geo['base_aspect_ratio']}, H={geo['height_aspect_ratio']}")

    # 12. Thin-Item Depth Check (NEW v2!)
    min_axis_in = min(d_in) if d_in else 0.0
    if 0 < min_axis_in < 0.5:
        add("thin_depth", "CMS_MIRROR", "Thin-Item Depth Rule", "WARN", f"Smallest axis {min_axis_in:.3f} in (<0.5 in) — verify 0.0003 m / SOP thickness rule")
    else:
        add("thin_depth", "CMS_MIRROR", "Thin-Item Depth Rule", "PASS", f"Smallest axis {min_axis_in:.2f} in (not thin-item risk)")

    # 13-17. Texture Checks (Strict lowercase .png, POT res, Core PBR maps, 1:1 Material match, Budget)
    tex_files = sorted(tex_dir.iterdir()) if tex_dir.exists() else []
    tex_imgs = [p for p in tex_files if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg")]
    tex_total_bytes = sum(p.stat().st_size for p in tex_imgs)

    if not tex_imgs:
        add("tex_naming", "TEXTURES", "Texture Naming (.png)", "WARN", f"No textures found in {tex_dir}")
        add("tex_res", "TEXTURES", "Texture Resolution", "WARN", "No textures to check")
        add("tex_core_maps", "TEXTURES", "Required PBR Maps", "WARN", "No textures to check")
        add("mat_tex_match", "TEXTURES", "FBX <-> Texture Match", "WARN", "No textures to check")
        add("tex_budget", "TEXTURES", "Texture Size Budget", "INFO", "0 MB")
    else:
        bad_names = []
        bad_ext_case = []
        bad_res = []
        mat_maps: dict[str, list[str]] = {}
        pattern = re.compile(rf"^{re.escape(sku)}_([^_]+)_([A-Za-z]+)(\.[A-Za-z]+)$")

        for p in tex_imgs:
            if p.suffix != ".png":
                bad_ext_case.append(p.name)
            m = pattern.match(p.name)
            if not m:
                bad_names.append(p.name)
            else:
                mname, map_type, _ = m.groups()
                mat_maps.setdefault(mname, []).append(map_type)
            wh = _read_png_dimensions(p)
            if not wh or wh[0] != wh[1] or wh[0] not in VALID_POT_SIZES:
                bad_res.append(f"{p.name}({wh})")

        if bad_ext_case:
            add("tex_naming", "TEXTURES", "Texture Naming (.png)", "FAIL", f"Non-lowercase .png fails CMS: {', '.join(bad_ext_case)}")
        elif bad_names:
            add("tex_naming", "TEXTURES", "Texture Naming (.png)", "FAIL", f"Must match '{sku}_<Mat>_<Map>.png': {', '.join(bad_names)}")
        else:
            add("tex_naming", "TEXTURES", "Texture Naming (.png)", "PASS", f"All {len(tex_imgs)} PNGs match '{sku}_<Mat>_<Map>.png' (lowercase .png)")

        if bad_res:
            add("tex_res", "TEXTURES", "Texture Resolution", "FAIL", f"Non-square or non-POT PNGs: {', '.join(bad_res)}")
        else:
            sample_wh = _read_png_dimensions(tex_imgs[0])
            add("tex_res", "TEXTURES", "Texture Resolution", "PASS", f"All valid square POT PNGs ({sample_wh[0]}x{sample_wh[1]})")

        missing_core = []
        for mname, maps in mat_maps.items():
            miss = [cm for cm in CORE_MAPS if cm not in maps]
            if miss:
                missing_core.append(f"{mname}: missing {', '.join(miss)}")
        if missing_core:
            add("tex_core_maps", "TEXTURES", "Required PBR Maps", "FAIL", "; ".join(missing_core))
        else:
            add("tex_core_maps", "TEXTURES", "Required PBR Maps", "PASS", f"Complete PBR sets for {len(mat_maps)} material(s): {', '.join(mat_maps)}")

        mesh_mats = set(geo["materials"])
        tex_mats = set(mat_maps.keys())
        if mesh_mats != tex_mats:
            add("mat_tex_match", "TEXTURES", "FBX <-> Texture Match", "FAIL", f"Mesh mats {sorted(mesh_mats)} != Texture mats {sorted(tex_mats)}")
        else:
            add("mat_tex_match", "TEXTURES", "FBX <-> Texture Match", "PASS", f"Exact 1:1 match ({', '.join(sorted(mesh_mats))})")

        add("tex_budget", "TEXTURES", "Texture Size Budget", "PASS", f"Total PNGs = {tex_total_bytes/(1024*1024):.2f} MB across {len(tex_imgs)} file(s)")

    # 18. Required Screenshots (_BB, _DF, _UV) (NEW v2!)
    missing_shots = [s for s in (f"{sku}_BB.png", f"{sku}_DF.png", f"{sku}_UV.png") if not (job_dir / s).exists()]
    if missing_shots:
        add("required_shots", "CMS_MIRROR", "Required Screenshots", "WARN", f"Missing: {', '.join(missing_shots)}")
    else:
        add("required_shots", "CMS_MIRROR", "Required Screenshots", "PASS", "All 3 present (_BB.png, _DF.png, _UV.png)")

    # 19-20. Hard rules, read from the delivered FBX itself
    rules = (("single_mesh", "Single Mesh (FBX)", f"One mesh named {sku}"),
             ("fbx_materials", "FBX Materials", "Every material has its Base Color, Metalness, Roughness and Normal textures"))
    problems = fbx_problems(fbx_path, sku) if fbx_path.exists() else None
    for i, (cid, label, good) in enumerate(rules):
        if problems is None:
            add(cid, "DELIVERABLE", label, "WARN", f"{sku}.fbx not exported yet")
        elif problems[i]:
            add(cid, "DELIVERABLE", label, "FAIL", f"{sku}.fbx {problems[i]}. Export FBX & Pack ZIP again.")
        else:
            add(cid, "DELIVERABLE", label, "PASS", good)

    # 21. ZIP Integrity
    if not zip_path.exists():
        add("zip_verify", "PACKAGE", "ZIP Integrity", "WARN", f"{sku}.zip not packed yet")
    else:
        status, detail = _check_zip(zip_path, deliv_dir, sku, geo["materials"], objs)
        add("zip_verify", "PACKAGE", "ZIP Integrity", status, detail)

    # 22. Single 4K Material Check (v2.1 submission guideline)
    sev = "FAIL" if strict_submission else "WARN"
    mat_count = len(geo["materials"])
    with_glass = set(geo["materials"]) == {"Mat", "Glass"}  # A product with see-through parts needs a second one
    if mat_count != 1 and not with_glass:
        add("single_mat_4k", "DELIVERABLE", "Single 4K Material", sev,
            f"Submission requires 1 material, or Mat and Glass (found {mat_count}: {', '.join(geo['materials'][:4])})")
    elif not tex_imgs:
        add("single_mat_4k", "DELIVERABLE", "Single 4K Material", sev,
            f"Material {', '.join(geo['materials'])} OK, but 4K textures not exported yet")
    else:
        non_4k = [f"{p.name}({_read_png_dimensions(p)})" for p in tex_imgs if _read_png_dimensions(p) != (4096, 4096)]
        if non_4k:
            add("single_mat_4k", "DELIVERABLE", "Single 4K Material", sev,
                f"Expected 4096x4096 PNGs: {', '.join(non_4k[:4])}")
        else:
            add("single_mat_4k", "DELIVERABLE", "Single 4K Material", "PASS",
                f"{mat_count} material(s) ({', '.join(geo['materials'])}) with {len(tex_imgs)}x 4096x4096 PNGs")

    # 23. Substance Painter (.spp) Deliverable Check (v2.1)
    spp_file = newest_spp(job_dir, sku)
    if spp_file and spp_file.stat().st_size > 0:
        spp_mb = spp_file.stat().st_size / (1024 * 1024)
        add("spp_deliverable", "DELIVERABLE", "Substance Painter (.spp)", "PASS",
            f"{spp_file.name} ({spp_mb:.1f} MB)")
    else:
        add("spp_deliverable", "DELIVERABLE", "Substance Painter (.spp)", sev,
            f"Missing Substance Saves/{sku}.spp")

    counts = {
        "PASS": sum(1 for c in checks if c["status"] == "PASS"),
        "WARN": sum(1 for c in checks if c["status"] == "WARN"),
        "FAIL": sum(1 for c in checks if c["status"] == "FAIL"),
        "INFO": sum(1 for c in checks if c["status"] == "INFO"),
    }
    overall = "FAIL" if counts["FAIL"] > 0 else "WARN" if counts["WARN"] > 0 else "PASS"

    report = {
        "tool": "MetaZtechKit Validator",
        "version": "2.1.0",
        "sku_id": sku,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "overall": overall,
        "counts": counts,
        "metrics": {
            "sku_id": sku,
            "job_dir": str(job_dir),
            "fbx_size_bytes": fbx_bytes,
            "lp_glb_probe_mb": lp_glb_mb,
            "hp_glb_probe_mb": hp_glb_mb,
            "texture_total_bytes": tex_total_bytes,
            "geometry": geo,
        },
        "checks": checks,
    }

    report_path = job_dir / f"{sku}_qa_report_v2.json"
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


# File name endings that mean each map. Anything else falls back to the shader socket it feeds.
MAP_ALIASES = {
    "BaseColor": r"base[ _-]?colou?r|albedo|diffuse",
    "Metalness": r"metalness|metallic",
    "Roughness": r"roughness",
    "Normal": r"normal|normal[ _-]?(?:opengl|gl)",
    "Occlusion": r"(?:mixed[ _-]?|ambient[ _-]?)?occlusion|(?:mixed[ _-]?)?ao",
    "Opacity": r"opacity",
    "Emissive": r"emissive|emission",
    "Height": r"height",
}
SOCKET_MAPS = {
    "Base Color": "BaseColor",
    "Metallic": "Metalness",
    "Roughness": "Roughness",
    "Normal": "Normal",
    "Alpha": "Opacity",
    "Emission Color": "Emissive",
}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tga", ".tif", ".tiff", ".bmp", ".webp"}


def _split_map_name(stem: str) -> tuple[str, str | None]:
    """'SKU_Mat_Base_Color' -> ('SKU_Mat', 'BaseColor'); the map is None when the ending is unknown."""
    for map_name, alias in MAP_ALIASES.items():
        m = re.search(rf"(?:^|[ _.-])(?:{alias})$", stem, re.IGNORECASE)
        if m:
            return stem[: m.start()], map_name
    return stem, None


def _image_nodes(tree) -> list:
    nodes = []
    for n in tree.nodes:
        if n.type == "TEX_IMAGE" and n.image:
            nodes.append(n)
        elif n.type == "GROUP" and n.node_tree:
            nodes.extend(_image_nodes(n.node_tree))
    return nodes


def _map_from_links(node) -> str | None:
    """Map type from the single Principled BSDF input this image feeds, directly or through a Normal Map node."""
    found = set()
    for out in node.outputs:
        for link in out.links:
            target, sock = link.to_node, link.to_socket.name
            if target.type == "NORMAL_MAP":
                found.add("Normal")
            elif target.type == "BSDF_PRINCIPLED":
                # The image's own alpha wired to Alpha is not a separate opacity map
                if out.name != "Alpha":
                    found.add(SOCKET_MAPS.get(sock))
    return found.pop() if len(found) == 1 else None


def _material_images(mat: bpy.types.Material) -> dict[str, bpy.types.Image]:
    images: dict[str, bpy.types.Image] = {}
    if not mat.node_tree:
        return images
    for node in _image_nodes(mat.node_tree):
        img = node.image
        stem = Path(bpy.path.abspath(img.filepath)).stem if img.filepath else img.name
        map_name = _split_map_name(stem)[1] or _map_from_links(node)
        if map_name:
            images.setdefault(map_name, img)
    return images


def _job_texture_files(job_dir: Path, sku: str, mat_names: list[str]) -> dict[tuple[str, str], Path]:
    """Newest exported texture per (material, map) in the job folder, matched on [SKU_]Material_Map."""
    def key(text: str) -> str:
        return re.sub(r"[^a-z0-9]", "", text.lower())

    owners = {}
    for name in mat_names:
        owners[key(name)] = name
        owners[key(sku + name)] = name
    found: dict[tuple[str, str], Path] = {}
    for p in job_dir.rglob("*"):
        if p.suffix.lower() not in IMAGE_EXTS or {"reference", "atlasai_similar"} & {x.lower() for x in p.relative_to(job_dir).parts}:
            continue
        owner, map_name = _split_map_name(p.stem)
        mat = owners.get(key(owner))
        if mat and map_name:
            old = found.get((mat, map_name))
            if old is None or p.stat().st_mtime > old.stat().st_mtime:
                found[(mat, map_name)] = p
    return found


def _save_image_as_png(img: bpy.types.Image, dest: Path) -> None:
    """Write a copy of the image as PNG without changing the user's image.

    Saves a copy of the image itself: Image.copy() of an image already read from disk has no pixels in
    Blender 5.2 ("does not have any image data").
    """
    img.size[:]  # reads the file if it isn't yet
    if not img.has_data:
        where = bpy.path.abspath(img.filepath) if img.filepath else "inside the .blend"
        raise ValueError(f"Blender can't read image '{img.name}' ({where}). The file is empty, damaged or not a "
                         "real image. Export that map again, or delete the file.")
    fmt = img.file_format
    try:
        img.file_format = "PNG"
        img.save(filepath=str(dest), save_copy=True)
    finally:
        img.file_format = fmt


def _place_texture(src: Path, dest: Path, rename: bool) -> None:
    """Put src at dest as PNG, renaming it when asked and copying or converting it otherwise."""
    with src.open("rb") as f:
        is_png = f.read(8) == b"\x89PNG\r\n\x1a\n"
    if is_png and rename:
        links = [i for i in bpy.data.images if i.filepath and Path(bpy.path.abspath(i.filepath)).resolve() == src.resolve()]
        src.replace(dest)
        for i in links:
            i.filepath = str(dest)
    elif is_png:
        shutil.copy2(src, dest)
    else:
        img = bpy.data.images.load(str(src), check_existing=False)
        try:
            _save_image_as_png(img, dest)
        finally:
            bpy.data.images.remove(img)


def _keep_texture(img: bpy.types.Image, dest: Path, last_crc: int | None) -> bool:
    """Whether the PNG on disk stays instead of the image stored inside the .blend."""
    if not img.packed_file:
        return True
    crc = zlib.crc32(img.packed_file.data)
    if last_crc is not None:
        return crc == last_crc  # unchanged since the last pack, so a newer export on disk is not overwritten
    if crc == zlib.crc32(dest.read_bytes()):
        return True
    with tempfile.TemporaryDirectory() as td:
        copy = Path(td) / "copy.png"
        _save_image_as_png(img, copy)
        if copy.read_bytes() == dest.read_bytes():
            return True
    raise ValueError(
        f"'{img.name}' packed in the .blend and {dest.name} in Textures/ are different. Delete {dest.name} to use the packed one, or unpack the image."
    )


def collect_textures(objs: list[bpy.types.Object], job_dir: Path, sku: str) -> tuple[list[Path], dict[str, int]]:
    """Fill <SKU>/Textures with exactly named <SKU>_<Material>_<Map>.png files.

    Returns those files, and the checksum of each image that is packed in the .blend.
    Uses the image in the material first, then a matching export in the job folder. A file already in
    Textures/ is only replaced by a newer one. Raises ValueError before writing if a required map is missing.
    """
    tex_dir = job_dir / sku / "Textures"
    mats = {s.material.name: s.material for o in objs for s in o.material_slots if s.material}
    if not mats:
        raise ValueError("No materials on the target meshes.")
    bad = [n for n in mats if re.search(r'[_<>:"/\\|?*]', n)]
    if bad:
        raise ValueError(f"Rename material(s) without '_' or symbols, so textures can be <SKU>_<Material>_<Map>.png: {', '.join(bad)}")

    on_disk = _job_texture_files(job_dir, sku, list(mats))
    plan: list[tuple[Path, Path | bpy.types.Image]] = []
    missing = []
    for name, mat in mats.items():
        images = _material_images(mat)
        for map_name in CORE_MAPS + OPTIONAL_MAPS:
            dest = tex_dir / f"{sku}_{name}_{map_name}.png"
            img = images.get(map_name)
            src: Path | bpy.types.Image | None = on_disk.get((name, map_name))
            if img:
                if img.is_dirty:
                    raise ValueError(f"Image '{img.name}' has unsaved changes. Save it first.")
                path = Path(bpy.path.abspath(img.filepath)) if img.filepath else None
                if path and path.is_file() and not img.packed_file:
                    src = path
                elif img.has_data or img.packed_file:
                    src = img
            if src is not None:
                plan.append((dest, src))
            elif map_name in CORE_MAPS:
                missing.append(dest.name)
    if missing:
        raise ValueError(f"ZIP not made. Missing textures: {', '.join(missing)}")

    last = _pack_info(job_dir / f"{sku}.zip").get("packed", {})
    kept = {d for d, s in plan if isinstance(s, bpy.types.Image) and d.is_file() and _keep_texture(s, d, last.get(d.name))}

    tex_dir.mkdir(parents=True, exist_ok=True)
    for dest, src in plan:
        # Names on disk, because Windows treats .PNG and .png as the same file
        exact = dest.name in {p.name for p in tex_dir.iterdir()}
        if isinstance(src, Path):
            if exact and src.stat().st_mtime <= dest.stat().st_mtime:
                continue
            # Rename a wrongly named file inside Textures/, unless another map or material also needs it
            shared = sum(s == src for _, s in plan) > 1 or src.name in {d.name for d, _ in plan}
            _place_texture(src, dest, rename=src.parent.resolve() == tex_dir.resolve() and not shared)
        elif dest not in kept or not exact:
            _save_image_as_png(src, dest)
    packed = {d.name: zlib.crc32(s.packed_file.data) for d, s in plan if isinstance(s, bpy.types.Image) and s.packed_file}
    return [dest for dest, _ in plan], packed


def export_fbx_and_pack_zip(objs: list[bpy.types.Object], job_dir: Path, sku: str) -> dict:
    """Explicit user-triggered export of Maya-aligned <SKU>.fbx, always one mesh, and packaging of <SKU>.zip."""
    if not objs:
        raise ValueError("No target meshes selected for export.")

    left_out = not_delivered(bpy.context, objs)
    if left_out:
        raise ValueError(f"ZIP not made. Not selected, hidden or locked: {', '.join(left_out)}. {LEFT_OUT_HELP}")

    deliv_dir = job_dir / sku
    textures, packed = collect_textures(objs, job_dir, sku)
    fbx_path = deliv_dir / f"{sku}.fbx"

    with _only_selected(objs), _single_mesh(objs, sku) as one, _textures_connected([one], deliv_dir / "Textures", sku, force=True):
        bpy.ops.export_scene.fbx(
            filepath=str(fbx_path),
            use_selection=True,
            object_types={"MESH"},
            use_mesh_modifiers=True,
            apply_scale_options="FBX_SCALE_ALL",
            axis_forward="-Z",
            axis_up="Y",
            bake_space_transform=True,
            mesh_smooth_type="FACE",
            path_mode="AUTO",
        )

    broken = [p for p in fbx_problems(fbx_path, sku) if p]
    if broken:
        raise ValueError(f"ZIP not made. {sku}.fbx {'; '.join(broken)}")

    zip_path = job_dir / f"{sku}.zip"
    draft = job_dir / f"{sku}.zip.part"  # a failed pack keeps the previous ZIP
    with zipfile.ZipFile(draft, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        zf.comment = json.dumps({"model": model_checksum(objs), "packed": packed}).encode()
        zf.write(fbx_path, arcname=f"{sku}/{sku}.fbx")
        for p in sorted(textures):
            zf.write(p, arcname=f"{sku}/Textures/{p.name}")
    draft.replace(zip_path)

    return {
        "fbx_path": str(fbx_path),
        "fbx_mb": round(fbx_path.stat().st_size / (1024 * 1024), 2),
        "zip_path": str(zip_path),
        "zip_mb": round(zip_path.stat().st_size / (1024 * 1024), 2),
        "png_count": len(textures),
    }
