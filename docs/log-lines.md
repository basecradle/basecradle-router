# The Router's Own Log Lines

The lines in the fleet's log that only the router writes, and the environment the router hands a wake. The shared lines are defined on the telemetry contract, [`telemetry/contract.md`](../telemetry/contract.md), the capital's page this repository carries byte for byte. A line here still follows the contract's [The Line](../telemetry/contract.md#the-line) and [Fields](../telemetry/contract.md#fields), because every line lands in the same log; the router's own lines take the shape the contract's [The Router](../telemetry/contract.md#the-router) gives them, the head a field.

**A line moves to the contract the day a second product writes or reads it** ([Keeping This Page True](../telemetry/contract.md#keeping-this-page-true)). `tests/test_telemetry_contract.py` holds this page and the contract's table to the router's code.

## What the Router Writes That Is Shared

Every row of the contract's *Who Uses Each Line* that names the router as a writer, and where its code writes it.

| Line | Written By |
|---|---|
| `llm start`, `llm end`, `tool start`, `tool end`, `cost unpriced` | `src/basecradle_router/claude_stream.py`, the builder's stream translator, run by `deploy/bin/claude-stream-translate` |
| `stage=` | `src/basecradle_router/pipeline.py` |
| `event=wake_start`, `event=wake_end` | `src/basecradle_router/pipeline.py` |
| `event=breaker_tripped` | `src/basecradle_router/breaker.py` |
| `RECOVERY FAILED` | `deploy/verify-recovery.sh` |
| `UNVERIFIED uid=<n>` | `deploy/hosts/<fqdn>/vector.yaml`, the `ai_edge` transform |

**The router reads no other product's line.** No row of the contract names it as a reader.

## The Router's Own Words on a Shared Line

The contract defines `stage=<stage> outcome=<outcome>`. These words on it are the router's alone: no other product's code matches them.

| Word | What It Says |
|---|---|
| `stage=body` | A request refused, unread, because its body is over its route's cap. |
| `stage=discard` | A queued delivery an operator had discarded, ended before it could wake (`outcome=ignored`). |
| `outcome=paused` | `WARNING`. The delivery waits and will run. At `stage=wake_lock`, its agent's wake lock is held or cannot be parsed. At `stage=breaker`, a paused delivery came back while the wake-rate breaker was open, and waits out the cooldown. Never on `stage=wake`. |

## The Router's `event=` Lines

Every other `event=` line the router writes. Each carries the fields its code gives it, by the contract's names; `delivery`, `agent`, `source` and `timeline` mean what they mean there.

### A Delivery and Its Wake

| Line | Level | What It Says |
|---|---|---|
| `event=delivery_decision` | `INFO` | What the router decided about one delivery: `woke`, `ignored`, and later `coalesced`, `dropped` or `discarded`, with the delivery's `event_type` and `recipient`. A `discarded` line adds `stream` (the issue or timeline it was for), `waiting` (`pause` or `retry`), `reason=operator`, the operator's words in `detail`, and `by`, the account that ran `discard-wakes`. |
| `event=verify_key` | `INFO` | Which key checked a BaseCradle delivery's signature: its recipient's own Integration Signing Key, or the fallback. |
| `event=normalize_crashed` | `ERROR` | A route failed on a verified delivery: a router defect, with its frames. |
| `event=synthetic_mark_refused` | `WARNING`, `ERROR` | A request's synthetic mark did not verify, so the request is logged as real traffic. |
| `event=unsafe_delivery_id` | `WARNING` | A delivery id the wake's environment cannot carry; the wake runs without it. |
| `event=handling_recorded` | `INFO` | The handling instructions a delivery carried were kept for its `agent` and `item`. The instructions themselves are never on the line. |
| `event=handling_refused` | `WARNING` | A delivery's handling instructions that cannot be kept (`reason=not_an_object`, or `bad_item` when its item has no uuid). The wake goes ahead without them. |
| `event=handling_write_failed` | `WARNING` | Handling instructions that could not be written, or, at start, their directory (`dir`) that could not be made. The wake goes ahead without them. |
| `event=wake_retry` | `WARNING` | A try at a wake failed for a temporary reason, and another follows: at once (`try=`), or as a scheduled attempt (`attempt=`, `retry_at`, `delay`). |
| `event=wake_stopped` | `WARNING` | Someone stopped a wake (`signal`, `exit`, `duration`). |
| `event=wake_paused` | `WARNING` | A wake began to wait, because its agent's wake lock is held (`lock_reason`, `expires_at`) or cannot be parsed (`detail`). It runs when the lock clears. |
| `event=wake_resumed` | `INFO` | A paused wake is about to run (`paused_at`, `paused_for`). |
| `event=wake_pause_unread` | `ERROR` | A defect stopped a paused wake's lock from being read; its deliveries are dispatched, and the wake path decides. |
| `event=wakes_discarded` | `WARNING` | An operator threw away every wake waiting for an agent with `discard-wakes`: how many (`count`, `0` when none waited), how many sat behind a running wake and stayed (`queued`), and why (`detail`, `by`). |
| `event=wake_refused` | `WARNING` | A wake not run: the wake-rate breaker is open, or, for a probe alone, its agent's wake lock is held or cannot be parsed. |
| `event=wake_lock_stale` | `WARNING` | A wake lock left by a wake that is gone, taken over. |
| `event=wake_lock_unreadable` | `ERROR` | A wake lock that cannot be read. The wake runs anyway: a broken guard never wedges every wake. |
| `event=breaker_reset` | `INFO` | The wake-rate breaker closed again after its cooldown. |
| `event=wake_stop_requested`, `event=wake_stop_done` | `WARNING` | `stop-wake` asked a running wake to stop, and what it took. |
| `event=probe_injected` | `INFO` | The admin CLI put a synthetic probe through the router's real path. |

### The GitHub Route

| Line | Level | What It Says |
|---|---|---|
| `event=merge_wake_skip`, `event=ci_wake_skip` | `INFO` | A merged pull request, or a failed run, that woke no captain, with the reason. |
| `event=do_not_work_skip` | `INFO` | A handoff carrying `do-not-work`, not woken. |
| `event=ledger_warm`, `event=pull_ledger_warm` | `INFO` | The open handoffs and pull requests read at start, per repository. |
| `event=ledger_warm_failed` | `WARNING` | A repository whose ledger could not be read at start. |
| `event=route_warm` | `ERROR` | A route's warm-up failed at start. |

### The Daemon

| Line | Level | What It Says |
|---|---|---|
| `event=startup` | `INFO` | The daemon started, with its routes, agents and settings. |
| `event=startup_failed` | `ERROR` | The daemon could not begin firing waiting deliveries, so it exits rather than serve without them, with its frames. systemd starts it again. |
| `event=route_config` | `INFO` | One route's settings at start. |
| `event=freeze_selftest` | `INFO`, `WARNING`, `ERROR` | The boot check that the NOC's wake locks can be read, run as the daemon's own user. |
| `event=evidence_write_failed`, `event=evidence_unreadable` | `WARNING` | The evidence store could not be written or read; it runs in memory. |
| `event=evidence_orphaned_temps_removed` | `WARNING` | Temporary files the evidence store left behind, removed. |
| `event=evidence_stale_queue_cleared`, `event=evidence_stale_wake_cleared` | `WARNING` | A queued or running mark left by a daemon that stopped without draining, cleared at start. |
| `event=control_socket_listening` | `INFO` | The socket `discard-wakes` reaches the daemon by is open (`path`). |
| `event=control_socket_unavailable` | `WARNING` | That socket could not be made, so `discard-wakes` cannot reach this daemon. Waiting wakes are unaffected. |
| `event=control_refused` | `WARNING` | A caller on that socket that is not root, refused (`uid`). |
| `event=control_failed` | `ERROR` | A discard, or a `discard-wakes --dry-run` read, that failed inside the daemon, with its frames. When the retry file could not be written, nothing was discarded; anything else is a router defect. |
| `event=wake_clock_failed` | `ERROR` | A defect while one waiting delivery came due, with its frames. The others still come due. |
| `event=wake_retries_restored` | `INFO` | Waiting deliveries, paused or scheduled for a retry, read back at start. |
| `event=wake_retry_unrestored` | `WARNING` | A waiting delivery that could not be read back, or whose agent is gone. |
| `event=wake_retry_unsubmitted` | `ERROR` | A waiting delivery that came due and could not be queued; the next start arms it again. |
| `event=wake_retries_write_failed` | `WARNING` | The retry file could not be written. |
| `event=wake_retries_orphaned_temps_removed` | `WARNING` | Temporary files the retry file left behind, removed. |
| `event=handling_expired` | `INFO` | Handling records that came of age, removed (`count`). |
| `event=handling_sweep_failed` | `WARNING` | Handling records that could not be swept; the next sweep is a day later. |
| `event=reboot_deferred`, `event=reboot_overdue` | `WARNING` | A kernel reboot waiting for an idle box, or run anyway once it waited the longest allowed. |

## The Environment of a Wake

What the router sets in the environment of every wake it runs, on either runtime, unless the row says otherwise. A wake that reads none of them is unaffected. `wake-runner` exports each after the agent's own `agent.env`, so the router's value wins, and leaves it unset when the router has none.

| Variable | Meaning |
|---|---|
| `BASECRADLE_DELIVERY_ID` | The router's id for the delivery that started the wake: the contract's `delivery`. A wake writes it on its own lines, so one search for it finds the router's half and the agent's. |
| `BASECRADLE_WAKE_ATTEMPT`, `BASECRADLE_WAKE_ATTEMPTS` | Which attempt at its delivery this wake is, and how many the delivery gets. The last attempt is the one where they are equal. Set on every real wake, and on no probe. |
| `BASECRADLE_WAKE_TRY`, `BASECRADLE_WAKE_TRIES` | Which quick try of its attempt this wake is, and how many the attempt gets. A wake that fails with an exit other than `75` is tried again at once exactly when the try is below the bound. |
| `BASECRADLE_HANDLING_DIR` | The directory holding the handling instructions this agent's own deliveries carried: `<item uuid>.json` for each item that had any, the platform's `handling` object as it was delivered. The agent can read it and cannot write to it. No file for an item, or no directory yet, means the item carried none or its record is past its 28 days. Set on every real wake of a BaseCradle Harness agent, and on no other. |

A wake that gives up for a temporary reason exits `75` (`EX_TEMPFAIL`), and only that exit earns its delivery another attempt.

## A Builder's Health Check

`claude-stream-translate --health-check` is the supported way for the NOC to journal a builder's one-off headless turn on the builder's own key (basecradle-noc#1930). Its lines carry `source=health_check` and no `delivery`, as the contract's [Health Checks](../telemetry/contract.md#health-checks) asks. The command, and what it needs, are in `deploy/bin/claude-stream-translate`'s USAGE; `tests/test_claude_stream_launcher.py` holds it.
