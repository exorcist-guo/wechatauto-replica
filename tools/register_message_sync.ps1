param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^(filehelper|wxid_[A-Za-z0-9_-]+|[A-Za-z0-9_-]+@chatroom)$')]
    [string[]]$Chat,

    [ValidatePattern('^[A-Za-z0-9_-]+$')]
    [string]$Account,

    [ValidateRange(0, 3650)]
    [int]$BackfillDays = 0,

    [string]$Database,
    [string]$LogFile,
    [string]$TaskName = 'WeChatAutoMessageSync',
    [switch]$Replace,
    [switch]$AttachmentUI
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$python = (Resolve-Path -LiteralPath (Join-Path $repo '.venv\Scripts\python.exe')).Path
$pythonw = (Resolve-Path -LiteralPath (Join-Path $repo '.venv\Scripts\pythonw.exe')).Path
$dataDir = Join-Path $env:LOCALAPPDATA 'wechatauto_sync'
if (-not $Database) { $Database = Join-Path $dataDir 'messages.sqlite3' }
if (-not $LogFile) { $LogFile = Join-Path $dataDir 'sync.log' }
$Database = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Database)
$LogFile = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($LogFile)

$existing = Get-ScheduledTask -TaskName $TaskName -TaskPath '\' -ErrorAction SilentlyContinue
if ($existing -and -not $Replace) {
    throw 'Task already exists. Pass -Replace to change its settings.'
}

if (-not $Account) {
    Push-Location -LiteralPath $repo
    try {
        $detected = & $python -c 'from wechatauto import WeChatDB; print(WeChatDB().account)'
        if ($LASTEXITCODE -ne 0) { throw 'Could not detect the account.' }
        $Account = ($detected | Select-Object -Last 1).Trim()
        if ($Account -notmatch '^[A-Za-z0-9_-]+$') {
            throw 'Invalid account directory name. Pass -Account explicitly.'
        }
    } finally {
        Pop-Location
    }
}

$arguments = @(
    '-m wechatauto.sync'
    ('--account "' + $Account + '"')
    ('--database "' + $Database + '"')
    ('--log-file "' + $LogFile + '"')
    ('--backfill-days ' + $BackfillDays)
)
foreach ($id in $Chat) { $arguments += '--chat "' + $id + '"' }
if ($AttachmentUI) { $arguments += '--attachment-ui' }

if ($existing) {
    # 通过任务计划程序更新操作，保留当前触发器和运行身份。
    $service = New-Object -ComObject 'Schedule.Service'
    $service.Connect()
    $folder = $service.GetFolder('\')
    $definition = $folder.GetTask($TaskName).Definition
    if ($definition.Actions.Count -ne 1 -or $definition.Actions.Item(1).Arguments -notmatch '^-m wechatauto\.sync\s') {
        throw 'The existing task is not a WeChat message sync task.'
    }
    $execAction = $definition.Actions.Item(1)
    $execAction.Path = $pythonw
    $execAction.Arguments = $arguments -join ' '
    $execAction.WorkingDirectory = $repo
    $folder.RegisterTaskDefinition($TaskName, $definition, 4, $null, $null, 3, $null) | Out-Null
    Start-ScheduledTask -TaskName $TaskName -TaskPath '\'
    Get-ScheduledTask -TaskName $TaskName -TaskPath '\' | Select-Object TaskName, State
    return
}

$action = New-ScheduledTaskAction -Execute $pythonw -Argument ($arguments -join ' ') -WorkingDirectory $repo
$triggerArgs = @{
    Once = $true
    At = (Get-Date).AddMinutes(1)
    RepetitionInterval = New-TimeSpan -Minutes 1
}
$trigger = New-ScheduledTaskTrigger @triggerArgs
$principal = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 5)
$taskArgs = @{
    TaskName = $TaskName
    TaskPath = '\'
    Action = $action
    Trigger = $trigger
    Principal = $principal
    Settings = $settings
}
Register-ScheduledTask @taskArgs | Out-Null
Start-ScheduledTask -TaskName $TaskName -TaskPath '\'
Get-ScheduledTask -TaskName $TaskName -TaskPath '\' | Select-Object TaskName, State
