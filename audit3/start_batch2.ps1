# Batch 2 (Phase 2c, the second day): waits until 2026-09-28 09:00 UTC, makes
# sure no recorder, engine or scan of this audit is still running (never two
# heavy recorders at once; waits up to 60 min, then gives up and says so),
# unsets the key variables, and records 12 hours (09:00-21:00 UTC) at 1 s:
# audit3\candidates\batch2.json (batch 1 + Uniswap V4 routes + halved-scan
# candidates), all venues by public websocket, KuCoin book and trade events.
$root = "C:\Projects\Finance\token-discovery"
$start = [datetime]::SpecifyKind([datetime]'2026-09-28 09:00:00', 'Utc')
$log = "$root\audit3\recordings\b2.start"
while ((Get-Date).ToUniversalTime() -lt $start) { Start-Sleep -Seconds 20 }
$deadline = $start.AddMinutes(60)
while ($true) {
    $busy = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'record\.py|run_engine\.py|run_scan\.py|scan_venues' }
    if (-not $busy) { break }
    if ((Get-Date).ToUniversalTime() -gt $deadline) {
        "NOT STARTED $((Get-Date).ToUniversalTime().ToString('yyyy-MM-dd HH:mm:ss')) UTC: still running: $($busy.CommandLine -join ' || ')" | Out-File -FilePath $log -Encoding utf8
        exit 1
    }
    Start-Sleep -Seconds 30
}
foreach ($k in 'ARBSIM_EVM_PRIVATE_KEY','KUCOIN_API_KEY','KUCOIN_API_SECRET','KUCOIN_API_PASSPHRASE') { Remove-Item "Env:$k" -ErrorAction SilentlyContinue }
$env:PYTHONUNBUFFERED = '1'
$specs = 'audit3\candidates\batch2.json'
if (-not (Test-Path "$root\$specs")) { $specs = 'audit3\candidates\batch1.json' }
"batch 2 starting $((Get-Date).ToUniversalTime().ToString('yyyy-MM-dd HH:mm:ss')) UTC with $specs" | Out-File -FilePath $log -Encoding utf8
$p = Start-Process -FilePath "$root\venv\Scripts\python.exe" -ArgumentList 'audit3\recorder\record.py','--specs',$specs,'--duration','43200','--output','audit3\recordings\b2','--events','--ws-venues','gate,okx,bybit,htx,bingx,mexc' -WorkingDirectory $root -RedirectStandardOutput "$root\audit3\recordings\b2.out" -RedirectStandardError "$root\audit3\recordings\b2.log" -WindowStyle Hidden -PassThru
"recorder PID $($p.Id)" | Out-File -FilePath $log -Append -Encoding utf8
