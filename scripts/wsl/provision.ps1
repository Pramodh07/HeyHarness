#requires -Version 5.1
<#
.SYNOPSIS
  Human-run provisioning for the dedicated hx-sandbox WSL2 distro.

.DESCRIPTION
  Builds the static Linux hxd binary and escape-wsl test binary, transfers
  them into the dedicated distro, runs scripts/wsl/provision-distro.sh as root
  (packages, user hx, /home/hx/work, /etc/wsl.conf, AppArmor userns profile,
  root-owned /usr/local/libexec/hx/hxd), restarts the dedicated distro, and
  finalizes linger/user-bus/cgroup checks.

  This script is never invoked by hx, hxd, tests, evals or an agent. It edits
  distro configuration and creates a Linux user; review it before running it.

.PARAMETER Distro
  Dedicated distro name (default hx-sandbox).

.PARAMETER RootfsTar
  Optional path to an approved Ubuntu 24.04 WSL rootfs tar. Used only when the
  distro is not registered yet, via `wsl.exe --import <Distro> ... --version 2`.

.PARAMETER InstallDir
  Optional import directory for -RootfsTar (default
  %LOCALAPPDATA%\hx\wsl\<Distro>).

.PARAMETER SkipBuild
  Use already-built Linux artifacts from rust\hxd\target\x86_64-unknown-linux-musl\release.
#>
[CmdletBinding()]
param(
    [string]$Distro = "hx-sandbox",
    [string]$RootfsTar,
    [string]$InstallDir,
    [switch]$SkipBuild
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$DistroPattern = "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
$Target = "x86_64-unknown-linux-musl"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$Manifest = Join-Path $RepoRoot "rust\hxd\Cargo.toml"

function Fail([string]$Message) {
    Write-Host "provision.ps1: ERROR: $Message" -ForegroundColor Red
    exit 1
}

if ($env:OS -ne "Windows_NT") {
    Fail "this script is Windows-only"
}
if (-not [Environment]::Is64BitOperatingSystem) {
    Fail "a 64-bit Windows host is required"
}
$arch = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
if ($arch -ne "AMD64") {
    Fail "only x86_64 Windows hosts are supported (found $arch); ARM64 guests are out of scope for v2.0"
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
    Fail "wsl.exe not found; install/update WSL2 first (wsl --update) and re-run"
}

function Invoke-WslChecked([string[]]$WslArgs) {
    & $wsl @WslArgs
    if ($LASTEXITCODE -ne 0) {
        throw ("wsl.exe {0} failed with exit code {1}" -f ($WslArgs -join " "), $LASTEXITCODE)
    }
}

function Get-WslDistro([string]$Name) {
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
        throw "wsl.exe --list --verbose failed with exit code $code"
    }
    foreach ($raw in $lines) {
        $line = ([string]$raw).Trim()
        if (-not $line) { continue }
        $line = $line -replace '^\*\s*', ''
        $tokens = @($line -split '\s+')
        if ($tokens.Count -lt 3) { continue }
        if ($tokens[-1] -notmatch '^\d+$') { continue }
        $version = [int]$tokens[-1]
        $state = $tokens[-2]
        $name = ($tokens[0..($tokens.Count - 3)]) -join " "
        if ($name -eq $Name) {
            return [pscustomobject]@{ Name = $name; State = $state; Version = $version }
        }
    }
    return $null
}

