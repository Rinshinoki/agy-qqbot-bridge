#Requires -Version 7.0
<#
.SYNOPSIS
    One-click installer and workspace model configurator for agy-qqbot-bridge.
.DESCRIPTION
    Checks Python and Antigravity CLI availability, deploys the plugin into
    ~/.gemini/config/plugins/agy-qqbot-bridge, installs Python dependencies,
    and optionally writes .agy-qqbot.json into a chosen QQ workspace to pin
    its default model and thinking level independently of other workspaces.
.EXAMPLE
    pwsh -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1
.EXAMPLE
    pwsh -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup.ps1 -Workspace "D:\MyQQWorkspace" -Model "gemini-4-hydrogen-low"
#>
[CmdletBinding()]
param(
    [string]$Workspace = '',
    [string]$Model = 'gemini-4-hydrogen-low',
    [switch]$SkipPipInstall,
    [switch]$NonInteractive
)

$ErrorActionPreference = 'Stop'

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$deployScript = Join-Path $PSScriptRoot 'deploy.ps1'

Write-Host '============================================================' -ForegroundColor Cyan
Write-Host '  Antigravity x QQ Bot Bridge (agy-qqbot-bridge) 一键配置' -ForegroundColor Cyan
Write-Host '============================================================' -ForegroundColor Cyan

# 1. Check Python >= 3.10
$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    throw '未找到 python 命令，请先安装 Python 3.10+ 并加入系统 PATH。'
}
$pyVerText = & python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')"
Write-Host "[1/4] 检测到 Python $pyVerText" -ForegroundColor Green

# 2. Check agentapi availability
$agentapiCmd = Get-Command agentapi -ErrorAction SilentlyContinue
$defaultAgentapi = Join-Path $env:USERPROFILE '.gemini\antigravity\bin\agentapi.bat'
if ($agentapiCmd) {
    Write-Host "[2/4] 检测到 agentapi: $($agentapiCmd.Source)" -ForegroundColor Green
} elseif (Test-Path $defaultAgentapi) {
    Write-Host "[2/4] 检测到 agentapi: $defaultAgentapi" -ForegroundColor Green
} else {
    Write-Warning '[2/4] 未检测到 agentapi，请确认已安装 Antigravity 桌面端并至少启动过一次。'
}

# 3. Deploy plugin and install Python dependencies
Write-Host '[3/4] 正在部署插件并安装依赖...' -ForegroundColor Yellow
$deployParams = @{
    SourceDir = $repoRoot
}
if ($SkipPipInstall) {
    $deployParams['SkipPipInstall'] = $true
}
& $deployScript @deployParams

# 4. Optionally initialize workspace-scoped .agy-qqbot.json
$targetWorkspace = $Workspace.Trim()
$targetModel = if ($Model.Trim()) { $Model.Trim() } else { 'gemini-4-hydrogen-low' }

if (-not $NonInteractive -and -not $targetWorkspace) {
    Write-Host ''
    Write-Host '[4/4] 可选：为 QQ 专属工作区写入独立模型锁定配置 (.agy-qqbot.json)' -ForegroundColor Yellow
    Write-Host '      初始默认模型：gemini-4-hydrogen-low（Flash / Hydrogen 低思考强度，免费与付费账号均可用）'
    Write-Host '      仅影响该 QQ 工作区的新建会话，与其他 Antigravity 工作区互不干扰。'
    $inputWs = Read-Host '请输入要绑定的 QQ 工作区目录路径（直接回车跳过，稍后在插件设置中绑定即可）'
    if ($inputWs) {
        $targetWorkspace = $inputWs.Trim().Trim('"')
    }
    if ($targetWorkspace) {
        $inputModel = Read-Host "请输入该工作区锁定模型 ID（直接回车使用默认 $targetModel）"
        if ($inputModel -and $inputModel.Trim()) {
            $targetModel = $inputModel.Trim()
        }
    }
}

if ($targetWorkspace) {
    if (-not (Test-Path $targetWorkspace)) {
        New-Item -ItemType Directory -Path $targetWorkspace -Force | Out-Null
    }
    $cfgPath = Join-Path $targetWorkspace '.agy-qqbot.json'
    $cfgJson = (@{ model = $targetModel } | ConvertTo-Json -Depth 2) + "`n"
    [System.IO.File]::WriteAllText($cfgPath, $cfgJson, (New-Object System.Text.UTF8Encoding $false))
    Write-Host "[4/4] 已写入工作区独立模型锁定文件：$cfgPath (model=$targetModel)" -ForegroundColor Green
} else {
    Write-Host "[4/4] 已跳过 .agy-qqbot.json 生成（插件全局初始默认模型为 gemini-4-hydrogen-low）" -ForegroundColor Gray
}

Write-Host ''
Write-Host '============================================================' -ForegroundColor Green
Write-Host '  安装完成！接下来只需 3 步即可在 QQ 中使用：' -ForegroundColor Green
Write-Host '============================================================' -ForegroundColor Green
Write-Host '1. 在 QQ 开放平台 (https://q.qq.com) 获取机器人的 AppID 与 AppSecret，'
Write-Host '   并在「开发设置 -> IP 白名单」清空所有 IP（允许动态 IP 直连）。'
Write-Host '2. 打开 Antigravity -> Plugins -> 已安装 -> 启用「QQ 机器人桥接」，'
Write-Host '   填入 AppID、AppSecret、Default Workspace（allowed_openids 首次保持 none）。'
Write-Host '3. 在 QQ 给机器人发「你好」，从侧边栏复制你的 openid 填回 allowed_openids 并保存；'
Write-Host '   之后发 /status 检查模型锁定状态，发 /model 可随时按当前工作区切换模型。'
