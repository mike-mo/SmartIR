"""Opt-in actual-module contracts. HA boundaries here are explicit substitutes."""

import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace
import unittest

from tests import test_climate as legacy
from tests.profile_fixtures import encoded, native_profile
from tests.support import (
    ClimateEntityFeature, HomeAssistantError, ServiceValidationError,
    UnitOfTemperature, settings,
)

climate = legacy.climate


class ModeProfiles(unittest.IsolatedAsyncioTestCase):
    def make_entity(self, *, profile=None, unit=UnitOfTemperature.FAHRENHEIT):
        self.remote = SimpleNamespace(state="on")
        self.hass = SimpleNamespace(
            services=legacy.Services(), writes=[], last_state=None, listeners={},
            states=SimpleNamespace(get=lambda entity_id: self.remote),
            config=SimpleNamespace(units=SimpleNamespace(temperature_unit=unit)),
        )
        self.profile = profile or native_profile()
        self.entity = climate.SmartIRClimate(self.hass, {
            "name": "Synthetic", "device_code": 1, "controller_data": "remote.synthetic",
            "delay": 0,
        }, self.profile)
        return self.entity

    def snapshot(self):
        return (settings(self.entity), deepcopy(self.entity.extra_state_attributes),
                len(self.hass.writes), len(self.hass.services.calls))

    async def rejected(self, request, error=ServiceValidationError):
        before = self.snapshot()
        with self.assertRaises(error):
            await request
        self.assertEqual(self.snapshot(), before)

    def sent(self):
        return [call.data["command"] for call in self.hass.services.calls]

    async def test_first_install_never_publishes_defaults_or_infers_power(self):
        entity = self.make_entity()
        await entity.async_added_to_hass()
        self.assertIsNone(entity.state)
        self.assertIsNone(entity.target_temperature)
        self.assertIsNone(entity.fan_mode)
        self.assertIsNone(entity.last_on_operation)
        self.assertEqual(entity._mode_settings, {})
        self.assertEqual(self.sent(), [])
        await self.rejected(entity.async_turn_on())
        await self.rejected(entity.async_set_hvac_mode("cool"))
        await self.rejected(entity.async_set_temperature(temperature=72))
        await self.rejected(entity.async_set_fan_mode("high"))
        await entity.async_turn_off()
        await self.rejected(entity.async_turn_on())
        await self.rejected(entity.async_set_temperature(temperature=72))
        await entity.async_set_requested_state("cool", temperature=72)
        self.assertEqual(settings(entity)[:3], ("cool", 72, "auto"))

    async def test_initial_fan_only_low_seed_is_not_reapplied(self):
        entity = self.make_entity()
        await entity.async_set_hvac_mode("fan_only")
        self.assertEqual(entity.fan_mode, "low")
        await entity.async_set_fan_mode("high")
        await entity.async_set_hvac_mode("auto")
        await entity.async_set_hvac_mode("fan_only")
        self.assertEqual(entity.fan_mode, "high")
        self.assertIsNone(entity.target_temperature)

    async def test_every_supported_leaf_selects_exact_unchanged_base64(self):
        entity = self.make_entity()
        expected = []
        for fan in self.profile["fanModes"]:
            for temperature in range(61, 90):
                await entity.async_set_requested_state("cool", temperature, fan)
                expected.append(["b64:" + self.profile["commands"]["cool"][fan][str(temperature)]])
                self.assertEqual(entity.target_temperature, temperature)
        for fan in ("high", "medium", "low"):
            await entity.async_set_requested_state("fan_only", fan_mode=fan)
            expected.append(["b64:" + self.profile["commands"]["fan_only"][fan]])
        for mode in ("auto", "dry", "off"):
            await entity.async_set_hvac_mode(mode)
            expected.append(["b64:" + self.profile["commands"][mode]])
        self.assertEqual(self.sent(), expected)
        self.assertTrue(all(call.blocking and call.completed for call in self.hass.services.calls))

    async def test_dynamic_features_and_forbidden_settings_for_each_mode(self):
        entity = self.make_entity()
        for mode in ("cool", "fan_only", "auto", "dry"):
            if mode == "cool":
                await entity.async_set_requested_state(mode, 72)
            else:
                await entity.async_set_hvac_mode(mode)
            self.assertEqual(
                bool(entity.supported_features & ClimateEntityFeature.TARGET_TEMPERATURE),
                mode == "cool")
            self.assertEqual(bool(entity.supported_features & ClimateEntityFeature.FAN_MODE),
                             mode in ("cool", "fan_only"))
            self.assertEqual(entity.fan_modes,
                             self.profile["modeCapabilities"][mode]["fanModes"])
            if mode != "cool":
                self.assertIsNone(entity.target_temperature)
                self.assertIsNone(entity.target_temperature_step)
                await self.rejected(entity.async_set_temperature(temperature=72))
                await self.rejected(entity.async_set_requested_state(mode, 72))
            if mode in ("auto", "dry"):
                self.assertIsNone(entity.fan_mode)
                for fan in ("auto", "high", "medium", "low"):
                    await self.rejected(entity.async_set_fan_mode(fan))
                    await self.rejected(entity.async_set_requested_state(mode, fan_mode=fan))
            if mode == "fan_only":
                await self.rejected(entity.async_set_fan_mode("auto"))
            await self.rejected(entity.async_set_swing_mode("off"))
            await self.rejected(entity.async_set_hvac_mode("heat"))
        await entity.async_turn_off()
        await self.rejected(entity.async_set_temperature(temperature=72))
        await self.rejected(entity.async_set_fan_mode("auto"))

    async def test_invalid_arguments_are_atomic_even_with_preamble(self):
        entity = self.make_entity(profile=native_profile(preamble=True))
        await entity.async_set_requested_state("cool", 72)
        for value in (None, True, False, "72", float("nan"), float("inf"),
                      60.99, 89.01, 60.999999999, 89.000000001):
            await self.rejected(entity.async_set_temperature(temperature=value))
        for mode in (None, [], {}, "", "heat"):
            await self.rejected(entity.async_set_hvac_mode(mode))
        for fan in (None, [], {}, "", "turbo"):
            await self.rejected(entity.async_set_fan_mode(fan))
        await self.rejected(entity.async_set_swing_mode(None))
        await self.rejected(entity.async_set_temperature(temperature=72, target_temp_high=80))
        await self.rejected(entity.async_set_temperature(temperature=72, hvac_mode=None))
        await self.rejected(entity.async_set_temperature(temperature=72, hvac_mode="off"))
        await self.rejected(entity.async_set_requested_state("off", fan_mode="high"))

    async def test_corrupt_payload_is_preflighted_before_preamble_or_off_preselection(self):
        entity = self.make_entity(profile=native_profile(preamble=True))
        entity._commands["cool"]["auto"]["72"] = "a"
        await self.rejected(entity.async_set_requested_state("cool", 72))
        await entity.async_set_requested_state("cool", 73)
        await entity.async_turn_off()
        await self.rejected(entity.async_set_temperature(temperature=72))

    async def test_off_preselection_retains_mode_specific_memories_without_ir(self):
        entity = self.make_entity()
        await entity.async_set_requested_state("cool", 72, "medium")
        await entity.async_turn_off()
        sends = len(self.sent())
        await entity.async_set_temperature(temperature=74)
        await entity.async_set_fan_mode("low")
        self.assertEqual(len(self.sent()), sends)
        self.assertEqual(entity.hvac_mode, "off")
        await entity.async_turn_on()
        self.assertEqual(settings(entity)[:3], ("cool", 74, "low"))
        await entity.async_set_hvac_mode("fan_only")
        await entity.async_set_fan_mode("medium")
        await entity.async_set_hvac_mode("auto")
        await entity.async_set_hvac_mode("dry")
        await entity.async_turn_off()
        await entity.async_turn_on()
        self.assertEqual(settings(entity)[:3], ("dry", None, None))
        await entity.async_set_hvac_mode("cool")
        self.assertEqual(settings(entity)[:3], ("cool", 74, "low"))
        await entity.async_set_hvac_mode("fan_only")
        self.assertEqual(settings(entity)[:3], ("fan_only", None, "medium"))

    async def test_repeat_on_is_noop_but_explicit_mode_reasserts(self):
        entity = self.make_entity()
        await entity.async_set_hvac_mode("auto")
        before = self.snapshot()
        await entity.async_turn_on()
        self.assertEqual(self.snapshot(), before)
        await entity.async_set_hvac_mode("auto")
        self.assertEqual(len(self.sent()), 2)
        await entity.async_turn_off()
        await entity.async_turn_on()
        self.assertEqual(len(self.sent()), 4)

    async def test_native_rounding_and_display_unit_conversion_boundaries(self):
        entity = self.make_entity(unit=UnitOfTemperature.CELSIUS)
        self.assertEqual(entity.temperature_unit, UnitOfTemperature.FAHRENHEIT)
        await entity.async_set_requested_state("cool", temperature=22.5)
        self.assertEqual(entity.target_temperature, 73)
        self.assertEqual(entity.target_temperature_step, 0.5)
        await entity.async_set_temperature(temperature=72.49)
        self.assertEqual(entity.target_temperature, 72)
        await entity.async_set_temperature(temperature=72.5)
        self.assertEqual(entity.target_temperature, 73)
        for target in (61, 89):
            await entity.async_set_requested_state("cool", temperature=(target - 32) / 1.8)
            self.assertEqual(entity.target_temperature, target)
        for displayed, native in ((16.1, 61), (31.7, 89)):
            await entity.async_set_requested_state("cool", temperature=displayed)
            self.assertEqual(entity.target_temperature, native)
        await self.rejected(entity.async_set_temperature(temperature=60.99))
        await self.rejected(entity.async_set_temperature(temperature=89.01))
        await self.rejected(entity.async_set_requested_state("cool", temperature=16))
        await self.rejected(entity.async_set_requested_state("cool", temperature=32))

    async def test_restore_json_round_trip_is_native_unit_and_never_sends(self):
        entity = self.make_entity()
        await entity.async_set_requested_state("cool", 72, "medium")
        await entity.async_set_requested_state("fan_only", fan_mode="high")
        await entity.async_set_hvac_mode("dry")
        await entity.async_turn_off()
        data = json.loads(json.dumps(entity.extra_state_attributes))
        restored = self.make_entity(unit=UnitOfTemperature.CELSIUS)
        self.hass.last_state = SimpleNamespace(state="off", attributes=data)
        await restored.async_added_to_hass()
        self.assertEqual(self.sent(), [])
        await restored.async_turn_on()
        self.assertEqual(restored.hvac_mode, "dry")
        await restored.async_set_hvac_mode("cool")
        self.assertEqual(settings(restored)[:3], ("cool", 72, "medium"))
        await restored.async_set_hvac_mode("fan_only")
        self.assertEqual(restored.fan_mode, "high")
        await restored.async_turn_off()
        await restored.async_set_fan_mode("medium")
        data = json.loads(json.dumps(restored.extra_state_attributes))
        restored = self.make_entity()
        self.hass.last_state = SimpleNamespace(state="off", attributes=data)
        await restored.async_added_to_hass()
        await restored.async_turn_on()
        self.assertEqual(restored.fan_mode, "medium")

    async def test_invalid_restore_is_logged_and_not_replaced_by_accepted_defaults(self):
        entity = self.make_entity()
        await entity.async_set_requested_state("cool", 72)
        valid = entity.extra_state_attributes
        mutations = (
            lambda d: d.update(version=True),
            lambda d: d.update(temperature_unit="C"),
            lambda d: d.update(profile="changed"),
            lambda d: d.update(hvac_mode="heat"),
            lambda d: d.update(last_on_operation="dry"),
            lambda d: d["mode_settings"]["cool"].update(temperature=72.5),
            lambda d: d["mode_settings"].update(fan_only={"temperature": 72, "fan_mode": "high"}),
            lambda d: d["mode_settings"].update(dry={"fan_mode": "auto"}),
        )
        for mutate in mutations:
            attributes = deepcopy(valid)
            mutate(attributes[climate.ATTR_REQUESTED_SETTINGS])
            entity = self.make_entity()
            self.hass.last_state = SimpleNamespace(state="cool", attributes=attributes)
            with self.assertLogs(climate.__name__, "ERROR"):
                await entity.async_added_to_hass()
            self.assertIsNone(entity.state)
            self.assertEqual(entity._mode_settings, {})
            self.assertEqual(self.sent(), [])
            await self.rejected(entity.async_turn_on())
        self.hass.last_state = SimpleNamespace(state="cool", attributes={"temperature": 72})
        with self.assertLogs(climate.__name__, "ERROR"):
            await entity.async_added_to_hass()

    async def test_remote_preflight_refuses_known_off_unknown_missing_unavailable(self):
        entity = self.make_entity(profile=native_profile(preamble=True))
        for state in ("off", "unknown", "unavailable", None):
            self.remote = SimpleNamespace(state=state) if state else None
            await self.rejected(entity.async_set_requested_state("cool", 72),
                                HomeAssistantError)
            await self.rejected(entity.async_turn_off(), HomeAssistantError)
        self.remote = SimpleNamespace(state="on")
        await entity.async_set_requested_state("cool", 72)

    async def test_surfaced_errors_and_cancellation_preserve_memories(self):
        entity = self.make_entity()
        await entity.async_set_requested_state("cool", 72, "medium")
        before_settings, before_attributes, writes, _ = self.snapshot()
        for error in (HomeAssistantError("surfaced failure"), OSError("transport failure")):
            self.hass.services.outcomes.append(error)
            with self.assertRaises(HomeAssistantError):
                await entity.async_set_requested_state("fan_only", fan_mode="high")
            self.assertEqual(settings(entity), before_settings)
            self.assertEqual(entity.extra_state_attributes, before_attributes)
            self.assertEqual(len(self.hass.writes), writes)
        gate = asyncio.get_running_loop().create_future()
        self.hass.services.outcomes.append(gate)
        task = asyncio.create_task(entity.async_set_requested_state("cool", 80, "high"))
        await asyncio.sleep(0)
        self.assertEqual(entity.extra_state_attributes, before_attributes)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(entity.extra_state_attributes, before_attributes)
        self.assertFalse(entity._temp_lock.locked())
        await entity.async_turn_off()
        await entity.async_turn_on()
        self.assertEqual(settings(entity)[:3], ("cool", 72, "medium"))

    async def test_queued_mode_requests_use_committed_memories_and_validate_after_lock(self):
        entity = self.make_entity()
        gate = asyncio.get_running_loop().create_future()
        self.hass.services.outcomes.append(gate)
        first = asyncio.create_task(entity.async_set_requested_state("cool", 72, "medium"))
        await asyncio.sleep(0)
        fan = asyncio.create_task(entity.async_set_requested_state("fan_only", fan_mode="high"))
        await asyncio.sleep(0)
        invalid = asyncio.create_task(entity.async_set_temperature(temperature=80))
        await asyncio.sleep(0)
        last = asyncio.create_task(entity.async_set_hvac_mode("cool"))
        self.assertEqual(entity._mode_settings, {})
        gate.set_result(None)
        await asyncio.gather(first, fan, last)
        with self.assertRaises(ServiceValidationError):
            await invalid
        self.assertEqual(self.sent(), [
            ["b64:" + encoded("cool-medium-72")],
            ["b64:" + encoded("fan_only-high")],
            ["b64:" + encoded("cool-medium-72")],
        ])
        self.assertEqual(settings(entity)[:3], ("cool", 72, "medium"))

    async def test_sensor_uses_explicit_units_and_rejects_ambiguous_readings(self):
        entity = self.make_entity()
        entity._async_update_temp(SimpleNamespace(
            state="20", attributes={"unit_of_measurement": UnitOfTemperature.CELSIUS}))
        self.assertEqual(entity.current_temperature, 68)
        for reading, attributes in (("21", {}), ("nan", {"unit_of_measurement": UnitOfTemperature.CELSIUS})):
            with self.assertLogs(climate.__name__, "ERROR"):
                entity._async_update_temp(SimpleNamespace(state=reading, attributes=attributes))
            self.assertEqual(entity.current_temperature, 68)

    async def test_power_observation_does_not_invent_settings_or_poison_restore(self):
        entity = self.make_entity()
        await entity.async_set_requested_state("cool", 72, "medium")
        await entity.async_turn_off()
        event = SimpleNamespace(data={
            "entity_id": "binary_sensor.synthetic",
            "old_state": SimpleNamespace(state="off"),
            "new_state": SimpleNamespace(state="on"),
        })
        await entity._async_power_sensor_changed(event)
        self.assertIsNone(entity.hvac_mode)
        self.assertIsNone(entity.target_temperature)
        self.assertIsNone(entity.fan_mode)
        data = json.loads(json.dumps(entity.extra_state_attributes))
        restored = self.make_entity()
        self.hass.last_state = SimpleNamespace(state="unknown", attributes=data)
        await restored.async_added_to_hass()
        self.assertEqual(self.sent(), [])
        await restored.async_turn_on()
        self.assertEqual(settings(restored)[:3], ("cool", 72, "medium"))

    async def test_celsius_profile_keeps_native_lookup_in_fahrenheit_ha(self):
        data = native_profile()
        data["temperatureUnit"] = "C"
        data["minTemperature"] = 18
        data["maxTemperature"] = 30
        data["commands"]["cool"] = {
            fan: {str(t): encoded(f"cool-{fan}-{t}") for t in range(18, 31)}
            for fan in data["fanModes"]
        }
        entity = self.make_entity(profile=data)
        await entity.async_set_requested_state("cool", 72)
        self.assertEqual(entity.temperature_unit, UnitOfTemperature.CELSIUS)
        self.assertEqual(entity.target_temperature, 22)
        self.assertEqual(self.sent(), [["b64:" + encoded("cool-auto-22")]])
        self.assertEqual(entity.target_temperature_step, 1.8)

    async def test_legacy_profile_ignores_unit_hint_and_preserves_repeat_on(self):
        data = legacy.device_data()
        data["temperatureUnit"] = "F"
        entity = self.make_entity(profile=data, unit=UnitOfTemperature.CELSIUS)
        self.assertEqual(entity.temperature_unit, UnitOfTemperature.CELSIUS)
        await entity.async_turn_on()
        await entity.async_turn_on()
        self.assertEqual(len(self.sent()), 2)
        await self.rejected(entity.async_set_requested_state("cool", 20))

    def test_profile_schema_rejects_misleading_or_incomplete_matrices(self):
        mutations = (
            lambda d: d.update(profileVersion=2),
            lambda d: d.update(profileVersion=True),
            lambda d: d.update(temperatureUnit="kelvin"),
            lambda d: d.update(precision=True),
            lambda d: d.update(precision=0.5),
            lambda d: d.update(minTemperature=True),
            lambda d: d.update(swingModes=["auto"]),
            lambda d: d["operationModes"].append("heat"),
            lambda d: d["commands"]["cool"]["auto"].pop("61"),
            lambda d: d["commands"]["cool"]["auto"].update({"61.5": encoded("bad")}),
            lambda d: d["commands"]["fan_only"].update(auto=encoded("bad")),
            lambda d: d["commands"].update(dry={"auto": encoded("bad")}),
            lambda d: d["modeCapabilities"]["dry"]["initialSettings"].update(fan_mode="auto"),
            lambda d: d["modeCapabilities"]["cool"]["initialSettings"].update(temperature=72.5),
            lambda d: d["modeCapabilities"]["fan_only"].update(fanModes=["high", "high"]),
        )
        for mutate in mutations:
            data = native_profile()
            mutate(data)
            with self.assertRaises(ServiceValidationError):
                self.make_entity(profile=data)
