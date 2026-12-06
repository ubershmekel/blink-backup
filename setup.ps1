# One-time setup: create venv and install blinkpy.
# Usage:  powershell -ExecutionPolicy Bypass -File .\setup.ps1
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

if (-not (Test-Path ".\.venv")) {
    Write-Host "Creating virtual environment in .venv ..."
    py -3 -m venv .venv
}

Write-Host "Installing dependencies ..."
& .\.venv\Scripts\python.exe -m pip install --upgrade pip
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt

Write-Host ""
& .\.venv\Scripts\python.exe -c "import blinkpy; print('blinkpy', blinkpy.__version__)"
Write-Host ""
Write-Host "Setup complete. Next step (interactive, one time):"
Write-Host "    .\.venv\Scripts\python.exe blink_backup.py auth"
