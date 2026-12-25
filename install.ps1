$ErrorActionPreference = "Stop"

Write-Host ""
Write-Host "  MACHINA — Installing CLI..." -ForegroundColor Magenta
Write-Host ""

# 1. Ensure `uv` is installed (manages Python + isolated tool env automatically — no manual venv!)
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "Installing uv..." -ForegroundColor Cyan
    irm https://astral.sh/uv/install.ps1 | iex
    $env:Path = "$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin;$env:Path"
}

# 2. Install Machina globally in an isolated tool environment on PATH
Write-Host "Installing Machina..." -ForegroundColor Cyan
uv tool install --force --python ">=3.11" --from "git+https://github.com/Pragadeesh-13/Machina.git" machina
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install Machina via uv tool."
}

# Ensure ~/.local/bin is in the current session PATH
$localBin = Join-Path $env:USERPROFILE ".local\bin"
if (($env:Path -split ";") -notcontains $localBin) {
    $env:Path = "$localBin;$env:Path"
}

Write-Host ""
Write-Host "✓ Machina installed!" -ForegroundColor Green
Write-Host "  Run 'machina' inside any Git repository to start." -ForegroundColor White
Write-Host ""
