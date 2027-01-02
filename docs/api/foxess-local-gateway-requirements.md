---
project: FoxESS Control
audience: foxess-local gateway developers
status: delivered (§1-§5)
written: 2026-11-19, updated 2027-01-02
against: foxess-local v0.12.0-rc.3, /api/v1/openapi.yaml 1.0.0
---

# What the foxess-control local backend needs from the gateway

The foxess-control integration is gaining a **local backend** that talks to
foxess-local instead of the FoxESS cloud. This document says what the
integration expects beyond the gateway's original API, precisely enough to
implement and test against.

| Need | Status |
|---|---|
| §1 Lifetime energy counters | Delivered in v0.2.0 |
| §2 Write-budget visibility | Delivered in v0.2.0; a token bucket (`recharge_s`) since v0.6.0 |
| §3 Conditional schedule write | Delivered in v0.12.0-rc.2 |
| §4 Maximum schedule power | Delivered in v0.12.0-rc.3, for the KH10; other models as their values are confirmed |
| §5 The battery's own energy totals | Delivered in v0.12.0 (first in rc.9) |

Units follow the existing API: watts as integers. New energy fields are
kWh (see §1).

## 1. Lifetime energy counters

### Why

The integration's Energy-dashboard sensors are lifetime counters. The
smart-discharge **feed-in energy target** (`feedin_target_kwh`) is also
paced from one: the session records the feed-in counter at its start and
stops once `counter − start ≥ target`. Today these come from the FoxESS
cloud's cumulative variables. The gateway has only instantaneous power
and `/history` totals over fixed ranges. Those totals can't serve
either use, because they aren't monotonic and they reset with the range.

### Fields

Add an `energy` object to `State`, so it appears in `GET /state` and in
`ConfigEvent.state`:

| Field | Meaning | Cloud equivalent | Priority |
|---|---|---|---|
| `grid_export_kwh` | Energy exported to the grid | `feedin` | **required** — paces the feed-in target |
| `grid_import_kwh` | Energy imported from the grid | `gridConsumption` | required |
| `pv_kwh` | Photovoltaic yield only | `PVEnergyTotal` | required |
| `battery_charge_kwh` | Energy into the battery | `chargeEnergyToTal` | required |
| `battery_discharge_kwh` | Energy out of the battery | `dischargeEnergyToTal` | required |
| `load_kwh` | Household consumption | `loads` | nice to have |
| `output_kwh` | Inverter AC output (PV + battery discharge) | `generation` | nice to have |

Plus `energy.as_of` (date-time): when the counters were last read.

### Contract

