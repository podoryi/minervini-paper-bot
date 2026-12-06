param(
    [switch]$DryRun,
    [switch]$GitPush
)
chcp 65001 > $null
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Set-Location C:\Users\podor\minervini_bot

$pyArgs = @("weekly_leader_rotation.py")
if ($DryRun) { $pyArgs += "--dry-run" }
if ($GitPush) { $pyArgs += "--git-push" }

python @pyArgs