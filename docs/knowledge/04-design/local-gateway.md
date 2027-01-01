---
project: FoxESS Control
level: 4
feature: Local gateway backend (foxess-local)
last_verified: 2026-12-30
traces_up: [../02-constraints.md, ../03-architecture.md]
traces_down: [../05-coverage.md, ../06-tests.md]
---
# Design: Local Gateway Backend (foxess-local)

## Overview

foxess-local is a separately developed gateway that owns the inverter's
connection on the LAN: it intercepts the inverter's cloud uplink and
serves a REST + Server-Sent Events API (`/api/v1`, contract at
`<gateway>/api/v1/openapi.yaml`). The integration's **local backend**
talks to that API instead of the FoxESS Cloud.

Reasons it exists: no cloud round-trip, no Open API rate limits, live
5 s telemetry without the web-portal WebSocket, and control that keeps
working when the gateway is set to deny cloud writes
(`forward_mode: telemetry_only`), which blocks cloud-mode control.

What the integration needed from the gateway, beyond its initial
contract, is in
[`docs/api/foxess-local-gateway-requirements.md`](../../api/foxess-local-gateway-requirements.md):
lifetime energy counters and write-budget visibility. The gateway
implemented both on 2026-11-19.

## Data flow

```
foxess-local gateway (LAN)
   |  GET /api/v1/state (60 s)        GET /api/v1/events (SSE, ~5 s)
   v                                   v
FoxESSLocalClient  --map_state-->  FoxESSLocalCoordinator.data  <--map_snapshot_event--
   (foxess/local_client.py)            (coordinator.py)
        |
        +--> sensors, cards, diagnostics (same keys as the cloud path)
```

`map_state` / `map_snapshot_event` translate the gateway's signed watts
into the cloud-shaped coordinator variables every consumer already reads
(directional kW, `SoC`, cumulative kWh, `_work_mode`). So sensors,
cards and listeners need no backend-specific branches. `_data_source`
is `"local"`, and `_data_last_update` is the inverter frame's own
timestamp, never "now".

## Design Decisions

### D-064: Local backend via the foxess-local gateway, read-only first
**Superseded in part by D-075**, which added control.
**Decision**: A third connection mode (`entry.data.backend = "local"`,
plus `local_url` / `local_token`), chosen from the config-flow menu next
to Cloud and Entity. Phase 1 is **read-only**. Setup builds
`FoxESSLocalCoordinator` and no cloud `Inverter`. Every control service
reaches the inverter through `_helpers._get_inverter`, and that refuses
with `local_control_unavailable`. Phase 2 adds control by giving the
local client the same `Inverter` methods the integration already uses
(`get_schedule`, `set_schedule`, `set_scheduler_enabled`, `get_min_soc`,
…). That way `FoxESSCloudAdapter`'s schedule merge, the C-018
unmanaged-mode guard, C-025 cleanup and the scheduler handback are
reused, not re-implemented.
**Context**: The gateway's schedule API is a whole-table replace of the
same 8-group structure the cloud scheduler exposes. Its writes are
confirmed by read-back, and rationed to `limit` writes per setting per
rolling hour (HTTP 429 `write_budget` beyond that).
**Rationale**: The data path can be verified against a live gateway
before anything writes to the inverter. The unique id is the inverter
serial, as in cloud mode, so one inverter cannot be configured twice
through different backends. The gateway's `battery.capacity_wh`
pre-fills `battery_capacity_kwh`, which discharge pacing needs.
**Priority served**: P-005 (operational transparency): a local, rate-limit-free
data source. Trades against: P-001/P-002/P-003 are not served by the
local backend until phase 2; it refuses rather than degrades.
**Open for phase 2**: resolved by D-075 and D-076. A counter reset is
recognised in the discharge listener by the counter going backwards, so
the gateway's `counter-reset` event is not needed.

### D-065: Always-on event stream, liveness from the gateway plus a heartbeat
**Decision**: `FoxESSLocalCoordinator.async_run_stream` runs for the life
of the config entry, as an entry background task, so HA cancels it on
unload (C-025). It is not gated on session state the way the cloud
WebSocket is (D-008). Snapshots overlay power/SoC/counters in place
without resetting the `/state` poll timer. `config` events apply the
full state. `resync`/`gap` trigger a refresh. Liveness comes from the
gateway's own `online` flag and `connection` events (server-computed;
never recomputed from timestamps, because of clock skew). As well, a
stream silent for longer than 20 s marks the inverter offline and
reconnects, with exponential backoff to 60 s, resuming with
`Last-Event-ID`.
**Context**: The cloud WebSocket's session gating was the source of the
1.0.21 idle-leak series, and exists only because that stream costs
cloud resources. A LAN SSE stream costs nothing. A half-open TCP
connection, though, would otherwise freeze the last values on screen
while still looking connected.
**Rationale**: One reconciliation-free lifecycle (start on setup, stop
on unload) leaves no gate for paths to disagree on. The 5 s snapshot is
the heartbeat the gateway documents, so silence is the signal. A
refused or unreachable `/state` raises `UpdateFailed` (entities go
unavailable). The cloud path instead keeps the last values; the
gateway is on the LAN, so failing loudly is cheap and honest (C-020). The
card's stale threshold for `local` is 180 s: three missed 60 s polls,
which is what remains when the stream is down.
**Priority served**: P-005 (C-020, C-026).

