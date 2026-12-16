Set-Location C:\Users\podor\minervini_bot
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

if (-not (Test-Path "logs")) { New-Item -ItemType Directory -Path "logs" | Out-Null }
$logFile = "logs\audit_$(Get-Date -Format 'yyyyMMdd').txt"
python -X utf8 sync_audit.py | Tee-Object -FilePath $logFile

git add positions_state.json
git commit -m "chore(v1.2): daily audit state sync" 2>$null
git pull --rebase --autostash origin main 2>$null
git push origin main 2>$null
