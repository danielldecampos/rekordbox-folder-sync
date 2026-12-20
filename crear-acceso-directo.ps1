# Crea en el Escritorio el acceso directo "Rekordbox (sync)".
$aqui   = $PSScriptRoot
$config = Get-Content (Join-Path $aqui 'config.json') -Raw -Encoding utf8 | ConvertFrom-Json
$lnk    = Join-Path ([Environment]::GetFolderPath('Desktop')) 'Rekordbox (sync).lnk'

$sh = New-Object -ComObject WScript.Shell
$a = $sh.CreateShortcut($lnk)
$a.TargetPath       = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$a.Arguments        = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Minimized -File `"$(Join-Path $aqui 'Rekordbox-Sync.ps1')`""
$a.WorkingDirectory = $aqui
$a.IconLocation     = "$($config.rekordbox_exe),0"
$a.Save()
Write-Host "Acceso directo creado: $lnk"
