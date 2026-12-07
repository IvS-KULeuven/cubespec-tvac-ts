"""Tests for the TS35-driven thermal cycling.

The controller is run against a simulated plant:

- plate: like the PLC PIDs, full power (fixed heating/cooling rate) when the setpoint is more than 2.5 K away,
  otherwise a first-order approach to the setpoint;
- panel: first-order lag behind the plate, with a steady-state offset towards the chamber ambient (so the plate has
  to be driven beyond the target to get the panel at the target).
"""

import asyncio
import math
import random

import pytest

from tvac.thermal_cycling import (
    COLD,
    DONE,
    DRIVE,
    DWELL,
    HOLD,
    HOT,
    PLATE_SENSOR,
    CyclingConfig,
    SetpointController,
    ThermalCycleRunner,
    linear_rate,
    run_thermal_cycling,
)

DT = 30.0  # simulation step = poll interval [s]


class Plant:
    def __init__(
        self,
        heat_rate: float = 23.0,
        cool_rate: float = 30.0,
        tau_panel: float = 1800.0,  # fits of TS35 vs plate: 22-33 min (23/09 and 24/09/2026)
        tau_plate: float = 180.0,
        coupling_loss: float = 0.08,
        start: float = 20.0,
    ):
        self.heat_rate = heat_rate / 3600  # [K/s]
        self.cool_rate = cool_rate / 3600
        self.tau_panel = tau_panel
        self.tau_plate = tau_plate
        self.coupling_loss = coupling_loss
        self.plate = start
        self.panel = start

    def step(self, dt: float, setpoint: float) -> None:
        error = setpoint - self.plate
        if abs(error) > 2.5:
            rate = self.heat_rate if error > 0 else -self.cool_rate
            self.plate += rate * dt
        else:
            self.plate += error * (1 - math.exp(-dt / self.tau_plate))

        panel_steady_state = self.plate - self.coupling_loss * (self.plate - 20.0)
        self.panel += (panel_steady_state - self.panel) * (1 - math.exp(-dt / self.tau_panel))


def simulate(config: CyclingConfig, plant: Plant, max_hours: float = 24 * 30, noise: float = 0.01, seed: int = 0):
    """Runs the controller against the plant; returns the per-leg statistics and the controller."""

    rng = random.Random(seed)
    controller = SetpointController(config)
    t = 0.0
    setpoint = 20.0
    legs = []
    current = None

    while t < max_hours * 3600:
        controller.add_sample(t, plant.panel + rng.gauss(0.0, noise))
        decision = controller.update(t)
        assert not decision.fault, decision.fault

        key = (decision.cycle, decision.direction)
        if current is None or current["key"] != key:
            current = {
                "key": key,
                "target": decision.target,
                "start": t,
                "max_overshoot": -math.inf,
                "writes": 0,
                "bias_reversals": 0,
                "last_step": 0.0,
                "bias": decision.bias,
                "panel_min": math.inf,
                "panel_max": -math.inf,
            }
            legs.append(current)

        if decision.phase in (HOLD, DWELL):
            overshoot = decision.direction * (plant.panel - decision.target)
            current["max_overshoot"] = max(current["max_overshoot"], overshoot)
        current["panel_min"] = min(current["panel_min"], plant.panel)
        current["panel_max"] = max(current["panel_max"], plant.panel)

        if decision.write:
            current["writes"] += 1
            step = decision.bias - current["bias"]
            if step and current["last_step"] and math.copysign(1, step) != math.copysign(1, current["last_step"]):
                current["bias_reversals"] += 1
            if step:
                current["last_step"] = step
            current["bias"] = decision.bias
            setpoint = decision.setpoint

        current["end"] = t

        if decision.phase == DONE:
            return legs, controller, t

        plant.step(DT, setpoint)
        t += DT

    pytest.fail(f"Not done after {max_hours} h: {len(legs)} legs, phase {controller.phase}")


def fast_config(**kwargs) -> CyclingConfig:
    config = CyclingConfig(poll_interval=DT, **kwargs)
    config.validate()
    return config


# --- helpers ----------------------------------------------------------------------------------------------------------


def test_linear_rate():
    samples = [(t, 10.0 + 0.001 * t) for t in range(0, 601, 30)]
    assert linear_rate(samples, 600, 600) == pytest.approx(0.001)
    assert linear_rate(samples[:3], 600, 600) is None  # too few samples
    assert linear_rate(samples, 5000, 600) is None  # no recent samples


def test_legs_order():
    config = CyclingConfig(n_cycles=2, start_leg="cold")
    assert config.legs() == [(1, COLD, -40.0), (1, HOT, 60.0), (2, COLD, -40.0), (2, HOT, 60.0)]


