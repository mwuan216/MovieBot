$ErrorActionPreference = "Stop"

# Tu dong xin quyen Administrator neu chua chay voi quyen Admin
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    Write-Host "[*] Dang xin quyen Administrator (UAC)..." -ForegroundColor Yellow
    Start-Process powershell.exe -Verb RunAs -ArgumentList "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`"" -Wait
    exit
}

$ServiceName = "MovieBot"
$ProjectDir  = "F:\Project\MovieBot"
$PythonExe   = "$ProjectDir\venv\Scripts\python.exe"
$LogDir      = "$ProjectDir\logs"
$NssmExe     = "C:\Users\Mwuan\AppData\Local\Microsoft\WinGet\Packages\NSSM.NSSM_Microsoft.Winget.Source_8wekyb3d8bbwe\nssm-2.24-101-g897c7ad\win64\nssm.exe"
$FfmpegBin   = "C:\Users\Mwuan\AppData\Local\Microsoft\WinGet\Packages\Gyan.FFmpeg.Essentials_Microsoft.Winget.Source_8wekyb3d8bbwe\ffmpeg-9.0.1-essentials_build\bin"

if (-not (Test-Path $NssmExe)) {
    $cmd = Get-Command nssm.exe -ErrorAction SilentlyContinue
    if ($cmd) { $NssmExe = $cmd.Source }
}

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
New-Item -ItemType Directory -Force -Path "C:\MovieBot_Temp\downloads" | Out-Null
New-Item -ItemType Directory -Force -Path "C:\MovieBot_Temp\ffmpeg_temp" | Out-Null

# 1. Dung service cu neu da ton tai
$existing = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if ($existing) {
    Write-Host "[*] Dang dung service $ServiceName cu..." -ForegroundColor Cyan
    & $NssmExe stop $ServiceName 2>$null
    Start-Sleep -Seconds 2
}

# 2. Tat cac tien trinh python.exe cua MovieBot dang chay le ben ngoai (tranh khoa file .session)
Get-Process python* -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $PythonExe } | ForEach-Object {
    Write-Host "[*] Dang dong tien trinh MovieBot le (PID $($_.Id))..." -ForegroundColor Yellow
    Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
}
Start-Sleep -Seconds 1

# 3. Cai dat hoac cap nhat NSSM service MovieBot
if (-not $existing) {
    Write-Host "[*] Dang cai dat service $ServiceName voi NSSM..." -ForegroundColor Green
    & $NssmExe install $ServiceName $PythonExe "-u main.py"
}

& $NssmExe set $ServiceName Application $PythonExe
& $NssmExe set $ServiceName AppParameters "-u main.py"
& $NssmExe set $ServiceName AppDirectory $ProjectDir
& $NssmExe set $ServiceName DisplayName "MovieBot Telegram Worker (Laptop)"
& $NssmExe set $ServiceName Description "MovieBot Dual-Engine Telegram Downloader & Uploader Service"
& $NssmExe set $ServiceName Start SERVICE_AUTO_START
& $NssmExe set $ServiceName AppStdout "$LogDir\service_stdout.log"
& $NssmExe set $ServiceName AppStderr "$LogDir\service_stderr.log"
& $NssmExe set $ServiceName AppRotateFiles 1
& $NssmExe set $ServiceName AppRotateOnline 1
& $NssmExe set $ServiceName AppRotateSeconds 86400
& $NssmExe set $ServiceName AppRotateBytes 10485760
& $NssmExe set $ServiceName AppExit Default Restart
& $NssmExe set $ServiceName AppRestartDelay 3000

# 4. Thiet lap bien moi truong day du (Playwright, FFmpeg, UTF-8, User Profile)
$regPath = "HKLM:\SYSTEM\CurrentControlSet\Services\$ServiceName\Parameters"
$envExtra = @(
    "USERPROFILE=C:\Users\Mwuan",
    "HOME=C:\Users\Mwuan",
    "APPDATA=C:\Users\Mwuan\AppData\Roaming",
    "LOCALAPPDATA=C:\Users\Mwuan\AppData\Local",
    "PLAYWRIGHT_BROWSERS_PATH=C:\Users\Mwuan\AppData\Local\ms-playwright",
    "PYTHONUTF8=1",
    "PYTHONIOENCODING=utf-8",
    "PATH=$ProjectDir\venv\Scripts;$FfmpegBin;C:\Users\Mwuan\AppData\Local\Microsoft\WinGet\Links;C:\Windows\system32;C:\Windows"
)
Set-ItemProperty -Path $regPath -Name "AppEnvironmentExtra" -Value $envExtra -Type MultiString

# 5. Khoi dong service
Write-Host "[*] Dang khoi dong service $ServiceName..." -ForegroundColor Green
& $NssmExe start $ServiceName
Start-Sleep -Seconds 3
Get-Service -Name $ServiceName | Format-Table Name, Status, StartType -AutoSize
Write-Host "[OK] Service MovieBot da chay ngam thanh cong!" -ForegroundColor Green
Start-Sleep -Seconds 3
