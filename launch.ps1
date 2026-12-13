[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root
$VenvDir = Join-Path $Root '.venv'
$VenvPython = Join-Path $VenvDir 'Scripts\python.exe'
$Req = Join-Path $Root 'requirements.txt'
$HashFile = Join-Path $VenvDir '.requirements.sha256'

function Find-Python {
    $py = Get-Command py.exe -ErrorAction SilentlyContinue
    if ($py) { return [pscustomobject]@{ Exe=$py.Source; Args=@('-3') } }
    $python = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($python) { return [pscustomobject]@{ Exe=$python.Source; Args=@() } }
    return $null
}

function Refresh-Path {
    $machine = [Environment]::GetEnvironmentVariable('Path', 'Machine')
    $user = [Environment]::GetEnvironmentVariable('Path', 'User')
    $env:Path = "$machine;$user"
}

Clear-Host
Write-Host ''
Write-Host '  Media -> Telegram Cloud Bridge v6' -ForegroundColor Cyan
Write-Host '  Local website + blackhole agent pipeline' -ForegroundColor DarkGray
Write-Host ''

# v6 persistent cloud home. Credentials live here instead of inside the extracted app.
$CloudRoot = if (Test-Path -LiteralPath 'D:\') { 'D:\TelegramMediaCloud' } else { Join-Path $Root 'data\TelegramMediaCloud' }
New-Item -ItemType Directory -Force -Path $CloudRoot | Out-Null
foreach ($folder in @('Spool','Cache','Work')) { New-Item -ItemType Directory -Force -Path (Join-Path $CloudRoot $folder) | Out-Null }
$EnvPath = Join-Path $CloudRoot '.env'
if (-not (Test-Path -LiteralPath $EnvPath)) {
    @(
        '# Media -> Telegram Cloud Bridge credentials',
        '# Fill once. Keep private.',
        'TELEGRAM_API_ID=',
        'TELEGRAM_API_HASH=',
        'TELEGRAM_PHONE='
    ) | Set-Content -LiteralPath $EnvPath -Encoding UTF8
}
$IgnorePath = Join-Path $CloudRoot '.gitignore'
if (-not (Test-Path -LiteralPath $IgnorePath)) {
    @('.env','*.session','*.session-journal','Cache/','Spool/','Work/') | Set-Content -LiteralPath $IgnorePath -Encoding UTF8
}
Write-Host "Persistent cloud home: $CloudRoot" -ForegroundColor DarkGray
Write-Host "Telegram .env:        $EnvPath" -ForegroundColor DarkGray
Write-Host ''

$Python = Find-Python
if (-not $Python) {
    Write-Host 'Python is needed for the local website + Telegram connection.' -ForegroundColor Yellow
    $winget = Get-Command winget.exe -ErrorAction SilentlyContinue
    if (-not $winget) {
        Write-Host 'Python was not found and winget is unavailable.' -ForegroundColor Red
        Write-Host 'Install Python 3.12+ from python.org, then run this BAT again.'
        Read-Host 'Press Enter to close'
        exit 10
    }
    $answer = Read-Host 'Install Python 3.12 automatically with winget? [Y/n]'
    if ($answer -and $answer.Trim().ToLowerInvariant() -eq 'n') { exit 11 }
    & $winget.Source install --id Python.Python.3.12 -e --accept-package-agreements --accept-source-agreements
    if ($LASTEXITCODE -ne 0) {
        Write-Host 'Python installation failed.' -ForegroundColor Red
        Read-Host 'Press Enter to close'
        exit 12
    }
    Refresh-Path
    $Python = Find-Python
    if (-not $Python) {
        Write-Host 'Python installed, but this window cannot see it yet. Close this window and run the BAT again.' -ForegroundColor Yellow
        Read-Host 'Press Enter to close'
        exit 13
    }
}

if (-not (Test-Path -LiteralPath $VenvPython)) {
    Write-Host 'Creating the app environment (first launch only)...' -ForegroundColor Yellow
    $venvArgs = @(); $venvArgs += $Python.Args; $venvArgs += @('-m','venv',$VenvDir)
    & $Python.Exe @venvArgs
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $VenvPython)) {
        Write-Host 'Could not create the Python environment.' -ForegroundColor Red
        Read-Host 'Press Enter to close'
        exit 20
    }
}

$reqHash = (Get-FileHash -LiteralPath $Req -Algorithm SHA256).Hash
$oldHash = ''
if (Test-Path -LiteralPath $HashFile) { $oldHash = (Get-Content -LiteralPath $HashFile -Raw).Trim() }
if ($reqHash -ne $oldHash) {
    Write-Host 'Installing/updating app dependencies...' -ForegroundColor Yellow
    & $VenvPython -m pip install --disable-pip-version-check --upgrade pip
    if ($LASTEXITCODE -ne 0) { throw 'pip upgrade failed.' }
    & $VenvPython -m pip install --disable-pip-version-check -r $Req
    if ($LASTEXITCODE -ne 0) {
        Write-Host 'Could not install the app dependencies. Check your internet connection and try again.' -ForegroundColor Red
        Read-Host 'Press Enter to close'
        exit 21
    }
    Set-Content -LiteralPath $HashFile -Value $reqHash -Encoding ASCII
}

$cryptMarker = Join-Path $VenvDir '.cryptg_tried'
if (-not (Test-Path -LiteralPath $cryptMarker)) {
    Write-Host 'Trying optional Telegram transfer acceleration...' -ForegroundColor DarkGray
    & $VenvPython -m pip install --disable-pip-version-check cryptg *> $null
    New-Item -ItemType File -Force -Path $cryptMarker | Out-Null
}

Write-Host ''
Write-Host 'Opening the local media cloud website...' -ForegroundColor Green
Write-Host 'Keep this window open while it is transferring.' -ForegroundColor DarkGray
Write-Host ''

& $VenvPython (Join-Path $Root 'app.py')
$rc = $LASTEXITCODE
if ($rc -ne 0) {
    Write-Host ''
    Write-Host "The local app stopped with exit code $rc." -ForegroundColor Red
    Read-Host 'Press Enter to close'
}
exit $rc
