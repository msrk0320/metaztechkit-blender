# MetaZtech Kit (Blender 5.2+ Extension)

Blender extension for 3D product modeling alignment, guides, mesh hygiene, QA captures (`_BB`, `_DF`, `_UV`), Validator v2 (19 checks + dual LP/HP GLB size probes), and FBX/ZIP packaging.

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
