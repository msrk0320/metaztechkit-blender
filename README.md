# MetaZtech Kit (Blender 5.2+ Extension)

Blender extension for 3D product modeling alignment, guides, mesh hygiene, QA captures (`_BB`, `_DF`, `_UV`), Validator v2 (21 checks + dual LP/HP GLB size probes), and FBX/ZIP packaging.

## Shift+Q pie (3D View)

| Slot | Tool |
|---|---|
| Left | **Painter**: opens the job's newest `.spp` (job folder or `Substance Saves`); first time it starts Painter and sends the mesh as a new 4K project saved as `Substance Saves\<SKU>.spp` |
| Right | **Claude Code**: Windows Terminal in the `.blend`'s folder, connected only to this Blender and this job's Painter |
| Bottom | **PureRef board** (`<SKU>.pur`) |
| Top | **Job folder** |
| Sidebar (MetaZtech > 6) | **Send to Painter**, **Update Painter** (reload the mesh, paint kept), **Bake in Painter**, **Load Textures** (export with the `MetaExp 4 5 19` preset into `<SKU>\Textures` and connect them), **Load from Textures folder** (connect what is already there, without Painter) |

## Delivery rules (hard)

- `<SKU>.fbx`, `<SKU>_HP.glb` and `<SKU>_LP.glb` always hold **one mesh named `<SKU>`**. It is joined from copies at export, so the parts in the .blend and in `<SKU>_painter.fbx` stay separate for Painter geometry masks.
- Every material in the FBX is connected to its own Base Color, Metalness, Roughness and Normal file from `<SKU>\Textures`.
- Both are read back from the written FBX. If one is broken, no ZIP is made, and the validator fails.

## GLB Viewer (its own sidebar tab)

- **Export & Preview** writes `<SKU>_HP.glb` in the job folder (up to 4K textures) and `<SKU>_LP.glb` (same mesh, 2K textures), then opens them in the browser with the lighting of the CMS's 3JS tab. It exports the selected meshes, or the whole product when nothing is selected.
- **Preview** opens the GLBs that are already there.
- The page reloads by itself after every export, switches between HP and LP, and says when AO won't show.
- **Claude Code** opened from the pie knows this viewer: it can render views, list the reference images and measure colours in both (`/info`, `/render`, `/color`). Rendering needs Microsoft Edge or Chrome.
- Painter started from the pie has a **Client viewer** panel. Saving the project, or **Refresh**, puts Painter's current textures on the exported mesh in a cache folder; the job's own files are not touched.
- Each Blender serves its own page on its own port (27590 and up), to this PC only.

`metaztechkit/viewer.html` is built from three.js, three-stdlib (both MIT) and Google model-viewer's `neutral.hdr` (Apache-2.0).

Each Blender moves the BlenderMCP server to its own free port (9876 and up) and gives the Painter it starts its own
ports, so several jobs can run side by side. The ports and pids are kept in `%LOCALAPPDATA%\MetaZtech\sessions\<SKU>.json`,
which Workbench's **Close job** uses. Painter needs the `metaztech_link.py` plugin, which the add-on copies into
Painter's `python\startup` folder when it starts Painter. Paths and the export preset are in the add-on's preferences.

## 1-Click Install & Auto-Updates in Blender 5.2+

1. Open Blender **Edit → Preferences → Get Extensions**.
2. Click the **Repositories** dropdown (top-right) → **`+` → Add Remote Repository**.
3. Set:
   - **URL:** `https://raw.githubusercontent.com/msrk0320/metaztechkit-blender/main/dist/index.json`
   - **Check for Updates on Startup:** enabled
4. Search for **MetaZtech Kit** in **Get Extensions** and click **Install**.

Whenever a new version is published to `main`, Blender automatically shows an **Update** button in **Get Extensions**.

## Publishing an Update (Maintainer)

1. Bump `version` in `metaztechkit/blender_manifest.toml`.
2. Run `.\Publish-Update.ps1` (runs the tests, rebuilds `dist/`, commits, and pushes to GitHub). MetaZtech Workbench then updates Blender on every PC.
3. To run only the tests: `.\Run-Tests.ps1`.
