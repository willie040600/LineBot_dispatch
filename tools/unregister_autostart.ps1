# 移除排程工作 TaisongBoard（登入時自動啟動看板）。沒有這個工作時也算成功，可以重複執行。
$ErrorActionPreference = 'Stop'

$TaskName = 'TaisongBoard'

$Task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($null -eq $Task) {
    Write-Host "沒有 $TaskName 排程工作，不需要移除。"
    exit 0
}

try {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
} catch {
    Write-Host "移除排程工作失敗：$($_.Exception.Message)"
    exit 1
}

Write-Host "已移除排程工作 $TaskName。目前執行中的看板不受影響，要關掉請關閉啟動器視窗。"
