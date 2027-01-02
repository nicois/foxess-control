"""Adaptive BMS taper model for smart battery control.

Lithium batteries enter a constant-voltage (CV) phase at high SoC,
reducing charge acceptance below the inverter's configured limit.
Similarly, the BMS may limit discharge at very low SoC.

This module maintains a SoC-indexed profile of observed actual/requested
power ratios, using exponential moving average (EMA) for adaptation.
The profile is used to:
  - Estimate realistic charge/discharge time (accounting for taper)
  - Avoid false "behind schedule" alerts at high SoC
  - Calculate more accurate deferred start times

Temperature effects are physically independent of SoC effects (CV-phase
vs lithium plating protection), so the model uses a multiplicative
decomposition: effective_ratio = soc_ratio(soc) * temp_factor(temp_c).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

# EMA smoothing factor — 0.3 adapts in ~3-5 observations while
# smoothing single-tick noise.
EMA_ALPHA = 0.3

# Minimum observation count before a bin's ratio is trusted.
MIN_TRUST_COUNT = 2

# Ratio bounds — 0.05 floor prevents divide-by-zero in time estimation;
# 1.0 cap means the battery never accepts more than requested.
MIN_RATIO = 0.05
MAX_RATIO = 1.0

# Only record observations when requested power is at least this value,
# to avoid pollution from ramp-up/ramp-down transients.
MIN_REQUESTED_W = 500

# Minimum actual power (W) to accept an observation.  If the inverter
# reports less than this when a significant charge/discharge was requested,
# the reading is likely a sensor error or unit mismatch, not real taper.
MIN_ACTUAL_W = 50

# Minimum observations before trusting a temperature bin.  Slightly higher
# than SoC's MIN_TRUST_COUNT because temperature observations are noisier.
MIN_TEMP_TRUST_COUNT = 3

# Nearest-neighbor search range for temperature bins (°C).
TEMP_NEIGHBOR_RANGE = 3

# Version of the recording rule a stored profile was learned with.
# 2: only a shortfall against the request is taper (issue #50).
# 3: a shortfall in the cold is not also stored as SoC taper (issue #70).
# Profiles learned by an earlier rule are discarded on load.
PROFILE_VERSION = 3

# Below this battery temperature (°C), charging is assumed to be limited to
# this fraction of maximum until the battery has shown otherwise (issue #70).
# Too low a guess starts a charge early; none at all misses the target.
COLD_CHARGE_BELOW_C = 11
COLD_CHARGE_RATIO = 0.45

# Charging from this SoC (%) is assumed to be limited to these fractions of
# maximum until the battery has shown otherwise (D-081).  Batteries differ
# widely here, so the guess is mild.
NEAR_FULL_SOC = 90


def _near_full_guess(soc: int) -> float:
    return 0.4 if soc >= 99 else 0.6 if soc >= 95 else 0.8


@dataclass
class TaperBin:
    """A single SoC bucket's taper observation."""

    ratio: float  # EMA of actual/requested power
    count: int  # number of observations; 0 = accepted, no limit measured


