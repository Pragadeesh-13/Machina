# Machina one-command installer for Windows (PowerShell)
$ErrorActionPreference = "Stop"

Write-Host ""
Write-Host "  MACHINA - Installing CLI..." -ForegroundColor Magenta
Write-Host ""

# 1. Ensure `uv` is installed (manages Python + isolated tool env automatically)
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "Installing uv..." -ForegroundColor Cyan
    irm https://astral.sh/uv/install.ps1 | iex
    $env:Path = "$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin;$env:Path"
}

# 2. Ensure `ffmpeg` is installed (used for optional PR demo video recording)
if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Host "Installing ffmpeg via winget..." -ForegroundColor Cyan
        $prevErrPref = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        try {
            & winget install --id Gyan.FFmpeg -e --silent --accept-package-agreements --accept-source-agreements 2>$null | Out-Null
        } catch {
            # Optional dependency: do not abort Machina installation if winget fails
        } finally {
            $ErrorActionPreference = $prevErrPref
        }
    }
}

# 3. Release any existing machina binary/tool locks before upgrading
Get-Process -Name "machina" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ExecutablePath -like "*\uv\tools\machina\*" -or $_.CommandLine -like "*machina.mcp_server*" } |
    ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }

# 4. Install Machina globally in an isolated tool environment on PATH
Write-Host "Installing Machina..." -ForegroundColor Cyan
uv tool install --force --python ">=3.11" --from "git+https://github.com/Pragadeesh-13/Machina.git" machina
if ($LASTEXITCODE -ne 0) {
    throw "Failed to install Machina via uv tool."
}

# 4b. Verify strict native Sixel preview dependencies (no half-block fallback)
$toolPy = Join-Path $env:APPDATA "uv\tools\machina\Scripts\python.exe"
if (-not (Test-Path $toolPy)) {
    $toolPy = Join-Path $env:LOCALAPPDATA "uv\tools\machina\Scripts\python.exe"
}
if (Test-Path $toolPy) {
    Write-Host "Verifying Sixel preview dependencies (Pillow, textual-image)..." -ForegroundColor Cyan
    & $toolPy -c "import PIL; from textual_image.widget import SixelImage"
    if ($LASTEXITCODE -ne 0) {
        throw "Missing required Sixel dependency (Pillow / textual-image). Half-block fallback is disabled."
    }
}

# 5. Install Playwright Chromium browser for PR demo video recording (best-effort)
Write-Host "Installing Playwright Chromium browser..." -ForegroundColor Cyan
$prevErrPref = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
    if (Test-Path $toolPy) {
        & $toolPy -m playwright install chromium 2>$null | Out-Null
    }
} catch {
    # Optional browser install: do not abort Machina installation if offline
} finally {
    $ErrorActionPreference = $prevErrPref
}

# Persist ~/.local/bin in user PATH and current session
$prevErrPref = $ErrorActionPreference
$ErrorActionPreference = "Continue"
try {
    & uv tool update-shell 2>$null | Out-Null
} catch {
    # Best-effort shell PATH update
} finally {
    $ErrorActionPreference = $prevErrPref
}
$localBin = Join-Path $env:USERPROFILE ".local\bin"
if (($env:Path -split ";") -notcontains $localBin) {
    $env:Path = "$localBin;$env:Path"
}

Write-Host ""
Write-Host "Machina installed!" -ForegroundColor Green
Write-Host "  Run 'machina' inside any Git repository to start." -ForegroundColor White
Write-Host ""