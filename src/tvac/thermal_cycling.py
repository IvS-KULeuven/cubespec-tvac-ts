"""Thermal cycling of the TVAC, regulated on a DUT (panel) temperature sensor.

The TVAC PLC regulates on the average of its own plate sensors.  This module adds an outer (cascade) loop that
adjusts the plate setpoint so that a *control sensor* on the DUT (e.g. TS35 on the DT8874) reaches the cycle targets.

Per leg (one hot or cold extreme), the :class:`SetpointController` goes through these phases:

1. ``DRIVE``: plate setpoint at target ± overdrive, to get the panel moving as fast as allowed.
2. ``HOLD``: plate setpoint at target + bias.  Every ``update_interval`` the bias is corrected with the *predicted*
   panel error.  The prediction ``T + tau·dT/dt`` is the temperature the panel is heading to for the current plate
   temperature (first-order lag).  Correcting on that, rather than on the current error, avoids pushing further while
   the panel is still coasting towards the target (no windup / overshoot).
3. ``DWELL``: once the panel is within tolerance, the dwell timer runs.  With ``dwell_when_stable``, the panel must
   also be stable first (rate below ``stable_rate`` over ``stable_window``).  It restarts only when the panel goes
   beyond tolerance + ``dwell_margin`` (hysteresis).  After ``dwell`` the bias is remembered for the next leg in the
   same direction.

Corrections are limited to ``max_step`` (< 2.5 K), so the PLC PIDs stay in their smooth PI regime instead of
switching to full power.

With :data:`PLATE_SENSOR` as control sensor, there is no outer loop: the plate setpoint is the target itself (the
default TVAC behaviour), and only the stabilisation, dwell and cycle sequencing is done here.

The control sensor is read from QuestDB (the data Grafana shows).  The setpoint is written directly to the PLC over
OPC-UA with :class:`egse.ivs.tvac.tvac_acs.ThermalVacDaq`, because the TVAC control server blocks setpoint commands
while it is scanning.

The configuration comes from the ``thermal_cycling`` block in the setup (``setup.gse.tvac.thermal_cycling``), with
the defaults from :class:`CyclingConfig`, and can be overridden per run.

Use :func:`start_thermal_cycling`, :func:`stop_thermal_cycling` and :func:`get_thermal_cycling_status` (background
thread, used by the ``tvac_ui`` tab), or :func:`run_thermal_cycling` (blocking, used by the ``thermal_cycle`` CLI).
"""

import asyncio
import csv
import dataclasses
import datetime
import logging
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from egse.env import get_data_storage_location
from egse.setup import Setup, load_setup
from egse.system import format_datetime

LOGGER = logging.getLogger("tvac.thermal_cycling")

MEASUREMENT = "thermal_cycling"

HOT = +1
COLD = -1

DRIVE = "DRIVE"
HOLD = "HOLD"
DWELL = "DWELL"
DONE = "DONE"

PLATE_SENSOR = "TVAC_PLATE"  # control on the average of the TVAC plate sensors, i.e. what the PLC regulates on
PLATE_TABLE = "TVAC"  # QuestDB table and column of the plate average, as written by the TVAC control server
PLATE_COLUMN = "average_temperature"