def test_config_validation():
    with pytest.raises(ValueError):
        CyclingConfig(max_step=3.0).validate()
    with pytest.raises(ValueError):
        CyclingConfig(hot_target=70.0).validate()  # beyond panel_max
    with pytest.raises(ValueError):
        CyclingConfig(start_leg="warm").validate()


# --- closed loop ------------------------------------------------------------------------------------------------------


def test_full_run_reaches_targets_without_overshoot():
    config = fast_config()
    legs, controller, duration = simulate(config, Plant())

    assert len(legs) == 2 * config.n_cycles
    for leg in legs:
        assert leg["max_overshoot"] < config.overshoot_limit, leg
        assert leg["bias_reversals"] <= 3, leg
        assert config.panel_min < leg["panel_min"] and leg["panel_max"] < config.panel_max

    # Starting from the bias learned in cycle 1, the later cycles don't need more corrections
    for direction in (HOT, COLD):
        writes = [leg["writes"] for leg in legs if leg["key"][1] == direction]
        assert max(writes[1:]) <= writes[0] + 1

    # Plate beyond the target to hold the panel at the target
    assert controller.learned_bias[HOT] > 0
    assert controller.learned_bias[COLD] < 0


@pytest.mark.parametrize("tau_panel", [1500.0, 3000.0, 6000.0])
@pytest.mark.parametrize("cool_rate", [10.0, 30.0, 60.0])
def test_robust_to_plant_uncertainty(tau_panel, cool_rate):
    """The controller assumes tau = 30 min; the real lag and LN2 cooling rate are not well known."""

    config = fast_config(n_cycles=2)
    legs, _, _ = simulate(config, Plant(tau_panel=tau_panel, cool_rate=cool_rate))

    for leg in legs:
        assert leg["max_overshoot"] < 2.5, leg
        assert leg["bias_reversals"] <= 5, leg


def test_dwell_only_after_stabilisation():
    config = fast_config(n_cycles=1, dwell_when_stable=True)
    controller = SetpointController(config)
    plant = Plant()
    t = 0.0
    while controller.phase != DWELL:
        controller.add_sample(t, plant.panel)
        decision = controller.update(t)
        plant.step(DT, decision.setpoint)
        t += DT
    assert abs(plant.panel - config.hot_target) <= config.tolerance
    assert abs(linear_rate(controller.samples, t - DT, config.stable_window)) * 3600 <= config.stable_rate


def test_dwell_starts_within_tolerance_by_default():
    """Without dwell_when_stable, the dwell starts as soon as the panel is within tolerance, even while still moving."""

    config = fast_config(n_cycles=1)
    assert not config.dwell_when_stable
    controller = SetpointController(config)
    plant = Plant()
    t = 0.0
    while controller.phase != DWELL:
        controller.add_sample(t, plant.panel)
        decision = controller.update(t)
        plant.step(DT, decision.setpoint)
        t += DT
    assert abs(plant.panel - config.hot_target) <= config.tolerance + 0.05
    assert "Within 1 K" in decision.event


def test_dwell_when_stable_waits_for_the_rate():
    config = fast_config(hot_target=30.0, cold_target=20.0, dwell_when_stable=True)
    controller = SetpointController(config)
    for t in range(0, 1830, 30):
        controller.add_sample(t, 28.0 + 2.0 * t / 1800)  # 4 K/h, reaches 29.0 °C (within tolerance) half way
    controller.update(0)
    controller.phase = HOLD
    controller.last_update = 1800
    assert controller.update(1800).phase == HOLD  # within tolerance, but not stable


def test_noise_at_the_tolerance_edge_does_not_interrupt_the_dwell():
    config = fast_config(hot_target=30.0, cold_target=20.0)
    controller = SetpointController(config)
    for t in range(0, 1830, 30):
        controller.add_sample(t, 30.98)
    controller.update(1800)
    controller.phase, controller.dwell_start = DWELL, 1800
    controller.add_sample(1830, 31.004)  # 19:13 on 24/09/2026
    assert controller.update(1830).phase == DWELL
    controller.add_sample(1860, 30.0 + config.tolerance + config.dwell_margin + 0.05)
    assert controller.update(1860).phase == HOLD


def test_overshoot_resets_bias():
    config = fast_config()
    controller = SetpointController(config)
    for t in range(0, 1200, 30):
        controller.add_sample(t, 50.0 + t / 600)
    controller.update(1170)
    controller.phase, controller.bias = HOLD, 5.0
    controller.add_sample(1200, config.hot_target + config.overshoot_limit + 0.5)
    decision = controller.update(1200)
    assert decision.bias == 0.0
    assert decision.write
    assert decision.setpoint == config.hot_target


