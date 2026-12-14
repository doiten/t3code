#Requires -Version 5.1
# Windows PowerShell hosts the native toast API. The installer itself runs in PowerShell 7.
[CmdletBinding()]
param([switch]$Register)

$ErrorActionPreference = 'Stop'
$dir = Join-Path $env:LOCALAPPDATA 'Doiten\JiraUpdater'
$taskName = 'Doiten-Jira-Update'
$worker = Join-Path $dir 'watch-jira-windows.ps1'
if ($Register) {
    $pwsh = (Get-Command pwsh.exe).Source
    $git = (Get-Command git.exe).Source
    if ([version](& $pwsh -NoProfile -Command '$PSVersionTable.PSVersion.ToString()') -lt [version]'7.4') {
        throw 'Install PowerShell 7.4 or later.'
    }
    $existing = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue
    if ($existing -and !$existing.Actions[0].Arguments.Contains($worker)) {
        throw 'An unrelated task already uses this name.'
    }
    [IO.Directory]::CreateDirectory($dir) | Out-Null
    Copy-Item -LiteralPath "$PSScriptRoot\install-jira-windows.ps1" -Destination $dir -Force
    [IO.File]::WriteAllText($worker, [IO.File]::ReadAllText($PSCommandPath), [Text.UTF8Encoding]::new($true))
    @{ pwsh = $pwsh; git = Split-Path $git -Parent } | ConvertTo-Json | Set-Content "$dir\tools.json" -Encoding UTF8
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" `
        -Argument "-NoProfile -NonInteractive -WindowStyle Hidden -File `"$worker`"" -WorkingDirectory $dir
    $triggers = @(
        New-ScheduledTaskTrigger -AtLogOn -User $user
        foreach ($hour in 2, 8, 14, 20) {
            New-ScheduledTaskTrigger -Daily -At ([datetime]::Today.AddHours($hour).AddMinutes(47))
        }
    )
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
        -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 1)
    Register-ScheduledTask -TaskName $taskName -TaskPath '\' -Action $action -Principal $principal `
        -Trigger $triggers -Settings $settings -Force | Out-Null
    Start-ScheduledTask -TaskName $taskName -TaskPath '\'
    return
}

function Show-JiraUpdateNotice([string]$message) {
    $id = (Get-StartApps | Where-Object Name -Like 'PowerShell 7*' | Select-Object -First 1).AppID
    $null = [Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType=WindowsRuntime]
    $manager = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType=WindowsRuntime]
    $xml = $manager::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
    $lines = $xml.GetElementsByTagName('text')
    $lines.Item(0).InnerText = 'Jira 定制版更新'
    $lines.Item(1).InnerText = $message
    $toast = [Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType=WindowsRuntime]::new($xml)
    $manager::CreateToastNotifier($id).Show($toast)
}

$statusFile = Join-Path $dir 'status.json'
$prior = if (Test-Path -LiteralPath $statusFile) { Get-Content $statusFile -Raw | ConvertFrom-Json }
$tools = Get-Content "$dir\tools.json" -Raw | ConvertFrom-Json
$env:PATH = "$($tools.git);$env:PATH"
$failures = 0
$notice = $null
try {
    $result = & $tools.pwsh -NoProfile -NonInteractive -WindowStyle Hidden -File "$dir\install-jira-windows.ps1" `
        -Automatic -StageHome "$HOME\.t3" 2>$null | Select-Object -Last 1
    if ($LASTEXITCODE -ne 0 -or $result -notmatch '^(Busy|(Ready|Current) [0-9]+\.[0-9]+\.[0-9]+)$') {
        throw 'Update check failed.'
    }
    if ($result -like 'Ready *' -and $prior.result -ne $result) {
        $notice = "已准备好 $($result.Substring(6))，请在 T3 中确认同版本后台更新。"
    }
} catch {
    $result = 'Failed'
    $failures = 1 + [int]$prior.failures
    if ($failures -eq 3) { $notice = '连续三次检查失败。请检查 GitHub 登录和自用发布草稿。' }
}
if ($notice) { Show-JiraUpdateNotice $notice }
@{ checkedAt = [datetime]::Now.ToString('o'); result = $result; failures = $failures } |
    ConvertTo-Json | Set-Content -LiteralPath $statusFile -Encoding UTF8
if ($failures) { exit 1 }
