"""SENSE-1a tests: Tier A1 (linear Poisson reference, analog tiers) and
Tier A2 (binary-gate occupancy).  Test names carry verification labels (P1 to
P17) that group the checks by what they verify.

Tolerances and anchor values are fixed here before any evaluation run and are
not to be adjusted to make a failing test pass.
"""

from __future__ import annotations

import dataclasses
import inspect
import math

import numpy as np
import pytest

import qkd.sense1a_raman as sense
from qkd.benchmark import validate_benchmark_artifact
from qkd.detection import compute_gate_acceptance
from qkd.link import _child_rng as link_child_rng

CH = sense.RamanChannels()
FIBRE = sense.FibreAttenuation.reconciliation()
SCAT = sense.ScatteringReference()
PROBE = sense.ProbeConfig()
DET_R = sense.DETECTOR_SET_R
DET_N = sense.DETECTOR_SET_N
GAMMA = CH.gamma_k
T0 = 300.0
M = PROBE.n_pulses

ANCHOR_REL = 0.01          # anchor reproduction tolerance
SPREAD_BAND = (0.97, 1.03)  # analytic vs simulated spread
MC_DRAWS = 50_000           # test-suite draws; the evaluation spec uses 200,000
RUN_SEED = 20261210


def _mu(z_km: float, det: sense.CountingDetector, t: float = T0) -> tuple[float, float]:
    return sense.detectable_photons_per_gate(z_km * 1e3, t, CH, FIBRE, PROBE, SCAT, det)


# ---------------------------------------------------------------- units / config


def test_db_conversion_matches_decibel_definition():
    per_m = sense.db_per_km_to_per_m(0.6)
    assert math.exp(-per_m * 50e3) == pytest.approx(10 ** (-0.6 * 50 / 10), rel=1e-12)
    assert sense.db_per_km_to_per_m(0.0) == 0.0
    with pytest.raises(sense.SenseError):
        sense.db_per_km_to_per_m(-0.1)


def test_channel_validation_and_gamma():
    assert GAMMA == pytest.approx(633.3, abs=0.5)
    with pytest.raises(sense.SenseError):
        sense.RamanChannels(1550e-9, 1560e-9, 1663e-9)
    with pytest.raises(sense.SenseError):
        sense.RamanChannels(1550e-9, 1451e-9, 1800e-9)  # asymmetric shifts


def test_probe_resource_accounting():
    assert PROBE.pulse_energy_j == pytest.approx(10e-9)
    assert M == 60_000
    assert PROBE.launched_energy_j == pytest.approx(6e-4)
    faster = dataclasses.replace(PROBE, repetition_rate_hz=10_000.0)
    assert faster.launched_energy_j == pytest.approx(10 * PROBE.launched_energy_j)


# ---------------------------------------------------------------- P3 scattering


def test_p3_phonon_occupation_and_normalization():
    n = sense.phonon_occupation(GAMMA, T0)
    assert n == pytest.approx(0.1378, abs=2e-4)
    k_as, k_s = sense.backscatter_factors(T0, CH, SCAT)
    assert k_as == pytest.approx(SCAT.k_ref_w_per_j, rel=1e-12)  # T = T_ref
    expected_ratio = (CH.anti_stokes_wavelength_m / CH.stokes_wavelength_m) ** 4 * (n + 1) / n
    assert k_s / k_as == pytest.approx(expected_ratio, rel=1e-12)
    # population ratio n/(n+1) = exp(-gamma/T)
    assert n / (n + 1) == pytest.approx(math.exp(-GAMMA / T0), rel=1e-12)
    k_as_hot, _ = sense.backscatter_factors(350.0, CH, SCAT)
    assert k_as_hot > k_as


# ---------------------------------------------------------------- P2 anchors


def test_p2_power_and_photon_anchors():
    p_as0, _ = sense.received_powers(0.0, T0, CH, FIBRE, PROBE, SCAT)
    p_as50, _ = sense.received_powers(50e3, T0, CH, FIBRE, PROBE, SCAT)
    assert p_as0 == pytest.approx(75e-12, rel=ANCHOR_REL)
    assert p_as50 == pytest.approx(0.075e-12, rel=ANCHOR_REL)
    ideal = sense.CountingDetector("ideal", 1.0, 1.0)
    mu_as, mu_s = _mu(0.0, ideal)
    assert mu_as == pytest.approx(5.48, rel=ANCHOR_REL)
    assert mu_s / mu_as == pytest.approx(5.485, rel=ANCHOR_REL)


def test_p2_published_range_reconciliation():
    """Arithmetic anchors: the published feasibility ranges are reproduced
    under the declared reading of the 10 dB criterion."""

    a_rt = 2 * sense.db_per_km_to_per_m(0.3)  # round trip, per m
    p0, _ = sense.received_powers(0.0, T0, CH, FIBRE, PROBE, SCAT)
    crit = sense.RECONCILIATION_OPTICAL_SNR

    def analog_range_km(tier):
        s0 = sense.analog_optical_snr(p0, tier, M)
        return math.log(s0 / crit) / a_rt / 1e3 if s0 > crit else float("nan")

    assert (crit * sense.ANALOG_PIN.noise_power_w / p0) ** 2 == pytest.approx(1.11e6, rel=ANCHOR_REL)
    assert math.isnan(analog_range_km(sense.ANALOG_PIN))
    assert analog_range_km(sense.ANALOG_APD) == pytest.approx(6.1, rel=ANCHOR_REL)
    assert analog_range_km(sense.ANALOG_APD_CODED_REPORTED) == pytest.approx(23.7, rel=ANCHOR_REL)
    # counting, 10% efficiency: range where 10 anti-Stokes counts are expected
    mu_as0, _ = _mu(0.0, DET_R)
    assert math.log(mu_as0 * M / 10.0) / a_rt / 1e3 == pytest.approx(58.6, rel=ANCHOR_REL)