@dataclass
class CyclingConfig:
    """Parameters of a thermal-cycling run.  Temperatures in °C, differences in K, times in seconds."""

    control_sensor: str = "TS35"  # CGSE mnemonic from the telemetry dictionary, or PLATE_SENSOR
    hot_target: float = 60.0
    cold_target: float = -40.0
    n_cycles: int = 8
    start_leg: str = "hot"  # "hot" or "cold"

    tolerance: float = 1.0  # |panel - target| to count as "at temperature"
    dwell_margin: float = 0.2  # a dwell is only interrupted beyond tolerance + this, so noise at the edge is ignored
    stable_rate: float = 1.0  # [K/h] max |rate| over stable_window to count as stabilised
    stable_window: float = 1800.0
    dwell: float = 3600.0  # time at temperature
    dwell_when_stable: bool = False  # start the dwell only once the panel is also stable (see stable_rate)

    overdrive: float = 15.0  # max |plate setpoint - target|
    approach_band: float = 2.0  # leave DRIVE when the panel is this close to the target, or ...
    drive_lead: float = 1800.0  # ... when it would reach the target within this time at the current rate
    tau: float = 1800.0  # panel lag time constant (fits of TS35 vs plate: 22-33 min on the 23/09 and 24/09/2026 runs)
    initial_bias: float = 3.0  # |bias| when entering HOLD, until a bias has been learned for that direction
    # (when the plate temperature is known, the measured plate - panel offset is used instead, see _initial_bias)
    ki: float = 0.5  # fraction of the predicted error added to the bias per update
    max_step: float = 1.5  # max bias correction per update (PLC goes full power for errors > 2.5 K)
    deadband: float = 0.3  # no correction for smaller predicted errors
    update_interval: float = 600.0
    overshoot_limit: float = 1.5  # past the target by more than this: bias reset to 0 at once

    rate_window: float = 600.0  # window for the rate estimate
    poll_interval: float = 30.0

    panel_min: float = -45.0  # hard limits on the control sensor: beyond -> fault
    panel_max: float = 65.0
    fault_timeout: float = 120.0  # no valid sensor data / OPC-UA errors for this long -> fault
    override_tolerance: float = 0.25  # PLC setpoint differs from ours by more -> someone else changed it
    setpoint_min: float = -70.0  # plate setpoint limits (the PLC interface clamps to the ThermalVac settings)
    setpoint_max: float = 80.0

    dry_run: bool = False  # compute and log, but never write to the PLC

    @classmethod
    def from_setup(cls, setup: Setup | None = None, **overrides) -> "CyclingConfig":
        """Creates the configuration from the defaults, `setup.gse.tvac.thermal_cycling` and the given overrides.

        Overrides with value None are ignored.
        """

        setup = setup or load_setup()
        values = {}
        try:
            values.update({str(k): v for k, v in setup.gse.tvac.thermal_cycling.items()})
        except (AttributeError, KeyError):
            pass
        values.update({k: v for k, v in overrides.items() if v is not None})

        names = {f.name for f in dataclasses.fields(cls)}
        unknown = set(values) - names
        if unknown:
            raise ValueError(f"Unknown thermal cycling parameter(s): {', '.join(sorted(unknown))}")

        config = cls(**values)
        config.validate()
        return config

    def validate(self) -> None:
        if self.start_leg not in ("hot", "cold"):
            raise ValueError(f"start_leg must be 'hot' or 'cold', not {self.start_leg!r}")
        if self.hot_target <= self.cold_target:
            raise ValueError(f"hot_target ({self.hot_target}) must be above cold_target ({self.cold_target})")
        if not self.panel_min < self.cold_target < self.hot_target < self.panel_max:
            raise ValueError("The targets must lie strictly within [panel_min, panel_max]")
        if self.dwell_margin < 0:
            raise ValueError("dwell_margin must not be negative")
        if self.n_cycles < 1:
            raise ValueError("n_cycles must be at least 1")
        if not 0 < self.max_step < 2.5:
            raise ValueError("max_step must be in ]0, 2.5[ K, to keep the PLC out of its full-power regime")
        if self.overdrive < self.initial_bias:
            raise ValueError("overdrive must be at least initial_bias")
        if not (self.setpoint_min <= self.cold_target and self.hot_target <= self.setpoint_max):
            raise ValueError("The targets must lie within [setpoint_min, setpoint_max]")

    def legs(self) -> list[tuple[int, int, float]]:
        """Returns the list of legs as (cycle number, direction, target)."""

        first, second = (HOT, COLD) if self.start_leg == "hot" else (COLD, HOT)
        targets = {HOT: self.hot_target, COLD: self.cold_target}

        return [(cycle, d, targets[d]) for cycle in range(1, self.n_cycles + 1) for d in (first, second)]


def linear_rate(samples: list[tuple[float, float]], now: float, window: float) -> float | None:
    """Returns the slope [K/s] of a linear fit to the samples in the last `window` seconds.

    Returns None when the samples don't cover at least half the window or there are fewer than 5 of them.
    """

    selected = [(t, v) for t, v in samples if now - window <= t <= now]
    if len(selected) < 5 or selected[-1][0] - selected[0][0] < window / 2:
        return None

    n = len(selected)
    mean_t = sum(t for t, _ in selected) / n
    mean_v = sum(v for _, v in selected) / n
    sxx = sum((t - mean_t) ** 2 for t, _ in selected)
    sxy = sum((t - mean_t) * (v - mean_v) for t, v in selected)

    return sxy / sxx if sxx > 0 else None


@dataclass
class Decision:
    """Outcome of one controller update."""

    setpoint: float  # plate setpoint the PLC should have
    write: bool  # True when the setpoint has to be (re-)written now
    phase: str
    cycle: int
    direction: int
    target: float
    bias: float
    rate: float | None  # [K/s]
    predicted: float | None
    event: str = ""  # human-readable description of what changed, if anything
    fault: str = ""  # non-empty: stop and disable temperature control
    warning: str = ""  # non-empty: something needs attention, the run continues


