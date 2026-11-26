<#
.SYNOPSIS
  AIDBM 备份 Agent —— Windows 安装 / 升级脚本

.DESCRIPTION
  与 Linux 侧的 systemd 托管等价：把 Agent 装成「开机自动启动的计划任务」，
  以 SYSTEM 身份运行，平台通过 8466 端口下发备份/恢复命令，目标机无需开 SSH。

  能力边界（如实说明）：
  - 命令执行、文件收发、分块续传、sha256 对账：Linux / Windows 一致；
  - 文件实时同步：Windows 无 inotify，平台自动降级为「指纹轮询」；
  - 块级 CDP、BMR 裸机镜像、应用整机快照：依赖 Linux 专有机制，
    Windows 上 Agent 会自报「不支持」，不会假装可用。

.PARAMETER PlatformUrl
  平台地址，例如 http://192.168.220.140:8080

.PARAMETER Token
  Agent 通道令牌（平台「Agent 管理」里该主机的令牌）

.PARAMETER Port
  Agent 监听端口，默认 8466

.PARAMETER AllowDirs
  文件操作白名单目录（分号分隔），例如 "D:\data;C:\backup"
  不填则只允许系统临时目录与 ProgramData —— 文件类操作会被拒，属最小权限默认。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File install_agent_windows.ps1 `
    -PlatformUrl http://192.168.220.140:8080 -Token abc123 -AllowDirs "D:\data"

.NOTES
  需以「管理员」身份运行（注册计划任务 + 防火墙放行）。
  重复执行即为升级（原子替换源码，能力随平台更新）。
#>
[CmdletBinding()]
param(
    # 支持两种用法：-PlatformUrl/-Token 显式传参，或由平台生成的一段脚本
    # 通过环境变量预置（用户整段粘贴即可，不用手改参数）。
    [string]$PlatformUrl = $env:AIDBM_PLATFORM_URL,
    [string]$Token = $env:AIDBM_TOKEN,
    [int]$Port = $(if ($env:AIDBM_AGENT_PORT) { [int]$env:AIDBM_AGENT_PORT } else { 8466 }),
    [string]$AllowDirs = $env:AIDBM_ALLOW_DIRS,
    [string]$InstallDir = "$env:ProgramData\aidbm-agent",
    [string]$PythonExe = "",
    [switch]$SkipFirewall
)

$ErrorActionPreference = "Stop"
$TaskName = "AIDBM Agent"

if (-not $PlatformUrl) { Write-Host "缺少 -PlatformUrl（平台地址）" -ForegroundColor Red; exit 1 }
if (-not $Token) { Write-Host "缺少 -Token（Agent 通道令牌）" -ForegroundColor Red; exit 1 }

function Write-Step($msg) { Write-Host "[AIDBM] $msg" -ForegroundColor Cyan }
function Fail($msg) { Write-Host "[AIDBM][错误] $msg" -ForegroundColor Red; exit 1 }

# ---------- 0. 管理员检查 ----------
$isAdmin = ([Security.Principal.WindowsPrincipal] `
    [Security.Principal.WindowsIdentity]::GetCurrent()
).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Fail "请以管理员身份运行 PowerShell（注册计划任务与放行防火墙需要）"
}

# ---------- 1. 定位 Python ----------
function Resolve-Python {
    param([string]$Hint)
    if ($Hint) {
        if (Test-Path $Hint) { return $Hint }
        Fail "指定的 Python 不存在: $Hint"
    }
    foreach ($cand in @("python.exe", "python3.exe")) {
        $c = Get-Command $cand -ErrorAction SilentlyContinue
        if ($c) { return $c.Source }
    }
    $py = Get-Command "py.exe" -ErrorAction SilentlyContinue
    if ($py) { return "$($py.Source)" }
    Fail ("未找到 Python 3。请先安装 Python 3.8+ 并勾选 Add to PATH；" +
          "或用 -PythonExe 指定 python.exe 绝对路径。")
}
$py = Resolve-Python -Hint $PythonExe
Write-Step "使用 Python: $py"

# py.exe 是启动器，需要 -3 才能拿到解释器；这里用它探测版本做校验
$verOut = & $py -c "import sys;print('%d.%d'%sys.version_info[:2])" 2>&1
if ($LASTEXITCODE -ne 0) { Fail "Python 不可用: $verOut" }
$verParts = ($verOut -split '\.')
if ([int]$verParts[0] -lt 3) { Fail "需要 Python 3.8+，当前 $verOut" }
Write-Step "Python 版本 $verOut"

