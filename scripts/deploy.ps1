#Requires -Version 7.0
[CmdletBinding()]
param(
    [string]$SourceDir = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path,
    [string]$PluginName = 'agy-qqbot-bridge',
    [switch]$SkipPipInstall
)

$ErrorActionPreference = 'Stop'

$pluginsRoot = Join-Path $env:USERPROFILE '.gemini\config\plugins'
$targetDir = Join-Path $pluginsRoot $PluginName

if (-not (Test-Path $SourceDir)) {
    throw "Source directory not found: $SourceDir"
}

if (-not (Test-Path $pluginsRoot)) {
    New-Item -ItemType Directory -Path $pluginsRoot -Force | Out-Null
}

Write-Host "[deploy] Syncing '$SourceDir' -> '$targetDir'"

if (-not (Test-Path $targetDir)) {
    New-Item -ItemType Directory -Path $targetDir -Force | Out-Null
}

$excludeDirs = @('tests', '__pycache__', '.pytest_cache', '.git', 'scripts', 'docs')
$excludeFiles = @('*.pyc', '*.pyo', 'HANDOFF.md', 'README.md', 'LICENSE', '.gitignore')

$robocopyArgs = @(
    $SourceDir,
    $targetDir,
    '/MIR',
    '/NFL',
    '/NDL',
    '/NJH',
    '/NJS',
    '/NP',
    '/XD'
) + $excludeDirs + @('/XF') + $excludeFiles

& robocopy @robocopyArgs | Out-Null
if ($LASTEXITCODE -gt 7) {
    throw "robocopy failed with exit code $LASTEXITCODE"
}

$reqFile = Join-Path $targetDir 'sidecars\qq-bridge\requirements.txt'
if (-not $SkipPipInstall -and (Test-Path $reqFile)) {
    Write-Host "[deploy] Installing Python dependencies from $reqFile"
    & python -m pip install --disable-pip-version-check -r $reqFile
    if ($LASTEXITCODE -ne 0) {
        throw "pip install failed with exit code $LASTEXITCODE"
    }
}

$manifest = Join-Path $targetDir 'plugin.json'
if (-not (Test-Path $manifest)) {
    throw "Verification failed: plugin.json missing at $manifest"
}

Write-Host "[deploy] Success! Deployed plugin to: $targetDir"
Write-Host "[deploy] Next: Open Antigravity Plugins settings for '$PluginName' to enter AppID/AppSecret and enable the plugin."
