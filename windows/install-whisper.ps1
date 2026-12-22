# HomeGofer : transcription Whisper sur un PC Windows avec GPU (whisper.cpp, build CUDA).
# A lancer une seule fois dans PowerShell en administrateur :
#   powershell -ExecutionPolicy Bypass -File install-whisper.ps1 -Server <IP du serveur>
param([Parameter(Mandatory = $true)][string]$Server)   # seule machine autorisee a appeler whisper
$ErrorActionPreference = "Stop"
$Dir    = "C:\whisper"
$Model  = "ggml-large-v3-turbo.bin"         # ~1,6 Go, tres bon en francais
$Port   = 8090

New-Item -ItemType Directory -Force -Path "$Dir\models" | Out-Null

# 1. Derniere version de whisper.cpp compilee avec CUDA (cuBLAS) pour Windows x64
Write-Host "Recherche de la derniere version de whisper.cpp..."
# Certaines versions ne publient que les sources : on parcourt les 15 dernieres et on prend la plus recente
# qui contient une archive CUDA 12 pour Windows x64.
$rels  = Invoke-RestMethod "https://api.github.com/repos/ggml-org/whisper.cpp/releases?per_page=15"
$rel   = $null
$asset = $null
foreach ($r in $rels) {
  $a = $r.assets | Where-Object { $_.name -match "(cublas|cuda)-12.*x64\.zip$" } | Select-Object -First 1
  if ($a) { $rel = $r; $asset = $a; break }
}
if (-not $asset) { throw "Aucune archive CUDA 12 x64 dans les 15 dernieres versions de whisper.cpp" }
Write-Host "Telechargement de $($asset.name) ($($rel.tag_name))..."
Invoke-WebRequest $asset.browser_download_url -OutFile "$Dir\whisper.zip"
Expand-Archive "$Dir\whisper.zip" -DestinationPath "$Dir\bin" -Force
$exe = Get-ChildItem "$Dir\bin" -Recurse -Filter "whisper-server.exe" | Select-Object -First 1
if (-not $exe) { throw "whisper-server.exe introuvable dans l'archive" }

# 2. Modele
if (-not (Test-Path "$Dir\models\$Model")) {
  Write-Host "Telechargement du modele $Model (1,6 Go)..."
  Invoke-WebRequest "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/$Model" -OutFile "$Dir\models\$Model"
}

# 3. Script de demarrage
$cmd = "`"$($exe.FullName)`" -m `"$Dir\models\$Model`" --host 0.0.0.0 --port $Port -l fr"
Set-Content "$Dir\start-whisper.cmd" "@echo off`r`ncd /d `"$($exe.DirectoryName)`"`r`n$cmd"

# 4. Pare-feu : seul le serveur peut joindre le port
Remove-NetFirewallRule -DisplayName "HomeGofer whisper" -ErrorAction SilentlyContinue
New-NetFirewallRule -DisplayName "HomeGofer whisper" -Direction Inbound -Protocol TCP -LocalPort $Port `
  -RemoteAddress $Server -Action Allow -Profile Private | Out-Null

# 5. Demarrage automatique a l'ouverture de session (fenetre cachee)
$action  = New-ScheduledTaskAction -Execute "cmd.exe" -Argument "/c `"$Dir\start-whisper.cmd`""
$trigger = New-ScheduledTaskTrigger -AtLogOn
$set     = New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0 -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "HomeGofer whisper" -Action $action -Trigger $trigger -Settings $set -Force | Out-Null
Start-ScheduledTask -TaskName "HomeGofer whisper"

Write-Host ""
Write-Host "Termine. whisper.cpp ecoute sur le port $Port (GPU). Verification dans 20 s :"
Start-Sleep 20
try { Invoke-WebRequest "http://127.0.0.1:$Port/" -UseBasicParsing | Out-Null; Write-Host "OK, le serveur repond." }
catch { Write-Host "Pas encore de reponse : lancez $Dir\start-whisper.cmd a la main pour voir l'erreur." }
