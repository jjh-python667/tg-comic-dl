#requires -Version 5.1
[CmdletBinding()]
param(
    [switch]$SkipTdl,
    [string]$Python
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot
$venv = Join-Path $root '.venv'
$venvPython = Join-Path $venv 'Scripts\python.exe'
$requirements = Join-Path $root 'requirements.txt'

if (Test-Path -LiteralPath $venv) {
    Write-Host 'Keeping the existing .venv unchanged.'
    if (-not (Test-Path -LiteralPath $venvPython -PathType Leaf)) {
        throw 'Existing .venv has no Scripts\python.exe. Check it or use a clean checkout.'
    }
} else {
    $pythonArgs = @()
    if (-not $Python) {
        if (Get-Command py.exe -ErrorAction SilentlyContinue) {
            $Python = 'py.exe'
            $pythonArgs = @('-3')
        } else {
            $Python = 'python.exe'
        }
    }
    & $Python @pythonArgs -c 'import sys; sys.exit(sys.version_info < (3,9))'
    if ($LASTEXITCODE) { throw 'Install Python 3.9+ or pass -Python with the path to python.exe.' }
    & $Python @pythonArgs -m venv $venv
    if ($LASTEXITCODE) { throw 'Could not create .venv. Check Python venv support and write access.' }
    & $venvPython -m pip install --disable-pip-version-check -r $requirements
    if ($LASTEXITCODE) { throw 'Installation failed. Retry from the repository: .\.venv\Scripts\python.exe -m pip install -r requirements.txt' }
}

& $venvPython -B -c 'import PIL, telethon, socks, img2pdf, pikepdf'
if ($LASTEXITCODE) { throw 'Check .venv dependencies. To repair manually: .\.venv\Scripts\python.exe -m pip install -r requirements.txt' }

$bin = Join-Path $root 'bin'
$target = Join-Path $bin 'tdl.exe'
if (Test-Path -LiteralPath $target -PathType Leaf) {
    Write-Host 'Keeping the existing bin\tdl.exe unchanged.'
} elseif (-not $SkipTdl) {
    # Pinned official release and SHA-256 digests. No unverified downloads or in-place upgrades.
    $version = 'v0.20.4'
    $digests = @{
        '64bit' = '3f219779c07a4be628c34491b9910c18a3b0a0ca0b0aa4f283bb83ab33b007c8'
        '32bit' = '4f30161847a0cb25b412abd4f1f2dd90f89b7324a71cde7b0d5ad5b7f3539b20'
        'arm64' = '70d933fb511ffc96f22ee0f896e64e2d1921ba108c527fdf5f4a82c66c4b8ec7'
    }
    $cpu = $env:PROCESSOR_ARCHITEW6432
    if (-not $cpu) { $cpu = $env:PROCESSOR_ARCHITECTURE }
    $arch = switch ($cpu) {
        'AMD64' { '64bit' }
        'x86'   { '32bit' }
        'ARM64' { 'arm64' }
        default { throw 'Unsupported Windows architecture. Use -SkipTdl for the local demo.' }
    }
    $url = "https://github.com/iyear/tdl/releases/download/$version/tdl_Windows_$arch.zip"
    [IO.Directory]::CreateDirectory($bin) | Out-Null
    $temp = Join-Path $bin ([IO.Path]::GetRandomFileName())
    [IO.Directory]::CreateDirectory($temp) | Out-Null
    $zip = Join-Path $temp 'tdl.zip'
    try {
        Write-Host "Downloading $url"
        [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
        Invoke-WebRequest -Uri $url -UseBasicParsing -OutFile $zip -TimeoutSec 180
        if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $digests[$arch]) {
            throw 'tdl SHA-256 mismatch. No executable was installed.'
        }
        Expand-Archive -LiteralPath $zip -DestinationPath $temp
        [IO.File]::Move((Join-Path $temp 'tdl.exe'), $target)
        Write-Host "Installed tdl $version ($arch), SHA-256 verified."
    } finally {
        if ([IO.Path]::GetDirectoryName([IO.Path]::GetFullPath($temp)) -eq $bin) {
            Remove-Item -LiteralPath $temp -Recurse -Force
        }
    }
}
Write-Host 'Ready. From the repository run .\.venv\Scripts\python.exe -m src.server'
