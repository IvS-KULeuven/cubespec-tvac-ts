from pathlib import Path

from egse.setup import load_setup
from gui_executor.exec import exec_ui
from gui_executor.utypes import Callback

from tvac.tasks.tvac.thermal_cycling import (
    cold_target,
    control_sensors,
    dwell_minutes,
    dwell_tolerance,
    hot_target,
    n_cycles,
    overdrive,
    sensor_max,
    sensor_min,
    start_legs,
)
from tvac.thermal_cycling import (
    CyclingConfig,
    get_thermal_cycling_status,
    start_thermal_cycling,
    stop_thermal_cycling,
)

UI_MODULE_DISPLAY_NAME = "1 - Thermal cycling"
HERE = Path(__file__).parent.parent.resolve()
ICON_PATH = HERE / "icons/"


@exec_ui(display_name="Start", use_kernel=True)
def start(
    control_sensor: Callback(control_sensors, name="Control sensor") = None,
    cold: Callback(cold_target, name="Cold target (min.) [°C]") = None,
    hot: Callback(hot_target, name="Hot target (max.) [°C]") = None,
    cycles: Callback(n_cycles, name="Number of cycles") = None,
    dwell: Callback(dwell_minutes, name="Dwell [min]") = None,
    tolerance: Callback(dwell_tolerance, name="Dwell tolerance ± [K]") = None,
    first_leg: Callback(start_legs, name="Start with") = None,
    dwell_when_stable: bool = False,
    limit_min: Callback(sensor_min, name="Safety limit min. [°C]") = None,
    limit_max: Callback(sensor_max, name="Safety limit max. [°C]") = None,
    max_overdrive: Callback(overdrive, name="Max. overdrive [K]") = None,
    dry_run: bool = False,
) -> None:
    """Starts thermal cycling, regulating the TVAC plate setpoint on the given control sensor.

    The defaults come from the `thermal_cycling` block of the TVAC in the setup.  The run continues in the background;
    use "Status" to follow it and "Stop" to end it.  When it ends (done, stopped or on a fault), the PLC temperature
    control is disabled (unless the run ended before it wrote its first setpoint).  Closing tvac_ui ends a run without
    disabling temperature control.

    Args:
        control_sensor: Temperature sensor (telemetry dictionary mnemonic) that must reach the targets, or TVAC_PLATE
            to regulate on the TVAC plate sensors themselves (plate setpoint = target, the default TVAC behaviour).
        cold: Cold target, i.e. the minimum temperature the control sensor must reach [°C].
        hot: Hot target, i.e. the maximum temperature the control sensor must reach [°C].
        cycles: Number of hot + cold cycles.
        dwell: Time at each target, after the control sensor has stabilised [min].
        tolerance: The control sensor must be within ± this of the target (and stable) before the dwell starts [K].
        first_leg: Whether to start with the hot or the cold leg.
        dwell_when_stable: Start the dwell only once the control sensor is also stable (below 1 K/h over 30 min),
            instead of as soon as it is within the dwell tolerance.
        limit_min: Safety limit: below this, the run stops and temperature control is disabled [°C].
        limit_max: Safety limit: above this, the run stops and temperature control is disabled [°C].
        max_overdrive: Maximum difference between the plate setpoint and the target [K].
        dry_run: Compute and log the setpoints, but don't write anything to the PLC.
    """

    try:
        setup = load_setup()
        config = CyclingConfig.from_setup(
            setup,
            control_sensor=control_sensor,
            hot_target=float(hot),
            cold_target=float(cold),
            n_cycles=int(cycles),
            start_leg=first_leg,
            dwell_when_stable=dwell_when_stable,
            dwell=float(dwell) * 60,
            tolerance=float(tolerance),
            panel_min=float(limit_min),
            panel_max=float(limit_max),
            overdrive=float(max_overdrive),
            dry_run=dry_run,
        )
        start_thermal_cycling(config, setup=setup)
    except Exception as e:
        print(f"Failed to start thermal cycling: {e}")


@exec_ui(display_name="Stop", use_kernel=True)
def stop() -> None:
    """Stops the thermal cycling and disables the PLC temperature control."""

    try:
        stop_thermal_cycling()
    except Exception as e:
        print(f"Failed to stop thermal cycling: {e}")


@exec_ui(display_name="Status", use_kernel=True, immediate_run=True)
def status() -> None:
    """Prints the current thermal cycling status."""

    result = get_thermal_cycling_status()
    if isinstance(result, dict):
        for key, value in result.items():
            print(f"{key:>12}: {value}")
    else:
        print(result)
