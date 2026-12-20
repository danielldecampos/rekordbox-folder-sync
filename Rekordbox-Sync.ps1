# Abre rekordbox con sincronización de carpetas antes de abrirlo y después de cerrarlo.
$ErrorActionPreference = 'Stop'
$aqui   = $PSScriptRoot
$config = Get-Content (Join-Path $aqui 'config.json') -Raw -Encoding utf8 | ConvertFrom-Json
$python = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
if (-not (Test-Path $python)) { $python = 'python' }
$script = Join-Path $aqui 'sync_rekordbox.py'
$Host.UI.RawUI.WindowTitle = 'Rekordbox Sync'

function Invoke-Sync([string]$fase) {
    # La salida de Python va directa a la pantalla (Out-Host); si no, PowerShell la
    # mezclaría con el valor devuelto y cualquier línea parecería un error.
    & $python -W ignore $script --fase $fase | Out-Host
    return $LASTEXITCODE
}

function Test-RekordboxAbierto { [bool](Get-Process -Name 'rekordbox' -ErrorAction SilentlyContinue) }

if (Test-RekordboxAbierto) {
    Write-Host 'Rekordbox ya está abierto: ciérralo y vuelve a usar este acceso directo.' -ForegroundColor Yellow
    Read-Host 'Pulsa Enter para salir' | Out-Null
    exit 1
}

# 1) Carpetas -> rekordbox (y viceversa) antes de abrir
if ((Invoke-Sync 'inicio') -ne 0) {
    Write-Host 'La sincronización inicial ha fallado (detalles en sync.log).' -ForegroundColor Red
    $r = Read-Host '¿Abrir rekordbox igualmente? (s/n)'
    if ($r -notmatch '^[sS]') { exit 1 }
}

# 2) Abrir rekordbox y esperar a que se cierre del todo
Write-Host 'Abriendo rekordbox... (esta ventana sincronizará al cerrarlo)' -ForegroundColor Cyan
Start-Process -FilePath $config.rekordbox_exe | Out-Null
Start-Sleep -Seconds 10
while (Test-RekordboxAbierto) { Start-Sleep -Seconds 3 }
Start-Sleep -Seconds 5   # margen para que rekordbox termine de escribir la base de datos

# 3) rekordbox -> carpetas al cerrar
if ((Invoke-Sync 'cierre') -ne 0) {
    Write-Host 'La sincronización final ha fallado (detalles en sync.log).' -ForegroundColor Red
    Read-Host 'Pulsa Enter para salir' | Out-Null
    exit 1
}
Start-Sleep -Seconds 3
