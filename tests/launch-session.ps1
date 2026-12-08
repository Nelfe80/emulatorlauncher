param([Parameter(Mandatory=$true)][string]$Launcher)
$ErrorActionPreference = 'Stop'
$exe = (Resolve-Path $Launcher).Path
$bin = Split-Path $exe
[void][Reflection.Assembly]::LoadFrom((Join-Path $bin 'Newtonsoft.Json.dll'))
$common = [Reflection.Assembly]::LoadFrom((Join-Path $bin 'EmulatorLauncher.Common.dll'))
$assembly = [Reflection.Assembly]::LoadFrom($exe)
$type = $assembly.GetType('EmulatorLauncher.LaunchSession', $true)
$configType = $common.GetType('EmulatorLauncher.Common.FileFormats.ConfigFile', $true)
$instance = [Reflection.BindingFlags]'Instance,NonPublic'
$root = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'RetroBat/launch-sessions'
[void][IO.Directory]::CreateDirectory($root)
$tmp = Join-Path $env:TEMP ('launch-session-test-' + [Guid]::NewGuid().ToString('N'))
[void][IO.Directory]::CreateDirectory($tmp)
$ids = @()
function Check-Failure([scriptblock]$Run) {
    try { & $Run } catch { return }
    throw 'Expected a rejected session'
}
try {
    $rom = Join-Path $tmp 'Example.rom'
    $real = Join-Path $tmp 'testcore_libretro.dll'
    $base = Join-Path $tmp 'retroarch.cfg'
    [IO.File]::WriteAllText($rom,'fixture')
    [IO.File]::WriteAllText($real,'core fixture')
    [IO.File]::WriteAllText($base,'original')
    foreach ($role in @('host','client')) {
        $id = [Guid]::NewGuid().ToString('N')
        $ids += $id
        $prefix = Join-Path $root $id
        $opts = @{'netplay.nickname'='Pad';'rewind'='0'}
        if ($role -eq 'host') { $opts['netplay.port']='55000'; $opts['netplay_public_announce']='false' }
        else { $opts['netplayip']='127.0.0.1'; $opts['netplayport']='55000' }
        $payload = @{version=1;sessionId=$id;system='nes';rom=$rom;emulator='libretro';core='testcore';role=$role;
            ports=@(2,12);requireProxy=$true;options=$opts}
        [IO.File]::WriteAllText("$prefix.json",($payload | ConvertTo-Json -Compress))
        $s = [Activator]::CreateInstance($type,$instance,$null,[object[]]@($id),$null)
        $type.GetMethod('Claim',$instance).Invoke($s,$null)
        if ((Test-Path "$prefix.json") -or (Test-Path "$prefix.claimed.json")) { throw 'Manifest was not consumed' }
        $duplicate = Start-Process $exe -ArgumentList "-launchsession $id" -PassThru -Wait
        if ($duplicate.ExitCode -eq 0 -or (Test-Path "$prefix.finished.json")) { throw 'Duplicate was not rejected independently' }
        $settings = [Activator]::CreateInstance($configType)
        $cli = [Activator]::CreateInstance($configType)
        $cli.set_Item('system','invalid')
        $cli.set_Item('rom',$rom)
        Check-Failure { $type.GetMethod('Apply',$instance).Invoke($s,@($settings,$cli)) }
        $cli.set_Item('system','nes')
        $cli.set_Item('rom',(Join-Path $tmp 'Other.rom'))
        Check-Failure { $type.GetMethod('Apply',$instance).Invoke($s,@($settings,$cli)) }
        $cli.set_Item('rom',$rom)
        $settings.set_Item('core','wrong-default')
        $type.GetMethod('Apply',$instance).Invoke($s,@($settings,$cli))
        if ($settings.get_Item('core') -ne 'testcore' -or $settings.get_Item('netplaymode') -ne $role -or
            $settings.get_Item('netplay_custom_slot') -ne '2_12') { throw 'A required setting was lost' }
        $validate = $type.GetMethod('CheckCore',$instance)
        Check-Failure { $validate.Invoke($s,[string[]]@('other',$real,$real)) }
        Check-Failure { $validate.Invoke($s,[string[]]@('testcore',$real,$real)) }
        $proxy = Join-Path $tmp 'proxy.dll'
        [IO.File]::WriteAllText($proxy,'proxy fixture')
        $validate.Invoke($s,[string[]]@('testcore',$real,$proxy))
        $config = [Activator]::CreateInstance($configType)
        $config.set_Item('rewind_enable','true')
        $config.set_Item('netplay_request_device_p9','true')
        $private = $type.GetMethod('SaveConfig',$instance).Invoke($s,[object[]]@($config,$tmp.PSObject.BaseObject))
        if ($config.get_Item('rewind_enable') -ne 'false' -or $config.get_Item('netplay_request_device_p9') -ne 'false' -or
            $config.get_Item('netplay_request_device_p12') -ne 'true' -or !(Test-Path $private)) { throw 'Invalid private config' }
        $recover = $type.GetMethod('RecoverConfigs',[Reflection.BindingFlags]'Static,NonPublic')
        $orphan = Join-Path $tmp ('.launch-' + [guid]::NewGuid().ToString('N') + '.cfg')
        [IO.File]::WriteAllText($orphan,'orphan')
        [IO.File]::WriteAllText("$orphan.owner",'')
        $recover.Invoke($null,[string[]]@($tmp))
        if ((Test-Path $orphan) -or (Test-Path "$orphan.owner") -or !(Test-Path $private)) { throw 'Incorrect orphan recovery' }
        $type.GetMethod('Starting',$instance).Invoke($s,$null)
        $receipt = Get-Content "$prefix.started.json" -Raw | ConvertFrom-Json
        $claim = Get-Content "$prefix.claimed-pid.json" -Raw | ConvertFrom-Json
        if ($receipt.launcherPid -ne $PID -or $receipt.sessionId -ne $id -or $receipt.role -ne $role -or
            $receipt.core -ne 'testcore' -or ($receipt.ports -join '_') -ne '2_12' -or
            $claim.launcherStartTimeUtc -ne $receipt.launcherStartTimeUtc -or $claim.launcherPid -ne $PID) { throw 'Incorrect receipt' }
        $type.GetMethod('Finish',$instance).Invoke($s,$null)
        if ((Test-Path $private) -or (Test-Path "$private.owner") -or !(Test-Path "$prefix.finished.json") -or [IO.File]::ReadAllText($base) -ne 'original') { throw 'Unexpected state after session' }
    }
    foreach ($scenario in @('expired','malformed','duplicate-port','unknown-option')) {
        $id = [Guid]::NewGuid().ToString('N')
        $ids += $id
        $prefix = Join-Path $root $id
        $payload.sessionId = $id
        $payload.ports = if ($scenario -eq 'duplicate-port') { @(12,12) } else { @(2,12) }
        if ($scenario -eq 'unknown-option') { $payload.options['global.netplay']='true' }
        $body = if ($scenario -eq 'malformed') { '{"' } else { $payload | ConvertTo-Json -Compress }
        [IO.File]::WriteAllText("$prefix.json",$body)
        if ($scenario -eq 'expired') { [IO.File]::SetLastWriteTimeUtc("$prefix.json",[DateTime]::UtcNow.AddMinutes(-10)) }
        $proc = Start-Process $exe -ArgumentList "-launchsession $id" -PassThru -Wait
        $finished = Get-Content "$prefix.finished.json" -Raw | ConvertFrom-Json
        if ($proc.ExitCode -eq 0 -or $finished.exitCode -ne $proc.ExitCode -or $finished.launcherPid -ne $proc.Id -or
            (Test-Path "$prefix.started.json") -or (Test-Path "$prefix.claimed.json")) { throw "Failed closed: $scenario" }
    }
} catch {
    Write-Host $_.ScriptStackTrace
    throw
} finally {
    Remove-Item -LiteralPath $tmp -Force -Recurse
    foreach ($id in $ids) { Get-ChildItem -LiteralPath $root -Filter "$id.*" | Remove-Item -Force }
}