$existing = Get-WslDistro $Distro
if (-not $existing) {
    if (-not $RootfsTar) {
        Write-Host "Distro '$Distro' is not registered." -ForegroundColor Yellow
        Write-Host "Do one of the following first, then re-run this script:"
        Write-Host "  1) Download an approved Ubuntu 24.04 WSL rootfs tar and run:"
        Write-Host "       .\scripts\wsl\provision.ps1 -Distro $Distro -RootfsTar <rootfs.tar.gz>"
        Write-Host "  2) If your installed WSL supports --name, install the approved image as this distro:"
        Write-Host "       wsl.exe --install -d Ubuntu-24.04 --name $Distro --no-launch"
        exit 1
    }
    if (-not (Test-Path -LiteralPath $RootfsTar -PathType Leaf)) {
        Fail "rootfs tar not found: $RootfsTar"
    }
    $rootfsFull = (Resolve-Path -LiteralPath $RootfsTar).Path
    if (-not $InstallDir) {
        $InstallDir = Join-Path $env:LOCALAPPDATA "hx\wsl\$Distro"
    }
    $InstallDir = [System.IO.Path]::GetFullPath($InstallDir)
    if (Test-Path -LiteralPath $InstallDir) {
        $nonEmpty = Get-ChildItem -LiteralPath $InstallDir -Force | Select-Object -First 1
        if ($nonEmpty) {
            Fail "import directory already has files: $InstallDir (refusing to overwrite)"
        }
    }
    else {
        New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
    }
    Write-Host "Importing '$Distro' as WSL2 from $rootfsFull into $InstallDir ..."
    try {
        Invoke-WslChecked -WslArgs @("--import", $Distro, $InstallDir, $rootfsFull, "--version", "2")
    }
    catch {
        Fail $_.Exception.Message
    }
    $existing = Get-WslDistro $Distro
    if (-not $existing) {
        Fail "distro '$Distro' is still not registered after import"
    }
}
if ($existing.Version -ne 2) {
    Fail "distro '$Distro' is WSL version $($existing.Version); v2.0 requires WSL2. Convert it manually with: wsl.exe --set-version $Distro 2"
}

$hxdExe = Join-Path $RepoRoot "rust\hxd\target\$Target\release\hxd"
$escapeExe = $null
if (-not $SkipBuild) {
    $cargo = Get-Command cargo -ErrorAction SilentlyContinue
    if (-not $cargo) {
        Fail "cargo not found; install Rust and run: rustup target add $Target"
    }
    Write-Host "Building static Linux hxd ($Target, release) ..."
    & cargo build --manifest-path $Manifest --release --target $Target --bin hxd
    if ($LASTEXITCODE -ne 0) {
        Fail "cargo build failed; ensure the target is installed: rustup target add $Target"
    }
    Write-Host "Building escape-wsl test binary ($Target, release) ..."
    $jsonLines = @(& cargo test --manifest-path $Manifest --release --target $Target --no-run --features escape-suite-wsl --test escape_wsl --message-format=json-render-diagnostics)
    if ($LASTEXITCODE -ne 0) {
        Fail "building the escape-wsl test binary failed"
    }
    foreach ($line in $jsonLines) {
        if ($line -isnot [string]) { continue }
        try {
            $message = $line | ConvertFrom-Json
        }
        catch {
            continue
        }
        if ($message.reason -eq "compiler-artifact" -and $message.target.name -eq "escape_wsl" -and $message.executable) {
            $escapeExe = [string]$message.executable
        }
    }
    if (-not $escapeExe) {
        Fail "could not locate the escape_wsl executable in cargo output"
    }
}
else {
    $deps = Join-Path $RepoRoot "rust\hxd\target\$Target\release\deps"
    $escapeExe = Get-ChildItem -LiteralPath $deps -Filter "escape_wsl-*" -File -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -notlike "*.d" -and $_.Name -notlike "*.pdb" } |
        Sort-Object LastWriteTimeUtc -Descending |
        Select-Object -First 1 -ExpandProperty FullName
}
foreach ($artifact in @($hxdExe, $escapeExe)) {
    if ([string]::IsNullOrWhiteSpace($artifact) -or -not (Test-Path -LiteralPath $artifact -PathType Leaf)) {
        Fail "built artifact not found: $artifact (run without -SkipBuild)"
    }
}

$scriptDir = $PSScriptRoot
$distroScript = Join-Path $scriptDir "provision-distro.sh"
if (-not (Test-Path -LiteralPath $distroScript -PathType Leaf)) {
    Fail "missing $distroScript"
}

