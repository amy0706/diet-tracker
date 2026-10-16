[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$Server = "root@diet-tracker.online"
$RemotePath = "/root/diet-tracker"
$VenvPath = "/root/venv"
$TempFile = "$env:TEMP\diet-tracker-deploy.tar.gz"

Write-Host "===== Diet Tracker Deploy =====" -ForegroundColor Cyan
Write-Host ""

Write-Host "[1/3] Packing..." -ForegroundColor Yellow
tar -czf $TempFile -C "D:\diet-tracker" --exclude=".venv" --exclude="__pycache__" --exclude="*.pyc" --exclude="diet.db" --exclude=".git" --exclude="deploy.ps1" --exclude="*.tar.gz" --exclude="Understand-Anything" --exclude="node_modules" --exclude="*.db" --exclude=".env" .

Write-Host "[2/3] Uploading..." -ForegroundColor Yellow
scp $TempFile "${Server}:/tmp/diet-tracker-deploy.tar.gz"

Write-Host "[3/3] Deploying..." -ForegroundColor Yellow
$remoteScript = @"
#!/bin/bash
set -e
mkdir -p $RemotePath
cd $RemotePath
tar -xzf /tmp/diet-tracker-deploy.tar.gz
rm -f /tmp/diet-tracker-deploy.tar.gz
$VenvPath/bin/pip install -r requirements.txt -q
cp $RemotePath/diet-tracker.service /etc/systemd/system/diet-tracker.service
systemctl daemon-reload
systemctl restart diet-tracker
sleep 2
if systemctl is-active --quiet diet-tracker; then echo 'OK - service running'; else echo 'FAIL - service not running'; fi
"@

$scriptFile = "$env:TEMP\remote-deploy.sh"
$remoteScriptUnix = $remoteScript -replace "`r`n", "`n"
[System.IO.File]::WriteAllText($scriptFile, $remoteScriptUnix, [System.Text.UTF8Encoding]::new($false))

scp $scriptFile "${Server}:/tmp/remote-deploy.sh"
ssh $Server "bash /tmp/remote-deploy.sh && rm -f /tmp/remote-deploy.sh"

Remove-Item $TempFile -Force -ErrorAction SilentlyContinue
Remove-Item $scriptFile -Force -ErrorAction SilentlyContinue

Write-Host ""
Write-Host "===== Done =====" -ForegroundColor Green
