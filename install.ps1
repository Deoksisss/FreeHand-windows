# Install Freehand CLI on Windows using uv (or pip as fallback).
$ErrorActionPreference = "Stop"

$pkg = if ($env:FREEHAND_SPEC) { $env:FREEHAND_SPEC } else { "freehand-ai" }

function Install-WithUv {
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
        Write-Host "Installing uv..."
        Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
        $uvBin = Join-Path $env:USERPROFILE ".local\bin"
        if (Test-Path $uvBin) {
            $env:Path = "$uvBin;$env:Path"
        }
    }
    if (Get-Command uv -ErrorAction SilentlyContinue) {
        uv tool install --upgrade --python 3.12 $pkg
        return $true
    }
    return $false
}

if (-not (Install-WithUv)) {
    if (Get-Command py -ErrorAction SilentlyContinue) {
        py -3 -m pip install --user --upgrade $pkg
    } elseif (Get-Command python -ErrorAction SilentlyContinue) {
        python -m pip install --user --upgrade $pkg
    } else {
        throw "Python 3.10+ or uv is required to install Freehand."
    }
}

Write-Host "Freehand installed. Run 'freehand' to start."
