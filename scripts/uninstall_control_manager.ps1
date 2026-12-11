$ErrorActionPreference = "Stop"
$TaskName = "Neurovia Control Manager"

if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Задача Neurovia Control Manager удалена."
} else {
    Write-Host "Задача Neurovia Control Manager не найдена."
}