Write-Host "Starting '$Distro' as root and staging artifacts in /tmp/hx-provision ..."
try {
    Invoke-WslChecked -WslArgs @("-d", $Distro, "-u", "root", "--cd", "/", "--exec", "/bin/true")
    Invoke-WslChecked -WslArgs @("-d", $Distro, "-u", "root", "--cd", "/", "--exec", "/bin/mkdir", "-p", "/tmp/hx-provision")
}
catch {
    Fail $_.Exception.Message
}

$uncStaging = "\\wsl.localhost\$Distro\tmp\hx-provision"
try {
    Copy-Item -LiteralPath $hxdExe -Destination (Join-Path $uncStaging "hxd") -Force
    Copy-Item -LiteralPath $escapeExe -Destination (Join-Path $uncStaging "hxd-escape-wsl") -Force
    Copy-Item -LiteralPath $distroScript -Destination (Join-Path $uncStaging "provision-distro.sh") -Force
}
catch {
    Fail "could not copy artifacts through \\wsl.localhost\$Distro (is the distro running?): $($_.Exception.Message)"
}

$distroEnv = @(
    "/usr/bin/env", "-i",
    "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME=/root", "LANG=C.UTF-8"
)

Write-Host "Running prepare stage inside '$Distro' (this installs packages and creates user hx) ..."
try {
    Invoke-WslChecked -WslArgs @("-d", $Distro, "-u", "root", "--cd", "/", "--exec", "/usr/bin/sed", "-i", "s/\r$//", "/tmp/hx-provision/provision-distro.sh")
    Invoke-WslChecked -WslArgs (@("-d", $Distro, "-u", "root", "--cd", "/", "--exec") + $distroEnv + @(
            "/bin/bash", "/tmp/hx-provision/provision-distro.sh",
            "--stage", "prepare",
            "--hxd", "/tmp/hx-provision/hxd",
            "--escape-test", "/tmp/hx-provision/hxd-escape-wsl"
        ))
}
catch {
    Fail $_.Exception.Message
}

Write-Host "Restarting only the dedicated '$Distro' distro so /etc/wsl.conf takes effect ..."
try {
    Invoke-WslChecked -WslArgs @("--terminate", $Distro)
    Invoke-WslChecked -WslArgs @("-d", $Distro, "-u", "root", "--cd", "/", "--exec", "/bin/true")
}
catch {
    Fail $_.Exception.Message
}

Write-Host "Running finalize stage inside '$Distro' ..."
try {
    Invoke-WslChecked -WslArgs (@("-d", $Distro, "-u", "root", "--cd", "/", "--exec") + $distroEnv + @(
            "/bin/bash", "/tmp/hx-provision/provision-distro.sh",
            "--stage", "finalize"
        ))
    Invoke-WslChecked -WslArgs @("-d", $Distro, "-u", "root", "--cd", "/", "--exec", "/bin/rm", "-rf", "/tmp/hx-provision")
}
catch {
    Fail $_.Exception.Message
}

$hxEnv = "PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/home/hx LANG=C.UTF-8"
Write-Host ""
Write-Host "Provisioning complete for '$Distro'." -ForegroundColor Green
Write-Host "Verify as user hx:"
Write-Host "  wsl.exe -d $Distro -u hx --cd / --exec /usr/bin/env -i $hxEnv /usr/local/libexec/hx/hxd doctor --root /home/hx/work/escape-ws"
Write-Host "Run the WSL escape suite (release blocker; never skips):"
Write-Host "  wsl.exe -d $Distro -u hx --cd / --exec /usr/bin/env -i $hxEnv HXD_WSL_ESCAPE_ROOT=/home/hx/work/escape-ws HXD_WSL_ESCAPE_CANARY=must-never-appear /home/hx/work/hxd-escape-wsl --test-threads=1 --nocapture"
Write-Host "Then from the repo root:"
Write-Host "  uv run hx doctor --wsl --distro $Distro --workspace /home/hx/work/escape-ws"
Write-Host "  uv run hx run `"...`" --backend wsl --workspace /home/hx/work/<repo> --verify `"...`""
