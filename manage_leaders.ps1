param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ArgsList
)
chcp 65001 > $null
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Set-Location C:\Users\podor\minervini_bot
if (-not $ArgsList -or $ArgsList.Count -eq 0) {
    python manage_core_leaders.py list
} else {
    python manage_core_leaders.py @ArgsList
}