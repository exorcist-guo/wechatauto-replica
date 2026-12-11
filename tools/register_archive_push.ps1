param(
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{64}$')][string]$Scope,
    [string]$TaskName = 'WeChatArchivePushToTMS'
)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$pythonw = (Resolve-Path -LiteralPath (Join-Path $repo '.venv\Scripts\pythonw.exe')).Path
$script = Join-Path $PSScriptRoot 'push_tms_archive.py'
$action = New-ScheduledTaskAction -Execute $pythonw -Argument ('"' + $script + '" --scope ' + $Scope) -WorkingDirectory $repo
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 2)
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -ErrorAction Stop | Out-Null
