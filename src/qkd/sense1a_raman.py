"""qkd.sense1a_raman -- SENSE-1a: foundational measurement physics for
photon-counting Raman distributed temperature sensing (Raman-specific,
standalone; outside the production emission pipeline).

Scope statement (binding): this module computes MODELLED quantities under
explicitly declared assumptions.  It does not establish achieved instrument
performance, a quantum advantage, or the existence of any advantage region.

Tiers implemented here:
  A1  idealized linear Poisson counting reference (approximations B1-B3) and
      simplified analog reference tiers;
  A2  binary-gate occupancy reference (approximation B4) with an
      occupancy-corrected estimator.
Range-resolved detector recovery (Tier B) is NOT implemented in this module.

Stage separation:
  * measurement stage -- functions that take a generating temperature and
    return expected or simulated observation records;
  * inference stage   -- functions that take observation records plus declared
    configuration and calibration only.  No inference function accepts a
    generating temperature.

Canonical calibration convention:
    D(z) = ln(N_S / N_aS) + K - delta_alpha * z,        T = gamma / D,
with delta_alpha = alpha_aS - alpha_S in natural (1/m) power-attenuation units
and N the (background-subtracted) count or occupancy estimate per channel.
  * Hausner et al. (2011) Eq. 1 uses an additive constant C_H on a POWER
    ratio:  K = C_H + ln[(lambda_aS * eta_aS) / (lambda_S * eta_S)].
  * Dyer et al. (2012) Eq. 5 uses a multiplicative constant C_D on counts:
    K = -ln(C_D), so sigma_K ~= sigma_CD / C_D.

Sources:
  Hausner et al., Sensors 11, 10859 (2011), Eq. 1 (temperature relation).
  Dyer et al., Opt. Express 20, 3456 (2012), Eq. 2, 5, 6.
  Thevenaz, Front. Sens. 6, 1546392 (2025), Sec. 2.1 (feasibility estimates).

Approximations (first-order statistical uncertainty; none is a general bound):
  B1  independent Poisson counts, negligible background, known calibration;
  B2  B1 with background estimated from an off-window exposure m times longer;
  B3  B2 plus independent additive calibration uncertainty sigma_K;
  B4  binary gates (one recorded event per gate), independent gates,
      negligible background, known calibration.
"""

from __future__ import annotations

import dataclasses
import hashlib
import itertools
import json
import math
import platform
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Any

import numpy as np

from qkd.benchmark import (
    BenchmarkConfiguration,
    CrossingBracket,
    build_benchmark_artifact,
    linear_crossing,
)
from qkd.detection import (
    ReceiverInputs,
    compute_gate_acceptance,
    compute_noise_probabilities,
)

# ---------------------------------------------------------------------------
# Constants and units
# ---------------------------------------------------------------------------

PLANCK_J_S = 6.62607015e-34
LIGHT_SPEED_M_S = 299792458.0
BOLTZMANN_J_K = 1.380649e-23

#: dB per unit of natural-exponential power attenuation: 10 * log10(e).
DB_PER_NEPER_POWER = 10.0 / math.log(10.0)

#: Group refractive index of the fibre (ASSUMED; declared, not sourced).
GROUP_INDEX_ASSUMED = 1.468

#: Reconciliation criterion: an electrical 10 dB signal-to-noise ratio read as
#: an optical amplitude ratio of sqrt(10) on the anti-Stokes channel alone,
#: after averaging.  This is a declared INTERPRETATION of Thevenaz (2025).
RECONCILIATION_OPTICAL_SNR = math.sqrt(10.0)

RUN_STREAM_ID = "sense1a_raman"


class SenseError(ValueError):
    """Base class for SENSE-1a configuration and domain errors."""


def db_per_km_to_per_m(attenuation_db_per_km: float) -> float:
    """Convert a power attenuation in dB/km to natural-exponential units, 1/m."""

    if not math.isfinite(attenuation_db_per_km) or attenuation_db_per_km < 0.0:
        raise SenseError(
            f"attenuation must be finite and >= 0 dB/km; got {attenuation_db_per_km!r}."
        )
    return attenuation_db_per_km / DB_PER_NEPER_POWER / 1000.0


# ---------------------------------------------------------------------------
# Declared configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RamanChannels:
    """Pump and Raman channel centre wavelengths (ideal filters ASSUMED)."""

    pump_wavelength_m: float = 1550e-9
    anti_stokes_wavelength_m: float = 1451e-9
    stokes_wavelength_m: float = 1663e-9

    def __post_init__(self) -> None:
        if not (
            0.0 < self.anti_stokes_wavelength_m < self.pump_wavelength_m < self.stokes_wavelength_m
        ):
            raise SenseError("require 0 < lambda_aS < lambda_pump < lambda_S.")
        up = self.anti_stokes_shift_hz
        down = LIGHT_SPEED_M_S / self.pump_wavelength_m - LIGHT_SPEED_M_S / self.stokes_wavelength_m
        if abs(up - down) / up > 0.02:
            raise SenseError(
                "Stokes and anti-Stokes shifts differ by more than 2%; the "
                "single-gamma model does not apply to these channels."
            )

    @property
    def anti_stokes_shift_hz(self) -> float:
        return (
            LIGHT_SPEED_M_S / self.anti_stokes_wavelength_m
            - LIGHT_SPEED_M_S / self.pump_wavelength_m
        )

    @property
    def gamma_k(self) -> float:
        """Raman shift energy in kelvin, h * shift / k_B (from the anti-Stokes shift)."""

        return PLANCK_J_S * self.anti_stokes_shift_hz / BOLTZMANN_J_K


@dataclass(frozen=True)
class FibreAttenuation:
    """Wavelength-resolved power attenuation in dB/km."""

    pump_db_per_km: float
    anti_stokes_db_per_km: float
    stokes_db_per_km: float

    @classmethod
    def reconciliation(cls) -> "FibreAttenuation":
        """0.6 dB/km round trip on both channels (INFERRED from the published
        75 pW near-end and 0.075 pW at 50 km; not a sourced fibre value)."""

        return cls(pump_db_per_km=0.3, anti_stokes_db_per_km=0.3, stokes_db_per_km=0.3)

    @property
    def differential_attenuation_per_m(self) -> float:
        """delta_alpha = alpha_aS - alpha_S, natural units (1/m)."""

        return db_per_km_to_per_m(self.anti_stokes_db_per_km) - db_per_km_to_per_m(
            self.stokes_db_per_km
        )


@dataclass(frozen=True)
class ProbeConfig:
    """One fixed probe configuration.  Sweeps of spatial resolution are out of
    scope: changing pulse width at fixed peak power changes launched energy."""

    peak_power_w: float = 1.0
    pulse_width_s: float = 10e-9
    gate_width_s: float = 10e-9
    repetition_rate_hz: float = 1000.0
    integration_time_s: float = 60.0

    def __post_init__(self) -> None:
        for name in (
            "peak_power_w",
            "pulse_width_s",
            "gate_width_s",
            "repetition_rate_hz",
            "integration_time_s",
        ):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0.0:
                raise SenseError(f"{name} must be finite and > 0; got {value!r}.")

    @property
    def pulse_energy_j(self) -> float:
        return self.peak_power_w * self.pulse_width_s

    @property
    def n_pulses(self) -> int:
        """Number of transmitted pulses (gates per range cell) in the integration."""

        return int(math.floor(self.repetition_rate_hz * self.integration_time_s + 1e-9))

    @property
    def launched_energy_j(self) -> float:
        """Total launched optical energy over the integration."""

        return self.pulse_energy_j * self.n_pulses


@dataclass(frozen=True)
class ScatteringReference:
    """Anti-Stokes backscatter factor at a reference temperature.

    ``k_ref_w_per_j`` is SOURCED (secondary: Thevenaz 2025 citing Bolognini and
    Hartog 2013).  ``t_ref_k`` is ASSUMED: the source does not state it.
    """

    k_ref_w_per_j: float = 0.0075
    t_ref_k: float = 300.0


@dataclass(frozen=True)
class CountingDetector:
    """A single-photon detector parameter set (one detector per channel)."""

    name: str
    efficiency_anti_stokes: float
    efficiency_stokes: float
    timing_jitter_s: float = 0.0
    dark_count_rate_hz: float = 0.0
    background_rate_hz: float = 0.0

    def __post_init__(self) -> None:
        for name in ("efficiency_anti_stokes", "efficiency_stokes"):
            value = getattr(self, name)
            if not math.isfinite(value) or not (0.0 < value <= 1.0):
                raise SenseError(f"{name} must be in (0, 1]; got {value!r}.")


#: Reconciliation set (Thevenaz 2025: "about 10% quantum efficiency").
DETECTOR_SET_R = CountingDetector("R", 0.10, 0.10)
#: Superconducting-nanowire envelope (project time-bin review digest).
DETECTOR_SET_N = CountingDetector(
    "N", 0.90, 0.90, timing_jitter_s=20e-12, dark_count_rate_hz=1.0
)


# ---------------------------------------------------------------------------
# Measurement stage: forward model (takes a generating temperature)
# ---------------------------------------------------------------------------


def phonon_occupation(gamma_k: float, temperature_k: float) -> float:
    """n(T) = 1 / (exp(gamma / T) - 1)   (Dyer et al. 2012, Eq. 2)."""

    if temperature_k <= 0.0:
        raise SenseError(f"temperature must be > 0 K; got {temperature_k!r}.")
    return 1.0 / math.expm1(gamma_k / temperature_k)