def test_hard_limit_is_a_fault():
    controller = SetpointController(fast_config())
    controller.add_sample(0, 66.0)
    assert controller.update(0).fault


def test_setpoint_within_limits():
    config = fast_config(overdrive=25.0, setpoint_max=80.0)
    controller = SetpointController(config)
    controller.add_sample(0, 20.0)
    assert controller.update(0).setpoint == 80.0


def test_plate_sensor_setpoint_is_the_target():
    """On the plate itself there is no outer loop: setpoint = target, no overdrive and no bias corrections."""

    config = fast_config(control_sensor=PLATE_SENSOR, n_cycles=2)
    controller = SetpointController(config)
    plant = Plant()
    t = 0.0
    setpoints = set()
    while controller.phase != DONE:
        controller.add_sample(t, plant.plate)
        decision = controller.update(t)
        assert not decision.fault, decision.fault
        assert decision.bias == 0.0
        setpoints.add(decision.setpoint)
        plant.step(DT, decision.setpoint)
        t += DT
        assert t < 24 * 3600, controller.phase
    assert setpoints == {config.hot_target, config.cold_target}


def test_initial_bias_from_measured_offset_when_already_at_target():
    """Restarting with the panel at the target and stable: start from plate - panel, not from initial_bias."""

    config = fast_config(hot_target=30.0, cold_target=20.0)
    controller = SetpointController(config)
    for t in range(0, 1830, 30):
        controller.add_sample(t, 30.9)
    decision = controller.update(1800, plate=31.5)
    assert decision.phase == HOLD
    assert decision.bias == pytest.approx(0.6)
    assert decision.setpoint == pytest.approx(30.6)


def test_initial_bias_from_predicted_offset_when_not_stable():
    """Leaving DRIVE with the panel still moving: start from plate - predicted panel temperature."""

    config = fast_config(hot_target=30.0, cold_target=20.0)
    controller = SetpointController(config)
    for t in range(0, 1830, 30):
        controller.add_sample(t, 29.0 + t / 1800)  # 2 K/h, not stable
    decision = controller.update(1800, plate=33.0)
    assert decision.phase == HOLD
    assert decision.bias == pytest.approx(33.0 - decision.predicted)


def test_initial_bias_large_offset_on_cold_leg():
    """25-26/09/2026: TS01 stalled 18 K above the plate at -50 °C; the bias must start near that, not at -3 K."""

    config = fast_config(cold_target=-40.0, hot_target=50.0, start_leg="cold", overdrive=30.0,
                         panel_min=-45.0, panel_max=55.0, tau=2900.0)
    controller = SetpointController(config)
    for t in range(0, 630, 30):
        controller.add_sample(t, -35.0 - t / 360)  # falling 10 K/h towards -40 °C
    decision = controller.update(600, plate=-70.0)
    assert decision.phase == HOLD
    assert decision.bias == pytest.approx(-70.0 - decision.predicted)
    assert decision.bias < -config.initial_bias


def test_initial_bias_never_against_the_leg_direction():
    config = fast_config(hot_target=30.0, cold_target=20.0)
    controller = SetpointController(config)
    for t in range(0, 1830, 30):
        controller.add_sample(t, 29.0 + t / 1800)
    decision = controller.update(1800, plate=29.0)  # plate below the predicted panel temperature on a hot leg
    assert decision.bias == 0.0


def test_initial_bias_default_without_plate_temperature():
    config = fast_config(hot_target=30.0, cold_target=20.0)
    controller = SetpointController(config)
    for t in range(0, 1830, 30):
        controller.add_sample(t, 29.0 + t / 1800)
    assert controller.update(1800).bias == config.initial_bias


def test_unreachable_target_is_warned_once_per_leg():
    """25-26/09/2026: plate at setpoint_min -50 °C, TS01 stable at -32 °C instead of -40 °C, no warning at all."""

    config = fast_config(cold_target=-40.0, hot_target=50.0, start_leg="cold", overdrive=10.0,
                         setpoint_min=-50.0, panel_min=-45.0, panel_max=55.0)
    controller = SetpointController(config)
    warnings = []
    for t in range(0, 3 * 3600, 30):
        controller.add_sample(t, -32.0)
        decision = controller.update(t, plate=-50.0)
        assert decision.setpoint == -50.0
        if decision.warning:
            warnings.append(decision.warning)
    assert len(warnings) == 1
    assert "unreachable" in warnings[0] and "-32.00" in warnings[0]