def test_p10_analog_tiers_at_one_kelvin_benchmark():
    p_as, p_s = sense.received_powers(0.0, T0, CH, FIBRE, PROBE, SCAT)
    values = {
        tier.name: sense.sigma_t_analog_linearized(p_as, p_s, tier, M, T0, GAMMA)
        for tier in (
            sense.ANALOG_PIN,
            sense.ANALOG_APD,
            sense.ANALOG_APD_CODED_REPORTED,
            sense.ANALOG_APD_CODED_FORMULA,
        )
    }
    assert values["pin"] == pytest.approx(198.0, rel=ANCHOR_REL)
    assert values["apd"] == pytest.approx(19.8, rel=ANCHOR_REL)
    assert values["apd_coded_reported"] == pytest.approx(1.75, rel=ANCHOR_REL)
    # the stated-formula gain of 8 is a strictly weaker baseline
    assert values["apd_coded_formula"] > values["apd_coded_reported"]
    assert all(v > 1.0 for v in values.values())  # none meets 1 K at the near end


# ---------------------------------------------------------------- P1 / P17 calibration


def test_p1_hand_calculated_temperature():
    cal = sense.InferenceCalibration(gamma_k=600.0, calibration_constant=0.5, differential_attenuation_per_m=1e-5)
    record = sense.RamanCountRecord(sense.DetectionModel.LINEAR_POISSON, 1000.0, 1, 40_000, 8_000)
    # D = ln(5) + 0.5 - 1e-5 * 1000 = 2.0994379...
    expected = 600.0 / (math.log(5.0) + 0.5 - 0.01)
    assert sense.estimate_temperature(record, cal).temperature_k == pytest.approx(expected, rel=1e-12)


def test_p1_calibration_conventions():
    k = sense.calibration_constant(CH, DET_R, PROBE)
    ideal = 4 * math.log(CH.stokes_wavelength_m / CH.anti_stokes_wavelength_m)
    count_term = math.log(CH.anti_stokes_wavelength_m / CH.stokes_wavelength_m)  # equal efficiencies
    assert k == pytest.approx(ideal + count_term, rel=1e-12)
    assert sense.calibration_constant_from_dyer(math.exp(-k)) == pytest.approx(k, rel=1e-12)
    with pytest.raises(sense.SenseError):
        sense.calibration_constant_from_dyer(0.0)


@pytest.mark.parametrize("temperature", [280.0, 300.0, 350.0])
@pytest.mark.parametrize("z_km", sense.EvaluationSpec().range_km)
@pytest.mark.parametrize("efficiencies", [(0.1, 0.1), (0.9, 0.9), (0.6, 0.9)])
@pytest.mark.parametrize("alphas", [(0.3, 0.3, 0.3), (0.2, 0.28, 0.24)])
def test_p17_forward_inverse_consistency(temperature, z_km, efficiencies, alphas):
    det = sense.CountingDetector("x", efficiencies[0], efficiencies[1])
    fibre = sense.FibreAttenuation(*alphas)
    mu_as, mu_s = sense.detectable_photons_per_gate(
        z_km * 1e3, temperature, CH, fibre, PROBE, SCAT, det
    )
    cal = sense.inference_calibration(CH, fibre, det, PROBE)
    # expected (non-integer) counts passed straight through the inverse relation
    recovered, status = sense.estimate_temperature_arrays(
        sense.DetectionModel.LINEAR_POISSON,
        np.array([mu_s * M]),
        np.array([mu_as * M]),
        M,
        z_km * 1e3,
        cal,
    )
    assert status[0] == 0
    assert recovered[0] == pytest.approx(temperature, abs=1e-9)


# ---------------------------------------------------------------- P4 / P5 linear approximations


def test_p4_b1_limiting_cases():
    assert sense.sigma_t_b1(1e4, 1e4, T0, GAMMA) == pytest.approx(T0**2 / GAMMA * math.sqrt(2e-4))
    dominated = sense.sigma_t_b1(1e12, 1e4, T0, GAMMA)
    assert dominated == pytest.approx(T0**2 / GAMMA * 1e-2, rel=1e-6)
    assert sense.sigma_t_b1(1e14, 1e14, T0, GAMMA) < 1e-4
    with pytest.raises(sense.SenseError):
        sense.sigma_t_b1(0.0, 10.0, T0, GAMMA)


def test_p5_b2_zero_background_recovers_b1_and_b3_adds_calibration():
    b1 = sense.sigma_t_b1(2e4, 3e3, T0, GAMMA)
    assert sense.sigma_t_b2(2e4, 3e3, T0, GAMMA) == b1
    assert sense.sigma_t_b2(2e4, 3e3, T0, GAMMA, 2e3, 2e3, 10.0) > b1
    with_cal = sense.sigma_t_b3(2e4, 3e3, T0, GAMMA, sigma_k=0.01)
    assert with_cal == pytest.approx(math.hypot(b1, T0**2 / GAMMA * 0.01), rel=1e-12)
    # calibration term alone at sigma_K = 0.01
    assert T0**2 / GAMMA * 0.01 == pytest.approx(1.42, rel=ANCHOR_REL)


@pytest.mark.parametrize(
    "n_s, background, m",
    [(2e4, 0.0, 1.0), (2e4, 2e3, 10.0), (2e5, 2e4, 100.0)],
)
def test_p4_p5_linear_spread_against_simulation(n_s, background, m):
    n_as = n_s * math.exp(-GAMMA / T0)
    cal = sense.InferenceCalibration(GAMMA, 0.0, 0.0)
    rng = sense.child_rng(RUN_SEED, "test_linear_spread", int(n_s + background))
    draws = sense.simulate_linear_counts(rng, n_s, n_as, MC_DRAWS, background, background, m)
    temps, status = sense.estimate_temperature_arrays(
        sense.DetectionModel.LINEAR_POISSON,
        draws["counts_stokes"],
        draws["counts_anti_stokes"],
        1,
        0.0,
        cal,
        draws["background_window_counts_stokes"],
        draws["background_window_counts_anti_stokes"],
        m,
    )
    summary = sense.summarize_estimates(temps, status, T0)
    predicted = sense.sigma_t_b2(n_s, n_as, T0, GAMMA, background, background, m)
    assert SPREAD_BAND[0] <= summary["std_k"] / predicted <= SPREAD_BAND[1]
    assert summary["availability"] == 1.0


# ---------------------------------------------------------------- A2 binary gate


def test_a2_click_probability_and_stokes_saturation():
    assert sense.click_probability(0.0) == 0.0
    assert sense.click_probability(1e-6) == pytest.approx(1e-6, rel=1e-5)
    for det, z_km, expected in ((DET_R, 0.0, 0.950), (DET_R, 2.3, 0.888), (DET_N, 18.0, 0.895)):
        _, mu_s = _mu(z_km, det)
        assert sense.click_probability(mu_s) == pytest.approx(expected, abs=2e-3)


