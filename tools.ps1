param([string]$Action = "install")
# AgentHub Windows 安装 / 更新 / 登录 / 卸载脚本
$ErrorActionPreference = "Stop"
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch {}

$Src  = Join-Path $PSScriptRoot "app"
$Dst  = Join-Path $env:USERPROFILE "AgentHub"
$Data = Join-Path $Dst "data"
$TaskName = "AgentHub"

function Say($msg, $color = "Gray") { Write-Host $msg -ForegroundColor $color }
function Step($msg) { Write-Host ""; Write-Host "== $msg" -ForegroundColor Cyan }

function Refresh-Path {
    $m = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $u = [Environment]::GetEnvironmentVariable("Path", "User")
    $env:Path = "$m;$u;$env:USERPROFILE\.local\bin;$env:APPDATA\npm"
}

function Has($name) { return [bool](Get-Command $name -ErrorAction SilentlyContinue) }

function Winget-Install($id, $extra = @()) {
    if (-not (Has "winget")) { throw "这台电脑没有 winget，请手动安装 $id 后再运行。" }
    Say "正在用 winget 安装 $id ..."
    $wargs = @("install", "-e", "--id", $id, "--accept-package-agreements", "--accept-source-agreements") + $extra
    & winget @wargs | Out-Host
    Refresh-Path
}

function Find-Python {
    $cands = @()
    try { $p = & py -3 -c "import sys;print(sys.executable)" 2>$null; if ($p) { $cands += $p.Trim() } } catch {}
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source -notlike "*WindowsApps*") { $cands += $cmd.Source }
    $cands += Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | ForEach-Object FullName
    $cands += Get-ChildItem "$env:ProgramFiles\Python3*\python.exe" -ErrorAction SilentlyContinue | ForEach-Object FullName
    foreach ($c in $cands) {
        if ($c -and (Test-Path $c)) {
            try {
                $ok = & $c -c "import sys;print(sys.version_info>=(3,8))" 2>$null
                if ($ok -and $ok.Trim() -eq "True") { return $c }
            } catch {}
        }
    }
    return $null
}

function Get-Port {
    $cfg = Join-Path $Data "config.json"
    if (Test-Path $cfg) { try { return (Get-Content $cfg -Raw -Encoding UTF8 | ConvertFrom-Json).port } catch {} }
    return 8790
}

function Stop-Server {
    try { Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue } catch {}
    Get-CimInstance Win32_Process -Filter "Name like 'python%'" -ErrorAction SilentlyContinue |
        Where-Object { $_.CommandLine -like "*AgentHub*server.py*" } |
        ForEach-Object { try { Invoke-CimMethod -InputObject $_ -MethodName Terminate | Out-Null } catch {} }
    Start-Sleep -Seconds 1
}

function Show-Url {
    $cfg = Join-Path $Data "config.json"
    if (-not (Test-Path $cfg)) { Say "还没有配置文件，服务可能还没启动过。" "Yellow"; return }
    $c = Get-Content $cfg -Raw -Encoding UTF8 | ConvertFrom-Json
    $ip = $null
    $ts = Join-Path $env:ProgramFiles "Tailscale\tailscale.exe"
    if (Test-Path $ts) { try { $ip = (& $ts ip -4 2>$null | Select-Object -First 1).Trim() } catch {} }
    $hostName = $env:COMPUTERNAME.ToLower()
    Write-Host ""
    Say "========== 在手机上打开（手机要连着 Tailscale） ==========" "Green"
    if ($ip) { Say ("  http://{0}:{1}/#k={2}" -f $ip, $c.port, $c.token) "White" }
    Say ("  http://{0}:{1}/#k={2}" -f $hostName, $c.port, $c.token) "White"
    Say ("  口令：{0}" -f $c.token) "White"
    Say "  打开后在 Safari 里点 分享 → 添加到主屏幕，就像一个 App。" "Gray"
    Say "==========================================================" "Green"
}

