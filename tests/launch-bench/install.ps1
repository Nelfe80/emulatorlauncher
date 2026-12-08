$ErrorActionPreference = 'Stop'
$root = Join-Path $env:RUNNER_TEMP 'launch-bench'
New-Item -ItemType Directory -Path $root -Force | Out-Null
$archive = Join-Path $root 'retrobat.7z'
$release = 'https://github.com/RetroBat-Official/retrobat/releases/download/8.4.1/RetroBat-v8.4.1-stable-win64-setup_7z.exe'
$installer = Join-Path $root 'installer.exe'
curl.exe -fsSL --retry 3 --output $installer $release
if ($LASTEXITCODE -ne 0) { throw 'RetroBat release download failed.' }
if ((Get-FileHash $installer -Algorithm SHA256).Hash -ne '7e602df2a1d40e4886290150be280c88df7da28d6d261cfa4ca56a2dbe4bf419') { throw 'Unexpected RetroBat installer checksum.' }
# The official 8.4.1 SFX has a PE loader followed by a 7z payload at this offset.
$src = [IO.File]::OpenRead($installer)
$dest = [IO.File]::Create($archive)
try {
    $null = $src.Seek(2650624, [IO.SeekOrigin]::Begin)
    $src.CopyTo($dest)
} finally { $dest.Dispose(); $src.Dispose() }
Remove-Item -LiteralPath $installer
$parts = @('emulationstation/*','emulators/retroarch/*.dll','emulators/retroarch/retroarch.exe',
    'emulators/retroarch/cores/fceumm_libretro.dll','emulators/retroarch/cores/nestopia_libretro.dll',
    'emulators/retroarch/*.cfg','emulators/retroarch/info/fceumm_libretro.info','emulators/retroarch/info/nestopia_libretro.info',
    'system/configgen/*','system/resources/*','system/shaders/*','system/templates/emulationstation/*','system/version.info','retrobat.ini')
& 7z x $archive "-o$root/host" -y -bso0 -bsp0 @parts
if ($LASTEXITCODE -ne 0) { throw "7z extraction failed ($LASTEXITCODE)." }
Remove-Item -LiteralPath $archive
Get-Item "$root/host/emulationstation/emulatorLauncher.exe","$root/host/emulators/retroarch/retroarch.exe","$root/host/emulators/retroarch/cores/fceumm_libretro.dll" | Select-Object Name,Length