def test_a2_b4_anchor_values():
    for det, z_km, expected in ((DET_R, 0.0, 1.238), (DET_R, 2.3, 1.262), (DET_N, 18.0, 1.256)):
        mu_as, mu_s = _mu(z_km, det)
        assert sense.sigma_t_b4_binary(mu_s, mu_as, M, T0, GAMMA) == pytest.approx(
            expected, rel=ANCHOR_REL
        )


def test_a2_b4_reduces_to_b1_at_low_occupancy():
    mu_as, mu_s = 1e-4, 5e-4
    big_m = 10**9
    b4 = sense.sigma_t_b4_binary(mu_s, mu_as, big_m, T0, GAMMA)
    b1 = sense.sigma_t_b1(mu_s * big_m, mu_as * big_m, T0, GAMMA)
    assert b4 == pytest.approx(b1, rel=1e-3)


def test_a2_occupancy_minima_are_hypothetical_references():
    ideal = sense.CountingDetector("ideal", 1.0, 1.0)
    mu_as1, mu_s1 = _mu(0.0, ideal)
    ratio = mu_s1 / mu_as1
    natural = min(
        sense.sigma_t_b4_binary(m * ratio, m, M, T0, GAMMA) for m in np.linspace(0.01, 3.0, 3000)
    )
    assert natural == pytest.approx(1.234, rel=ANCHOR_REL)
    balanced = min(
        sense.sigma_t_b4_binary(m, m, M, T0, GAMMA) for m in np.linspace(0.5, 3.0, 2501)
    )
    assert balanced == pytest.approx(1.020, rel=ANCHOR_REL)
    assert natural > 1.0 and balanced > 1.0  # 1 K not reached at 60,000 gates


def test_a2_binary_spread_against_simulation():
    mu_as, mu_s = _mu(0.0, DET_R)
    cal = sense.inference_calibration(CH, FIBRE, DET_R, PROBE)
    rng = sense.child_rng(RUN_SEED, "test_binary_spread", 0)
    draws = sense.simulate_binary_clicks(rng, mu_s, mu_as, M, MC_DRAWS)
    temps, status = sense.estimate_temperature_arrays(
        sense.DetectionModel.BINARY_GATE,
        draws["counts_stokes"],
        draws["counts_anti_stokes"],
        M,
        0.0,
        cal,
    )
    summary = sense.summarize_estimates(temps, status, T0)
    predicted = sense.sigma_t_b4_binary(mu_s, mu_as, M, T0, GAMMA)
    assert SPREAD_BAND[0] <= summary["std_k"] / predicted <= SPREAD_BAND[1]
    assert abs(summary["bias_k"]) < 0.05


def test_a2_binary_estimator_domain_is_strict():
    cal = sense.InferenceCalibration(GAMMA, 0.0, 0.0)
    model = sense.DetectionModel.BINARY_GATE
    all_clicks = sense.RamanCountRecord(model, 0.0, 100, 100, 40)
    no_clicks = sense.RamanCountRecord(model, 0.0, 100, 60, 0)
    for record, expected in (
        (all_clicks, sense.EstimateStatus.ALL_CLICKS),
        (no_clicks, sense.EstimateStatus.ALL_ZERO_CLICKS),
    ):
        estimate = sense.estimate_temperature(record, cal)
        assert estimate.status is expected
        assert estimate.temperature_k is None
        assert estimate.record is record  # the observation is kept, unaltered
    # complete saturation at 90% efficiency near end: no supported estimate
    mu_as, mu_s = _mu(0.0, DET_N)
    rng = sense.child_rng(RUN_SEED, "test_saturation", 0)
    draws = sense.simulate_binary_clicks(rng, mu_s, mu_as, M, 2000)
    _, status = sense.estimate_temperature_arrays(
        model, draws["counts_stokes"], draws["counts_anti_stokes"], M, 0.0, cal
    )
    summary = sense.summarize_estimates(np.full(2000, np.nan), status, T0)
    assert summary["availability"] == 0.0
    assert summary["invalid_reasons"]["all_clicks"] == 2000


# ---------------------------------------------------------------- P6 estimator statistics


def test_p6_linear_estimator_domain_and_summary_identity():
    cal = sense.InferenceCalibration(GAMMA, 0.0, 0.0)
    model = sense.DetectionModel.LINEAR_POISSON
    neg = sense.estimate_temperature(sense.RamanCountRecord(model, 0.0, 1, 5, 3, 80, 0, 10.0), cal)
    assert neg.status is sense.EstimateStatus.NONPOSITIVE_NET_COUNTS and neg.temperature_k is None
    inverted = sense.estimate_temperature(sense.RamanCountRecord(model, 0.0, 1, 10, 50), cal)
    assert inverted.status is sense.EstimateStatus.NONPOSITIVE_LOG_RATIO
    assert inverted.temperature_k is None

    temps = np.array([301.0, 299.0, 303.0, np.nan])
    status = np.array([0, 0, 0, 1], dtype=np.int8)
    summary = sense.summarize_estimates(temps, status, 300.0)
    assert summary["availability"] == 0.75
    assert summary["invalid_estimate_rate"] == 0.25
    assert summary["rmse_k"] ** 2 == pytest.approx(summary["bias_k"] ** 2 + summary["std_k"] ** 2)
    assert set(summary["error_quantiles_k"]) == {"q05", "q50", "q95"}


def test_p6_low_count_bias_is_reported_not_hidden():
    n_s = 200.0
    n_as = n_s * math.exp(-GAMMA / T0)
    cal = sense.InferenceCalibration(GAMMA, 0.0, 0.0)
    rng = sense.child_rng(RUN_SEED, "test_low_count_bias", 0)
    draws = sense.simulate_linear_counts(rng, n_s, n_as, MC_DRAWS)
    temps, status = sense.estimate_temperature_arrays(
        sense.DetectionModel.LINEAR_POISSON, draws["counts_stokes"], draws["counts_anti_stokes"], 1, 0.0, cal
    )
    summary = sense.summarize_estimates(temps, status, T0)
    assert summary["bias_k"] > 0.5  # the photon-starved estimator reads high
    assert summary["rmse_k"] > summary["std_k"]


# ---------------------------------------------------------------- P9 timing