function Install-All([bool]$WithTools) {
    if (-not (Test-Path $Src)) { throw "找不到 app 文件夹。请先把压缩包完整解压，再双击里面的 .bat。" }
    Refresh-Path

    Step "1/6 检查 Python"
    $py = Find-Python
    if (-not $py) {
        if (-not $WithTools) { throw "没找到 Python 3。请运行「安装.bat」。" }
        Winget-Install "Python.Python.3.12" @("--scope", "user")
        $py = Find-Python
        if (-not $py) { throw "Python 装好了但没找到，重启电脑后再运行一次「安装.bat」。" }
    }
    $pyw = Join-Path (Split-Path $py) "pythonw.exe"
    if (-not (Test-Path $pyw)) { $pyw = $py }
    Say "Python: $py" "Green"

    if ($WithTools) {
        Step "2/6 检查 Git（Claude Code 在 Windows 上要用到 Git Bash）"
        if (Has "git") { Say "已安装" "Green" } else { Winget-Install "Git.Git" }

        Step "3/6 检查 Claude Code"
        if ((Has "claude") -or (Test-Path "$env:USERPROFILE\.local\bin\claude.exe")) { Say "已安装" "Green" }
        else {
            Say "正在用官方脚本安装 Claude Code ..."
            & powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://claude.ai/install.ps1 | iex" | Out-Host
            Refresh-Path
        }

        Step "4/6 检查 Node.js 和 Codex"
        if (-not (Has "node")) { Winget-Install "OpenJS.NodeJS.LTS" }
        if (Has "codex") { Say "Codex 已安装" "Green" }
        elseif (Has "npm") {
            Say "正在安装 Codex（npm install -g @openai/codex）..."
            & npm install -g @openai/codex | Out-Host
            Refresh-Path
        } else { Say "没找到 npm，跳过 Codex。装好 Node.js 后再运行一次「安装.bat」。" "Yellow" }
    } else {
        Step "2-4/6 更新模式：跳过安装命令行工具"
    }

    Step "5/6 复制程序并设置开机自启"
    Stop-Server
    New-Item -ItemType Directory -Force -Path $Dst | Out-Null
    Copy-Item -Path (Join-Path $Src "*") -Destination $Dst -Recurse -Force
    $action   = New-ScheduledTaskAction -Execute $pyw -Argument ('"' + (Join-Path $Dst "server.py") + '"') -WorkingDirectory $Dst
    $trigger  = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
                -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -RunLevel Limited -Force | Out-Null
    Start-ScheduledTask -TaskName $TaskName
    Say "已设置：登录 Windows 后自动在后台运行，崩溃后 1 分钟内自动重启。" "Green"

    $port = $null
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Seconds 1
        $port = Get-Port
        try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:$port/" | Out-Null; break } catch { $port = $null }
    }
    if (-not $port) { Say "服务好像没起来，日志在 $Data\agenthub.log" "Red" } else { Say "服务已在端口 $port 运行。" "Green" }

    Step "6/6 防火墙：只允许 Tailscale 里的设备连进来"
    $port = Get-Port
    $rule = Get-NetFirewallRule -DisplayName "AgentHub" -ErrorAction SilentlyContinue
    if ($rule) { Say "防火墙规则已存在" "Green" }
    else {
        Say "需要管理员权限添加防火墙规则，请在弹出的窗口里点「是」。" "Yellow"
        $cmd = "New-NetFirewallRule -DisplayName AgentHub -Direction Inbound -Action Allow -Protocol TCP -LocalPort $port -RemoteAddress 100.64.0.0/10 -Profile Any"
        try { Start-Process powershell -Verb RunAs -Wait -ArgumentList "-NoProfile", "-Command", $cmd; Say "已添加" "Green" }
        catch { Say "没能添加防火墙规则（可能点了「否」）。手机可能连不上，可以再运行一次。" "Red" }
    }

    Show-Url
    if ($WithTools) {
        Write-Host ""
        Say "最后一步：双击「登录账号.bat」，分别登录 Claude（Pro）和 ChatGPT（Plus）。只需要做一次。" "Yellow"
    }
}

switch ($Action) {
    "install"   { Install-All $true }
    "update"    { Install-All $false }
    "url"       { Show-Url }
    "login" {
        Refresh-Path
        Say "会打开两个窗口："
        Say "  1) Claude Code：第一次打开会让你选主题、然后登录，选用 Claude 账号（Pro）登录。登录完输入 /exit 退出。"
        Say "  2) Codex：会打开浏览器，用 ChatGPT 账号（Plus）登录。"
        $proj = Join-Path $env:USERPROFILE "AgentProjects"
        $cfgf = Join-Path $Data "config.json"
        if (Test-Path $cfgf) { try { $pr = (Get-Content $cfgf -Raw -Encoding UTF8 | ConvertFrom-Json).projects_root; if ($pr) { $proj = $pr } } catch {} }
        New-Item -ItemType Directory -Force -Path $proj | Out-Null
        Start-Process cmd -ArgumentList "/k", "cd /d `"$proj`" && claude" | Out-Null
        Start-Process cmd -ArgumentList "/k", "codex login" | Out-Null
        Say "两边都登录好以后，在手机上 设置 → 重新检测 Claude / Codex。" "Green"
    }
    "uninstall" {
        Stop-Server
        try { Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue } catch {}
        if (Get-NetFirewallRule -DisplayName "AgentHub" -ErrorAction SilentlyContinue) {
            try { Start-Process powershell -Verb RunAs -Wait -ArgumentList "-NoProfile", "-Command", "Remove-NetFirewallRule -DisplayName AgentHub" } catch {}
        }
        Get-ChildItem $Dst -Exclude "data" -ErrorAction SilentlyContinue | Remove-Item -Recurse -Force -ErrorAction SilentlyContinue
        Say "已卸载。任务记录和口令还留在 $Data，不需要的话可以手动删掉。项目文件夹没动。" "Green"
    }
}
