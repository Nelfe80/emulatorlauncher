param([Parameter(Mandatory=$true)][string]$Launcher)
$ErrorActionPreference = 'Stop'
$exe = (Resolve-Path $Launcher).Path
$common = [Reflection.Assembly]::LoadFrom((Join-Path (Split-Path $exe) 'EmulatorLauncher.Common.dll'))
$assembly = [Reflection.Assembly]::LoadFrom($exe)
$generator = $assembly.GetType('EmulatorLauncher.Libretro.LibRetroGenerator', $true)
$method = $generator.GetMethod('ConfigureNetplayDevices', [Reflection.BindingFlags]'Static,NonPublic')
$configType = $common.GetType('EmulatorLauncher.Common.FileFormats.ConfigFile', $true)
$config = [Activator]::CreateInstance($configType)
$opts = [Activator]::CreateInstance($configType)
$opts.set_Item('netplaymode','host')
$opts.set_Item('netplay_device_layout','custom_slot')
foreach ($slots in @('2_12','2')) {
    $opts.set_Item('netplay_custom_slot',$slots)
    $method.Invoke($null, @($config,$opts))
    foreach ($port in 1..16) {
        $expected = if ($slots.Split('_') -contains [string]$port) { 'true' } else { 'false' }
        if ($config.get_Item("netplay_request_device_p$port") -cne $expected) {
            throw "custom_slot $slots left port $port in an unexpected state"
        }
    }
}
