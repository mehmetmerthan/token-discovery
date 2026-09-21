# arbsim — handoff notes for any session working on this project

CEX↔DEX arbitrage simulator (KuCoin vs EVM AMM pools), after Schwertfeger &
Vogt 2026, *Journal of Banking and Finance* 188, 107721. The paper's model is
implemented in `arbsim/` with equation numbers cited in docstrings, and
`python -m arbsim selftest` replicates the paper's worked example (8 check
groups; must stay green).

## Hard constraints — read before anything else

- **Simulation only.** The user's standing instruction: no real swaps, no
  real money. Live execution code exists (`arbsim/live/`) but is **unarmed**
  and must stay that way until the user explicitly authorises a live test
  and supplies keys themselves. Never set `armed=True`, never add an
  `--arm` path, never fund anything.
- Keys come from the environment only (`ARBSIM_EVM_PRIVATE_KEY`,
  `KUCOIN_API_*`). Never read them from config, never log them, never ask
  the user to paste one into the chat.
- `scripts/rehearse_live.py` runs the whole live path against the real
  chain and stops before broadcasting; it has no arming flag by design.

## Honest current numbers (as of 2026-09-21)

Every run before commit `40a3c7d` is inflated: trades never debited
inventory, so a $1,000 route could trade one way forever. Replayed with
real inventory:

| run | reported | inventory-bounded |
|---|---|---|
| `runs/full24` (16.8 h, 6 s polling) | $554.62 | $138.47 |
| `runs/long1` (12 h, 20 s polling) | $37.18 | $15.13 |

So roughly $1–8/hour on $1,000. No run on the fixed build has finished
yet. Profit is bursty (one hour produced a third of full24) and
concentrated in few tokens (AKE, COQ).

## What has been verified against reality (not just unit-tested)

- Model swap output vs real routers: within ~1 bp on 54 of 57 pools
  (`scripts/measure_depth_curve.py`, chain-confirmed).
- AKE triangular reference price vs independent calculation: 0.1 bp.
- All five V3 swap-router addresses: `factory()` matches real pools.
- Pool fees are read from chain (the fee table was wrong for 49 of 128).

## Open issues, most important first

1. **Independent review not yet done** — see questions below.
2. One ZAMA trade in full24 implies a 273.6 bp gap vs an observed max of
   254.0; `_outcome_is_believable` should have refused it. Unexplained.
3. `capacity_usd` is a report metric only; nothing in `arbsim/sim/` uses
   it. Sizing uses separate depth caps — unverified whether equivalent.
4. Rotation (rebalancing) is instant and one-directional (CEX token →
   chain only). Execution drift is symmetric; racing/adverse selection is
   not modelled.
5. Depth ceilings are measured once at start-up.
6. `taker_executions` is not exported to the report.

## Review questions for an independent auditor

1. Does every simulated dollar exist? (inventory, capital, depth, flow)
2. Is any other constraint computed but never enforced?
3. Can any path book profit a venue would not pay? (ZAMA case)
4. Can the live code transmit anything while unarmed?

Give the auditor the paper PDF for question 1 if available: the question
is whether Eq. (22)–(25) specify post-trade inventory updates.

## Lessons this project paid for — apply them

- **Every serious bug was an assumed value that should have been
  measured** (fees, V3 tiers, depth, inventory). Prefer asking the chain
  or venue over any table.
- **The inverse is also a bug:** do not treat "we could not measure" as
  evidence against a pool. Fail-closed on sizing, not on our own tooling
  gaps.
- **Do not conclude from a single-moment sample.** Three conclusions were
  retracted: one from stale-feed pricing, two from sampling the wrong hours
  (activity clusters around 02:00–11:00 UTC).
- **Judge per route, never pooled.** Pooled verdicts were wrong twice.
- **Compare runs at the same `--interval`.** full24 polled every 6 s,
  long1 every 20 s.
- A counter that is computed but not printed is invisible; check the
  report shows it.
- On Windows, heredocs mangle `\n` inside Python sources: edit files with
  the Edit tool, not shell-generated Python.

## Running things

```
python -m pytest                      # 993 tests, ~1 min
python -m arbsim selftest             # paper replication
python -m arbsim run --duration 43200 --interval 20 --evm-only \
    --checkpoint-interval 7200 --output runs/NAME
python -m scripts.rehearse_live --token HANA --notional 50
```

Outputs: `runs/NAME/report.txt` (readable), `report.json`, `trades.csv`,
`trades.jsonl`, `ticks.jsonl`. A `run.lock` prevents two runs sharing a
directory.

`runs/` and `out/` are not in git. Keep these until the independent review
is done; they are the evidence for the numbers above:
`runs/full24` (+ `.log`, holds the ZAMA anomaly), `runs/long1`,
`runs/invsmoke` (first run on the fixed build), `out/dc_universe.jsonl` and
`out/dc_confirmed.jsonl` (depth audit), `out/persist2.jsonl`. Older runs
were deleted on 2026-09-21.

## Working with the user

- Wants honest negative results, stated first, and clear recommendations
  rather than option lists.
- Reads `.` as a thousands separator: write dollar amounts unambiguously
  (`$3.25`, not `$3.2543`).
- Runs long tests themselves from CMD; give the exact command to paste.