def backscatter_factors(
    temperature_k: float,
    channels: RamanChannels,
    scattering: ScatteringReference,
) -> tuple[float, float]:
    """Return ``(k_aS, k_S)`` in W/J at ``temperature_k``.

    k_aS(T) = k_ref * n(T) / n(T_ref)                              [SOURCED form]
    k_S(T)  = k_ref * (lambda_aS / lambda_S)^4 * (n(T)+1) / n(T_ref)  [DERIVED]
    """

    gamma = channels.gamma_k
    n_t = phonon_occupation(gamma, temperature_k)
    n_ref = phonon_occupation(gamma, scattering.t_ref_k)
    k_as = scattering.k_ref_w_per_j * n_t / n_ref
    wavelength_factor = (channels.anti_stokes_wavelength_m / channels.stokes_wavelength_m) ** 4
    k_s = scattering.k_ref_w_per_j * wavelength_factor * (n_t + 1.0) / n_ref
    return k_as, k_s


def received_powers(
    z_m: float,
    temperature_k: float,
    channels: RamanChannels,
    fibre: FibreAttenuation,
    probe: ProbeConfig,
    scattering: ScatteringReference,
) -> tuple[float, float]:
    """Return ``(P_aS, P_S)`` in W from the range cell at ``z_m``.

    P_j(z) = k_j(T) * E_p * exp(-(alpha_p + alpha_j) * z).  ``z_m = 0`` is a
    finite scattering cell with zero accumulated propagation loss, not a
    zero-length fibre.
    """

    if z_m < 0.0:
        raise SenseError(f"z must be >= 0 m; got {z_m!r}.")
    k_as, k_s = backscatter_factors(temperature_k, channels, scattering)
    a_p = db_per_km_to_per_m(fibre.pump_db_per_km)
    a_as = db_per_km_to_per_m(fibre.anti_stokes_db_per_km)
    a_s = db_per_km_to_per_m(fibre.stokes_db_per_km)
    energy = probe.pulse_energy_j
    return (
        k_as * energy * math.exp(-(a_p + a_as) * z_m),
        k_s * energy * math.exp(-(a_p + a_s) * z_m),
    )


def gate_acceptance(detector: CountingDetector, probe: ProbeConfig) -> float:
    """Gate-acceptance factor from the canonical ``qkd.detection`` law."""

    return compute_gate_acceptance(
        timing_jitter_s=detector.timing_jitter_s,
        gate_window_s=probe.gate_width_s,
        pulse_repetition_rate_hz=probe.repetition_rate_hz,
    )


def noise_mean_per_gate(detector: CountingDetector, probe: ProbeConfig, efficiency: float) -> float:
    """Expected background-plus-dark events per gate.

    ``compute_noise_probabilities`` returns PROBABILITIES; the mean is
    recovered as ``-ln(1 - p_noise)`` and never taken from the probability
    directly.
    """

    if detector.background_rate_hz == 0.0 and detector.dark_count_rate_hz == 0.0:
        return 0.0
    _, _, p_noise = compute_noise_probabilities(
        detection_efficiency=efficiency,
        y0=0.0,
        receiver_inputs=ReceiverInputs(
            background_rate_hz=detector.background_rate_hz,
            dark_count_rate_hz=detector.dark_count_rate_hz,
            afterpulse_prob=0.0,
            dead_time_s=0.0,
        ),
        gate_window_s=probe.gate_width_s,
    )
    return -math.log1p(-p_noise)


def detectable_photons_per_gate(
    z_m: float,
    temperature_k: float,
    channels: RamanChannels,
    fibre: FibreAttenuation,
    probe: ProbeConfig,
    scattering: ScatteringReference,
    detector: CountingDetector,
) -> tuple[float, float]:
    """Expected DETECTABLE signal photons per gate per pulse, ``(mu_aS, mu_S)``.

    mu_j = [P_j(z) * tau_g / (h * nu_j)] * eta_j * A_j.  This is a low-flux,
    unsaturated quantity: it is not a click probability.
    """

    p_as, p_s = received_powers(z_m, temperature_k, channels, fibre, probe, scattering)
    acceptance = gate_acceptance(detector, probe)
    photon_as = PLANCK_J_S * LIGHT_SPEED_M_S / channels.anti_stokes_wavelength_m
    photon_s = PLANCK_J_S * LIGHT_SPEED_M_S / channels.stokes_wavelength_m
    mu_as = p_as * probe.gate_width_s / photon_as * detector.efficiency_anti_stokes * acceptance
    mu_s = p_s * probe.gate_width_s / photon_s * detector.efficiency_stokes * acceptance
    return mu_as, mu_s


def nominal_spatial_resolution_m(
    pulse_width_s: float, group_index: float = GROUP_INDEX_ASSUMED
) -> float:
    """NOMINAL pulse-based spatial resolution, c * tau / (2 * n_g).  The
    combined pulse, gate, and timing-response point-spread function is not
    modelled, so this is not a demonstrated effective resolution."""

    return LIGHT_SPEED_M_S * pulse_width_s / (2.0 * group_index)


def click_probability(mu: float) -> float:
    """P(at least one recorded event in a gate) = 1 - exp(-mu)."""

    if mu < 0.0:
        raise SenseError(f"mu must be >= 0; got {mu!r}.")
    return -math.expm1(-mu)


def length_limited_repetition_rate_hz(
    fibre_length_m: float,
    recovery_s: float = 0.0,
    group_index: float = GROUP_INDEX_ASSUMED,
) -> float:
    """Largest repetition rate with no carry-over between pulses.

    Requires 1/f_rep >= 2 * n_g * L / c + tau_d.  It depends on the total
    interrogated fibre length ``L``, not on a measurement position ``z``.
    """

    if fibre_length_m <= 0.0 or recovery_s < 0.0:
        raise SenseError("fibre length must be > 0 and recovery time >= 0.")
    return 1.0 / (2.0 * group_index * fibre_length_m / LIGHT_SPEED_M_S + recovery_s)


# ---------------------------------------------------------------------------
# Observation records (immutable) and legitimate inference inputs
# ---------------------------------------------------------------------------


class DetectionModel(str, Enum):
    LINEAR_POISSON = "linear_poisson"
    BINARY_GATE = "binary_gate"


@dataclass(frozen=True)
class RamanCountRecord:
    """One immutable observation record for one range cell.

    For ``BINARY_GATE`` the counts are click totals over ``n_pulses`` gates.
    Background-window counts are raw counts from an off-window exposure
    ``background_exposure_ratio`` times longer than the signal exposure.
    """

    detection_model: DetectionModel
    z_m: float
    n_pulses: int
    counts_stokes: int
    counts_anti_stokes: int
    background_window_counts_stokes: int = 0
    background_window_counts_anti_stokes: int = 0
    background_exposure_ratio: float = 1.0


@dataclass(frozen=True)
class InferenceCalibration:
    """Calibration and configuration the inference stage may consume.

    Provenance classes: ``gamma_k`` configured (channel wavelengths);
    ``calibration_constant`` calibrated; ``differential_attenuation_per_m``
    assumed known in SENSE-1a.
    """

    gamma_k: float
    calibration_constant: float
    differential_attenuation_per_m: float


def calibration_constant(
    channels: RamanChannels, detector: CountingDetector, probe: ProbeConfig
) -> float:
    """Ideal-instrument K in the canonical convention.

    K = 4 ln(lambda_S / lambda_aS) + ln[(eta_aS A lambda_aS) / (eta_S A lambda_S)].
    The first term is DERIVED from the textbook power ratio.  The gate
    acceptance is common to both channels and cancels.
    """

    del probe  # acceptance is common-mode in this configuration
    ideal_power_term = 4.0 * math.log(
        channels.stokes_wavelength_m / channels.anti_stokes_wavelength_m
    )
    count_term = math.log(
        (detector.efficiency_anti_stokes * channels.anti_stokes_wavelength_m)
        / (detector.efficiency_stokes * channels.stokes_wavelength_m)
    )
    return ideal_power_term + count_term


def calibration_constant_from_dyer(c_d: float) -> float:
    """Convert Dyer's multiplicative constant: K = -ln(C_D)."""

    if c_d <= 0.0:
        raise SenseError(f"C_D must be > 0; got {c_d!r}.")
    return -math.log(c_d)


def inference_calibration(
    channels: RamanChannels,
    fibre: FibreAttenuation,
    detector: CountingDetector,
    probe: ProbeConfig,
) -> InferenceCalibration:
    return InferenceCalibration(
        gamma_k=channels.gamma_k,
        calibration_constant=calibration_constant(channels, detector, probe),
        differential_attenuation_per_m=fibre.differential_attenuation_per_m,
    )


# ---------------------------------------------------------------------------
# Inference stage (no generating temperature is accepted anywhere below)
# ---------------------------------------------------------------------------


class EstimateStatus(str, Enum):
    OK = "ok"
    NONPOSITIVE_NET_COUNTS = "nonpositive_net_counts"
    NONPOSITIVE_LOG_RATIO = "nonpositive_log_ratio"
    ALL_ZERO_CLICKS = "all_zero_clicks"
    ALL_CLICKS = "all_clicks"


_STATUS_ORDER = (
    EstimateStatus.OK,
    EstimateStatus.NONPOSITIVE_NET_COUNTS,
    EstimateStatus.NONPOSITIVE_LOG_RATIO,
    EstimateStatus.ALL_ZERO_CLICKS,
    EstimateStatus.ALL_CLICKS,
)


@dataclass(frozen=True)
class TemperatureEstimate:
    """A derived object that references, and never alters, its record."""

    record: RamanCountRecord
    status: EstimateStatus
    temperature_k: float | None