1. **Source.** Prefer the inverter's own lifetime-total registers, so
   the values survive gateway restarts. (The battery ones do not match
   FoxESS's energy page: see §5.) If the
   gateway integrates power for any field instead, it must persist the
   running total and say so per field. An `energy.sources` map
   (`register` | `integrated`) would do.
2. **Monotonic.** A counter never decreases. If the inverter's register
   goes backwards (inverter replaced, firmware reset), report the new
   value. Also emit a `system` event (`type: counter-reset`, the field in
   `detail`), so the integration can re-baseline instead of booking a
   negative delta.
3. **Nulls.** Each field is `null` until its first read, and `null`
   (not 0) when this model doesn't report it. The integration shows
   `null` as *unavailable*.
4. **Freshness.** Read at least every **60 s**: the discharge listener
   ticks every 60 s and checks the feed-in target on each tick.
   Resolution of **0.1 kWh** or finer.
5. **Streaming.** Include `energy` in the `snapshot` SSE event whenever
   it has changed since the last snapshot that carried it, or in every
   snapshot (it's small). The integration doesn't want to poll
   `/state` for counters while it's subscribed to `/events`.

## 2. Write-budget visibility

### Why

The gateway accepts at most 10 confirmed writes per setting per hour and
refuses the rest with HTTP 429. Smart discharge adjusts the
force-discharge power every 60 s, writing whenever it moves by 500 W or
more, and every adjustment is a `PUT /schedule`. Hitting a 429 halfway
through a session is dangerous. The integration counts it as an adapter
error, and three in a row open its circuit breaker. Worse, a 429 could
refuse a **safety** write: suspending the discharge at the minimum SoC
or before grid import (foxess-control's P-001 / P-002).

The integration will pace itself against the budget. It will coarsen
its power adjustments as the budget drains and always keep the last
writes for safety actions. To do that it has to *see* the budget.

### Fields

Add `write_budget` to `State`, so it appears in `GET /state` and in
`ConfigEvent.state`. It's keyed by the same feature names as
`identity.writes`:

```json
"write_budget": {
  "schedule":   {"limit": 10, "remaining": 7, "window_s": 3600, "next_free_at": "2026-11-19T01:12:00+11:00"},
  "work_mode":  {"limit": 10, "remaining": 10, "window_s": 3600, "next_free_at": null},
  "power_limits": { ... }
}
```

- `remaining`: real writes still allowed in the current window.
- `next_free_at`: when the oldest counted write leaves the window, so
  `remaining` goes up by one. `null` when `remaining == limit`.
- Only budgeted settings appear. A setting that isn't listed is
  treated as unbudgeted.

### Contract

1. **Which writes count.** Say so in the spec. The integration
   assumes: one `PUT /schedule` counts as **one** `schedule` write,
   however many groups changed. A write whose value already matches the
   inverter (not sent, per `/schedule`'s docs) counts **zero**. A
   refused write (4xx/5xx before sending) counts zero. A `504` with
   `applied: unknown` counts one.
2. **Changes push.** Each counted write's `ConfigEvent` carries the
   updated `write_budget`, so the integration doesn't have to re-read
   `/state`.
3. **The 429 response** is a Problem with `code: write_budget`, the
   `setting`, `remaining: 0`, `next_free_at`, and a `Retry-After`
   header.
4. **The limit is configurable** (ideally per setting), and the
   configured value is what `limit` reports. The integration reads
   `limit` and never hard-codes 10.

## 3. Conditional schedule write (delivered)

`PUT /schedule` replaces the whole table, so a client that merges its group
into the table it read could undo a change made in between. Since
v0.12.0-rc.2 the schedule carries a `revision`. A write that sends it back
is `409 schedule_changed`, with nothing written, if the inverter's table is
another one by then. The integration always sends it.

## 4. Maximum schedule power (delivered)

Before v0.12.0-rc.3, `PUT /schedule` accepted `fd_pwr_w` 0..10500 on every
model. Guessing the device's own limit from its capacity is too high on some
models (the inverter may refuse the write) and too low on others.

The gateway serves one optional object in `identity` in `GET /state`:

```json
"schedule_power": {"max_w": 10500, "source": "device"}
```

- `max_w`: the highest `fd_pwr_w` this inverter accepts in a schedule
  group. Not the nameplate rating, and not reduced for the current
  `power_limit_pct`, export limit, temperature or SoC.
- `source`: `device` (read from the inverter), `model` (a table of
  confirmed models) or `installer` (a setting).
- **Absent while unknown.** A default of 10500 could not be told from a
  real limit.
- A higher `fd_pwr_w` is refused with `400 invalid_value` before
  writing, except on a group that is unchanged from the table the inverter
  holds.

Without a value the integration falls back to its estimate. v0.12.0-rc.3 is
the oldest gateway it will control an inverter through, so a missing value
on an identified inverter always means "not confirmed for this model".

Still useful: values for more models. The FoxESS cloud declares the same
figure as the `fdpwr` maximum in `/op/v3/device/scheduler/get`
`properties`.

## 5. The battery's own energy totals (delivered)

Delivered in v0.12.0 (first in rc.9) as requested below, and all three
acceptance checks pass. On a live KH10 on 2027-01-02 the gateway and the cloud
read the same 22:42:55 AEDT snapshot as 7646.6 kWh in and 7184.7 out. That
confirms the 0.1 kWh unit and the 32-bit width, which the protocol profile now
records.

### Why

FoxESS keeps two pairs of lifetime battery counters, and they disagree.
On a KH10 on 2027-01-02, in kWh:

| Counter | Charged | Discharged | Returned |
|---|---|---|---|
| Inverter (`energy.battery_charge_kwh`, `battery_discharge_kwh`) | 7354.2 | 8319.2 | 113 %, impossible |
| Battery (cloud `batChargeEnergyToTal`, `totalDischargeKW`) | 7646.6 | 7184.3 | 94 % |

FoxESS's energy page shows the battery's pair. foxess-control has sensors
for it (issue #19), which stayed unavailable on the gateway because `State`
had only the inverter's pair.

### Source

The gateway already receives both counters in the snapshot it decodes as
`snap61`, about every 5 minutes: tag `187a`, which the protocol profile (§4)
lists as "lifetime energy in / out, 0.1 kWh (unit a hypothesis)". The profile's
own fit supports that unit: 10.16 counts per inverter-measured kWh while
charging and 9.44 while discharging, so 0.098 and 0.106 kWh per count. So do
the totals:

| | `187a` in | `187a` out | Out / in |
|---|---|---|---|
| `internal/frame/testdata/slice/c2s.bin` (2026-11-05) | 6295.2 kWh | 5899.4 kWh | 93.7 % |
| Cloud, 2027-01-02 | 7646.6 kWh | 7184.3 kWh | 94.0 % |

The difference is 23 kWh in and 22 kWh out a day, normal use for this
system.

**Read them as 32 bits**, little-endian: in at `[0:4]`, out at `[4:8]`. The
profile has `u16` at `[0:2]` and `[4:6]`. At 0.1 kWh that wraps at 6553.6 kWh,
which this battery has passed: 7646.6 kWh would read as 1093.0. The same
fixture shows the width in the neighbouring tag `1879`, whose bytes
`5d390200` and `43260200` have a non-zero high word.

**`1879` is probably 0.1 Ah**, which the profile leaves open. Its discharge
counter in the fixture is 140867. Read as 14086.7 Ah, that is 0.4188 kWh per
Ah against `187a`; the cloud's `totalDischargeAh` of 17203.7 gives 0.4176
against `totalDischargeKW`. Not needed here. It is not a source for these
fields: kWh from it would be an estimate.

### Fields

In `State.energy`:

| Field | Meaning | Cloud equivalent |
|---|---|---|
| `bms_charge_kwh` | Energy into the battery, by its own counter | `batChargeEnergyToTal` |
| `bms_discharge_kwh` | Energy out of the battery, by its own counter | `totalDischargeKW` |
| `bms_as_of` | When the snapshot carrying them arrived | |

### Contract

1. **Beside the existing pair, not instead of it.** Changing what
   `battery_charge_kwh` reads would make every existing history jump.
2. **Nulls.** `null` (not 0) until the first snapshot after a start, and on a
   model or firmware without the tag. foxess-control treats an absent field
   the same way, so older gateways keep working.
3. **Own timestamp.** `energy.as_of` covers the 30 s register read; these
   change about every 5 minutes.
4. **Monotonic**, with the `counter-reset` event, as in §1.
5. **Streaming** in the `snapshot` event, as the other `energy` fields.
6. **`sources`**: `bms` for both. The spec's text for `register` says it
   "matches the FoxESS app", which is not true of the battery pair.

Battery throughput needs no field: it is the sum of the two.

### Acceptance

- The fixture above decodes to 6295.2 and 5899.4 kWh.
- A synthetic tag with in = 76466 decodes to 7646.6 kWh, not 1093.0.
- On a live KH10, both fields are within 1 kWh of the cloud's two variables
  read within the same 5 minutes. This also settles the unit.

## 6. Spec discrepancies noticed

Noticed in v0.1.1, not blocking. These came up while mapping the live responses to the
schema:

- `429` and `code: write_budget` appear in the descriptions of
  `/current-limits`, `/port-limits`, `/battery-currents`,
  `/power-limit` and `/eps-mode`. They're missing from those responses
  lists, from `/schedule`'s and `/work-mode`'s (which the home-assistant
  doc says are rationed too), and from the `Problem.code` enum.
- `GET /state` returns a top-level `ts` that `State` doesn't declare.
- `GET /config` returns `forward_mode` that `Config` doesn't declare.
- `GET /compatibility` returns `layout` and `third_party` that
  `CompatibilityReport` doesn't declare.
- `Config.time_zone` reads `"Local (AEDT)"` on a live install, so the
  IANA name isn't available. The integration compares schedule windows
  in HA's time zone, so an IANA name (e.g. `Australia/Sydney`) would let
  it detect a host/HA time-zone mismatch.
