# FoxESS Control

A Home Assistant custom integration for monitoring and controlling FoxESS inverter battery modes.

FoxESS Control polls real-time inverter data (battery SoC, charge/discharge power, solar generation, house load, temperature) and provides actions for force charge, force discharge, smart charge/discharge with SoC targets, and feed-in management. It supports two backends: the **FoxESS Cloud API** and **local entity mode** via [foxess_modbus](https://github.com/nathanmarlor/foxess_modbus). It includes comprehensive polled sensors and can fully replace the [foxess-ha](https://github.com/macxq/foxess-ha) integration — see [Migrating from foxess-ha](#migrating-from-foxess-ha).

## Gallery

### Overview card

| Idle | Discharging |
| ---- | ----------- |
| ![Overview card idle](docs/images/overview-idle.png) | ![Overview card discharging](docs/images/overview-discharging.png) |

### Control card

| Idle | Deferred | Charging | Discharging |
| ---- | -------- | -------- | ----------- |
| ![Control card idle](docs/images/control-idle.png) | ![Control card deferred](docs/images/control-deferred.png) | ![Control card charging](docs/images/control-charging.png) | ![Control card discharging](docs/images/control-discharging.png) |




## Prerequisites

- A FoxESS inverter connected to FoxESS Cloud
- A FoxESS Cloud API key (generate one at [foxesscloud.com](https://www.foxesscloud.com/) under User Profile > API Management) — for a North American account, at [portal.foxesscloud.us](https://portal.foxesscloud.us/) instead
- Your inverter's device serial number

> **Note:** If you use [foxess_modbus](https://github.com/nathanmarlor/foxess_modbus), the cloud API key is optional. See [Entity mode](#entity-mode-foxess_modbus-interop) for details.
>
> **Note:** If you run a [foxess-local](https://github.com/nicois/foxess-local) gateway, no cloud account is needed for sensors. See [Local gateway](#local-gateway-foxess-local).

## Installation

### HACS (recommended)

1. Open HACS in your Home Assistant instance.
2. Go to **Integrations**.
3. Click the three-dot menu in the top right and select **Custom repositories**.
4. Add the repository URL (e.g. `https://github.com/nicois/foxess-control`) with category **Integration**.
5. Click **Add**.
6. Search for "FoxESS Control" in the HACS integrations list and click **Download**.
7. Restart Home Assistant.

> **Important — it won't appear by itself.** HACS only *downloads* the files. After the restart, FoxESS Control will **not** show up on its own under Settings → Devices & Services. You must add it: go to **Settings → Devices & Services → ＋ Add Integration**, search for **FoxESS Control**, and follow the [Configuration](#configuration) steps below. (This is normal for HACS integrations — downloading and adding are two separate steps.)

### Home Assistant Add-on

1. Go to **Settings > Add-ons > Add-on Store**.
2. Click **⋮ > Repositories** and add `https://github.com/nicois/foxess-control`.
3. Install **FoxESS Control** from the store and start it.
4. Restart Home Assistant.

> After restarting, add the integration: **Settings → Devices & Services → ＋ Add Integration → FoxESS Control** (see [Configuration](#configuration)). The add-on only copies the integration's files into your config; it does not add the integration for you.

### Manual

1. Copy the `custom_components/foxess_control` directory into your Home Assistant `config/custom_components/` directory.
2. Restart Home Assistant.

> Then add it via **Settings → Devices & Services → ＋ Add Integration → FoxESS Control** (see [Configuration](#configuration)).

## Configuration

1. Go to **Settings > Devices & Services > Add Integration**.
2. Search for **FoxESS Control**.
3. Choose how the inverter is reached: **FoxESS Cloud (API key)**, **Local gateway** (see [Local gateway](#local-gateway-foxess-local)), or — when foxess_modbus is installed — the [entity mode](#entity-mode-foxess_modbus-interop) option.
4. For the cloud, enter your **API Key** and **Device Serial Number**. The integration validates your credentials by querying the FoxESS Cloud API. If successful, the integration is added.

### Web credentials (optional)

**Account region:** leave it on *Global* unless your FoxESS account was created in North America (portal.foxesscloud.us). An API key only works in its own region. North American support is new, and live data there is unconfirmed; if it does not connect, leave the web credentials blank and the integration polls every 5 minutes.

After entering your API key and serial, an optional second step allows you to provide your **FoxESS Cloud web portal** username and password (the same credentials you use to log in at [foxesscloud.com](https://www.foxesscloud.com/)). These enable the real-time WebSocket data feature (see below). You can skip this step and add credentials later via **Configure > Reconfigure**.

The web portal API uses an obfuscated signature algorithm (shipped as a WebAssembly module) for request authentication. See [docs/wasm-signature.md](docs/wasm-signature.md) for a full explanation of why this is necessary and how it works.

> **Architecture note:** The WebAssembly signing uses `wasmtime`, which ships prebuilt wheels only for 64-bit x86_64 and arm64 (aarch64). On **32-bit ARM** (armv7/armhf) `wasmtime` cannot be installed, so the optional web-credentials / real-time WebSocket feature is unavailable there — but the integration itself loads and works normally on cloud-API polling. (`wasmtime` is only imported when web credentials are actually configured, so a missing wheel never blocks the integration from loading.)

FoxESS has two web logins, and some accounts are only known to the newer (v2) one, which [foxesscloud.com/v2](https://www.foxesscloud.com/v2/login) uses. **Web Login** is set to **Automatic** by default: it tries the original (v1) login first, and the v2 login only if FoxESS does not know your username there. Choose **v1** or **v2** to always use the same one. Existing installs need no change.

You can enter either your raw password or its MD5 hash. If you prefer not to type your password into the HA UI, generate the hash beforehand:

```bash
echo -n 'YourPassword' | md5sum | cut -d' ' -f1
```

> **Important:** Use `echo -n` (no trailing newline). Plain `echo` adds a newline which produces a different hash.

### Real-time WebSocket data

When web credentials are configured, the integration can connect to an undocumented FoxESS Cloud WebSocket that streams inverter data every ~5 seconds (vs the standard 5-minute REST API polls). This is used during smart sessions to detect and react to load spikes faster, reducing the risk of accidental grid import.

The **WebSocket real-time data mode** option controls when the WebSocket is used:

| Mode | Behaviour |
|---|---|
| **Auto** (default) | WS connects only during active forced discharge — the highest-risk window where a load spike between polls can cause grid import. |
| **All smart sessions** | WS also connects during smart charge and deferred discharge phases, so the overview card updates every ~5 seconds during any smart operation. |
| **Always connected** | WS connects at startup and stays connected regardless of session state. Useful for dashboards showing real-time power flow. Includes a watchdog that recovers the connection after transient failures. |

The WebSocket is best-effort: if the connection fails, the integration falls back to standard REST polling with no loss of functionality. Entity mode users (foxess_modbus) already have fast local data and are unaffected.

### Options

After setup, click **Configure** on the integration entry to adjust:

| Option | Default | Range | Description |
|---|---|---|---|
| Minimum SoC on Grid | 15% | 0-100% | The minimum battery state of charge to maintain when on grid. Applied to all schedule operations. |
| API Polling Interval | 300 s (cloud) / 30 s (entity mode) | 60-600 s | How often to poll for real-time data. In cloud mode, defaults to 5 minutes to stay within the FoxESS API quota. In entity mode, defaults to 30 seconds since reads are local. |
| Battery Capacity | 0.0 kWh | 0-100 kWh | Total usable battery capacity in kWh. Required for `smart_charge` power calculations. |
| Min Power Change | 500 W | 0-5000 W | Minimum watt change before updating the charge schedule during `smart_charge`. Lower values improve SoC tracking, higher values reduce API calls. |
| Minimum API fdSoc | 11% | 0-11% | The minimum `fdSoc` value sent to the FoxESS API. The API normally rejects values below 11 (errno 40257). Only lower this if you know your firmware supports it. |
| Smart Headroom | 10% | 0-25% | Spare capacity reserved during `smart_charge` and `smart_discharge` for transient load variation. Applied as both a time buffer (plan to finish in 90% of the window) and a power multiplier (request 110% of the calculated rate). For smart charge, lower values charge more slowly and defer longer; higher values start earlier and charge faster. For smart discharge, the headroom determines how long the deferred self-use phase lasts — lower values defer longer (start forced discharge later), higher values start earlier. When a feed-in energy limit is set, the headroom is doubled (up to 40%) to account for household consumption reducing the effective export rate — _except_ on sites where the configured **Grid Export Limit** (below) is meaningfully smaller than inverter max power and projected peak load is within the clamp's slack, in which case the hardware clamp already shields export rate from load volatility and the single headroom is used. Set to 0 for no headroom (not recommended — transient loads may prevent reaching the target). |
| Grid Export Limit | 5000 W | 0-20000 W | Net export cap set on the inverter (DNO / firmware limit). When non-zero, smart discharge deferral treats this as the effective maximum export rate and the active-discharge phase requests inverter max power, letting the hardware actuator do the export capping. Set to 0 for legacy power-pacing behaviour. |
| WebSocket real-time data mode | Auto | Auto / All smart sessions / Always connected | When web credentials are configured, controls when the real-time WebSocket is used. See [Real-time WebSocket data](#real-time-websocket-data). |
| Schedule write API | Auto | Auto / v0 / v1 | **Cloud mode.** Which FoxESS Open API version writes schedules. **Auto** uses v0 and switches to v1 only if the inverter rejects v0 writes, as some models (e.g. EVO) do; after that it keeps using v1 until Home Assistant restarts. Choose **v1** if your inverter only accepts v1, to skip the failed v0 attempt after each restart, or **v0** to never try v1. The diagnostics download shows the version in use under `schedule.api_version`. |
| Additional solar power variable | _(blank)_ | FoxESS variable name | **Cloud mode, optional.** For AC-coupled systems where a second inverter's generation is reported in a separate FoxESS telemetry variable (commonly `meterPower2`) rather than the FoxESS `pvPower` reading. When set, that variable is polled and its value is **added** to `pvPower`, so the smart charge/discharge algorithms see true total generation. Added raw (sign depends on your CT orientation); leave blank unless you have a second AC-coupled inverter. If the named variable is never returned by the API (typo or unsupported name), a diagnostics error is recorded after a few polls. |

> **Warning:** The inverter's behaviour when it reaches this SoC level during force discharge or feed-in is unintuitive. Consider using an automation to cancel the override before the battery reaches this level. See [Known limitations](#known-limitations).

### Entity mode (foxess_modbus interop)

If you use [foxess_modbus](https://github.com/nathanmarlor/foxess_modbus) for local Modbus control, foxess_control can optionally read inverter state from and write mode changes to foxess_modbus's HA entities instead of the FoxESS Cloud API. This gives you fast local control combined with foxess_control's smart charge/discharge algorithms — no cloud API connection required.

**Setup:** When foxess_modbus is installed, the **initial setup** offers a choice between *FoxESS Cloud (API key)* and *Use my foxess_modbus inverter (no API key needed)*. Choosing the modbus option configures entity mode directly — mapping the inverter entities and battery settings — with no cloud API key required. Entities are **auto-detected** from the foxess_modbus entity registry and pre-populated; you can override any mapping if the auto-detection picks the wrong entity. You can also change the mappings later via the integration's **Configure** (options) screen.

If foxess_modbus is not installed, the entity-mode option is not offered, and the entity mapping step is hidden entirely.

| Option | Domain | Required | Description |
|---|---|---|---|
| Work Mode Entity | `select` | Yes | foxess_modbus work mode select entity. Setting this enables entity mode. |
| Charge Power Entity | `number` | For smart charge | foxess_modbus charge power number entity. |
| Discharge Power Entity | `number` | For smart discharge | foxess_modbus discharge power number entity. |
| Min SoC Entity | `number` | No | foxess_modbus min SoC number entity. |
| SoC Entity | `sensor` | No | Battery SoC sensor (overrides cloud polling). |
| Loads Power Entity | `sensor` | No | House load sensor (improves consumption-aware charging). |
| PV Power Entity | `sensor` | No | Solar generation sensor (improves charge deferral). |
| Feed-in Energy Entity | `sensor` | No | Cumulative feed-in energy sensor (for discharge energy limits). |
| Battery Charge Power Entity | `sensor` | No | Battery charge power sensor (populates overview card charge rate). |
| Battery Discharge Power Entity | `sensor` | No | Battery discharge power sensor (populates overview card discharge rate). |
| Grid Consumption Power Entity | `sensor` | No | Grid import power sensor (populates overview card grid section). |
| Grid Feed-in Power Entity | `sensor` | No | Grid export power sensor (populates overview card grid section). |
| Max Grid Export Limit Entity | `number` | No | foxess_modbus "Max Grid Export Limit" number entity. When mapped, smart discharge controls feed-in by writing this entity each tick (clamped to `[peak × 1.5, Grid Export Limit]`) instead of modulating the cloud schedule's `fdPwr`. The cloud schedule is pinned at inverter max. Every session exit path reverts the entity to the configured **Grid Export Limit** above. Optional — when unmapped, discharge pacing stays on the cloud-schedule path. |
| Inverter Rated Power | — | No | Inverter's maximum power in watts (default 12000). Used as the default power limit when no explicit power is specified in actions. In cloud mode this is queried from the API automatically. |

When entity mode is active:

- **No cloud connection required.** The FoxESS Cloud API key is not needed. If provided, it is unused while entity mode is active.
- **Reads** come from HA entity states (polled every 30 seconds by default) instead of the FoxESS Cloud API.
- **Automatic unit conversion**: source entity units are read from `unit_of_measurement` and converted to match the cloud API format (e.g. W→kW, Wh→kWh) using HA's built-in unit converters. No manual unit configuration needed.
- **Writes** use `select.select_option` and `number.set_value` service calls to foxess_modbus entities instead of the cloud API scheduler.
- All actions (`force_charge`, `smart_charge`, `smart_discharge`, `feedin`, `clear_overrides`) work identically — only the underlying transport changes.
- Schedule merging and multi-window management are not used; foxess_control sets the mode directly.
- Smart session recovery after HA restart works without checking cloud schedule state.

### Local gateway (foxess-local)

[foxess-local](https://github.com/nicois/foxess-local) is a gateway that owns your inverter's connection on your own network and serves a local API. With the **Local gateway** backend, FoxESS Control reads the inverter from the gateway instead of the FoxESS Cloud: no cloud account, no API rate limits, and live values about every 5 seconds over the gateway's event stream.

> **Control is new and in beta.** The actions work through the gateway since 1.0.24-beta.3. So far they have been tested against a simulator, not on real inverters. Watch the first sessions.

**Control needs:**

- foxess-local **v0.12.0-rc.3** or later;
- an access token with the **standard** role;
- an inverter foxess-local can write to. It decides that per model and firmware. Only the KH10 is confirmed so far; on others an installer may have to allow untested writes in foxess-local. If the gateway refuses, the action fails and a repair says why.

**How it differs from the cloud backend:**

- **Your own schedule groups are never rewritten.** Every change is made to the schedule the inverter holds at that moment, and only if nobody changed it in between. Your groups go back exactly as they were, including limits the cloud API does not show.
- **Writes are limited.** foxess-local allows 10 schedule changes in a row, then one every 6 minutes by default. Smart sessions therefore change power less often, and keep the last 2 writes to suspend and end the session safely. The card shows when power adjustments are paused and when they resume. For closer pacing, raise `writes.recharge_per_hour` in foxess-local.
- **Keep schedule group 1 free.** The inverter runs the lowest-numbered group that covers the current time, so an action needs a free group before your all-day group.
- **Min SoC on Grid** applies while an action or session is running. Outside it, the gateway has no such setting: your inverter's own schedule decides. `clear_overrides` and *Release the inverter when idle* do not change it.
- **Maximum power** comes from the gateway if it knows your model, otherwise it is estimated from the model name. If the inverter refuses the power, set a lower **Inverter power** in the options.

**Setup:** choose **Local gateway** in the initial setup, then enter:

| Field | Description |
|---|---|
| Gateway URL | The gateway's address, e.g. `http://foxess.local:18080`. A trailing `/api/v1` is accepted. |
| Access token | A token from the gateway's web UI (**More → Settings → Access tokens**). Required: new foxess-local installs refuse reads without one, and the inverter's serial number is only shown to a token. Give it the **standard** role: the actions need it. A read-only token gives sensors only. Pasting the `Bearer …` form is fine. |

The integration checks the gateway by reading its live state. The inverter must be identified by the gateway (connected at least once), because its serial number becomes the entry's identity. The gateway's battery capacity pre-fills the **Battery Capacity** option.

**Switching an existing installation:** you do not need to remove anything. On the existing FoxESS Control entry, choose **⋮ → Reconfigure → Local gateway (foxess-local)** and enter the gateway URL and token. The same entry is switched in place, so every entity keeps its entity id and history, and your dashboards, automations, helpers, Energy dashboard and options carry on unchanged. Your cloud API key and web login are kept, so going back is **Reconfigure → FoxESS Cloud (API key)**, with the key already filled in.

- The gateway must report the same inverter (serial number) as the entry. A gateway for a different inverter is refused.
- A switch is refused while a smart charge or smart discharge session is running. Cancel the session or let it finish first.
- A title the integration generated follows the backend (`FoxESS <serial>` / `<model> <serial> (local)`); a title you chose is kept.

When the local backend is active:

- **Data Freshness** reads `local`, and the cards show a **Local** badge. It goes stale after 3 minutes without an update (normally values arrive every ~5 s).
- If the gateway reports the inverter offline, or its event stream goes silent for 20 seconds, values stop being presented as live. If the gateway itself is unreachable, the entities become unavailable rather than showing old numbers.
- Lifetime energy sensors (feed-in, grid consumption, solar, battery charge/discharge, load, inverter output) come from the inverter's own counters via the gateway. The battery ones can differ from FoxESS's energy page. The two *battery total* sensors match it, and need foxess-local v0.12.0-rc.9 or later; after a gateway restart they can be unavailable for about 5 minutes.
- **Download diagnostics** includes a `local_gateway` section: stream health, the gateway's identity and write support, its write budget, and whether its time zone matches Home Assistant's. A mismatch would shift every schedule window once control is available.

## Actions

The integration registers seven actions (services) under the `foxess_control` domain. These are intended to be called from automations.

Most actions accept a `replace_conflicts` parameter. In cloud mode, the inverter's schedule can hold multiple time-windowed override groups (e.g. a `ForceCharge` window and a `ForceDischarge` window). If a new override's time window overlaps with an existing override of a **different** mode, the action aborts by default to prevent conflicts. Setting `replace_conflicts: true` silently removes the overlapping overrides instead. In entity mode (no multi-window schedule), this parameter has no effect.

### `foxess_control.backup`

Puts the inverter into **Backup** mode for a specified duration: solar still charges the battery, but the battery does not discharge to the house, so the house runs from solar and the grid. Useful for keeping the battery for later, for example during a free or cheap grid-power window. The inverter reverts to self-use when the window ends. Does not cancel running smart charge/discharge sessions.

A Backup group you created in the FoxESS app is treated like any other override: this action replaces it, an overlapping window is a conflict unless `replace_conflicts` is set, and `clear_overrides` removes it. A non-overlapping one is left alone, and Backup groups are never removed automatically.

| Parameter | Required | Default | Description |
|---|---|---|---|
| `duration` | Yes | | How long to stay in Backup mode. Maximum 4 hours. Must not extend past midnight. |
| `start_time` | No | Now | Time of day to start the override (e.g. `"11:00:00"`). |
| `replace_conflicts` | No | false | Remove conflicting overrides instead of aborting. |

```yaml
action: foxess_control.backup
data:
  start_time: "11:00:00"
  duration: "03:00:00"
```

### `foxess_control.clear_overrides`

Clears overrides and returns the inverter to self-use mode. If `mode` is specified, only overrides of that mode are removed; other overrides are retained.

If a `smart_charge` or `smart_discharge` session is running, `clear_overrides` also cancels its background listeners — the session stops cleanly without fighting the cleared schedule. Clearing `ForceCharge` cancels smart charge; clearing `ForceDischarge` cancels smart discharge; clearing all overrides (no `mode`) cancels both.

| Parameter | Required | Default | Description |
|---|---|---|---|
| `mode` | No | All | Only clear overrides of this mode (`ForceCharge`, `ForceDischarge`, etc.). |

```yaml
# Clear all overrides (also stops any active smart charge/discharge)
action: foxess_control.clear_overrides
```

```yaml
# Clear only force-charge overrides (also stops smart charge), keeping others
action: foxess_control.clear_overrides
data:
  mode: ForceCharge
```

### `foxess_control.disable_scheduler`

Releases the inverter from Mode Scheduler control **now**. Turns the Mode Scheduler master switch off and returns the inverter to its own settings: work mode `SelfUse`, plus your own Min SoC on grid if the integration recorded it. With Mode Scheduler off, local Modbus writes take effect again and a Min SoC below the scheduler's 10% floor becomes possible (issues #16, #4).

Cloud mode only, and takes no parameters.

**It does not require the "Release the inverter when idle" option.** That option governs the *automatic* handback after every smart session; calling this action is the request in its own right. What it will never do is invent a Min SoC — only a floor the integration read *before* it first touched that register is ever put back, and if it never captured one, the register is left alone.

It is **not** a second `clear_overrides`: no schedule group is added or removed, and no session is cancelled. Calling it twice is harmless.

It refuses, with the reason shown in the UI, when:

- a `smart_charge` or `smart_discharge` session is running — disabling the scheduler would strand the live override (C-025). Use `clear_overrides` to stop the session first; that hands back too, if the option is on.
- the schedule contains work modes this integration does not manage, e.g. `PeakShaving` (C-018). The refusal names the mode; remove it via the FoxESS app.
- the inverter reports no Mode Scheduler support, or support could not be determined.
- the integration is in entity mode — there is no cloud Mode Scheduler to release, and no API call is made.

A write the *inverter* rejects does not raise (some firmware and regions do not serve these endpoints): those are recorded in the diagnostics download's recent-errors buffer instead, because by then each step has been attempted independently and some may have succeeded.

The next smart session turns Mode Scheduler back on automatically, so sessions are unaffected.

```yaml
# Hand the inverter back now, e.g. before a period of local Modbus control
action: foxess_control.disable_scheduler
```

### `foxess_control.feedin`

Prioritises feeding excess solar to the grid for a specified duration, similar to self-use but with grid export priority. The inverter automatically reverts to self-use when the window ends. Does not cancel running smart charge/discharge sessions.

| Parameter | Required | Default | Description |
|---|---|---|---|
| `duration` | Yes | | How long to feed in. Maximum 4 hours. Must not extend past midnight. |
| `power` | No | Inverter max | Feed-in power limit in watts (min 100). |
| `start_time` | No | Now | Time of day to start the override (e.g. `"14:00:00"`). |
| `replace_conflicts` | No | false | Remove conflicting overrides instead of aborting. |

```yaml
action: foxess_control.feedin
data:
  duration: "02:00:00"
  power: 5000
```

### `foxess_control.force_charge`

Charges the battery at maximum inverter power for a specified duration. Internally creates a smart session with `full_power` mode, providing circuit breaker protection, restart recovery, and UI state. The inverter automatically reverts to self-use when the window ends or the battery reaches 100% SoC.

| Parameter | Required | Default | Description |
|---|---|---|---|
| `duration` | Yes | | How long to force charge. Maximum 4 hours. Must not extend past midnight. |
| `start_time` | No | Now | Time of day to start the override (e.g. `"14:30:00"`). |
| `replace_conflicts` | No | false | Remove conflicting overrides instead of aborting. |

```yaml
action: foxess_control.force_charge
data:
  duration: "01:30:00"
```

### `foxess_control.force_discharge`

Discharges the battery at maximum inverter power for a specified duration. Internally creates a smart session with `full_power` mode, providing circuit breaker protection, restart recovery, and UI state. The inverter automatically reverts to self-use when the window ends or the battery reaches min SoC.

| Parameter | Required | Default | Description |
|---|---|---|---|
| `duration` | Yes | | How long to force discharge. Maximum 4 hours. Must not extend past midnight. |
| `start_time` | No | Now | Time of day to start the override (e.g. `"17:00:00"`). |
| `replace_conflicts` | No | false | Remove conflicting overrides instead of aborting. |

```yaml
action: foxess_control.force_discharge
data:
  duration: "02:00:00"
```

### `foxess_control.smart_charge`

Charges the battery within a time window, deferring grid charging as long as possible to maximise the opportunity for solar to contribute. Only starts grid charging when necessary to reach the target SoC by the end of the window.

**How it works:**

1. Calculates the latest possible start time by estimating the effective charge rate — inverter max power minus current household consumption (read from the polled `loadsPower` and `pvPower` data), with a minimum headroom (configurable via **Smart Headroom**, default 10%) reserved for transient loads. This consumption-aware calculation means the deferral adapts to real-time site conditions rather than using a fixed buffer.
2. **Deferred phase:** Until the calculated start time, no `ForceCharge` schedule is set. The inverter stays in its current mode (typically self-use), allowing solar generation to charge the battery naturally.
3. **Charging phase:** When the deferred start time arrives, sets a `ForceCharge` schedule with `fdSoc` set high (100%) so the inverter never stops charging on its own — HA is the sole authority for stopping. Charge power targets finishing within the configured headroom buffer and accounts for current household consumption, so the inverter typically runs below full capacity.
4. Every 5 minutes, re-reads the current SoC, household consumption, and solar generation, then recalculates. When available, the inverter's `ResidualEnergy` sensor (direct kWh measurement) is used for higher precision than integer SoC% × capacity. During the deferred phase, if solar has raised the SoC, the start time is pushed later. During the charging phase, power is adjusted up or down based on both the remaining energy deficit and current net consumption. If the power change is below the configured **Min Power Change** threshold, the update is skipped to avoid unnecessary API calls. If the actual energy stored is significantly behind the ideal headroom-adjusted trajectory (a linear ramp from the starting energy to the target, completing within the headroom-shortened window), the charge rate temporarily jumps to full power until the trajectory is regained. The deficit must exceed a tolerance derived from the **Min Power Change** setting to avoid premature bursting from minor measurement fluctuations. If the active-charge phase finds that solar has pushed the battery *ahead* of the trajectory, the session re-enters the deferred phase (stopping forced charging) and re-evaluates on each subsequent tick; it only resumes forced charging when the deadline requires it. This avoids reaching the target early and wasting cheap-rate self-use time. <a name="unreachable-charge-target"></a>If the remaining window cannot reach the target even at full power (after headroom, taper, and consumption), the `charge_target_reachable` attribute becomes `false` and an HA Repair issue is raised. It is dismissed automatically when the target becomes reachable again (e.g. consumption drops) or when the session ends.
5. When the SoC reaches the target (whether from solar during the deferred phase or grid charging), the `ForceCharge` group is removed from the schedule immediately to stop unnecessary charging. The session continues monitoring for one more reading: if the SoC is confirmed at or above target, the session ends; if it drops back below, the charge override is re-applied. This prevents a single SoC spike from prematurely ending the session while avoiding overcharging during the confirmation period. Other modes' schedule groups (e.g. a standing `ForceDischarge` window) are preserved.
6. When the time window ends, the `ForceCharge` group is removed from the schedule and listeners are cancelled. This prevents the schedule from replaying the next day.

If the battery capacity is too large or the SoC too low to reach the target within the window (accounting for current consumption), charging starts immediately (no deferral).

When the BMS battery temperature is below 16°C, the maximum charge power is automatically capped at 80A × live battery voltage (~4 kW at 50 V) to match the BMS's physical current limit. This prevents over-requesting, which causes the inverter to oscillate. The effective limit is exposed via the `charge_effective_max_power_w` sensor attribute.

Only one smart charge session can be active at a time. Starting a new `smart_charge` cancels any previous session, and also cancels any active `smart_discharge` session to prevent schedule conflicts. A `force_charge` action also cancels any running smart charge, replacing it with a full-power smart session.

**Stopping a running smart charge:** Call `foxess_control.clear_overrides` (with no mode, or with `mode: ForceCharge`). This removes the schedule **and** cancels the background listeners.

**HA restart:** Smart charge sessions are persisted to `.storage`. If HA restarts mid-session, the session is automatically resumed if still within the time window, or cleaned up if expired. You do not need to re-trigger the automation.

**Requires** Battery Capacity to be configured in the integration options.

| Parameter | Required | Default | Description |
|---|---|---|---|
| `start_time` | Yes | | Time of day to start charging (e.g. `"02:00:00"`). |
| `end_time` | Yes | | Time of day to stop charging (e.g. `"06:00:00"`). Must be after start time, within 4 hours. |
| `target_soc` | Yes | | Charge the battery to this SoC level (5-100%). Charging stops and reverts to self-use when reached. |
| `power` | No | Inverter max | Maximum charge power in watts (min 100). The actual power may be lower to pace charging to the end of the window. |
| `replace_conflicts` | No | false | Remove conflicting overrides instead of aborting. |

```yaml
action: foxess_control.smart_charge
data:
  start_time: "02:00:00"
  end_time: "06:00:00"
  target_soc: 80
  power: 6000
```

### `foxess_control.smart_discharge`

Discharges the battery within a time window, deferring forced discharge as long as possible to keep the battery serving household load naturally. Only switches to forced discharge when necessary to meet the SoC or feed-in target by the end of the window.

**How it works:**

1. **Deferred phase** (requires `battery_capacity_kwh` in options): Calculates the latest possible start time for forced discharge, considering two independent deadlines — (a) the time needed at full power to drain from the current SoC to `min_soc`, and (b) if `feedin_energy_limit_kwh` is set, the time needed to export the required energy. The inverter stays in self-use during this phase, so the battery naturally serves household load without grid export. This prevents accidental grid import that can occur when paced discharge power is set below the house load. The feed-in deadline applies doubled headroom (up to 40%) because household consumption normally reduces net export — _except_ when a **Grid Export Limit** is configured meaningfully below inverter max power and projected peak load stays within the clamp's slack, because then the hardware clamp already shields export rate from load volatility; in that case the single headroom is used. Without `battery_capacity_kwh` configured, forced discharge starts immediately.
2. **Discharging phase:** When the deferred deadline arrives, sets a `ForceDischarge` schedule with `fdSoc` set low (11%) so the inverter never stops discharging on its own — HA is the sole authority for stopping. The initial discharge power is calculated based on the remaining energy to discharge and time remaining, then re-evaluated every 5 minutes. Power is adjusted if the change exceeds the Minimum Power Change threshold. When `feedin_energy_limit_kwh` is set, pacing factors in the remaining export budget so the feed-in limit is not exhausted early. When a `power` value is provided, it acts as a ceiling — pacing still operates but never exceeds the specified limit. When available, the inverter's `ResidualEnergy` sensor (direct kWh measurement) is used for higher precision than integer SoC% × capacity. When a **Max Grid Export Limit Entity** is mapped (entity mode), the discharge phase switches to the hardware-actuator path: the cloud `ForceDischarge` schedule is pinned at inverter max, and the paced feed-in target is written to the export-limit entity each tick (clamped to `[peak_consumption × 1.5, Grid Export Limit]`). Sub-threshold deltas are suppressed to avoid chatty modbus writes. Every session exit path (timer expire, circuit-breaker abort, SoC threshold, feed-in limit, manual cancel) reverts the entity to the configured maximum.
3. Monitors the battery SoC periodically. When the SoC drops to the `min_soc` threshold for two consecutive readings, the `ForceDischarge` group is removed from the schedule, all listeners are cancelled, and the session ends. Requiring two readings prevents a single SoC dip from prematurely ending the session. Other modes' schedule groups (e.g. a standing `ForceCharge` window) are preserved.
4. If `feedin_energy_limit_kwh` is set, the cumulative grid feed-in counter is snapshot at the start and compared each interval. When the exported energy reaches the limit, the session ends. This uses the API's lifetime `feedin` counter rather than integrating instantaneous power, so it is accurate across HA restarts.
5. When the time window ends, the `ForceDischarge` group is removed from the schedule and listeners are cancelled. This prevents the schedule from replaying the next day.

The session stops at whichever condition is reached first: time window end, SoC threshold, or feed-in energy limit.

Only one smart discharge session can be active at a time. Starting a new `smart_discharge` cancels any previous session, and also cancels any active `smart_charge` session to prevent schedule conflicts. A `force_discharge` action also cancels any running smart discharge, replacing it with a full-power smart session.

**Stopping a running smart discharge:** Call `foxess_control.clear_overrides` (with no mode, or with `mode: ForceDischarge`). This removes the schedule **and** cancels the background listeners.

**HA restart:** Smart discharge sessions are persisted to `.storage`. If HA restarts mid-session, the session is automatically resumed if still within the time window, or cleaned up if expired.

Battery SoC is read from the integration's polled data.

| Parameter | Required | Default | Description |
|---|---|---|---|
| `start_time` | Yes | | Time of day to start discharging (e.g. `"17:00:00"`). |
| `end_time` | Yes | | Time of day to stop discharging (e.g. `"20:00:00"`). Must be after start time, within 4 hours. |
| `power` | No | Inverter max | Discharge power limit in watts (min 100). |
| `min_soc` | Yes | | Stop discharging and revert to self-use when the battery reaches this SoC level (0-100%). |
| `feedin_energy_limit_kwh` | No | | Stop discharging after this much energy (kWh) has been fed into the grid. This is the excess energy exported beyond household self-consumption. Uses the cumulative `feedin` counter from the API for accuracy across restarts. |
| `replace_conflicts` | No | false | Remove conflicting overrides instead of aborting. |

```yaml
action: foxess_control.smart_discharge
data:
  start_time: "17:00:00"
  end_time: "20:00:00"
  min_soc: 30
  power: 5000
```

```yaml
# Discharge up to 5 kWh of grid feed-in, then stop
action: foxess_control.smart_discharge
data:
  start_time: "17:00:00"
  end_time: "20:00:00"
  min_soc: 10
  feedin_energy_limit_kwh: 5.0
```

## Sensors

### Polled sensors

The integration polls inverter data at a configurable interval and creates the following sensor entities. In cloud mode, data comes from the FoxESS Cloud API (default: 5 minutes). In entity mode, data comes from foxess_modbus HA entities (default: 30 seconds) — only sensors with a mapped entity are available.

| Entity | Description | Unit |
|---|---|---|
| `sensor.foxess_battery_soc` | Battery state of charge | % |
| `sensor.foxess_charge_rate` | Battery charge power | kW |
| `sensor.foxess_discharge_rate` | Battery discharge power | kW |
| `sensor.foxess_house_load` | Current house load | kW |
| `sensor.foxess_solar_power` | Current solar generation | kW |
| `sensor.foxess_residual_energy` | Residual energy in battery | kWh |
| `sensor.foxess_battery_temperature` | Battery temperature (inverter sensor) | °C |
| `sensor.foxess_bms_battery_temperature` | BMS cell temperature (web portal) | °C |
| `sensor.foxess_grid_consumption` | Power drawn from grid | kW |
| `sensor.foxess_grid_feed_in` | Power fed to grid | kW |
| `sensor.foxess_inverter_output` | Inverter AC output power — PV **plus** battery discharge. Not solar; use `sensor.foxess_solar_power` for that. (Was `sensor.foxess_generation` / "Generation" before 1.0.22; existing installs keep the old entity ID.) | kW |
| `sensor.foxess_battery_voltage` | Battery voltage | V |
| `sensor.foxess_battery_current` | Battery current | A |
| `sensor.foxess_pv1_power` | PV string 1 power | kW |
| `sensor.foxess_pv2_power` | PV string 2 power | kW |
| `sensor.foxess_pv3_power` | PV string 3 power (multi-MPPT models) | kW |
| `sensor.foxess_pv4_power` | PV string 4 power (multi-MPPT models) | kW |
| `sensor.foxess_ambient_temperature` | Ambient temperature | °C |
| `sensor.foxess_inverter_temperature` | Inverter temperature | °C |
| `sensor.foxess_grid_feed_in_energy` | Cumulative grid feed-in energy (lifetime) | kWh |
| `sensor.foxess_grid_consumption_energy` | Cumulative grid consumption energy (lifetime) | kWh |
| `sensor.foxess_solar_pv_energy` | Cumulative **photovoltaic-only** yield (lifetime, FoxESS `PVEnergyTotal`). **This is the sensor to use as the HA Energy dashboard's solar source.** Unavailable on models that do not report it. | kWh |
| `sensor.foxess_inverter_output_energy` | Cumulative inverter AC **output** energy (lifetime) — includes battery discharge, so it rises overnight with no sun. Do **not** use it as an Energy-dashboard solar source. (Was `sensor.foxess_solar_generation_energy` / "Solar Generation Energy" before 1.0.22; existing installs keep the old entity ID.) | kWh |
| `sensor.foxess_battery_charge_energy` | Cumulative battery charge energy (lifetime), from the inverter's counter | kWh |
| `sensor.foxess_battery_discharge_energy` | Cumulative battery discharge energy (lifetime), from the inverter's counter, which can read much too high | kWh |
| `sensor.foxess_battery_total_charge_energy` | Cumulative battery charge energy (lifetime), as FoxESS's energy page shows it (its battery page shows the inverter's counter). Needs FoxESS Cloud, or foxess-local v0.12.0-rc.9 or later; unavailable on models that do not report it. | kWh |
| `sensor.foxess_battery_total_discharge_energy` | Cumulative battery discharge energy (lifetime), as FoxESS's energy page shows it (its battery page shows the inverter's counter). Needs FoxESS Cloud, or foxess-local v0.12.0-rc.9 or later; unavailable on models that do not report it. | kWh |
| `sensor.foxess_house_load_energy` | Cumulative house load energy (lifetime) | kWh |
| `sensor.foxess_battery_throughput` | Cumulative battery throughput (lifetime) | kWh |
| `sensor.foxess_grid_meter_power` | Grid meter power (signed: negative = exporting) | kW |
| `sensor.foxess_grid_voltage` | Grid voltage | V |
| `sensor.foxess_grid_current` | Grid current | A |
| `sensor.foxess_grid_frequency` | Grid frequency | Hz |
| `sensor.foxess_eps_power` | EPS / backup output power | kW |
| `sensor.foxess_work_mode` | Current inverter work mode. Enum sensor — valid states (`SelfUse`, `ForceCharge`, `ForceDischarge`, `Backup`, `Feedin`, `PeakShaving`) appear as a dropdown in HA's automation editor when used as a state trigger or condition. | — |
| `sensor.foxess_data_freshness` | Current data source. Enum sensor — valid states (`ws`, `api`, `modbus`) appear as a dropdown in HA's automation editor. Also exposes `last_update` and `age_seconds` attributes. | — |

The cumulative energy sensors use `SensorStateClass.TOTAL_INCREASING` and are compatible with Home Assistant's Energy Dashboard.

These sensors update automatically and are always available (not dependent on an active smart operation). They are backed by Home Assistant's `DataUpdateCoordinator`, so all entities update atomically from a single poll. In cloud mode, the work mode sensor makes an additional API call per poll cycle to read the active schedule. Every 15 minutes, and after each schedule change it makes, it also checks whether Mode Scheduler is on; while it is off, the sensor shows the inverter's own work mode, so a change made in the FoxESS app can take up to 15 minutes plus one poll to appear. In entity mode, work mode is read from the mapped select entity.

> **Note:** Diagnostic-only sensors (temperatures, voltages, currents, grid frequency, EPS, throughput) are categorised as `DIAGNOSTIC` so they don't clutter default dashboards. Rarely-used sensors (PV1-PV4, battery voltage/current, ambient/inverter temp, grid current/frequency, EPS, throughput) are disabled by default — enable them in Settings > Devices > Entities as needed.

### Debug log sensors

| Entity | Description |
|---|---|
| `sensor.foxess_debug_log` | Rolling buffer of the last 75 debug log messages. Enabled via `input_boolean.foxess_debug_log`. |
| `sensor.foxess_init_debug_log` | Non-wrapping buffer preserving the first 75 log messages after startup. |
| `sensor.foxess_info_log` | Rolling buffer of the last 75 INFO+ messages, retaining operational context longer than the debug log. |

### Smart operation sensors

The following sensors track active smart charge/discharge sessions. They are unavailable when no smart operation is active.

#### Overview sensors

| Entity | Description | Example value |
|---|---|---|
| `sensor.foxess_status` | Compact status for Android Auto. Dynamic icon reflects current state. | `Chg 6kW→80%`, `Wait→80%`, `Dchg@18:00`, `Dchg 5kW→20:00`, `Dchg 5kW 5.0kWh`, `Idle` |
| `sensor.foxess_smart_operations` | Dashboard overview with rich attributes for templating (see below). | `Charging to 80%`, `Deferred charge to 80%`, `Discharge scheduled at 18:00`, `Discharging until 20:00`, `Discharging 5.0 kWh feed-in`, `Idle` |

**`sensor.foxess_smart_operations` attributes:**

Always present:

| Attribute | Type | Description |
|---|---|---|
| `charge_active` | bool | Whether a smart charge session is running. |
| `discharge_active` | bool | Whether a smart discharge session is running. |

When `charge_active` is true:

| Attribute | Type | Description |
|---|---|---|
| `charge_phase` | string | `"scheduled"` (before window), `"deferred"` (within window, waiting), or `"charging"`. |
| `charge_power_w` | int | Current charge power in watts. |
| `charge_max_power_w` | int | Configured maximum charge power. |
| `charge_effective_max_power_w` | int | Effective max power after cold-temperature curtailment. |
| `charge_target_soc` | int | Target SoC percentage. |
| `charge_current_soc` | float | Current battery SoC. |
| `charge_window` | string | Time window (e.g. `"02:00 – 06:00"`). |
| `charge_remaining` | string | Time remaining or deferred status (e.g. `"1h 30m"`, `"starts in 2h 15m"`, `"defers 18m"`). |
| `charge_end_time` | string | End time in ISO format. |
| `charge_target_reachable` | bool | `false` when even max power can't reach the target SoC in remaining time. An [HA Repair issue](#unreachable-charge-target) is raised when this becomes `false` mid-session. |
| `charge_time_slack_s` | int \| null | During the `deferred` phase, seconds remaining until forced charging must start. Recomputed every tick — solar surplus grows the slack and load spikes shrink it. `null` outside the deferred phase. |
| `charge_deferred_reason` | string \| null | Plain-language explanation of *why* the deferred phase is holding (e.g. "Paused — solar forecast exceeds target"). Populated only during the `deferred` phase; `null` otherwise. Rendered as a wrapping row on the control card. |

When `discharge_active` is true:

| Attribute | Type | Description |
|---|---|---|
| `discharge_phase` | string | `"scheduled"` (before window), `"deferred"` (within window, waiting), `"discharging"`, or `"suspended"`. |
| `discharge_power_w` | int | Current discharge power in watts. |
| `discharge_target_power_w` | int | Target discharge power before feed-in pacing adjustments. |
| `discharge_min_soc` | int | Minimum SoC threshold. |
| `discharge_current_soc` | float | Current battery SoC. |
| `discharge_window` | string | Time window (e.g. `"17:00 – 20:00"`). |
| `discharge_remaining` | string | Time remaining or status (e.g. `"45m"`, `"1.0 kWh left"`, `"defers 12m"`). |
| `discharge_end_time` | string | End time in ISO format. |
| `discharge_time_slack_s` | int \| null | During the `deferred` phase, seconds remaining until forced discharge must start (`deferred_start − now`). Recomputed every tick, so solar surplus grows the slack and load spikes shrink it. `null` outside the deferred phase. |
| `discharge_export_limit_w` | int \| null | When an export-limit actuator is mapped (entity mode), the current paced export-limit value written to the hardware. `null` when the actuator is not configured. |
| `discharge_deferred_reason` | string \| null | Plain-language explanation of *why* discharge is deferred (e.g. "Feed-in limit reached — holding until more solar is available"). Populated only during the `deferred` phase; `null` otherwise. |
| `discharge_safety_floor_w` | int | The C-001 safety floor — minimum discharge power the algorithm will use, computed as `peak_consumption_kw × 1.5`. 0 until the listener has observed at least one non-zero peak. |
| `discharge_peak_consumption_kw` | float | Tracked peak house consumption (kW) used to derive the safety floor. Updated each tick if the current consumption exceeds the stored peak. |
| `discharge_paced_target_w` | int \| null | The algorithm's pacing decision *before* the C-001 floor is applied. Useful to see when the floor is actively raising the target (floor > paced_target) — the control card renders an upward-arrow hint in this case. |
| `discharge_grid_export_limit_w` | int \| null | The configured **Grid Export Limit** in watts, when non-zero. Populated regardless of whether an export-limit actuator is mapped — the control card uses this to render an "inverter / export" split value. `null` when the option is 0. |
| `discharge_clamp_active` | bool | `true` when the hardware export limiter is actively capping grid export (i.e. paced target × 1 > grid_export_limit). The control card highlights the export side of the power row in warning colour with a fence icon when this is true. |
| `taper_profile` | object | BMS acceptance-ratio histogram for *both* charge and discharge (`{"charge": [{"soc": 80, "ratio": 0.75, "count": 12}, …], "discharge": […]}`), sorted by SoC ascending. Marked unrecorded (not persisted to HA recorder). Used by the standalone `foxess-taper-card`. |

When any session is active, error state attributes are also available:

| Attribute | Type | Description |
|---|---|---|
| `has_error` | bool | `true` when the session has encountered errors. |
| `last_error` | string | Most recent error message. |
| `last_error_at` | string | Timestamp of the most recent error. |
| `error_count` | int | Number of consecutive errors (circuit breaker opens at 3). |

#### Smart charge sensors

| Entity | Description | Example value |
|---|---|---|
| `sensor.foxess_charge_power` | Current charge power in watts. | `6000` |
| `sensor.foxess_charge_window` | Charge time window. | `02:00 – 06:00` |
| `sensor.foxess_charge_remaining` | Time remaining in the charge window, or time until deferred charging begins. | `1h 30m`, `starts in 2h 15m`, `starting` |
| `sensor.foxess_charge_slack` | **Minutes of margin** between the algorithm's projected finish time and the end of the charge window, while actively charging. Positive = comfortable margin; zero = exactly on the deadline at full power; negative = the algorithm reports the target unreachable. `unavailable` when no smart charge is active or during the deferred phase (the deferred phase has its own `charge_time_slack_s` countdown attribute on `sensor.foxess_smart_operations`). Useful for automations that throttle other loads when battery margin is thin — see [Throttle other loads when charge margin is thin](#throttle-other-loads-when-charge-margin-is-thin). | `45`, `8`, `-3` |

#### Smart discharge sensors

| Entity | Description | Example value |
|---|---|---|
| `sensor.foxess_discharge_power` | Current discharge power in watts. | `5000` |
| `sensor.foxess_discharge_window` | Discharge time window. | `17:00 – 20:00` |
| `sensor.foxess_discharge_remaining` | Time remaining in the discharge window, energy remaining if energy limit is closer, or time until discharge begins. | `45m`, `1h 20m`, `1.0 kWh left`, `starts in 3h 45m`, `defers 12m` |
| `sensor.foxess_discharge_export_limit` | Current export-limit value (W) written to the hardware actuator. Present only when a **Max Grid Export Limit Entity** is mapped (entity mode). Attributes: `configured_max` (the **Grid Export Limit** option value, or entity hardware max), `modulated` (current paced value), `entity` (source entity id). | `5000` |

#### Battery forecast sensor

| Entity | Description |
|---|---|
| `sensor.foxess_battery_forecast` | Projected battery SoC (%) over time. The `forecast` attribute contains a list of `{"time": <epoch_ms>, "soc": <float>}` data points (5-minute intervals) for charting. |

The forecast projects SoC based on the active smart operation:
- **Charging**: SoC rises from current level toward target_soc at the current charge power
- **Deferred charge**: SoC stays flat until the estimated start time, then rises
- **Discharging**: SoC drops from current level toward min_soc at the current discharge power

Requires **Battery Capacity** to be configured in the integration options.

#### ApexCharts example

Use the [apexcharts-card](https://github.com/RomRider/apexcharts-card) custom card to display the forecast on a dashboard:

```yaml
type: custom:apexcharts-card
header:
  title: Battery Forecast
  show: true
graph_span: 6h
yaxis:
  - min: 0
    max: 100
    decimals: 0
    apex_config:
      title:
        text: "SoC %"
series:
  - entity: sensor.foxess_battery_forecast
    data_generator: |
      return entity.attributes.forecast.map(p => [p.time, p.soc]);
    name: Forecast
    type: area
    color: "#4CAF50"
    opacity: 0.3
    stroke_width: 2
```

To overlay the forecast on top of actual SoC history:

```yaml
type: custom:apexcharts-card
header:
  title: Battery SoC
  show: true
graph_span: 12h
span:
  start: day
yaxis:
  - min: 0
    max: 100
    decimals: 0
series:
  - entity: sensor.foxess_battery_soc
    name: Actual
    type: area
    color: "#2196F3"
    opacity: 0.2
    stroke_width: 2
  - entity: sensor.foxess_battery_forecast
    data_generator: |
      return entity.attributes.forecast.map(p => [p.time, p.soc]);
    name: Forecast
    type: line
    color: "#FF9800"
    stroke_width: 2
    stroke_dash: 4
```

### Control card

The integration includes a custom Lovelace card that displays the current smart operation status with a battery gauge, progress indicators, and action buttons for starting/cancelling sessions. Both a visual editor and YAML configuration are supported.

The card is auto-registered as a Lovelace resource when the integration loads (storage mode dashboards). No manual resource setup is needed.

```yaml
type: custom:foxess-control-card
```

That's it — no configuration required. The card auto-discovers the `sensor.foxess_smart_operations` and `sensor.foxess_battery_soc` entities.

**What the card shows:**

- **Header**: Battery SoC gauge with colour-coded fill (green/orange/red by level), data source badge, and an amber stale banner with dimmed readings when the data is not live
- **Action buttons**: Charge and Discharge buttons open inline parameter forms (start time, end time, SoC target). Cancel button (with double-tap confirmation) appears during active sessions.
- **Smart Charge** (green section): Time window, power, target SoC with progress bar, remaining time badge. Shows "Charge Scheduled" with a dim indicator when deferred, "Smart Charge" with a pulsing dot when actively charging.
- **Smart Discharge** (orange section): Time window, power, min SoC, feed-in energy limit. Shows "Discharge Scheduled" before the window opens, "Discharge Deferred" during the deferred self-use phase, and "Smart Discharge" with a pulsing dot when actively discharging. Power is hidden during the deferred phase since no forced discharge is active.
- **Idle**: Clean message when no smart operation is active.

To hide the card when no smart operation is active, wrap it in a conditional card:

```yaml
type: conditional
conditions:
  - condition: state
    entity: sensor.foxess_smart_operations
    state_not: Idle
card:
  type: custom:foxess-control-card
```

**Configuration options:**

| Option | Default | Description |
|---|---|---|
| `operations_entity` | Auto-discovered | Smart operations sensor entity ID. |
| `soc_entity` | Auto-discovered | Battery SoC sensor entity ID. |
| `freshness_entity` | Auto-discovered | Data freshness sensor for staleness badge. |
| `show_cancel` | `true` | Show the cancel button during active sessions. Set to `false` to hide it. |

```yaml
type: custom:foxess-control-card
show_cancel: false
```

### Overview card

A second built-in card shows live energy flows between solar, battery, grid and house in a responsive grid layout. Both a visual editor and YAML configuration are supported.

```yaml
type: custom:foxess-overview-card
```

No configuration required — all entities are auto-discovered. The card shows:

- **Solar**: Total solar power with PV1/PV2 breakdown (clickable for history)
- **House**: Household consumption (clickable for history)
- **Grid**: Import/export power with direction indicator, voltage and frequency (clickable for history)
- **Battery**: SoC gauge, charge/discharge rate with direction indicator, BMS cell temperature, inverter temperature, residual energy (clickable for history)
- **Work mode**: Current inverter work mode badge in the header
- **Data source badge**: Shows the current data source (WS/API/Modbus). It appends an age only when something is wrong — thresholds follow each source's cadence (60 s for WebSocket, which pushes every ~5 s; 900 s for REST polling, i.e. three missed polls), so a bare `API` means everything is current.
- **Stale indication**: When the data is not live the readings are dimmed and desaturated behind an amber banner naming the cause. The card distinguishes **"No connection to Home Assistant"** — your browser has lost its WebSocket, so the values on screen are frozen even though the integration may be polling fine — from **"Inverter data stale"**, where HA is connected but the data really is old. The two need opposite responses: check your browser and network for the first, the inverter or cloud API for the second. See [TROUBLESHOOTING.md](TROUBLESHOOTING.md#stale-data--data-not-updating).

Clicking any energy flow node opens the HA entity history dialog. Sub-details (cell temperature, PV strings, grid voltage/frequency, residual energy) are individually clickable.

#### Box customisation

Show, hide, reorder, relabel, and re-icon the four energy flow boxes via the visual editor or YAML `boxes` config. The layout adapts responsively for 1, 3, or 4 visible boxes.

```yaml
type: custom:foxess-overview-card
boxes:
  - battery
  - type: solar
    label: PV
    icon: "☀️"
```

Each entry in `boxes` can be a string shorthand (`"solar"`) or an object with `type`, `label`, and `icon` properties. Boxes not listed are hidden. Omit `boxes` entirely to show all four with defaults.

#### Entity overrides

All entities are auto-discovered. To override:

```yaml
type: custom:foxess-overview-card
solar_entity: sensor.foxess_solar_power
house_entity: sensor.foxess_house_load
grid_import_entity: sensor.foxess_grid_consumption
grid_export_entity: sensor.foxess_grid_feed_in
battery_charge_entity: sensor.foxess_charge_rate
battery_discharge_entity: sensor.foxess_discharge_rate
soc_entity: sensor.foxess_battery_soc
work_mode_entity: sensor.foxess_work_mode
pv1_entity: sensor.foxess_pv1_power
pv2_entity: sensor.foxess_pv2_power
grid_voltage_entity: sensor.foxess_grid_voltage
grid_frequency_entity: sensor.foxess_grid_frequency
bat_temp_entity: sensor.foxess_battery_temperature
bms_temp_entity: sensor.foxess_bms_battery_temperature
residual_entity: sensor.foxess_residual_energy
data_freshness_entity: sensor.foxess_data_freshness
```

### Forecast card

An SVG-based card showing the projected SoC trajectory with target/min SoC markers.

```yaml
type: custom:foxess-forecast-card
```

No configuration required — entities are auto-discovered. To override:

```yaml
type: custom:foxess-forecast-card
forecast_entity: sensor.foxess_battery_forecast
operations_entity: sensor.foxess_smart_operations
```

### Session history card

A 24-hour horizontal timeline with coloured session bars and SoC trace overlay.

```yaml
type: custom:foxess-history-card
```

| Option | Default | Description |
|---|---|---|
| `hours` | `24` | Timeline span: `12`, `24`, or `48`. |
| `operations_entity` | Auto-discovered | Smart operations sensor entity ID. |
| `soc_entity` | Auto-discovered | Battery SoC sensor entity ID. |

```yaml
type: custom:foxess-history-card
hours: 48
```

### Taper profile card

Visualises the BMS acceptance-ratio histogram from the `taper_profile`
attribute — a horizontal bar per 5% SoC bin for charge and discharge,
annotated with the observation count. Low-confidence bins (fewer than
3 observations) are greyed out with a `·` marker. Useful to understand
why high-SoC charging tapers off and why discharge tapers at low SoC.

```yaml
type: custom:foxess-taper-card
```

| Option | Default | Description |
|---|---|---|
| `entity` | `sensor.foxess_smart_operations` | Smart operations sensor entity ID. |

An ApexCharts variant is covered as a user template in
[`docs/lovelace-examples.md`](docs/lovelace-examples.md).

> **YAML mode dashboards:** If you use YAML-mode Lovelace (not the default storage mode), add the resources manually to your `configuration.yaml`:
> ```yaml
> lovelace:
>   resources:
>     - url: /foxess_control/foxess-control-card.js
>       type: module
>     - url: /foxess_control/foxess-overview-card.js
>       type: module
>     - url: /foxess_control/foxess-forecast-card.js
>       type: module
>     - url: /foxess_control/foxess-history-card.js
>       type: module
>     - url: /foxess_control/foxess-taper-card.js
>       type: module
> ```
>
> That list is complete — do **not** add `foxess-stale.js`. It is a helper
> module the control and overview cards import for their staleness
> indication, not a card; the integration already serves it, and registering
> it as a resource makes Home Assistant try to load a card that does not
> exist and log an error on every dashboard.

## Supported languages

The integration UI — entity names, service descriptions, config options, and both Lovelace cards — is fully translated into the following languages:

| Language | Code |
|---|---|
| English | `en` |
| German | `de` |
| French | `fr` |
| Dutch | `nl` |
| Spanish | `es` |
| Italian | `it` |
| Polish | `pl` |
| Portuguese | `pt` |
| Simplified Chinese | `zh-Hans` |
| Japanese | `ja` |

Home Assistant automatically selects the language based on the user's profile language setting. Lovelace cards use `hass.language` for card-level UI elements (labels, durations, status text).

## Binary sensors

The integration creates two binary sensors that track whether a smart charge or smart discharge session is currently active:

| Entity | State | Attributes when on |
|---|---|---|
| `binary_sensor.foxess_smart_charge_active` | `on` while a smart charge session is running | `target_soc`, `current_power_w`, `max_power_w`, `end_time` |
| `binary_sensor.foxess_smart_discharge_active` | `on` while a smart discharge session is running | `min_soc`, `last_power_w`, `end_time` |

These sensors are useful for:
- Dashboard indicators showing active sessions
- Automation conditions (e.g. suppress other actions while a smart charge is in progress)
- Template sensors that expose session attributes like remaining time or current power

## Automation examples

> **New to FoxESS Control?** See [EXAMPLES.md](EXAMPLES.md) for a quick-start guide with copy-pasteable automations and dashboard setup.

Smart charge during off-peak hours to 80%, then smart discharge during the evening peak down to 30%:

```yaml
automation:
  - alias: "Off-peak smart charge"
    trigger:
      - platform: time
        at: "02:00:00"
    action:
      - action: foxess_control.smart_charge
        data:
          start_time: "02:00:00"
          end_time: "06:00:00"
          target_soc: 80

  - alias: "Evening peak smart discharge"
    trigger:
      - platform: time
        at: "17:00:00"
    action:
      - action: foxess_control.smart_discharge
        data:
          start_time: "17:00:00"
          end_time: "20:00:00"
          min_soc: 30
```

### Throttle other loads when charge margin is thin

`sensor.foxess_charge_slack` reports the number of minutes of margin between the
algorithm's projected finish time and the end of the charge window. When it
drops low (or goes negative), the smart-charge target is at risk of not being
hit — typically because house consumption (an EV pulling 7 kW, an oven, etc.)
is leaving too little inverter headroom for the battery. Automations can react
by reducing the offending load until margin recovers:

```yaml
automation:
  - alias: "EV: throttle to 6 A while battery charge margin is thin"
    trigger:
      - platform: numeric_state
        entity_id: sensor.foxess_charge_slack
        below: 10
    action:
      - action: number.set_value
        target:
          entity_id: number.ev_charge_amps
        data:
          value: 6

  - alias: "EV: restore full charge speed when battery margin returns"
    trigger:
      - platform: numeric_state
        entity_id: sensor.foxess_charge_slack
        above: 30
    action:
      - action: number.set_value
        target:
          entity_id: number.ev_charge_amps
        data:
          value: 32
```

The two thresholds (10 / 30) form a hysteresis band so the EV's amp setting
doesn't flap on small fluctuations in projected finish time. Tune both numbers
to your inverter and EV — a tighter charge window calls for a smaller band; a
wide overnight window can use 5 / 60.

## How it works

### Cloud mode (default)

- Force charge/discharge actions write a time-windowed override to the inverter's scheduler via the FoxESS Cloud API. Outside scheduled windows, the inverter follows its own work mode, which is self-use unless you changed it in the FoxESS app.
- Each action only replaces the override of the same mode **that this integration made**. Schedules you made in the FoxESS app are kept, as are overrides of other modes, even if their time window has already passed today — this allows standing daily schedules (e.g. a free-electricity charge window) to coexist with evening discharge overrides.
- If the new window would overlap with one of those, the action aborts with an error to prevent conflicts.
- At startup, override groups the integration has no record of writing are kept and listed in a Repairs notice.
- When a smart action ends (SoC target reached, time window expired), it removes **only the group it made** from the schedule. For example, a smart discharge ending does not remove a standing `ForceCharge` window. If no groups remain after removal, the schedule reverts to self-use.
- Smart sessions are persisted to Home Assistant's `.storage` directory. If HA restarts during an active session, it is automatically resumed if still within its time window, or cleaned up (schedule groups removed) if expired. Sessions from a previous day are discarded.
- The API client throttles requests (minimum 5 seconds between calls) and retries with exponential backoff on rate limits.

### Entity mode

- Force charge/discharge actions set the inverter's work mode directly via foxess_modbus entity service calls. foxess_control manages time windows using Home Assistant timers — no cloud schedule involved.
- There is no multi-window schedule management. Each action sets a single mode; `clear_overrides` returns to Self Use.
- Smart sessions use the same algorithms (consumption-aware deferral, SoC monitoring, power adjustment) as cloud mode — only the read/write transport differs.
- Session recovery after HA restart resumes based on persisted state without needing to verify cloud schedule groups.

### Session resilience

Smart sessions are designed to survive transient failures:

- **Transient API errors**: A single cloud API failure is retried on the next timer tick. Only 3 consecutive failures open the circuit breaker.
- **Circuit breaker**: After 3 consecutive adapter errors, the session holds position (keeps the current schedule). After 5 more ticks without recovery, the session aborts to self-use to protect the battery.
- **Automatic replay after outage**: When the circuit breaker aborts a session and the time window is still open, the integration probes the API every 5 minutes and restarts the session on recovery (up to 6 attempts).
- **HA restart recovery**: Smart sessions are persisted to `.storage`. If HA restarts mid-session, the session is automatically resumed if still within its time window, or cleaned up if expired.
- **Schedule safety horizon**: The discharge schedule end time is set to a dynamically computed safe horizon based on current SoC, discharge rate, and safety factor. If HA loses connectivity, the inverter's schedule expires and reverts to self-use — the battery is protected without HA intervention.

## Known limitations

- **One inverter**: actions control only the first configured inverter, and session state is shared between entries. Disable a second entry.
- **Minimum SoC behaviour is unintuitive**: When the battery reaches the minimum SoC during force discharge or feed-in, the inverter's behaviour may not match expectations. Smart actions work around this by setting `fdSoc` to an extreme value (100% for charge, 11% for discharge) so the inverter never triggers its own threshold — HA monitors SoC and stops the action at the user's configured target. For plain `force_charge`/`force_discharge`, consider using an automation to cancel the override before the battery reaches the minimum SoC level.

- **Schedule race condition** (cloud mode only): Force charge/discharge actions read the current schedule, modify it, then write it back. If the schedule is changed between the read and write (e.g. via the FoxESS app), those changes will be overwritten. Enable debug logging for `foxess_control` to see before/after state if schedules change unexpectedly. Entity mode does not have this issue.
- **FoxESS Cloud API latency** (cloud mode only): All commands go through the FoxESS Cloud API, which throttles requests to one every 5 seconds. Actions are not instantaneous. For faster local control, enable [entity mode](#entity-mode-foxess_modbus-interop) with foxess_modbus.
- **FoxESS mode scheduler bugs** (cloud mode only): The FoxESS Cloud API has known issues with schedule validation (e.g. rejecting its own saved schedules due to overlap detection on disabled groups). This integration works around known issues, but the API may introduce new ones.

## Migrating from foxess-ha

FoxESS Control includes all the polled sensors that foxess-ha provides (SoC, charge/discharge power, solar generation, house load, grid power, temperatures, cumulative energy counters, and more), plus smart battery management. The legacy foxess-ha integration is read-only, so it is unlikely to be deeply wired into automations or dashboards.

The cleanest migration path is to **remove foxess-ha first**, then install FoxESS Control:

1. **Remove the foxess-ha integration** from Settings > Devices & Services. This avoids entity name collisions and gives FoxESS Control the cleanest possible entity IDs.
2. **Clean up orphaned entities** (if any remain after removal): go to Settings > Devices & Services > Entities, filter by "unavailable" or search for `foxess`, and delete any leftover entities from the old integration.
3. **Install FoxESS Control** via HACS and configure it. Sensor entity IDs will follow the `sensor.foxess_*` pattern — see the [Sensors](#sensors) section above for the full list.
4. **Update any automations or dashboards** that referenced foxess-ha entities to use the new entity IDs. Since foxess-ha was read-only, these are typically just sensor references on dashboard cards.

> **Note:** If you prefer to run both integrations side-by-side temporarily, keep the polling interval at 300 seconds (the default) on both to avoid exceeding the FoxESS API quota (~1440 requests/day).

## FAQ

See [FAQ.md](FAQ.md) for answers to common questions: back-to-back sessions, working without web credentials, HA restart behaviour, API quota, entity mode vs cloud mode, battery capacity, and more.

## Troubleshooting

See [TROUBLESHOOTING.md](TROUBLESHOOTING.md) for decision-tree guides to common issues: sessions not starting, grid import during discharge, WebSocket problems, early session aborts, and stale data.

**Diagnostics:** Click "Download Diagnostics" on the integration page (Settings > Devices & Services > FoxESS Control) to export coordinator data, session state, WebSocket status, taper profile, and config — with API keys and credentials redacted. The download also includes a **`recent_errors`** buffer (the last 30 structured operational errors, captured automatically — you do *not* need to enable debug logging first) and an **`environment`** section (integration version, resolved cloud host, WebSocket mode and connection state, battery-discovery status, inverter model). When filing a bug report, attach this file — it usually contains everything needed to diagnose the issue without follow-up questions. Secrets (tokens, passwords, serials, the battery compound id) are redacted from the entire file.

**Repair issues:** Actionable errors (unmanaged work mode, session aborts, sensor state-write failures) surface in HA's Repairs panel instead of just logs. Issues auto-clear when the problem is resolved or a new session starts. If a sensor fails to write its state, the Repair names the specific sensor and the error — other sensors continue updating rather than silently freezing.

**Reauthentication:** When the FoxESS API key expires or becomes invalid, HA shows a "Reconfigure" prompt instead of silently failing. Enter a new key without removing and re-adding the integration.

## Support

If you find this integration useful, consider buying me a coffee:

[![Donate](https://img.shields.io/badge/Donate-PayPal-blue.svg)](https://www.paypal.com/donate/?hosted_button_id=3NEP4LZAHLH6W)

## License

MIT
