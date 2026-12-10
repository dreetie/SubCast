# SubCast installer for Windows 10/11 (no admin needed, except for the optional firewall rule)
param([switch]$Uninstall)
$ErrorActionPreference = 'Continue'
$App   = Split-Path -Parent $MyInvocation.MyCommand.Path
$Venv  = Join-Path $App '.venv'
$Pyw   = Join-Path $Venv 'Scripts\pythonw.exe'
$Main  = Join-Path $App 'subcast.py'
$Icon  = Join-Path $App 'subcast.ico'
$Shell = New-Object -ComObject WScript.Shell
$Links = @(
  (Join-Path ([Environment]::GetFolderPath('Desktop')) 'SubCast.lnk'),
  (Join-Path $env:APPDATA 'Microsoft\Windows\SendTo\SubCast.lnk'),
  (Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs\SubCast.lnk')
)
$Exts = '.mkv','.mp4','.m4v','.avi','.mov','.webm','.ts','.m2ts','.wmv','.mpg','.mpeg','.flv'

function Say($t, $c = 'Gray') { Write-Host $t -ForegroundColor $c }

function Set-Firewall([bool]$add) {
  $cmds = 'netsh advfirewall firewall delete rule name="SubCast (Chromecast)" >nul 2>&1 & ' +
          'netsh advfirewall firewall delete rule name="SubCast (discovery)" >nul 2>&1'
  if ($add) {
    $cmds += ' & netsh advfirewall firewall add rule name="SubCast (Chromecast)" dir=in action=allow protocol=TCP localport=8642-8651 profile=private' +
             ' & netsh advfirewall firewall add rule name="SubCast (discovery)" dir=in action=allow protocol=UDP localport=5353 profile=private'
  }
  try {
    $p = Start-Process cmd.exe -ArgumentList "/c $cmds" -Verb RunAs -WindowStyle Hidden -Wait -PassThru
    return ($p.ExitCode -eq 0)
  } catch { return $false }
}

if ($Uninstall) {
  Say '== Removing SubCast ==' Cyan
  foreach ($l in $Links) { if (Test-Path $l) { Remove-Item $l -Force } }
  foreach ($e in $Exts) { Remove-Item "HKCU:\Software\Classes\SystemFileAssociations\$e\shell\SubCast" -Recurse -Force -ErrorAction SilentlyContinue }
  Set-Firewall $false | Out-Null
  if (Test-Path $Venv) { Remove-Item $Venv -Recurse -Force }
  Say 'Done. You can now delete the SubCast folder.' Green
  exit 0
}

Say '== SubCast installation ==' Cyan

# ---- 1. Python ----------------------------------------------------------
function Find-Python {
  $cands = @()
  if (Get-Command py -ErrorAction SilentlyContinue) { $cands += (& py -3 -c "import sys;print(sys.executable)") }
  try { $c = (Get-Command python -ErrorAction SilentlyContinue).Source; if ($c -and $c -notmatch 'WindowsApps') { $cands += $c } } catch {}
  $cands += Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue | Sort-Object FullName -Descending | ForEach-Object FullName
  $cands += Get-ChildItem "$env:ProgramFiles\Python3*\python.exe" -ErrorAction SilentlyContinue | ForEach-Object FullName
  foreach ($c in $cands) {
    if (-not $c -or -not (Test-Path $c)) { continue }
    $ok = & $c -c "import sys;print(int(sys.version_info>=(3,9)))" 2>$null
    if ($ok -eq '1') { return $c }
  }
  return $null
}
$py = Find-Python
if (-not $py) {
  Say '[1/4] Installing Python via winget...' Yellow
  if (-not (Get-Command winget -ErrorAction SilentlyContinue)) { Say 'winget is missing. Install Python 3.12 from https://www.python.org (tick "Add to PATH") and run install.bat again.' Red; exit 1 }
  winget install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements
  $py = Find-Python
  if (-not $py) { Say 'Python could not be installed automatically. Install it from https://www.python.org and run install.bat again.' Red; exit 1 }
}
Say "[1/4] Python found: $py" Green

# ---- 2. ffmpeg ------------------------------------------------------------
$ff = (Get-Command ffmpeg -ErrorAction SilentlyContinue)
if (-not $ff) { $ff = Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages\*FFmpeg*\*\bin\ffmpeg.exe" -ErrorAction SilentlyContinue | Select-Object -First 1 }
if (-not $ff -and -not (Test-Path (Join-Path $App 'ffmpeg\bin\ffmpeg.exe'))) {
  Say '[2/4] Installing ffmpeg via winget...' Yellow
  winget install -e --id Gyan.FFmpeg --silent --accept-package-agreements --accept-source-agreements
}
Say '[2/4] ffmpeg OK' Green

# ---- 3. venv + pychromecast ------------------------------------------------
Say '[3/4] Installing requirements (pychromecast)...' Yellow
if (-not (Test-Path $Pyw)) { & $py -m venv $Venv }
& (Join-Path $Venv 'Scripts\python.exe') -m pip install --disable-pip-version-check -q --upgrade -r (Join-Path $App 'requirements.txt')
if ($LASTEXITCODE -ne 0) { Say 'pip install failed - check your internet connection.' Red; exit 1 }
Say '[3/4] OK' Green

# ---- 4. shortcuts, right-click menu, firewall ------------------------------
foreach ($l in $Links) {
  New-Item -ItemType Directory -Force -Path (Split-Path $l) | Out-Null
  $s = $Shell.CreateShortcut($l)
  $s.TargetPath = $Pyw
  $s.Arguments = "`"$Main`""
  $s.WorkingDirectory = $App
  $s.IconLocation = $Icon
  $s.Description = 'Cast video with subtitles to your Chromecast'
  $s.Save()
}
foreach ($e in $Exts) {
  $k = "HKCU:\Software\Classes\SystemFileAssociations\$e\shell\SubCast"
  New-Item -Path "$k\command" -Force | Out-Null
  Set-ItemProperty -Path $k -Name '(default)' -Value 'Cast with subtitles (SubCast)'
  Set-ItemProperty -Path $k -Name 'Icon' -Value $Icon
  Set-ItemProperty -Path "$k\command" -Name '(default)' -Value "`"$Pyw`" `"$Main`" `"%1`""
}
Say '[4/4] Shortcuts created (desktop, Start, Send to, right-click).' Green

Say ''
Say 'The Chromecast must be able to fetch the video from this PC. That needs a' White
Say 'firewall rule (ports 8642-8651). Windows will ask for permission now.' White
if (Set-Firewall $true) { Say 'Firewall rule added.' Green }
else { Say 'Firewall rule NOT added. If Windows Firewall asks later, choose "Allow".' Yellow }

Say ''
Say 'Done! How to use SubCast:' Cyan
Say ' - double-click SubCast on your desktop, or'
Say ' - drag a video onto the SubCast icon, or'
Say ' - right-click a video > (Show more options) > Cast with subtitles.'
Say ''
$r = Read-Host 'Start SubCast now? (Y/n)'
if ($r -notmatch '^[nN]') { Start-Process $Pyw -ArgumentList "`"$Main`"" -WorkingDirectory $App }