### D-066: Switch backends in place, on the same config entry
**Decision**: Reconfigure is a menu that switches an existing entry between
the cloud and local backends by updating *that* entry
(`async_update_reload_and_abort`), never by replacing it. The other
backend's settings stay in `entry.data` (only `backend` decides which one
is used), so switching back is one form with the stored key pre-filled. The
switch is refused when the gateway's inverter serial differs from the
entry's unique id (`wrong_inverter`), and while a smart session is running
(`session_active`). A persisted session without its group on the inverter is
discarded, as on any restart. Entity-mode entries keep the
previous reconfigure behaviour.
**Context**: Entity unique ids are `{entry_id}_{suffix}`. Deleting an entry
deletes its entity registry rows, so a delete-and-re-add switch lost every
entity's history and broke each dashboard card, automation, helper and the
Energy dashboard configuration that referred to them: a large cost just to
evaluate foxess-local, or to go back.
**Rationale**: Keeping the entry keeps the registry, so nothing downstream
can notice the switch. A reload keeps a running session's schedule group on
the inverter for recovery, which the other backend could not recover or
remove (C-025), so switching happens only between sessions. Re-pointing an
entry at another inverter would graft one inverter's history onto
another's entities, so the serial must match.
**Priority served**: P-005 (C-020: the switch and its refusals are explained
in the UI), P-002/P-001 via C-025 (no orphaned session overrides).

### D-075: Control through conditional whole-table writes
**Decision**: Sessions and actions write the schedule table with
`PUT /schedule`. `LocalScheduleBackend` (`local_backend.py`) takes the place
of the cloud `Inverter` in the entry data. Each change is a function of the
table the inverter holds now: read, change, write with the `revision` that
came with the read, and start over (3 attempts) on `409 schedule_changed` or
when no read-back arrived. `FoxESSLocalAdapter` does this on every write of a
session instead of rewriting the groups the session began with.
- **Groups that are not ours keep their slot and go back as read.** The
  gateway's import / export limit, solar flag and after-cut-off action belong
  to the slot, and a field left out keeps the old value, so a new group
  states them (`foxess/local_schedule.py`).
- **Self Use groups and the all-day group stay.** The cloud merge drops Self
  Use groups; here that would delete the owner's default and its min SoC. A
  window inside one takes a lower slot, which the inverter runs first.
- **An override always comes off.** Removal touches only groups we wrote, so
  C-018's refusal applies to placing a group and to `clear_overrides`, not to
  the end of a session (P-001 before C-018's caution).
- **The scheduler switch.** Placing a group turns it on. If it was off
  before, removing our last group turns it off again (remembered in the
  ledger), because left on it would run groups the owner had disabled.
- **Claims use the group as written.** Next to another window ours is a
  minute shorter than asked: the gateway refuses windows that share a minute.
- **Every inverter is offered control.** The gateway decides per model;
  refusals become repairs (`local_*`), and end a running session at once
  (`ControlRefusedError`), without replay.
**Context**: The cloud path posts a merged list and hopes nobody else wrote
in between. The gateway (v0.12.0-rc.3) can refuse a write made from an old
copy, and reports the inverter's confirmed table.
**Alternatives**: the gateway's schedule override. Rejected for now: it has
no start time, holds one window per token, and would give the backends
different session models.
**Differences from the cloud**: no Min SoC outside a schedule group, so the
Min SoC capture (#4, #16) is skipped and the handback restores none.
**Priority served**: P-001/P-002 (a teardown cannot be lost to an old copy),
P-003. Trades against: P-004, through D-076's coarser pacing.

### D-076: Pacing within a write budget, with a reserve
**Decision**: `InverterAdapter.write_budget()` tells the listeners how many
writes are left (`None`: not rationed). Power adjustments stop at
`WRITE_RESERVE` (2). Starting a session, and raising discharge power that is
below the C-001 floor, may go to `WRITE_RESERVE_TEARDOWN` (1), so a write is
always left to end the session with. Suspending and ending are never held
back. While paused, `last_power_w` stays what the inverter really has, and
the session shows `*_pacing_paused` and `*_pacing_paused_until` (C-026).
`WriteBudgetExhaustedError` is not an adapter error for C-024: the inverter is
healthy and holds its last command.

The local adapter also skips writes that change nothing that matters. The
C-027 horizon moves every minute, which would spend the whole budget by
itself. The group's end is rewritten only with a new power, when it is more
than 5 minutes later than the safe horizon (which has a 1.5 times margin), or
when under 10 minutes of it are left.
**Context**: The default budget is 10 writes, then one per 6 minutes. A
discharge ticks every minute.
**Priority served**: P-001/P-002 over P-004.
