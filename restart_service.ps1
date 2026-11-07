$ErrorActionPreference = "Stop"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "[*] Dang xin quyen Administrator (UAC)..." -ForegroundColor Yellow
    Start-Process powershell.exe -Verb RunAs -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`"" -Wait
    exit
}

$ServiceName = "MovieBot"
Write-Host "[*] Dang khoi dong lai Windows Service: $ServiceName..." -ForegroundColor Cyan

$cmd = Get-Command nssm.exe -ErrorAction SilentlyContinue
if ($cmd) {
    & $cmd.Source restart $ServiceName
} else {
    Restart-Service -Name $ServiceName -Force
}

Start-Sleep -Seconds 2
Get-Service -Name $ServiceName | Format-Table Name, Status, StartType -AutoSize
Write-Host "[OK] Service $ServiceName da duoc restart thanh cong!" -ForegroundColor Green
Start-Sleep -Seconds 2
