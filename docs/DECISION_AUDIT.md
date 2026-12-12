# Paper Strategy Decision Audit

Status: **opt-in observation log; trading decisions unchanged**.

## Purpose

The audit log records why a symbol passes or fails each screening stage, why an
intraday entry does not trigger or is blocked, and whether requested buys/sells
match the quantities actually reflected in the paper broker's holdings.

The audit layer is diagnostic only. It does not place orders, change position
sizes, change stops, override gates, or estimate hypothetical lost profits.

## Read-only local runtime preflight

Run the read-only local check from the repository root:

```powershell
python .\paper_health_check.py --heartbeat-timeout-seconds 300
```

It reads (and never repairs or rewrites) `paper_trades.csv`,
`paper_state.json`, and `process_health.json`. It validates the account
ledger using `startup_guard.py`, then checks the newest process run:
`HEALTHY_RUNNING` / `HEALTHY_STOPPED` return 0, an account inconsistency
returns 1, stale/failed/invalid process health returns 2, and missing
process-health telemetry returns 3. Add `--json` for the full machine-readable
report, or pass explicit `--trades`, `--state`, and `--process-health`
paths to inspect another PAPER directory.

## Independent PAPER process health

The runtime writes `paper_logs/process_health.json` independently of
`decision_audit.csv`. It starts with the same `run_id` as the execution
audit, refreshes a heartbeat at most every 30 seconds (including within
intraday/closing ticker loops), and records explicit `STOPPED` or `FAILED`
states on graceful shutdown or an unhandled exception.

The sidecar remains local and is excluded from Git. A forced termination or
a blocked main loop leaves the last state as `RUNNING`; CLV marks it
`STALE_HEARTBEAT` after 300 seconds without an update. A stale heartbeat
means the process stopped reporting; it does not alone prove whether the
process exited or is blocked. Health-file write failures are fail-open and
cannot alter strategy decisions.

## Runtime output

The logger appends to:

```text
paper_logs/decision_audit.csv
```

The `.gitignore` rules `paper_logs/*.csv` and
`paper_logs/audit_health.json` keep the generated account, decision history,
and audit-health sidecar local. Do not force-add raw decision, fill, account,
health, or market data logs to GitHub.

## Recorded decision stages

| Stage | Events / reason examples |
|---|---|
| Screening | RS pass/reject summary; Stage 2 failure; no VCP/Power Play; fundamental/catalyst gate rejection; final signal accepted |
| Watchlist | Signal loaded for intraday monitoring; already-held symbol excluded |
| Intraday gates | Live data absent; first 10 minutes fail; sector concentration cap |
| Entry trigger | Price below pivot; price above max chase; breakout volume below threshold; price+volume breakout |
| Entry guards | Sector/earnings block; maximum positions; re-entry cooldown; zero size; squat/CLV filter; open-heat cap |
| Entry execution | Broker fill / no fill; requested quantity versus broker holdings change |
| Add execution | Pyramiding request and actual holdings change |
| Exit execution | Stop, bear evacuation, trend, climax, or other exit reason; requested quantity versus actual holdings change |
| Configuration audit | Non-integer `cfg.max_positions` when it is compared to an integer position count |

## Order and fill identity

New execution events use a three-level identifier chain:

- `decision_id`: one strategy decision to enter, add, or exit.
- `client_order_id`: the paper order created for that decision.
- `fill_id`: the individual paper fill row.

The same identifiers are written to the execution event and to the
`paper_trades.csv` row. Audit event schema version is `1.3`. Each event also carries a UTC timestamp,
process `run_id`, active screening `scan_id`, and monotonic per-run `seq_no`.
Realized entry fills are not deduplicated by ticker/reason; each accepted fill
receives its own event and `fill_id`, so same-day stop-and-re-entry remains
observable.

A screening cycle begins with `SCREENING_RUN_STARTED` before universe
loading and finishes with `SCREENING_RUN_COMPLETED` after screening events and
the watchlist snapshot are recorded. The `scan_id` remains active after the
completion marker and is attached to subsequent intraday decisions and fills
until the next screening cycle starts. Each process has a separate `run_id`.

The CLV report treats a cycle window as:
`[SCREENING_RUN_STARTED, next SCREENING_RUN_STARTED)` in UTC. The completion
event is separately required as evidence that the scan setup completed; it does
not end the cycle. This allows an intraday re-screen on the same ET date to start
a new audit window without mixing earlier fills into the new cycle. The ET
`session_date_et` remains separate from the UTC event timestamp.