class SetpointController:
    """Outer-loop state machine: from control-sensor samples to plate setpoints.  No I/O, so it can be tested."""

    def __init__(self, config: CyclingConfig):
        self.config = config
        self.legs = config.legs()
        self.leg_index = 0
        self.phase = DRIVE
        self.bias = 0.0
        self.learned_bias: dict[int, float] = {}
        self.samples: list[tuple[float, float]] = []
        self.last_update = None
        self.dwell_start = None
        self.setpoint = None
        self.direct = config.control_sensor == PLATE_SENSOR  # no outer loop, the PLC regulates on this sensor
        self.unreachable_warned = False  # "target unreachable" warning given for the current leg
        self.leg_start = None  # time the current leg started

    @property
    def cycle(self) -> int:
        return self.legs[min(self.leg_index, len(self.legs) - 1)][0]

    @property
    def direction(self) -> int:
        return self.legs[min(self.leg_index, len(self.legs) - 1)][1]

    @property
    def target(self) -> float:
        return self.legs[min(self.leg_index, len(self.legs) - 1)][2]

    def add_sample(self, timestamp: float, value: float) -> None:
        """Adds a control-sensor sample (UNIX time, °C) to the history used for the rate estimates."""

        if self.samples and timestamp <= self.samples[-1][0]:
            return
        self.samples.append((timestamp, value))

        keep = max(self.config.rate_window, self.config.stable_window) * 1.5
        while self.samples and self.samples[0][0] < timestamp - keep:
            self.samples.pop(0)

    def _clamp_bias(self, bias: float) -> float:
        return max(-self.config.overdrive, min(self.config.overdrive, bias))

    def _limit(self, setpoint: float) -> float:
        return max(self.config.setpoint_min, min(self.config.setpoint_max, setpoint))

    def _hold_setpoint(self) -> float:
        return self._limit(self.target + self.bias)

    def _drive_setpoint(self) -> float:
        return self._limit(self.target if self.direct else self.target + self.direction * self.config.overdrive)

    def _initial_bias(self, panel: float, plate: float | None, predicted: float | None, now: float) -> float:
        """Bias when entering HOLD, until one has been learned for this direction.

        The plate - panel offset is what the bias has to compensate.  When the panel is already at the target and
        stable, it's the measured offset.  Otherwise it's the offset to the predicted panel temperature, i.e. where the
        panel is heading for the current plate temperature (the offset can be large, e.g. 18 K at -50 °C on the plate).
        It is never taken against the direction of the leg.  Without a plate temperature: the default initial_bias.
        """

        s = self.direction
        if self.direct:
            return 0.0
        if s in self.learned_bias:
            return self.learned_bias[s]
        if plate is not None and abs(panel - self.target) <= self.config.tolerance:
            stable_rate = linear_rate(self.samples, now, self.config.stable_window)
            if stable_rate is not None and abs(stable_rate) * 3600 <= self.config.stable_rate:
                return plate - panel
        if plate is not None and predicted is not None:
            return s * max(0.0, s * (plate - predicted))
        return s * self.config.initial_bias

    def _unreachable(self, panel: float, now: float) -> str:
        """Warning when the plate setpoint is at its limit while the panel is stable, but not at the target."""

        cfg = self.config
        if self.direct or self.setpoint is None or abs(panel - self.target) <= cfg.tolerance:
            return ""
        if self.leg_start is None or now - self.leg_start < cfg.stable_window:
            return ""  # "stable" would still be about the previous leg
        limit = cfg.setpoint_max if self.direction == HOT else cfg.setpoint_min
        if abs(self.setpoint - limit) > 1e-6 and abs(self.setpoint - self.target) < cfg.overdrive - 1e-6:
            return ""  # the setpoint can still go further
        stable_rate = linear_rate(self.samples, now, cfg.stable_window)
        if stable_rate is None or abs(stable_rate) * 3600 > cfg.stable_rate:
            return ""
        return (
            f"Target unreachable: {cfg.control_sensor} stable at {panel:.2f} °C (target {self.target} °C) with the "
            f"plate setpoint at its limit ({self.setpoint:.2f} °C); change setpoint_min/max, overdrive or the target"
        )

    def update(self, now: float, plate: float | None = None) -> Decision:
        """Evaluates the latest sample and returns the setpoint the PLC should have.

        `plate` is the current plate average [°C], if known.  It is used to start from the measured plate - panel
        offset when a leg starts with the panel already at the target.
        """

        cfg = self.config
        events = []
        write = False

        if not self.samples:
            raise ValueError("No control-sensor samples yet")

        panel = self.samples[-1][1]
        rate = linear_rate(self.samples, now, cfg.rate_window)
        predicted = panel + cfg.tau * rate if rate is not None else None

        warnings = []

        def decision(event: str = "", fault: str = "") -> Decision:
            return Decision(
                setpoint=self.setpoint,
                write=write,
                phase=self.phase,
                cycle=self.cycle,
                direction=self.direction,
                target=self.target,
                bias=self.bias,
                rate=rate,
                predicted=predicted,
                event="; ".join(events + ([event] if event else [])),
                fault=fault,
                warning="; ".join(warnings),
            )

        if self.phase == DONE:
            return decision()

        if not cfg.panel_min <= panel <= cfg.panel_max:
            return decision(fault=f"{cfg.control_sensor} = {panel:.2f} °C outside [{cfg.panel_min}, {cfg.panel_max}]")

        s = self.direction
        target = self.target

        if self.setpoint is None:
            self.setpoint = self._drive_setpoint()
            self.leg_start = now
            write = True
            events.append(f"Cycle {self.cycle}, {'hot' if s == HOT else 'cold'} leg to {target} °C: drive")

        # Overshoot guard: the panel went past the target, stop pushing at once

        overshoot = s * (panel - target) > cfg.overshoot_limit
        if overshoot and (self.phase == DRIVE or s * self.bias > 0):
            self.bias = 0.0
            self.phase = HOLD if self.phase == DRIVE else self.phase
            self.setpoint = self._hold_setpoint()
            self.last_update = now
            write = True
            events.append(f"Overshoot ({panel:.2f} °C): bias reset to 0")

        if self.phase in (DRIVE, HOLD):
            unreachable = self._unreachable(panel, now)
            if unreachable and not self.unreachable_warned:  # once per leg
                warnings.append(unreachable)
                self.unreachable_warned = True

        if self.phase == DRIVE:
            near = s * (target - panel) <= cfg.approach_band
            arriving = rate is not None and s * (target - (panel + cfg.drive_lead * rate)) <= 0
            if near or arriving:
                self.phase = HOLD
                self.bias = self._clamp_bias(self._initial_bias(panel, plate, predicted, now))
                self.setpoint = self._hold_setpoint()
                self.last_update = now
                write = True
                events.append(f"Hold, bias {self.bias:+.2f} K")
            return decision()

        # HOLD / DWELL: slow bias corrections on the predicted error

        if not self.direct and predicted is not None and now - self.last_update >= cfg.update_interval:
            error = target - predicted
            if abs(error) > cfg.deadband:
                step = max(-cfg.max_step, min(cfg.max_step, cfg.ki * error))
                new_bias = self._clamp_bias(self.bias + step)
                if new_bias != self.bias:
                    self.bias = new_bias
                    self.setpoint = self._hold_setpoint()
                    write = True
                    events.append(f"Bias {self.bias:+.2f} K (predicted {predicted:.2f} °C)")
            self.last_update = now

        at_temperature = abs(panel - target) <= cfg.tolerance

        if self.phase == HOLD and at_temperature:
            if cfg.dwell_when_stable:
                stable_rate = linear_rate(self.samples, now, cfg.stable_window)
                if stable_rate is not None and abs(stable_rate) * 3600 <= cfg.stable_rate:
                    self.phase = DWELL
                    self.dwell_start = now
                    events.append(f"Stabilised at {panel:.2f} °C, dwell {cfg.dwell / 60:.0f} min")
            else:
                self.phase = DWELL
                self.dwell_start = now
                events.append(f"Within {cfg.tolerance:g} K at {panel:.2f} °C, dwell {cfg.dwell / 60:.0f} min")

        elif self.phase == DWELL:
            if abs(panel - target) > cfg.tolerance + cfg.dwell_margin:
                self.phase = HOLD
                self.dwell_start = None
                events.append(f"Left tolerance ({panel:.2f} °C) during dwell, restarting stabilisation")
            elif now - self.dwell_start >= cfg.dwell:
                self.learned_bias[s] = self.bias
                self.leg_index += 1
                if self.leg_index >= len(self.legs):
                    self.leg_index = len(self.legs) - 1
                    self.phase = DONE
                    events.append("All cycles done")
                else:
                    self.phase = DRIVE
                    self.dwell_start = None
                    self.bias = 0.0
                    self.unreachable_warned = False
                    self.leg_start = now
                    s = self.direction
                    self.setpoint = self._drive_setpoint()
                    write = True
                    leg = "hot" if s == HOT else "cold"
                    events.append(f"Dwell done. Cycle {self.cycle}, {leg} leg to {self.target} °C: drive")

        return decision()


