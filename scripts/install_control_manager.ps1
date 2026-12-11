$ErrorActionPreference = "Stop"

$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$TaskName = "Neurovia Control Manager"
$User = "$env:USERDOMAIN\$env:USERNAME"

# pythonw.exe keeps the controller independent from CMD/PowerShell windows.
# Fall back to python.exe only when the windowless interpreter is unavailable.
$PythonCandidates = @(
    (Join-Path $ProjectRoot ".venv\Scripts\pythonw.exe"),
    (Join-Path $ProjectRoot "venv\Scripts\pythonw.exe"),
    (Join-Path $ProjectRoot ".venv\Scripts\python.exe"),
    (Join-Path $ProjectRoot "venv\Scripts\python.exe")
)
$Python = $PythonCandidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1

if (-not $Python) {
    $PythonCommand = Get-Command python -ErrorAction SilentlyContinue
    if ($PythonCommand) {
        $Python = $PythonCommand.Source
    }
}
if (-not $Python -or -not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Python не найден. Создай .venv/venv или добавь python.exe в PATH."
}

$Action = New-ScheduledTaskAction -Execute $Python -Argument "`"$ProjectRoot\control_manager.py`"" -WorkingDirectory $ProjectRoot
$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
$Principal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
$Settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Principal $Principal -Settings $Settings -Description "Independent Telegram controller for Neurovia process lifecycle." -Force | Out-Null
Start-ScheduledTask -TaskName $TaskName
Write-Host "Neurovia Control Manager зарегистрирован и запущен."
Write-Host "Он не запускает Neurovia автоматически. Используй /start в Telegram-группе."