On first startup with an existing legacy `paper_trades.csv`, the broker
atomically extends its header with the ID, process-run, and scan-cycle columns. Historical rows are
preserved and receive blank IDs; new rows are appended by column name so
existing extra columns are not shifted. If the old file cannot be read or
atomically replaced, initialization fails rather than writing misaligned rows.

The `decision_audit.csv` event logger also atomically migrates legacy headers
to schema `1.3`, preserving historical schema-`1.0` rows with blank ID values.
If that migration cannot be completed, the logger fails open without appending
misaligned rows or interrupting the trading strategy. The CLV report distinguishes
these historical rows and retains composite matching only for legacy records.

## Audit log self-integrity and screening write performance

Every non-deduplicated event attempt consumes a monotonic `seq_no` within its
process `run_id`. If the CSV append/flush/fsync fails, the strategy remains
fail-open, but the attempted sequence is not reused. The logger increments
`dropped_since_last_ok` and `dropped_total`; the next successful row carries
those counters.

A best-effort atomic `paper_logs/audit_health.json` sidecar records the
last attempted and last successful sequence, cumulative dropped count, latest
error and health status. It is written when an audit write fails and after a
later successful write recovers. It is deliberately separate from the strategy
state and cannot block the strategy if the health file also fails.

Screening-stage rows use a batch append: the logger opens the CSV once and
performs one flush/fsync for the batch. Entry/add/exit and other state-transition
events keep immediate synchronous append/flush/fsync. Screening-event
deduplication is scoped to the active `scan_id`, so a second screening cycle
on the same ET date does not suppress its own candidate outcomes.

The CLV report checks for missing, duplicate and out-of-order sequence numbers,
declared drops, sidecar errors and disagreement between the sidecar's last
successful sequence and the CSV. A recovered write does not erase an earlier
audit gap; it remains visible as `AUDIT_LOG_GAP`.

The current `MockUSBroker` emits one trade row for each successful
`buy_market` or `sell_market` call. The ID hierarchy and CLV roll-up support
multiple `fill_id` rows under one `client_order_id`, but the current mock
broker does not simulate partial fills itself.

Historical schema `1.0` and `1.1` rows retain legacy compatibility in CLV.
New schema `1.2` and `1.3` fill events require decision, order, fill, run, and scan IDs;
they are never silently downgraded to composite matching.

## Important configuration observation

`TradingConfig.max_positions` currently returns 0.14 in BULL, 0.11 in CAUTION,
and 0.00 in BEAR. `RiskManager.can_enter` compares the integer
`open_positions_count` directly against this value.

Under that existing comparison, the effective maximum count is one when the
value is positive and below one, and zero when the value is zero. The audit log
records this semantic mismatch. **This branch does not correct it or change
strategy behavior.** Review the intended slot-count and position-weight
contracts separately before changing the live rule.

## Sequence integrity and write tiers

Schema `1.3` events carry a monotonic `seq_no` per `run_id`, plus
`dropped_since_last_ok` and `dropped_total`. Every non-deduplicated record
attempt consumes a sequence, including failed writes. The logger remains
fail-open: audit failures do not stop strategy execution.

On failure, the logger best-effort atomically updates
`paper_logs/audit_health.json` with the last attempted/successful sequence,
cumulative dropped count, last error and health state. A later successful write
does not erase that history; CLV reports it as `AUDIT_LOG_GAP`.

Screening pass/reject and filter events use one batch append with a single
flush/fsync per scan batch. Execution and state-transition events (entry/add/
exit fills and guards) retain immediate synchronous writes and fsync.

## Interpretation boundaries

- `ENTRY_NOT_TRIGGERED` means price/volume conditions were not satisfied at an
  observed evaluation. It does not mean a profitable trade was missed.
- `ENTRY_BLOCKED` means the breakout trigger passed but a downstream guard
  rejected the entry.
- `ENTRY_ORDER_FILLED`, `ADD_ORDER_FILLED`, and `EXIT_ORDER_FILLED` are
  paper-broker events, not evidence of a real broker fill.
- Quantity reconciliation is based on the paper broker's current holdings map.
- Data/feed exceptions are logged as errors, but this does not guarantee every
  possible scanner/data-source failure can be reconstructed.
- The audit does not calculate implementation shortfall, slippage leakage,
  counterfactual P&L, or recoverable trading losses.

The generated CSV is local and append-only. Review it with the separate
`clv-control-center/decision_audit_report.py` summary tool when a log and a
matching `paper_trades.csv` are available.