def estimate_temperature_arrays(
    detection_model: DetectionModel,
    counts_stokes: np.ndarray,
    counts_anti_stokes: np.ndarray,
    n_pulses: int,
    z_m: float,
    calibration: InferenceCalibration,
    background_window_counts_stokes: np.ndarray | float = 0.0,
    background_window_counts_anti_stokes: np.ndarray | float = 0.0,
    background_exposure_ratio: float = 1.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Vectorized inference.  Returns ``(temperature_k, status_index)``.

    ``temperature_k`` is NaN wherever no supported estimate exists;
    ``status_index`` indexes :data:`_STATUS_ORDER`.  Nothing is clipped or
    substituted: an unsupported observation yields no temperature.
    """

    s = np.asarray(counts_stokes, dtype=float)
    a = np.asarray(counts_anti_stokes, dtype=float)
    status = np.zeros(np.broadcast(s, a).shape, dtype=np.int8)
    temperature = np.full(status.shape, np.nan)

    if detection_model is DetectionModel.LINEAR_POISSON:
        if background_exposure_ratio <= 0.0:
            raise SenseError("background_exposure_ratio must be > 0.")
        q_s = s - np.asarray(background_window_counts_stokes, dtype=float) / background_exposure_ratio
        q_a = (
            a
            - np.asarray(background_window_counts_anti_stokes, dtype=float)
            / background_exposure_ratio
        )
        status[(q_s <= 0.0) | (q_a <= 0.0)] = _STATUS_ORDER.index(
            EstimateStatus.NONPOSITIVE_NET_COUNTS
        )
    elif detection_model is DetectionModel.BINARY_GATE:
        if n_pulses <= 0:
            raise SenseError("n_pulses must be > 0.")
        status[(s <= 0.0) | (a <= 0.0)] = _STATUS_ORDER.index(EstimateStatus.ALL_ZERO_CLICKS)
        status[(s >= n_pulses) | (a >= n_pulses)] = _STATUS_ORDER.index(EstimateStatus.ALL_CLICKS)
        valid = status == 0
        q_s = np.full(status.shape, np.nan)
        q_a = np.full(status.shape, np.nan)
        q_s[valid] = -np.log1p(-(np.broadcast_to(s, status.shape)[valid] / n_pulses))
        q_a[valid] = -np.log1p(-(np.broadcast_to(a, status.shape)[valid] / n_pulses))
    else:  # pragma: no cover - exhaustive enum
        raise SenseError(f"unknown detection model {detection_model!r}.")

    valid = status == 0
    log_ratio = np.full(status.shape, np.nan)
    log_ratio[valid] = (
        np.log(np.broadcast_to(q_s, status.shape)[valid] / np.broadcast_to(q_a, status.shape)[valid])
        + calibration.calibration_constant
        - calibration.differential_attenuation_per_m * z_m
    )
    nonpositive = valid & ~(log_ratio > 0.0)
    status[nonpositive] = _STATUS_ORDER.index(EstimateStatus.NONPOSITIVE_LOG_RATIO)
    valid = status == 0
    temperature[valid] = calibration.gamma_k / log_ratio[valid]
    return temperature, status


def estimate_temperature(
    record: RamanCountRecord, calibration: InferenceCalibration
) -> TemperatureEstimate:
    """Estimate a temperature from one observation record and calibration."""

    temperature, status = estimate_temperature_arrays(
        record.detection_model,
        np.array([record.counts_stokes]),
        np.array([record.counts_anti_stokes]),
        record.n_pulses,
        record.z_m,
        calibration,
        background_window_counts_stokes=np.array([record.background_window_counts_stokes]),
        background_window_counts_anti_stokes=np.array(
            [record.background_window_counts_anti_stokes]
        ),
        background_exposure_ratio=record.background_exposure_ratio,
    )
    code = _STATUS_ORDER[int(status[0])]
    value = float(temperature[0]) if code is EstimateStatus.OK else None
    return TemperatureEstimate(record=record, status=code, temperature_k=value)


# ---------------------------------------------------------------------------
# First-order statistical uncertainty approximations (B1-B4)
# ---------------------------------------------------------------------------


def _prefactor(temperature_k: float, gamma_k: float) -> float:
    return temperature_k * temperature_k / gamma_k


def sigma_t_b1(n_stokes: float, n_anti_stokes: float, temperature_k: float, gamma_k: float) -> float:
    """B1: (T^2/gamma) * sqrt(1/N_aS + 1/N_S)."""

    return sigma_t_b3(n_stokes, n_anti_stokes, temperature_k, gamma_k)


def sigma_t_b2(
    n_stokes: float,
    n_anti_stokes: float,
    temperature_k: float,
    gamma_k: float,
    background_stokes: float = 0.0,
    background_anti_stokes: float = 0.0,
    background_exposure_ratio: float = 1.0,
) -> float:
    """B2: V_j = N_j + B_j * (1 + 1/m) in place of N_j in the numerator."""

    return sigma_t_b3(
        n_stokes,
        n_anti_stokes,
        temperature_k,
        gamma_k,
        background_stokes=background_stokes,
        background_anti_stokes=background_anti_stokes,
        background_exposure_ratio=background_exposure_ratio,
    )


def sigma_t_b3(
    n_stokes: float,
    n_anti_stokes: float,
    temperature_k: float,
    gamma_k: float,
    background_stokes: float = 0.0,
    background_anti_stokes: float = 0.0,
    background_exposure_ratio: float = 1.0,
    sigma_k: float = 0.0,
) -> float:
    """B3: B2 with an independent additive calibration term sigma_K^2.

    Differential attenuation and gamma are held fixed and known.
    """

    if n_stokes <= 0.0 or n_anti_stokes <= 0.0:
        raise SenseError("expected signal counts must be > 0.")
    if background_exposure_ratio <= 0.0:
        raise SenseError("background_exposure_ratio must be > 0.")
    inflation = 1.0 + 1.0 / background_exposure_ratio
    v_s = n_stokes + background_stokes * inflation
    v_a = n_anti_stokes + background_anti_stokes * inflation
    variance = v_s / n_stokes**2 + v_a / n_anti_stokes**2 + sigma_k**2
    return _prefactor(temperature_k, gamma_k) * math.sqrt(variance)


def sigma_t_b4_binary(
    mu_stokes: float,
    mu_anti_stokes: float,
    n_pulses: int,
    temperature_k: float,
    gamma_k: float,
    sigma_k: float = 0.0,
) -> float:
    """B4: binary-gate occupancy approximation.

    Var(mu_hat) ~= (exp(mu) - 1) / M for mu_hat = -ln(1 - p_hat).
    """

    if mu_stokes <= 0.0 or mu_anti_stokes <= 0.0 or n_pulses <= 0:
        raise SenseError("occupancies and n_pulses must be > 0.")
    term_s = math.expm1(mu_stokes) / (n_pulses * mu_stokes**2)
    term_a = math.expm1(mu_anti_stokes) / (n_pulses * mu_anti_stokes**2)
    return _prefactor(temperature_k, gamma_k) * math.sqrt(term_s + term_a + sigma_k**2)


# ---------------------------------------------------------------------------
# Simplified analog reference tiers (Thevenaz 2025 feasibility estimates)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AnalogTier:
    """A simplified analog reference, NOT a reconstruction of a commercial
    system: excess noise, responsivity, and shot noise are not modelled."""

    name: str
    noise_power_w: float = 25e-9
    gain: float = 1.0
    coding_gain: float = 1.0


ANALOG_PIN = AnalogTier("pin")
ANALOG_APD = AnalogTier("apd", gain=10.0)
#: Reported "about eleven-fold" for a 256-pulse sequence: sqrt(256 / 2).
ANALOG_APD_CODED_REPORTED = AnalogTier("apd_coded_reported", gain=10.0, coding_gain=math.sqrt(128.0))
#: The stated formula sqrt(N)/2 gives 8 for N = 256 (sensitivity case).
ANALOG_APD_CODED_FORMULA = AnalogTier("apd_coded_formula", gain=10.0, coding_gain=8.0)


def analog_optical_snr(power_w: float, tier: AnalogTier, n_averages: int) -> float:
    """Optical amplitude signal-to-noise ratio after ``n_averages`` averages."""

    return power_w / tier.noise_power_w * tier.gain * tier.coding_gain * math.sqrt(n_averages)


def sigma_t_analog_linearized(
    power_anti_stokes_w: float,
    power_stokes_w: float,
    tier: AnalogTier,
    n_averages: int,
    temperature_k: float,
    gamma_k: float,
) -> float:
    """LINEARIZED analog temperature uncertainty.

    At low signal-to-noise this is not an estimator RMSE; the supported
    conclusion there is "target not met".
    """

    snr_a = analog_optical_snr(power_anti_stokes_w, tier, n_averages)
    snr_s = analog_optical_snr(power_stokes_w, tier, n_averages)
    return _prefactor(temperature_k, gamma_k) * math.sqrt(1.0 / snr_a**2 + 1.0 / snr_s**2)


# ---------------------------------------------------------------------------
# Measurement stage: simulation of observation records
# ---------------------------------------------------------------------------


def child_rng(run_seed: int, purpose: str, index: int | None = None) -> np.random.Generator:
    """Order-independent child stream, one per ``(purpose, index)``.

    Uses the same canonical-JSON + BLAKE2b derivation as the link pipeline's
    stream rule, with ``RUN_STREAM_ID`` in the effect-id position.
    """

    payload = json.dumps(
        [run_seed, RUN_STREAM_ID, purpose, index],
        ensure_ascii=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.blake2b(payload, digest_size=16).digest()
    return np.random.default_rng(int.from_bytes(digest, "big"))


def _read_only(arrays: dict[str, np.ndarray]) -> dict[str, np.ndarray]:
    """Simulated observation arrays are immutable once drawn."""

    for array in arrays.values():
        array.flags.writeable = False
    return arrays


def observation_digest(observations: dict[str, np.ndarray]) -> str:
    """SHA-256 over the observation arrays (name, then little-endian int64
    values, in sorted name order).  Binds an emitted statistic to the exact
    simulated observations without storing them.  Sampled values can differ
    between NumPy versions, so a digest verifies replay only in the recorded
    execution environment."""

    digest = hashlib.sha256()
    for name in sorted(observations):
        digest.update(name.encode("utf-8"))
        digest.update(np.ascontiguousarray(observations[name], dtype="<i8").tobytes())
    return digest.hexdigest()


def simulate_linear_counts(
    rng: np.random.Generator,
    n_stokes: float,
    n_anti_stokes: float,
    size: int,
    background_stokes: float = 0.0,
    background_anti_stokes: float = 0.0,
    background_exposure_ratio: float = 1.0,
) -> dict[str, np.ndarray]:
    """Draw idealized Poisson signal-window and background-window counts."""

    m = background_exposure_ratio
    return _read_only(
        {
            "counts_stokes": rng.poisson(n_stokes + background_stokes, size),
            "counts_anti_stokes": rng.poisson(n_anti_stokes + background_anti_stokes, size),
            "background_window_counts_stokes": rng.poisson(background_stokes * m, size),
            "background_window_counts_anti_stokes": rng.poisson(
                background_anti_stokes * m, size
            ),
        }
    )


def simulate_binary_clicks(
    rng: np.random.Generator,
    mu_stokes: float,
    mu_anti_stokes: float,
    n_pulses: int,
    size: int,
) -> dict[str, np.ndarray]:
    """Draw click totals over ``n_pulses`` independent binary gates."""

    return _read_only(
        {
            "counts_stokes": rng.binomial(n_pulses, click_probability(mu_stokes), size),
            "counts_anti_stokes": rng.binomial(
                n_pulses, click_probability(mu_anti_stokes), size
            ),
        }
    )


# ---------------------------------------------------------------------------
# Evaluation harness (may use the generating temperature; never inference)
# ---------------------------------------------------------------------------


def summarize_estimates(
    temperature_k: np.ndarray, status_index: np.ndarray, generating_temperature_k: float
) -> dict[str, Any]:
    """Harness-only summary against the evaluation-only generating temperature.

    Bias, standard deviation, RMSE, and quantiles are CONDITIONAL on a
    supported estimate.  Invalid estimates count against availability.
    """

    total = int(status_index.size)
    valid = status_index == 0
    n_valid = int(valid.sum())
    reasons = {
        code.value: int((status_index == i).sum())
        for i, code in enumerate(_STATUS_ORDER)
        if code is not EstimateStatus.OK
    }
    summary: dict[str, Any] = {
        "n_attempted": total,
        "n_valid": n_valid,
        "availability": n_valid / total if total else float("nan"),
        "invalid_estimate_rate": 1.0 - n_valid / total if total else float("nan"),
        "invalid_reasons": reasons,
    }
    if n_valid == 0:
        summary.update(
            {"bias_k": None, "std_k": None, "rmse_k": None, "error_quantiles_k": None}
        )
        return summary
    error = temperature_k[valid] - generating_temperature_k
    bias = float(error.mean())
    std = float(error.std())
    q05, q50, q95 = (float(q) for q in np.quantile(error, [0.05, 0.5, 0.95]))
    summary.update(
        {
            "bias_k": bias,
            "std_k": std,
            "rmse_k": float(math.sqrt(bias * bias + std * std)),
            "error_quantiles_k": {"q05": q05, "q50": q50, "q95": q95},
        }
    )
    return summary


# ---------------------------------------------------------------------------
# Comparative regions (outcome-neutral; never extrapolated beyond the domain)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ComparativeRegion:
    """A maximal run of evaluated samples that meet the target.

    ``start_crossing``/``end_crossing`` are interpolated boundaries between an
    in-region sample and its out-of-region neighbour; ``None`` at a domain
    edge or next to a non-finite sample.
    """

    first_axis_value: float
    last_axis_value: float
    starts_at_domain_edge: bool
    ends_at_domain_edge: bool
    start_crossing: CrossingBracket | None
    end_crossing: CrossingBracket | None


def comparative_regions(
    axis_values: Sequence[float], metric_values: Sequence[float], target: float
) -> tuple[ComparativeRegion, ...]:
    """Regions of the evaluated domain where ``metric <= target``.

    Non-finite metric values never meet the target.  Boundaries are reported
    only between evaluated samples.
    """

    if len(axis_values) != len(metric_values) or not axis_values:
        raise SenseError("axis and metric must be non-empty and the same length.")
    if any(b <= a for a, b in zip(axis_values, axis_values[1:])):
        raise SenseError("axis values must be strictly increasing.")
    meets = [math.isfinite(v) and v <= target for v in metric_values]

    def crossing(i_out: int, i_in: int) -> CrossingBracket | None:
        lo, hi = sorted((i_out, i_in))
        if not (math.isfinite(metric_values[lo]) and math.isfinite(metric_values[hi])):
            return None
        return linear_crossing(
            axis_values[lo], metric_values[lo], axis_values[hi], metric_values[hi], threshold=target
        )

    regions: list[ComparativeRegion] = []
    i, n = 0, len(meets)
    while i < n:
        if not meets[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and meets[j + 1]:
            j += 1
        regions.append(
            ComparativeRegion(
                first_axis_value=axis_values[i],
                last_axis_value=axis_values[j],
                starts_at_domain_edge=i == 0,
                ends_at_domain_edge=j == n - 1,
                start_crossing=None if i == 0 else crossing(i - 1, i),
                end_crossing=None if j == n - 1 else crossing(j + 1, j),
            )
        )
        i = j + 1
    return tuple(regions)


def classify_regions(regions: Sequence[ComparativeRegion]) -> str:
    """One of ``absent``, ``bounded``, ``touches_domain_edge``, ``discontinuous``."""

    if not regions:
        return "absent"
    if len(regions) > 1:
        return "discontinuous"
    only = regions[0]
    if only.starts_at_domain_edge or only.ends_at_domain_edge:
        return "touches_domain_edge"
    return "bounded"


# ---------------------------------------------------------------------------
# Benchmark artifact (existing artifact contract; no change to qkd.benchmark)
# ---------------------------------------------------------------------------


def build_sense1a_artifact(
    *,
    curve_name: str,
    range_km: Sequence[float],
    sigma_t_k: Sequence[float],
    parameters: dict[str, float | int | str | bool],
    assumptions: Sequence[str],
    provenance_class: str,
) -> dict[str, Any]:
    """One uncertainty-against-range curve as a validated benchmark artifact.

    Non-finite metric values are omitted from the artifact and named in the
    assumptions, since the contract carries numeric metric values only.
    """

    if len(range_km) != len(sigma_t_k):
        raise SenseError("range_km and sigma_t_k must be the same length.")
    configurations = []
    omitted = []
    for z, value in zip(range_km, sigma_t_k, strict=True):
        if not math.isfinite(value):
            omitted.append(z)
            continue
        configurations.append(
            BenchmarkConfiguration(
                name=f"{curve_name}@{z:g}km",
                parameters={**parameters, "provenance_class": provenance_class},
                axis_value=float(z),
                metric_value=float(value),
            )
        )
    notes = list(assumptions)
    if omitted:
        notes.append(
            "No supported value at range(s) [km]: " + ", ".join(f"{z:g}" for z in omitted) + "."
        )
    return build_benchmark_artifact(
        axis_name="range",
        axis_units="km",
        metric_name=f"temperature_uncertainty[{curve_name}]",
        metric_units="K",
        metric_direction="lower_is_better",
        configurations=configurations,
        assumptions=notes,
    )


# ---------------------------------------------------------------------------
# Parameter registry (value, unit, source, status) for every model input
# ---------------------------------------------------------------------------

PARAMETER_REGISTRY: tuple[dict[str, str], ...] = (
    {"name": "temperature relation", "value": "T = gamma / [ln(P_S/P_aS) + C - delta_alpha z]",
     "unit": "K", "source": "Hausner et al. 2011, Eq. 1", "status": "SOURCED"},
    {"name": "k_ref (anti-Stokes backscatter factor)", "value": "0.0075", "unit": "W/J",
     "source": "Thevenaz 2025 citing Bolognini and Hartog 2013", "status": "SOURCED_SECONDARY"},
    {"name": "T_ref for k_ref", "value": "300", "unit": "K",
     "source": "not stated in source", "status": "ASSUMED"},
    {"name": "phonon occupation n(T)", "value": "1/(exp(gamma/T) - 1)", "unit": "1",
     "source": "Dyer et al. 2012, Eq. 2", "status": "SOURCED"},
    {"name": "Stokes backscatter factor", "value": "k_ref (lambda_aS/lambda_S)^4 (n+1)/n_ref",
     "unit": "W/J", "source": "textbook power ratio", "status": "DERIVED"},
    {"name": "channel wavelengths", "value": "1550 / 1451 / 1663", "unit": "nm",
     "source": "declared configuration; ideal filters", "status": "ASSUMED"},
    {"name": "gamma", "value": "h * shift / k_B (about 633)", "unit": "K",
     "source": "from channel wavelengths", "status": "DERIVED"},
    {"name": "probe pulse", "value": "1 W peak, 10 ns", "unit": "W, s",
     "source": "Thevenaz 2025", "status": "SOURCED"},
    {"name": "round-trip attenuation", "value": "0.6", "unit": "dB/km",
     "source": "inferred from published 75 pW and 0.075 pW at 50 km", "status": "INFERRED"},
    {"name": "group index", "value": "1.468", "unit": "1",
     "source": "declared", "status": "ASSUMED"},
    {"name": "analog noise power", "value": "25e-9 over 70 MHz", "unit": "W",
     "source": "Thevenaz 2025", "status": "SOURCED"},
    {"name": "avalanche gain", "value": "10", "unit": "1",
     "source": "Thevenaz 2025", "status": "SOURCED"},
    {"name": "coding gain (operational)", "value": "sqrt(128), about 11.3", "unit": "1",
     "source": "Thevenaz 2025 reported value for 256 pulses", "status": "SOURCED"},
    {"name": "coding gain (sensitivity)", "value": "8", "unit": "1",
     "source": "Thevenaz 2025 stated formula sqrt(N)/2", "status": "SOURCED"},
    {"name": "reconciliation criterion", "value": "optical ratio sqrt(10), anti-Stokes only",
     "unit": "1", "source": "interpretation of the published 10 dB", "status": "ASSUMED"},
    {"name": "detector set R efficiency", "value": "0.10", "unit": "1",
     "source": "Thevenaz 2025", "status": "SOURCED"},
    {"name": "detector set N", "value": "0.90 efficiency, 20 ps jitter, 1 cps dark",
     "unit": "1, s, 1/s", "source": "project time-bin review digest", "status": "SOURCED_SECONDARY"},
    {"name": "differential attenuation", "value": "0 in the reconciliation case",
     "unit": "1/m", "source": "declared; wavelength-resolved values unsourced",
     "status": "ASSUMED"},
    {"name": "gate width", "value": "10e-9", "unit": "s",
     "source": "declared; equal to the pulse width", "status": "ASSUMED"},
    {"name": "repetition rate (fixed)", "value": "1000", "unit": "Hz",
     "source": "Thevenaz 2025", "status": "SOURCED"},
    {"name": "integration time", "value": "60 primary, 600 secondary", "unit": "s",
     "source": "Thevenaz 2025 (60 s); declared (600 s)", "status": "SOURCED"},
    {"name": "recovery margin", "value": "50e-9", "unit": "s",
     "source": "declared; illustrative", "status": "ASSUMED"},
    {"name": "profile fibre length", "value": "50", "unit": "km",
     "source": "declared; equal to the range-grid maximum", "status": "ASSUMED"},
    {"name": "background exposure ratio", "value": "10", "unit": "1",
     "source": "declared", "status": "ASSUMED"},
    {"name": "minimum interior-record probability (binary curve)", "value": "0.99", "unit": "1",
     "source": "declared reporting rule; introduced after the first evaluation run, so it "
               "is not part of the original evaluation specification; retained by PI "
               "decision of 2026-12-07", "status": "ASSUMED"},
    {"name": "calibration uncertainty sigma_K", "value": "0, 0.005, 0.01 (hypothetical)",
     "unit": "1", "source": "declared sensitivity cases; analytic only, not simulated",
     "status": "ASSUMED"},
    {"name": "nominal spatial resolution", "value": "c * pulse_width / (2 * group_index), about 1.02",
     "unit": "m", "source": "from pulse width and group index; the combined pulse, gate, and "
                            "timing response is not modelled", "status": "DERIVED"},
    {"name": "counting reconciliation criterion", "value": "10 expected anti-Stokes counts",
     "unit": "1", "source": "reading of Thevenaz 2025", "status": "ASSUMED"},
    {"name": "physical constants", "value": "h, c, k_B (SI 2019 exact values)", "unit": "SI",
     "source": "SI definition", "status": "SOURCED"},
)


# ---------------------------------------------------------------------------
# Evaluation driver (harness).  The specification is frozen before evaluation.
# ---------------------------------------------------------------------------

RATE_MODES = ("fixed_rate", "profile_length_limited", "endpoint_length_limited")
ANALOG_TIERS = (ANALOG_PIN, ANALOG_APD, ANALOG_APD_CODED_REPORTED, ANALOG_APD_CODED_FORMULA)
COUNTING_CURVES = ("a1_linear", "a2_binary")
RECONCILIATION_MIN_COUNTS = 10.0


@dataclass(frozen=True)
class EvaluationSpec:
    """Frozen evaluation specification.  Each evaluation run is assessed under
    the criteria declared for it, and those criteria are fixed before that run
    begins.  A criterion added after an earlier run is a documented amendment
    with its own chronology; it is not part of the specification under which
    the earlier run was made.

    Rate modes distinguish total interrogated fibre length ``L`` from the
    measurement position ``z``:
      * ``fixed_rate``              -- ``fixed_rate_hz`` at every position;
      * ``profile_length_limited``  -- one distributed profile of a fibre of
        length ``profile_fibre_length_km``; one rate for every position;
      * ``endpoint_length_limited`` -- a variable-length feasibility study in
        which the fibre ends at the evaluated position (``L = z``, ``z > 0``).
    Launched optical energy differs between modes and is reported per point.

    ``min_interior_record_probability`` is a reporting rule: the smallest
    analytical probability of an interior binary record (click fractions
    strictly inside (0, 1) in both channels) at which the binary-gate
    approximation is reported as a curve value.  It is an ordinary
    estimator-domain diagnostic.  The formal value, the empirical estimate
    availability, and the reason codes are always exported separately.  It was
    introduced after the first evaluation run and is not part of the original
    evaluation specification; the parameter registry records its chronology.
    """

    range_km: tuple[float, ...] = (0.0, 0.5, 1.0, 2.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 40.0, 50.0)
    temperatures_k: tuple[float, ...] = (300.0, 280.0, 350.0)
    integration_times_s: tuple[float, ...] = (60.0, 600.0)
    sigma_k_cases: tuple[float, ...] = (0.0, 0.005, 0.01)
    target_k: float = 1.0
    fixed_rate_hz: float = 1000.0
    profile_fibre_length_km: float = 50.0
    recovery_margin_s: float = 50e-9
    group_index: float = GROUP_INDEX_ASSUMED
    background_exposure_ratio: float = 10.0
    min_interior_record_probability: float = 0.99
    monte_carlo_draws: int = 200_000
    run_seed: int = 20261210
    spread_band: tuple[float, float] = (0.97, 1.03)
    min_expected_for_spread_test: float = 1000.0

    @property
    def primary_temperature_k(self) -> float:
        return self.temperatures_k[0]

    @property
    def primary_integration_time_s(self) -> float:
        return self.integration_times_s[0]


@dataclass(frozen=True)
class EvaluationInputs:
    """Every physical input of an evaluation, as actually used."""

    channels: RamanChannels
    fibre: FibreAttenuation
    scattering: ScatteringReference
    detectors: tuple[CountingDetector, ...]
    peak_power_w: float = 1.0
    pulse_width_s: float = 10e-9
    gate_width_s: float = 10e-9

    @classmethod
    def default(cls) -> EvaluationInputs:
        return cls(
            RamanChannels(),
            FibreAttenuation.reconciliation(),
            ScatteringReference(),
            (DETECTOR_SET_R, DETECTOR_SET_N),
        )

    def probe(self, repetition_rate_hz: float, integration_time_s: float) -> ProbeConfig:
        return ProbeConfig(
            self.peak_power_w,
            self.pulse_width_s,
            self.gate_width_s,
            repetition_rate_hz,
            integration_time_s,
        )

    def detector(self, name: str) -> CountingDetector:
        matches = [d for d in self.detectors if d.name == name]
        if len(matches) != 1:
            raise SenseError(f"detector name {name!r} must identify exactly one detector.")
        return matches[0]

    def as_record(self) -> dict[str, Any]:
        return {
            "channels": dataclasses.asdict(self.channels),
            "fibre": dataclasses.asdict(self.fibre),
            "scattering": dataclasses.asdict(self.scattering),
            "detectors": [dataclasses.asdict(d) for d in self.detectors],
            "peak_power_w": self.peak_power_w,
            "pulse_width_s": self.pulse_width_s,
            "gate_width_s": self.gate_width_s,
            "analog_tiers": [dataclasses.asdict(t) for t in ANALOG_TIERS],
            "reconciliation_optical_snr": RECONCILIATION_OPTICAL_SNR,
            "reconciliation_min_counts": RECONCILIATION_MIN_COUNTS,
            "constants": {
                "planck_j_s": PLANCK_J_S,
                "light_speed_m_s": LIGHT_SPEED_M_S,
                "boltzmann_j_k": BOLTZMANN_J_K,
            },
        }

    @classmethod
    def from_record(cls, record: dict[str, Any]) -> EvaluationInputs:
        """Rebuild the inputs from an emitted record.  Model-defining values
        that live in this module (analog tiers, reconciliation thresholds,
        physical constants) are verified against the record; a mismatch is an
        error, never a silent substitution."""

        installed = cls.default().as_record()
        for key in ("analog_tiers", "reconciliation_optical_snr", "reconciliation_min_counts",
                    "constants"):
            if record.get(key) != installed[key]:
                raise SenseError(
                    f"recorded {key} does not match the installed implementation; "
                    "the record cannot be regenerated with this module."
                )
        return cls(
            RamanChannels(**record["channels"]),
            FibreAttenuation(**record["fibre"]),
            ScatteringReference(**record["scattering"]),
            tuple(CountingDetector(**d) for d in record["detectors"]),
            record["peak_power_w"],
            record["pulse_width_s"],
            record["gate_width_s"],
        )


def spec_as_record(spec: EvaluationSpec) -> dict[str, Any]:
    return {
        k: list(v) if isinstance(v, tuple) else v for k, v in dataclasses.asdict(spec).items()
    }


def spec_from_record(record: dict[str, Any]) -> EvaluationSpec:
    return EvaluationSpec(
        **{k: tuple(v) if isinstance(v, list) else v for k, v in record.items()}
    )


def repetition_rate_for(mode: str, z_km: float, spec: EvaluationSpec) -> float | None:
    """Repetition rate for a rate mode, or ``None`` where the mode is undefined."""

    if mode == "fixed_rate":
        return spec.fixed_rate_hz
    if mode == "profile_length_limited":
        return length_limited_repetition_rate_hz(
            spec.profile_fibre_length_km * 1e3, spec.recovery_margin_s, spec.group_index
        )
    if mode == "endpoint_length_limited":
        if z_km <= 0.0:
            return None  # a fibre that ends at z = 0 has no length
        return length_limited_repetition_rate_hz(
            z_km * 1e3, spec.recovery_margin_s, spec.group_index
        )
    raise SenseError(f"unknown rate mode {mode!r}; expected one of {RATE_MODES}.")


def binary_interior_record_probability(mu_stokes: float, mu_anti_stokes: float, n_pulses: int) -> float:
    """Probability that a binary-gate record is INTERIOR in both channels:
    neither channel gives all-zero or all-click counts.  Independent gates.

    This is not the probability of a supported temperature estimate, which
    also needs a positive log-ratio denominator, and it says nothing about
    whether an estimate is accurate.  Empirical estimate availability and
    reason codes are reported separately by the Monte Carlo evaluation.
    """

    def interior(mu: float) -> float:
        if mu <= 0.0:
            return 0.0
        not_all_clicks = -math.expm1(n_pulses * math.log1p(-math.exp(-mu)))
        return max(0.0, not_all_clicks - math.exp(-mu * n_pulses))

    return interior(mu_stokes) * interior(mu_anti_stokes)


def _stream_purpose(model: str, mode: str, detector: str, t: float, t_int: float, z_km: float) -> str:
    """Stream key on the physical point, so that inserting or reordering grid
    ranges does not change the stream of an existing point."""

    return f"{model}|{mode}|{detector}|T{t:.6f}K|t{t_int:.6f}s|z{z_km:.6f}km"


def analytic_point(
    spec: EvaluationSpec,
    inputs: EvaluationInputs,
    *,
    z_km: float,
    temperature_k: float,
    integration_time_s: float,
    rate_mode: str,
    detector_name: str,
) -> dict[str, Any]:
    """Every analytic quantity at one evaluation point.  Harness function."""

    detector = inputs.detector(detector_name)
    rate = repetition_rate_for(rate_mode, z_km, spec)
    base: dict[str, Any] = {
        "z_km": z_km,
        "temperature_k": temperature_k,
        "integration_time_s": integration_time_s,
        "rate_mode": rate_mode,
        "detector_set": detector.name,
    }
    if rate is None:
        base["defined"] = False
        return base
    probe = inputs.probe(rate, integration_time_s)
    channels, fibre, scattering = inputs.channels, inputs.fibre, inputs.scattering
    n_pulses = probe.n_pulses
    gamma = channels.gamma_k
    z_m = z_km * 1e3
    p_as, p_s = received_powers(z_m, temperature_k, channels, fibre, probe, scattering)
    mu_as, mu_s = detectable_photons_per_gate(
        z_m, temperature_k, channels, fibre, probe, scattering, detector
    )
    noise_as = noise_mean_per_gate(detector, probe, detector.efficiency_anti_stokes) * n_pulses
    noise_s = noise_mean_per_gate(detector, probe, detector.efficiency_stokes) * n_pulses
    n_as, n_s = mu_as * n_pulses, mu_s * n_pulses
    m = spec.background_exposure_ratio
    support = binary_interior_record_probability(mu_s, mu_as, n_pulses)
    supported = support >= spec.min_interior_record_probability

    a1 = {
        f"{sk:g}": sigma_t_b3(n_s, n_as, temperature_k, gamma, noise_s, noise_as, m, sk)
        for sk in spec.sigma_k_cases
    }
    a2_formal = {
        f"{sk:g}": sigma_t_b4_binary(mu_s, mu_as, n_pulses, temperature_k, gamma, sk)
        for sk in spec.sigma_k_cases
    }
    analog = {
        tier.name: sigma_t_analog_linearized(p_as, p_s, tier, n_pulses, temperature_k, gamma)
        for tier in ANALOG_TIERS
    }
    snr = {tier.name: analog_optical_snr(p_as, tier, n_pulses) for tier in ANALOG_TIERS}
    base.update(
        {
            "defined": True,
            "repetition_rate_hz": rate,
            "n_pulses": n_pulses,
            "launched_energy_j": probe.launched_energy_j,
            "mu_anti_stokes": mu_as,
            "mu_stokes": mu_s,
            "expected_counts_anti_stokes": n_as,
            "expected_counts_stokes": n_s,
            "noise_counts_anti_stokes": noise_as,
            "noise_counts_stokes": noise_s,
            "click_probability_anti_stokes": click_probability(mu_as),
            "click_probability_stokes": click_probability(mu_s),
            "sigma_t_a1_linear_k": a1,
            # formal first-order value, exported whether or not an estimate is supported
            "sigma_t_a2_binary_formal_k": a2_formal,
            "a2_interior_record_probability": support,
            "a2_curve_reported": supported,
            # reported curve value: None where the interior-record reporting rule is not met
            "sigma_t_a2_binary_k": {k: (v if supported else None) for k, v in a2_formal.items()},
            "sigma_t_analog_linearized_k": analog,
            "analog_optical_snr_anti_stokes": snr,
            "reconciliation": {
                **{f"analog_{name}": bool(v >= RECONCILIATION_OPTICAL_SNR) for name, v in snr.items()},
                "counting": bool(n_as >= RECONCILIATION_MIN_COUNTS),
            },
        }
    )
    return base


def _spread_check(std: float | None, predicted: float, testable: bool, spec: EvaluationSpec) -> dict[str, Any]:
    if std is None or not math.isfinite(predicted) or predicted <= 0.0:
        return {"ratio": None, "tested": False, "passed": None}
    ratio = std / predicted
    if not testable:
        return {"ratio": ratio, "tested": False, "passed": None}
    return {
        "ratio": ratio,
        "tested": True,
        "passed": bool(spec.spread_band[0] <= ratio <= spec.spread_band[1]),
    }


def simulate_point(
    spec: EvaluationSpec, inputs: EvaluationInputs, point: dict[str, Any], model: str
) -> dict[str, Any]:
    """Regenerate the simulated observation arrays and the inference output of
    one evaluated point.  Used by the evaluation and by replay, so that any
    individual exclusion can be traced from the emitted record."""

    if model not in COUNTING_CURVES:
        raise SenseError(f"model must be one of {COUNTING_CURVES}.")
    detector = inputs.detector(point["detector_set"])
    probe = inputs.probe(point["repetition_rate_hz"], point["integration_time_s"])
    calibration = inference_calibration(inputs.channels, inputs.fibre, detector, probe)
    purpose = _stream_purpose(
        model,
        point["rate_mode"],
        detector.name,
        point["temperature_k"],
        point["integration_time_s"],
        point["z_km"],
    )
    rng = child_rng(spec.run_seed, purpose, 0)
    z_m = point["z_km"] * 1e3
    n_pulses = point["n_pulses"]
    if model == "a1_linear":
        m = spec.background_exposure_ratio
        draws = simulate_linear_counts(
            rng,
            point["expected_counts_stokes"],
            point["expected_counts_anti_stokes"],
            spec.monte_carlo_draws,
            point["noise_counts_stokes"],
            point["noise_counts_anti_stokes"],
            m,
        )
        temps, status = estimate_temperature_arrays(
            DetectionModel.LINEAR_POISSON,
            draws["counts_stokes"],
            draws["counts_anti_stokes"],
            n_pulses,
            z_m,
            calibration,
            draws["background_window_counts_stokes"],
            draws["background_window_counts_anti_stokes"],
            m,
        )
    else:
        draws = simulate_binary_clicks(
            rng, point["mu_stokes"], point["mu_anti_stokes"], n_pulses, spec.monte_carlo_draws
        )
        temps, status = estimate_temperature_arrays(
            DetectionModel.BINARY_GATE,
            draws["counts_stokes"],
            draws["counts_anti_stokes"],
            n_pulses,
            z_m,
            calibration,
        )
    temps.flags.writeable = False
    status.flags.writeable = False
    return {
        "stream": {"run_seed": spec.run_seed, "purpose": purpose, "index": 0,
                   "draws": spec.monte_carlo_draws},
        "observation_digest": observation_digest(draws),
        "observations": draws,
        "temperature_k": temps,
        "status_index": status,
    }


def _monte_carlo_stats(spec: EvaluationSpec, inputs: EvaluationInputs, point: dict[str, Any]) -> dict[str, Any]:
    floor = spec.min_expected_for_spread_test
    out: dict[str, Any] = {}
    for model in COUNTING_CURVES:
        sim = simulate_point(spec, inputs, point, model)
        stats = summarize_estimates(sim["temperature_k"], sim["status_index"], point["temperature_k"])
        if model == "a1_linear":
            predicted = point["sigma_t_a1_linear_k"]["0"]
            testable = min(point["expected_counts_stokes"], point["expected_counts_anti_stokes"]) >= floor
        else:
            predicted = point["sigma_t_a2_binary_formal_k"]["0"]
            expected = []
            for key in ("click_probability_stokes", "click_probability_anti_stokes"):
                p = point[key]
                expected.extend([point["n_pulses"] * p, point["n_pulses"] * (1.0 - p)])
            testable = min(expected) >= floor
        stats["spread_check"] = _spread_check(stats["std_k"], predicted, testable, spec)
        stats["rmse_over_formal"] = (
            None if stats["rmse_k"] is None or not math.isfinite(predicted) or predicted <= 0.0
            else stats["rmse_k"] / predicted
        )
        stats["replay"] = sim["stream"]
        stats["observation_digest"] = sim["observation_digest"]
        out[model] = stats
    return out


def _region_summary(axis: Sequence[float], values: Sequence[float | None], target: float) -> dict[str, Any]:
    numeric = [float("nan") if v is None else float(v) for v in values]
    regions = comparative_regions(axis, numeric, target)

    def crossing(c: CrossingBracket | None) -> float | None:
        return None if c is None else c.crossing_axis_value

    def bracket(c: CrossingBracket | None) -> list[float] | None:
        # the evaluated samples that bracket the boundary; the interpolated
        # value between them is approximate
        return None if c is None else [c.lower_axis_value, c.upper_axis_value]

    def limit(at_edge: bool, c: CrossingBracket | None) -> str:
        # a region can end at the domain edge, at an interpolated crossing, or
        # next to a point with no supported value (no boundary is inferred there)
        if at_edge:
            return "domain_edge"
        return "unsupported_neighbour" if c is None else "crossing"

    return {
        "classification": classify_regions(regions),
        "unsupported_km": [z for z, v in zip(axis, numeric, strict=True) if not math.isfinite(v)],
        "regions": [
            {
                "first_km": r.first_axis_value,
                "last_km": r.last_axis_value,
                "starts_at_domain_edge": r.starts_at_domain_edge,
                "ends_at_domain_edge": r.ends_at_domain_edge,
                "start_crossing_km": crossing(r.start_crossing),
                "end_crossing_km": crossing(r.end_crossing),
                "start_crossing_bracket_km": bracket(r.start_crossing),
                "end_crossing_bracket_km": bracket(r.end_crossing),
                "crossing_values_are": "linear interpolation between evaluated samples",
                "start_limited_by": limit(r.starts_at_domain_edge, r.start_crossing),
                "end_limited_by": limit(r.ends_at_domain_edge, r.end_crossing),
            }
            for r in regions
        ],
    }


def _curve_values(points: Sequence[dict[str, Any]], curve: str) -> list[float | None]:
    if curve == "a1_linear":
        return [p["sigma_t_a1_linear_k"]["0"] for p in points]
    if curve == "a2_binary":
        return [p["sigma_t_a2_binary_k"]["0"] for p in points]
    if curve.startswith("analog_"):
        return [p["sigma_t_analog_linearized_k"][curve[len("analog_"):]] for p in points]
    raise SenseError(f"unknown curve {curve!r}.")


ALL_CURVES = (*COUNTING_CURVES, *(f"analog_{t.name}" for t in ANALOG_TIERS))


def _operational_comparison(axis: Sequence[float], points: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Counting against each analog tier, as declared operational
    configurations.  Regions are where counting uncertainty is at or below
    the analog tier's, whether or not either meets the target."""

    out: dict[str, Any] = {}
    for counting in COUNTING_CURVES:
        c_values = _curve_values(points, counting)
        for tier in ANALOG_TIERS:
            a_values = _curve_values(points, f"analog_{tier.name}")
            ratio = [
                None if c is None or not math.isfinite(c) or not math.isfinite(a) or a <= 0.0 else c / a
                for c, a in zip(c_values, a_values, strict=True)
            ]
            out[f"{counting}_vs_analog_{tier.name}"] = {
                "counting_over_analog": ratio,
                "counting_at_or_below_analog": _region_summary(axis, ratio, 1.0),
            }
    return out


def _reconciliation_ranges(
    spec: EvaluationSpec, inputs: EvaluationInputs, detector: CountingDetector, mode: str,
    temperature_k: float, integration_time_s: float,
) -> dict[str, Any]:
    """Closed-form ranges at the declared reading of the published criterion
    (optical ratio sqrt(10) on the anti-Stokes channel; 10 expected
    anti-Stokes counts for counting).  A model value for uniform attenuation,
    not a boundary inferred from the grid; flagged where it lies outside the
    evaluated range.  Defined for position-independent repetition rates."""

    rate = repetition_rate_for(mode, 1.0, spec) if mode != "endpoint_length_limited" else None
    if rate is None:
        return {"defined": False, "reason": "repetition rate depends on position in this mode"}
    probe = inputs.probe(rate, integration_time_s)
    a_rt = db_per_km_to_per_m(inputs.fibre.pump_db_per_km) + db_per_km_to_per_m(
        inputs.fibre.anti_stokes_db_per_km
    )
    if a_rt <= 0.0:
        return {"defined": False, "reason": "zero round-trip attenuation"}
    p0, _ = received_powers(0.0, temperature_k, inputs.channels, inputs.fibre, probe, inputs.scattering)
    mu0, _ = detectable_photons_per_gate(
        0.0, temperature_k, inputs.channels, inputs.fibre, probe, inputs.scattering, detector
    )
    grid_max = max(spec.range_km)

    def entry(near_end_margin: float) -> dict[str, Any]:
        if near_end_margin <= 1.0:
            return {"met_at_near_end": False, "range_km": None, "beyond_evaluated_grid": None}
        value = math.log(near_end_margin) / a_rt / 1e3
        return {"met_at_near_end": True, "range_km": value, "beyond_evaluated_grid": value > grid_max}

    out: dict[str, Any] = {"defined": True, "repetition_rate_hz": rate, "n_pulses": probe.n_pulses}
    for tier in ANALOG_TIERS:
        out[f"analog_{tier.name}"] = entry(
            analog_optical_snr(p0, tier, probe.n_pulses) / RECONCILIATION_OPTICAL_SNR
        )
    out["counting"] = entry(mu0 * probe.n_pulses / RECONCILIATION_MIN_COUNTS)
    return out


def _curve_parameters(
    spec: EvaluationSpec, inputs: EvaluationInputs, detector: CountingDetector, *,
    curve: str, mode: str, temperature_k: float, integration_time_s: float,
) -> dict[str, float | int | str | bool]:
    """Flat scalar record of every input that determines one curve."""

    params: dict[str, float | int | str | bool] = {
        "curve": curve,
        "rate_mode": mode,
        "temperature_k": temperature_k,
        "integration_time_s": integration_time_s,
        "sigma_k": 0.0,
        "peak_power_w": inputs.peak_power_w,
        "pulse_width_s": inputs.pulse_width_s,
        "gate_width_s": inputs.gate_width_s,
    }
    for prefix, obj in (("channels", inputs.channels), ("fibre", inputs.fibre),
                        ("scattering", inputs.scattering), ("detector", detector)):
        for key, value in dataclasses.asdict(obj).items():
            params[f"{prefix}.{key}"] = value
    for key in ("fixed_rate_hz", "profile_fibre_length_km", "recovery_margin_s", "group_index",
                "background_exposure_ratio", "min_interior_record_probability"):
        params[f"spec.{key}"] = getattr(spec, key)
    for key, value in (("planck_j_s", PLANCK_J_S), ("light_speed_m_s", LIGHT_SPEED_M_S),
                       ("boltzmann_j_k", BOLTZMANN_J_K)):
        params[f"constants.{key}"] = value
    if curve.startswith("analog_"):
        tier = next(t for t in ANALOG_TIERS if f"analog_{t.name}" == curve)
        for key, value in dataclasses.asdict(tier).items():
            params[f"analog_tier.{key}"] = value
    return params


def regenerate_curve_from_artifact(artifact: dict[str, Any]) -> list[tuple[float, float]]:
    """Recompute ``(range_km, value)`` for every configuration of an emitted
    curve artifact, using only the parameters recorded in the artifact."""

    out = []
    for config in artifact["configurations"]:
        p = config["parameters"]

        def group(prefix: str, p: dict[str, Any] = p) -> dict[str, Any]:
            return {k.split(".", 1)[1]: v for k, v in p.items() if k.startswith(prefix + ".")}

        installed = {"planck_j_s": PLANCK_J_S, "light_speed_m_s": LIGHT_SPEED_M_S,
                     "boltzmann_j_k": BOLTZMANN_J_K}
        if group("constants") != installed:
            raise SenseError("recorded physical constants do not match the installed module.")
        detector = CountingDetector(**group("detector"))
        inputs = EvaluationInputs(
            RamanChannels(**group("channels")),
            FibreAttenuation(**group("fibre")),
            ScatteringReference(**group("scattering")),
            (detector,),
            p["peak_power_w"],
            p["pulse_width_s"],
            p["gate_width_s"],
        )
        spec = dataclasses.replace(EvaluationSpec(), sigma_k_cases=(p["sigma_k"],), **group("spec"))
        point = analytic_point(
            spec,
            inputs,
            z_km=config["axis_value"],
            temperature_k=p["temperature_k"],
            integration_time_s=p["integration_time_s"],
            rate_mode=p["rate_mode"],
            detector_name=detector.name,
        )
        if p["curve"].startswith("analog_"):
            # rebuilt from the recorded tier, not from this module's tier table
            probe = inputs.probe(point["repetition_rate_hz"], p["integration_time_s"])
            p_as, p_s = received_powers(
                config["axis_value"] * 1e3, p["temperature_k"], inputs.channels, inputs.fibre,
                probe, inputs.scattering,
            )
            value = sigma_t_analog_linearized(
                p_as, p_s, AnalogTier(**group("analog_tier")), point["n_pulses"],
                p["temperature_k"], inputs.channels.gamma_k,
            )
        else:
            value = _curve_values([point], p["curve"])[0]
        out.append((config["axis_value"], float("nan") if value is None else value))
    return out


def _curve_point_status(points: Sequence[dict[str, Any]], curve: str, spec: EvaluationSpec) -> list[dict[str, Any]]:
    """Companion record for each point of a curve: whether it is reported, and
    what numerical evidence stands behind it.  Formal uncertainty, conditional
    bias, RMSE, and availability stay separate quantities."""

    out = []
    for p in points:
        entry: dict[str, Any] = {"z_km": p["z_km"]}
        if curve not in COUNTING_CURVES:
            entry.update({"reported": True, "numerical_check": "analytic_only"})
            out.append(entry)
            continue
        formal = (p["sigma_t_a1_linear_k"] if curve == "a1_linear" else p["sigma_t_a2_binary_formal_k"])["0"]
        reported = True if curve == "a1_linear" else p["a2_curve_reported"]
        entry.update({"reported": reported, "formal_sigma_t_k": formal})
        if not reported:
            entry["not_reported_reason"] = "interior_record_rule"
        stats = p.get("monte_carlo", {}).get(curve)
        if stats is None:
            entry["numerical_check"] = "not_run"
        else:
            check = stats["spread_check"]
            entry["numerical_check"] = (
                "spread_check_not_applicable" if not check["tested"]
                else "spread_check_passed" if check["passed"] else "spread_check_failed"
            )
            ratio = stats["rmse_over_formal"]
            entry.update(
                {
                    "spread_ratio": check["ratio"],
                    "availability": stats["availability"],
                    "conditional_bias_k": stats["bias_k"],
                    "conditional_std_k": stats["std_k"],
                    "conditional_rmse_k": stats["rmse_k"],
                    "rmse_over_formal": ratio,
                    # the frozen spread band, applied to conditional RMSE
                    "formal_within_band_of_rmse": (
                        None if ratio is None
                        else bool(spec.spread_band[0] <= ratio <= spec.spread_band[1])
                    ),
                }
            )
        out.append(entry)
    return out


def execution_record() -> dict[str, Any]:
    """Identity of the implementation and environment that produced a result."""

    with open(__file__, "rb") as handle:
        source_digest = hashlib.sha256(handle.read()).hexdigest()
    return {
        "module": "qkd.sense1a_raman",
        "module_source_sha256": source_digest,
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "numpy": np.__version__,
        "machine": platform.machine(),
        "system": platform.system(),
    }


_CURVE_ASSUMPTIONS = {
    "a1_linear": "Idealized linear Poisson reference (B3 with sigma_K = 0); not achievable "
                 "performance where gate occupancy is not small.",
    "a2_binary": "Binary-gate approximation (B4): independent gates, negligible background, "
                 "known calibration, no recovery effects between gates; reported only where "
                 "the analytical probability of an interior binary record meets the "
                 "declared minimum.",
    "analog": "Simplified analog reference, linearized; excess noise, responsivity, and "
              "shot noise are not separately modelled.",
}


def run_evaluation(
    spec: EvaluationSpec | None = None,
    inputs: EvaluationInputs | None = None,
    *,
    monte_carlo: bool = True,
) -> dict[str, Any]:
    """Run the frozen evaluation.  Monte Carlo runs at every defined point."""

    spec = EvaluationSpec() if spec is None else spec
    inputs = EvaluationInputs.default() if inputs is None else inputs
    if len({d.name for d in inputs.detectors}) != len(inputs.detectors):
        raise SenseError("detector names must be unique.")
    if any(b <= a for a, b in itertools.pairwise(spec.range_km)):
        raise SenseError("range grid must be strictly increasing.")

    points: list[dict[str, Any]] = []
    for detector in inputs.detectors:
        for mode in RATE_MODES:
            for temperature in spec.temperatures_k:
                for integration in spec.integration_times_s:
                    for z_km in spec.range_km:
                        point = analytic_point(
                            spec,
                            inputs,
                            z_km=z_km,
                            temperature_k=temperature,
                            integration_time_s=integration,
                            rate_mode=mode,
                            detector_name=detector.name,
                        )
                        if monte_carlo and point["defined"]:
                            point["monte_carlo"] = _monte_carlo_stats(spec, inputs, point)
                        points.append(point)

    regions: dict[str, Any] = {}
    curve_status: dict[str, Any] = {}
    comparisons: dict[str, Any] = {}
    reconciliation: dict[str, Any] = {}
    artifacts: dict[str, Any] = {}
    artifacts_omitted: list[str] = []
    for detector in inputs.detectors:
        for mode in RATE_MODES:
            for temperature in spec.temperatures_k:
                for integration in spec.integration_times_s:
                    selected = [
                        p
                        for p in points
                        if p["detector_set"] == detector.name
                        and p["rate_mode"] == mode
                        and p["temperature_k"] == temperature
                        and p["integration_time_s"] == integration
                        and p["defined"]
                    ]
                    axis = [p["z_km"] for p in selected]
                    key = f"{detector.name}|{mode}|T{temperature:g}|t{integration:g}"
                    regions[key] = {
                        curve: _region_summary(axis, _curve_values(selected, curve), spec.target_k)
                        for curve in ALL_CURVES
                    }
                    for curve in ALL_CURVES:
                        curve_status[f"{key}|{curve}"] = _curve_point_status(selected, curve, spec)
                    comparisons[key] = _operational_comparison(axis, selected)
                    reconciliation[key] = _reconciliation_ranges(
                        spec, inputs, detector, mode, temperature, integration
                    )
                    for curve in ALL_CURVES:
                        values = _curve_values(selected, curve)
                        numeric = [float("nan") if v is None else float(v) for v in values]
                        if not any(math.isfinite(v) for v in numeric):
                            artifacts_omitted.append(f"{key}|{curve}")
                            continue
                        artifacts[f"{key}|{curve}"] = build_sense1a_artifact(
                            curve_name=curve,
                            range_km=axis,
                            sigma_t_k=numeric,
                            parameters=_curve_parameters(
                                spec, inputs, detector, curve=curve, mode=mode,
                                temperature_k=temperature, integration_time_s=integration,
                            ),
                            assumptions=[
                                _CURVE_ASSUMPTIONS["analog" if curve.startswith("analog_") else curve]
                            ],
                            provenance_class="ANALYTIC",
                        )

    defined = [p for p in points if p["defined"]]
    checks = [
        (p, model, p["monte_carlo"][model]["spread_check"])
        for p in defined
        if "monte_carlo" in p
        for model in COUNTING_CURVES
    ]
    failed = [
        {k: p[k] for k in ("detector_set", "rate_mode", "temperature_k", "integration_time_s", "z_km")}
        | {"model": model, "ratio": c["ratio"]}
        for p, model, c in checks
        if c["tested"] and not c["passed"]
    ]
    return {
        "stage": "SENSE-1a",
        "tiers": ["A1", "A2"],
        "spec": spec_as_record(spec),
        "inputs": inputs.as_record(),
        "execution": execution_record(),
        "nominal_spatial_resolution_m": nominal_spatial_resolution_m(
            inputs.pulse_width_s, spec.group_index
        ),
        "parameter_registry": list(PARAMETER_REGISTRY),
        "points": points,
        "regions_at_target": regions,
        "operational_comparison": comparisons,
        "reconciliation_criterion": reconciliation,
        "curve_point_status": curve_status,
        "artifacts": artifacts,
        "artifacts_omitted_no_supported_value": artifacts_omitted,
        "summary": {
            "points_total": len(points),
            "points_defined": len(defined),
            "points_with_monte_carlo": sum("monte_carlo" in p for p in defined),
            "spread_checks": {
                model: {
                    "evaluations": sum(m == model for _, m, _ in checks),
                    "tested": sum(c["tested"] for _, m, c in checks if m == model),
                    "passed": sum(bool(c["passed"]) for _, m, c in checks if m == model),
                    "not_applicable": sum(not c["tested"] for _, m, c in checks if m == model),
                }
                for model in COUNTING_CURVES
            },
            "spread_checks_failed": failed,
            "a2_points_not_reported": sum(not p["a2_curve_reported"] for p in defined),
        },
        "notes": [
            (
                "A1 values are an idealized linear Poisson reference, not achievable "
                "performance where occupancy is not small."
            ),
            (
                "A2 values assume independent binary gates, negligible background, known "
                "calibration, and no recovery effects between gates.  The formal value is "
                "exported at every point; the reported curve value is null where the "
                "analytical probability of an interior binary record is below the declared "
                "minimum.  Empirical estimate availability is a separate quantity."
            ),
            "Analog values are linearized approximations of a simplified reference.",
            (
                "Comparisons are between declared operational configurations.  The "
                "matched-resource comparison is omitted: launched_energy_j describes the "
                "probe pulse train and does not account for coded-sequence energy."
            ),
            "Region boundaries are not extrapolated beyond the evaluated grid.",
            (
                "Monte Carlo observation arrays are not stored; simulate_point regenerates "
                "them from the recorded stream key, and each statistic carries a digest of "
                "its observation arrays.  Digests verify replay only in the recorded "
                "execution environment, since sampled values can differ between NumPy "
                "versions."
            ),
            (
                "A spread check that was not applicable is not a pass.  See "
                "curve_point_status for the evidence behind each curve point."
            ),
            (
                "Monte Carlo uses fixed, known calibration.  Nonzero sigma_K cases are "
                "analytical sensitivity values; calibration variation is not simulated."
            ),
            (
                "Spatial resolution is nominal (pulse-based); the combined pulse, gate, and "
                "timing response is not modelled."
            ),
            "Interpolated crossing distances are approximate; the bracketing samples are given.",
        ],
    }


def regenerate_evaluation(result: dict[str, Any], *, monte_carlo: bool = True) -> dict[str, Any]:
    """Re-run an evaluation from nothing but its own emitted record.  The new
    result carries its own execution record; compare it with the recorded one
    to see whether the implementation or environment differs."""

    return run_evaluation(
        spec_from_record(result["spec"]),
        EvaluationInputs.from_record(result["inputs"]),
        monte_carlo=monte_carlo,
    )


def replay_point(result: dict[str, Any], point: dict[str, Any], model: str) -> dict[str, Any]:
    """Regenerate the simulated observations and inference output behind one
    emitted point, from the emitted record alone.  ``digest_matches`` says
    whether the regenerated observations are the ones the record was built on."""

    sim = simulate_point(
        spec_from_record(result["spec"]), EvaluationInputs.from_record(result["inputs"]), point, model
    )
    recorded = point["monte_carlo"][model]["observation_digest"]
    sim["digest_matches"] = sim["observation_digest"] == recorded
    return sim
