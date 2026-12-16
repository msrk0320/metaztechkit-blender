# Rebuilds MetaZtechKit, reinstalls locally into Blender 5.2.2 LTS, and pushes the update to GitHub.
$ErrorActionPreference = "Stop"
Push-Location $PSScriptRoot
try {
    $src = Join-Path $PSScriptRoot "metaztechkit"
    $version = (Select-String -Path (Join-Path $src "blender_manifest.toml") -Pattern '^version = "(.+)"').Matches[0].Groups[1].Value

    & (Join-Path $PSScriptRoot "Build-Extension.ps1")

    Remove-Item Env:BLENDER_USER_RESOURCES -ErrorAction SilentlyContinue
    $blender = "C:\Program Files\Blender Foundation\Blender 5.2\blender.exe"
    if (Test-Path $blender) {
        & $blender --command extension install-file -r user_default --enable (Join-Path $PSScriptRoot "dist\metaztechkit-$version.zip")
    }

    git add -A
    $changes = git status --porcelain
    if (-not $changes) {
        Write-Host "No changes to commit for v$version."
        return
    }
    git commit -m "Release MetaZtechKit v$version"
    git push origin main
    Write-Host "`nPublished MetaZtechKit v$version — other PCs will now see Update Available in Blender Get Extensions."
} finally {
    Pop-Location
}
