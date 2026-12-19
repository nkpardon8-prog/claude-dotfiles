# Desktop control for a Windows devtools host: whole-screen screenshots and real mouse/keyboard input.
# Runs in the signed-in user's session (logon task 'devtools-desktop'); a process started straight from
# ssh lives in the hidden service session and can neither see nor touch the desktop. Listens on
# 127.0.0.1:8765 only; agents reach it through ssh (scripts/devtools/desk). See commands/devtools.md.
#   GET /shot?w=<max width>&q=<jpeg quality>   JPEG of the whole screen (header X-Screen: <w>x<h>)
#   GET /click?x=&y=&sw=&button=left|right&double=1   x,y in a screenshot sw px wide (no sw: screen px)
#   GET /move?x=&y=   /scroll?x=&y=&delta=<+up/-down notches>
#   GET /type?text=<url-encoded>   /key?keys=<SendKeys combo, e.g. ^c {ENTER} %{F4}>
#   GET /ping
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing, System.Windows.Forms, System.Web
Add-Type @'
using System; using System.Runtime.InteropServices;
public static class DeskNative {
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, uint dx, uint dy, int data, UIntPtr extra);
}
'@
[DeskNative]::SetProcessDPIAware() | Out-Null

function Send-Mouse([int]$x, [int]$y, [string]$button, [bool]$double) {
  [DeskNative]::SetCursorPos($x, $y) | Out-Null
  $down, $up = if ($button -eq 'right') { 0x0008, 0x0010 } else { 0x0002, 0x0004 }
  foreach ($i in 1..($(if ($double) { 2 } else { 1 }))) {
    [DeskNative]::mouse_event($down, 0, 0, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 30
    [DeskNative]::mouse_event($up, 0, 0, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 60
  }
}

function Get-Shot([int]$maxW, [long]$quality) {
  $b = [System.Windows.Forms.SystemInformation]::VirtualScreen
  $bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height
  $g = [System.Drawing.Graphics]::FromImage($bmp); $g.CopyFromScreen($b.Left, $b.Top, 0, 0, $bmp.Size); $g.Dispose()
  if ($maxW -gt 0 -and $b.Width -gt $maxW) {
    $h = [int]($b.Height * $maxW / $b.Width)
    $small = New-Object System.Drawing.Bitmap $bmp, $maxW, $h; $bmp.Dispose(); $bmp = $small
  }
  $enc = [System.Drawing.Imaging.ImageCodecInfo]::GetImageEncoders() | Where-Object MimeType -eq 'image/jpeg'
  $ps = New-Object System.Drawing.Imaging.EncoderParameters 1
  $ps.Param[0] = New-Object System.Drawing.Imaging.EncoderParameter ([System.Drawing.Imaging.Encoder]::Quality), $quality
  $ms = New-Object System.IO.MemoryStream; $bmp.Save($ms, $enc, $ps); $bmp.Dispose()
  return @{ bytes = $ms.ToArray(); screen = "$($b.Width)x$($b.Height)" }
}

function Send-Reply($stream, [int]$code, [string]$type, [byte[]]$body, [string]$extra = '') {
  $head = "HTTP/1.1 $code OK`r`nContent-Type: $type`r`nContent-Length: $($body.Length)`r`n$extra" + "Connection: close`r`n`r`n"
  $hb = [Text.Encoding]::ASCII.GetBytes($head); $stream.Write($hb, 0, $hb.Length); $stream.Write($body, 0, $body.Length)
}

$listener = New-Object System.Net.Sockets.TcpListener ([Net.IPAddress]::Loopback), 8765
$listener.Start()
while ($true) {
  $client = $listener.AcceptTcpClient()
  try {
    $stream = $client.GetStream()
    $line = (New-Object System.IO.StreamReader $stream).ReadLine()
    $uri = [Uri]("http://x" + $line.Split(' ')[1])
    $q = [System.Web.HttpUtility]::ParseQueryString($uri.Query)
    $text = 'ok'; $sent = $false
    $sx = 1.0; if ($q['sw']) { $sx = [System.Windows.Forms.SystemInformation]::VirtualScreen.Width / [double]$q['sw'] }
    $X = [int]([double]$q['x'] * $sx); $Y = [int]([double]$q['y'] * $sx)
    switch ($uri.AbsolutePath) {
      '/ping'   { }
      '/shot'   { $s = Get-Shot ([int]($q['w'] | ForEach-Object { if ($_) { $_ } else { 1600 } })) ([long]($q['q'] | ForEach-Object { if ($_) { $_ } else { 60 } }))
                  Send-Reply $stream 200 'image/jpeg' $s.bytes "X-Screen: $($s.screen)`r`n"; $sent = $true }
      '/click'  { Send-Mouse $X $Y $q['button'] ($q['double'] -eq '1') }
      '/move'   { [DeskNative]::SetCursorPos($X, $Y) | Out-Null }
      '/scroll' { [DeskNative]::SetCursorPos($X, $Y) | Out-Null
                  $n = [int]$q['delta']  # one wheel event per notch: Notepad turns one big delta into a single step
                  if ($n -ne 0) { foreach ($i in 1..[math]::Abs($n)) { [DeskNative]::mouse_event(0x0800, 0, 0, 120 * [math]::Sign($n), [UIntPtr]::Zero); Start-Sleep -Milliseconds 15 } } }
      '/type'   { [System.Windows.Forms.SendKeys]::SendWait(($q['text'] -replace '([+^%~(){}\[\]])', '{$1}')) }
      '/key'    { [System.Windows.Forms.SendKeys]::SendWait($q['keys']) }
      default   { $text = 'unknown path' }
    }
    if (-not $sent) { Send-Reply $stream ($(if ($text -eq 'ok') { 200 } else { 404 })) 'text/plain' ([Text.Encoding]::UTF8.GetBytes($text)) }
  } catch {
    try { Send-Reply $stream 500 'text/plain' ([Text.Encoding]::UTF8.GetBytes($_.Exception.Message)) } catch { }
  } finally { $client.Close() }
}
