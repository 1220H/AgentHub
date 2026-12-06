# AgentHub 游戏模式：打游戏前关掉会抢画面/抢网络的后台程序；退出游戏模式（或重启电脑）后恢复。
param([ValidateSet("on","off")][string]$Mode = "on")

# ===== 可以自己改的开关 =====
$StopTailscale = $false   # 改成 $true 会连 Tailscale 一起断开（断开期间手机连不上电脑、远程唤醒也用不了）
$KillEdge      = $false   # 改成 $true 会连后台的 Edge（记录同步用）一起关
# ============================

# 需要管理员权限才能停远程桌面的服务：不是管理员就自己弹 UAC 重新运行
$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $admin) {
    Start-Process powershell -Verb RunAs -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Mode $Mode"
    exit
}

$state = Join-Path $env:LOCALAPPDATA "AgentHub-gamemode.json"
$remote = 'rustdesk|hoptodesk|uu ?remote|uuremote|uu_remote|UU远程|netease.*remote'

function Say($t, $c = "Gray") { Write-Host $t -ForegroundColor $c }

if ($Mode -eq "on") {
    $saved = @{ services = @(); apps = @() }

    # 1. 远程桌面：先停服务（断开所有远程连接），再关程序
    $svcs = Get-Service | Where-Object { ($_.Name -match $remote -or $_.DisplayName -match $remote) -and $_.Status -eq "Running" }
    foreach ($s in $svcs) {
        try { Stop-Service $s.Name -Force -ErrorAction Stop; $saved.services += $s.Name; Say "已停止服务：$($s.DisplayName)" "Yellow" } catch { Say "停不了服务 $($s.Name)：$_" "Red" }
    }
    if ($StopTailscale) {
        & tailscale down 2>$null; $saved.tailscale = $true; Say "已断开 Tailscale" "Yellow"
    }

    # 2. 手表中枢：先停它的守护任务，否则 python 被关后 3 秒又会被拉起
    if (Get-ScheduledTask -TaskName "TicHub" -ErrorAction SilentlyContinue) {
        try { Stop-ScheduledTask -TaskName "TicHub" -ErrorAction Stop; $saved.tichub = $true; Say "已暂停手表中枢" "Yellow" } catch {}
    }

    # 3. 要关的程序
    $procs = Get-CimInstance Win32_Process | Where-Object {
        $n = $_.Name; $p = [string]$_.ExecutablePath; $cl = [string]$_.CommandLine
        ($n -match $remote) -or
        ($n -eq "ChatGPT.exe") -or
        ($n -eq "Claude.exe" -and $p -match "AnthropicClaude|WindowsApps") -or          # Claude 桌面版（不碰 Claude Code 命令行）
        ($n -match "^pythonw?\.exe$" -and $cl -notmatch "AgentHub") -or                  # 手表中枢、语音识别等 Python 窗口（AgentHub 自己保留）
        ($KillEdge -and $n -eq "msedge.exe")
    }
    $seen = @{}
    foreach ($pr in $procs) {
        $path = [string]$pr.ExecutablePath
        if ($path -and -not $seen[$path] -and $pr.Name -notmatch "^pythonw?\.exe$") { $seen[$path] = 1; $saved.apps += $path }
        try { Stop-Process -Id $pr.ProcessId -Force -ErrorAction Stop; Say "已关闭：$($pr.Name)  $($pr.CommandLine)" } catch {}
    }

    # 4. AgentHub 自己降到低优先级
    Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "AgentHub" -and $_.Name -match "^pythonw?\.exe$" } | ForEach-Object {
        try { (Get-Process -Id $_.ProcessId).PriorityClass = "BelowNormal" } catch {}
    }

    $saved | ConvertTo-Json | Set-Content $state -Encoding UTF8
    Say ""
    Say "游戏模式已开启。打完游戏双击“退出游戏模式”，或者直接重启电脑，就都恢复了。" "Green"
} else {
    $saved = $null
    if (Test-Path $state) { $saved = Get-Content $state -Raw | ConvertFrom-Json }
    if ($saved) {
        foreach ($n in $saved.services) { try { Start-Service $n -ErrorAction Stop; Say "已启动服务：$n" "Yellow" } catch { Say "启动不了服务 $n：$_" "Red" } }
        if ($saved.tailscale) { & tailscale up 2>$null; Say "已重新连上 Tailscale" "Yellow" }
        foreach ($a in $saved.apps) { if ((Test-Path $a) -and ($a -notmatch "rustdesk|hoptodesk|uu")) { try { Start-Process $a; Say "已打开：$a" } catch {} } }
        Remove-Item $state -ErrorAction SilentlyContinue
    }
    # 手表中枢：重新运行它的计划任务（不管之前是不是被游戏模式停的，没在跑就拉起来）
    if (Get-ScheduledTask -TaskName "TicHub" -ErrorAction SilentlyContinue) {
        $running = (Get-ScheduledTask -TaskName "TicHub").State -eq "Running"
        if (-not $running) { try { Start-ScheduledTask -TaskName "TicHub"; Say "已重新启动手表中枢" "Yellow" } catch { Say "启动不了手表中枢：$_" "Red" } }
    }
    # AgentHub 恢复正常优先级
    Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match "AgentHub" -and $_.Name -match "^pythonw?\.exe$" } | ForEach-Object {
        try { (Get-Process -Id $_.ProcessId).PriorityClass = "Normal" } catch {}
    }
    # 远程桌面服务一般会自己带起托盘程序；Tailscale 保底拉起来
    if (-not (Get-Service Tailscale -ErrorAction SilentlyContinue | Where-Object Status -eq Running)) { try { Start-Service Tailscale } catch {} }
    Say ""
    Say "已退出游戏模式。手表中枢已重新启动；语音识别等用到时（手机上点麦克风）会自己拉起。" "Green"
}
Start-Sleep -Seconds 4