def test_p9_length_limited_rate_depends_on_fibre_length():
    rate_10 = sense.length_limited_repetition_rate_hz(10e3)
    rate_50 = sense.length_limited_repetition_rate_hz(50e3)
    assert rate_10 == pytest.approx(sense.LIGHT_SPEED_M_S / (2 * 1.468 * 10e3), rel=1e-12)
    assert rate_10 == pytest.approx(5 * rate_50, rel=1e-12)
    with_margin = sense.length_limited_repetition_rate_hz(10e3, recovery_s=50e-9)
    assert with_margin < rate_10
    assert 1.0 / with_margin == pytest.approx(1.0 / rate_10 + 50e-9, rel=1e-12)


# ---------------------------------------------------------------- canonical imports


def test_imported_gate_acceptance_semantics():
    assert sense.gate_acceptance(DET_R, PROBE) == 1.0  # zero jitter: exact identity
    direct = compute_gate_acceptance(
        timing_jitter_s=20e-12, gate_window_s=PROBE.gate_width_s, pulse_repetition_rate_hz=1000.0
    )
    assert sense.gate_acceptance(DET_N, PROBE) == direct


def test_imported_noise_probability_is_converted_to_a_mean():
    det = sense.CountingDetector("d", 0.5, 0.5, dark_count_rate_hz=1e6, background_rate_hz=2e6)
    mean = sense.noise_mean_per_gate(det, PROBE, 0.5)
    # dark 1e6/s and background 2e6/s at 50% efficiency over a 10 ns gate
    assert mean == pytest.approx(1e6 * 1e-8 + 0.5 * 2e6 * 1e-8, rel=1e-9)
    assert sense.noise_mean_per_gate(DET_R, PROBE, 0.1) == 0.0


# ---------------------------------------------------------------- P11 comparative regions


def test_p11_comparative_regions_are_outcome_neutral():
    axis = [0.0, 1.0, 2.0, 3.0, 4.0, 5.0]
    absent = sense.comparative_regions(axis, [2, 2, 3, 4, 5, 6], 1.0)
    assert absent == () and sense.classify_regions(absent) == "absent"

    bounded = sense.comparative_regions(axis, [2.0, 1.5, 0.5, 0.5, 1.5, 2.0], 1.0)
    assert sense.classify_regions(bounded) == "bounded"
    assert bounded[0].start_crossing.crossing_axis_value == pytest.approx(1.5)
    assert bounded[0].end_crossing.crossing_axis_value == pytest.approx(3.5)

    from_edge = sense.comparative_regions(axis, [0.5, 0.6, 0.8, 1.2, 2.0, 3.0], 1.0)
    assert sense.classify_regions(from_edge) == "touches_domain_edge"
    assert from_edge[0].starts_at_domain_edge and from_edge[0].start_crossing is None

    to_edge = sense.comparative_regions(axis, [3.0, 2.0, 1.2, 0.8, 0.6, 0.5], 1.0)
    assert to_edge[0].ends_at_domain_edge and to_edge[0].end_crossing is None  # no extrapolation

    split = sense.comparative_regions(axis, [0.5, 2.0, 0.5, 2.0, 0.5, 2.0], 1.0)
    assert sense.classify_regions(split) == "discontinuous" and len(split) == 3

    unsupported = sense.comparative_regions(axis, [float("nan"), 0.5, 0.5, 2.0, 2.0, 2.0], 1.0)
    assert unsupported[0].start_crossing is None  # no boundary invented next to a missing value

    with pytest.raises(sense.SenseError):
        sense.comparative_regions([0.0, 0.0], [1.0, 1.0], 1.0)


# ---------------------------------------------------------------- P12 / P13 architecture


def test_p12_inference_interfaces_accept_no_generating_temperature():
    for fn in (sense.estimate_temperature, sense.estimate_temperature_arrays):
        names = set(inspect.signature(fn).parameters)
        assert not any("temperature" in n or "truth" in n for n in names), names
    assert "temperature" not in {f.name for f in dataclasses.fields(sense.RamanCountRecord)}
    assert {f.name for f in dataclasses.fields(sense.InferenceCalibration)} == {
        "gamma_k",
        "calibration_constant",
        "differential_attenuation_per_m",
    }


def test_p12_truth_barrier_same_record_same_inference():
    """Two generating temperatures, one observation record held fixed: the
    inference output is identical."""

    cal = sense.inference_calibration(CH, FIBRE, DET_R, PROBE)
    outputs = []
    for hidden_temperature in (280.0, 350.0):
        # the measurement stage runs with a different hidden temperature each time ...
        sense.detectable_photons_per_gate(0.0, hidden_temperature, CH, FIBRE, PROBE, SCAT, DET_R)
        # ... while the observation record and calibration are held fixed
        record = sense.RamanCountRecord(sense.DetectionModel.BINARY_GATE, 0.0, M, 57_000, 25_000)
        outputs.append(sense.estimate_temperature(record, cal))
    assert outputs[0] == outputs[1]


def test_p13_records_are_immutable_and_estimates_reference_them():
    record = sense.RamanCountRecord(sense.DetectionModel.LINEAR_POISSON, 0.0, 1, 100, 20)
    with pytest.raises(dataclasses.FrozenInstanceError):
        record.counts_stokes = 5  # type: ignore[misc]
    estimate = sense.estimate_temperature(record, sense.InferenceCalibration(GAMMA, 0.0, 0.0))
    assert estimate.record is record
    with pytest.raises(dataclasses.FrozenInstanceError):
        estimate.temperature_k = 1.0  # type: ignore[misc]


# ---------------------------------------------------------------- P14 determinism


def test_p14_child_streams_are_deterministic_and_order_independent():
    a1 = sense.child_rng(RUN_SEED, "a", 1).random(4)
    b = sense.child_rng(RUN_SEED, "b", 1).random(4)
    a2 = sense.child_rng(RUN_SEED, "a", 1).random(4)
    assert np.array_equal(a1, a2) and not np.array_equal(a1, b)
    assert not np.array_equal(a1, sense.child_rng(RUN_SEED, "a", 2).random(4))
    # parity with the link pipeline's stream-derivation rule
    reference = link_child_rng(RUN_SEED, sense.RUN_STREAM_ID, "a", 1).random(4)
    assert np.array_equal(a1, reference)


