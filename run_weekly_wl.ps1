Set-Location C:\Users\podor\minervini_bot
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

python -X utf8 update_watchlist.py
if (Test-Path "paper_logs") {
    Copy-Item -Path "active_watchlist.json" -Destination "paper_logs\active_watchlist.json" -Force
}

git add active_watchlist.json
if (Test-Path "paper_logs\active_watchlist.json") { git add "paper_logs\active_watchlist.json" }
git commit -m "chore(v1.2): weekly watchlist update" 2>$null
git pull --rebase --autostash origin main 2>$null
git push origin main 2>$null
