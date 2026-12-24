# On a Windows worker that is also a devtools host: while an agent is connected to its debug Chrome, the
# worker takes no new pool jobs (its Linux share file says off); running jobs finish. Taking jobs again
# starts HoldSeconds after the last connection closes. A share file with any other text is the owner's: left alone.
#   -Install   register and start the task rd-browser-first (starts at boot, restarted within 5 minutes)
param([switch]$Install, [string]$Distro = 'Ubuntu-24.04', [int]$Port = 9222, [int]$HoldSeconds = 120)
$ProgressPreference = 'SilentlyContinue'
if ($Install) {
  $a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument "-NoProfile -ExecutionPolicy Bypass -File `"$PSCommandPath`" -Distro $Distro -Port $Port -HoldSeconds $HoldSeconds"
  $t = @((New-ScheduledTaskTrigger -AtStartup),
         (New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 5)))
  $s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)
  $p = New-ScheduledTaskPrincipal -UserId ([Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType S4U -RunLevel Highest
  Stop-ScheduledTask rd-browser-first -ErrorAction SilentlyContinue
  Register-ScheduledTask -TaskName rd-browser-first -Action $a -Trigger $t -Settings $s -Principal $p -Force | Out-Null
  Start-ScheduledTask rd-browser-first
  return
}
$off = 'f=$HOME/rr/share; [ -e $f ] || { echo off > $f.new && mv $f.new $f; }'
$on  = 'f=$HOME/rr/share; [ "$(cat $f 2>/dev/null)" = off ] && rm -f $f; true'
function Set-Share([string]$sh) {
  $b = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($sh))
  & wsl.exe -d $Distro -u rd -- sh -c "echo $b | base64 -d | sh" | Out-Null
  $LASTEXITCODE -eq 0
}
$closed = $null
$last = (Get-Date).AddSeconds(-$HoldSeconds - 1)
while ($true) {
  if (Get-NetTCPConnection -LocalPort $Port -State Established -ErrorAction SilentlyContinue) { $last = Get-Date }
  $want = ((Get-Date) - $last).TotalSeconds -lt $HoldSeconds
  if ($want -ne $closed) {
    $cmd = if ($want) { $off } else { $on }
    if (Set-Share $cmd) { $closed = $want }
  }
  Start-Sleep -Seconds 10
}