# ---------------------------------------------------------------- P16 / artifact


REQUIRED_REGISTRY_NAMES = {
    "temperature relation",
    "k_ref (anti-Stokes backscatter factor)",
    "T_ref for k_ref",
    "phonon occupation n(T)",
    "Stokes backscatter factor",
    "channel wavelengths",
    "gamma",
    "probe pulse",
    "gate width",
    "repetition rate (fixed)",
    "integration time",
    "round-trip attenuation",
    "differential attenuation",
    "group index",
    "recovery margin",
    "profile fibre length",
    "analog noise power",
    "avalanche gain",
    "coding gain (operational)",
    "coding gain (sensitivity)",
    "reconciliation criterion",
    "counting reconciliation criterion",
    "detector set R efficiency",
    "detector set N",
    "background exposure ratio",
    "minimum interior-record probability (binary curve)",
    "physical constants",
    "calibration uncertainty sigma_K",
    "nominal spatial resolution",
}


def test_p16_parameter_registry_is_complete():
    statuses = {"SOURCED", "SOURCED_SECONDARY", "DERIVED", "ASSUMED", "INFERRED"}
    for entry in sense.PARAMETER_REGISTRY:
        assert set(entry) == {"name", "value", "unit", "source", "status"}
        assert all(entry[k] for k in entry)
        assert entry["status"] in statuses
    names = [e["name"] for e in sense.PARAMETER_REGISTRY]
    assert len(set(names)) == len(names)
    # an omitted parameter fails here: the required list is fixed in the test
    assert REQUIRED_REGISTRY_NAMES <= set(names), REQUIRED_REGISTRY_NAMES - set(names)


def test_p16_emitted_inputs_cover_every_model_field():
    inputs = sense.EvaluationInputs.default()
    record = inputs.as_record()
    for key, cls in (
        ("channels", sense.RamanChannels),
        ("fibre", sense.FibreAttenuation),
        ("scattering", sense.ScatteringReference),
    ):
        assert set(record[key]) == {f.name for f in dataclasses.fields(cls)}
    for det in record["detectors"]:
        assert set(det) == {f.name for f in dataclasses.fields(sense.CountingDetector)}
    assert {"peak_power_w", "pulse_width_s", "gate_width_s", "analog_tiers", "constants"} <= set(record)
    assert sense.EvaluationInputs.from_record(record) == inputs
    spec = sense.EvaluationSpec()
    assert set(sense.spec_as_record(spec)) == {f.name for f in dataclasses.fields(sense.EvaluationSpec)}
    assert sense.spec_from_record(sense.spec_as_record(spec)) == spec


def test_benchmark_artifact_uses_existing_contract():
    ranges = [0.0, 2.0, 10.0]
    values = []
    for z in ranges:
        mu_as, mu_s = _mu(z, DET_R)
        values.append(sense.sigma_t_b4_binary(mu_s, mu_as, M, T0, GAMMA))
    artifact = sense.build_sense1a_artifact(
        curve_name="counting_R_binary",
        range_km=ranges + [20.0],
        sigma_t_k=values + [float("inf")],
        parameters={"detector_set": "R", "repetition_rate_hz": 1000.0, "integration_time_s": 60.0},
        assumptions=["B4: independent binary gates, negligible background, known calibration."],
        provenance_class="ANALYTIC",
    )
    validate_benchmark_artifact(artifact)
    assert artifact["metric"]["direction"] == "lower_is_better"
    assert len(artifact["configurations"]) == 3
    assert any("20" in note for note in artifact["assumptions"])


def test_artifact_builder_rejects_unequal_lengths():
    with pytest.raises(sense.SenseError):
        sense.build_sense1a_artifact(
            curve_name="x",
            range_km=[0.0, 1.0, 2.0],
            sigma_t_k=[1.0, 2.0],
            parameters={"a": 1},
            assumptions=["x"],
            provenance_class="ANALYTIC",
        )


# ---------------------------------------------------------------- exact anchors off the grid


def test_linear_reference_anchors_at_exact_points():
    for det, z_km, expected in ((DET_R, 0.0, 0.852), (DET_R, 2.3, 0.999), (DET_N, 18.0, 0.985), (DET_N, 0.0, 0.284)):
        mu_as, mu_s = _mu(z_km, det)
        assert sense.sigma_t_b1(mu_s * M, mu_as * M, T0, GAMMA) == pytest.approx(expected, rel=ANCHOR_REL)


def test_balanced_occupancy_length_limited_scaling_is_a_hypothetical_reference():
    """Balanced-occupancy minimum at the length-limited rate (group index
    1.468, 50 ns margin, 60 s).  Not a configuration of the evaluation."""

    best = min(sense.sigma_t_b4_binary(m, m, 1, T0, GAMMA) for m in np.linspace(1.0, 2.2, 2401))
    for length_km, expected in ((10.0, 0.319), (18.0, 0.428), (50.0, 0.713)):
        rate = sense.length_limited_repetition_rate_hz(length_km * 1e3, recovery_s=50e-9)
        gates = int(rate * 60.0)
        assert best / math.sqrt(gates) == pytest.approx(expected, rel=ANCHOR_REL)


# ---------------------------------------------------------------- binary support


def test_binary_interior_record_probability():
    assert sense.binary_interior_record_probability(0.5, 0.1, 60_000) == pytest.approx(1.0, abs=1e-12)
    assert sense.binary_interior_record_probability(0.0, 0.1, 60_000) == 0.0
    # one gate can never give an interior record
    assert sense.binary_interior_record_probability(0.5, 0.5, 1) == pytest.approx(0.0, abs=1e-12)
    # 90% efficiency, near end: about 1.08e-7 expected Stokes non-clicks
    mu_as, mu_s = _mu(0.0, DET_N)
    assert M * math.exp(-mu_s) == pytest.approx(1.08e-7, rel=0.02)
    assert sense.binary_interior_record_probability(mu_s, mu_as, M) == pytest.approx(1.08e-7, rel=0.02)
    # small-sample exactness: P(0 < k < n) for both channels
    p_s, p_a, n = 1 - math.exp(-0.7), 1 - math.exp(-0.2), 5
    exact = (1 - p_s**n - (1 - p_s) ** n) * (1 - p_a**n - (1 - p_a) ** n)
    assert sense.binary_interior_record_probability(0.7, 0.2, n) == pytest.approx(exact, rel=1e-12)


