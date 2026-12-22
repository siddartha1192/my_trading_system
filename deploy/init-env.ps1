# Create .env with fresh random secrets, on Windows. Never overwrites an existing file.
# Run it with: powershell -ExecutionPolicy Bypass -File deploy\init-env.ps1
$ErrorActionPreference = "Stop"
$file = Join-Path (Split-Path -Parent $PSScriptRoot) ".env"

if (Test-Path -LiteralPath $file) {
    Write-Host ".env already exists; leaving it alone."
    exit 1
}
# The database keeps the password it was first started with, so a new one would not open it.
if (@(docker volume ls -q) -contains "trading_postgres") {
    Write-Host @"
Docker still has a database from an earlier start, and it only opens with its own .env file.
  - To keep that data: copy the old .env file into this folder.
  - If there is nothing to keep, delete the containers of "trading" in Docker Desktop. This then
    DELETES the old database:
      docker volume rm trading_postgres
    Then run this script again.
"@
    exit 1
}

function New-Secret([int] $size) {
    $bytes = New-Object byte[] $size
    $random = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $random.GetBytes($bytes)
    $random.Dispose()
    return , $bytes
}

$password = [BitConverter]::ToString((New-Secret 24)).Replace("-", "").ToLower()
$key = [Convert]::ToBase64String((New-Secret 32))
$text = @"
POSTGRES_PASSWORD=$password
# Encrypts stored secrets. Keep a copy somewhere safe: without it they cannot be recovered.
TRADING_MASTER_KEY=$key

# On a server with a domain name, uncomment these to get HTTPS automatically.
# SITE_ADDRESS=trading.example.com
# HTTP_BIND=0.0.0.0:80
# HTTPS_BIND=0.0.0.0:443

"@
# Without the mark that Windows PowerShell puts in front of UTF-8 files.
[System.IO.File]::WriteAllText($file, $text.Replace("`r`n", "`n"))
Write-Host "Created .env"
