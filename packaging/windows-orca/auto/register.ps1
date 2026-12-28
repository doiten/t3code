$ErrorActionPreference='Stop'
$name='Doiten-Jira-Update'
$task=Get-ScheduledTask -TaskName $name -TaskPath '\'
$worker=Join-Path $PSScriptRoot 'update.py'
$original=Join-Path $PSScriptRoot 'prior-task.xml'
if($task.State -ne 'Ready' -or $task.Actions.Count -ne 1 -or $task.Actions[0].Arguments -notlike '*Doiten\JiraUpdater\watch-jira-windows.ps1*'){throw 'Check existing task first'}
if(Test-Path -LiteralPath $original){throw 'Original task already backed up'}
if(!(Test-Path -LiteralPath 'C:\Python314\pythonw.exe') -or !(Test-Path -LiteralPath $worker)){throw 'Worker unavailable'}
Export-ScheduledTask -TaskName $name -TaskPath '\'|Set-Content -LiteralPath $original -Encoding unicode
$action=New-ScheduledTaskAction -Execute 'C:\Python314\pythonw.exe' -Argument ('-E -s -B "'+$worker+'"')
$logon=New-ScheduledTaskTrigger -AtLogOn -User ([Security.Principal.WindowsIdentity]::GetCurrent().Name)
$repeat=New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(10) -RepetitionInterval (New-TimeSpan -Minutes 10)
$options=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 2)
Set-ScheduledTask -TaskName $name -TaskPath '\' -Action $action -Settings $options -Trigger @($logon,$repeat) | Out-Null
Start-ScheduledTask -TaskName $name -TaskPath '\'
Get-ScheduledTask -TaskName $name|Select-Object TaskName,State,@{n='Interval';e={$_.Triggers[1].Repetition.Interval}},@{n='Path';e={$_.Actions.Arguments}}|Format-List
