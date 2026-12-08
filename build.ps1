# Build the Windows executable (requires Go 1.24+). Output: dist\xmonitor.exe
$ErrorActionPreference = "Stop"
$version = if ($env:VERSION) { $env:VERSION } else { "0.1.0" }
$env:CGO_ENABLED = "0"
$env:GOOS = "windows"; $env:GOARCH = "amd64"
New-Item -ItemType Directory -Force -Path dist | Out-Null
go build -trimpath -ldflags "-H windowsgui -s -w -X main.version=$version" -o dist\xmonitor.exe .\cmd\xmonitor
Write-Host "Built dist\xmonitor.exe"
