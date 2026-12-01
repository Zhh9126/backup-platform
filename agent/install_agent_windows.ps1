<#
.SYNOPSIS
  AIDBM 备份 Agent —— Windows 安装 / 升级脚本（二进制版，目标机零 Python）

.DESCRIPTION
  与 Linux 侧的 systemd 托管等价：把 Agent 装成「开机自动启动的计划任务」，
  以 SYSTEM 身份运行，平台通过 8466 端口下发备份/恢复命令，目标机无需开 SSH。

  2026-12-01 起为**二进制下发**：从平台下载 Agent 发布物（PyInstaller 单文件 exe，
  或便携包 zip：embeddable Python + 编译字节码——两种形态都**目标机不需要安装
  Python、也不落任何源码**）；重复执行本脚本即为升级。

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
  文件操作白名单目录（逗号分隔），例如 "D:\data,C:\backup"
  不填则只允许系统临时目录与 ProgramData —— 文件类操作会被拒，属最小权限默认。

.PARAMETER Arch
  x86_64 / aarch64；留空按本机架构自动匹配。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File install_agent_windows.ps1 `
    -PlatformUrl http://192.168.220.140:8080 -Token abc123 -AllowDirs "D:\data"

.NOTES
  需以「管理员」身份运行（注册计划任务 + 防火墙放行）。
  平台侧需已预置 dist/agents/windows-<arch>/aidbm-agent.exe（见 scripts/build_agent.py）。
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
    [string]$Arch = "",
    [string]$ExpectedSha = "",
    # 本地发布物路径（平台「远程安装」经 SFTP 推到目标机后传入，免再下载）。
    # 支持 exe 单文件与便携包 zip（embeddable Python + 编译字节码）两种形态。
    [string]$PackagePath = "",
    [switch]$SkipFirewall
)

$ErrorActionPreference = "Stop"
$TaskName = "AIDBM Agent"

# 平台经 SSH 读脚本输出：统一为 UTF-8，避免中文系统 GBK 控制台把诊断消息变乱码
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }

if (-not $PlatformUrl) { Write-Host "缺少 -PlatformUrl（平台地址）" -ForegroundColor Red; exit 1 }
if (-not $Token) { Write-Host "缺少 -Token（Agent 通道令牌）" -ForegroundColor Red; exit 1 }

function Write-Step($msg) { Write-Host "[AIDBM] $msg" -ForegroundColor Cyan }
function Fail($msg) { Write-Host "[AIDBM][错误] $msg" -ForegroundColor Red; exit 1 }

# native 命令（schtasks）安全封装：PowerShell 5.1 在 $ErrorActionPreference=Stop 时，
# 会把 native 命令写到 stderr 的内容转成「终止性错误」——首次安装时计划任务尚不存在，
# schtasks /Query 报「系统找不到指定的文件」就曾把整个脚本 rc=1 打断（2026-12-01 真机踩坑）。
# 这里临时降级 EAP、stderr 并入变量消化，返回真实退出码；输出文本存 $script:__stOut 供诊断。
function Invoke-Schtasks {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $script:__stOut = (& schtasks.exe @args 2>&1 | ForEach-Object { "$_" }) -join " "
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $prev
    }
}

# ---------- 0. 管理员检查 ----------
$isAdmin = ([Security.Principal.WindowsPrincipal] `
    [Security.Principal.WindowsIdentity]::GetCurrent()
).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { Fail "请以管理员身份运行 PowerShell（注册计划任务需要）" }
Write-Step "管理员权限 OK"

# ---------- 1. 架构匹配 ----------
$procArch = ($env:PROCESSOR_ARCHITECTURE + "").ToUpper()
if ($procArch -eq "AMD64") { $detected = "x86_64" }
elseif ($procArch -eq "ARM64") { $detected = "aarch64" }
elseif ($procArch -eq "X86") { Fail "不支持 32 位 Windows（仅 x86_64 / aarch64）" }
else { $detected = "" }
if (-not $Arch) { $Arch = $detected }
if (-not $Arch) { Fail "无法识别本机架构（PROCESSOR_ARCHITECTURE=$procArch），请用 -Arch 指定" }
Write-Step "本机架构: $Arch"

