"""Load Phase 1 job_spec.json into MetaZtechKit scene properties with smart auto-discovery."""
from __future__ import annotations

import json
import re
from pathlib import Path
import bpy

from .alignment import use_inches

DEFAULT_JOBS_ROOT = Path(r"D:\SharedFolder\MetaZTech_Nitesh\Jobs")


def _blend_job_folder() -> Path | None:
    """The job folder the open .blend is saved in, if it is in one."""
    if not bpy.data.filepath:
        return None
    base = Path(bpy.data.filepath).resolve().parent
    for d in (base, base.parent):
        if (d / "job_spec.json").is_file():
            return d
    # <SKU>/<SKU> is the deliverable folder, so the outer one is the job
    return next((d for d in (base.parent, base) if re.fullmatch(r"MAYA\d+", d.name, re.IGNORECASE)), None)


def _locate_job(context: bpy.types.Context) -> tuple[Path | None, str]:
    """Job folder and SKU: what the user typed or picked, then the .blend's own job, then the job loaded before."""
    p = context.scene.mz_kit
    sku = (p.sku_code or "").strip().upper()
    folder = Path(bpy.path.abspath(p.job_dir)) if p.job_dir else None
    own = _blend_job_folder()
    loaded_dir, loaded_sku = p.loaded_dir, p.loaded_sku
    if p.spec_loaded and folder and not loaded_dir:  # .blend saved by 1.0.4 or older
        loaded_dir, loaded_sku = p.job_dir, folder.name.upper()
    typed = bool(sku) and sku != loaded_sku

    if folder and p.job_dir != loaded_dir:
        return folder, sku if typed else folder.name.upper()
    if typed:
        roots = [d.parent for d in (own, folder) if d] + [DEFAULT_JOBS_ROOT, DEFAULT_JOBS_ROOT.parent]
        return next((r / sku for r in roots if (r / sku).is_dir()), None), sku
    # A copied .blend still holds the job it was copied from
    if own and own != folder and (not folder or str(Path(bpy.data.filepath).resolve().parent) != p.loaded_for):
        return own, own.name.upper()
    return folder, sku or (folder.name.upper() if folder else "")


def current_job(context: bpy.types.Context) -> tuple[Path, str]:
    """Folder and SKU for captures, the report, FBX and ZIP."""
    folder, sku = _locate_job(context)
    if folder is None and bpy.data.filepath:
        folder = Path(bpy.data.filepath).resolve().parent
    if folder is None:
        root = DEFAULT_JOBS_ROOT if DEFAULT_JOBS_ROOT.exists() else Path.home() / "MetaZtech_Jobs"
        folder = root / (sku or "UNTITLED")
    return folder, sku or folder.name.upper()


def find_job_spec_for_context(context: bpy.types.Context) -> Path | None:
    """job_spec.json of the current job, or of a job named like one of the meshes."""
    folder, sku = _locate_job(context)
    if folder and (folder / "job_spec.json").is_file():
        return folder / "job_spec.json"
    if sku:
        return None
    active = context.active_object
    meshes = ([active] if active else []) + list(context.selected_objects) + list(bpy.data.objects)
    for o in meshes:
        stem = o.name.split(".")[0].strip()
        spec = DEFAULT_JOBS_ROOT / stem / "job_spec.json"
        if o.type == "MESH" and stem and not stem.startswith("_MZ_") and spec.is_file():
            return spec
    return None


def apply_job_spec_to_scene(scene: bpy.types.Scene, spec_path: Path) -> dict:
    data = json.loads(spec_path.read_text(encoding="utf-8"))
    use_inches(scene)
    props = scene.mz_kit
    job = data.get("job") or {}
    da = data.get("dimensions_audit") or {}
    sop = data.get("sop_match") or {}
    tr = data.get("triage") or {}

    props.job_dir = str(spec_path.parent)
    props.sku_code = (job.get("job_code") or spec_path.parent.name).strip().upper()
    props.job_name = (job.get("job_name") or "")[:140]

    comp = job.get("complexity") or "Medium"
    if comp in ("Simple", "Medium", "Complex", "Super Complex", "Super Complex-1"):
        props.complexity = comp
    else:
        props.complexity = "Medium"

    align = (sop.get("effective_alignment") or "Floor").strip().upper()
    if align in ("FLOOR", "WALL", "CEILING"):
        props.mount_type = align
    else:
        props.mount_type = "FLOOR"

    t_in = da.get("target_dims_in") or {}
    props.target_length_in = float(t_in.get("length") or 0.0)
    props.target_width_in = float(t_in.get("width") or 0.0)
    props.target_height_in = float(t_in.get("height") or 0.0)

    props.sop_category = sop.get("matched_category") or "General"
    props.sop_front_rule = (sop.get("front_z_rule_maya") or "")[:200]
    props.lane_label = tr.get("lane") or ""
    props.dim_audit_status = da.get("status") or "INFO"
    props.spec_loaded = True
    props.loaded_dir = props.job_dir
    props.loaded_sku = props.sku_code
    props.loaded_for = str(Path(bpy.data.filepath).resolve().parent) if bpy.data.filepath else ""
    return data
