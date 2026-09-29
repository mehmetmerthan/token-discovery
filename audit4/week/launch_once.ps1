# audit4: one recording of -Hours hours starting now (the owner's 6-hour test, 2026-09-29).
# Refuses to start while another recorder, scan or engine runs; needs >= 60 GB free; records
# audit4\candidates\week_evm_<Label>.json (prepared by prepare_day.py --day <Label>) with the
# audit4 recorder (all venues by public websocket, KuCoin book and trade events), runs the
# Solana trigger test on audit4\candidates\week_solana.json alongside, restarts the recorder into
# the same directory if it dies early; afterwards transfer-status snapshot, turnover, compression
# and the replay (--set full) with its closability table. Nothing is signed or sent; no key is read.
param([string]$Label = "test6h", [double]$Hours = 6.0)
$root = "C:\Projects\Finance\token-discovery"
Set-Location $root
$log = "$root\audit4\week\launcher_$Label.log"
function Log([string]$m) { "$((Get-Date).ToUniversalTime().ToString('yyyy-MM-dd HH:mm:ss')) UTC  $m" | Out-File -FilePath $log -Append -Encoding utf8 }
foreach ($k in 'ARBSIM_EVM_PRIVATE_KEY','KUCOIN_API_KEY','KUCOIN_API_SECRET','KUCOIN_API_PASSPHRASE') { Remove-Item "Env:$k" -ErrorAction SilentlyContinue }
$env:PYTHONUNBUFFERED = '1'
$py = "$root\venv\Scripts\python.exe"
$busy = Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'record\.py|run_engine\.py|run_scan\.py|scan_venues|trigger\.py|jupiter_triggered' }
if ($busy) { Log "NOT STARTED, still running: $($busy.CommandLine -join ' || ')"; exit 1 }
$free = [math]::Round((Get-PSDrive C).Free / 1GB, 1)
if ($free -lt 60) { Log "NOT STARTED, only $free GB free"; exit 1 }
$specs = "audit4\candidates\week_evm_$Label.json"
if (-not (Test-Path "$root\$specs")) { Log "NOT STARTED, $specs missing"; exit 1 }
$start = (Get-Date).ToUniversalTime()
$end = $start.AddHours($Hours)
$dir = "audit4\recordings\$Label"
New-Item -ItemType Directory -Force "$root\$dir" | Out-Null
Log "start $($start.ToString('HH:mm:ss')) UTC, end $($end.ToString('HH:mm:ss')) UTC, $free GB free, specs $specs (PID $PID)"
& $py audit4\data\withdraw_fees.py *>> "$root\audit4\week\status_$Label.log"
$sol = 'audit4\candidates\week_solana.json'
$dur = [int]($end - (Get-Date).ToUniversalTime()).TotalSeconds
$tp = Start-Process -FilePath $py -ArgumentList 'audit4\solana\trigger.py','--specs',$sol,'--duration',"$dur",'--out',"audit4\solana\$Label.jsonl" -WorkingDirectory $root -RedirectStandardOutput "$root\audit4\solana\$Label.out" -RedirectStandardError "$root\audit4\solana\$Label.log" -WindowStyle Hidden -PassThru
Log "trigger test PID $($tp.Id) for $dur s"
$k = 0
while ((Get-Date).ToUniversalTime() -lt $end.AddMinutes(-2) -and $k -lt 30) {
    $dur = [int]($end - (Get-Date).ToUniversalTime()).TotalSeconds
    $p = Start-Process -FilePath $py -ArgumentList 'audit4\recorder\record.py','--specs',$specs,'--duration',"$dur",'--output',$dir,'--events','--ws-venues','gate,okx,bybit,htx,bingx,mexc' -WorkingDirectory $root -RedirectStandardOutput "$root\$dir.out$k" -RedirectStandardError "$root\$dir.log$k" -WindowStyle Hidden -PassThru
    Log "recorder PID $($p.Id) start $k for $dur s"
    $p.WaitForExit()
    Log "recorder start $k exited"
    $k++
    Start-Sleep -Seconds 10
}
$tp.WaitForExit(900000) | Out-Null
Log "trigger test finished"
& $py audit4\data\withdraw_fees.py *>> "$root\audit4\week\status_$Label.log"
& $py audit4\data\turnover.py --specs $specs --start $start.ToString('yyyy-MM-dd HH:mm') --hours $Hours --out "audit4\data\turnover_$Label.json" *>> "$root\audit4\week\turnover_$Label.log"
Log "turnover fetched; compressing"
& $py audit4\week\compress_day.py $dir --workers 6 *>> "$root\audit4\week\compress_$Label.log"
Log "compressed; $([math]::Round((Get-PSDrive C).Free / 1GB, 1)) GB free; replaying"
& $py audit4\replay4\run.py --rec $dir --set full --out "audit4\results\${Label}_full.json" --workers 10 *>> "$root\audit4\week\replay_$Label.log"
& $py audit4\analysis\closability.py "audit4\results\${Label}_full.json" *>> "$root\audit4\week\replay_$Label.log"
Log "replay done"
