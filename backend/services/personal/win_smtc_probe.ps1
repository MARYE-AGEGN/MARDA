$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
    $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
function Await($WinRtTask, $ResultType) {
    $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
    $netTask = $asTask.Invoke($null, @($WinRtTask))
    $netTask.Wait(2500) | Out-Null
    $netTask.Result
}
[Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager,Windows.Media.Control,ContentType=WindowsRuntime] | Out-Null
$mgr = Await ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager]::RequestAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionManager])
if ($null -eq $mgr) {
    Write-Output '{"active":false}'
    exit 0
}
$sess = $mgr.GetCurrentSession()
if ($null -eq $sess) {
    Write-Output '{"active":false}'
    exit 0
}
$props = Await ($sess.TryGetMediaPropertiesAsync()) ([Windows.Media.Control.GlobalSystemMediaTransportControlsSessionMediaProperties])
$pb = $sess.GetPlaybackInfo()
$tl = $sess.GetTimelineProperties()
$status = if ($pb) { $pb.PlaybackStatus.ToString() } else { 'Unknown' }
$pos = if ($tl) { [math]::Round($tl.Position.TotalSeconds, 1) } else { 0 }
$dur = if ($tl) { [math]::Round($tl.EndTime.TotalSeconds, 1) } else { 0 }
$out = [PSCustomObject]@{
    active       = $true
    app          = [string]$sess.SourceAppUserModelId
    title        = if ($props) { [string]$props.Title } else { '' }
    artist       = if ($props) { [string]$props.Artist } else { '' }
    album        = if ($props) { [string]$props.AlbumTitle } else { '' }
    status       = $status
    position_sec = $pos
    duration_sec = $dur
}
Write-Output ($out | ConvertTo-Json -Compress)
