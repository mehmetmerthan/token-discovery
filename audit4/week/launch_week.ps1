# audit4 Phase 4: one recording a day, 09:00-21:00 UTC, days 1-7 = 2026-09-29 .. 2026-10-05.
# Per day: waits for 09:00 UTC; refuses to start while another recorder, scan or engine runs
# (waits up to 60 min); needs >= 80 GB free; starts the 1-second recorder on
# audit4\candidates\week_evm.json (all venues by public websocket, KuCoin book and trade events)
# and the Solana trigger test on audit4\candidates\week_solana.json; restarts the recorder into
# the same directory if it dies before 21:00; afterwards compresses the day (gzip, verified) and
# runs the replay (audit4\replay4\run.py --set full). Nothing is signed or sent; no key is read.
param([int]$FirstDay = 1, [int]$LastDay = 7)
$root = "C:\Projects\Finance\token-discovery"
Set-Location $root
$log = "$root\audit4\week\launcher.log"
function Log([string]$m) { "$((Get-Date).ToUniversalTime().ToString('yyyy-MM-dd HH:mm:ss')) UTC  $m" | Out-File -FilePath $log -Append -Encoding utf8 }
foreach ($k in 'ARBSIM_EVM_PRIVATE_KEY','KUCOIN_API_KEY','KUCOIN_API_SECRET','KUCOIN_API_PASSPHRASE') { Remove-Item "Env:$k" -ErrorAction SilentlyContinue }
$env:PYTHONUNBUFFERED = '1'
$py = "$root\venv\Scripts\python.exe"
$day0 = [datetime]::SpecifyKind([datetime]'2026-09-29 09:00:00', 'Utc')
Log "launcher started (PID $PID), days $FirstDay-$LastDay"
for ($n = $FirstDay; $n -le $LastDay; $n++) {
    $start = $day0.AddDays($n - 1)
    $end = $start.AddHours(12)
    if ((Get-Date).ToUniversalTime() -gt $end.AddMinutes(-60)) { Log "day ${n}: window already over, skipped"; continue }
    Log "day ${n}: waiting for $($start.ToString('yyyy-MM-dd HH:mm')) UTC (specs prepared 30 min before)"
    while ((Get-Date).ToUniversalTime() -lt $start.AddMinutes(-30)) { Start-Sleep -Seconds 20 }
    & $py audit4\week\prepare_day.py --day $n *>> "$root\audit4\week\prepare_day$n.log"
    Log "day ${n}: specs prepared (see prepare_day$n.log)"
    while ((Get-Date).ToUniversalTime() -lt $start) { Start-Sleep -Seconds 20 }
    $deadline = (Get-Date).ToUniversalTime().AddMinutes(60)
    $busy = $null
    while ($true) {
        $busy = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'record\.py|run_engine\.py|run_scan\.py|scan_venues|trigger\.py|jupiter_triggered' }
        if (-not $busy) { break }
        if ((Get-Date).ToUniversalTime() -gt $deadline) { break }
        Start-Sleep -Seconds 30
    }
    if ($busy) { Log "day ${n}: NOT STARTED, still running: $($busy.CommandLine -join ' || ')"; continue }
    $free = [math]::Round((Get-PSDrive C).Free / 1GB, 1)
    if ($free -lt 80) { Log "day ${n}: NOT STARTED, only $free GB free"; continue }
    $dir = "audit4\recordings\day$n"
    New-Item -ItemType Directory -Force "$root\$dir" | Out-Null
    & $py audit4\data\withdraw_fees.py *>> "$root\audit4\week\status_day$n.log"
    $specs = "audit4\candidates\week_evm_day$n.json"
    if (-not (Test-Path "$root\$specs")) { $specs = 'audit4\candidates\week_evm.json'; Log "day ${n}: day specs missing, using the base set" }
    $sol = 'audit4\candidates\week_solana.json'
    $dur = [int]($end - (Get-Date).ToUniversalTime()).TotalSeconds
    $tp = $null
    if (Test-Path "$root\$sol") {
        $tp = Start-Process -FilePath $py -ArgumentList 'audit4\solana\trigger.py','--specs',$sol,'--duration',"$dur",'--out',"audit4\solana\day$n.jsonl" -WorkingDirectory $root -RedirectStandardOutput "$root\audit4\solana\day$n.out" -RedirectStandardError "$root\audit4\solana\day$n.log" -WindowStyle Hidden -PassThru
        Log "day ${n}: trigger test PID $($tp.Id) for $dur s, $free GB free"
    }
    $k = 0
    while ((Get-Date).ToUniversalTime() -lt $end.AddMinutes(-2) -and $k -lt 30) {
        $dur = [int]($end - (Get-Date).ToUniversalTime()).TotalSeconds
        $p = Start-Process -FilePath $py -ArgumentList 'audit4\recorder\record.py','--specs',$specs,'--duration',"$dur",'--output',$dir,'--events','--ws-venues','gate,okx,bybit,htx,bingx,mexc' -WorkingDirectory $root -RedirectStandardOutput "$root\$dir.out$k" -RedirectStandardError "$root\$dir.log$k" -WindowStyle Hidden -PassThru
        Log "day ${n}: recorder PID $($p.Id) start $k for $dur s"
        $p.WaitForExit()
        Log "day ${n}: recorder start $k exited"
        $k++
        Start-Sleep -Seconds 10
    }
    if ($tp) { $tp.WaitForExit(900000) | Out-Null; Log "day ${n}: trigger test finished" }
    & $py audit4\data\withdraw_fees.py *>> "$root\audit4\week\status_day$n.log"
    & $py audit4\data\turnover.py --specs $specs --start $start.ToString('yyyy-MM-dd HH:mm') --hours 12 --out "audit4\data\turnover_day$n.json" *>> "$root\audit4\week\turnover_day$n.log"
    Log "day ${n}: turnover fetched"
    Log "day ${n}: compressing"
    & $py audit4\week\compress_day.py $dir --workers 6 *>> "$root\audit4\week\compress_day$n.log"
    Log "day ${n}: compressed; $([math]::Round((Get-PSDrive C).Free / 1GB, 1)) GB free; replaying"
    & $py audit4\replay4\run.py --rec $dir --set full --out "audit4\results\day${n}_full.json" --workers 8 *>> "$root\audit4\week\replay_day$n.log"
    Log "day ${n}: replay done"
}
Log "launcher finished"
