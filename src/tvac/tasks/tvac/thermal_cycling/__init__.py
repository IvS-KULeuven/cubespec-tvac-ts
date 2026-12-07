from typing import List

from egse.setup import load_setup

from tvac.thermal_cycling import PLATE_SENSOR, CyclingConfig

UI_TAB_DISPLAY_NAME = "Thermal Cycling"


def _config() -> CyclingConfig:
    return CyclingConfig.from_setup(load_setup())


def control_sensors() -> List[str]:
    """The TVAC plate and the temperature sensors from the telemetry dictionary, with the setup's control sensor first.

    The control sensor from the setup is left out when it's no longer in the telemetry dictionary (e.g. another DUT).
    """

    setup = load_setup()
    sensor = _config().control_sensor
    tm_dictionary = setup.telemetry.dictionary
    mnemonics = [PLATE_SENSOR] + [str(m) for m in tm_dictionary[tm_dictionary["Unit"] == "°C"]["CGSE mnemonic"]]

    if sensor not in mnemonics:
        return mnemonics
    return [sensor] + [m for m in mnemonics if m != sensor]


def start_legs() -> List[str]:
    leg = _config().start_leg

    return [leg] + [x for x in ("hot", "cold") if x != leg]


def hot_target() -> float:
    return _config().hot_target


def cold_target() -> float:
    return _config().cold_target


def n_cycles() -> int:
    return _config().n_cycles


def dwell_minutes() -> float:
    return _config().dwell / 60


def dwell_tolerance() -> float:
    return _config().tolerance


def overdrive() -> float:
    return _config().overdrive


def sensor_min() -> float:
    return _config().panel_min


def sensor_max() -> float:
    return _config().panel_max