def test_no_unreachable_warning_while_the_setpoint_can_still_go_further():
    config = fast_config(cold_target=-40.0, hot_target=50.0, start_leg="cold", overdrive=30.0,
                         panel_min=-45.0, panel_max=55.0)
    controller = SetpointController(config)
    controller.add_sample(0, -32.0)
    controller.update(0, plate=-50.0)
    controller.phase, controller.bias = HOLD, -5.0
    controller.setpoint = controller._hold_setpoint()
    for t in range(30, 3 * 3600, 30):
        controller.add_sample(t, -32.0)
        controller.last_update = t  # no bias corrections: the setpoint stays away from its limits
        assert not controller.update(t, plate=-45.0).warning


# --- runner -----------------------------------------------------------------------------------------------------------


class FakeClock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        self.t += DT
        return self.t


class FakeReader:
    def __init__(self, clock, value=20.0, stale_after=None):
        self.clock = clock
        self.value = value
        self.stale_after = stale_after
        self.calls = 0

    def connect(self):
        pass

    def close(self):
        pass

    def history(self, seconds, sample_interval):
        return []

    def latest(self):
        self.calls += 1
        if self.stale_after is not None and self.calls > self.stale_after:
            return self.clock.t - 10 * 3600, self.value
        return self.clock.t, self.value


class FakeDaq:
    def __init__(self, fail_after=None):
        self.setpoint = 20.0
        self.calls = []
        self.fail_after = fail_after
        self.reads = 0
        self.on_read = None

    async def connect_to_opcua(self):
        self.calls.append("connect")

    async def disconnect_from_opcua(self):
        self.calls.append("disconnect")

    async def get_avg_temperature(self):
        self.reads += 1
        if self.on_read:
            self.on_read(self)
        if self.fail_after is not None and self.reads > self.fail_after:
            raise ConnectionError("PLC unreachable")
        return 20.0

    async def get_temperature_setpoint(self):
        return self.setpoint

    async def set_temperature_setpoint(self, value):
        self.calls.append(("set", value))
        self.setpoint = value

    async def enable_temperature_ctrl(self):
        self.calls.append("enable")

    async def disable_temperature_ctrl(self):
        self.calls.append("disable")


@pytest.fixture
def storage(tmp_path):
    return tmp_path


def make_runner(daq, reader, clock, output_dir, **kwargs):
    config = CyclingConfig(poll_interval=0.0, **kwargs)
    return ThermalCycleRunner(
        config, reader=reader, daq=daq, clock=clock, send_metrics=False, output_dir=output_dir
    )


def test_runner_writes_setpoint_then_enables_and_disables_on_stop(storage):
    clock = FakeClock()
    daq = FakeDaq()
    runner = make_runner(daq, FakeReader(clock), clock, storage)
    daq.on_read = lambda d: runner.stop_event.set() if d.reads >= 3 else None

    assert asyncio.run(runner.run()) == "stopped"
    assert daq.calls[:3] == ["connect", ("set", 75.0), "enable"]
    assert daq.calls[-2:] == ["disable", "disconnect"]
    assert runner.csv_path.exists()


def test_runner_dry_run_never_writes(storage):
    clock = FakeClock()
    daq = FakeDaq()
    runner = make_runner(daq, FakeReader(clock), clock, storage, dry_run=True)
    daq.on_read = lambda d: runner.stop_event.set() if d.reads >= 3 else None

    assert asyncio.run(runner.run()) == "stopped"
    assert daq.calls == ["connect", "disconnect"]


def test_runner_stale_sensor_is_a_fault(storage):
    clock = FakeClock()
    daq = FakeDaq()
    runner = make_runner(daq, FakeReader(clock, stale_after=2), clock, storage)

    assert asyncio.run(runner.run()).startswith("fault: No recent TS35 data")
    assert "disable" in daq.calls


def test_runner_opcua_errors_are_a_fault(storage):
    clock = FakeClock()
    daq = FakeDaq(fail_after=2)
    runner = make_runner(daq, FakeReader(clock), clock, storage)

    assert asyncio.run(runner.run()).startswith("fault: Error during update")
    assert "disable" in daq.calls


def test_runner_hard_limit_is_a_fault_without_writing(storage):
    clock = FakeClock()
    daq = FakeDaq()
    runner = make_runner(daq, FakeReader(clock, value=70.0), clock, storage)

    assert asyncio.run(runner.run()).startswith("fault: TS35")
    assert not any(isinstance(c, tuple) for c in daq.calls)
    assert "disable" not in daq.calls  # it never took control, so it leaves the PLC alone


