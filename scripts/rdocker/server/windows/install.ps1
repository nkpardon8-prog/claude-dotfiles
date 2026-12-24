# Makes this Windows PC a worker of our compute pool: Ubuntu inside Windows (WSL2), reachable over Tailscale.
# Safe to run again: it carries on where it stopped. It deletes nothing.
# serve.py fills in the name and the Linux half, and prints the line to paste on the PC.
function Install-PoolWorker {
  $ErrorActionPreference = 'Continue'
  $env:WSL_UTF8 = '1'
  $Name = '@NAME@'; $LinuxSetup = '@LINUX_SETUP@'; $Distro = 'Ubuntu-24.04'
  $State = "$env:ProgramData\rdocker-worker"
  function Say($m) { Write-Host "`n== $m" -ForegroundColor Cyan }
  function Stop-Here($m) { Write-Host "`nSTOPPED: $m" -ForegroundColor Yellow }

  $me = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
  if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Stop-Here 'open PowerShell with "Run as administrator" and paste the same line again.'; return }

  $os = Get-CimInstance Win32_OperatingSystem; $cs = Get-CimInstance Win32_ComputerSystem
  $cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
  $ram = [math]::Round($cs.TotalPhysicalMemory / 1GB); $free = [math]::Round((Get-PSDrive C).Free / 1GB)
  Say "This PC: $($os.Caption) (build $($os.BuildNumber)), $($cpu.Name.Trim()), $($cs.NumberOfLogicalProcessors) threads, $ram GB RAM, $free GB free on C:"
  if ([int]$os.BuildNumber -lt 19041) { Stop-Here 'this Windows is too old for WSL2. Run Windows Update first.'; return }
  if (-not [Environment]::Is64BitOperatingSystem -or $cpu.Architecture -ne 9) { Stop-Here 'this needs a 64-bit Intel or AMD PC.'; return }
  if ($free -lt 60) { Stop-Here "only $free GB free on C:. It needs at least 60 GB."; return }
  if (-not $cs.HypervisorPresent -and -not $cpu.VirtualizationFirmwareEnabled) {
    Stop-Here 'virtualization is off. Restart into the BIOS, turn on "Virtualization Technology" (Intel) or "SVM" (AMD), then paste the same line again.'; return }

  $pending = Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending'
  if ($pending -and -not (Test-Path "$State\made")) {      # Linux support reads "Enabled" but stays off until the update is finished
    Stop-Here 'Windows has a half-installed update. Choose Start > Power > "Update and restart" (or Restart if it is not offered), then paste the same line again.'; return }

  Say 'Turning on Linux support in Windows'
  $restart = $false
  foreach ($f in 'VirtualMachinePlatform', 'Microsoft-Windows-Subsystem-Linux') {
    if ((Get-WindowsOptionalFeature -Online -FeatureName $f).State -ne 'Enabled') {
      $r = Enable-WindowsOptionalFeature -Online -FeatureName $f -All -NoRestart -WarningAction SilentlyContinue
      if (-not $r) { Stop-Here "Windows could not turn on $f (see the error above)."; return }
      if ((Get-WindowsOptionalFeature -Online -FeatureName $f).State -ne 'Enabled' -or $r.RestartNeeded) { $restart = $true }
    }
  }
  if ($restart) { Stop-Here 'this is expected. RESTART this PC, then paste the same line again.'; return }

  function Test-FullWsl { wsl.exe --version *> $null; $LASTEXITCODE -eq 0 }      # the stub in older Windows 10 only prints help
  if (-not (Test-FullWsl)) {
    Say 'Installing the full Linux add-on from Microsoft'
    wsl.exe --install --no-distribution --web-download
    if (-not (Test-FullWsl)) {
      Say 'Using the Microsoft installer instead'
      [Net.ServicePointManager]::SecurityProtocol = 'Tls12'; $ProgressPreference = 'SilentlyContinue'
      $rel = Invoke-RestMethod 'https://api.github.com/repos/microsoft/WSL/releases/latest'
      $msi = $rel.assets | Where-Object name -like 'wsl.*.x64.msi' | Select-Object -First 1
      if (-not $msi) { Stop-Here 'could not find the Microsoft WSL installer.'; return }
      $file = "$env:TEMP\$($msi.name)"; Invoke-WebRequest -UseBasicParsing $msi.browser_download_url -OutFile $file
      $sig = Get-AuthenticodeSignature $file
      if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch 'O=Microsoft Corporation') { Stop-Here "the WSL installer is not signed by Microsoft ($($sig.Status))."; return }
      $r = Start-Process msiexec.exe -ArgumentList "/i `"$file`" /qn /norestart" -Wait -PassThru
      Write-Host "installer $($msi.name) exit $($r.ExitCode)"
      if ($r.ExitCode -notin 0, 3010) { Stop-Here "the WSL installer failed with code $($r.ExitCode)."; return }
      if ($r.ExitCode -eq 3010 -or -not (Test-FullWsl)) { Stop-Here 'this is expected. RESTART this PC, then paste the same line again.'; return }
    }
    wsl.exe --version
    Stop-Here 'this is expected. RESTART this PC, then paste the same line again.'; return
  }

  New-Item -ItemType Directory -Force $State | Out-Null
  $have = @(wsl.exe --list --quiet) | ForEach-Object { "$_".Trim() }
  if (($have -contains $Distro) -and -not (Test-Path "$State\made")) {
    Stop-Here "$Distro is already on this PC and I did not install it, so I am leaving it alone. Tell Claude."; return }
  if ($have -notcontains $Distro) {
    Say 'Installing Ubuntu (a few minutes)'
    wsl.exe --update --web-download
    wsl.exe --set-default-version 2
    New-Item -ItemType File -Force "$State\made" | Out-Null
    wsl.exe --install -d $Distro --no-launch --web-download
    if ($LASTEXITCODE -ne 0) { wsl.exe --install -d $Distro --no-launch }
  }
  wsl.exe -d $Distro -u root -e true
  if ($LASTEXITCODE -ne 0) {      # the older Store package registers itself only when its own program runs
    if (Get-Command ubuntu2404.exe -ErrorAction SilentlyContinue) { ubuntu2404.exe install --root }
    wsl.exe -d $Distro -u root -e true
    if ($LASTEXITCODE -ne 0) { Stop-Here 'Ubuntu did not start (see the error above). Send Claude a photo of it.'; return }
  }

  Say 'Giving Linux most of the memory'
  $keep = [math]::Max(5, [math]::Ceiling($ram * 0.15)); $cfg = "$env:USERPROFILE\.wslconfig"
  $want = "[wsl2]`r`nmemory=$([math]::Max(4, $ram - $keep))GB`r`nswap=8GB`r`nvmIdleTimeout=-1`r`n"
  if ((Test-Path $cfg) -and ((Get-Content $cfg -Raw) -ne $want)) { Copy-Item $cfg "$cfg.before-pool-$(Get-Date -Format yyyyMMddHHmmss)" }
  [IO.File]::WriteAllText($cfg, $want)
  wsl.exe -d $Distro -u root -e bash -c "printf '[boot]\nsystemd=true\n' > /etc/wsl.conf"
  $others = @(wsl.exe --list --running --quiet) | ForEach-Object { "$_".Trim() } | Where-Object { $_ -and $_ -ne $Distro }
  if ($others) { wsl.exe --terminate $Distro; Write-Host "The memory setting starts after the next restart ($($others -join ', ') is in use)." }
  else { wsl.exe --shutdown }

  Say 'Keeping it awake and running'
  powercfg.exe /change standby-timeout-ac 0
  powercfg.exe /change hibernate-timeout-ac 0
  $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
  $act = New-ScheduledTaskAction -Execute 'conhost.exe' -Argument "--headless wsl.exe -d $Distro -u root -e sleep infinity"
  $set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
  Register-ScheduledTask -TaskName 'rdocker-worker' -Force -Action $act -Settings $set `
    -Trigger (New-ScheduledTaskTrigger -AtLogOn -User $user) `
    -Principal (New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited) | Out-Null
  Start-ScheduledTask -TaskName 'rdocker-worker'
  Start-Sleep -Seconds 8

  Say 'Setting up Linux and Tailscale. When a link appears, open it and sign in.'
  wsl.exe -d $Distro -u root -e bash -c "echo $LinuxSetup | base64 -d > /root/pool-worker.sh && bash /root/pool-worker.sh $Name"
  if ($LASTEXITCODE -ne 0) { Stop-Here 'the Linux part did not finish (see above). Paste the same line again, or send Claude a photo.'; return }
  Say 'DONE. Tell Claude: "it says done". Leave this PC on and signed in to Windows.'
}
Install-PoolWorker
