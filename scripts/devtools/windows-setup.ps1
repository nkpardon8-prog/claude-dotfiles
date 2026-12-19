# One-time setup of a Windows devtools host. Run in an ADMIN PowerShell on the Windows machine while
# the user who will own the browser is signed in. Safe to re-run. See commands/devtools.md "Devtools host".
param([Parameter(Mandatory = $true)][string]$PublicKey)
$ErrorActionPreference = 'Stop'

Write-Host '1/5 Chrome and Node'
foreach ($id in 'Google.Chrome', 'OpenJS.NodeJS.LTS') {
  winget install --id $id -e --silent --accept-package-agreements --accept-source-agreements --scope machine
  if ($LASTEXITCODE -ne 0 -and $LASTEXITCODE -ne -1978335189) { throw "winget $id failed ($LASTEXITCODE)" }  # -1978335189 = already installed
}
$env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' + [Environment]::GetEnvironmentVariable('Path', 'User')

Write-Host '2/5 ssh login key'
$user = [Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = (New-Object Security.Principal.WindowsPrincipal $user).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if ($isAdmin) {
  $keys = 'C:\ProgramData\ssh\administrators_authorized_keys'
} else {
  New-Item -ItemType Directory -Force "$env:USERPROFILE\.ssh" | Out-Null
  $keys = "$env:USERPROFILE\.ssh\authorized_keys"
}
if (-not (Test-Path $keys) -or -not (Select-String -Path $keys -SimpleMatch $PublicKey -Quiet)) { Add-Content -Path $keys -Value $PublicKey }
if ($isAdmin) { icacls $keys /inheritance:r /grant 'Administrators:F' /grant 'SYSTEM:F' | Out-Null }

Write-Host '3/5 ssh server on, reachable from Tailscale only'
Set-Service sshd -StartupType Automatic; Start-Service sshd
Get-NetFirewallRule -Name 'OpenSSH-Server-In-TCP' -ErrorAction SilentlyContinue | Set-NetFirewallRule -RemoteAddress '100.64.0.0/10'

Write-Host '4/5 agent Chrome (clean profile, debug port on 127.0.0.1 only)'
New-Item -ItemType Directory -Force 'C:\devtools\chrome-profile' | Out-Null
$chrome = 'C:\Program Files\Google\Chrome\Application\chrome.exe'
$chromeArgs = '--remote-debugging-port=9222 --user-data-dir=C:\devtools\chrome-profile --no-first-run --no-default-browser-check'
$action = New-ScheduledTaskAction -Execute $chrome -Argument $chromeArgs
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user.Name
$principal = New-ScheduledTaskPrincipal -UserId $user.Name -LogonType Interactive
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0 -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'devtools-chrome' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null

# Started over ssh before the MCP; it must print NOTHING to stdout (stdout is the MCP stream).
@'
$up = { try { Invoke-RestMethod -TimeoutSec 3 'http://127.0.0.1:9222/json/version' | Out-Null; $true } catch { $false } }
if (& $up) { exit 0 }
schtasks /run /tn devtools-chrome | Out-Null
for ($i = 0; $i -lt 20; $i++) { Start-Sleep 1; if (& $up) { exit 0 } }
[Console]::Error.WriteLine('devtools host: Chrome did not answer on 9222. Is the browser user signed in to Windows?')
exit 1
'@ | Set-Content -Encoding ASCII 'C:\devtools\ensure-chrome.ps1'

Write-Host '5/5 warm the MCP package and start Chrome'
npx.cmd -y chrome-devtools-mcp@latest --version
schtasks /run /tn devtools-chrome | Out-Null
Write-Host "DONE. ssh user: $($user.Name)  admin: $isAdmin"