class QuestDBSensorReader:
    """Reads a housekeeping parameter from QuestDB, as written by the Metrics Hub.

    The table is the storage mnemonic of the parameter in the telemetry dictionary of the setup, the column is the
    CGSE mnemonic in lower case.  :data:`PLATE_SENSOR` is the plate average from the TVAC control server, which is not
    in the telemetry dictionary.  The connection uses the same `CGSE_QUESTDB_*` environment variables as the Metrics
    Hub.
    """

    def __init__(self, hk_name: str, setup: Setup | None = None):
        from egse.env import int_env, str_env
        from egse.plugins.metrics.questdb import QuestDBRepository

        self.hk_name = hk_name
        if hk_name == PLATE_SENSOR:
            self.table, self.column = PLATE_TABLE, PLATE_COLUMN
        else:
            setup = setup or load_setup()
            tm_dictionary = setup.telemetry.dictionary
            rows = tm_dictionary[tm_dictionary["CGSE mnemonic"] == hk_name]
            if len(rows) == 0:
                raise ValueError(f"{hk_name} is not in the telemetry dictionary of setup {setup.get_id()}")
            self.table = str(rows["Storage mnemonic"].iloc[0])
            self.column = hk_name.lower()
        self.repository = QuestDBRepository(
            host=str_env("CGSE_QUESTDB_HOST", "localhost"),
            port=int_env("CGSE_QUESTDB_PORT", 8812),
            database=str_env("CGSE_QUESTDB_DATABASE", "qdb"),
            user=str_env("CGSE_QUESTDB_USER", "admin"),
            password=str_env("CGSE_QUESTDB_PASSWORD", "quest"),
        )

    def connect(self) -> None:
        self.repository.connect()

    def close(self) -> None:
        self.repository.close()

    @staticmethod
    def _to_unix(timestamp: datetime.datetime) -> float:
        # QuestDB returns naive UTC timestamps
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=datetime.timezone.utc)
        return timestamp.timestamp()

    def history(self, seconds: float, sample_interval: int) -> list[tuple[float, float]]:
        """Returns (UNIX time, value) for the last `seconds`, one (last) value per `sample_interval` seconds."""

        rows = self.repository.query(
            f'SELECT timestamp, last("{self.column}") AS value FROM "{self.table}" '
            f"WHERE timestamp > dateadd('s', -{int(seconds)}, now()) AND \"{self.column}\" != null "
            f"SAMPLE BY {int(sample_interval)}s ALIGN TO CALENDAR"
        )
        return [(self._to_unix(row["timestamp"]), float(row["value"])) for row in rows if row["value"] is not None]

    def latest(self) -> tuple[float, float] | None:
        """Returns (UNIX time, value) of the most recent sample of the last 10 minutes, None if there is none."""

        rows = self.repository.query(
            f'SELECT timestamp, "{self.column}" AS value FROM "{self.table}" '
            f"WHERE timestamp > dateadd('m', -10, now()) AND \"{self.column}\" != null LIMIT -1"
        )
        if not rows:
            return None
        return self._to_unix(rows[-1]["timestamp"]), float(rows[-1]["value"])