# ---------------------------------------------------------------- evaluation driver

SMALL_SPEC = sense.EvaluationSpec(range_km=(0.0, 2.0, 10.0), monte_carlo_draws=2_000)


@pytest.fixture(scope="module")
def small_result():
    return sense.run_evaluation(SMALL_SPEC)


def test_evaluation_spec_matches_frozen_values():
    spec = sense.EvaluationSpec()
    assert spec.range_km == (0.0, 0.5, 1.0, 2.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 40.0, 50.0)
    assert spec.temperatures_k == (300.0, 280.0, 350.0)
    assert spec.integration_times_s == (60.0, 600.0)
    assert spec.sigma_k_cases == (0.0, 0.005, 0.01)
    assert spec.monte_carlo_draws == 200_000
    assert spec.run_seed == 20261210
    assert spec.spread_band == (0.97, 1.03)
    assert spec.min_expected_for_spread_test == 1000.0
    assert spec.fixed_rate_hz == 1000.0 and spec.recovery_margin_s == 50e-9
    assert spec.min_interior_record_probability == 0.99
    assert spec.target_k == 1.0
    assert spec.profile_fibre_length_km == 50.0
    assert spec.group_index == sense.GROUP_INDEX_ASSUMED == 1.468
    assert spec.background_exposure_ratio == 10.0


def test_rate_modes_distinguish_fibre_length_from_position():
    spec = sense.EvaluationSpec()
    profile = [sense.repetition_rate_for("profile_length_limited", z, spec) for z in (0.0, 10.0, 50.0)]
    assert len(set(profile)) == 1  # one rate for the whole profile: depends on L, not z
    assert sense.repetition_rate_for("endpoint_length_limited", 0.0, spec) is None
    assert sense.repetition_rate_for("endpoint_length_limited", 10.0, spec) > profile[0]
    assert sense.repetition_rate_for("fixed_rate", 10.0, spec) == 1000.0
    with pytest.raises(sense.SenseError):
        sense.repetition_rate_for("other", 1.0, spec)


def test_evaluation_runs_monte_carlo_at_every_defined_point(small_result):
    summary = small_result["summary"]
    assert summary["points_total"] == 2 * 3 * 3 * 2 * 3  # detectors x modes x T x integration x grid
    undefined = [p for p in small_result["points"] if not p["defined"]]
    assert all(p["rate_mode"] == "endpoint_length_limited" and p["z_km"] == 0.0 for p in undefined)
    assert summary["points_defined"] == summary["points_total"] - len(undefined)
    assert summary["points_with_monte_carlo"] == summary["points_defined"]
    for p in small_result["points"]:
        if p["defined"]:
            for stats in p["monte_carlo"].values():
                assert {"bias_k", "std_k", "rmse_k", "error_quantiles_k", "availability",
                        "invalid_estimate_rate", "spread_check", "replay"} <= set(stats)
    import json

    json.dumps(small_result)  # serializable as emitted


def test_evaluation_is_deterministic_and_independent_of_grid_order(small_result):
    assert sense.run_evaluation(SMALL_SPEC) == small_result  # bit-identical in-process
    # inserting a range must not change the stream of an existing physical point
    wider = sense.run_evaluation(dataclasses.replace(SMALL_SPEC, range_km=(0.0, 1.0, 2.0, 10.0)))

    def key(p):
        return (p["detector_set"], p["rate_mode"], p["temperature_k"], p["integration_time_s"], p["z_km"])

    wide = {key(p): p for p in wider["points"]}
    for p in small_result["points"]:
        assert wide[key(p)] == p


def test_a2_unsupported_point_reports_no_curve_value(small_result):
    point = next(
        p for p in small_result["points"]
        if p["detector_set"] == "N" and p["rate_mode"] == "fixed_rate" and p["z_km"] == 0.0
        and p["temperature_k"] == 300.0 and p["integration_time_s"] == 60.0
    )
    assert point["a2_curve_reported"] is False
    assert point["a2_interior_record_probability"] < 1e-6
    assert point["sigma_t_a2_binary_k"] == {"0": None, "0.005": None, "0.01": None}
    assert point["sigma_t_a2_binary_formal_k"]["0"] > 1e3  # formal value stays identifiable
    assert point["monte_carlo"]["a2_binary"]["availability"] == 0.0
    region = small_result["regions_at_target"]["N|fixed_rate|T300|t60"]["a2_binary"]
    assert 0.0 in region["unsupported_km"]
    supported = next(
        p for p in small_result["points"]
        if p["detector_set"] == "R" and p["rate_mode"] == "fixed_rate" and p["z_km"] == 0.0
        and p["temperature_k"] == 300.0 and p["integration_time_s"] == 60.0
    )
    assert supported["a2_curve_reported"] is True
    assert supported["sigma_t_a2_binary_k"]["0"] == pytest.approx(1.238, rel=ANCHOR_REL)
    assert supported["sigma_t_a1_linear_k"]["0"] == pytest.approx(0.852, rel=ANCHOR_REL)
    assert supported["launched_energy_j"] == pytest.approx(6e-4)


def test_operational_comparison_is_reported_even_where_no_tier_meets_target(small_result):
    key = "R|fixed_rate|T300|t60"
    regions = small_result["regions_at_target"][key]
    assert regions["a2_binary"]["classification"] == "absent"
    assert regions["analog_pin"]["classification"] == "absent"
    comparison = small_result["operational_comparison"][key]
    assert set(comparison) == {
        f"{c}_vs_analog_{t}"
        for c in ("a1_linear", "a2_binary")
        for t in ("pin", "apd", "apd_coded_reported", "apd_coded_formula")
    }
    vs_pin = comparison["a2_binary_vs_analog_pin"]
    assert vs_pin["counting_over_analog"][0] == pytest.approx(1.238 / 198.0, rel=0.02)
    assert vs_pin["counting_at_or_below_analog"]["classification"] == "touches_domain_edge"
    # an unsupported counting point gives no ratio, never a number
    n_key = "N|fixed_rate|T300|t60"
    assert small_result["operational_comparison"][n_key]["a2_binary_vs_analog_pin"]["counting_over_analog"][0] is None
    assert any("matched-resource comparison is omitted" in n for n in small_result["notes"])


