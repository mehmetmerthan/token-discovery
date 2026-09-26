# Waits for the main venue scan (PID given) to exit, then starts the
# floors-halved scan (Phase 2e): scanner floors $20k volume / $50k liquidity
# halved to $10k / $25k, everything else as the main scan. 12 hours.
param([int]$ScanPid)
$root = "C:\Projects\Finance\token-discovery"
while (Get-Process -Id $ScanPid -ErrorAction SilentlyContinue) { Start-Sleep -Seconds 30 }
foreach ($k in 'ARBSIM_EVM_PRIVATE_KEY','KUCOIN_API_KEY','KUCOIN_API_SECRET','KUCOIN_API_PASSPHRASE') { Remove-Item "Env:$k" -ErrorAction SilentlyContinue }
$env:PYTHONUNBUFFERED = '1'
"halved scan starting $((Get-Date).ToUniversalTime().ToString('yyyy-MM-dd HH:mm:ss')) UTC" | Out-File -FilePath "$root\audit3\venues_halved.start" -Encoding utf8
Start-Process -FilePath "$root\venv\Scripts\python.exe" -ArgumentList 'audit3\run_scan.py','--duration','43200','--interval','60','--output','audit3\venues_halved.jsonl','--dex-rate','1.5','--fee-discount','--sizes','10,25,50,100,300,1000','--min-volume','10000','--min-liquidity','25000' -WorkingDirectory $root -RedirectStandardOutput "$root\audit3\venues_halved.out" -RedirectStandardError "$root\audit3\venues_halved.log" -WindowStyle Hidden
