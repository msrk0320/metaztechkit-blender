# Builds dist\metaztechkit-<version>.zip and refreshes dist\index.json for Blender 5.2.2 LTS local extension repo.
# Uses a scratch BLENDER_USER_RESOURCES so the user's real Blender preferences are never touched.
$ErrorActionPreference = "Stop"
$blender = "C:\Program Files\Blender Foundation\Blender 5.2\blender.exe"
$dist = Join-Path $PSScriptRoot "dist"
$src = Join-Path $PSScriptRoot "metaztechkit"
$version = (Select-String -Path (Join-Path $src "blender_manifest.toml") -Pattern '^version = "(.+)"').Matches[0].Groups[1].Value

$scratch = Join-Path $env:TEMP "mz_ext_build_profile"
New-Item -ItemType Directory -Force $scratch | Out-Null
$prevRes = $env:BLENDER_USER_RESOURCES
$env:BLENDER_USER_RESOURCES = $scratch
try {
    New-Item -ItemType Directory -Force (Join-Path $dist "old") | Out-Null
    Remove-Item (Join-Path $dist "metaztechkit-$version.zip") -ErrorAction SilentlyContinue

    & $blender --command extension build --source-dir $src --output-dir $dist
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path (Join-Path $dist "metaztechkit-$version.zip"))) {
        throw "Build failed: metaztechkit-$version.zip not written"
    }

    Get-ChildItem $dist -Filter "metaztechkit-*.zip" | Where-Object Name -ne "metaztechkit-$version.zip" | Move-Item -Destination (Join-Path $dist "old") -Force
    & $blender --command extension server-generate --repo-dir $dist
    if ($LASTEXITCODE -ne 0) {
        throw "Build failed: dist\index.json not refreshed (exit code $LASTEXITCODE)"
    }
    Write-Host "Built metaztechkit-$version.zip and dist\index.json"
} finally {
    if ($null -eq $prevRes) { Remove-Item Env:BLENDER_USER_RESOURCES -ErrorAction SilentlyContinue } else { $env:BLENDER_USER_RESOURCES = $prevRes }
}
