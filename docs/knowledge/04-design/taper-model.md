---
project: FoxESS Control
level: 4
feature: Adaptive BMS Taper Model
last_verified: 2026-12-30
traces_up: [../02-constraints.md, ../03-architecture.md]
traces_down: [../05-coverage.md, ../06-tests.md]
---
# Design: Adaptive BMS Taper Model

## Overview

The battery management system (BMS) limits charge/discharge throughput
at high and low SoC (constant-voltage phase). The taper model learns
actual acceptance ratios at each SoC level via exponential moving average,
improving time estimates and power pacing.

## Design Decisions

### D-011: SoC-indexed histogram with EMA smoothing
**Decision**: Maintain a per-SoC-percent histogram of observed
`actual_power / max_power_w` ratios, smoothed with EMA (alpha = 0.3).
The denominator is the inverter's maximum power (`max_power_w`), not
the paced request (`last_power_w`). This ensures the ratio represents
"what fraction of maximum does the BMS accept at this SoC" rather than
"what fraction of the paced request was delivered".
A tick is an observation only when it is evidence of the BMS limit: the
battery delivered less than 95 % of the battery power the tick asked for
(after solar and the export limit, `_discharge_taper_request_w`), or a
full-power request was met. A met paced request only bounds the limit
from below: it raises an existing lower bin to `actual / max` and creates
none. Profiles carry `version: 2`; older ones are discarded on load.
See `docs/control/smart-charge-contract.md` §5.2a.
**Context**: At SoC > 90%, the BMS may accept only 60-80% of maximum
charge power. At SoC < 15%, discharge is similarly limited. Without
this knowledge, time estimates are wrong. Using the paced request as
denominator masks real taper: when pacing reduces `last_power_w` below
the BMS limit, the ratio `actual/paced` exceeds 1.0, gets clamped to
1.0, and taper is invisible.
**Rationale**: EMA adapts in 3-5 observations per SoC bin. The per-SoC
granularity captures the non-linear taper curve. Alpha 0.3 balances
responsiveness vs noise.
**Priority served**: P-003 (Meet the user's energy target)
**Trades against**: none
**Classification**: pacing
**Alternatives considered**:
- Fixed taper curve: rejected because BMS behaviour varies by battery
  age, temperature, and cell chemistry
- Machine learning model: rejected as over-engineered for the available
  data rate (one observation per SoC per session)
- Paced request as denominator (original approach): rejected because
  it yields actual/paced > 1.0 at low paced power, clamped to 1.0,
  making taper invisible when pacing is active
- Every tick as an observation against max (1.0.11–1.0.23): rejected
  because a met paced request was learned as taper — a 2 kW discharge on
  a 10.5 kW inverter recorded 19 % (issue #50 diagnostics)
**Traces**: C-014;
`tests/test_taper.py::TestRecordCharge`

### D-012: Quality gates on taper observations
**Decision**: Ignore observations where `max_power_w < 500W` (transients),
`actual < 50W` (sensor errors), or `count < 2` (insufficient trust).
The listener layer pre-filters at the same 500W threshold on
`last_power_w` (ensuring the inverter is actively requesting power)
and also skips recording during suspended discharge (where actual
power is zero). The taper profile is persisted to HA Store every
`_TAPER_SAVE_EVERY_N` (5) observations in both charge and discharge
paths.
**Context**: During ramp-up/ramp-down, power readings are noisy. Sensor
errors can report near-zero actual when real power is flowing.
**Rationale**: Garbage-in protection. One bad observation with EMA
alpha 0.3 takes ~5 observations to wash out, so prevention is better
than correction. The listener pre-filter avoids a coordinator lookup
when the observation would be rejected anyway. The save interval
balances persistence (surviving restarts) against HA Store I/O.
**Priority served**: P-003 (Meet the user's energy target)
**Trades against**: none
**Classification**: pacing
**Alternatives considered**:
- Lower thresholds: rejected after observing 1000x unit mismatch bug
  that corrupted profiles with ~0.1% ratios
- Outlier detection: rejected in favour of simpler hard thresholds
**Traces**: C-014;
`tests/test_taper.py::TestRecordCharge::test_ignores_implausibly_low_actual`

### D-013: Plausibility check with auto-reset
**Decision**: On profile load, check `is_plausible()` — if median
trusted ratio <= 0.1, discard the profile and start fresh.
**Context**: Beta.14 had a unit mismatch bug (WS watts treated as kW)
that recorded ratios of ~0.001. These persisted across restarts and
permanently broke pacing.
**Rationale**: Auto-reset is preferable to requiring user intervention.
The median check catches systemic corruption while allowing normal
per-bin variation.
**Priority served**: P-003 (Meet the user's energy target)
**Trades against**: none
**Classification**: safety
**Alternatives considered**:
- Manual reset only: rejected because users may not notice degraded
  pacing
- Per-bin reset: rejected because systemic corruption affects all bins
**Traces**: C-014;
`tests/test_taper.py::TestIsPlausible`

### D-014: Multiplicative temperature correction factor
**Decision**: Temperature effects are modelled as an independent multiplicative
factor applied to the SoC-based taper ratio: `effective_ratio = soc_ratio * temp_factor`.
Temperature bins are keyed by integer °C on the same TaperProfile.
**Context**: At low temperatures (< 20°C), the BMS reduces charge acceptance
to prevent lithium plating. At 19°C the observed charge rate is ~8.5 kW
instead of 10 kW nominal — a reduction invisible to SoC-only profiling.
**Rationale**: SoC taper (electrochemical CV phase) and temperature taper
(kinetic lithium plating protection) are physically independent phenomena
that multiply naturally. A 2D model (SoC × temp) would have O(100 × 40)
bins with extremely sparse data. The multiplicative model keeps the existing
SoC profile useful day-one while temperature converges independently in
~10-15 integer °C bins. The temperature factor is isolated by dividing out
the SoC ratio: `temp_factor = (actual/max_power) / soc_ratio`.
**Priority served**: P-003 (Meet the user's energy target)
**Trades against**: none
**Classification**: pacing
**Alternatives considered**:
- Temperature-bucketed profiles (separate profile per range): 4× convergence
  time, data sparsity at uncommon temperatures
- 2D SoC×temp indexing: O(4000) bins, years to converge
- Hard threshold clamp (the removed `_apply_cold_temp_limit`): binary step
  at 16°C, prevented taper learning, one-directional data
**Traces**: C-014;
`tests/test_taper.py::TestRecordChargeTemp`, `tests/test_taper.py::TestTempFactor`

### D-079: A cold battery nobody has seen charging is assumed to be slow
**Decision**: Below 11 °C, with no trusted charge observation from the cold,
the temperature factor for charging is 0.45. Each SoC observation is divided
by the temperature factor before it is stored. A met request at a temperature
raises that temperature's factor to what was accepted. Temperature bins
extrapolate towards the cold only.
**Context**: Issue #70. With an empty profile a 9.6 kWh battery at 8 °C was
planned at 5 kW, took 2.25 kW, and ended at 87 % of a 98 % target. D-014
divided SoC out of the temperature bins but not the reverse, so a cold night
was stored twice: planned at 0.2 the next night, and at 0.45 once warm.
**Rationale**: Starting too early costs little; starting too late misses the
target. Shortfalls are the only thing otherwise learned, so without the
raising rule a battery that copes with cold would keep the guess for ever.
The reachability check (C-022) uses learned factors only: a guess must not be
reported as an unreachable target.
**Priority served**: P-003 (Meet the user's energy target)
**Trades against**: P-004: a battery that copes with cold starts early until
it has been seen charging
**Classification**: pacing
**Known limits**: Both numbers come from one battery. Needs the BMS
temperature, so FoxESS web credentials. The plan uses the temperature at the
time and does not expect the battery to warm up while charging.
**Alternatives considered**: a higher headroom: starts early on warm nights too
**Traces**: C-022; `tests/test_cold_battery.py`

### D-081: Charging is assumed to slow down near full
**Decision**: Without a trusted observation, charging is assumed to reach 80 %
of maximum from 90 % SoC, 60 % from 95 % and 40 % at 99 %. Power accepted at
that SoC or a fuller one replaces a lower guess at once; it is stored with
count 0, as no limit was measured. SoC bins extrapolate only towards the end
of the (dis)charge. No temperature factor is learned from charging at or above
90 %.
**Context**: 2027-01-02, KH10 with 42 kWh: full power up to 90 %, then 65 %,
and 49 % from 95 %. Nothing was assumed, and the readings would have made
later plans worse. Mostly shortfalls are recorded (D-011), so with the slow
end alone learned, 65 % applied to the whole charge: 3.8 h planned for 40 to
100 % instead of 2.8 h. The same readings also became a factor of 0.57 at
24 °C.
**Rationale**: Profiles of four batteries range from no slowdown before 99 %
to 31-37 % at 90 %, so the guess is mild. As in D-079, the reachability check
(C-022) does not use it.
**Priority served**: P-003 (Meet the user's energy target)
**Trades against**: P-004: where there is no slowdown, a charge to 100 %
starts 4-7 minutes early on batteries of 10-18 kWh and 16 on 42 kWh
**Classification**: pacing
**Known limits**: A battery only ever charged above 90 % keeps the guess for
the cold (D-079).
**Alternatives considered**: the KH10's own curve: too severe for others
**Traces**: C-022, D-079; `tests/test_near_full_taper.py`

### D-015: 10-minute stability gate for temperature observations
**Decision**: Temperature data points are only recorded after the inverter
has delivered < 95% of requested power for 10 consecutive minutes (measured
as consecutive polling ticks via a streak counter).
**Context**: Transient power reductions (ramp-up, cloud cover, grid
fluctuations) are not BMS temperature limiting. Recording them would
corrupt the temperature profile with false positives.
**Rationale**: 10 minutes filters most transients while capturing genuine
BMS curtailment (which is sustained). The 95% threshold provides noise
margin. The streak-counter approach works with both the 5-minute charge
and 1-minute discharge polling intervals (2 and 10 ticks respectively).
SoC-based recording is gated by the shortfall rule (D-011), not by
duration — only temperature recording needs the 10-minute streak.
**Priority served**: P-003 (Meet the user's energy target)
**Trades against**: none
**Classification**: pacing
**Traces**: C-014;
`smart_battery/listeners.py::_record_taper_observation`

## Key Behaviours

- Nearest-neighbour interpolation within +/-5 SoC for missing bins.
- Edge extrapolation towards the end only: charge queries above all data use
  the highest bin, discharge queries below all data the lowest (D-081).
- Separate charge and discharge dictionaries (BMS taper is asymmetric).
- Profile persists to HA Store, surviving restarts.
- Temperature correction: multiplicative factor from integer-°C-indexed bins.
- Temperature bins use MIN_TEMP_TRUST_COUNT (3) and TEMP_NEIGHBOR_RANGE (3).
- Graceful degradation: temp_c=None returns factor 1.0 (no correction).
- 10-minute stability gate filters transient power reductions from temp data.

## Edge Cases

- **Empty profile**: All ratios return 1.0 (no taper assumed), except for
  charging below 11 °C (D-079) and from 90 % SoC (D-081).
- **Corrupt profile on load**: Auto-reset via plausibility check.
- **SoC > 100 or < 0**: Clamped to [0, 100] bucket.
- **No BMS temperature**: All temp factors return 1.0 (transparent fallback).
- **Cold temp with empty SoC profile**: SoC ratio defaults to 1.0, so the temp
  factor captures the full observed taper until SoC data accumulates.
