# Continue this project in a new Claude Code chat on this PC - one line, no Git needed:
#   powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://raw.githubusercontent.com/Aminehaouam/gmailpy/claude/great-brown-eyx5q1/start_claude.ps1 | iex"
# Downloads the project to %USERPROFILE%\gmailpy and starts Claude Code there with
# the handoff prompt. Without Claude Code: copies the prompt and opens the folder.

$ErrorActionPreference = "Stop"
$dest = Join-Path $env:USERPROFILE "gmailpy"
$zip = Join-Path $env:TEMP "gmailpy.zip"
$tmp = Join-Path $env:TEMP "gmailpy_src"
$prompt = "Read HANDOFF.md and continue this project. Start with the open Elektroniker check: my Bewerbungs_App_neu.html is in Desktop\bewsystem. Do not send e-mails or create Gmail drafts."

Write-Host "Downloading the project ..."
[Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
Invoke-WebRequest "https://codeload.github.com/Aminehaouam/gmailpy/zip/refs/heads/claude/great-brown-eyx5q1" -OutFile $zip -UseBasicParsing
if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
Expand-Archive -Path $zip -DestinationPath $tmp -Force
$src = Get-ChildItem $tmp | Select-Object -First 1
New-Item -ItemType Directory -Force -Path $dest | Out-Null
Copy-Item -Path (Join-Path $src.FullName "*") -Destination $dest -Recurse -Force
Remove-Item $zip, $tmp -Recurse -Force -ErrorAction SilentlyContinue
Set-Location $dest
Write-Host "Project is in $dest"

if (Get-Command claude -ErrorAction SilentlyContinue) {
    claude $prompt
} else {
    Set-Clipboard -Value $prompt
    Start-Process explorer.exe $dest
    Write-Host ""
    Write-Host "Claude Code is not installed as a command on this PC." -ForegroundColor Yellow
    Write-Host "Open the Claude desktop app -> Code, choose the folder $dest" -ForegroundColor Yellow
    Write-Host "and paste the first message with Ctrl+V (it is already copied)." -ForegroundColor Yellow
}