# ---------- 2. 获取发布物（本地包优先，其次平台下载） ----------
if (-not (Test-Path $InstallDir)) { New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null }
# 临时包固定 .zip 扩展名：Expand-Archive（PS5.1）按扩展名识别格式，.pkg/.bin 会被拒
$pkgTmp = Join-Path $env:TEMP ("aidbm-agent-pkg-{0}.zip" -f (Get-Random))
if ($PackagePath -and (Test-Path $PackagePath)) {
    Write-Step "使用本地发布物: $PackagePath"
    Copy-Item -Path $PackagePath -Destination $pkgTmp -Force
} else {
    if (-not $PlatformUrl) { Fail "缺少 -PlatformUrl（平台地址），且未提供 -PackagePath 本地发布物" }
    $url = ($PlatformUrl.TrimEnd('/')) + "/api/v1/agents/download?os=windows&arch=" + $Arch + "&token=" + $Token
    Write-Step "下载 Agent 发布物: $url"
    try {
        $resp = Invoke-WebRequest -Uri $url -OutFile $pkgTmp -UseBasicParsing `
            -Headers @{ "X-Aidbm-Agent-Token" = $Token } -TimeoutSec 300 -PassThru
    } catch {
        Fail ("下载失败（检查平台地址、令牌、网络；以及平台是否已预置 windows-$Arch 包）: " +
              $_.Exception.Message)
    }
}
if (-not (Test-Path $pkgTmp) -or (Get-Item $pkgTmp).Length -lt 100000) {
    Fail "获取的发布物过小，疑似失败或被拦截"
}
$sha = (Get-FileHash -Path $pkgTmp -Algorithm SHA256).Hash.ToLower()
Write-Step "发布物 SHA256: $sha"

# 嗅探形态：MZ = PyInstaller 单文件 exe；PK = 便携包 zip（embeddable Python + 字节码）
$fs = [System.IO.File]::OpenRead($pkgTmp)
$magic = New-Object byte[] 2
$null = $fs.Read($magic, 0, 2); $fs.Close()
$IsBundle = ($magic[0] -eq 0x50 -and $magic[1] -eq 0x4B)   # "PK"

$want = $ExpectedSha
if (-not $want -and $resp -and $resp.Headers) {
    try { $want = ($resp.Headers["X-Artifact-SHA256"] | Select-Object -First 1) } catch { $want = "" }
}
if ($want -and ($want.ToLower() -ne $sha)) {
    Remove-Item $pkgTmp -Force -ErrorAction SilentlyContinue
    Fail "SHA256 校验不通过（期望 $want，实际 $sha）"
}
if (-not $want) {
    Write-Host "[AIDBM][警告] 平台未返回 X-Artifact-SHA256，已跳过完整性校验（建议升级平台）" -ForegroundColor Yellow
}

# ---------- 3. 停旧任务与进程 ----------
# 首次安装任务不存在 → Query rc 非 0 是预期，不是错误
if ((Invoke-Schtasks /Query /TN $TaskName) -eq 0) {
    Write-Step "停止并删除旧任务"
    $null = Invoke-Schtasks /End /TN $TaskName
    $null = Invoke-Schtasks /Delete /TN $TaskName /F
}
Get-Process aidbm-agent -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
Start-Sleep -Milliseconds 500

# ---------- 4. 安装发布物（exe 直接落位；便携包解压展开） ----------
if ($IsBundle) {
    Write-Step "发布物为便携包（embeddable Python + 编译字节码，目标机零安装零源码）"
    $stageDir = Join-Path $env:TEMP ("aidbm-agent-unpack-{0}" -f (Get-Random))
    try {
        Expand-Archive -Path $pkgTmp -DestinationPath $stageDir -Force
        Copy-Item -Path (Join-Path $stageDir '*') -Destination $InstallDir -Recurse -Force
        Remove-Item $stageDir -Recurse -Force -ErrorAction SilentlyContinue
    } catch {
        Fail ("便携包展开失败（发布物可能被杀毒软件拦截或磁盘空间不足）: " +
              $_.Exception.Message)
    }
    $exePath = Join-Path $InstallDir "python.exe"
    $exeArgs = "agent.pyc"
    if (-not (Test-Path $exePath)) { Fail "便携包内缺 python.exe（发布物不完整或被拦截）" }
    if (-not (Test-Path (Join-Path $InstallDir "agent.pyc"))) { Fail "便携包内缺 agent.pyc（发布物不完整）" }
} else {
    $exePath = Join-Path $InstallDir "aidbm-agent.exe"
    $exeNew = "$exePath.new"
    Copy-Item -Path $pkgTmp -Destination $exeNew -Force
    Move-Item -Path $exeNew -Destination $exePath -Force
    $exeArgs = ""
}
Remove-Item $pkgTmp -Force -ErrorAction SilentlyContinue
Write-Step ("已安装: {0}（形态: {1}）" -f $exePath, $(if ($IsBundle) { "portable-bundle" } else { "exe-onefile" }))

# ---------- 5. 生成启动脚本（避免 schtasks 引号地狱） ----------
$allowArg = ""
if ($AllowDirs) { $allowArg = ' --allow-dirs "' + $AllowDirs + '"' }
$cmdPath = Join-Path $InstallDir "run_agent.cmd"
$exeQuoted = '"' + $exePath + '"'
if ($exeArgs) { $exeQuoted = $exeQuoted + ' ' + $exeArgs }
$cmdBody = @"
@echo off
cd /d "$InstallDir"
set AIDBM_AGENT_TOKEN=$Token
set AIDBM_PLATFORM_URL=$($PlatformUrl.TrimEnd('/'))
set AIDBM_AGENT_SELFUPDATE=0
set PYTHONIOENCODING=utf-8
$exeQuoted --port $Port --bind 0.0.0.0 --token "$Token"$allowArg >> "$InstallDir\agent.out.log" 2>&1
"@
Set-Content -Path $cmdPath -Value $cmdBody -Encoding ASCII
Write-Step "启动脚本: $cmdPath"

# ---------- 6. 注册开机自启（SYSTEM 身份） ----------
Write-Step "注册开机自启计划任务（SYSTEM 身份）"
$createRc = Invoke-Schtasks /Create /TN $TaskName /TR "`"$cmdPath`"" /SC ONSTART /RU "SYSTEM" /RL HIGHEST /F
if ($createRc -ne 0) {
    Fail ("计划任务注册失败（schtasks rc={0}）：{1}。常见原因：组策略禁用 schtasks、账号非管理员、任务名被安全软件拦截" -f $createRc, $script:__stOut)
}

# ---------- 7. 防火墙放行 ----------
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

# ---------- 8. 启动并探活 ----------
Write-Step "启动 Agent"
$runRc = Invoke-Schtasks /Run /TN $TaskName
if ($runRc -ne 0) {
    Fail ("计划任务启动失败（schtasks rc={0}）：{1}" -f $runRc, $script:__stOut)
}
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
    Write-Host "常见原因：端口被占用、杀软拦截未签名可执行文件、令牌无效。" -ForegroundColor Yellow
    # 把 Agent 日志尾部直接吐出来（平台远程安装时可直接读到真实失败原因）
    $logPath = Join-Path $InstallDir "agent.out.log"
    if (Test-Path $logPath) {
        Write-Host "----- agent.out.log 尾部 -----" -ForegroundColor DarkGray
        Get-Content $logPath -Tail 30 -ErrorAction SilentlyContinue | ForEach-Object { Write-Host $_ }
    } else {
        Write-Host "agent.out.log 不存在 —— 计划任务可能没有真正拉起 run_agent.cmd" -ForegroundColor Yellow
        $null = Invoke-Schtasks /Query /TN $TaskName /V /FO LIST
        Write-Host $script:__stOut
    }
    exit 1
}

Write-Host ""
Write-Host "安装完成（二进制版，目标机无需 Python）。后续操作：" -ForegroundColor Green
Write-Host "  查看状态  : schtasks /Query /TN `"$TaskName`" /V /FO LIST"
Write-Host "  停止      : schtasks /End /TN `"$TaskName`""
Write-Host "  启动      : schtasks /Run /TN `"$TaskName`""
Write-Host "  升级      : 重新执行本脚本（原子替换 exe 并重启任务）"
Write-Host "  卸载      : schtasks /Delete /TN `"$TaskName`" /F; Remove-Item -Recurse -Force `"$InstallDir`""
Write-Host ""
Write-Host "能力提示：Windows 上文件实时同步自动降级为指纹轮询；块级 CDP/BMR/应用快照仅支持 Linux（Agent 会如实自报不支持）。" -ForegroundColor Yellow
