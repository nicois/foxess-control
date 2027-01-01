# Plan: control through the foxess-local gateway (D-064 phase 2)

Written 2026-12-29, revised 2026-12-30 with the owner's decisions.
Status: iterations 1 and 2 done (2026-12-30); the live trial (3) is next.
What was built is described in `docs/knowledge/04-design/local-gateway.md`
(D-075, D-076); this file keeps the reasoning.

Before this work the local backend (D-064, 1.0.22) read from foxess-local
and refused every control action (`_helpers._get_inverter` → `local_control_unavailable`).
This plan adds control. Earlier intent lives in
`docs/knowledge/04-design/local-gateway.md` (D-064 "Phase 2" and "Open for
phase 2") and `docs/api/foxess-local-gateway-requirements.md`. No branch
holds phase-2 work: `feature/local-gateway` and `feature/backend-switch` are
fully merged.

## Decisions (2026-12-30)

| Question | Decision |
|---|---|
| How sessions and actions reach the inverter | **Full schedule-table writes** (`PUT /schedule`), as on the cloud, at least for the first implementation (D-075 below). The gateway's schedule override is not used yet |
| Write-budget reserve | **2** writes, kept for safety and teardown |
| Which inverters get control | **All of them.** foxess-local decides per model and may refuse a write; we report its refusal and never pre-filter on `identity.writes` |
| Minimum gateway version | **v0.12.0-rc.3**, the first release with both the schedule `revision` (conditional table write, rc.2) and `identity.schedule_power` (the inverter's maximum schedule power); v0.12.0 and later pass the same check. Checked from `GET /config` `version` (reasoning in "Minimum gateway version") |

## The gateway today

Authoritative source: the `foxess` repo's `api/openapi.yaml` (API
`1.0.0` throughout; releases v0.1.1 … v0.11.0, v0.12.0-rc.3).

| Gateway feature | Since | Effect on this plan |
|---|---|---|
| `PUT /schedule`: replace all 8 groups; `enabled` is the scheduler master switch; answer is the read-back table | v0.1.0 | The one write path for sessions and actions |
| Write gate on every write: `501 write_unsupported` (unmapped / not supported), `403 write_unverified` (untested on this model; an installer can grant it with `PUT /write-override`), `409 checks_failing`, `503 device_not_identified` | v0.1.0 | The gateway decides which models are writable; we surface its answer |
| Roles `read-only < standard < expert < installer`; `PUT /schedule` and `PUT /work-mode` need **standard**; `403 insufficient_role` | v0.1.0 | Control needs a standard token. The API has no way to read a token's role |
| `write_budget` per setting in `State` and `ConfigEvent`; `429 write_budget` with `Retry-After`. Token bucket (burst 10, one back every 6 min by default) with `recharge_s`, `next_free_at` | v0.2.0; bucket v0.6.0 | One `PUT /schedule` costs one `schedule` token. A write the inverter already holds is skipped and costs nothing (`WithSkipUnchanged`) |
| `502 command_failed` with `applied: partial` and `inverter_exception` when the inverter refuses one of a schedule save's writes after taking earlier ones; min SoC on grid accepted 0..100 | v0.8.0 | We can tell a half-applied table from a refused one |
| `PUT /work-mode` (`self-use` / `feed-in`) | v0.1.0 | `feedin` "now", and the handback's work mode |
| `energy` lifetime counters, `counter-reset` system event | v0.2.0 | Already mapped by `_map_energy`; a reset mid-session needs re-baselining |
| Schedule override (`PUT/DELETE /schedule/override`), `yours` flag | v0.4.0; `yours` v0.11.0 | Not used now (see D-075 alternatives) |
| Schedule `revision` in `GET /state`: `PUT /schedule` with it writes only if the inverter still holds that table, else `409 schedule_changed`, nothing written, no budget spent. A repeat of a write that already landed succeeds. With the inverter offline, a write with a `revision` is `503 inverter_offline`, not queued | v0.12.0-rc.2 | Closes the lost-update window between our read and our write; sets the minimum version |
| `identity.schedule_power` (`max_w`, `source`): the highest `fd_pwr_w` the inverter accepts. Absent while unknown; only the KH10 has a value so far. A higher enabled group is `400 invalid_value` before anything is written, unless it is unchanged | v0.12.0-rc.3 | `max_power_w` on local (gap 7) |
| Tokenless reads off for new installs; the serial number needs a token | v0.12.0-rc.1 | With v0.12.0 as the minimum, a token is always needed (gap 10) |
| No Min SoC setting outside schedule groups | — | The cloud handback's Min-SoC capture (#4, #16) has no local counterpart |

## Gaps on our side

1. **No local schedule backend.** `FoxESSCloudAdapter`
   (`foxess_adapter.py:574`) and the 17 `_get_inverter` call sites use the
   cloud `Inverter` directly (`get_schedule`, `set_schedule`, `ledger`,
   `self_use`, `set_scheduler_enabled`, `get_min_soc`,
   `set_work_mode_direct`), synchronously in the executor.
   `FoxESSLocalClient` is async and read-only
   (`foxess/local_client.py:263-350`).
2. **No group mapper.** Cloud groups (`workMode` camel-case, `fdSoc`,
   `fdPwr`, `minSocOnGrid`, `maxSoc`, `endHour:endMinute` = window end)
   differ from gateway groups (`work_mode` kebab-case, `*_pct`, `*_w`,
   all 8 groups with `index`). The window minutes are the same numbers in
   both, the inverter's own registers: a group runs through its end minute.
3. **No write methods or error classes** in `FoxESSLocalClient`:
   `problem_to_error` exists, but nothing separates transient (`409
   command_in_flight`, `503 inverter_offline`, `503 schedule_unknown`),
   budget (`429`), refusal (`501`, `403`, `409 checks_failing`) and
   half-applied (`502 applied: partial`, `504 applied: unknown`) answers.
4. **Write budget.** Smart discharge may change power every minute
   (≥ 500 W). The default bucket sustains one write per 6 minutes, so a
   session runs it dry; a `429` today would count as an adapter error, and
   three open the circuit breaker (C-024).
5. **Refusals must be explained (C-020, C-026).** A model foxess-local
   will not write must end in a clear repair, not in a circuit breaker.
6. **Min SoC.** The handback (#4, #16) writes a persistent Min SoC
   setting that the gateway does not have.
7. **Device power limit (C-042).** The gateway declares it since
   v0.12.0-rc.3, for the KH10 only; other models need a fallback.
8. **Simulator (C-028).** `simulator/local_gateway.py` serves only
   `/state`, `/config`, `/events`.
9. **Leftover refusals** to remove once control works: `_get_inverter`,
   the deferred-discharge refusal (f240028), and discarding sessions on a
   switch to local (D-066).
10. **Token.** The local token is optional in the config flow. From
    v0.12.0 (the minimum is its rc.3), new installs need a token for reads and
    for the serial (which D-066 matches), and control needs a standard
    one. The config flow makes the token required for the local backend,
    and an entry without one gets a repair asking for it.
11. **Stale docs.** The requirements doc still says "requested (not yet
    implemented)" against v0.1.1; `write_budget` and `energy` exist now.
12. **Counter reset.** A `counter-reset` during a session with a feed-in
    target must re-baseline `feedin_start_kwh` (open item in D-064).

## Design

### D-075 (decided): control through full schedule-table writes

Every session and action writes the whole schedule table with `PUT
/schedule`, exactly as the cloud path writes it, so both backends share
one model: `_merge_with_existing` keeps every group we did not write,
`ScheduleLedger` records the groups we did (D-067 ownership, #47/#31),
C-018 refuses unmanaged modes, C-027 writes the safe-horizon end, C-009
keeps windows inside one day.

- **Shape.** A `ScheduleBackend` protocol holds what the adapter and the
  services need: `get_schedule`, `set_schedule`,
  `set_scheduler_enabled`, `set_work_mode`, `max_power_w`, `ledger`. The
  cloud `Inverter` already provides it; a `LocalScheduleBackend` maps it
  onto the gateway with the group mapper. `FoxESSCloudAdapter` becomes a
  schedule adapter over either backend, and `_get_inverter` returns the
  backend instead of refusing.
- **Sync calls.** The call sites run in the executor. The local backend
  runs the client's coroutines on the HA loop with
  `asyncio.run_coroutine_threadsafe(...).result(timeout)`, and asserts it
  is not called on the loop thread (that would deadlock). Converting the
  call sites to async is a separate refactor, not part of this plan.
- **Read-modify-write with `revision`.** The table and its `revision`
  are read from `GET /state` immediately before each write, the change is
  merged in, and the write carries that `revision`. The answer's read-back
  and new `revision` replace our copy. A foreign group (the owner's, or
  another token's override) is kept like an app-made group on the cloud.
  - **`409 schedule_changed`:** someone changed the table between our
    read and our write. Nothing was written and no budget was spent, so
    re-read, re-merge and send again, up to 3 attempts; then the action
    fails with a repair. This closes the lost-update window the cloud path
    still has.
  - **No `revision` yet:** `GET /state` leaves it out until the gateway
    has read the whole table (after a gateway restart). We wait and do not
    write without one, since that would replace whatever the inverter
    holds.
  - **Timeout (`504`, `applied: unknown`):** repeating the same write is
    safe, because a repeat of a write that already landed succeeds.
  - **Inverter offline (`503 inverter_offline`):** a write with a
    `revision` is refused, not queued for later. It counts as an adapter
    error, so the circuit breaker holds position and then aborts
    (C-024), as when the cloud is unreachable. We never fall back to a
    queued write without `revision`: it could land minutes later on a
    table that has changed since.
- **Start times and midnight.** A window that starts later today or
  tomorrow (#61) is written with its start time, as on the cloud, and the
  inverter waits for it. No session needs a write past 23:59 (C-009).
- **Power limit.** `max_power_w` is `identity.schedule_power.max_w`, and
  our own groups' `fd_pwr_w` is clamped to it (C-042 analogue); a group we
  did not write is sent back as it was read. The gateway
  leaves it out for models it has no confirmed value for: every model but
  the KH10 so far. There we fall back to `min(10500, capacity × 1050)`, the
  estimate C-042 calls wrong on the cloud, and say that it is an estimate.
  An overshoot may then be refused by the inverter (`502`,
  `inverter_exception`), which a repair explains. It is read again with
  every `GET /state`, because it is also absent until the inverter is
  identified.
- **Work mode.** `self_use` and `feedin` "now" use `PUT /work-mode`;
  modes in windows use groups.
- **Min SoC.** No local Min SoC setting: the handback writes no Min SoC
  and the capture (#4, #16) is skipped on local. This is documented as a
  backend difference.

**Alternatives considered.** The schedule override: one window, from now
until a time, placed and cleared by the gateway, so owner groups can never
be touched and a dead Home Assistant needs no teardown. Not used now: it
has no start time (a later-today or tomorrow window would start at once,
or would have to wait for HA at the start time), it holds one window per
token, an owner group starting inside it cuts it short, and it would give
the two backends different session models. It can be added later for
sessions that start now, if the parity cost turns out to be worth paying.

### Write budget: pacing with a reserve of 2

- The local backend tracks `write_budget.schedule` (`remaining`,
  `next_free_at`) from `GET /state` and every `ConfigEvent`, and updates
  it after each write's response.
- A brand-agnostic adapter hook, `write_headroom() -> int | None`, gives
  `smart_battery` the remaining writes; `None` means unbudgeted (cloud,
  entity backend).
- **Reserve: 2.** Pacing writes stop when `remaining` reaches 2; the
  session keeps its last power until a token comes back. Holding the
  power is safe: the group's `fd_soc` stops the inverter at min SoC
  (P-002), and the group's end is the C-027 safe horizon. The two reserved
  writes are for, in order of priority:
  1. teardown — removing the session's groups at its end or on cancel
     (C-025);
  2. suspension at min SoC or by the C-017 end-of-discharge guard
     (P-002);
  3. raising discharge power to the C-001 floor (P-001), which may use the
     reserve down to 1, so a teardown write is always left.
  If even teardown is refused, the group still ends on its own at the safe
  horizon, and the repair says so.
- A `429` is not an adapter error for the circuit breaker: it is the
  expected end of the budget. The session keeps running on the inverter,
  and `next_free_at` drives a retry. A `429` that hits the reserve is
  surfaced (C-026): the sensor shows that pacing is paused by the gateway's
  write budget, and the card says when it resumes.
- The setup screen and the docs recommend raising `writes.recharge_per_hour`
  for Home Assistant pacing; we do not change the gateway's settings.

### Refusals: all inverters, foxess-local decides

Control is offered on every inverter the local backend reads. Nothing is
gated on `identity.writes`; it is shown in diagnostics and on the control
card so the user can see in advance what foxess-local reports.

| Answer | Meaning | Handling |
|---|---|---|
| `501 write_unsupported` | foxess-local cannot write this setting on this model | Action fails with the gateway's `reason`; a repair says control is not available on this inverter through foxess-local. Not retried, not counted toward the circuit breaker |
| `403 write_unverified` | Untested on this model or firmware | As above, and the repair adds that an installer can allow it in foxess-local (`PUT /write-override`) |
| `409 checks_failing` | A plausibility check says the register map looks wrong | As above; not overridable, so the repair points at foxess-local's own checks |
| `403 insufficient_role` | The token is below standard | Repair asking for a standard token; control is refused until the entry's token changes |
| `503 device_not_identified`, `inverter_offline`, `schedule_unknown`, `409 command_in_flight` | Transient | Retried on the next tick; counts toward C-024 as today |
| `502 command_failed`, `applied: no` | Refused by the inverter, nothing landed | Adapter error (C-024) |
| `502 command_failed`, `applied: partial`; `504 command_failed`, `applied: unknown` | Some of the write may have landed | Re-read the table before anything else; treat as an adapter error. The ledger records only what the read-back shows |

A refusal during a running session ends it the same way as an abort
(C-024 → self-use, C-025 cleanup). The cleanup is attempted once and may
itself be refused; the repair then names the groups left on the inverter.

### Minimum gateway version: v0.12.0-rc.3

Two contracts set the minimum (owner's decision, 2026-12-30):

- **The schedule `revision`** (rc.2): the conditional table write that makes
  read-modify-write safe against the owner, the FoxESS app or another
  automation changing the table between our read and our write. Without it a
  session write can silently undo their change, and a teardown can restore
  groups they had removed.
- **`identity.schedule_power`** (rc.3): the inverter's maximum schedule
  power. From rc.3 on, a missing value on an identified inverter means one
  thing only: foxess-local has none confirmed for this model. The gateway
  being too old is ruled out.

The check is "≥ 0.12.0-rc.3", permanently. In version order rc.3 comes
before 0.12.0, so v0.12.0 and later pass it without a code change, and the
KH10 trial (iteration 3) can run on the rc. The minimum moves only when a
contract this plan uses changes, never on a release date: raising it later
would refuse a gateway that was accepted before. v0.12.0 also turns off
tokenless reads for new installs, so a token is always required (gap 10).

v0.11.0 is not needed for its own sake. It was in the first draft only
for `yours` on the schedule override, which table writes do not use.

Older write semantics the plan relies on, all included in v0.12.0:

- `applied: partial` and `inverter_exception`. A schedule save is several
  inverter writes. Before v0.8.0, a save the inverter refused after taking
  some of them looked the same as one that wrote nothing, so the ledger
  could record groups the inverter does not hold, or miss ones it does.
- Min SoC on grid accepted from 0 to 100. Before v0.8.0 the gateway floored
  it at 10 % and refused lower values that the cloud path writes.
- The token-bucket budget (v0.6.0), which the pacing above models.

The version comes from `GET /config` `version`. Below the minimum,
control is refused with a repair asking to update foxess-local; reading
still works. The simulator and the E2E tests model only the minimum's
contract, so nothing older would be tested.

## Iterations

1. **Foundation, no behaviour change.**
   - Client write methods (`put_schedule`, `put_work_mode`) and the
     error classes.
   - Group mapper, with round-trip tests against the gateway fixtures.
   - Version check and the token prompt (gap 10).
   - Simulator: `PUT /schedule` and `PUT /work-mode` with read-back,
     `revision` and `409 schedule_changed`, `503 inverter_offline` for a
     write with a `revision`, the token bucket, `429`, the write gate's
     refusals per model, and `applied: partial`.
   - Refresh the requirements doc: mark the conditional write delivered
     (v0.12.0-rc.2) and ask for the declared device maximum (delivered
     in v0.12.0-rc.3).
   Found while building it, for iteration 2:
   - **A slot keeps its own fields.** Import / export limit, solar flag
     and after-cut-off action belong to the slot, and a field left out of
     a write keeps the old value. The mapper keeps every held group in its
     slot and states these fields on new groups. The values for our force
     groups (no limits, `pv: true`, `after_cutoff: self-use`) need
     confirming in the live trial.
   - **`_merge_with_existing` cannot be reused as it is.** It drops every
     Self Use group, which on the gateway includes the owner's all-day
     default group and its min SoC, and `_sanitize_group` raises an
     owner's `fdSoc` below 11. On local, keep groups we did not write
     untouched and put ours in a slot before the all-day one (the
     lowest-numbered window wins); the mapper already places it so.
   - **Touching windows lose a minute.** The gateway refuses two windows
     that share a minute, so the mapper trims our group. The ledger must
     claim the group as read back, not as asked.
2. **Sessions and actions.**
   - `ScheduleBackend`, `LocalScheduleBackend`, the schedule adapter over
     both backends.
   - Remove `local_control_unavailable`, the deferred-discharge refusal
     and the D-066 session discard.
   - Budget hook and the reserve.
   - Refusal handling and repairs.
   - Tests:
     - brand-agnostic pacing with `FakeAdapter` budgets (C-040);
     - E2E on local (C-029): smart charge and discharge lifecycle,
       `force_*` for later today and tomorrow (the inverter waits for the
       start), `feedin`, `backup`, `clear_overrides`, handback, and owner
       groups left intact;
     - budget at the reserve: pacing holds, teardown still writes;
     - an owner edit between our read and our write: `409`, re-read,
       the owner's group kept; three `409`s in a row fail with a repair;
     - no `revision` yet after a gateway restart: no write until it
       appears;
     - a refusing model: the action fails with a repair and the session
       ends cleanly;
     - gateway restart and HA restart mid-session.
3. **Live trial on our KH10** behind a beta, with a standard token. Until
   then the README calls local control a beta tested on a simulator only.

Iterations 1 and 2 are the next iteration's scope.

## Still open

- Whether the schedule override is worth adding later for sessions that
  start now (D-075 alternatives).
- For the live trial: do the values we state on our force groups (no
  limits, `pv: true`, `after_cutoff: self-use`) do what the cloud's groups
  do on a KH10? Does a group in a lower slot really win over the all-day
  one? Is the pacing good enough on the default write budget?
- Values of `schedule_power` for models other than the KH10.
