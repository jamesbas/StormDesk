#!/usr/bin/env pwsh
# azd postdeploy hook (Windows/pwsh): run the db-init Container Apps Job (MI contained user +
# db/migrations + db/seed inside the VNet; SQL is private) and wait for it. See db_init.py.
# azd injects its environment values (outputs of infra/main.bicep) into this process.
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..' '..')).Path
$venv = Join-Path $repoRoot '.venv'
$python = if ($IsWindows -or $env:OS -eq 'Windows_NT') {
    Join-Path $venv 'Scripts/python.exe'
} else {
    Join-Path $venv 'bin/python'
}

if (-not (Test-Path $python)) {
    Write-Host "Creating $venv (Python 3.12) with pinned dependencies..."
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3.12 -m venv $venv
    } elseif (Get-Command python3.12 -ErrorAction SilentlyContinue) {
        & python3.12 -m venv $venv
    } else {
        throw 'Python 3.12 is required (py -3.12 or python3.12 on PATH).'
    }
    if ($LASTEXITCODE -ne 0) { throw 'Failed to create the virtual environment.' }
    & $python -m pip install --quiet --disable-pip-version-check -e $repoRoot
    if ($LASTEXITCODE -ne 0) { throw 'Failed to install project dependencies.' }
}

& $python (Join-Path $PSScriptRoot 'db_init.py')
exit $LASTEXITCODE
