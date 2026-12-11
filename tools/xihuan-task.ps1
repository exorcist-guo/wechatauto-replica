param(
    [Parameter(Mandatory)][ValidateSet('Local', 'Production')][string]$Target,
    [Parameter(Mandatory)][ValidateSet('pending', 'read', 'day', 'apply', 'message')][string]$Action,
    [string]$StartDate,
    [string]$EndDate,
    [string]$ResultFile,
    [int64]$Id
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$python = Join-Path $PSScriptRoot '..\.venv\Scripts\python.exe'
$command = @((Join-Path $PSScriptRoot 'xihuan\desktop.py'), $Target, $Action)
switch ($Action) {
    'message' { $command += "$Id" }
    'read' { $command += @($StartDate, $EndDate) }
    'day' { $command += $StartDate }
    'apply' { $command += (Resolve-Path -LiteralPath $ResultFile).Path }
}
& $python @command
exit $LASTEXITCODE
