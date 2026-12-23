"""Synthetic version-1 profiles shared by isolated and real-HA tests."""

from base64 import b64encode


def encoded(label):
    return b64encode(b"\x26\x00" + label.encode("ascii")).decode("ascii")


def native_profile(*, preamble=False):
    fans = ["auto", "high", "medium", "low"]
    commands = {
        "off": encoded("off"),
        "cool": {
            fan: {str(t): encoded(f"cool-{fan}-{t}") for t in range(61, 90)}
            for fan in fans
        },
        "fan_only": {fan: encoded(f"fan_only-{fan}") for fan in fans[1:]},
        "auto": encoded("auto"),
        "dry": encoded("dry"),
    }
    if preamble:
        commands["on"] = encoded("on")
    return {
        "manufacturer": "Test", "supportedModels": ["Synthetic"],
        "supportedController": "Broadlink", "commandsEncoding": "Base64",
        "profileVersion": 1, "temperatureUnit": "F",
        "minTemperature": 61, "maxTemperature": 89, "precision": 1,
        "operationModes": ["cool", "fan_only", "auto", "dry"],
        "fanModes": fans,
        "modeCapabilities": {
            "cool": {"targetTemperature": True, "fanModes": fans,
                     "initialSettings": {"fan_mode": "auto"}},
            "fan_only": {"targetTemperature": False, "fanModes": fans[1:],
                         "initialSettings": {"fan_mode": "low"}},
            "auto": {"targetTemperature": False, "fanModes": [], "initialSettings": {}},
            "dry": {"targetTemperature": False, "fanModes": [], "initialSettings": {}},
        },
        "commands": commands,
    }