# ---------- 2. 下载统一发布物（tar.gz，源码包） ----------
if (-not (Test-Path $InstallDir)) { New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null }
$tarball = Join-Path $env:TEMP ("aidbm-agent-{0}.tar.gz" -f (Get-Random))
$url = ($PlatformUrl.TrimEnd('/')) + "/api/agents/download?arch=any&mode=python"
Write-Step "下载 Agent 发布物: $url"
try {
    Invoke-WebRequest -Uri $url -OutFile $tarball -UseBasicParsing `
        -Headers @{ "X-AIDBM-Token" = $Token } -TimeoutSec 120
} catch {
    Fail "下载失败（检查平台地址、令牌、网络）: $($_.Exception.Message)"
}
$sha = (Get-FileHash -Path $tarball -Algorithm SHA256).Hash.ToLower()
Write-Step "包 SHA256: $sha"

# ---------- 3. 解包（用 Python 的 tarfile，避免依赖 tar.exe） ----------
Write-Step "解包到 $InstallDir"
& $py -c @"
import sys, tarfile, os
pkg, dest = sys.argv[1], sys.argv[2]
with tarfile.open(pkg, 'r:gz') as tf:
    for m in tf.getmembers():
        # 防目录穿越：只取纯文件名，平铺到安装目录
        if not m.isfile():
            continue
        name = os.path.basename(m.name)
        if not name:
            continue
        with tf.extractfile(m) as src, open(os.path.join(dest, name), 'wb') as out:
            out.write(src.read())
print('extracted:', ', '.join(sorted(os.listdir(dest))))
"@ $tarball $InstallDir
if ($LASTEXITCODE -ne 0) { Fail "解包失败" }

$agentPy = Join-Path $InstallDir "backup_agent.py"
if (-not (Test-Path $agentPy)) { Fail "解包后未找到 backup_agent.py" }

# ---------- 4. 生成启动脚本（避免 schtasks 引号地狱） ----------
$allowArg = ""
if ($AllowDirs) { $allowArg = ' --allow-dirs "' + $AllowDirs + '"' }
$cmdPath = Join-Path $InstallDir "run_agent.cmd"
$cmdBody = @"
@echo off
cd /d "$InstallDir"
"$py" -u backup_agent.py --token $Token --port $Port --bind 0.0.0.0$allowArg >> "$InstallDir\agent.out.log" 2>&1
"@
Set-Content -Path $cmdPath -Value $cmdBody -Encoding ASCII
Write-Step "启动脚本: $cmdPath"

# ---------- 5. 停旧任务并重新注册（升级即覆盖） ----------
schtasks /Query /TN $TaskName *> $null
if ($LASTEXITCODE -eq 0) {
    Write-Step "停止并删除旧任务"
    schtasks /End /TN $TaskName *> $null
    schtasks /Delete /TN $TaskName /F *> $null
}
Write-Step "注册开机自启计划任务（SYSTEM 身份）"
schtasks /Create /TN $TaskName /TR "`"$cmdPath`"" /SC ONSTART /RU "SYSTEM" /RL HIGHEST /F | Out-Null
if ($LASTEXITCODE -ne 0) { Fail "计划任务注册失败" }

# ---------- 6. 防火墙放行 ----------
if (-not $SkipFirewall) {
    $ruleName = "AIDBM Agent $Port"
    Get-NetFirewallRule -DisplayName $ruleName -ErrorAction SilentlyContinue |
        Remove-NetFirewallRule -ErrorAction SilentlyContinue
    try {
        New-NetFirewallRule -DisplayName $ruleName -Direction Inbound `
            -LocalPort $Port -Protocol TCP -Action Allow -Profile Any | Out-Null
        Write-Step "防火墙已放行 TCP $Port"
    } catch {
        Write-Host "[AIDBM][警告] 防火墙放行失败（需手工放行 TCP $Port）: $($_.Exception.Message)" -ForegroundColor Yellow
    }
}

# ---------- 7. 启动并探活 ----------
Write-Step "启动 Agent"
schtasks /Run /TN $TaskName | Out-Null
$ok = $false
for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Seconds 2
    try {
        $r = Invoke-RestMethod -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 5 `
            -Headers @{ "X-AIDBM-Token" = $Token }
        if ($r.version) {
            $ok = $true
            Write-Step ("Agent 已就绪：version={0} os={1} arch={2}" -f $r.version, $r.os, $r.arch)
            break
        }
    } catch {
        # 还在启动，继续等
    }
}

if (-not $ok) {
    Write-Host ("[AIDBM][错误] 探活失败。查看日志: {0}\agent.out.log" -f $InstallDir) -ForegroundColor Red
    Write-Host "常见原因：端口被占用、Python 缺少依赖、令牌无效。" -ForegroundColor Yellow
    exit 1
}

Write-Host ""
Write-Host "安装完成。后续操作：" -ForegroundColor Green
Write-Host "  查看状态  : schtasks /Query /TN `"$TaskName`" /V /FO LIST"
Write-Host "  停止      : schtasks /End /TN `"$TaskName`""
Write-Host "  启动      : schtasks /Run /TN `"$TaskName`""
Write-Host "  升级      : 重新执行本脚本（覆盖源码并重启任务）"
Write-Host "  卸载      : schtasks /Delete /TN `"$TaskName`" /F; Remove-Item -Recurse -Force `"$InstallDir`""
Write-Host ""
Write-Host "能力提示：Windows 上文件实时同步自动降级为指纹轮询；块级 CDP/BMR/应用快照仅支持 Linux（Agent 会如实自报不支持）。" -ForegroundColor Yellow
