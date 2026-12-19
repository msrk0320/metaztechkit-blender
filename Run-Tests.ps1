# Runs every addon test in background Blender 5.2 with an empty throwaway profile. Stops at the first failure.
$ErrorActionPreference = "Stop"
$blender = "C:\Program Files\Blender Foundation\Blender 5.2\blender.exe"
$prevRes = $env:BLENDER_USER_RESOURCES
$env:BLENDER_USER_RESOURCES = Join-Path $env:TEMP "mz_ext_test_profile"
try {
    foreach ($test in Get-ChildItem (Join-Path $PSScriptRoot "tests") -Filter "test_*.py") {
        Write-Host "=== $($test.Name) ==="
        # Windows PowerShell 5.1 turns any stderr line (a Blender deprecation warning) into an error under "Stop";
        # the exit code decides instead
        $ErrorActionPreference = "Continue"
        $log = & $blender --background --factory-startup --python-exit-code 1 --python $test.FullName 2>&1
        $ErrorActionPreference = "Stop"
        if ($LASTEXITCODE -ne 0) {
            $log | Select-Object -Last 30 | Out-Host
            throw "$($test.Name) failed"
        }
        $log | Select-String "PASS" | Out-Host
    }
} finally {
    $env:BLENDER_USER_RESOURCES = $prevRes
}