def test_reconciliation_criterion_is_emitted(small_result):
    rec = small_result["reconciliation_criterion"]["R|fixed_rate|T300|t60"]
    assert rec["analog_pin"] == {"met_at_near_end": False, "range_km": None, "beyond_evaluated_grid": None}
    assert rec["analog_apd"]["range_km"] == pytest.approx(6.1, rel=ANCHOR_REL)
    assert rec["analog_apd_coded_reported"]["range_km"] == pytest.approx(23.7, rel=ANCHOR_REL)
    assert rec["counting"]["range_km"] == pytest.approx(58.6, rel=ANCHOR_REL)
    assert rec["counting"]["beyond_evaluated_grid"] is True
    endpoint = small_result["reconciliation_criterion"]["R|endpoint_length_limited|T300|t60"]
    assert endpoint["defined"] is False
    point = next(
        p for p in small_result["points"]
        if p["detector_set"] == "R" and p["rate_mode"] == "fixed_rate" and p["z_km"] == 10.0
        and p["temperature_k"] == 300.0 and p["integration_time_s"] == 60.0
    )
    assert point["reconciliation"]["analog_apd"] is False
    assert point["reconciliation"]["analog_apd_coded_reported"] is True
    assert point["reconciliation"]["counting"] is True


def test_evaluation_regenerates_from_its_own_record_with_custom_inputs():
    custom = sense.EvaluationInputs(
        sense.RamanChannels(),
        sense.FibreAttenuation(0.2, 0.28, 0.24),
        sense.ScatteringReference(0.0075, 295.0),
        (sense.CountingDetector("R", 0.25, 0.20, dark_count_rate_hz=100.0),),  # same name, other values
    )
    spec = dataclasses.replace(SMALL_SPEC, monte_carlo_draws=500)
    result = sense.run_evaluation(spec, custom)
    assert result["inputs"]["fibre"]["anti_stokes_db_per_km"] == 0.28
    assert result["inputs"]["detectors"][0]["efficiency_stokes"] == 0.20
    import json

    round_tripped = json.loads(json.dumps(result))
    assert sense.regenerate_evaluation(round_tripped) == round_tripped
    # a record whose model-defining values differ from this module is refused
    for key, value in (("analog_tiers", []), ("reconciliation_min_counts", 5.0),
                       ("constants", {"planck_j_s": 1.0})):
        tampered = {**round_tripped, "inputs": {**round_tripped["inputs"], key: value}}
        with pytest.raises(sense.SenseError):
            sense.regenerate_evaluation(tampered)
    assert result != sense.run_evaluation(spec)  # the default inputs give a different record
    with pytest.raises(sense.SenseError):
        sense.run_evaluation(spec, dataclasses.replace(custom, detectors=custom.detectors * 2))


def test_emitted_curve_artifacts_validate_and_regenerate(small_result):
    artifacts = small_result["artifacts"]
    assert len(artifacts) + len(small_result["artifacts_omitted_no_supported_value"]) == 2 * 3 * 3 * 2 * 6
    for name in ("R|fixed_rate|T300|t60|a2_binary", "N|profile_length_limited|T350|t600|a1_linear",
                 "N|endpoint_length_limited|T280|t60|analog_apd_coded_formula"):
        artifact = artifacts[name]
        validate_benchmark_artifact(artifact)
        regenerated = sense.regenerate_curve_from_artifact(artifact)
        emitted = [(c["axis_value"], c["metric_value"]) for c in artifact["configurations"]]
        assert regenerated == emitted
    # the unsupported near-end point is omitted from the artifact and named in it
    n_a2 = artifacts["N|fixed_rate|T300|t60|a2_binary"]
    assert 0.0 not in [c["axis_value"] for c in n_a2["configurations"]]
    assert any("No supported value" in note for note in n_a2["assumptions"])


def test_p13_exclusions_are_traceable_by_replay(small_result):
    point = next(
        p for p in small_result["points"]
        if p["detector_set"] == "N" and p["rate_mode"] == "fixed_rate" and p["z_km"] == 2.0
        and p["temperature_k"] == 300.0 and p["integration_time_s"] == 60.0
    )
    stats = point["monte_carlo"]["a2_binary"]
    replay = sense.replay_point(small_result, point, "a2_binary")
    assert replay["stream"] == stats["replay"]
    assert sense.summarize_estimates(
        replay["temperature_k"], replay["status_index"], point["temperature_k"]
    ) == {
        k: v
        for k, v in stats.items()
        if k not in ("spread_check", "replay", "rmse_over_formal", "observation_digest")
    }
    assert replay["digest_matches"] is True
    assert replay["observation_digest"] == stats["observation_digest"]
    with pytest.raises(ValueError):
        replay["observations"]["counts_stokes"][0] = 0  # simulated observations are read-only
    excluded = np.flatnonzero(replay["status_index"] != 0)
    assert len(excluded) == round(stats["invalid_estimate_rate"] * SMALL_SPEC.monte_carlo_draws)
    for i in excluded[:5]:  # each exclusion has its observation and its reason
        assert replay["observations"]["counts_stokes"][i] in (0, point["n_pulses"]) or replay[
            "observations"
        ]["counts_anti_stokes"][i] in (0, point["n_pulses"])
        assert np.isnan(replay["temperature_k"][i])


def test_region_limits_name_unsupported_neighbours():
    summary = sense._region_summary([0.0, 1.0, 2.0, 3.0, 4.0], [None, 0.5, 0.6, 1.5, 2.0], 1.0)
    (region,) = summary["regions"]
    assert summary["unsupported_km"] == [0.0]
    assert region["start_limited_by"] == "unsupported_neighbour" and region["start_crossing_km"] is None
    assert region["end_limited_by"] == "crossing"
    assert region["end_crossing_km"] == pytest.approx(2.0 + 0.4 / 0.9)
    edge = sense._region_summary([0.0, 1.0], [0.5, 0.6], 1.0)["regions"][0]
    assert edge["start_limited_by"] == edge["end_limited_by"] == "domain_edge"


def test_every_point_and_model_has_its_own_stream(small_result):
    purposes = [
        p["monte_carlo"][model]["replay"]["purpose"]
        for p in small_result["points"]
        if p["defined"]
        for model in ("a1_linear", "a2_binary")
    ]
    assert len(set(purposes)) == len(purposes)


