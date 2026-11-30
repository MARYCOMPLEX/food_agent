# Starts the local Temporal Development Server with persistent SQLite storage and Web UI
$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RootDir = Split-Path -Parent $ScriptDir
$binPath = Join-Path $RootDir "bin\temporal.exe"
$dataPath = Join-Path $RootDir "data\temporal.db"

if (-not (Test-Path $binPath)) {
    Write-Error "Temporal binary not found at $binPath"
    exit 1
}

Write-Host "=================================================" -ForegroundColor Cyan
Write-Host "  Starting Local Temporal Dev Server" -ForegroundColor Cyan
Write-Host "  - gRPC Port: 127.0.0.1:7233" -ForegroundColor Green
Write-Host "  - Web UI:    http://localhost:8233" -ForegroundColor Green
Write-Host "  - DB File:   $dataPath" -ForegroundColor Yellow
Write-Host "=================================================" -ForegroundColor Cyan

& $binPath server start-dev --ip 127.0.0.1 --port 7233 --ui-port 8233 --db-filename $dataPath
