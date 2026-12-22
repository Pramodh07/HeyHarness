#requires -Version 5.1
<#
.SYNOPSIS
  Human-run uninstall for the dedicated hx-sandbox WSL2 distro.

.DESCRIPTION
  Permanently unregisters the dedicated hx-sandbox distro after an explicit
  typed confirmation. This deletes the distro's ext4 filesystem (including any
  workspace under /home/hx/work); it does not touch Windows files. Only the
  named distro is affected — `wsl.exe --shutdown` is never used.

  hx, hxd, tests, evals and agents never call this script.
#>
[CmdletBinding()]
param(
    [string]$Distro = "hx-sandbox"
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$DistroPattern = "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"

function Fail([string]$Message) {
    Write-Host "uninstall.ps1: ERROR: $Message" -ForegroundColor Red
    exit 1
}

if ($env:OS -ne "Windows_NT") {
    Fail "this script is Windows-only"
}
if ($Distro -notmatch $DistroPattern) {
    Fail "invalid distro name '$Distro' (expected [A-Za-z0-9][A-Za-z0-9._-]{0,63})"
}

$wslCandidates = @()
if ($env:SystemRoot) {
    $wslCandidates += (Join-Path $env:SystemRoot "System32\wsl.exe")
}
if ($env:ProgramFiles) {
    $wslCandidates += (Join-Path $env:ProgramFiles "WSL\wsl.exe")
}
$wsl = $wslCandidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
if (-not $wsl) {
    Fail "wsl.exe not found"
}

$previous = $env:WSL_UTF8
$env:WSL_UTF8 = "1"
try {
    $lines = @(& $wsl --list --verbose)
    $code = $LASTEXITCODE
}
finally {
    if ($null -eq $previous) {
        Remove-Item Env:WSL_UTF8 -ErrorAction SilentlyContinue
    }
    else {
        $env:WSL_UTF8 = $previous
    }
}
if ($code -ne 0) {
    Fail "wsl.exe --list --verbose failed with exit code $code"
}

$found = $false
$foundLine = $null
foreach ($raw in $lines) {
    $line = ([string]$raw).Trim()
    if (-not $line) { continue }
    $clean = $line -replace '^\*\s*', ''
    $tokens = @($clean -split '\s+')
    if ($tokens.Count -lt 3) { continue }
    if ($tokens[-1] -notmatch '^\d+$') { continue }
    $name = ($tokens[0..($tokens.Count - 3)]) -join " "
    if ($name -eq $Distro) {
        $found = $true
        $foundLine = $clean
        break
    }
}
if (-not $found) {
    Write-Host "Distro '$Distro' is not registered; nothing to uninstall." -ForegroundColor Yellow
    exit 0
}

Write-Host "About to unregister this WSL distro:" -ForegroundColor Yellow
Write-Host "  $foundLine"
Write-Host "All files inside the distro (including /home/hx/work) will be permanently deleted."
Write-Host "Windows files outside the distro's import directory are not touched."
$confirm = Read-Host "Type the distro name '$Distro' to confirm permanent removal"
if ($confirm -cne $Distro) {
    Write-Host "Confirmation did not match; nothing was changed." -ForegroundColor Yellow
    exit 1
}

& $wsl --unregister $Distro
if ($LASTEXITCODE -ne 0) {
    Fail "wsl.exe --unregister $Distro failed with exit code $LASTEXITCODE"
}

$defaultInstallDir = Join-Path $env:LOCALAPPDATA "hx\wsl\$Distro"
Write-Host "Distro '$Distro' unregistered." -ForegroundColor Green
if (Test-Path -LiteralPath $defaultInstallDir) {
    Write-Host "If this distro was imported by provision.ps1, its now-unused directory remains at:"
    Write-Host "  $defaultInstallDir"
    Write-Host "Remove that directory manually only after confirming it contains no other data."
}
