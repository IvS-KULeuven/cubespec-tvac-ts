"""`thermal_cycle` command: run, stop and follow a thermal cycling from the terminal (see `tvac.thermal_cycling`).

Run it in tmux/screen: a multi-day run must survive a closed terminal.
"""

import dataclasses
from typing import Annotated, Optional

import rich
import typer

app = typer.Typer(name="thermal_cycle", help="TVAC thermal cycling regulated on a DUT sensor", no_args_is_help=True)


def _parse_settings(settings: list[str]) -> dict:
    from tvac.thermal_cycling import CyclingConfig

    types = {f.name: f.type for f in dataclasses.fields(CyclingConfig)}
    values = {}
    for item in settings:
        key, sep, value = item.partition("=")
        key = key.strip()
        if not sep or key not in types:
            raise typer.BadParameter(f"Expected KEY=VALUE with KEY one of {', '.join(types)}, got {item!r}")
        kind = types[key]
        if kind in (bool, "bool"):
            values[key] = value.strip().lower() in ("1", "true", "yes", "on")
        elif kind in (int, "int"):
            values[key] = int(value)
        elif kind in (float, "float"):
            values[key] = float(value)
        else:
            values[key] = value.strip()
    return values


@app.command()
def start(
    control_sensor: Annotated[
        Optional[str], typer.Option(help="Control sensor (telemetry dictionary mnemonic), or TVAC_PLATE for the plate")
    ] = None,
    hot: Annotated[Optional[float], typer.Option(help="Hot target [°C]")] = None,
    cold: Annotated[Optional[float], typer.Option(help="Cold target [°C]")] = None,
    cycles: Annotated[Optional[int], typer.Option(help="Number of cycles")] = None,
    start_leg: Annotated[Optional[str], typer.Option(help="'hot' or 'cold'")] = None,
    dwell: Annotated[Optional[float], typer.Option(help="Dwell at each target after stabilisation [min]")] = None,
    tolerance: Annotated[
        Optional[float], typer.Option(help="Dwell tolerance: ± around the target to count as there [K]")
    ] = None,
    overdrive: Annotated[Optional[float], typer.Option(help="Max. |plate setpoint - target| [K]")] = None,
    limit_min: Annotated[Optional[float], typer.Option(help="Safety limit on the control sensor, min. [°C]")] = None,
    limit_max: Annotated[Optional[float], typer.Option(help="Safety limit on the control sensor, max. [°C]")] = None,
    dwell_when_stable: Annotated[
        bool, typer.Option("--dwell-when-stable", help="Start the dwell only once the sensor is also stable (< 1 K/h)")
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Compute and log, don't write to the PLC")] = False,
    settings: Annotated[
        Optional[list[str]], typer.Option("--set", help="Any other CyclingConfig parameter, as KEY=VALUE")
    ] = None,
):
    """Runs a thermal cycling in the foreground; Ctrl+C stops it (and disables PLC temperature control).

    Defaults come from the `thermal_cycling` block of the TVAC in the setup.
    """

    from egse.logger import remote_logging
    from egse.setup import load_setup

    from tvac.thermal_cycling import CyclingConfig, run_thermal_cycling

    overrides = _parse_settings(settings or [])
    overrides.update(
        control_sensor=control_sensor,
        hot_target=hot,
        cold_target=cold,
        n_cycles=cycles,
        start_leg=start_leg,
        dwell=dwell * 60 if dwell is not None else None,
        tolerance=tolerance,
        overdrive=overdrive,
        panel_min=limit_min,
        panel_max=limit_max,
        dwell_when_stable=dwell_when_stable or None,
        dry_run=dry_run or None,
    )

    with remote_logging():
        setup = load_setup()
        config = CyclingConfig.from_setup(setup, **overrides)
        result = run_thermal_cycling(config, setup=setup)

    rich.print(f"Thermal cycling ended: {result}")
    if not result.startswith(("done", "stopped")):
        raise typer.Exit(1)


@app.command()
def stop():
    """Stops a running thermal cycling (also one started from tvac_ui)."""

    from tvac.thermal_cycling import stop_thermal_cycling

    stop_thermal_cycling()


@app.command()
def status():
    """Shows the last logged state of a running thermal cycling."""

    from tvac.thermal_cycling import get_thermal_cycling_status

    rich.print(get_thermal_cycling_status())


@app.command()
def config():
    """Shows the configuration that `start` would use (setup + defaults)."""

    from egse.setup import load_setup

    from tvac.thermal_cycling import CyclingConfig

    rich.print(CyclingConfig.from_setup(load_setup()))
