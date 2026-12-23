"""Opt-in native-unit climate profiles with mode-specific command shapes."""

from copy import deepcopy
import hashlib
import json
import math

from homeassistant.components.climate.const import HVAC_MODES, HVACMode
from homeassistant.exceptions import ServiceValidationError


def _require(condition, message):
    if not condition:
        raise ServiceValidationError(message)


def _keys(value, expected, description):
    expected = set(expected)
    _require(isinstance(value, dict) and set(value) == expected,
             f"Invalid {description}; expected keys {sorted(expected)}")


def _strings(value):
    return (isinstance(value, list)
            and all(isinstance(item, str) and item for item in value)
            and len(value) == len(set(value)))


def _command(value):
    codes = value if isinstance(value, list) else [value]
    _require(bool(codes) and all(isinstance(code, str) and code for code in codes),
             "IR commands must be nonempty strings or lists of strings")


class ClimateProfile:
    """Version 1 supports whole native degrees, optional fans, and fixed entries."""

    def __init__(self, data):
        _require(type(data.get("profileVersion")) is int and data["profileVersion"] == 1,
                 "Unsupported climate profileVersion")
        _require(data.get("temperatureUnit") in ("C", "F"),
                 "Version 1 requires temperatureUnit C or F")
        _require(type(data.get("precision")) is int and data["precision"] == 1,
                 "Version 1 requires integer precision 1")
        self.unit = data["temperatureUnit"]
        self.minimum = data.get("minTemperature")
        self.maximum = data.get("maxTemperature")
        _require(type(self.minimum) is int and type(self.maximum) is int
                 and self.minimum <= self.maximum,
                 "Version 1 requires ordered integer temperature bounds")
        modes = data.get("operationModes")
        _require(_strings(modes) and bool(modes)
                 and all(mode in HVAC_MODES and mode != HVACMode.OFF for mode in modes),
                 "Invalid operationModes")
        _require(not data.get("swingModes"), "Version 1 does not support swing")
        self.modes = list(modes)
        self.capabilities = deepcopy(data.get("modeCapabilities"))
        _keys(self.capabilities, modes, "modeCapabilities")
        self.defaults = {}
        fans = []
        for mode in modes:
            capability = self.capabilities[mode]
            _keys(capability, ("targetTemperature", "fanModes", "initialSettings"),
                  f"{mode} capabilities")
            _require(type(capability["targetTemperature"]) is bool
                     and _strings(capability["fanModes"]), f"Invalid {mode} capabilities")
            fans.extend(fan for fan in capability["fanModes"] if fan not in fans)
            self.defaults[mode] = self.validate_settings(
                mode, capability["initialSettings"], partial=True)
        _require("fanModes" not in data or data["fanModes"] == fans,
                 "Global fanModes must match the mode capability union")
        self.fans = fans
        self.commands = deepcopy(data.get("commands"))
        expected = ["off", *modes]
        if isinstance(self.commands, dict) and "on" in self.commands:
            expected.append("on")
        _keys(self.commands, expected, "commands")
        for mode, commands in self.commands.items():
            if mode in ("on", "off"):
                _command(commands)
                continue
            capability = self.capabilities[mode]
            if capability["fanModes"]:
                _keys(commands, capability["fanModes"], f"{mode} fan commands")
                leaves = commands.values()
            else:
                leaves = [commands]
            for leaf in leaves:
                if capability["targetTemperature"]:
                    _keys(leaf, (str(t) for t in range(self.minimum, self.maximum + 1)),
                          f"{mode} temperature commands")
                    for command in leaf.values():
                        _command(command)
                else:
                    _command(leaf)
        self.fingerprint = hashlib.sha256(json.dumps(
            data, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()).hexdigest()

    def temperature(self, value):
        """Quantize HA's converted native value, checking bounds before rounding."""
        _require(type(value) in (int, float) and math.isfinite(value)
                 and self.minimum <= value <= self.maximum,
                 "Temperature must be finite and within the native min/max range")
        return math.floor(value + 0.5)

    def validate_settings(self, mode, settings, *, partial=False):
        _require(isinstance(mode, str) and mode in self.capabilities,
                 f"Unsupported HVAC mode: {mode}")
        capability = self.capabilities[mode]
        expected = []
        if capability["targetTemperature"]:
            expected.append("temperature")
        if capability["fanModes"]:
            expected.append("fan_mode")
        if partial:
            _require(isinstance(settings, dict) and set(settings) <= set(expected),
                     f"Invalid {mode} initial settings")
        else:
            _keys(settings, expected,
                  f"{mode} settings (supply missing values with smartir.set_climate_state)")
        if "temperature" in settings:
            _require(type(settings["temperature"]) is int,
                     "Stored and initial temperatures must be integer native degrees")
            self.temperature(settings["temperature"])
        if "fan_mode" in settings:
            _require(settings["fan_mode"] in capability["fanModes"],
                     f"Unsupported fan for {mode}")
        return dict(settings)

    def proposed_settings(self, mode, remembered, temperature, fan_mode):
        _require(isinstance(mode, str) and mode in self.capabilities,
                 "Select a mode before preselecting settings")
        capability = self.capabilities[mode]
        proposed = dict(remembered.get(mode, self.defaults[mode]))
        if temperature is not None:
            _require(capability["targetTemperature"],
                     f"{mode} has no target temperature")
            proposed["temperature"] = self.temperature(temperature)
        if fan_mode is not None:
            _require(isinstance(fan_mode, str) and fan_mode in capability["fanModes"],
                     f"{mode} does not support fan {fan_mode}")
            proposed["fan_mode"] = fan_mode
        return self.validate_settings(mode, proposed)

    def command(self, mode, settings):
        if mode == HVACMode.OFF:
            return self.commands["off"]
        self.validate_settings(mode, settings)
        command = self.commands[mode]
        if "fan_mode" in settings:
            command = command[settings["fan_mode"]]
        if "temperature" in settings:
            command = command[str(settings["temperature"])]
        return command
