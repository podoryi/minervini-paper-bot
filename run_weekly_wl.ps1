$repo = "C:\Users\podor\minervini_bot"
$logFile = "$repo\paper_logs\weekly_scheduler.log"
Set-Location $repo

$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
Add-Content -Path $logFile -Value "=== [$ts] Weekly Watchlist Update Start ===" -Encoding UTF8

try {
    git fetch origin 2>&1 | Out-Null
    git checkout origin/main -- paper_logs/cloud_audit.md 2>$null
    git pull --rebase 2>&1 | Out-Null

    python -X utf8 update_watchlist.py 2>&1 | Out-File -FilePath $logFile -Append -Encoding UTF8
    python -X utf8 cloud_weinstein_alert.py 2>&1 | Out-File -FilePath $logFile -Append -Encoding UTF8

    git add paper_logs/active_watchlist.json paper_logs/cloud_audit.md
    git commit -m "chore: automated weekly watchlist pivot & earnings D-day refresh" 2>&1 | Out-Null
    git push 2>&1 | Out-Null

    $endTs = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    Add-Content -Path $logFile -Value "=== [$endTs] Completed & Pushed to GitHub ===`n" -Encoding UTF8
}
catch {
    Add-Content -Path $logFile -Value "[ERROR] $_`n" -Encoding UTF8
}


# 주간 워치리스트 갱신 직후 중복 시세 교정 및 Financial Space 대시보드 동기화
python C:\Users\podor\minervini_bot\fix_stale_prices.py
python C:\Users\podor\financial_space\sync_desk.py