def _round(value: float | None, digits: int = 2) -> float | None:
    return round(value, digits) if value is not None else None


def _default_daq():
    from egse.ivs.tvac.tvac_acs import ThermalVacDaq

    return ThermalVacDaq()


class ThermalCycleRunner:
    """Runs the thermal cycling: reads the control sensor, updates the controller and writes the PLC setpoint.

    Ends when all cycles are done, when stop is requested, or on a fault.  In all these cases temperature control is
    disabled on the PLC, except when someone else changed the setpoint (manual override) or when the run ended before
    it wrote its first setpoint (e.g. QuestDB unreachable at the start): then the PLC is left alone.
    """

    def __init__(
        self,
        config: CyclingConfig,
        setup: Setup | None = None,
        reader=None,
        daq=None,
        clock=time.time,
        send_metrics: bool = True,
        output_dir: Path | None = None,
    ):
        self.config = config
        self.send_metrics = send_metrics
        self.controller = SetpointController(config)
        self.reader = reader if reader is not None else QuestDBSensorReader(config.control_sensor, setup=setup)
        self.daq = daq if daq is not None else _default_daq()
        self.clock = clock
        self.stop_event = threading.Event()

        self.output_dir = output_dir or Path(get_data_storage_location()) / "thermal_cycling"
        self.done = threading.Event()  # set when run() has completely finished (incl. disabling temperature control)
        self.csv_path = None
        self.status: dict[str, Any] = {"state": "not started"}
        self.result = ""

        self._last_written = None
        self._took_control = False  # a setpoint was written: from then on, temperature control is disabled at the end
        self._last_warning = ""
        self._last_sample_time = None
        self._first_problem_time = None
        self._metrics_sender = None

    # --- logging ---------------------------------------------------------------------------------------------------

    def _log(self, message: str, level: int = logging.INFO) -> None:
        LOGGER.log(level, message)
        print(f"[thermal cycling {format_datetime()}] {message}")

    def _open_outputs(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.csv_path = self.output_dir / f"thermal_cycling_{format_datetime(fmt='%Y%m%d_%H%M%S')}.csv"
        with open(self.csv_path, "w", newline="") as fd:
            csv.writer(fd).writerow(
                ["timestamp", "cycle", "direction", "target", "phase", "sensor", "rate_K_per_h", "predicted",
                 "plate_avg", "plc_setpoint", "setpoint", "bias", "event"]
            )

        if not self.send_metrics:
            return

        try:
            from egse.metricshub.client import MetricsHubSender

            self._metrics_sender = MetricsHubSender()
            self._metrics_sender.connect()
        except Exception as exc:  # noqa
            self._log(f"No metrics will be sent to the Metrics Hub: {exc!r}", logging.WARNING)
            self._metrics_sender = None

    def _record(self, decision: Decision, sensor: float, plate_avg, plc_setpoint) -> None:
        rate_per_hour = decision.rate * 3600 if decision.rate is not None else None
        with open(self.csv_path, "a", newline="") as fd:
            csv.writer(fd).writerow(
                [format_datetime(), decision.cycle, decision.direction, decision.target, decision.phase, sensor,
                 rate_per_hour, decision.predicted, plate_avg, plc_setpoint, decision.setpoint, decision.bias,
                 "; ".join(x for x in (decision.event, decision.warning, decision.fault) if x)]
            )

        if self._metrics_sender is not None:
            try:
                from egse.metrics import DataPoint
                from egse.settings import get_site_id

                point = (
                    DataPoint.measurement(MEASUREMENT)
                    .tag("site_id", get_site_id())
                    .tag("dry_run", str(self.config.dry_run).lower())
                )
                fields = {
                    "cycle": decision.cycle,
                    "direction": decision.direction,
                    "target": decision.target,
                    "phase": decision.phase,
                    "sensor": sensor,
                    "rate": rate_per_hour,
                    "predicted": decision.predicted,
                    "setpoint": decision.setpoint,
                    "bias": decision.bias,
                }
                for name, value in fields.items():
                    if value is not None:
                        point.field(name, value)
                self._metrics_sender.send(point)
            except Exception as exc:  # noqa
                LOGGER.debug(f"Failed to send thermal cycling metrics: {exc!r}")

    # --- PLC -------------------------------------------------------------------------------------------------------

    async def _write_setpoint(self, setpoint: float) -> None:
        if self.config.dry_run:
            self._log(f"[dry run] would set the plate setpoint to {setpoint:.2f} °C")
        else:
            await self.daq.set_temperature_setpoint(setpoint)
        self._last_written = setpoint
        self._took_control = True

    async def _disable_temperature_control(self) -> None:
        if self.config.dry_run:
            self._log("[dry run] would disable temperature control")
            return
        try:
            await self.daq.disable_temperature_ctrl()
            self._log("Temperature control disabled")
        except Exception as exc:  # noqa
            self._log(f"FAILED TO DISABLE TEMPERATURE CONTROL: {exc!r} -- check the TVAC!", logging.CRITICAL)

    # --- main loop -------------------------------------------------------------------------------------------------

    def _problem(self, now: float, message: str) -> str:
        """Registers a data/communication problem; returns a fault message when it lasts longer than fault_timeout."""

        if self._first_problem_time is None:
            self._first_problem_time = now
            self._log(message, logging.WARNING)
        if now - self._first_problem_time > self.config.fault_timeout:
            return f"{message} (for more than {self.config.fault_timeout:.0f} s)"
        return ""

    async def _sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while not self.stop_event.is_set() and time.monotonic() < end:
            await asyncio.sleep(min(1.0, end - time.monotonic()))

    async def run(self) -> str:
        """Runs until done, stopped or faulted, and returns the reason it ended."""

        cfg = self.config
        self._open_outputs()
        self._log(f"Thermal cycling with {cfg.control_sensor}: {cfg}")
        self._log(f"Log file: {self.csv_path}")

        disable_at_end = True
        try:
            self.reader.connect()
            history = self.reader.history(max(cfg.rate_window, cfg.stable_window), int(cfg.poll_interval))
            for timestamp, value in history:
                self.controller.add_sample(timestamp, value)
            await self.daq.connect_to_opcua()

            first = True
            while True:
                if self.stop_event.is_set():
                    self.result = "stopped"
                    break

                now = self.clock()
                fault = ""
                decision = None
                try:
                    sample = self.reader.latest()
                    plate_avg = await self.daq.get_avg_temperature()
                    plc_setpoint = await self.daq.get_temperature_setpoint()

                    if sample is None or now - sample[0] > cfg.fault_timeout:
                        fault = self._problem(now, f"No recent {cfg.control_sensor} data")
                    else:
                        if (
                            self._last_written is not None
                            and not cfg.dry_run
                            and abs(plc_setpoint - self._last_written) > cfg.override_tolerance
                        ):
                            self.result = (
                                f"stopped: the PLC setpoint was changed to {plc_setpoint:.2f} °C by someone else "
                                f"(expected {self._last_written:.2f} °C); temperature control left as it is"
                            )
                            disable_at_end = False
                            break

                        self.controller.add_sample(*sample)
                        decision = self.controller.update(now, plate=plate_avg)
                        fault = decision.fault
                        if decision.write and not fault:
                            await self._write_setpoint(decision.setpoint)
                            if first and not cfg.dry_run:
                                await self.daq.enable_temperature_ctrl()
                                self._log("Temperature control enabled")
                            first = False
                        if decision.event:
                            self._log(decision.event)
                        if decision.warning:
                            self._log(decision.warning, logging.WARNING)
                            self._last_warning = f"{format_datetime()}: {decision.warning}"
                        self._record(decision, sample[1], plate_avg, plc_setpoint)
                        self.status = {
                            "state": decision.phase,
                            "cycle": f"{decision.cycle}/{cfg.n_cycles}",
                            "target": decision.target,
                            cfg.control_sensor: _round(sample[1]),
                            "rate [K/h]": _round(decision.rate * 3600 if decision.rate is not None else None),
                            "predicted": _round(decision.predicted),
                            "plate avg": _round(plate_avg),
                            "setpoint": _round(decision.setpoint),
                            "bias": _round(decision.bias),
                            "dry run": cfg.dry_run,
                            "warning": self._last_warning or "-",
                            "log": str(self.csv_path),
                        }
                        if not fault:
                            self._first_problem_time = None
                except Exception as exc:  # noqa
                    fault = self._problem(now, f"Error during update: {exc!r}")

                if fault:
                    self.result = f"fault: {fault}"
                    break

                if decision is not None and decision.phase == DONE:
                    self.result = "done"
                    break

                await self._sleep(cfg.poll_interval)

        except Exception as exc:  # noqa
            self.result = f"fault: {exc!r}"

        finally:
            level = logging.INFO if self.result in ("done", "stopped") else logging.ERROR
            self._log(f"Thermal cycling ended: {self.result}", level)
            if disable_at_end and self._took_control:
                await self._disable_temperature_control()
            elif not self._took_control:
                self._log("No setpoint was written, temperature control left as it is")
            self.status = {**self.status, "state": "ended", "result": self.result}
            try:
                await self.daq.disconnect_from_opcua()
            except Exception:  # noqa
                pass
            try:
                self.reader.close()
            except Exception:  # noqa
                pass
            if self._metrics_sender is not None:
                try:
                    self._metrics_sender.close()
                except Exception:  # noqa
                    pass
            self.done.set()

        return self.result


# ---------------------------------------------------------------------------------------------------------------------
# Session management: one run at a time, across processes (lock file) and within the tvac_ui kernel (thread)
# ---------------------------------------------------------------------------------------------------------------------

_runner: ThermalCycleRunner | None = None
_thread: threading.Thread | None = None
_session_lock = threading.RLock()


def _lock_file() -> Path:
    return Path(get_data_storage_location()) / "thermal_cycling" / "thermal_cycling.lock"


def _stop_file() -> Path:
    return Path(get_data_storage_location()) / "thermal_cycling" / "STOP"


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _running_pid() -> int | None:
    """Returns the PID of the process running a thermal cycling, None if there is none."""

    try:
        pid = int(_lock_file().read_text().strip())
    except (FileNotFoundError, ValueError):
        return None
    return pid if _pid_alive(pid) else None


def _acquire_lock() -> None:
    pid = _running_pid()
    if pid is not None:
        raise RuntimeError(f"A thermal cycling is already running (PID {pid})")
    _lock_file().parent.mkdir(parents=True, exist_ok=True)
    _lock_file().write_text(str(os.getpid()))
    _stop_file().unlink(missing_ok=True)


def _release_lock() -> None:
    try:
        if int(_lock_file().read_text().strip()) == os.getpid():
            _lock_file().unlink()
    except (FileNotFoundError, ValueError):
        pass


async def _run_with_stop_file(runner: ThermalCycleRunner) -> str:
    """Runs the runner, and also stops it when the stop file appears (stop requested from another process)."""

    async def watch_stop_file():
        while not runner.stop_event.is_set():
            if _stop_file().exists():
                _stop_file().unlink(missing_ok=True)
                runner.stop_event.set()
            await asyncio.sleep(2.0)

    watcher = asyncio.create_task(watch_stop_file())
    try:
        return await runner.run()
    finally:
        watcher.cancel()


def _run_observed(runner: ThermalCycleRunner) -> str:
    """Runs the runner inside an observation, unless one is already running or it is a dry run."""

    from egse.observation import end_observation, start_observation

    cfg = runner.config
    if cfg.dry_run:
        return asyncio.run(_run_with_stop_file(runner))

    observation = False
    try:
        start_observation(
            f"Thermal cycling: {cfg.n_cycles} cycles {cfg.cold_target}/{cfg.hot_target} °C on {cfg.control_sensor}",
            derive_parent_function_call=False,
        )
        observation = True
    except Exception as exc:  # noqa
        runner._log(f"Running without a new observation: {exc}", logging.WARNING)

    try:
        return asyncio.run(_run_with_stop_file(runner))
    finally:
        if observation:
            try:
                end_observation()
            except Exception as exc:  # noqa
                runner._log(f"Failed to end the observation: {exc}", logging.WARNING)


def run_thermal_cycling(config: CyclingConfig, setup: Setup | None = None) -> str:
    """Runs a thermal cycling in the foreground (blocking).  Ctrl+C stops it cleanly."""

    _acquire_lock()
    try:
        runner = ThermalCycleRunner(config, setup=setup)
        thread = threading.Thread(target=_run_observed, args=(runner,), name="thermal-cycling", daemon=True)
        thread.start()

        # Wait on the `done` event rather than joining the thread: a KeyboardInterrupt during Thread.join() can make
        # later joins return early, and the process would then exit before temperature control is disabled.
        while not runner.done.is_set():
            try:
                runner.done.wait(timeout=1.0)
                if not thread.is_alive() and not runner.done.is_set():
                    break  # the thread died before run() started (e.g. failed to start an observation)
            except KeyboardInterrupt:
                runner._log("Stop requested (Ctrl+C), finishing up...")
                runner.stop_event.set()

        # `done` is set before the observation is ended; the thread is a daemon, so wait for it or it never ends
        thread.join(timeout=30.0)
        return runner.result
    finally:
        _release_lock()


def start_thermal_cycling(config: CyclingConfig, setup: Setup | None = None) -> None:
    """Starts a thermal cycling in a background thread."""

    global _runner, _thread

    with _session_lock:
        if _thread is not None and _thread.is_alive():
            print("Thermal cycling is already running.")
            return

        _acquire_lock()
        try:
            runner = ThermalCycleRunner(config, setup=setup)
        except Exception:
            _release_lock()
            raise

        def target():
            try:
                _run_observed(runner)
            finally:
                _release_lock()

        _runner = runner
        _thread = threading.Thread(target=target, name="thermal-cycling", daemon=True)
        _thread.start()

    print(f"Thermal cycling started, log files in {runner.output_dir}")


def stop_thermal_cycling(wait: float = 60.0) -> None:
    """Stops the running thermal cycling (in this process or in another one); temperature control is disabled."""

    with _session_lock:
        runner, thread = _runner, _thread

    if thread is not None and thread.is_alive():
        runner.stop_event.set()
        runner.done.wait(timeout=wait)
        print(f"Thermal cycling: {runner.result or 'stop requested'}")
        return

    pid = _running_pid()
    if pid is None:
        print("No thermal cycling is running.")
        return

    _stop_file().touch()
    print(f"Stop requested for the thermal cycling running in process {pid}.")


def get_thermal_cycling_status() -> dict[str, Any] | str:
    """Returns the status of the thermal cycling in this process, or the last log line of one in another process."""

    with _session_lock:
        runner, thread = _runner, _thread

    if runner is not None and (thread.is_alive() or runner.result):
        return runner.status

    pid = _running_pid()
    if pid is None:
        return "Not running"

    logs = sorted(_lock_file().parent.glob("thermal_cycling_*.csv"))
    if not logs:
        return f"Running in process {pid}"
    with open(logs[-1]) as fd:
        rows = list(csv.DictReader(fd))
    return {"process": pid, "log": str(logs[-1]), **(rows[-1] if rows else {})}
