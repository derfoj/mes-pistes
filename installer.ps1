# Installe Mes Pistes sous Windows : deux environnements Python et quatre modèles.
# A lancer depuis ce dossier :  powershell -ExecutionPolicy Bypass -File installer.ps1
# Prerequis : uv (https://docs.astral.sh/uv/) et ffmpeg dans le PATH.
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

function Lancer {
    param([string]$Programme, [string[]]$Options)
    & $Programme @Options
    if ($LASTEXITCODE -ne 0) { throw "$Programme a echoue (code $LASTEXITCODE)." }
}

foreach ($outil in 'uv', 'ffmpeg') {
    if (-not (Get-Command $outil -ErrorAction SilentlyContinue)) { throw "Il manque $outil. Installe-le, puis relance." }
}

$carte = [bool](Get-Command nvidia-smi -ErrorAction SilentlyContinue)
$index = if ($carte) { 'https://download.pytorch.org/whl/cu132' } else { 'https://download.pytorch.org/whl/cpu' }
Write-Host $(if ($carte) { 'Carte NVIDIA trouvee.' } else { 'Pas de carte NVIDIA : les separations seront lentes.' })

# Demucs et BS-RoFormer ont chacun leur environnement.
foreach ($nom in 'venv', 'venv-roformer') {
    if (-not (Test-Path "$nom\Scripts\python.exe")) { Lancer uv @('venv', '--python', '3.11', $nom) }
}
Lancer uv @('pip', 'install', '--python', 'venv\Scripts\python.exe', 'torch==2.16.0', '--index-url', $index)
Lancer uv @('pip', 'install', '--python', 'venv\Scripts\python.exe', 'demucs==4.1.0', 'numpy')
Lancer uv @('pip', 'install', '--python', 'venv-roformer\Scripts\python.exe', 'torch==2.16.0', 'torchvision', '--index-url', $index)
Lancer uv @('pip', 'install', '--python', 'venv-roformer\Scripts\python.exe', 'audio-separator==0.49.2', 'onnxruntime', 'librosa==0.11.0', 'soundfile')

# Demucs telecharge son modele tout seul a la premiere separation.
New-Item -ItemType Directory -Force modeles | Out-Null
$env:PATH = "$PSScriptRoot\venv-roformer\Scripts;$env:PATH"
if (-not (Test-Path 'modeles\BS-Roformer-SW.ckpt')) {
    Lancer audio-separator @('--download_model_only', '-m', 'BS-Roformer-SW.ckpt', '--model_file_dir', 'modeles')
}

$source = 'https://huggingface.co/anvuew'
$voix = @(
    @{ Nom = 'dereverb_bs_roformer_anvuew'
       Base = "$source/dereverb_bs_roformer/resolve/bd5c6b55a429b4b74ce85fe5dcb690cfe36d91ec"
       Poids = 'dereverb_bs_roformer_anvuew_sdr_22.5050.ckpt'; Config = 'config.yaml'
       Empreinte = 'b4dfa4c4aa251c0afc303e5d512d904a1c2255e51d8d0dbfbddb18d740563d42' },
    @{ Nom = 'bs_roformer_karaoke_anvuew'
       Base = "$source/karaoke_bs_roformer/resolve/0d4423d42e12cf2ba39ae09171028507b8a2a7be"
       Poids = 'karaoke_bs_roformer_anvuew.ckpt'; Config = 'karaoke_bs_roformer_anvuew.yaml'
       Empreinte = '206d04757cb5f75ca3b55f8a0a48f5c26aa2351d4ff3c7adbfc9affa30ea3ae4' }
)
foreach ($m in $voix) {
    $f = "modeles\$($m.Nom)"
    if (Test-Path "$f.ckpt") { continue }
    Lancer curl.exe @('-sSL', '--fail', '-o', "$f.yaml", "$($m.Base)/$($m.Config)")
    Lancer curl.exe @('-L', '--fail', '-o', "$f.part", "$($m.Base)/$($m.Poids)")
    if ((Get-FileHash "$f.part" -Algorithm SHA256).Hash -ne $m.Empreinte) {
        Remove-Item "$f.part"
        throw "Le modele $($m.Nom) est abime ou a change. Relance l'installation."
    }
    Move-Item "$f.part" "$f.ckpt"
}

Write-Host "`nC'est pret. Double-clique sur app\Lancer Mes Pistes.bat"
