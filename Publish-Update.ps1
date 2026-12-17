# Tests and rebuilds MetaZtechKit, then pushes it to GitHub. Every PC gets it from there.
$ErrorActionPreference = "Stop"
Push-Location $PSScriptRoot
try {
    $src = Join-Path $PSScriptRoot "metaztechkit"
    $version = (Select-String -Path (Join-Path $src "blender_manifest.toml") -Pattern '^version = "(.+)"').Matches[0].Groups[1].Value

    & (Join-Path $PSScriptRoot "Run-Tests.ps1")
    & (Join-Path $PSScriptRoot "Build-Extension.ps1")

    # Not installed here: MetaZtech Workbench updates every PC, and a second copy would clash with that one.
    git add -- metaztechkit dist tests Build-Extension.ps1 Publish-Update.ps1 Run-Tests.ps1 README.md .gitignore
    git diff --cached --quiet
    if ($LASTEXITCODE -eq 0) {
        Write-Host "No changes to commit for v$version."
        return
    }
    git commit -m "Release MetaZtechKit v$version"
    if ($LASTEXITCODE -ne 0) { throw "Commit failed" }
    git push origin main
    if ($LASTEXITCODE -ne 0) { throw "Push failed, nothing was published" }
    Write-Host "`nPublished MetaZtechKit v$version — other PCs will now see Update Available in Blender Get Extensions."
} finally {
    Pop-Location
}