def test_counting_reconciliation_threshold_is_ten_expected_counts():
    spec, inputs = sense.EvaluationSpec(), sense.EvaluationInputs.default()
    kwargs = {"temperature_k": 300.0, "integration_time_s": 60.0, "rate_mode": "fixed_rate", "detector_name": "R"}
    inside = sense.analytic_point(spec, inputs, z_km=58.0, **kwargs)
    outside = sense.analytic_point(spec, inputs, z_km=60.0, **kwargs)
    assert inside["expected_counts_anti_stokes"] > 10.0 > outside["expected_counts_anti_stokes"] > 1.0
    assert inside["reconciliation"]["counting"] is True
    assert outside["reconciliation"]["counting"] is False


def test_execution_record_binds_result_to_implementation(small_result):
    import hashlib
    import platform

    record = small_result["execution"]
    with open(sense.__file__, "rb") as handle:
        assert record["module_source_sha256"] == hashlib.sha256(handle.read()).hexdigest()
    assert record["python"] == platform.python_version()
    assert record["numpy"] == np.__version__


def test_observation_digest_is_sensitive_to_any_observation():
    rng = sense.child_rng(RUN_SEED, "digest", 0)
    draws = sense.simulate_binary_clicks(rng, 0.5, 0.1, 100, 50)
    digest = sense.observation_digest(draws)
    assert digest == sense.observation_digest({k: v.copy() for k, v in draws.items()})
    changed = {k: v.copy() for k, v in draws.items()}
    changed["counts_stokes"][7] += 1
    assert sense.observation_digest(changed) != digest
    swapped = {"counts_stokes": draws["counts_anti_stokes"], "counts_anti_stokes": draws["counts_stokes"]}
    assert sense.observation_digest(swapped) != digest


def test_analog_artifact_regenerates_from_its_recorded_tier(small_result, monkeypatch):
    artifact = small_result["artifacts"]["R|fixed_rate|T300|t60|analog_apd_coded_reported"]
    params = artifact["configurations"][0]["parameters"]
    assert params["analog_tier.coding_gain"] == pytest.approx(math.sqrt(128.0))
    assert params["analog_tier.noise_power_w"] == 25e-9
    emitted = [(c["axis_value"], c["metric_value"]) for c in artifact["configurations"]]
    # changing the module's tier table must not change what the artifact regenerates
    other = tuple(dataclasses.replace(t, gain=t.gain * 3.0) for t in sense.ANALOG_TIERS)
    monkeypatch.setattr(sense, "ANALOG_TIERS", other)
    assert sense.regenerate_curve_from_artifact(artifact) == emitted
    tampered = {**artifact, "configurations": [
        {**c, "parameters": {**c["parameters"], "constants.boltzmann_j_k": 1.0}}
        for c in artifact["configurations"]
    ]}
    with pytest.raises(sense.SenseError):
        sense.regenerate_curve_from_artifact(tampered)


def test_curve_point_status_separates_evidence_from_formal_value(small_result):
    status = small_result["curve_point_status"]
    n_a2 = {e["z_km"]: e for e in status["N|fixed_rate|T300|t60|a2_binary"]}
    assert n_a2[0.0]["reported"] is False
    assert n_a2[0.0]["not_reported_reason"] == "interior_record_rule"
    assert n_a2[0.0]["formal_sigma_t_k"] > 1e3 and n_a2[0.0]["availability"] == 0.0
    assert n_a2[0.0]["numerical_check"] == "spread_check_not_applicable"
    r_a2 = {e["z_km"]: e for e in status["R|fixed_rate|T300|t60|a2_binary"]}
    assert r_a2[0.0]["reported"] is True
    assert r_a2[0.0]["numerical_check"] in ("spread_check_passed", "spread_check_failed")
    assert {"conditional_bias_k", "conditional_rmse_k", "rmse_over_formal",
            "formal_within_band_of_rmse", "availability"} <= set(r_a2[0.0])
    analog = status["R|fixed_rate|T300|t60|analog_pin"]
    assert all(e["numerical_check"] == "analytic_only" for e in analog)
    checks = small_result["summary"]["spread_checks"]
    for model in ("a1_linear", "a2_binary"):
        c = checks[model]
        assert c["tested"] + c["not_applicable"] == c["evaluations"]
        assert c["passed"] <= c["tested"]


def test_saturated_point_can_be_precise_and_inaccurate():
    """Reference case kept for later work: 90% efficiency, 5 km, 1 kHz, 60 s.
    Few records are admissible, and those that are form a narrow distribution
    displaced from the generating temperature."""

    spec = sense.EvaluationSpec(range_km=(5.0,), temperatures_k=(300.0,), integration_times_s=(60.0,),
                                monte_carlo_draws=50_000)
    result = sense.run_evaluation(spec)
    point = next(p for p in result["points"] if p["detector_set"] == "N" and p["rate_mode"] == "fixed_rate")
    stats = point["monte_carlo"]["a2_binary"]
    assert point["a2_curve_reported"] is False
    assert point["a2_interior_record_probability"] == pytest.approx(0.075, abs=0.002)
    assert stats["availability"] == pytest.approx(0.075, abs=0.005)
    assert stats["invalid_reasons"]["all_clicks"] == stats["n_attempted"] - stats["n_valid"]
    assert stats["bias_k"] > 10 * stats["std_k"] > 0
    assert stats["rmse_over_formal"] is not None


def test_region_boundaries_carry_their_bracketing_samples():
    (region,) = sense._region_summary([0.0, 10.0, 25.0, 30.0], [2.0, 0.5, 0.9, 1.3], 1.0)["regions"]
    assert region["start_crossing_bracket_km"] == [0.0, 10.0]
    assert region["end_crossing_bracket_km"] == [25.0, 30.0]
    assert 25.0 < region["end_crossing_km"] < 30.0


def test_nominal_spatial_resolution(small_result):
    assert sense.nominal_spatial_resolution_m(10e-9) == pytest.approx(1.021, abs=1e-3)
    assert small_result["nominal_spatial_resolution_m"] == pytest.approx(1.021, abs=1e-3)


def test_replay_reports_a_digest_mismatch(small_result):
    import copy

    point = copy.deepcopy(next(p for p in small_result["points"] if p["defined"]))
    point["monte_carlo"]["a1_linear"]["observation_digest"] = "0" * 64
    assert sense.replay_point(small_result, point, "a1_linear")["digest_matches"] is False