def test_runner_manual_override_leaves_plc_alone(storage):
    clock = FakeClock()
    daq = FakeDaq()

    def someone_changes_setpoint(d):
        if d.reads == 3:
            d.setpoint = 30.0

    daq.on_read = someone_changes_setpoint
    runner = make_runner(daq, FakeReader(clock), clock, storage)

    assert "changed to 30.00" in asyncio.run(runner.run())
    assert "disable" not in daq.calls


def test_run_thermal_cycling_waits_for_the_observation_to_end(monkeypatch):
    """The runner sets `done` before the observation is ended; the CLI must not exit before that."""

    import threading
    import time

    import tvac.thermal_cycling as tc

    class Runner:
        def __init__(self, config, setup=None):
            self.done = threading.Event()
            self.result = "done"

    ended = []

    def run_observed(runner):
        runner.done.set()
        time.sleep(0.5)
        ended.append(True)

    monkeypatch.setattr(tc, "ThermalCycleRunner", Runner)
    monkeypatch.setattr(tc, "_run_observed", run_observed)
    monkeypatch.setattr(tc, "_acquire_lock", lambda: None)
    monkeypatch.setattr(tc, "_release_lock", lambda: None)

    assert run_thermal_cycling(CyclingConfig()) == "done"
    assert ended


def test_runner_logs_unreachable_warning(storage, capsys):
    clock = FakeClock()
    daq = FakeDaq()
    runner = make_runner(daq, FakeReader(clock, value=-32.0), clock, storage, control_sensor="TS01", cold_target=-40.0,
                         hot_target=50.0, start_leg="cold", overdrive=10.0, setpoint_min=-50.0, panel_min=-45.0)
    daq.on_read = lambda d: runner.stop_event.set() if d.reads >= 100 else None

    assert asyncio.run(runner.run()) == "stopped"
    assert "Target unreachable" in capsys.readouterr().out
    assert "Target unreachable" in runner.csv_path.read_text()
    assert "Target unreachable" in runner.status["warning"]


def test_no_unreachable_warning_at_the_start_of_a_leg():
    """At the start of a leg the setpoint jumps to its limit while the panel is still stable from the previous one."""

    config = fast_config(cold_target=-40.0, hot_target=50.0, start_leg="cold", overdrive=30.0, setpoint_min=-70.0,
                         setpoint_max=60.0, panel_min=-45.0, panel_max=55.0)
    controller = SetpointController(config)
    for t in range(0, 3600, 30):
        controller.add_sample(t, 20.0)  # stable, far from the target
    for t in range(3600, 3600 + int(config.stable_window) - 30, 30):
        controller.add_sample(t, 20.0)
        assert not controller.update(t, plate=20.0).warning


def test_runner_finishes_when_closing_the_metrics_sender_fails(storage):
    """`done` must always be set: tvac_ui's Stop and the CLI wait for it."""

    class BrokenSender:
        def send(self, point):
            pass

        def close(self):
            raise ConnectionError("Metrics Hub gone")

    clock = FakeClock()
    daq = FakeDaq()
    runner = make_runner(daq, FakeReader(clock), clock, storage)
    runner._metrics_sender = BrokenSender()
    daq.on_read = lambda d: runner.stop_event.set() if d.reads >= 2 else None

    assert asyncio.run(runner.run()) == "stopped"
    assert runner.done.is_set()
    assert daq.calls[-2:] == ["disable", "disconnect"]


def test_runner_fault_at_start_leaves_the_plc_alone(storage):
    """E.g. QuestDB unreachable: the run never wrote a setpoint, so someone else's temperature control stays on."""

    class UnreachableReader(FakeReader):
        def connect(self):
            raise ConnectionError("QuestDB unreachable")

    clock = FakeClock()
    daq = FakeDaq()
    runner = make_runner(daq, UnreachableReader(clock), clock, storage)

    assert asyncio.run(runner.run()).startswith("fault: ConnectionError")
    assert "disable" not in daq.calls
    assert runner.done.is_set()


def test_runner_disables_control_when_enabling_failed_after_the_first_write(storage):
    """Once a setpoint is written, the run is responsible for the PLC, even if enabling control failed."""

    class EnableFails(FakeDaq):
        async def enable_temperature_ctrl(self):
            raise ConnectionError("PLC unreachable")

    clock = FakeClock()
    daq = EnableFails()
    runner = make_runner(daq, FakeReader(clock), clock, storage)
    daq.on_read = lambda d: runner.stop_event.set() if d.reads >= 3 else None

    assert asyncio.run(runner.run()) == "stopped"
    assert ("set", 75.0) in daq.calls
    assert daq.calls[-2:] == ["disable", "disconnect"]