@dataclass
class TaperProfile:
    """SoC-indexed profile of BMS charge/discharge taper behaviour."""

    charge: dict[int, TaperBin] = field(default_factory=dict)
    discharge: dict[int, TaperBin] = field(default_factory=dict)
    charge_temp: dict[int, TaperBin] = field(default_factory=dict)
    discharge_temp: dict[int, TaperBin] = field(default_factory=dict)

    # -- Recording ----------------------------------------------------------

    # ``temp_c`` takes out the part the temperature explains, so that the SoC
    # bins hold only what is left.  Without it a cold night is learned twice,
    # and once as something that outlasts the cold (issue #70).

    def record_charge(
        self,
        soc: float,
        requested_w: int,
        actual_w: float,
        temp_c: float | None = None,
    ) -> None:
        """Record a charge taper observation."""
        factor = self.charge_temp_factor(temp_c)
        self._record(self.charge, soc, requested_w, actual_w, factor)

    def record_discharge(
        self,
        soc: float,
        requested_w: int,
        actual_w: float,
        temp_c: float | None = None,
    ) -> None:
        """Record a discharge taper observation."""
        factor = self.discharge_temp_factor(temp_c)
        self._record(self.discharge, soc, requested_w, actual_w, factor)

    def raise_charge_floor(
        self,
        soc: float,
        max_power_w: int,
        actual_w: float,
        temp_c: float | None = None,
    ) -> None:
        """The BMS accepted at least *actual_w* of charge at *soc*."""
        bucket = max(0, min(100, int(soc)))
        existing = self.charge.get(bucket)
        if bucket >= NEAR_FULL_SOC and (existing is None or existing.count == 0):
            # Keep what was accepted in place of a lower guess.  No limit was
            # measured, hence a count of 0.  A guess for the cold must not
            # inflate it, so the temperature is left out.
            if max_power_w < MIN_REQUESTED_W or actual_w < MIN_ACTUAL_W:
                return
            shown = min(MAX_RATIO, actual_w / max_power_w)
            known = existing.ratio if existing else _near_full_guess(bucket)
            if shown > known:
                self.charge[bucket] = TaperBin(ratio=shown, count=0)
            return
        factor = self.charge_temp_factor(temp_c)
        self._raise_floor(self.charge, soc, max_power_w, actual_w, factor)

    def raise_discharge_floor(
        self,
        soc: float,
        max_power_w: int,
        actual_w: float,
        temp_c: float | None = None,
    ) -> None:
        """The BMS delivered at least *actual_w* of discharge at *soc*."""
        factor = self.discharge_temp_factor(temp_c)
        self._raise_floor(self.discharge, soc, max_power_w, actual_w, factor)

    def raise_charge_temp_floor(
        self, temp_c: float, soc: float, max_power_w: int, actual_w: float
    ) -> None:
        """The BMS accepted at least *actual_w* of charge at *temp_c*."""
        self._raise_temp_floor(
            self.charge_temp,
            temp_c,
            self.charge_temp_factor(temp_c),
            self._ratio(self.charge, soc),
            max_power_w,
            actual_w,
        )

    def raise_discharge_temp_floor(
        self, temp_c: float, soc: float, max_power_w: int, actual_w: float
    ) -> None:
        """The BMS delivered at least *actual_w* of discharge at *temp_c*."""
        self._raise_temp_floor(
            self.discharge_temp,
            temp_c,
            self.discharge_temp_factor(temp_c),
            self._ratio(self.discharge, soc, discharging=True),
            max_power_w,
            actual_w,
        )

    @staticmethod
    def _raise_temp_floor(
        bins: dict[int, TaperBin],
        temp_c: float,
        factor: float,
        soc_ratio: float,
        max_power_w: int,
        actual_w: float,
    ) -> None:
        """Replace a temperature factor shown to be too low.

        Trusted at once: unlike a shortfall, which has other causes, power
        that was accepted cannot be noise.
        """
        if max_power_w < MIN_REQUESTED_W or actual_w < MIN_ACTUAL_W:
            return
        shown = min(MAX_RATIO, actual_w / max_power_w / soc_ratio)
        if shown <= factor:
            return
        bucket = max(-20, min(60, int(temp_c)))
        existing = bins.get(bucket)
        count = existing.count if existing is not None else 0
        bins[bucket] = TaperBin(ratio=shown, count=max(count, MIN_TEMP_TRUST_COUNT))

    @staticmethod
    def _raise_floor(
        bins: dict[int, TaperBin],
        soc: float,
        max_power_w: int,
        actual_w: float,
        temp_factor: float,
    ) -> None:
        """Lift an existing bin to a known lower bound on its ratio.

        A met request shows the limit is at least ``actual / max`` but not
        where it is, so it never creates a bin or counts as an observation.
        """
        if max_power_w < MIN_REQUESTED_W or actual_w < MIN_ACTUAL_W:
            return
        bucket = max(0, min(100, int(soc)))
        existing = bins.get(bucket)
        if existing is None:
            return
        floor = max(MIN_RATIO, min(MAX_RATIO, actual_w / max_power_w / temp_factor))
        if existing.ratio < floor:
            bins[bucket] = TaperBin(ratio=floor, count=existing.count)

    @staticmethod
    def _record(
        bins: dict[int, TaperBin],
        soc: float,
        requested_w: int,
        actual_w: float,
        temp_factor: float,
    ) -> None:
        if requested_w < MIN_REQUESTED_W:
            return
        if actual_w < MIN_ACTUAL_W:
            # Implausibly low — likely a sensor error or unit mismatch,
            # not genuine BMS taper.  Skip to avoid corrupting the profile.
            return
        raw_ratio = actual_w / requested_w / temp_factor
        ratio = max(MIN_RATIO, min(MAX_RATIO, raw_ratio))
        bucket = int(soc)
        bucket = max(0, min(100, bucket))

        existing = bins.get(bucket)
        if existing is None or existing.count == 0:
            bins[bucket] = TaperBin(ratio=ratio, count=1)
        else:
            new_ratio = EMA_ALPHA * ratio + (1 - EMA_ALPHA) * existing.ratio
            bins[bucket] = TaperBin(
                ratio=max(MIN_RATIO, min(MAX_RATIO, new_ratio)),
                count=existing.count + 1,
            )

    # -- Temperature recording ------------------------------------------------

    def record_charge_temp(
        self,
        temp_c: float,
        soc: float,
        requested_w: int,
        actual_w: float,
    ) -> None:
        """Record a charge temperature-taper observation.

        Not near full, where a battery is slow at any temperature.
        """
        if soc >= NEAR_FULL_SOC:
            return
        self._record_temp(
            self.charge_temp,
            self._ratio(self.charge, soc),
            temp_c,
            requested_w,
            actual_w,
        )

    def record_discharge_temp(
        self,
        temp_c: float,
        soc: float,
        requested_w: int,
        actual_w: float,
    ) -> None:
        """Record a discharge temperature-taper observation."""
        self._record_temp(
            self.discharge_temp,
            self._ratio(self.discharge, soc, discharging=True),
            temp_c,
            requested_w,
            actual_w,
        )

    @staticmethod
    def _record_temp(
        temp_bins: dict[int, TaperBin],
        soc_ratio: float,
        temp_c: float,
        requested_w: int,
        actual_w: float,
    ) -> None:
        if requested_w < MIN_REQUESTED_W:
            return
        if actual_w < MIN_ACTUAL_W:
            return

        raw_ratio = actual_w / requested_w

        # Factor out the SoC effect to isolate temperature contribution.
        if soc_ratio <= MIN_RATIO:
            return  # can't divide reliably

        temp_factor = raw_ratio / soc_ratio
        temp_factor = max(MIN_RATIO, min(MAX_RATIO, temp_factor))

        bucket = max(-20, min(60, int(temp_c)))

        existing = temp_bins.get(bucket)
        if existing is None or existing.count == 0:
            temp_bins[bucket] = TaperBin(ratio=temp_factor, count=1)
        else:
            new_ratio = EMA_ALPHA * temp_factor + (1 - EMA_ALPHA) * existing.ratio
            temp_bins[bucket] = TaperBin(
                ratio=max(MIN_RATIO, min(MAX_RATIO, new_ratio)),
                count=existing.count + 1,
            )

    # -- Querying -----------------------------------------------------------

    def charge_ratio(self, soc: float, temp_c: float | None = None) -> float:
        """Expected actual/requested ratio for charging at *soc* %."""
        return max(
            MIN_RATIO,
            min(
                MAX_RATIO,
                self._charge_soc_ratio(soc) * self.charge_temp_factor(temp_c),
            ),
        )

    def discharge_ratio(self, soc: float, temp_c: float | None = None) -> float:
        """Expected actual/requested ratio for discharging at *soc* %."""
        return max(
            MIN_RATIO,
            min(
                MAX_RATIO,
                self._ratio(self.discharge, soc, discharging=True)
                * self.discharge_temp_factor(temp_c),
            ),
        )

    def _charge_soc_ratio(self, soc: float, *, learned_only: bool = False) -> float:
        """SoC part of the charge ratio, with the near-full guess filled in."""
        learned = self._ratio(self.charge, soc)
        bucket = max(0, min(100, int(soc)))
        if learned_only or bucket < NEAR_FULL_SOC:
            return learned
        own = self.charge.get(bucket)
        if own is not None and own.count >= MIN_TRUST_COUNT:
            return own.ratio
        # A fuller battery accepts less, so power accepted higher up (trusted,
        # or a bound with count 0) is accepted here too.
        accepted = max(
            (
                b.ratio
                for k, b in self.charge.items()
                if k >= bucket and (b.count == 0 or b.count >= MIN_TRUST_COUNT)
            ),
            default=0.0,
        )
        return max(accepted, min(learned, _near_full_guess(bucket)))

    @staticmethod
    def _ratio(
        bins: dict[int, TaperBin], soc: float, *, discharging: bool = False
    ) -> float:
        bucket = max(0, min(100, int(soc)))
        b = bins.get(bucket)
        if b is not None and b.count >= MIN_TRUST_COUNT:
            return b.ratio

        # Nearest-neighbor interpolation — walk outward up to 5% SoC
        for offset in range(1, 6):
            for candidate in (bucket - offset, bucket + offset):
                if 0 <= candidate <= 100:
                    b = bins.get(candidate)
                    if b is not None and b.count >= MIN_TRUST_COUNT:
                        return b.ratio

        # Edge extrapolation, only towards the end of the (dis)charge: taper
        # gets no better there, but says nothing about where it has not begun.
        trusted = [k for k, v in bins.items() if v.count >= MIN_TRUST_COUNT]
        if trusted:
            edge = min(trusted) if discharging else max(trusted)
            if (bucket < edge) if discharging else (bucket > edge):
                return bins[edge].ratio

        return 1.0  # no data at all — assume no taper

    # -- Temperature factor -------------------------------------------------

    def charge_temp_factor(
        self, temp_c: float | None, *, learned_only: bool = False
    ) -> float:
        """Temperature adjustment factor for charging.

        A cold battery that has not been seen charging is assumed to be slow,
        unless *learned_only*: a guess must not be reported as a fact.
        """
        if learned_only or temp_c is None or int(temp_c) >= COLD_CHARGE_BELOW_C:
            return self._temp_factor(self.charge_temp, temp_c)
        # BMS limits step at a temperature, so warmer bins say nothing here.
        cold = {t: b for t, b in self.charge_temp.items() if t < COLD_CHARGE_BELOW_C}
        if any(b.count >= MIN_TEMP_TRUST_COUNT for b in cold.values()):
            return self._temp_factor(cold, temp_c)
        return COLD_CHARGE_RATIO

    def discharge_temp_factor(self, temp_c: float | None) -> float:
        """Temperature adjustment factor for discharging."""
        return self._temp_factor(self.discharge_temp, temp_c)

    @staticmethod
    def _temp_factor(bins: dict[int, TaperBin], temp_c: float | None) -> float:
        if temp_c is None:
            return 1.0

        bucket = max(-20, min(60, int(temp_c)))
        b = bins.get(bucket)
        if b is not None and b.count >= MIN_TEMP_TRUST_COUNT:
            return b.ratio

        # Nearest-neighbor — walk outward up to TEMP_NEIGHBOR_RANGE °C
        for offset in range(1, TEMP_NEIGHBOR_RANGE + 1):
            for candidate in (bucket - offset, bucket + offset):
                if -20 <= candidate <= 60:
                    b = bins.get(candidate)
                    if b is not None and b.count >= MIN_TEMP_TRUST_COUNT:
                        return b.ratio

        # Edge extrapolation, only towards the cold: it gets no better there,
        # but a limit seen in the cold says nothing about a warm battery.
        trusted = [k for k, v in bins.items() if v.count >= MIN_TEMP_TRUST_COUNT]
        if trusted and bucket < min(trusted):
            return bins[min(trusted)].ratio

        return 1.0  # no data — assume no temperature effect

    # -- Time estimation ----------------------------------------------------

    def estimate_charge_hours(
        self,
        current_soc: float,
        target_soc: int,
        capacity_kwh: float,
        max_power_w: int,
        temp_c: float | None = None,
        *,
        learned_only: bool = False,
    ) -> float:
        """Estimate hours to charge from *current_soc* to *target_soc*.

        Numerically integrates over 1% SoC steps, applying the taper
        ratio at each step.
        """
        return self._estimate_hours(
            lambda soc: self._charge_soc_ratio(soc, learned_only=learned_only),
            current_soc,
            target_soc,
            capacity_kwh,
            max_power_w,
            temp_factor=self.charge_temp_factor(temp_c, learned_only=learned_only),
        )

    def estimate_discharge_hours(
        self,
        current_soc: float,
        min_soc: int,
        capacity_kwh: float,
        max_power_w: int,
        temp_c: float | None = None,
    ) -> float:
        """Estimate hours to discharge from *current_soc* to *min_soc*."""
        return self._estimate_hours(
            lambda soc: self._ratio(self.discharge, soc, discharging=True),
            current_soc,
            min_soc,
            capacity_kwh,
            max_power_w,
            temp_factor=self.discharge_temp_factor(temp_c),
        )

    @staticmethod
    def _estimate_hours(
        soc_ratio_at: Callable[[float], float],
        from_soc: float,
        to_soc: int,
        capacity_kwh: float,
        max_power_w: int,
        temp_factor: float = 1.0,
    ) -> float:
        if max_power_w <= 0 or capacity_kwh <= 0:
            return 0.0

        max_power_kw = max_power_w / 1000.0
        energy_per_pct = capacity_kwh / 100.0
        total_hours = 0.0

        # Determine direction and range
        if from_soc < to_soc:
            # Charging: from_soc → to_soc (ascending)
            start = int(from_soc)
            end = int(to_soc)
            for soc_pct in range(start, end):
                soc_ratio = soc_ratio_at(float(soc_pct))
                ratio = max(MIN_RATIO, min(MAX_RATIO, soc_ratio * temp_factor))
                effective_kw = max_power_kw * ratio
                total_hours += energy_per_pct / effective_kw
        else:
            # Discharging: from_soc → to_soc (descending)
            start = int(from_soc)
            end = int(to_soc)
            for soc_pct in range(start, end, -1):
                soc_ratio = soc_ratio_at(float(soc_pct))
                ratio = max(MIN_RATIO, min(MAX_RATIO, soc_ratio * temp_factor))
                effective_kw = max_power_kw * ratio
                total_hours += energy_per_pct / effective_kw

        return total_hours

    # -- Validation ---------------------------------------------------------

    def is_plausible(self) -> bool:
        """Check whether the stored profile looks sane.

        A healthy profile has most ratios well above MIN_RATIO.  If the
        median trusted ratio is suspiciously low, the profile was likely
        corrupted (e.g. by a sensor unit mismatch) and should be discarded.
        """
        for bins in (self.charge, self.discharge):
            trusted = [b.ratio for b in bins.values() if b.count >= MIN_TRUST_COUNT]
            if not trusted:
                continue
            median = sorted(trusted)[len(trusted) // 2]
            if median <= MIN_RATIO * 2:
                return False

        for bins in (self.charge_temp, self.discharge_temp):
            trusted = [
                b.ratio for b in bins.values() if b.count >= MIN_TEMP_TRUST_COUNT
            ]
            if not trusted:
                continue
            median = sorted(trusted)[len(trusted) // 2]
            if median <= MIN_RATIO * 2:
                return False

        return True

    # -- Serialization ------------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Serialize to JSON-compatible dict for HA Store."""
        result: dict[str, Any] = {
            "version": PROFILE_VERSION,
            "charge": {str(k): [b.ratio, b.count] for k, b in self.charge.items()},
            "discharge": {
                str(k): [b.ratio, b.count] for k, b in self.discharge.items()
            },
        }
        if self.charge_temp:
            result["charge_temp"] = {
                str(k): [b.ratio, b.count] for k, b in self.charge_temp.items()
            }
        if self.discharge_temp:
            result["discharge_temp"] = {
                str(k): [b.ratio, b.count] for k, b in self.discharge_temp.items()
            }
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TaperProfile:
        """Deserialize from HA Store data."""
        return cls(
            charge=cls._deserialize_bins(data.get("charge"), key_range=(0, 100)),
            discharge=cls._deserialize_bins(data.get("discharge"), key_range=(0, 100)),
            charge_temp=cls._deserialize_bins(
                data.get("charge_temp"), key_range=(-20, 60)
            ),
            discharge_temp=cls._deserialize_bins(
                data.get("discharge_temp"), key_range=(-20, 60)
            ),
        )

    @staticmethod
    def is_outdated(data: dict[str, Any]) -> bool:
        """Whether a persisted profile was learned by an older recording rule."""
        version = data.get("version", 1)
        return not isinstance(version, int) or version < PROFILE_VERSION

    @classmethod
    def from_stored(cls, data: dict[str, Any]) -> TaperProfile:
        """Load a persisted profile, discarding one learned by an older rule."""
        return cls() if cls.is_outdated(data) else cls.from_dict(data)

    @staticmethod
    def _deserialize_bins(raw: Any, key_range: tuple[int, int]) -> dict[int, TaperBin]:
        """Deserialize a dict of bins, clamping keys to *key_range*."""
        result: dict[int, TaperBin] = {}
        lo, hi = key_range
        for k, v in (raw or {}).items():
            try:
                key = int(k)
                key = max(lo, min(hi, key))
                ratio, count = float(v[0]), int(v[1])
                result[key] = TaperBin(
                    ratio=max(MIN_RATIO, min(MAX_RATIO, ratio)), count=count
                )
            except (ValueError, TypeError, IndexError):
                continue
        return result
