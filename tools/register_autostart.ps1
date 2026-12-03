# 登錄排程工作 TaisongBoard：這個使用者每次登入 Windows 時自動執行 start_board.bat（看板＋本機 AI）。
# 使用者層級，不需要系統管理員權限。可以重複執行：已經有同名的工作就換成新的。
# 移除請執行 tools\unregister_autostart.ps1。
$ErrorActionPreference = 'Stop'

$TaskName = 'TaisongBoard'
$Root = Split-Path -Parent $PSScriptRoot
$Bat = Join-Path $Root 'start_board.bat'

if (-not (Test-Path -LiteralPath $Bat)) {
    Write-Host "找不到 $Bat，請從專案資料夾裡的 tools 執行這個腳本。"
    exit 1
}

$User = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

$Action = New-ScheduledTaskAction -Execute $Bat -WorkingDirectory $Root
# 只在這個使用者登入時觸發。
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
# ExecutionTimeLimit 設 0 = 不限時間（預設 72 小時後會被排程器強制結束）；已經在跑就不要再開一個。
$Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
# 以這個使用者的身分、登入時才跑、不提升權限。
$Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited

try {
    # -Force：已經有同名的工作就覆蓋。
    Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings `
        -Principal $Principal -Description '台崧派車看板：登入時啟動看板與本機 AI（start_board.bat）' -Force | Out-Null
} catch {
    Write-Host "登錄排程工作失敗：$($_.Exception.Message)"
    exit 1
}

Write-Host "已登錄排程工作 $TaskName：$User 登入時自動執行 $Bat"
Write-Host '現在要立刻啟動可以雙擊 start_board.bat，或執行：Start-ScheduledTask -TaskName TaisongBoard'
